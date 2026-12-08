"""SQL-тесты. MNEMONIC_TEST_DATABASE_URL указывает на локальную тестовую БД."""

import asyncio
import os
from contextlib import asynccontextmanager
from dataclasses import replace
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace
from unittest.mock import AsyncMock
from urllib.parse import urlsplit
from uuid import uuid4

import asyncpg
import pytest
import pytest_asyncio
from aiogram.fsm.context import FSMContext
from aiogram.fsm.state import State, StatesGroup
from aiogram.fsm.storage.base import StorageKey
from pgvector.asyncpg import register_vector

import db
import db_migrations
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
            checkout = asyncio.Lock()

            @asynccontextmanager
            async def acquire():
                async with checkout:
                    yield connection

            monkeypatch.setattr(db, "_pool", SimpleNamespace(acquire=acquire))
            yield connection
        finally:
            await transaction.rollback()
    finally:
        connection.terminate()


@pytest_asyncio.fixture
async def migration_postgres(postgres):
    schema = f"eva_test_{uuid4().hex}"
    await postgres.execute(f'CREATE SCHEMA "{schema}"')
    search_path = await postgres.fetchval("""
        SELECT format('%I,%I', $1::text, n.nspname)
        FROM pg_extension AS ext
        JOIN pg_namespace AS n ON n.oid = ext.extnamespace
        WHERE ext.extname = 'vector'
    """, schema)
    await postgres.execute("SELECT set_config('search_path', $1, true)", search_path or schema)
    return postgres


@pytest.mark.asyncio
async def test_migrations_bootstrap_empty_database_schema(migration_postgres):
    conn = migration_postgres
    vector_schema = await db_migrations.apply_migrations(conn)
    await register_vector(conn, schema=vector_schema)

    tables = await conn.fetch("""
        SELECT relname, relrowsecurity FROM pg_class
        WHERE relnamespace = current_schema()::regnamespace AND relkind = 'r'
    """)
    assert {row["relname"] for row in tables if row["relrowsecurity"]} == {
        "eva_schema_migrations", "users", "memories", "reminders", "eva_commands",
        "tasks", "task_counters", "chat_messages", "fsm_states", "telegram_webhook_updates",
        "agent_chat_requests", "agent_telegram_deliveries", "telegram_copy_deletions", "telegram_delivery_cancellations",
    }

    await db.add_user(11, {"timezone": "UTC"}, status="approved")
    assert (await db.get_user(11))["eva_access"] == "none"
    reminder_id = await db.add_reminder(11, "Пример", datetime.now(timezone.utc) - timedelta(hours=1))
    assert [row["id"] for row in await db.get_due_reminders()] == [reminder_id]
    command_id = await db.add_eva_command(11, "Пример команды", '{"action":"test"}')
    assert (await db.get_eva_command(command_id))["status"] == "pending"
    assert await db.add_single_task(11, "Первая задача") == 1
    assert await db.enqueue_telegram_webhook_update(123, 456, '{"update_id":456}')

    embedding = [1.0] + [0.0] * 767
    message_id, _ = await db.add_chat_exchange(11, "Вопрос", "Ответ", 11, 12, 13, embedding, "тест")
    distance = await conn.fetchval("""
        SELECT m.embedding <=> $1
        FROM memories AS m JOIN chat_messages AS c ON c.memory_id = m.id
        WHERE c.id = $2
    """, embedding, message_id)
    assert distance == 0

    assert await db_migrations.apply_migrations(conn) == vector_schema
    assert await conn.fetchval("SELECT array_agg(version ORDER BY version) FROM eva_schema_migrations") == [1, 2, 3, 4, 5, 6]
    assert await conn.fetchval("SELECT count(*) FROM chat_messages") == 2
    assert not await db.enqueue_telegram_webhook_update(123, 456, '{"update_id":456}')


