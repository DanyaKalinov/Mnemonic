import asyncio

import pytest
from aiogram import Bot, Dispatcher
from aiohttp import web
from aiohttp.test_utils import TestClient, TestServer

import db
import db_migrations
import service_health
from chat_state import create_chat_request, record_chat_reply
from test_cleanup_loop import server
from test_postgres_maintenance import migration_postgres, postgres


@pytest.mark.asyncio
async def test_server_exposes_liveness_and_readiness_with_running_workers(migration_postgres, server):
    await db_migrations.apply_migrations(migration_postgres)
    app = server.create_app(Bot(token="123456:test"), Dispatcher())

    async with TestClient(TestServer(app)) as client:
        response = await client.get("/health")
        assert response.status == 200 and await response.text() == "ok"

        response = await client.get("/ready")
        assert response.status == 200
        assert response.headers["Cache-Control"] == "no-store"
        assert await response.json() == {
            "status": "ready",
            "checks": {
                "database": True,
                "webhook_worker": True,
                "delivery_worker": True,
                "deletion_worker": True,
                "webhook_queue": True,
                "delivery_queue": True,
                "deletion_queue": True,
            },
        }


@pytest.mark.asyncio
@pytest.mark.parametrize("timeout", [False, True])
async def test_readiness_returns_503_for_database_failure_or_timeout(server, monkeypatch, timeout):
    async def unavailable(bot_id):
        if timeout:
            await asyncio.Event().wait()
        raise RuntimeError("Внутренние параметры подключения")

    monkeypatch.setattr(service_health, "_check_queue_delays", unavailable)
    monkeypatch.setattr(service_health, "READY_DB_TIMEOUT_SECONDS", 0.01)
    app = web.Application()
    app.router.add_get("/health", server.health)
    service_health.register_readiness_route(
        app, 123456, webhook_running=lambda: True, delivery_running=lambda: True, deletion_running=lambda: True,
    )

    async with TestClient(TestServer(app)) as client:
        response = await client.get("/ready")
        assert response.status == 503
        assert await response.json() == {
            "status": "unavailable",
            "checks": {
                "database": False,
                "webhook_worker": True,
                "delivery_worker": True,
                "deletion_worker": True,
                "webhook_queue": None,
                "delivery_queue": None,
                "deletion_queue": None,
            },
        }
        response = await client.get("/health")
        assert response.status == 200 and await response.text() == "ok"


@pytest.mark.asyncio
@pytest.mark.parametrize("worker", ["webhook", "delivery", "deletion"])
async def test_stopped_queue_worker_marks_readiness_unavailable(migration_postgres, worker):
    await db_migrations.apply_migrations(migration_postgres)
    app = web.Application()
    service_health.register_readiness_route(
        app, 123456, webhook_running=lambda: worker != "webhook", delivery_running=lambda: worker != "delivery",
        deletion_running=lambda: worker != "deletion",
    )

    async with TestClient(TestServer(app)) as client:
        response = await client.get("/ready")
        assert response.status == 503
        checks = (await response.json())["checks"]
        assert [name for name, result in checks.items() if not result] == [f"{worker}_worker"]


@pytest.mark.asyncio
async def test_readiness_reports_overdue_work_and_ignores_scheduled_retries(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    await db.enqueue_telegram_webhook_update(123456, 1, '{"update_id":1}')
    await db.enqueue_telegram_webhook_update(654321, 1, '{"update_id":1}')
    await conn.execute("""
        UPDATE telegram_webhook_updates SET received_at = now() - INTERVAL '7 minutes';
        UPDATE telegram_webhook_updates SET processing_until = now() + INTERVAL '1 minute'
        WHERE bot_id = 123456;
    """)
    request_id, _ = await create_chat_request(111, "telegram", "Вопрос", 33)
    await record_chat_reply(111, request_id, "Ответ", telegram_text="Ответ")
    await conn.execute("""
        UPDATE agent_telegram_deliveries SET next_attempt_at = now() + INTERVAL '1 minute' WHERE request_id = $1
    """, request_id)
    app = web.Application()
    service_health.register_readiness_route(
        app, 123456, webhook_running=lambda: True, delivery_running=lambda: True, deletion_running=lambda: True,
    )

    async with TestClient(TestServer(app)) as client:
        assert (await client.get("/ready")).status == 200
        await conn.execute("""
            UPDATE telegram_webhook_updates SET processing_until = now() - INTERVAL '1 second'
            WHERE bot_id = 123456
        """)
        response = await client.get("/ready")
        assert response.status == 503
        assert (await response.json())["checks"]["webhook_queue"] is False

        await conn.execute("""
            UPDATE telegram_webhook_updates SET received_at = now() WHERE bot_id = 123456;
            UPDATE agent_telegram_deliveries SET next_attempt_at = now() - INTERVAL '3 minutes';
        """)
        response = await client.get("/ready")
        assert response.status == 503
        checks = (await response.json())["checks"]
        assert checks["webhook_queue"] is True
        assert checks["delivery_queue"] is False
        assert checks["deletion_queue"] is True
        await conn.execute("""
            INSERT INTO telegram_copy_deletions (owner_id, message_id, next_attempt_at, expires_at)
            VALUES (111, 101, now() - INTERVAL '3 minutes', now() + INTERVAL '1 hour')
        """)
        response = await client.get("/ready")
        assert response.status == 503
        assert (await response.json())["checks"]["deletion_queue"] is False
