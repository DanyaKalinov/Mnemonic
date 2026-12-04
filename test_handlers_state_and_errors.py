"""Тесты этапа 1: выход из состояния по команде и ошибки в истории handle_text."""
import asyncio
from datetime import datetime, timezone
from unittest.mock import AsyncMock, MagicMock

import pytest
from aiogram.dispatcher.event.bases import SkipHandler
from aiogram.exceptions import TelegramBadRequest
from aiogram.methods import DeleteMessages
from aiogram.types import Message

from db import ChatDeletion

import handlers


def test_команда_сбрасывает_состояние_и_пропускается_дальше():
    state = MagicMock()
    state.clear = AsyncMock()
    message = MagicMock()

    with pytest.raises(SkipHandler):
        asyncio.run(handlers.reset_state_on_command(message, state))

    state.clear.assert_awaited_once()


def _подготовить_handle_text(monkeypatch, answer: str):
    """Заглушки для офлайн-ветки handle_text. Возвращает (message, state, sent, save_exchange)."""
    sent = MagicMock(message_id=11)
    sent.edit_reply_markup = AsyncMock()
    sent.delete = AsyncMock()

    message = MagicMock()
    message.from_user.id = 1
    message.chat.id = 1
    message.message_id = 10
    message.text = "расскажи анекдот"
    message.answer = AsyncMock(return_value=sent)

    state = MagicMock()
    state.get_state = AsyncMock(return_value=None)

    save_exchange = AsyncMock(return_value=(100, 101))
    monkeypatch.setattr(handlers, "save_chat_exchange", save_exchange)
    monkeypatch.setattr(handlers, "get_ai_response", AsyncMock(return_value=answer))
    monkeypatch.setattr("eva_engine.is_agent_online", lambda user_id: False)
    return message, state, sent, save_exchange


def test_ошибка_модели_не_попадает_в_историю(monkeypatch):
    message, state, sent, save_exchange = _подготовить_handle_text(monkeypatch, "😵 Извини, я завис")
    asyncio.run(handlers.handle_text(message, state))

    save_exchange.assert_not_awaited()
    sent.edit_reply_markup.assert_not_awaited()


def test_нормальный_ответ_сохраняется_с_кнопкой_забыть(monkeypatch):
    message, state, sent, save_exchange = _подготовить_handle_text(monkeypatch, "Вот анекдот...")
    asyncio.run(handlers.handle_text(message, state))

    save_exchange.assert_awaited_once_with(1, message.text, "Вот анекдот...", 1, 10, 11)
    sent.edit_reply_markup.assert_awaited_once()


def test_роутер_команда_в_состоянии_доходит_до_своего_хендлера_и_сбрасывает_состояние(monkeypatch):
    """Сквозная проверка через настоящий Dispatcher: /help в состоянии создания задачи
    должен вызвать cmd_help (а не стать текстом задачи), состояние должно сброситься."""
    from datetime import datetime
    from aiogram import Dispatcher, Bot
    from aiogram.fsm.storage.base import StorageKey
    from aiogram.fsm.storage.memory import MemoryStorage
    from aiogram.types import Update, Message, Chat, User

    called = {"help": 0, "task": 0}

    async def fake_help(message):
        called["help"] += 1

    async def fake_add_single_task(**kwargs):
        called["task"] += 1

    # cmd_help уже зарегистрирован в роутере с оригинальной функцией, поэтому подменяем
    # зависимости, которые она использует: перехватываем message.answer
    async def run():
        storage = MemoryStorage()
        dp = Dispatcher(storage=storage)
        dp.include_router(handlers.router)
        bot = Bot("123:abc")

        sent = []

        async def fake_answer(self, text, **kw):
            sent.append(text)

        monkeypatch.setattr(Message, "answer", fake_answer)
        monkeypatch.setattr(handlers, "add_single_task", fake_add_single_task)
        monkeypatch.setattr(handlers, "is_owner", AsyncMock(return_value=False))
        monkeypatch.setattr(handlers, "can_use_eva", AsyncMock(return_value=False))

        key = StorageKey(bot_id=123, chat_id=1, user_id=1)
        await storage.set_state(key, handlers.TaskCreationStates.waiting_for_task_text)

        msg = Message(
            message_id=1, date=datetime.now(), chat=Chat(id=1, type="private"),
            from_user=User(id=1, is_bot=False, first_name="t"), text="/help",
            entities=[{"type": "bot_command", "offset": 0, "length": 5}],
        )
        await dp.feed_update(bot, Update(update_id=1, message=msg))
        return await storage.get_state(key), sent

    state_after, sent = asyncio.run(run())
    assert state_after is None            # состояние сброшено
    assert called["task"] == 0            # команда не стала задачей
    assert any("Что я умею" in s for s in sent)  # пришла справка