@pytest.mark.asyncio
async def test_migrations_upgrade_legacy_tasks_and_history(migration_postgres):
    conn = migration_postgres
    await conn.execute("""
        CREATE TABLE tasks (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            interval_minutes INTEGER DEFAULT 0,
            created_at TIMESTAMPTZ DEFAULT now(),
            user_seq INTEGER
        );
        INSERT INTO tasks (user_id, title, interval_minutes, user_seq)
        VALUES (11, 'Существующая задача', 45, 2), (11, 'Без номера', 0, NULL);
        CREATE TABLE chat_messages (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            text TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        INSERT INTO chat_messages (user_id, role, text) VALUES (11, 'user', 'Старая реплика');
    """)

    await db_migrations.apply_migrations(conn)

    rows = await conn.fetch("SELECT id, interval_minutes, user_seq FROM tasks ORDER BY id")
    assert [(row["id"], row["interval_minutes"], row["user_seq"]) for row in rows] == [(1, 45, 2), (2, 0, 3)]
    assert await db.add_single_task(11, "Новая задача") == 4
    message = await conn.fetchrow("SELECT id, text, tg_chat_id, tg_message_id, memory_id FROM chat_messages")
    assert tuple(message.values()) == (1, "Старая реплика", None, None, None)


@pytest.mark.asyncio
async def test_migrations_roll_back_failed_schema_and_version(migration_postgres, monkeypatch):
    conn = migration_postgres
    migrations = db_migrations.MIGRATIONS

    async def broken_migration(connection):
        await connection.execute("CREATE TABLE migration_probe (id INTEGER PRIMARY KEY)")
        await connection.execute("SELECT 1 / 0")

    monkeypatch.setattr(db_migrations, "MIGRATIONS", (*migrations, (7, broken_migration)))
    with pytest.raises(asyncpg.DivisionByZeroError):
        await db_migrations.apply_migrations(conn)

    assert await conn.fetchval("SELECT to_regclass('migration_probe')") is None
    assert await conn.fetchval("SELECT to_regclass('eva_schema_migrations')") is None
    monkeypatch.setattr(db_migrations, "MIGRATIONS", migrations)
    await db_migrations.apply_migrations(conn)
    assert await conn.fetchval("SELECT array_agg(version ORDER BY version) FROM eva_schema_migrations") == [1, 2, 3, 4, 5, 6]


@pytest.mark.asyncio
@pytest.mark.parametrize(("recurrence", "next_day"), [(None, 31), ("daily", 1), ("weekly", 7), ("monthly", 29)])
async def test_claim_due_reminder_consumes_each_scheduled_slot_once(migration_postgres, recurrence, next_day):
    await db_migrations.apply_migrations(migration_postgres)
    await db.add_user(11)
    scheduled_at = datetime(2024, 1, 31, 12, tzinfo=timezone.utc)
    reminder_id = await db.add_reminder(11, "Пример", scheduled_at, recurrence)

    assert await db.claim_due_reminder(reminder_id, scheduled_at)
    assert not await db.claim_due_reminder(reminder_id, scheduled_at)
    reminder, = await db.get_user_reminders(11)
    assert reminder["is_sent"] is (recurrence is None)
    assert reminder["notify_at"] == (
        scheduled_at if recurrence is None else datetime(2024, 2, next_day, 12, tzinfo=timezone.utc)
    )
    if recurrence:
        assert await db.claim_due_reminder(reminder_id, reminder["notify_at"])


