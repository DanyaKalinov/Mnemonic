import asyncio
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock, call

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import db
import telegram_webhook
from telegram_webhook import TelegramWebhookHandler
from test_postgres_maintenance import postgres


SECRET_HEADER = {"X-Telegram-Bot-Api-Secret-Token": "test-secret"}
CALLBACK = {
    "update_id": 101,
    "callback_query": {
        "id": "callback-1",
        "from": {"id": 11, "is_bot": False, "first_name": "Test"},
        "chat_instance": "test-chat",
        "data": "taskdash_id:1:all",
    },
}


@asynccontextmanager
async def webhook_client(dispatcher, *, session=None):
    app = web.Application()
    TelegramWebhookHandler(
        dispatcher=dispatcher, bot=Bot(token="123456:test", session=session), secret_token="test-secret",
    ).register(app, path="/webhook")
    async with TestClient(TestServer(app)) as client:
        yield client


@pytest.mark.asyncio
async def test_webhook_dispatches_message_without_session_json_loader(monkeypatch):
    claim = AsyncMock(return_value=True)
    monkeypatch.setattr(telegram_webhook, "claim_telegram_webhook_update", claim)
    handled = asyncio.Event()
    dispatcher = Dispatcher()

    @dispatcher.message()
    async def on_message(message):
        assert message.text == "/help"
        handled.set()

    payload = {
        "update_id": 102,
        "message": {
            "message_id": 1,
            "date": 1,
            "chat": {"id": 11, "type": "private"},
            "from": {"id": 11, "is_bot": False, "first_name": "Test"},
            "text": "/help",
        },
    }
    async with webhook_client(dispatcher, session=AiohttpSession(json_loads=None)) as client:
        response = await client.post("/webhook", json=payload, headers=SECRET_HEADER)
        assert response.status == 200 and await response.json() == {}
        await asyncio.wait_for(handled.wait(), timeout=2)

    claim.assert_awaited_once_with(123456, 102)


@pytest.mark.asyncio
async def test_duplicate_callback_during_handling_and_after_restart_only_toggles_once(postgres):
    await db.create_telegram_webhook_updates_table_if_not_exists()
    await postgres.execute("""
        CREATE TEMP TABLE tasks (id BIGINT PRIMARY KEY, user_id BIGINT, status TEXT);
        INSERT INTO tasks VALUES (1, 11, 'pending');
    """)
    started = asyncio.Event()
    release = asyncio.Event()
    completed = asyncio.Event()
    attempts = []

    async def toggle(callback):
        attempts.append(1)
        started.set()
        await release.wait()
        await db.toggle_task_status(user_id=callback.from_user.id, task_id=1)
        completed.set()

    dispatcher = Dispatcher()
    dispatcher.callback_query.register(toggle)
    replacement = Dispatcher()
    replacement.callback_query.register(toggle)
    try:
        async with webhook_client(dispatcher) as first, webhook_client(replacement) as second:
            response = await first.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
            assert response.status == 200 and await response.json() == {}
            await asyncio.wait_for(started.wait(), timeout=2)

            response = await second.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
            assert response.status == 200 and await response.json() == {}
            release.set()
            await asyncio.wait_for(completed.wait(), timeout=2)

        async with webhook_client(replacement) as restarted:
            response = await restarted.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
            assert response.status == 200 and await response.json() == {}
        assert attempts == [1]
        assert await postgres.fetchval("SELECT status FROM tasks WHERE id = 1") == "completed"
    finally:
        release.set()


@pytest.mark.asyncio
async def test_database_failure_returns_503_and_later_delivery_is_processed(monkeypatch):
    claim = AsyncMock(side_effect=[TimeoutError("База недоступна"), True])
    monkeypatch.setattr(telegram_webhook, "claim_telegram_webhook_update", claim)
    handled = asyncio.Event()
    dispatcher = Dispatcher()

    @dispatcher.callback_query()
    async def on_callback(callback):
        handled.set()

    async with webhook_client(dispatcher) as client:
        response = await client.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
        assert response.status == 503
        assert not handled.is_set()

        response = await client.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
        assert response.status == 200
        await asyncio.wait_for(handled.wait(), timeout=2)

    assert claim.await_args_list == [call(123456, 101), call(123456, 101)]


@pytest.mark.asyncio
async def test_rejects_bad_secret_and_invalid_update_before_claim(monkeypatch):
    claim = AsyncMock()
    monkeypatch.setattr(telegram_webhook, "claim_telegram_webhook_update", claim)
    async with webhook_client(Dispatcher()) as client:
        response = await client.post("/webhook", json=CALLBACK)
        assert response.status == 401
        response = await client.post("/webhook", headers=SECRET_HEADER, data="{")
        assert response.status == 400
        for payload in ({}, {"update_id": True}, {"update_id": 2**63}, {"update_id": 101, "message": {}}):
            response = await client.post("/webhook", json=payload, headers=SECRET_HEADER)
            assert response.status == 400

    claim.assert_not_awaited()
