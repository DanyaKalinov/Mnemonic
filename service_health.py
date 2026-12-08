"""Проверка готовности сервера принимать и обрабатывать события."""

import asyncio
import logging
from collections.abc import Callable

from aiohttp import web

from db import TELEGRAM_WEBHOOK_UPDATE_KEEP_HOURS, get_pool


logger = logging.getLogger(__name__)
READY_DB_TIMEOUT_SECONDS = 2
WEBHOOK_READY_DELAY_SECONDS = 6 * 60
DELIVERY_READY_DELAY_SECONDS = 2 * 60


async def _check_queue_delays(bot_id: int) -> tuple[bool, bool, bool]:
    async with get_pool().acquire() as conn:
        delays = await conn.fetchrow("""
            SELECT EXISTS (
                SELECT 1 FROM telegram_webhook_updates
                WHERE bot_id = $1 AND payload IS NOT NULL AND started_at IS NULL
                    AND received_at >= now() - make_interval(hours => $2)
                    AND received_at < now() - make_interval(secs => $3)
                    AND (processing_until IS NULL OR processing_until <= now())
            ) AS webhook_delayed,
            EXISTS (
                SELECT 1 FROM agent_telegram_deliveries
                WHERE status = 'queued' AND expires_at > now()
                    AND next_attempt_at < now() - make_interval(secs => $4)
            ) AS delivery_delayed,
            EXISTS (
                SELECT 1 FROM telegram_copy_deletions
                WHERE expires_at > now() AND next_attempt_at < now() - make_interval(secs => $4)
            ) AS deletion_delayed
        """, bot_id, TELEGRAM_WEBHOOK_UPDATE_KEEP_HOURS, WEBHOOK_READY_DELAY_SECONDS, DELIVERY_READY_DELAY_SECONDS)
    return delays["webhook_delayed"], delays["delivery_delayed"], delays["deletion_delayed"]


def register_readiness_route(
    app: web.Application, bot_id: int, *,
    webhook_running: Callable[[], bool], delivery_running: Callable[[], bool], deletion_running: Callable[[], bool],
) -> None:
    last_failures: tuple[str, ...] = ()

    async def ready(_request: web.Request) -> web.Response:
        nonlocal last_failures
        checks: dict[str, bool | None] = {
            "database": False,
            "webhook_worker": webhook_running(),
            "delivery_worker": delivery_running(),
            "deletion_worker": deletion_running(),
            "webhook_queue": None,
            "delivery_queue": None,
            "deletion_queue": None,
        }
        try:
            async with asyncio.timeout(READY_DB_TIMEOUT_SECONDS):
                webhook_delayed, delivery_delayed, deletion_delayed = await _check_queue_delays(bot_id)
        except Exception:
            # Публичная проверка не раскрывает детали подключения или событий.
            pass
        else:
            checks["database"] = True
            checks["webhook_queue"] = not webhook_delayed
            checks["delivery_queue"] = not delivery_delayed
            checks["deletion_queue"] = not deletion_delayed

        failures = tuple(name for name, result in checks.items() if result is False)
        if failures != last_failures:
            if failures:
                logger.warning("Сервер не готов: %s", ", ".join(failures))
            else:
                logger.info("Готовность сервера восстановлена")
            last_failures = failures

        return web.json_response(
            {"status": "unavailable" if failures else "ready", "checks": checks},
            status=503 if failures else 200,
            headers={"Cache-Control": "no-store"},
        )

    app.router.add_get("/ready", ready)