@pytest.mark.asyncio
async def test_claim_due_reminder_skips_a_snoozed_or_deleted_slot(migration_postgres):
    await db_migrations.apply_migrations(migration_postgres)
    await db.add_user(11)
    scheduled_at = await migration_postgres.fetchval("SELECT now() - INTERVAL '1 hour'")
    reminder_id = await db.add_reminder(11, "Пример", scheduled_at)
    await db.snooze_reminder(reminder_id)

    assert not await db.claim_due_reminder(reminder_id, scheduled_at)
    reminder, = await db.get_user_reminders(11)
    assert not await db.claim_due_reminder(reminder_id, reminder["notify_at"])

    assert await db.delete_reminder(reminder_id, 11)
    assert not await db.claim_due_reminder(reminder_id, scheduled_at)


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
async def test_clearing_completed_tasks_compacts_numbers_and_preserves_task_ids(postgres):
    await db.create_tasks_table_if_not_exists()
    await db.add_tasks_batch(11, ["Первая", "Готовая", "Третья", "Четвёртая", "Последняя"])
    await db.add_single_task(22, "Задача другого пользователя")
    await postgres.execute("""
        UPDATE tasks SET status = 'completed' WHERE user_id = 11 AND user_seq = 2;
        UPDATE tasks SET user_seq = 8 WHERE user_id = 11 AND user_seq = 5;
        UPDATE tasks SET user_seq = 20 WHERE user_id = 22;
    """)
    original_tasks = {task["title"]: task for task in await db.get_user_tasks(11)}
    other_tasks = await db.get_user_tasks(22)

    assert await db.clear_completed_tasks(11) == 1
    tasks = sorted(await db.get_user_tasks(11), key=lambda task: task["user_seq"])
    assert [(task["title"], task["user_seq"]) for task in tasks] == [
        ("Первая", 1), ("Третья", 2), ("Четвёртая", 3), ("Последняя", 4),
    ]
    assert all(task["id"] == original_tasks[task["title"]]["id"] for task in tasks)
    assert await db.get_user_tasks(22) == other_tasks
    assert await postgres.fetchval("SELECT last_seq FROM task_counters WHERE user_id = 11") == 4
    assert await db.clear_completed_tasks(11) == 0
    assert await db.add_single_task(11, "Новая") == 5

    assert await db.toggle_task_status(11, original_tasks["Третья"]["id"]) == "completed"
    await postgres.execute("UPDATE tasks SET status = 'completed' WHERE user_id = 11")
    assert await db.clear_completed_tasks(11) == 5
    assert await postgres.fetchval("SELECT last_seq FROM task_counters WHERE user_id = 11") == 0
    assert await db.add_single_task(11, "Новый список") == 1


@pytest.mark.asyncio
async def test_clearing_completed_tasks_rolls_back_delete_when_renumbering_fails(postgres):
    await db.create_tasks_table_if_not_exists()
    await db.add_tasks_batch(11, ["Первая", "Готовая", "Третья"])
    await postgres.execute("""
        UPDATE tasks SET status = 'completed' WHERE user_id = 11 AND user_seq = 2;
        ALTER TABLE tasks ADD CHECK (title <> 'Третья' OR user_seq <> 2);
    """)
    original_tasks = sorted(await db.get_user_tasks(11), key=lambda task: task["id"])

    with pytest.raises(asyncpg.CheckViolationError):
        await db.clear_completed_tasks(11)

    assert sorted(await db.get_user_tasks(11), key=lambda task: task["id"]) == original_tasks
    assert await postgres.fetchval("SELECT last_seq FROM task_counters WHERE user_id = 11") == 3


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
    connection = SimpleNamespace(close=AsyncMock())
    connect = AsyncMock(return_value=connection)
    migrate = AsyncMock(return_value="extensions")
    pool = db.get_pool()

    async def create_pool(**kwargs):
        migrate.assert_awaited_once_with(connection)
        connection.close.assert_awaited_once_with()
        assert kwargs["init"].keywords["schema"] == "extensions"
        assert kwargs["statement_cache_size"] == 0
        return pool

    monkeypatch.setattr(db.asyncpg, "connect", connect)
    monkeypatch.setattr(db, "apply_migrations", migrate)
    monkeypatch.setattr(db.asyncpg, "create_pool", create_pool)

    await db.init_db()

    connect.assert_awaited_once_with(dsn=db.DATABASE_URL, statement_cache_size=0)
    assert await postgres.fetchval("SELECT count(*) FROM fsm_states") == 0


