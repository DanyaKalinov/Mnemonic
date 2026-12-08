import asyncio
import logging
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest


@pytest.fixture
def server(monkeypatch):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "test_secret")
    monkeypatch.setenv("BASE_WEBHOOK_URL", "https://example.invalid")
    import main

    return main


@pytest.mark.asyncio
async def test_cleanup_loop_runs_other_steps_and_retries_after_failure(server, monkeypatch, caplog):
    # Падение одного шага не мешает остальным. После двух проходов отменяем цикл.
    cleanup_commands = AsyncMock(side_effect=[RuntimeError("База недоступна"), 2])
    cleanup_messages = AsyncMock(return_value=3)
    cleanup_fsm = AsyncMock(side_effect=[4, 0])
    cleanup_webhook = AsyncMock(side_effect=[5, 0])
    cleanup_deliveries = AsyncMock(side_effect=[1, 0])
    cleanup_copy_deletions = AsyncMock(side_effect=[2, 0])
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(server, "cleanup_eva_commands", cleanup_commands)
    monkeypatch.setattr(server, "cleanup_chat_messages", cleanup_messages)
    monkeypatch.setattr(server, "cleanup_fsm_states", cleanup_fsm)
    monkeypatch.setattr(server, "cleanup_telegram_webhook_updates", cleanup_webhook)
    monkeypatch.setattr(server, "cleanup_telegram_deliveries", cleanup_deliveries)
    monkeypatch.setattr(server, "cleanup_telegram_copy_deletions", cleanup_copy_deletions)
    monkeypatch.setattr(server, "asyncio", SimpleNamespace(sleep=sleep))

    with caplog.at_level(logging.INFO), pytest.raises(asyncio.CancelledError):
        await server.cleanup_loop()

    assert cleanup_commands.await_count == 2
    assert cleanup_messages.await_count == 2
    assert cleanup_fsm.await_count == 2
    assert cleanup_webhook.await_count == 2
    assert cleanup_deliveries.await_count == 2
    assert cleanup_copy_deletions.await_count == 2
    assert sleep.await_args_list == [call(6 * 60 * 60), call(6 * 60 * 60)]
    assert caplog.messages == [
        "Ошибка очистки БД: eva_commands",
        "Очистка БД: chat_messages -3",
        "Очистка БД: fsm_states -4",
        "Очистка БД: telegram_webhook_updates -5",
        "Очистка БД: agent_telegram_deliveries -1",
        "Очистка БД: telegram_copy_deletions -2",
        "Очистка БД: eva_commands -2",
        "Очистка БД: chat_messages -3",
        "Очистка БД: fsm_states -0",
        "Очистка БД: telegram_webhook_updates -0",
        "Очистка БД: agent_telegram_deliveries -0",
        "Очистка БД: telegram_copy_deletions -0",
    ]


