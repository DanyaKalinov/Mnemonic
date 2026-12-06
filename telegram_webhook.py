import asyncio
import logging

from aiogram import Bot
from aiogram.methods import TelegramMethod
from aiogram.types import Update
from aiogram.webhook.aiohttp_server import SimpleRequestHandler
from aiohttp import web

from db import claim_telegram_webhook_update


logger = logging.getLogger(__name__)
CLAIM_TIMEOUT_SECONDS = 5


class TelegramWebhookHandler(SimpleRequestHandler):
    """Регистрирует Update до ответа Telegram и передаёт его в aiogram один раз."""

    async def _handle_request_background(self, bot: Bot, request: web.Request) -> web.Response:
        # SimpleRequestHandler уже проверил секрет вебхука.
        try:
            payload = await request.json(loads=bot.session.json_loads)
            update = Update.model_validate(payload, context={"bot": bot})
            update_id = payload["update_id"]
            if type(update_id) is not int or not 0 < update_id < 2**63:
                raise ValueError("Некорректный update_id")
        except ValueError:
            raise web.HTTPBadRequest(text="Некорректное событие Telegram") from None

        try:
            async with asyncio.timeout(CLAIM_TIMEOUT_SECONDS):
                is_new = await claim_telegram_webhook_update(bot.id, update_id)
        except Exception:
            logger.exception("Не удалось зарегистрировать событие Telegram %s", update_id)
            raise web.HTTPServiceUnavailable() from None

        if is_new:
            task = asyncio.create_task(self._dispatch_update(bot, update))
            self._background_feed_update_tasks.add(task)
            task.add_done_callback(self._background_feed_update_tasks.discard)
        return web.json_response({}, dumps=bot.session.json_dumps)

    async def _dispatch_update(self, bot: Bot, update: Update) -> None:
        try:
            result = await self.dispatcher.feed_update(bot=bot, update=update, **self.data)
            if isinstance(result, TelegramMethod):
                await self.dispatcher.silent_call_request(bot=bot, result=result)
        except Exception:
            logger.exception("Ошибка обработки события Telegram %s", update.update_id)
