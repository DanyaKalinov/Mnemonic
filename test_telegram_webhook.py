import asyncio
import json
from contextlib import asynccontextmanager
from unittest.mock import AsyncMock

import pytest
from aiogram import Bot, Dispatcher
from aiogram.client.session.aiohttp import AiohttpSession
from aiogram.fsm.state import State
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import db
import db_migrations
import telegram_webhook
from fsm_storage import PostgresStorage
from telegram_webhook import TelegramWebhookHandler
from test_postgres_maintenance import migration_postgres, postgres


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
async def webhook_client(dispatcher, *, session=None, start_queue=True):
    app = web.Application()
    webhook = TelegramWebhookHandler(
        dispatcher=dispatcher, bot=Bot(token="123456:test", session=session), secret_token="test-secret",
    )
    webhook.register(app, path="/webhook")
    if start_queue:
        app.on_startup.append(webhook.start_queue)
    async with TestClient(TestServer(app)) as client:
        yield client


@pytest.mark.asyncio
async def test_webhook_dispatches_message_without_session_json_loader(migration_postgres):
    await db_migrations.apply_migrations(migration_postgres)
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

    row = await migration_postgres.fetchrow("""
        SELECT payload, finished_at FROM telegram_webhook_updates WHERE bot_id = 123456 AND update_id = 102
    """)
    assert row["payload"] is None
    assert row["finished_at"] is not None


@pytest.mark.asyncio
async def test_duplicate_callback_during_handling_and_after_restart_only_toggles_once(migration_postgres):
    await db_migrations.apply_migrations(migration_postgres)
    await db.add_single_task(11, "Пример задачи")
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
        assert await migration_postgres.fetchval("SELECT status FROM tasks WHERE id = 1") == "completed"
    finally:
        release.set()


@pytest.mark.asyncio
async def test_two_workers_preserve_user_event_order_without_blocking_other_users(migration_postgres):
    await db_migrations.apply_migrations(migration_postgres)
    entered, release, other_handled, text_handled = (asyncio.Event() for _ in range(4))
    waiting_for_text = State("waiting_for_task_text", group_name="TestTasks")
    seen_states = []

    async def open_task_input(callback, state):
        entered.set()
        await release.wait()
        await state.set_state(waiting_for_text)

    async def record_text(message, raw_state):
        if message.from_user.id == 22:
            other_handled.set()
        else:
            seen_states.append(raw_state)
            text_handled.set()

    def message_update(update_id, user_id):
        return {
            "update_id": update_id,
            "message": {
                "message_id": update_id,
                "date": 1,
                "chat": {"id": user_id, "type": "private"},
                "from": {"id": user_id, "is_bot": False, "first_name": "Test"},
                "text": "Текст задачи",
            },
        }

    first = Dispatcher(storage=PostgresStorage())
    second = Dispatcher(storage=PostgresStorage())
    for dispatcher in (first, second):
        dispatcher.callback_query.register(open_task_input)
        dispatcher.message.register(record_text)

    callback = {
        "update_id": 101,
        "callback_query": {
            **CALLBACK["callback_query"],
            "data": "taskdash_add",
            "message": message_update(100, 11)["message"],
        },
    }
    async with webhook_client(first) as first_client:
        response = await first_client.post("/webhook", json=callback, headers=SECRET_HEADER)
        assert response.status == 200
        await asyncio.wait_for(entered.wait(), timeout=2)
        async with webhook_client(second) as second_client:
            try:
                for payload in (message_update(102, 11), message_update(103, 22)):
                    response = await second_client.post("/webhook", json=payload, headers=SECRET_HEADER)
                    assert response.status == 200
                await asyncio.wait_for(other_handled.wait(), timeout=2)
                async with db.get_pool().acquire() as conn:
                    assert await conn.fetchval(
                        "SELECT started_at IS NULL FROM telegram_webhook_updates WHERE update_id = 102"
                    )
            finally:
                release.set()
            await asyncio.wait_for(text_handled.wait(), timeout=2)

    assert seen_states == [waiting_for_text.state]