@pytest.mark.asyncio
async def test_reminders_loop_retries_after_due_reminders_read_fails(server, monkeypatch, caplog):
    scheduled_at = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    reminder = {"id": 3, "user_id": 11, "text": "Полить цветы", "notify_at": scheduled_at}
    get_due = AsyncMock(side_effect=[RuntimeError("База недоступна"), [reminder]])
    claim = AsyncMock(return_value=True)
    notify_agent = AsyncMock()
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(server, "get_due_reminders", get_due)
    monkeypatch.setattr(server, "claim_due_reminder", claim)
    monkeypatch.setattr(server, "notify_agent_reminder", notify_agent)
    monkeypatch.setattr(server, "asyncio", SimpleNamespace(sleep=sleep))
    bot = SimpleNamespace(send_message=AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await server.check_reminders(bot)

    assert get_due.await_count == 2
    assert sleep.await_args_list == [call(30), call(30)]
    bot.send_message.assert_awaited_once()
    assert bot.send_message.await_args.args == (11, "⏰ Напоминание: Полить цветы")
    claim.assert_awaited_once_with(3, scheduled_at)
    notify_agent.assert_awaited_once_with(11, "Полить цветы")
    assert "Ошибка цикла напоминаний" in caplog.text


@pytest.mark.asyncio
@pytest.mark.parametrize("failed_step", ["database", "telegram", "agent"])
async def test_reminder_tick_handles_failure_without_resending_claimed_slot(
    server, monkeypatch, caplog, failed_step,
):
    scheduled_at = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    reminder = {"id": 3, "user_id": 11, "text": "Полить цветы", "notify_at": scheduled_at}
    error = RuntimeError("Временная ошибка")
    claim = AsyncMock(side_effect=[error, True] if failed_step == "database" else [True, False])
    notify_agent = AsyncMock(side_effect=error if failed_step == "agent" else None)
    telegram = AsyncMock(side_effect=error if failed_step == "telegram" else None)
    monkeypatch.setattr(server, "get_due_reminders", AsyncMock(return_value=[reminder]))
    monkeypatch.setattr(server, "claim_due_reminder", claim)
    monkeypatch.setattr(server, "notify_agent_reminder", notify_agent)
    bot = SimpleNamespace(send_message=telegram)

    await server._reminders_tick(bot)
    assert telegram.await_count == int(failed_step != "database")
    await server._reminders_tick(bot)

    assert claim.await_args_list == [call(3, scheduled_at), call(3, scheduled_at)]
    telegram.assert_awaited_once()
    assert notify_agent.await_count == int(failed_step != "telegram")
    assert "напоминания 3" in caplog.text


@pytest.mark.asyncio
async def test_digest_loop_retries_reads_and_skips_failed_user(server, monkeypatch, caplog):
    now = datetime(2026, 12, 7, 9, tzinfo=timezone.utc)
    list_approved = AsyncMock(side_effect=[RuntimeError("База недоступна"), [11, 22]])
    get_user = AsyncMock(side_effect=[RuntimeError("Не удалось прочитать пользователя"), {"settings": {}}])
    get_memories = AsyncMock(return_value=[{"text": "Заметка", "created_at": now}])
    summarize = AsyncMock(return_value="Итог дня")
    mark_sent = AsyncMock()
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(server, "datetime", SimpleNamespace(now=lambda tz: now))
    monkeypatch.setattr(server, "list_approved_users", list_approved)
    monkeypatch.setattr(server, "get_user", get_user)
    monkeypatch.setattr(server, "get_recent_memories", get_memories)
    monkeypatch.setattr(server, "summarize_for_digest", summarize)
    monkeypatch.setattr(server, "set_last_digest_at", mark_sent)
    monkeypatch.setattr(server, "asyncio", SimpleNamespace(sleep=sleep))
    bot = SimpleNamespace(send_message=AsyncMock())

    with pytest.raises(asyncio.CancelledError):
        await server.send_daily_digest(bot)

    assert list_approved.await_count == 2
    assert sleep.await_args_list == [call(600), call(600)]
    assert get_user.await_args_list == [call(11), call(22)]
    get_memories.assert_awaited_once_with(22, hours=24)
    bot.send_message.assert_awaited_once_with(22, "📰 Дайджест за день:\n\nИтог дня")
    mark_sent.assert_awaited_once_with(22)
    assert "Ошибка цикла ежедневного дайджеста" in caplog.text
    assert "Не удалось обработать дайджест пользователя 11" in caplog.text


@pytest.mark.asyncio
async def test_startup_keeps_pending_telegram_updates(server, monkeypatch, capsys):
    monkeypatch.setattr(server, "BASE_WEBHOOK_URL", "https://example.invalid/")
    monkeypatch.setattr(server, "WEBHOOK_PATH", "/webhook")
    monkeypatch.setattr(server, "WEBHOOK_SECRET", "test_secret")
    init_db = AsyncMock()
    monkeypatch.setattr(server, "init_db", init_db)
    monkeypatch.setattr(server, "set_default_commands", AsyncMock())
    monkeypatch.setattr(server, "list_approved_users", AsyncMock(return_value=[]))
    monkeypatch.setattr(server, "get_user", AsyncMock(return_value=None))
    monkeypatch.setattr(server, "sync_commands_for_user", AsyncMock())
    url = "https://example.invalid/webhook"
    bot = SimpleNamespace(
        set_webhook=AsyncMock(),
        get_webhook_info=AsyncMock(return_value=SimpleNamespace(
            url=url, last_error_message=None, pending_update_count=4,
        )),
    )

    await server.on_startup(bot)

    init_db.assert_awaited_once_with()
    bot.set_webhook.assert_awaited_once_with(
        url=url, secret_token="test_secret", drop_pending_updates=False, max_connections=1,
    )
    assert "Событий Telegram в очереди: 4" in capsys.readouterr().out
