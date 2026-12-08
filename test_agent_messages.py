import json
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock

import asyncpg
import pytest
from aiogram.exceptions import TelegramRetryAfter
from aiogram.methods import SendMessage
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import db
import db_migrations
import eva_engine
import eva_ws
from chat_state import (
    ChatReply, cleanup_telegram_deliveries, create_chat_request, record_chat_reply, take_telegram_delivery,
)
from eva_engine import handle_chat_result, handle_confirm_request
from eva_agent_registry import register_agent, unregister_agent, notify_app, notify_agent_reminder
from telegram_delivery import dispatch_pending_telegram_replies
from test_postgres_maintenance import migration_postgres, postgres


class FakeBot:
    def __init__(self):
        self.sent = []
        self.edit_message_reply_markup = AsyncMock()

    async def send_message(self, chat_id, text, **kw):
        self.sent.append({"chat_id": chat_id, "text": text, "kw": kw})
        return SimpleNamespace(message_id=100 + len(self.sent), date=datetime.now(timezone.utc))

    async def send_photo(self, chat_id, photo, caption=None, **kw):
        self.sent.append({"chat_id": chat_id, "photo": photo, "caption": caption, "kw": kw})
        return SimpleNamespace(message_id=100 + len(self.sent), date=datetime.now(timezone.utc))


@pytest.mark.asyncio
@pytest.mark.parametrize(("origin", "image_base64"), [("app", None), ("app", "aW1hZ2U="), ("telegram", None)])
async def test_chat_result_reaches_expected_channels_once_after_reconnect(
    migration_postgres, monkeypatch, origin, image_base64,
):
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
            if origin == "app":
                await ws.send_json({"type": "chat", "text": "привет"})
            else:
                await eva_engine.relay_to_agent(bot, 111, "привет", AsyncMock(), "telegram", 33)
            question = await ws.receive_json(timeout=2)
            assert question["type"] == "chat_message" and question["role"] == "user"
            request = await ws.receive_json(timeout=2)
            assert request["type"] == "chat" and request["origin"] == origin and request["history"] == []

    result = {"type": "chat_result", "message_id": request["message_id"], "kind": "answer", "text": "Привет!"}
    if image_base64:
        result["image_base64"] = image_base64
    async with TestClient(TestServer(app())) as client:
        async with client.ws_connect("/ws/eva", headers=headers) as ws:
            assert (await ws.receive_json(timeout=2))["type"] == "chat_history"
            await ws.send_json(result)
            answer = await ws.receive_json(timeout=2)
            assert answer["type"] == "chat_message" and answer["role"] == "assistant" and answer["text"] == "Привет!"
            if image_base64:
                assert await ws.receive_json(timeout=2) == {
                    "type": "chat_echo", "role": "system", "text": "Скриншот отправлен в Telegram.",
                }
            await ws.send_json(result)

    sent_to_telegram = origin == "telegram" or bool(image_base64)
    if sent_to_telegram:
        assert len(bot.sent) == 1
        assert bot.sent[0]["chat_id"] == 111
        if image_base64:
            assert bot.sent[0]["photo"].data == b"image"
            assert bot.sent[0]["caption"] == "Привет!"
        else:
            assert bot.sent[0]["text"] == "Привет!"
        bot.edit_message_reply_markup.assert_awaited_once()
        keyboard = bot.edit_message_reply_markup.await_args.kwargs["reply_markup"]
        assert keyboard.inline_keyboard[0][0].callback_data == f"forget:{question['id']}:{answer['id']}"
    else:
        assert bot.sent == []
        bot.edit_message_reply_markup.assert_not_awaited()

    rows = await migration_postgres.fetch("SELECT role, text, tg_chat_id, tg_message_id FROM chat_messages ORDER BY id")
    assert [tuple(row.values()) for row in rows] == [
        ("user", "привет", 111 if origin == "telegram" else None, 33 if origin == "telegram" else None),
        ("assistant", "Привет!", 111 if sent_to_telegram else None, 101 if sent_to_telegram else None),
    ]


@pytest.mark.asyncio
@pytest.mark.parametrize(("kind", "text", "notice"), [
    ("error", "Модель недоступна.", "⚠️ Модель недоступна."),
    ("answer", " ", "⚠️ Ева вернула пустой ответ. Попробуй ещё раз."),
])
async def test_app_chat_result_without_reply_shows_notice_once(monkeypatch, kind, text, notice):
    record_reply = AsyncMock(side_effect=[ChatReply("app", 1, None), None])
    monkeypatch.setattr(eva_engine, "record_chat_reply", record_reply)
    bot = FakeBot()
    ws = FakeWS()
    result = {"type": "chat_result", "message_id": 424242, "kind": kind, "text": text}

    register_agent("test_app_chat", ws, 111)
    try:
        await handle_chat_result(bot, 111, result)
        await handle_chat_result(bot, 111, result)
    finally:
        unregister_agent("test_app_chat")

    assert [json.loads(payload) for payload in ws.sent] == [{"type": "chat_echo", "role": "system", "text": notice}]
    assert record_reply.await_count == 2
    shown_text = f"⚠️ {text}" if kind == "error" else text
    record_reply.assert_awaited_with(111, 424242, None, telegram_text=shown_text, image_base64=None)
    assert bot.sent == []


