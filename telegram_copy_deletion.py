"""Удаление известных копий реплик из личных чатов Telegram."""

import asyncio
import logging

from aiogram import Bot
from aiogram.exceptions import TelegramBadRequest, TelegramForbiddenError, TelegramRetryAfter

from db import ChatDeletion, get_pool


logger = logging.getLogger(__name__)
DELETE_TIMEOUT_SECONDS = 30


def describe_copy_deletion(result: ChatDeletion) -> str:
    parts = []
    if result.telegram_ids:
        parts.append("Связанные копии в Telegram поставлены в очередь на удаление.")
    if result.unavailable_telegram_copies:
        parts.append("Оставшиеся сообщения можно удалить в Telegram вручную.")
    return " ".join(parts)


async def _take_deletion_batch() -> tuple[int, list[int]] | None:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch("""
            WITH next_chat AS (
                SELECT owner_id FROM telegram_copy_deletions
                WHERE next_attempt_at <= now() AND expires_at > now()
                ORDER BY next_attempt_at, owner_id, message_id
                LIMIT 1
            ), batch AS (
                SELECT pending.owner_id, pending.message_id
                FROM telegram_copy_deletions AS pending JOIN next_chat USING (owner_id)
                WHERE pending.next_attempt_at <= now() AND pending.expires_at > now()
                ORDER BY pending.next_attempt_at, pending.message_id
                LIMIT 100
                FOR UPDATE OF pending SKIP LOCKED
            )
            UPDATE telegram_copy_deletions AS pending
            SET next_attempt_at = now() + INTERVAL '1 minute'
            FROM batch
            WHERE pending.owner_id = batch.owner_id AND pending.message_id = batch.message_id
            RETURNING pending.owner_id, pending.message_id
        """)
    if not rows:
        return None
    return rows[0]["owner_id"], sorted(row["message_id"] for row in rows)


async def dispatch_pending_copy_deletions(bot: Bot) -> None:
    batch = await _take_deletion_batch()
    if batch is None:
        return

    owner_id, message_ids = batch
    settled = []
    rejected = 0
    retry_after = None
    try:
        async with asyncio.timeout(DELETE_TIMEOUT_SECONDS):
            try:
                if await bot.delete_messages(owner_id, message_ids):
                    settled.extend(message_ids)
            except TelegramBadRequest:
                # Один недоступный ID не должен блокировать удаление остальных сообщений.
                for message_id in message_ids:
                    try:
                        if await bot.delete_message(owner_id, message_id):
                            settled.append(message_id)
                    except TelegramBadRequest as exc:
                        settled.append(message_id)
                        if "message to delete not found" not in exc.message.lower():
                            rejected += 1
    except TelegramRetryAfter as exc:
        retry_after = max(1, exc.retry_after)
    except TelegramForbiddenError:
        rejected += len(message_ids) - len(settled)
        settled = message_ids
    except Exception as exc:
        logger.warning("Попытка удаления копий Telegram прервана (%s)", type(exc).__name__)

    if rejected:
        logger.warning("Telegram отклонил удаление копий: %s", rejected)
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            if settled:
                await conn.execute("""
                    DELETE FROM telegram_copy_deletions WHERE owner_id = $1 AND message_id = ANY($2::bigint[])
                """, owner_id, settled)
            if retry_after is not None:
                await conn.execute("""
                    UPDATE telegram_copy_deletions
                    SET next_attempt_at = CASE
                        WHEN message_id = ANY($3::bigint[]) THEN now() + make_interval(secs => $2)
                        ELSE GREATEST(next_attempt_at, now() + make_interval(secs => $2))
                    END
                    WHERE owner_id = $1
                """, owner_id, retry_after, message_ids)


async def cleanup_telegram_copy_deletions() -> int:
    async with get_pool().acquire() as conn:
        await conn.execute("DELETE FROM telegram_delivery_cancellations WHERE expires_at <= now()")
        result = await conn.execute("DELETE FROM telegram_copy_deletions WHERE expires_at <= now()")
    return int(result.split()[-1])
