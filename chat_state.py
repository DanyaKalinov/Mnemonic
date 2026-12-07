"""Связь запроса к ПК-агенту с репликой и первым ответом в PostgreSQL."""

from dataclasses import dataclass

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


async def record_chat_reply(owner_id: int, request_id: int, text: str | None) -> ChatReply | None:
    """Помечает запрос отвеченным и сохраняет реплику в одной транзакции."""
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
    return ChatReply(request["origin"], request["user_message_id"], assistant_message_id)


async def link_telegram_reply(owner_id: int, assistant_message_id: int, tg_message_id: int) -> bool:
    async with get_pool().acquire() as conn:
        linked = await conn.fetchval("""
            UPDATE chat_messages SET tg_chat_id = $1, tg_message_id = $3
            WHERE user_id = $1 AND id = $2 AND role = 'assistant'
            RETURNING TRUE
        """, owner_id, assistant_message_id, tg_message_id)
    return linked is True


async def get_chat_request_text(owner_id: int, request_id: int) -> str | None:
    async with get_pool().acquire() as conn:
        return await conn.fetchval("""
            SELECT question.text
            FROM agent_chat_requests AS request JOIN chat_messages AS question
                ON question.id = request.user_message_id
            WHERE request.id = $1 AND question.user_id = $2
        """, request_id, owner_id)
