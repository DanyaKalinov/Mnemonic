import asyncio
import logging
from types import SimpleNamespace
from unittest.mock import AsyncMock, call

import pytest


@pytest.mark.asyncio
async def test_cleanup_loop_logs_failure_and_retries(monkeypatch, caplog):
    monkeypatch.setenv("TELEGRAM_WEBHOOK_SECRET", "test_secret")
    monkeypatch.setenv("BASE_WEBHOOK_URL", "https://example.invalid")
    import main

    # Первый проход падает, второй завершается, затем отменяем фоновую задачу.
    cleanup_commands = AsyncMock(side_effect=[RuntimeError("База недоступна"), 2])
    cleanup_messages = AsyncMock(return_value=3)
    sleep = AsyncMock(side_effect=[None, asyncio.CancelledError])
    monkeypatch.setattr(main, "cleanup_eva_commands", cleanup_commands)
    monkeypatch.setattr(main, "cleanup_chat_messages", cleanup_messages)
    monkeypatch.setattr(main, "asyncio", SimpleNamespace(sleep=sleep))

    with caplog.at_level(logging.INFO), pytest.raises(asyncio.CancelledError):
        await main.cleanup_loop()

    assert cleanup_commands.await_count == 2
    cleanup_messages.assert_awaited_once_with()
    assert sleep.await_args_list == [call(6 * 60 * 60), call(6 * 60 * 60)]
    assert "Ошибка цикла очистки БД: База недоступна" in caplog.messages
    assert "Очистка БД: eva_commands -2, chat_messages -3" in caplog.messages