@pytest.mark.asyncio
@pytest.mark.parametrize("kind", ["answer", "error"])
async def test_chat_reply_is_not_sent_twice_after_telegram_timeout(migration_postgres, kind):
    await db_migrations.apply_migrations(migration_postgres)
    message_id, _ = await create_chat_request(111, "telegram", "Привет", 33)
    bot = SimpleNamespace(send_message=AsyncMock(side_effect=TimeoutError()))
    result = {"type": "chat_result", "message_id": message_id, "kind": kind, "text": "Ответ агента"}

    await handle_chat_result(bot, 111, result)
    await handle_chat_result(bot, 111, result)
    await dispatch_pending_telegram_replies(bot)

    bot.send_message.assert_awaited_once()
    assert await migration_postgres.fetchval(
        "SELECT status FROM agent_telegram_deliveries WHERE request_id = $1", message_id,
    ) == "unknown"
    history = await db.get_recent_chat_messages(111)
    assert [row["role"] for row in history] == (["user", "assistant"] if kind == "answer" else ["user"])


@pytest.mark.asyncio
async def test_worker_recovers_committed_reply_that_was_never_sent(migration_postgres):
    await db_migrations.apply_migrations(migration_postgres)
    request_id, _ = await create_chat_request(111, "telegram", "Привет", 33)
    saved = await record_chat_reply(111, request_id, "Ответ", telegram_text="Ответ")
    assert saved.telegram_queued

    bot = FakeBot()
    await dispatch_pending_telegram_replies(bot)
    await dispatch_pending_telegram_replies(bot)

    assert bot.sent == [{"chat_id": 111, "text": "Ответ", "kw": {}}]
    bot.edit_message_reply_markup.assert_awaited_once()
    row = await migration_postgres.fetchrow("""
        SELECT delivery.status, delivery.text, reply.tg_message_id
        FROM agent_telegram_deliveries AS delivery
        JOIN chat_messages AS reply ON reply.id = delivery.assistant_message_id
        WHERE delivery.request_id = $1
    """, request_id)
    assert tuple(row.values()) == ("sent", None, 101)


@pytest.mark.asyncio
async def test_reply_and_delivery_roll_back_together_when_enqueuing_fails(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    request_id, _ = await create_chat_request(111, "telegram", "Привет", 33)
    await conn.execute("ALTER TABLE agent_telegram_deliveries ADD CHECK (text <> 'Сбой')")

    with pytest.raises(asyncpg.CheckViolationError):
        await record_chat_reply(111, request_id, "Ответ", telegram_text="Сбой")

    history = await db.get_recent_chat_messages(111)
    assert [row["role"] for row in history] == ["user"]
    assert await take_telegram_delivery(request_id) is None
    saved = await record_chat_reply(111, request_id, "Ответ", telegram_text="Ответ")
    assert saved.telegram_queued


@pytest.mark.asyncio
async def test_worker_retries_rate_limited_reply_when_due(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    request_id, _ = await create_chat_request(111, "telegram", "Привет", 33)
    bot = FakeBot()
    bot.send_message = AsyncMock(side_effect=[
        TelegramRetryAfter(method=SendMessage(chat_id=111, text="Ответ"), message="Flood", retry_after=7),
        SimpleNamespace(message_id=101, date=await conn.fetchval("SELECT now()")),
    ])
    await handle_chat_result(bot, 111, {
        "type": "chat_result", "message_id": request_id, "kind": "answer", "text": "Ответ",
    })
    await dispatch_pending_telegram_replies(bot)
    bot.send_message.assert_awaited_once()
    assert await conn.fetchval("""
        SELECT status = 'queued' AND next_attempt_at = now() + INTERVAL '7 seconds'
        FROM agent_telegram_deliveries WHERE request_id = $1
    """, request_id)

    await conn.execute("UPDATE agent_telegram_deliveries SET next_attempt_at = now() WHERE request_id = $1", request_id)
    await dispatch_pending_telegram_replies(bot)
    await dispatch_pending_telegram_replies(bot)
    assert bot.send_message.await_count == 2
    bot.edit_message_reply_markup.assert_awaited_once()
    assert await conn.fetchval("SELECT status FROM agent_telegram_deliveries WHERE request_id = $1", request_id) == "sent"


@pytest.mark.asyncio
async def test_interrupted_screenshot_is_not_resent_and_payload_is_erased(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    request_id, _ = await create_chat_request(111, "app", "Скриншот")
    await record_chat_reply(111, request_id, "Готово", telegram_text="Готово", image_base64="aW1hZ2U=")
    attempt = await take_telegram_delivery(request_id)
    assert attempt.image_base64 == "aW1hZ2U="
    await conn.execute("""
        UPDATE agent_telegram_deliveries SET started_at = now() - INTERVAL '6 minutes' WHERE request_id = $1
    """, request_id)

    bot = FakeBot()
    await cleanup_telegram_deliveries()
    await dispatch_pending_telegram_replies(bot)

    assert bot.sent == []
    row = await conn.fetchrow(
        "SELECT status, text, image_base64 FROM agent_telegram_deliveries WHERE request_id = $1", request_id,
    )
    assert tuple(row.values()) == ("unknown", None, None)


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