@pytest.mark.asyncio
async def test_webhook_queue_is_scoped_to_bot_and_expires_after_48_hours(migration_postgres):
    conn = migration_postgres
    await db_migrations.apply_migrations(conn)
    payload = '{"update_id":101}'
    assert await db.enqueue_telegram_webhook_update(10, 101, payload)
    assert await db.enqueue_telegram_webhook_update(20, 101, payload)
    assert await db.enqueue_telegram_webhook_update(10, 100, '{"update_id":100}')
    await conn.execute("""
        UPDATE telegram_webhook_updates SET received_at = now() - INTERVAL '49 hours'
        WHERE bot_id = 10 AND update_id = 101;
        UPDATE telegram_webhook_updates SET received_at = now() - INTERVAL '48 hours'
        WHERE bot_id = 10 AND update_id = 100;
    """)
    assert not await db.enqueue_telegram_webhook_update(10, 101, payload)
    claim = await db.take_telegram_webhook_update(10)
    assert (claim.update_id, claim.payload) == (100, '{"update_id":100}')
    assert await db.take_telegram_webhook_update(10) is None
    assert await db.cleanup_telegram_webhook_updates() == 1
    assert not await db.enqueue_telegram_webhook_update(20, 101, payload)
    assert not await db.enqueue_telegram_webhook_update(10, 100, '{"update_id":100}')
    assert await db.enqueue_telegram_webhook_update(10, 101, payload)
    claim = await db.take_telegram_webhook_update(20)
    assert (claim.update_id, claim.payload) == (101, payload)


@pytest.mark.asyncio
async def test_webhook_queue_orders_upgraded_rows_and_skips_an_expired_claim(migration_postgres, monkeypatch):
    conn = migration_postgres
    with monkeypatch.context() as legacy:
        legacy.setattr(db_migrations, "MIGRATIONS", db_migrations.MIGRATIONS[:3])
        await db_migrations.apply_migrations(conn)

    callback = '{"update_id":101,"callback_query":{"from":{"id":11}}}'
    message = '{"update_id":102,"message":{"from":{"id":11}}}'
    await conn.execute("""
        INSERT INTO telegram_webhook_updates (bot_id, update_id, payload, received_at)
        VALUES (10, 102, $1, now() - INTERVAL '1 second'), (10, 101, $2, now())
    """, message, callback)
    await db_migrations.apply_migrations(conn)

    claim = await db.take_telegram_webhook_update(10)
    assert (claim.update_id, claim.payload) == (101, callback)
    assert await db.begin_telegram_webhook_update(10, claim)
    assert await db.take_telegram_webhook_update(10) is None
    await conn.execute("""
        UPDATE telegram_webhook_updates SET processing_until = now() - INTERVAL '1 second'
        WHERE bot_id = 10 AND update_id = 101
    """)
    claim = await db.take_telegram_webhook_update(10)
    assert (claim.update_id, claim.payload) == (102, message)
    assert not await db.enqueue_telegram_webhook_update(10, 101, callback, user_id=11)
    assert await db.take_telegram_webhook_update(10) is None


@pytest.mark.asyncio
async def test_webhook_queue_upgrade_keeps_old_deduplication_marks(migration_postgres, monkeypatch):
    conn = migration_postgres
    with monkeypatch.context() as legacy:
        legacy.setattr(db_migrations, "MIGRATIONS", db_migrations.MIGRATIONS[:1])
        await db_migrations.apply_migrations(conn)
    await conn.execute("INSERT INTO telegram_webhook_updates (bot_id, update_id) VALUES (10, 101)")

    await db_migrations.apply_migrations(conn)

    assert not await db.enqueue_telegram_webhook_update(10, 101, '{"update_id":101}')
    assert await db.take_telegram_webhook_update(10) is None
    assert await conn.fetchval("SELECT count(*) FROM telegram_webhook_updates") == 1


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
