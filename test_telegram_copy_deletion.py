import json
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from aiogram.exceptions import TelegramBadRequest, TelegramRetryAfter
from aiogram.methods import DeleteMessage, DeleteMessages

import db
import db_migrations
import eva_ws
from chat_state import create_chat_request, finish_telegram_delivery, record_chat_reply, take_telegram_delivery
from eva_agent_registry import register_agent, unregister_agent
from telegram_copy_deletion import dispatch_pending_copy_deletions
from test_postgres_maintenance import migration_postgres, postgres


@pytest.mark.asyncio
async def test_history_deletion_queues_only_verified_private_copies(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    rows = await conn.fetch("""
        INSERT INTO chat_messages (user_id, role, text, tg_chat_id, tg_message_id, created_at, tg_sent_at)
        VALUES
            (111, 'assistant', 'Отложенный ответ', 111, 21, now() - INTERVAL '3 days', now()),
            (111, 'user', 'Чат неизвестен', NULL, 22, now(), NULL),
            (111, 'assistant', 'Старая кнопка', NULL, NULL, now(), NULL),
            (111, 'assistant', 'Группа', -123, 24, now(), NULL),
            (111, 'assistant', 'Подтверждение', 111, 25, now(), NULL),
            (111, 'assistant', 'Истёк срок', 111, 26, now() - INTERVAL '49 hours', NULL),
            (222, 'assistant', 'Чужой чат', 222, 27, now(), NULL)
        RETURNING id, text, created_at
    """)
    messages = {row["text"]: row for row in rows}

    deleted = await db.delete_dialog_data(
        111, callback_copy=(messages["Старая кнопка"]["id"], 23, messages["Старая кнопка"]["created_at"]),
        keep_telegram_id=25,
    )

    assert deleted.telegram_ids == [21, 23]
    assert deleted.unavailable_telegram_copies == [messages["Чат неизвестен"]["id"], messages["Истёк срок"]["id"]]
    queued = await conn.fetch("SELECT owner_id, message_id FROM telegram_copy_deletions ORDER BY message_id")
    assert [tuple(row.values()) for row in queued] == [(111, 21), (111, 23)]
    assert await conn.fetchval("SELECT text FROM chat_messages") == "Чужой чат"


@pytest.mark.asyncio
@pytest.mark.parametrize("deletion", ["after_send", "before_send", "automatic"])
async def test_reply_copy_stays_deletable_without_assistant_history(migration_postgres, deletion):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    request_id, question_id = await create_chat_request(111, "telegram", "Вопрос", 20)
    await record_chat_reply(111, request_id, None, telegram_text="Ошибка")
    delivery = await take_telegram_delivery(request_id)
    sent_at = await conn.fetchval("SELECT now()")
    if deletion == "before_send":
        await db.delete_dialog_data(111, [question_id])
    elif deletion == "automatic":
        await conn.execute("DELETE FROM chat_messages WHERE id = $1", question_id)
    assert not await finish_telegram_delivery(delivery, "sent", tg_message_id=21, tg_sent_at=sent_at)
    if deletion == "after_send":
        await db.delete_dialog_data(111, [question_id])

    assert await conn.fetchval("SELECT count(*) FROM chat_messages") == 0
    ids = await conn.fetchval("SELECT array_agg(message_id ORDER BY message_id) FROM telegram_copy_deletions")
    assert ids == (None if deletion == "automatic" else [20, 21])


@pytest.mark.asyncio
async def test_copy_worker_retries_rate_limit_and_handles_rejected_messages_individually(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    for message_id in (20, 21, 22):
        await db.add_chat_message(111, "assistant", "Ответ", tg_message_id=message_id)
    await db.delete_dialog_data(111)
    bulk = DeleteMessages(chat_id=111, message_ids=[20, 21, 22])
    bot = SimpleNamespace(
        delete_messages=AsyncMock(side_effect=[
            TelegramRetryAfter(method=bulk, message="Flood", retry_after=7),
            TelegramBadRequest(method=bulk, message="message can't be deleted"),
        ]),
        delete_message=AsyncMock(side_effect=[
            TelegramBadRequest(method=DeleteMessage(chat_id=111, message_id=20), message="message to delete not found"),
            TelegramBadRequest(method=DeleteMessage(chat_id=111, message_id=21), message="message can't be deleted"),
            True,
        ]),
    )

    await dispatch_pending_copy_deletions(bot)
    await dispatch_pending_copy_deletions(bot)
    bot.delete_messages.assert_awaited_once_with(111, [20, 21, 22])
    assert await conn.fetchval("""
        SELECT bool_and(next_attempt_at = now() + INTERVAL '7 seconds') FROM telegram_copy_deletions
    """)

    await conn.execute("UPDATE telegram_copy_deletions SET next_attempt_at = now()")
    await dispatch_pending_copy_deletions(bot)
    assert [call.args for call in bot.delete_message.await_args_list] == [(111, 20), (111, 21), (111, 22)]
    assert await conn.fetchval("SELECT count(*) FROM telegram_copy_deletions") == 0


@pytest.mark.asyncio
async def test_deletion_from_app_queues_copy_and_reports_pending_status(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    message_id = await db.add_chat_message(111, "assistant", "Ответ", tg_message_id=21)
    ws = SimpleNamespace(send_str=AsyncMock())
    register_agent("copy-deletion-test", ws, 111)
    try:
        await eva_ws._handle_delete_message_request({"id": message_id}, "copy-deletion-test")
    finally:
        unregister_agent("copy-deletion-test")

    payloads = [json.loads(call.args[0]) for call in ws.send_str.await_args_list]
    assert payloads[0] == {"type": "chat_deleted", "ids": [message_id]}
    assert payloads[1]["type"] == "chat_echo" and "поставлены в очередь" in payloads[1]["text"]
    assert await conn.fetchval("SELECT message_id FROM telegram_copy_deletions WHERE owner_id = 111") == 21
