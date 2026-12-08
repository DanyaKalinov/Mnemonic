"""Связь запроса к ПК-агенту с репликой и первым ответом в PostgreSQL."""

from dataclasses import dataclass
from datetime import datetime

from db import get_pool, insert_chat_message


async def create_chat_request(
    user_id: int, origin: str, text: str, tg_message_id: int | None = None,
) -> tuple[int, int]:
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            user_message_id = await insert_chat_message(
                conn, user_id, "user", text, tg_message_id,
                user_id if tg_message_id is not None else None,
            )
            request_id = await conn.fetchval("""
                INSERT INTO agent_chat_requests (user_message_id, origin)
                VALUES ($1, $2)
                RETURNING id
            """, user_message_id, origin)
    return request_id, user_message_id


def is_chat_request_id(value: object) -> bool:
    return type(value) is int and 0 < value < 2**63


@dataclass(frozen=True)
class ChatReply:
    origin: str
    user_message_id: int
    assistant_message_id: int | None
    telegram_queued: bool = False


async def record_chat_reply(
    owner_id: int, request_id: int, text: str | None, *,
    telegram_text: str | None = None, image_base64: str | None = None,
) -> ChatReply | None:
    """Фиксирует первый ответ, реплику и задание на отправку в одной транзакции."""
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            request = await conn.fetchrow("""
                UPDATE agent_chat_requests AS request
                SET answered_at = now()
                FROM chat_messages AS question
                WHERE request.id = $1 AND request.answered_at IS NULL
                    AND question.id = request.user_message_id AND question.user_id = $2
                RETURNING request.origin, request.user_message_id
            """, request_id, owner_id)
            if request is None:
                return None

            assistant_message_id = None
            if text is not None:
                assistant_message_id = await insert_chat_message(
                    conn, owner_id, "assistant", text, None, None,
                )
            telegram_queued = telegram_text is not None and (request["origin"] != "app" or bool(image_base64))
            if telegram_queued:
                await conn.execute("""
                    INSERT INTO agent_telegram_deliveries
                        (request_id, owner_id, assistant_message_id, text, image_base64)
                    VALUES ($1, $2, $3, $4, $5)
                """, request_id, owner_id, assistant_message_id, telegram_text, image_base64)
    return ChatReply(request["origin"], request["user_message_id"], assistant_message_id, telegram_queued)


@dataclass(frozen=True)
class TelegramDelivery:
    request_id: int
    owner_id: int
    origin: str
    user_message_id: int
    assistant_message_id: int | None
    text: str
    image_base64: str | None


async def take_telegram_delivery(request_id: int | None = None) -> TelegramDelivery | None:
    """Отмечает начало отправки до обращения к Telegram, чтобы избежать дублей."""
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow("""
            WITH next_delivery AS (
                SELECT request_id FROM agent_telegram_deliveries
                WHERE status = 'queued' AND next_attempt_at <= now() AND expires_at > now()
                    AND ($1::bigint IS NULL OR request_id = $1)
                ORDER BY next_attempt_at, request_id
                LIMIT 1
                FOR UPDATE SKIP LOCKED
            )
            UPDATE agent_telegram_deliveries AS delivery
            SET status = 'sending', started_at = now()
            FROM next_delivery JOIN agent_chat_requests AS request ON request.id = next_delivery.request_id
            WHERE delivery.request_id = next_delivery.request_id
            RETURNING delivery.request_id, delivery.owner_id, request.origin, request.user_message_id,
                delivery.assistant_message_id, delivery.text, delivery.image_base64
        """, request_id)
    return TelegramDelivery(**row) if row is not None else None


async def retry_telegram_delivery(request_id: int, retry_after: int) -> None:
    """Возвращает в очередь отправку, которую Telegram отклонил с кодом 429."""
    async with get_pool().acquire() as conn:
        await conn.execute("""
            UPDATE agent_telegram_deliveries
            SET status = 'queued', next_attempt_at = now() + make_interval(secs => $2), started_at = NULL
            WHERE request_id = $1 AND status = 'sending'
        """, request_id, max(1, retry_after))


async def finish_telegram_delivery(
    delivery: TelegramDelivery, status: str, *,
    tg_message_id: int | None = None, tg_sent_at: datetime | None = None,
) -> bool:
    """Фиксирует исход отправки, убирает содержимое и сохраняет ID копии Telegram."""
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            history_id = delivery.assistant_message_id or delivery.user_message_id
            history_present = tg_message_id is not None and await conn.fetchval("""
                SELECT TRUE FROM chat_messages WHERE user_id = $1 AND id = $2 FOR UPDATE
            """, delivery.owner_id, history_id)
            saved = await conn.fetchval("""
                UPDATE agent_telegram_deliveries SET status = $2, text = NULL, image_base64 = NULL
                WHERE request_id = $1 AND status = 'sending'
                RETURNING TRUE
            """, delivery.request_id, status)
            if tg_message_id is None:
                return False
            if not history_present or saved is None:
                # Позднюю копию удаляем только после явного запроса пользователя.
                await conn.execute("""
                    INSERT INTO telegram_copy_deletions (owner_id, message_id, expires_at)
                    SELECT $1, $2, COALESCE($3::timestamptz, now()) + INTERVAL '48 hours'
                    FROM telegram_delivery_cancellations
                    WHERE owner_id = $1 AND request_id = $4 AND expires_at > now()
                    ON CONFLICT (owner_id, message_id) DO NOTHING
                """, delivery.owner_id, tg_message_id, tg_sent_at, delivery.request_id)
                return False
            if delivery.assistant_message_id is None:
                await conn.execute("""
                    UPDATE chat_messages SET tg_reply_message_id = $3, tg_reply_sent_at = COALESCE($4, now())
                    WHERE user_id = $1 AND id = $2
                """, delivery.owner_id, history_id, tg_message_id, tg_sent_at)
                return False
            await conn.execute("""
                UPDATE chat_messages
                SET tg_chat_id = $1, tg_message_id = $3, tg_sent_at = COALESCE($4, now())
                WHERE user_id = $1 AND id = $2
            """, delivery.owner_id, history_id, tg_message_id, tg_sent_at)
    return True


async def cleanup_telegram_deliveries() -> int:
    """Стирает данные неизвестных попыток и удаляет истёкшие записи."""
    async with get_pool().acquire() as conn:
        await conn.execute("""
            UPDATE agent_telegram_deliveries
            SET status = 'unknown', text = NULL, image_base64 = NULL
            WHERE status = 'sending' AND started_at <= now() - INTERVAL '5 minutes'
        """)
        result = await conn.execute("""
            DELETE FROM agent_telegram_deliveries WHERE expires_at <= now() AND status <> 'sending'
        """)
    return int(result.split()[-1])


async def get_chat_request_text(owner_id: int, request_id: int) -> str | None:
    async with get_pool().acquire() as conn:
        return await conn.fetchval("""
            SELECT question.text
            FROM agent_chat_requests AS request JOIN chat_messages AS question
                ON question.id = request.user_message_id
            WHERE request.id = $1 AND question.user_id = $2
        """, request_id, owner_id)