def _deletion_callback(data, chat_id=1):
    callback = MagicMock(data=data)
    callback.from_user.id = 1
    callback.message = MagicMock(spec=Message)
    callback.message.chat = MagicMock(id=chat_id)
    callback.message.from_user = MagicMock(id=1)
    callback.message.message_id = 11
    callback.message.date = datetime.now(timezone.utc)
    callback.message.edit_text = AsyncMock()
    callback.bot.delete_messages = AsyncMock()
    callback.answer = AsyncMock()
    return callback


def test_forget_deletes_selected_turn_and_reports_telegram_failure(monkeypatch):
    callback = _deletion_callback("forget:100:101")
    callback.bot.delete_messages.side_effect = TelegramBadRequest(
        method=DeleteMessages(chat_id=1, message_ids=[10, 11]),
        message="message can't be deleted",
    )
    delete = AsyncMock(return_value=ChatDeletion([100, 101], [10, 11], 1))
    notify = AsyncMock()
    monkeypatch.setattr(handlers, "delete_dialog_data", delete)
    monkeypatch.setattr(handlers, "send_to_user_agent", notify)

    asyncio.run(handlers.handle_forget(callback))

    delete.assert_awaited_once_with(1, [100, 101])
    callback.bot.delete_messages.assert_awaited_once_with(1, [10, 11])
    notify.assert_awaited_once_with(1, {"type": "chat_deleted", "ids": [100, 101]})
    assert "Связанная память тоже удалена" in callback.answer.call_args.args[0]
    assert callback.answer.call_args.kwargs["show_alert"] is True


def test_forget_from_shared_chat_does_not_delete_private_history(monkeypatch):
    callback = _deletion_callback("forget:100:101", chat_id=-1)
    delete = AsyncMock()
    monkeypatch.setattr(handlers, "delete_dialog_data", delete)

    asyncio.run(handlers.handle_forget(callback))

    delete.assert_not_awaited()
    callback.bot.delete_messages.assert_not_awaited()
    callback.answer.assert_awaited_once()


def test_clear_requests_new_consent_for_all_memory(monkeypatch):
    callback = _deletion_callback("clear_confirm")
    callback.message.from_user.id = 1
    callback.message.answer = AsyncMock()
    delete = AsyncMock()
    monkeypatch.setattr(handlers, "delete_dialog_data", delete)

    asyncio.run(handlers.cmd_clear(callback.message))
    asyncio.run(handlers.handle_old_clear_confirm(callback))

    args = callback.message.answer.call_args
    assert "все записи памяти" in args.args[0]
    assert args.kwargs["reply_markup"].inline_keyboard[0][0].callback_data == "clear_confirm:v2"
    delete.assert_not_awaited()


def test_clear_deletes_all_dialog_data_and_leaves_confirm_message(monkeypatch):
    callback = _deletion_callback("clear_confirm:v2")
    delete = AsyncMock(return_value=ChatDeletion([100, 101, 102], [10, 11], 4))
    notify = AsyncMock()
    monkeypatch.setattr(handlers, "delete_dialog_data", delete)
    monkeypatch.setattr(handlers, "send_to_user_agent", notify)

    asyncio.run(handlers.handle_clear_confirm(callback))

    delete.assert_awaited_once_with(1)
    callback.bot.delete_messages.assert_awaited_once_with(1, [10])
    notify.assert_awaited_once_with(1, {"type": "chat_cleared"})
    status = callback.message.edit_text.call_args.args[0]
    assert "вся память Евы очищены" in status
    assert "вручную" in status