@pytest.mark.asyncio
async def test_database_failure_returns_503_and_later_delivery_is_processed(migration_postgres, monkeypatch):
    await db_migrations.apply_migrations(migration_postgres)
    attempts = AsyncMock(side_effect=[TimeoutError("База недоступна"), None])

    async def enqueue(bot_id, update_id, body, *, user_id):
        await attempts(bot_id, update_id, body, user_id=user_id)
        return await db.enqueue_telegram_webhook_update(bot_id, update_id, body, user_id=user_id)

    monkeypatch.setattr(telegram_webhook, "enqueue_telegram_webhook_update", enqueue)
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

    assert attempts.await_count == 2
    for args in attempts.await_args_list:
        assert args.args[:2] == (123456, 101)
        assert json.loads(args.args[2]) == CALLBACK
        assert args.kwargs == {"user_id": 11}


@pytest.mark.asyncio
async def test_rejects_bad_secret_and_invalid_update_before_claim(monkeypatch):
    enqueue = AsyncMock()
    monkeypatch.setattr(telegram_webhook, "enqueue_telegram_webhook_update", enqueue)
    async with webhook_client(Dispatcher(), start_queue=False) as client:
        response = await client.post("/webhook", json=CALLBACK)
        assert response.status == 401
        response = await client.post("/webhook", headers=SECRET_HEADER, data="{")
        assert response.status == 400
        for payload in ({}, {"update_id": True}, {"update_id": 2**63}, {"update_id": 101, "message": {}}):
            response = await client.post("/webhook", json=payload, headers=SECRET_HEADER)
            assert response.status == 400

    enqueue.assert_not_awaited()


@pytest.mark.asyncio
async def test_restart_recovers_reserved_event_without_telegram_resending(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    async with webhook_client(Dispatcher(), start_queue=False) as initial:
        response = await initial.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
        assert response.status == 200
    abandoned = await db.take_telegram_webhook_update(123456)
    assert abandoned.update_id == 101
    row = await conn.fetchrow("SELECT payload, started_at FROM telegram_webhook_updates WHERE update_id = 101")
    assert json.loads(row["payload"]) == CALLBACK
    assert row["started_at"] is None
    assert await db.take_telegram_webhook_update(123456) is None
    await conn.execute("""
        UPDATE telegram_webhook_updates SET processing_until = now() - INTERVAL '1 second'
        WHERE update_id = 101
    """)
    assert not await db.begin_telegram_webhook_update(123456, abandoned)

    received = asyncio.Event()
    restarted = Dispatcher()

    @restarted.callback_query()
    async def on_callback(callback):
        assert callback.data == CALLBACK["callback_query"]["data"]
        assert not await db.begin_telegram_webhook_update(123456, abandoned)
        await db.finish_telegram_webhook_update(123456, abandoned, completed=False)
        received.set()

    async with webhook_client(restarted):
        await asyncio.wait_for(received.wait(), timeout=2)

    row = await conn.fetchrow("SELECT payload, started_at, finished_at FROM telegram_webhook_updates WHERE update_id = 101")
    assert row["payload"] is None
    assert row["started_at"] is not None
    assert row["finished_at"] is not None


@pytest.mark.asyncio
async def test_interrupted_handler_is_not_replayed_after_restart(migration_postgres, monkeypatch):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    side_effect = asyncio.Event()
    first = Dispatcher()

    @first.callback_query()
    async def begin_action(callback):
        side_effect.set()
        await asyncio.Event().wait()

    with monkeypatch.context() as shutdown:
        shutdown.setattr(telegram_webhook, "QUEUE_SHUTDOWN_GRACE_SECONDS", 0)
        async with webhook_client(first) as client:
            response = await client.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
            assert response.status == 200
            await asyncio.wait_for(side_effect.wait(), timeout=2)

    received = []
    new_event = asyncio.Event()
    second = Dispatcher()

    @second.callback_query()
    async def record(callback):
        received.append(callback.id)
        new_event.set()

    async with webhook_client(second) as client:
        repeated = await client.post("/webhook", json=CALLBACK, headers=SECRET_HEADER)
        assert repeated.status == 200
        fresh = {
            "update_id": 102,
            "callback_query": {**CALLBACK["callback_query"], "id": "callback-2"},
        }
        response = await client.post("/webhook", json=fresh, headers=SECRET_HEADER)
        assert response.status == 200
        await asyncio.wait_for(new_event.wait(), timeout=2)
    assert received == ["callback-2"]
    row = await conn.fetchrow("""
        SELECT payload, started_at, finished_at, processing_until
        FROM telegram_webhook_updates WHERE update_id = 101
    """)
    assert row["payload"] is None
    assert row["started_at"] is not None
    assert row["finished_at"] is None
    assert row["processing_until"] is None
