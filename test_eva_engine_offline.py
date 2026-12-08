"""Проверки офлайн-ответов и удаления пары реплик через «Забыть»."""
import asyncio
import os
from datetime import datetime, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock, MagicMock

os.environ.setdefault("GOOGLE_API_KEY", "test-key")

import pytest
from aiogram.types import Message

import ai_core
import db
import db_migrations
import eva_engine
from telegram_copy_deletion import dispatch_pending_copy_deletions
from test_postgres_maintenance import migration_postgres, postgres


@pytest.fixture
def env(monkeypatch):
    """Подменяет всё внешнее и возвращает журналы вызовов."""
    log = {"saved": [], "replies": [], "web_calls": [], "ai_calls": [], "telegram_ids": []}

    monkeypatch.setattr(eva_engine, "is_agent_online", lambda user_id: False)

    async def fake_save(user_id, user_text, assistant_text, *, tg_chat_id, user_tg_message_id, assistant_tg_message_id):
        log["saved"].extend([("user", user_text), ("assistant", assistant_text)])
        log["telegram_ids"].append((tg_chat_id, user_tg_message_id, assistant_tg_message_id))
        return len(log["saved"]) - 1, len(log["saved"])

    monkeypatch.setattr(eva_engine, "add_chat_exchange", fake_save)
    monkeypatch.setattr(eva_engine, "send_to_user_agent", AsyncMock())

    async def fake_ask_web(query):
        log["web_calls"].append(query)
        return log.get("web_answer", "ответ из интернета")

    monkeypatch.setattr(eva_engine, "ask_web", fake_ask_web)

    async def fake_ai(user_id, question):
        log["ai_calls"].append(question)
        return log.get("ai_answer", "ответ Евы")

    # в process_eva_command функция импортируется внутри: from ai_core import get_ai_response
    monkeypatch.setattr(ai_core, "get_ai_response", fake_ai)

    async def reply(text):
        log["replies"].append(text)
        return log.get("sent")

    log["reply"] = reply
    return log


def _run(env, monkeypatch, command_text, steps, *, user_tg_message_id=None):
    """steps — список (action, params, requires_confirmation, error) для каждого шага."""
    texts = [f"шаг {i}" for i in range(len(steps))]
    monkeypatch.setattr(eva_engine, "split_into_subcommands", lambda text: texts)
    it = iter(steps)

    async def fake_resolve(step_text):
        return next(it)

    monkeypatch.setattr(eva_engine, "_resolve_step", fake_resolve)
    asyncio.run(eva_engine.process_eva_command(
        None, 1, command_text, env["reply"], user_tg_message_id=user_tg_message_id,
    ))


def test_question_without_steps_goes_to_gemini_and_is_saved(env, monkeypatch):
    # Пустой список шагов: все шаги были ask_web, кроме случая, когда шагов нет вовсе
    monkeypatch.setattr(eva_engine, "split_into_subcommands", lambda text: [])
    asyncio.run(eva_engine.process_eva_command(None, 1, "как дела", env["reply"]))
    assert env["ai_calls"] == ["как дела"]
    assert env["replies"] == ["ответ Евы"]
    assert env["saved"] == [("user", "как дела"), ("assistant", "ответ Евы")]


def test_ask_web_only_answers_once_and_saves_pair(env, monkeypatch):
    _run(env, monkeypatch, "найди в интернете погоду", [("ask_web", {"query": "погода"}, False, None)])
    assert env["web_calls"] == ["погода"]
    assert env["ai_calls"] == []  # раньше здесь Gemini отвечал второй раз
    assert env["replies"] == ["🌐 ответ из интернета"]
    # в истории — ответ без префикса «🌐»
    assert env["saved"] == [("user", "шаг 0"), ("assistant", "ответ из интернета")]


def test_error_reply_from_gemini_is_not_saved(env, monkeypatch):
    env["ai_answer"] = "😵 Извини, я завис. Попробуй ещё раз позже."
    monkeypatch.setattr(eva_engine, "split_into_subcommands", lambda text: [])
    asyncio.run(eva_engine.process_eva_command(None, 1, "как дела", env["reply"]))
    assert env["replies"] == [env["ai_answer"]]  # пользователь ошибку видит
    assert env["saved"] == []  # а в историю она не попадает


