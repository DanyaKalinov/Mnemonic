import pytest
import asyncpg

import db
import db_migrations
from eva_agent_registry import register_agent, get_user_agent, send_to_user_agent, unregister_agent
from chat_state import create_chat_request, get_chat_request_text, record_chat_reply
from test_postgres_maintenance import migration_postgres, postgres


class FakeWS:
    def __init__(self): self.sent = []
    async def send_str(self, s): self.sent.append(s)


@pytest.mark.asyncio
async def test_registry_routes_to_specific_user_only():
    ws_owner = FakeWS()
    ws_other = FakeWS()
    register_agent("p1", ws_owner, owner_id=111)
    register_agent("p2", ws_other, owner_id=222)
    assert get_user_agent(111) is ws_owner
    assert get_user_agent(222) is ws_other
    assert get_user_agent(333) is None
    ok = await send_to_user_agent(111, {"type": "chat", "text": "hi"})
    assert ok and len(ws_owner.sent) == 1 and ws_other.sent == []
    unregister_agent("p1")
    unregister_agent("p2")


@pytest.mark.asyncio
async def test_chat_request_lookup_checks_owner_and_is_removed_with_its_question(migration_postgres):
    await db_migrations.apply_migrations(migration_postgres)
    request_id, question_id = await create_chat_request(111, "telegram", "Привет", 33)

    assert request_id >= 2**32
    assert await get_chat_request_text(111, request_id) == "Привет"
    assert await get_chat_request_text(222, request_id) is None
    assert await record_chat_reply(222, request_id, "Чужой ответ") is None

    await db.delete_chat_messages(111, [question_id])
    assert await get_chat_request_text(111, request_id) is None
    assert await record_chat_reply(111, request_id, "Запоздалый ответ") is None


@pytest.mark.asyncio
async def test_chat_reply_can_retry_if_saving_history_rolls_back(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    request_id, question_id = await create_chat_request(111, "voice", "Вопрос")
    await conn.execute("ALTER TABLE chat_messages ADD CHECK (text <> 'Сбой при сохранении')")

    with pytest.raises(asyncpg.CheckViolationError):
        await record_chat_reply(111, request_id, "Сбой при сохранении")

    saved = await record_chat_reply(111, request_id, "Ответ")
    assert saved.origin == "voice"
    assert saved.user_message_id == question_id
    assert saved.assistant_message_id is not None
    assert await record_chat_reply(111, request_id, "Повтор ответа") is None
    assert [row["text"] for row in await db.get_recent_chat_messages(111)] == ["Вопрос", "Ответ"]
