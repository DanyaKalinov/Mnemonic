import asyncio
import logging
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
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(server, "cleanup_eva_commands", cleanup_commands)
    monkeypatch.setattr(server, "cleanup_chat_messages", cleanup_messages)
    monkeypatch.setattr(server, "cleanup_fsm_states", cleanup_fsm)
    monkeypatch.setattr(server, "cleanup_telegram_webhook_updates", cleanup_webhook)
    monkeypatch.setattr(server, "asyncio", SimpleNamespace(sleep=sleep))

    with caplog.at_level(logging.INFO), pytest.raises(asyncio.CancelledError):
        await server.cleanup_loop()

    assert cleanup_commands.await_count == 2
    assert cleanup_messages.await_count == 2
    assert cleanup_fsm.await_count == 2
    assert cleanup_webhook.await_count == 2
    assert sleep.await_args_list == [call(6 * 60 * 60), call(6 * 60 * 60)]
    assert caplog.messages == [
        "Ошибка очистки БД: eva_commands",
        "Очистка БД: chat_messages -3",
        "Очистка БД: fsm_states -4",
        "Очистка БД: telegram_webhook_updates -5",
        "Очистка БД: eva_commands -2",
        "Очистка БД: chat_messages -3",
        "Очистка БД: fsm_states -0",
        "Очистка БД: telegram_webhook_updates -0",
    ]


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
        url=url, secret_token="test_secret", drop_pending_updates=False,
    )
    assert "Событий Telegram в очереди: 4" in capsys.readouterr().out
