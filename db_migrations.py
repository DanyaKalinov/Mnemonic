import asyncpg


async def create_tasks_schema(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS tasks (
            id SERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            title TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            created_at TIMESTAMPTZ DEFAULT now(),
            user_seq INTEGER
        );
        ALTER TABLE tasks ADD COLUMN IF NOT EXISTS user_seq INTEGER;

        CREATE TABLE IF NOT EXISTS task_counters (
            user_id BIGINT PRIMARY KEY,
            last_seq INTEGER NOT NULL DEFAULT 0
        );

        -- В старых списках сохраняем выданные номера и заполняем только пропуски.
        WITH missing AS (
            SELECT id, user_id,
                ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at, id) AS position
            FROM tasks WHERE user_seq IS NULL
        ), last_number AS (
            SELECT user_id, MAX(user_seq) AS last_seq FROM tasks GROUP BY user_id
        )
        UPDATE tasks AS task
        SET user_seq = COALESCE(last_number.last_seq, 0) + missing.position
        FROM missing JOIN last_number USING (user_id)
        WHERE task.id = missing.id;

        CREATE UNIQUE INDEX IF NOT EXISTS tasks_user_seq_uidx ON tasks (user_id, user_seq);
        ALTER TABLE tasks ENABLE ROW LEVEL SECURITY;
        ALTER TABLE task_counters ENABLE ROW LEVEL SECURITY;
    """)


async def create_chat_history_schema(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS chat_messages (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL,
            role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            text TEXT NOT NULL,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        CREATE INDEX IF NOT EXISTS chat_messages_user_created_idx
            ON chat_messages (user_id, created_at DESC);
        ALTER TABLE chat_messages
            ADD COLUMN IF NOT EXISTS tg_message_id BIGINT,
            ADD COLUMN IF NOT EXISTS tg_chat_id BIGINT,
            ADD COLUMN IF NOT EXISTS memory_id BIGINT;
        ALTER TABLE chat_messages ENABLE ROW LEVEL SECURITY;
    """)


async def create_fsm_schema(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS fsm_states (
            state_key TEXT PRIMARY KEY,
            state TEXT,
            data JSONB NOT NULL DEFAULT '{}'::jsonb,
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
        );
        ALTER TABLE fsm_states ENABLE ROW LEVEL SECURITY;
    """)


async def create_telegram_webhook_schema(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE TABLE IF NOT EXISTS telegram_webhook_updates (
            bot_id BIGINT NOT NULL,
            update_id BIGINT NOT NULL,
            received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            PRIMARY KEY (bot_id, update_id)
        );
        ALTER TABLE telegram_webhook_updates ENABLE ROW LEVEL SECURITY;
    """)


