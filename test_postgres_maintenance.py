"""SQL-тесты. MNEMONIC_TEST_DATABASE_URL указывает на локальную тестовую БД."""

import os
from contextlib import asynccontextmanager
from dataclasses import replace
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit

import asyncpg
import pytest
import pytest_asyncio
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey

import db
import fsm_storage
from fsm_storage import PostgresStorage


@pytest_asyncio.fixture
async def postgres(monkeypatch):
    dsn = os.getenv("MNEMONIC_TEST_DATABASE_URL")
    if not dsn:
        pytest.skip("Для SQL-тестов задай MNEMONIC_TEST_DATABASE_URL")

    address = urlsplit(dsn)
    if (
        address.scheme not in {"postgres", "postgresql"}
        or address.hostname not in {"127.0.0.1", "::1"}
    ):
        pytest.fail("SQL-тестам нужен PostgreSQL на 127.0.0.1 или ::1")

    connection = await asyncpg.connect(
        dsn,
        host=address.hostname,
        port=address.port or 5432,
        statement_cache_size=0,
        timeout=5,
        command_timeout=10,
    )
    try:
        transaction = connection.transaction()
        await transaction.start()
        try:
            # Запросы приложения видят только тестовые таблицы в pg_temp.
            # Транзакция также фиксирует now() для проверки точных границ.
            await connection.execute("SET LOCAL search_path TO pg_temp")

            @asynccontextmanager
            async def acquire():
                yield connection

            monkeypatch.setattr(db, "_pool", SimpleNamespace(acquire=acquire))
            yield connection
        finally:
            await transaction.rollback()
    finally:
        connection.terminate()


@pytest.mark.asyncio
@pytest.mark.parametrize("legacy_interval_column", [False, True], ids=["current-schema", "legacy-schema"])
async def test_task_creation_uses_existing_numbers_with_or_without_interval(postgres, legacy_interval_column):
    await postgres.execute("""
        CREATE TEMP TABLE tasks (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ DEFAULT now(),
            user_seq INTEGER
        );
        INSERT INTO tasks (user_id, title, user_seq)
        VALUES (11, 'Первая', 1), (11, 'Третья', 3), (22, 'Чужая задача', 20);
    """)
    if legacy_interval_column:
        await postgres.execute("""
            ALTER TABLE tasks ADD COLUMN interval_minutes INTEGER DEFAULT 0;
            UPDATE tasks SET interval_minutes = 45 WHERE user_id = 11 AND user_seq = 1;
        """)
    await db.create_tasks_table_if_not_exists()
    await postgres.execute("UPDATE task_counters SET last_seq = 9 WHERE user_id = 11")

    assert await db.add_tasks_batch(user_id=11, tasks_titles=["Четвёртая", "Пятая"]) == [4, 5]
    assert await db.add_single_task(user_id=33, title="Новый список") == 1
    tasks = await db.get_user_tasks(user_id=11)
    assert all("interval_minutes" not in task for task in tasks)
    assert sorted((task["user_seq"], task["title"], task["status"]) for task in tasks) == [
        (1, "Первая", "pending"),
        (3, "Третья", "pending"),
        (4, "Четвёртая", "pending"),
        (5, "Пятая", "pending"),
    ]
    assert await postgres.fetchval("SELECT last_seq FROM task_counters WHERE user_id = 11") == 5
    if legacy_interval_column:
        intervals = await postgres.fetch("""
            SELECT interval_minutes FROM tasks WHERE user_id = 11 ORDER BY user_seq
        """)
        assert [row["interval_minutes"] for row in intervals] == [45, 0, 0, 0]


@pytest.mark.asyncio
async def test_cleanup_commands_uses_status_and_last_update(postgres):
    await postgres.execute("""
        CREATE TEMP TABLE eva_commands (
            id BIGINT PRIMARY KEY,
            status TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL,
            updated_at TIMESTAMPTZ
        )
    """)
    await postgres.executemany(
        """
        INSERT INTO eva_commands (id, status, created_at, updated_at)
        VALUES ($1, $2, now() - make_interval(days => $3), now() - make_interval(days => $4))
        """,
        [
            (1, "done", 31, None),
            (2, "error", 40, 31),
            (3, "cancelled", 40, 30),
            (4, "done", 40, 1),
            (5, "pending", 8, None),
            (6, "awaiting_confirmation", 20, 8),
            (7, "pending", 7, None),
            (8, "awaiting_confirmation", 20, 1),
        ],
    )

    assert await db.cleanup_eva_commands() == 4
    rows = await postgres.fetch("SELECT id FROM eva_commands ORDER BY id")
    assert [row["id"] for row in rows] == [3, 4, 7, 8]
    assert await db.cleanup_eva_commands() == 0


@pytest.mark.asyncio
async def test_cleanup_chat_keeps_latest_200_per_user(postgres):
    await db.create_chat_history_table_if_not_exists()
    await postgres.execute("""
        INSERT INTO chat_messages (id, user_id, role, text, created_at)
        SELECT id, 11, 'user', 'реплика', CASE
            WHEN id = 1 THEN now() + interval '1 minute'
            WHEN id = 202 THEN now() - interval '1 minute'
            ELSE now()
        END
        FROM generate_series(1, 202) AS id
        UNION ALL
        SELECT id, 22, 'assistant', 'ответ', now() FROM generate_series(1001, 1201) AS id
        UNION ALL
        SELECT 2001, 33, 'user', 'реплика', now()
    """)

    assert await db.cleanup_chat_messages() == 3
    rows = await postgres.fetch("SELECT user_id, id FROM chat_messages ORDER BY user_id, id")
    assert [(row["user_id"], row["id"]) for row in rows] == [
        (11, 1),
        *((11, index) for index in range(3, 202)),
        *((22, index) for index in range(1002, 1202)),
        (33, 2001),
    ]
    assert await db.cleanup_chat_messages() == 0


