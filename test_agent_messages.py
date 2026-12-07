import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import db
import db_migrations
import eva_engine
import eva_ws
from chat_state import create_chat_request
from eva_engine import handle_chat_result, handle_confirm_request
from eva_agent_registry import register_agent, unregister_agent, notify_app, notify_agent_reminder
from test_postgres_maintenance import migration_postgres, postgres


class FakeBot:
    def __init__(self):
        self.sent = []
        self.edit_message_reply_markup = AsyncMock()

    async def send_message(self, chat_id, text, **kw):
        self.sent.append({"chat_id": chat_id, "text": text, "kw": kw})
        return SimpleNamespace(message_id=100 + len(self.sent))

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self.sent.append({"chat_id": chat_id, "photo": photo, "caption": caption, "kw": kw})


@pytest.mark.asyncio
async def test_chat_result_after_websocket_reconnect_reaches_telegram_and_history_once(migration_postgres, monkeypatch):
    await db_migrations.apply_migrations(migration_postgres)
    await db.add_user(111, status="approved", role="owner")
    monkeypatch.setattr(eva_engine, "search_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(eva_ws, "EVA_AGENT_SECRET", "test-agents")
    bot = FakeBot()
    headers = {"X-Eva-Agent-Secret": "test-agents", "X-Eva-Owner-Id": "111"}

    def app():
        application = web.Application()
        application["bot"] = bot
        application.router.add_get("/ws/eva", eva_ws.eva_ws_handler)
        return application

    async with TestClient(TestServer(app())) as client:
        async with client.ws_connect("/ws/eva", headers=headers) as ws:
            assert (await ws.receive_json(timeout=2))["type"] == "chat_history"
            await ws.send_json({"type": "chat", "text": "привет"})
            question = await ws.receive_json(timeout=2)
            assert question["type"] == "chat_message" and question["role"] == "user"
            request = await ws.receive_json(timeout=2)
            assert request["type"] == "chat" and request["history"] == []

    result = {"type": "chat_result", "message_id": request["message_id"], "kind": "answer", "text": "Привет!"}
    async with TestClient(TestServer(app())) as client:
        async with client.ws_connect("/ws/eva", headers=headers) as ws:
            assert (await ws.receive_json(timeout=2))["type"] == "chat_history"
            await ws.send_json(result)
            answer = await ws.receive_json(timeout=2)
            assert answer["type"] == "chat_message" and answer["role"] == "assistant"
            await ws.send_json(result)

    assert bot.sent == [{"chat_id": 111, "text": "Привет!", "kw": {}}]
    bot.edit_message_reply_markup.assert_awaited_once()
    keyboard = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
    assert keyboard.inline_keyboard[0][0].callback_data == f"forget:{question['id']}:{answer['id']}"
    rows = await migration_postgres.fetch("SELECT role, text, tg_chat_id, tg_message_id FROM chat_messages ORDER BY id")
    assert [tuple(row.values()) for row in rows] == [
        ("user", "привет", None, None),
        ("assistant", "Привет!", 111, 101),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["answer", "error"])
async def test_chat_reply_is_not_sent_twice_after_telegram_timeout(migration_postgres, kind):
    await db_migrations.apply_migrations(migration_postgres)
    message_id, _ = await create_chat_request(111, "telegram", "Привет", 33)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError()))
    result = {"type": "chat_result", "message_id": message_id, "kind": kind, "text": "Ответ агента"}

    await handle_chat_result(bot, 111, result)
    await handle_chat_result(bot, 111, result)

    bot.send_message.assert_awaited_once()
    history = await db.get_recent_chat_messages(111)
    assert [row["role"] for row in history] == (["user", "assistant"] if kind == "answer" else ["user"])


@pytest.mark.asyncio
async def test_confirm_request_creates_command_with_buttons(monkeypatch):
    bot = FakeBot()

    add_command = AsyncMock(return_value=999)
    get_text = AsyncMock(return_value="Удали заметку")
    monkeypatch.setattr(db, "add_eva_command", add_command)
    monkeypatch.setattr(eva_engine, "get_chat_request_text", get_text)

    await handle_confirm_request(
        bot, 111,
        {
            "type": "confirm_request",
            "message_id": 424242,
            "local_steps": [{"action": "delete_file", "params": {"path": "notes.txt"}, "description": "Ева удалит файл «notes.txt»."}],
        },
    )
    get_text.assert_awaited_once_with(111, 424242)
    assert add_command.await_args.args == (111, "Удали заметку")
    assert add_command.await_args.kwargs["status"] == "awaiting_confirmation"
    assert any(s["chat_id"] == 111 and s["kw"].get("reply_markup") for s in bot.sent)


class FakeWS:
    def __init__(self):
        self.sent = []
    async def send_str(self, s):
        self.sent.append(s)


@pytest.mark.asyncio
async def test_chat_request_failure_uses_existing_system_message(monkeypatch):
    monkeypatch.setattr(eva_engine, "search_memory", AsyncMock(return_value=[]))
    monkeypatch.setattr(eva_engine, "load_history_for_agent", AsyncMock(return_value=[]))
    monkeypatch.setattr(eva_engine, "create_chat_request", AsyncMock(side_effect=RuntimeError("База недоступна")))
    ws = FakeWS()

    await eva_ws._handle_agent_message('{"type":"chat","text":"привет"}', FakeBot(), "p1", ws, owner_id=111)

    assert [json.loads(payload) for payload in ws.sent] == [
        {"type": "chat_echo", "role": "system", "text": eva_engine.CHAT_REQUEST_ERROR},
    ]


@pytest.mark.asyncio
async def test_notify_app_sends_chat_echo():
    ws = FakeWS()
    register_agent("p1", ws, owner_id=111)
    ok = await notify_app(111, "eva", "готово")
    assert ok and '"role": "eva"' in ws.sent[0]
    unregister_agent("p1")


@pytest.mark.asyncio
async def test_notify_agent_reminder_offline_is_false():
    ok = await notify_agent_reminder(99999, "вынести мусор")
    assert ok is False


@pytest.mark.asyncio
async def test_notify_agent_reminder_online_sends_reminder_payload():
    ws = FakeWS()
    register_agent("p1", ws, owner_id=111)
    try:
        ok = await notify_agent_reminder(111, "вынести мусор")
        import json
        sent = json.loads(ws.sent[0])
        assert ok is True
        assert sent == {"type": "reminder", "text": "вынести мусор"}
    finally:
        unregister_agent("p1")


@pytest.mark.asyncio
async def test_agent_notify_sends_telegram_to_owner():
    from eva_ws import _handle_agent_message
    bot = FakeBot()
    ws = FakeWS()
    register_agent("p1", ws, owner_id=111)
    try:
        await _handle_agent_message(
            '{"type": "agent_notify", "text": "курс доллара обновился"}', bot, "p1", ws, owner_id=111,
        )
        assert any(s["chat_id"] == 111 and "курс доллара" in s["text"] for s in bot.sent)
    finally:
        unregister_agent("p1")