async def _create_initial_schema(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE EXTENSION IF NOT EXISTS vector;

        CREATE TABLE IF NOT EXISTS users (
            user_id BIGINT PRIMARY KEY,
            settings JSONB DEFAULT '{}'::jsonb,
            created_at TIMESTAMPTZ DEFAULT now(),
            status TEXT NOT NULL DEFAULT 'pending' CHECK (status IN ('pending', 'approved', 'rejected')),
            last_digest_at TIMESTAMPTZ,
            role TEXT NOT NULL DEFAULT 'user',
            eva_access TEXT NOT NULL DEFAULT 'none'
        );

        CREATE TABLE IF NOT EXISTS memories (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
            text TEXT NOT NULL,
            embedding VECTOR(768) NOT NULL,
            created_at TIMESTAMPTZ DEFAULT now(),
            tag TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_memories_user_id ON memories (user_id);

        CREATE TABLE IF NOT EXISTS reminders (
            id BIGSERIAL PRIMARY KEY,
            user_id BIGINT NOT NULL REFERENCES users (user_id) ON DELETE CASCADE,
            text TEXT NOT NULL,
            notify_at TIMESTAMPTZ NOT NULL,
            is_sent BOOLEAN DEFAULT false,
            created_at TIMESTAMPTZ DEFAULT now(),
            recurrence TEXT CHECK (recurrence IN ('daily', 'weekly', 'monthly'))
        );
        CREATE INDEX IF NOT EXISTS idx_reminders_notify_at ON reminders (notify_at, is_sent);

        CREATE TABLE IF NOT EXISTS eva_commands (
            id SERIAL PRIMARY KEY,
            requested_by BIGINT NOT NULL REFERENCES users (user_id),
            command_text TEXT NOT NULL,
            status TEXT NOT NULL DEFAULT 'pending',
            result_text TEXT,
            created_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            updated_at TIMESTAMPTZ NOT NULL DEFAULT now(),
            action_json TEXT
        );
        CREATE INDEX IF NOT EXISTS idx_eva_commands_status ON eva_commands (status);

        -- Эти таблицы обслуживает сервер через прямое подключение PostgreSQL.
        ALTER TABLE users ENABLE ROW LEVEL SECURITY;
        ALTER TABLE memories ENABLE ROW LEVEL SECURITY;
        ALTER TABLE reminders ENABLE ROW LEVEL SECURITY;
        ALTER TABLE eva_commands ENABLE ROW LEVEL SECURITY;
    """)
    await create_tasks_schema(conn)
    await create_chat_history_schema(conn)
    await create_fsm_schema(conn)
    await create_telegram_webhook_schema(conn)


async def _add_telegram_webhook_queue(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        ALTER TABLE telegram_webhook_updates
            ADD COLUMN payload TEXT,
            ADD COLUMN started_at TIMESTAMPTZ,
            ADD COLUMN finished_at TIMESTAMPTZ;

        CREATE INDEX telegram_webhook_pending_idx
            ON telegram_webhook_updates (bot_id, received_at, update_id)
            WHERE payload IS NOT NULL;
    """)


async def _add_agent_chat_requests(conn: asyncpg.Connection) -> None:
    await conn.execute("""
        CREATE TABLE agent_chat_requests (
            id BIGINT GENERATED ALWAYS AS IDENTITY (START WITH 4294967296) PRIMARY KEY,
            user_message_id BIGINT NOT NULL UNIQUE REFERENCES chat_messages (id) ON DELETE CASCADE,
            origin TEXT NOT NULL CHECK (origin IN ('telegram', 'voice', 'app')),
            answered_at TIMESTAMPTZ
        );
        ALTER TABLE agent_chat_requests ENABLE ROW LEVEL SECURITY;
    """)


MIGRATIONS = (
    (1, _create_initial_schema),
    (2, _add_telegram_webhook_queue),
    (3, _add_agent_chat_requests),
)


async def apply_migrations(conn: asyncpg.Connection) -> str:
    """Применяет непройденные версии и возвращает схему расширения pgvector."""
    async with conn.transaction():
        # При параллельном старте второй процесс дождётся фиксации первой транзакции.
        await conn.execute("SELECT pg_advisory_xact_lock(hashtext('eva.mnemonic.schema_migrations'))")
        if await conn.fetchval("SELECT to_regclass(format('%I.eva_schema_migrations', current_schema()))") is None:
            await conn.execute("""
                CREATE TABLE eva_schema_migrations (
                    version INTEGER PRIMARY KEY,
                    applied_at TIMESTAMPTZ NOT NULL DEFAULT now()
                );
                ALTER TABLE eva_schema_migrations ENABLE ROW LEVEL SECURITY;
            """)
        applied = {row["version"] for row in await conn.fetch("SELECT version FROM eva_schema_migrations")}
        for version, migrate in MIGRATIONS:
            if version in applied:
                continue
            await migrate(conn)
            await conn.execute("INSERT INTO eva_schema_migrations (version) VALUES ($1)", version)

        vector_schema = await conn.fetchval("""
            SELECT n.nspname
            FROM pg_extension AS ext
            JOIN pg_namespace AS n ON n.oid = ext.extnamespace
            WHERE ext.extname = 'vector'
        """)
        if vector_schema is None:
            raise RuntimeError("В PostgreSQL отсутствует расширение pgvector")
        return vector_schema