class TaskStates(StatesGroup):
    waiting_for_name = State()


@pytest.mark.asyncio
async def test_fsm_state_and_data_survive_a_new_storage_instance(postgres):
    await db.create_fsm_table_if_not_exists()
    key = StorageKey(bot_id=10, chat_id=20, user_id=30)
    context = FSMContext(PostgresStorage(), key)
    assert await context.get_state() is None
    assert await context.get_data() == {}

    data = {"name": "Купить молоко", "tags": ["дом"], "urgent": False}
    await context.set_data(data)
    await context.set_state(TaskStates.waiting_for_name)

    restored_storage = PostgresStorage()
    restored = FSMContext(restored_storage, key)
    assert await restored.get_state() == TaskStates.waiting_for_name.state
    assert await restored.get_data() == data

    other_user = FSMContext(restored_storage, replace(key, user_id=31))
    await other_user.set_state("Своя задача")
    await other_user.set_data({"name": "Позвонить"})

    await restored.set_data({})
    assert await restored.get_state() == TaskStates.waiting_for_name.state
    await restored.set_data(data)
    await restored.set_state(None)
    assert await restored.get_data() == data

    await restored.clear()
    assert await restored.get_state() is None
    assert await restored.get_data() == {}
    assert await other_user.get_state() == "Своя задача"
    assert await other_user.get_data() == {"name": "Позвонить"}
    assert await postgres.fetchval("SELECT count(*) FROM fsm_states") == 1


@pytest.mark.asyncio
async def test_cleanup_fsm_states_prunes_only_states_older_than_seven_days(postgres):
    await db.create_fsm_table_if_not_exists()
    await postgres.execute("""
        INSERT INTO fsm_states (state_key, state, updated_at) VALUES
            ('old', 'waiting', now() - interval '8 days'),
            ('boundary', 'waiting', now() - interval '7 days'),
            ('new', 'waiting', now() - interval '1 day')
    """)

    assert await db.cleanup_fsm_states() == 1

    rows = await postgres.fetch("SELECT state_key FROM fsm_states ORDER BY state_key")
    assert [row["state_key"] for row in rows] == ["boundary", "new"]
    assert await db.cleanup_fsm_states() == 0


@pytest.mark.asyncio
async def test_db_startup_also_cleans_old_fsm_states(postgres, monkeypatch):
    await db.create_fsm_table_if_not_exists()
    await postgres.execute("""
        INSERT INTO fsm_states (state_key, state, updated_at)
        VALUES ('old', 'waiting', now() - interval '8 days')
    """)
    monkeypatch.setattr(db, "DATABASE_URL", "postgresql://test@127.0.0.1/test")
    monkeypatch.setattr(db.asyncpg, "create_pool", AsyncMock(return_value=db.get_pool()))
    monkeypatch.setattr(db, "create_tasks_table_if_not_exists", AsyncMock())

    await db.init_db()

    assert await postgres.fetchval("SELECT count(*) FROM fsm_states") == 0
    assert await postgres.fetchval("SELECT count(*) FROM telegram_webhook_updates") == 0


@pytest.mark.asyncio
async def test_webhook_claim_is_scoped_to_bot_and_expires_after_48_hours(postgres):
    await db.create_telegram_webhook_updates_table_if_not_exists()
    await db.create_telegram_webhook_updates_table_if_not_exists()

    assert await postgres.fetchval("""
        SELECT relrowsecurity FROM pg_class WHERE oid = 'telegram_webhook_updates'::regclass
    """)
    assert await db.claim_telegram_webhook_update(bot_id=10, update_id=101)
    assert await db.claim_telegram_webhook_update(bot_id=20, update_id=101)
    assert await db.claim_telegram_webhook_update(bot_id=10, update_id=100)
    await postgres.execute("""
        UPDATE telegram_webhook_updates SET received_at = now() - INTERVAL '49 hours'
        WHERE bot_id = 10 AND update_id = 101;
        UPDATE telegram_webhook_updates SET received_at = now() - INTERVAL '48 hours'
        WHERE bot_id = 10 AND update_id = 100;
    """)
    assert not await db.claim_telegram_webhook_update(bot_id=10, update_id=101)
    assert await db.cleanup_telegram_webhook_updates() == 1
    assert not await db.claim_telegram_webhook_update(bot_id=20, update_id=101)
    assert not await db.claim_telegram_webhook_update(bot_id=10, update_id=100)
    assert await db.claim_telegram_webhook_update(bot_id=10, update_id=101)


@pytest.mark.asyncio
async def test_fsm_key_contains_all_aiogram_context_fields(monkeypatch):
    get_state = AsyncMock(return_value="TaskStates:waiting_for_name")
    monkeypatch.setattr(fsm_storage, "fsm_get_state", get_state)
    storage = PostgresStorage()
    key = StorageKey(
        bot_id=10, chat_id=20, user_id=30, thread_id=40,
        business_connection_id="biz", destiny="task",
    )

    assert await storage.get_state(key) == "TaskStates:waiting_for_name"
    get_state.assert_awaited_once_with("10:20:30:40:biz:task")