def test_error_reply_from_ask_web_is_not_saved(env, monkeypatch):
    env["web_answer"] = "⚠️ Не настроен ключ Tavily (TAVILY_API_KEY)."
    _run(env, monkeypatch, "найди в интернете X", [("ask_web", {"query": "X"}, False, None)])
    assert env["saved"] == []
    assert env["ai_calls"] == []


def test_offline_group_answer_keeps_history_without_forget_button(env, monkeypatch):
    sent = SimpleNamespace(chat=SimpleNamespace(id=-100), message_id=11, edit_reply_markup=AsyncMock())
    env["sent"] = sent

    _run(env, monkeypatch, "узнай погоду", [("ask_web", {"query": "погода"}, False, None)])

    assert env["saved"] == [("user", "шаг 0"), ("assistant", "ответ из интернета")]
    assert env["telegram_ids"] == [(None, None, None)]
    sent.edit_reply_markup.assert_not_awaited()


def test_offline_multiple_answers_do_not_link_the_shared_telegram_question(env, monkeypatch):
    sent = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=11, edit_reply_markup=AsyncMock())
    env["sent"] = sent
    steps = [("ask_web", {"query": query}, False, None) for query in ("погода", "курс")]

    _run(env, monkeypatch, "узнай погоду, затем узнай курс", steps, user_tg_message_id=10)

    assert env["telegram_ids"] == [(1, None, 11), (1, None, 11)]
    assert sent.edit_reply_markup.await_count == 2


def test_offline_answer_is_delivered_even_if_saving_fails(env, monkeypatch):
    sent = SimpleNamespace(chat=SimpleNamespace(id=1), message_id=11, edit_reply_markup=AsyncMock())
    env["sent"] = sent
    monkeypatch.setattr(eva_engine, "add_chat_exchange", AsyncMock(side_effect=RuntimeError("База недоступна")))

    _run(env, monkeypatch, "узнай погоду", [("ask_web", {"query": "погода"}, False, None)])

    assert env["replies"] == ["🌐 ответ из интернета"]
    sent.edit_reply_markup.assert_not_awaited()


@pytest.mark.asyncio
async def test_offline_eva_command_links_pair_and_forget_removes_both_messages(migration_postgres, monkeypatch):
    import handlers

    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    monkeypatch.setattr(handlers, "can_use_eva", AsyncMock(return_value=True))
    monkeypatch.setattr(eva_engine, "is_agent_online", lambda user_id: False)
    monkeypatch.setattr(eva_engine, "ask_web", AsyncMock(return_value="Солнечно"))
    bot = SimpleNamespace(delete_messages=AsyncMock(return_value=True))
    sent = MagicMock(spec=Message)
    sent.chat = SimpleNamespace(id=1)
    sent.message_id = 11
    sent.date = datetime.now(timezone.utc)
    sent.edit_reply_markup = AsyncMock()
    message = SimpleNamespace(
        bot=bot, from_user=SimpleNamespace(id=1), chat=sent.chat, message_id=10,
        text="/eva узнай погоду", answer=AsyncMock(return_value=sent),
    )

    await handlers.cmd_eva(message)

    message.answer.assert_awaited_once_with("🌐 Солнечно")
    rows = await conn.fetch("SELECT id, text, tg_chat_id, tg_message_id FROM chat_messages ORDER BY id")
    assert [(row["text"], row["tg_chat_id"], row["tg_message_id"]) for row in rows] == [
        ("узнай погоду", 1, 10), ("Солнечно", 1, 11),
    ]
    keyboard = sent.edit_reply_markup.await_args.kwargs["reply_markup"]
    button = keyboard.inline_keyboard[0][0]
    assert button.text == "🗑 Забыть"
    callback = SimpleNamespace(
        bot=bot, from_user=message.from_user, message=sent, data=button.callback_data, answer=AsyncMock(),
    )

    await handlers.handle_forget(callback)

    assert await conn.fetchval("SELECT count(*) FROM chat_messages") == 0
    bot.delete_messages.assert_not_awaited()
    await dispatch_pending_copy_deletions(bot)
    bot.delete_messages.assert_awaited_once_with(1, [10, 11])
    callback.answer.assert_awaited_once()


@pytest.mark.parametrize("text,expected", [
    ("⚠️ Ошибка", True),
    ("😵 Извини, я завис.", True),
    ("  ⚠️ с пробелом в начале", True),
    ("", True),
    (None, True),
    ("Обычный ответ", False),
    ("Ответ, в котором есть ⚠️ не в начале", False),
])
def test_is_error_reply(text, expected):
    assert eva_engine.is_error_reply(text) is expected
