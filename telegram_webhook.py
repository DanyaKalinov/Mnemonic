import asyncio
import json
import logging
from typing import Any

from aiogram import Bot, Dispatcher
from aiogram.methods import TelegramMethod
from aiogram.types import Update
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

from db import (
    TELEGRAM_WEBHOOK_PROCESSING_SECONDS,
    TelegramWebhookClaim,
    begin_telegram_webhook_update,
    enqueue_telegram_webhook_update,
    finish_telegram_webhook_update,
    take_telegram_webhook_update,
)


logger = logging.getLogger(__name__)
QUEUE_DB_TIMEOUT_SECONDS = 5
QUEUE_POLL_SECONDS = 5
MAX_UPDATES_IN_FLIGHT = 4
QUEUE_SHUTDOWN_GRACE_SECONDS = 10


class TelegramWebhookHandler(SimpleRequestHandler):
    """Подтверждает сохранённые события и передаёт их из PostgreSQL в aiogram."""

    def __init__(self, dispatcher: Dispatcher, bot: Bot, secret_token: str, **data: Any):
        super().__init__(dispatcher, bot, secret_token=secret_token, **data)
        self._wake_queue = asyncio.Event()
        self._queue_task: asyncio.Task[None] | None = None
        self._stopping = False

    async def start_queue(self, _app: web.Application) -> None:
        self._queue_task = asyncio.create_task(self._consume_queue())

    def is_queue_running(self) -> bool:
        return (
            not self._stopping and self._queue_task is not None
            and not self._queue_task.done() and not self._queue_task.cancelling()
        )

    async def _handle_request_background(self, bot: Bot, request: web.Request) -> web.Response:
        # SimpleRequestHandler уже проверил секрет вебхука.
        try:
            body = (await request.read()).decode("utf-8")
            payload = json.loads(body)
            update = Update.model_validate(payload, context={"bot": bot})
            update_id = payload["update_id"]
            if type(update_id) is not int or not 0 < update_id < 2**63:
                raise ValueError("Некорректный update_id")
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректное событие Telegram") from None

        event = update.message or update.callback_query
        user = event.from_user if event is not None else None
        try:
            async with asyncio.timeout(QUEUE_DB_TIMEOUT_SECONDS):
                is_new = await enqueue_telegram_webhook_update(
                    bot.id, update_id, body, user_id=user.id if user is not None else None,
                )
        except Exception:
            logger.exception("Не удалось сохранить событие Telegram %s", update_id)
            raise web.HTTPServiceUnavailable() from None

        if is_new:
            self._wake_queue.set()
        return web.json_response({})

    async def _consume_queue(self) -> None:
        while not self._stopping:
            self._wake_queue.clear()
            if len(self._background_feed_update_tasks) < MAX_UPDATES_IN_FLIGHT:
                # Отсчитываем срок до запроса к БД, чтобы обработчик вышел до снятия блокировки очереди.
                deadline = asyncio.get_running_loop().time() + TELEGRAM_WEBHOOK_PROCESSING_SECONDS
                try:
                    async with asyncio.timeout(QUEUE_DB_TIMEOUT_SECONDS):
                        queued = await take_telegram_webhook_update(self.bot.id)
                except Exception:
                    logger.exception("Не удалось прочитать очередь Telegram")
                    await asyncio.sleep(QUEUE_POLL_SECONDS)
                    continue
                if queued is not None:
                    task = asyncio.create_task(self._dispatch_update(queued, deadline=deadline))
                    self._background_feed_update_tasks.add(task)
                    task.add_done_callback(self._update_done)
                    continue

            try:
                async with asyncio.timeout(QUEUE_POLL_SECONDS):
                    await self._wake_queue.wait()
            except TimeoutError:
                pass

    def _update_done(self, task: asyncio.Task[None]) -> None:
        self._background_feed_update_tasks.discard(task)
        self._wake_queue.set()

    async def _dispatch_update(self, claim: TelegramWebhookClaim, *, deadline: float) -> None:
        completed = False
        try:
            async with asyncio.timeout_at(deadline):
                completed = await self._process_update(claim)
        except TimeoutError:
            logger.error("Истёк срок обработки события Telegram %s", claim.update_id)
        except Exception:
            logger.exception("Ошибка обработки события Telegram %s", claim.update_id)
        finally:
            try:
                async with asyncio.timeout(QUEUE_DB_TIMEOUT_SECONDS):
                    await finish_telegram_webhook_update(
                        self.bot.id, claim, completed=completed, retry_delay_seconds=QUEUE_POLL_SECONDS,
                    )
            except Exception:
                logger.exception("Не удалось освободить очередь после события Telegram %s", claim.update_id)

    async def _process_update(self, claim: TelegramWebhookClaim) -> bool:
        try:
            update = Update.model_validate(json.loads(claim.payload), context={"bot": self.bot})
            if update.update_id != claim.update_id:
                raise ValueError("ID сохранённого события не совпадает с записью очереди")
        except ValueError:
            logger.error("Некорректное событие Telegram %s в очереди", claim.update_id)
            return True

        async with asyncio.timeout(QUEUE_DB_TIMEOUT_SECONDS):
            if not await begin_telegram_webhook_update(self.bot.id, claim):
                return False
        result = await self.dispatcher.feed_update(bot=self.bot, update=update, **self.data)
        if isinstance(result, TelegramMethod):
            await self.dispatcher.silent_call_request(bot=self.bot, result=result)
        return True

    async def close(self) -> None:
        self._stopping = True
        self._wake_queue.set()
        try:
            if self._queue_task is not None:
                await self._queue_task
            if self._background_feed_update_tasks:
                _, pending = await asyncio.wait(
                    self._background_feed_update_tasks, timeout=QUEUE_SHUTDOWN_GRACE_SECONDS,
                )
                for task in pending:
                    task.cancel()
                await asyncio.gather(*pending, return_exceptions=True)
        finally:
            await super().close()
