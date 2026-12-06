import json
import os
from dataclasses import dataclass
from typing import Any, Optional

import asyncpg
from pgvector.asyncpg import register_vector

DATABASE_URL = os.getenv("DATABASE_URL")

_pool: Optional[asyncpg.Pool] = None


async def _init_connection(conn: asyncpg.Connection) -> None:
    # Регистрируем тип vector, чтобы asyncpg умел кодировать/декодировать
    # эмбеддинги как обычные списки чисел Python (нужно для memory.py).
    await register_vector(conn)


async def init_db() -> None:
    """Создаёт пул соединений с Postgres и инициализирует необходимые таблицы."""
    global _pool
    if not DATABASE_URL:
        raise ValueError("❌ DATABASE_URL не задан в .env")
    _pool = await asyncpg.create_pool(
        dsn=DATABASE_URL,
        min_size=1,
        max_size=5,
        init=_init_connection,
        # Supabase Transaction pooler работает через PgBouncer в режиме
        # transaction, где соединения переиспользуются между запросами —
        # подготовленные выражения (prepared statements) там не работают.
        # asyncpg использует их по умолчанию, поэтому явно отключаем кэш.
        statement_cache_size=0,
    )
    
    # Автоматически создаем таблицу задач при запуске
    await create_tasks_table_if_not_exists()
    # Таблица истории диалога (нужна для контекста Gemini и локального мозга)
    await create_chat_history_table_if_not_exists()
    # Таблица состояний FSM: создание задач и т.д. переживают деплой
    await create_fsm_table_if_not_exists()
    await create_telegram_webhook_updates_table_if_not_exists()
    await cleanup_fsm_states()


async def close_db() -> None:
    global _pool
    if _pool is not None:
        await _pool.close()
        _pool = None


def get_pool() -> asyncpg.Pool:
    if _pool is None:
        raise RuntimeError(
            "База данных не инициализирована — вызови await init_db() при старте бота."
        )
    return _pool


def _serialize_settings(settings: Optional[dict]) -> str:
    return json.dumps(settings or {})


def _deserialize_settings(raw: Any) -> dict:
    if not raw:
        return {}
    if isinstance(raw, dict):
        return raw
    try:
        return json.loads(raw)
    except (TypeError, json.JSONDecodeError):
        return {}


# ----- Пользователи -----
async def add_user(
    user_id: int, settings: Optional[dict] = None, status: str = "pending", role: str = "user"
) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            INSERT INTO users (user_id, settings, status, role)
            VALUES ($1, $2::jsonb, $3, $4)
            ON CONFLICT (user_id) DO NOTHING
            """,
            user_id, _serialize_settings(settings), status, role,
        )


async def get_user(user_id: int) -> Optional[dict]:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT user_id, settings, status, role, eva_access, last_digest_at, created_at FROM users WHERE user_id = $1",
            user_id,
        )
    if row is None:
        return None
    return {
        "user_id": row["user_id"],
        "settings": _deserialize_settings(row["settings"]),
        "status": row["status"],
        "role": row["role"],
        "eva_access": row["eva_access"],
        "last_digest_at": row["last_digest_at"],
        "created_at": row["created_at"],
    }


async def set_user_role(user_id: int, role: str) -> bool:
    """role: 'user' или 'owner'. Владельцы могут отдавать команды Еве."""
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "UPDATE users SET role = $2 WHERE user_id = $1", user_id, role,
        )
    return int(result.split()[-1]) > 0


async def is_owner(user_id: int) -> bool:
    user = await get_user(user_id)
    return user is not None and user["role"] == "owner"


async def can_use_eva(user_id: int) -> bool:
    """Владелец — всегда может. Обычный пользователь — только если доступ выдан явно."""
    user = await get_user(user_id)
    if user is None:
        return False
    return user["role"] == "owner" or user["eva_access"] == "granted"


async def set_eva_access(user_id: int, access: str) -> bool:
    """access: 'none' | 'pending' | 'granted'."""
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "UPDATE users SET eva_access = $2 WHERE user_id = $1", user_id, access,
        )
    return int(result.split()[-1]) > 0


async def list_owner_ids() -> list[int]:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users WHERE role = 'owner'")
    return [row["user_id"] for row in rows]


async def list_eva_access_users() -> list[dict]:
    """Для просмотра владельцем — кто имеет/запросил доступ к Еве."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, role, eva_access
            FROM users
            WHERE role = 'owner' OR eva_access IN ('pending', 'granted')
            ORDER BY eva_access DESC, created_at
            """
        )
    return [dict(row) for row in rows]


async def set_user_status(user_id: int, status: str) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE users SET status = $2 WHERE user_id = $1", user_id, status,
        )


async def set_user_setting_key(user_id: int, key: str, value) -> bool:
    """
    Точечная запись одного ключа в settings через jsonb_set.
    Не затирает остальные ключи (timezone и др.), безопасна при гонках с фоновым циклом.
    """
    value_json = json.dumps(value, ensure_ascii=False)
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            """
            UPDATE users
            SET settings = jsonb_set(COALESCE(settings, '{}'::jsonb), ARRAY[$2::text], $3::jsonb, true)
            WHERE user_id = $1
            """,
            user_id, key, value_json,
        )
    return int(result.split()[-1]) > 0


async def claim_task_reminder_run(user_id: int, old_next_run: str, new_next_run: str) -> bool:
    """
    «Занимает» запуск напоминания: атомарно меняет next_run_at, только если он ещё равен old_next_run.
    Если два экземпляра бота (деплой на Render) работают одновременно — сообщение уйдёт только из одного.
    """
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            """
            UPDATE users
            SET settings = jsonb_set(settings, '{task_reminders,next_run_at}', to_jsonb($3::text), true)
            WHERE user_id = $1 AND settings->'task_reminders'->>'next_run_at' = $2
            """,
            user_id, old_next_run, new_next_run,
        )
    return int(result.split()[-1]) > 0


async def disable_task_reminders(user_id: int) -> None:
    """Выключает напоминания о задачах (например, если пользователь заблокировал бота)."""
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            UPDATE users
            SET settings = jsonb_set(settings, '{task_reminders,enabled}', 'false'::jsonb, true)
            WHERE user_id = $1 AND settings ? 'task_reminders'
            """,
            user_id,
        )


async def get_users_with_task_reminders() -> list[dict]:
    """Пользователи с включёнными напоминаниями о задачах."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, settings
            FROM users
            WHERE settings->'task_reminders'->>'enabled' = 'true'
            """
        )
    return [dict(row) for row in rows]


async def update_user_settings(user_id: int, settings: dict) -> bool:
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "UPDATE users SET settings = $2::jsonb WHERE user_id = $1",
            user_id, _serialize_settings(settings),
        )
    return int(result.split()[-1]) > 0


async def user_exists(user_id: int) -> bool:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT 1 FROM users WHERE user_id = $1 LIMIT 1", user_id
        )
    return row is not None


async def list_users(limit: int = 50) -> list[dict]:
    """Для админ-команды /users — последние зарегистрированные пользователи."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT user_id, status, created_at
            FROM users
            ORDER BY created_at DESC
            LIMIT $1
            """,
            limit,
        )
    return [dict(row) for row in rows]


async def list_approved_users() -> list[int]:
    """Для дайджестов и рассылок — только одобренные пользователи."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch("SELECT user_id FROM users WHERE status = 'approved'")
    return [row["user_id"] for row in rows]


async def set_last_digest_at(user_id: int) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE users SET last_digest_at = now() WHERE user_id = $1", user_id
        )


async def get_stats() -> dict:
    """Для админ-команды /stats."""
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT
                (SELECT count(*) FROM users) AS total_users,
                (SELECT count(*) FROM users WHERE status = 'approved') AS approved_users,
                (SELECT count(*) FROM users WHERE status = 'pending') AS pending_users,
                (SELECT count(*) FROM memories) AS total_memories,
                (SELECT count(*) FROM reminders WHERE is_sent = false) AS active_reminders
            """
        )
    return dict(row)


# ----- Напоминания -----
async def add_reminder(
    user_id: int, text: str, notify_at, recurrence: Optional[str] = None
) -> int:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO reminders (user_id, text, notify_at, recurrence)
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
            user_id, text, notify_at, recurrence,
        )
    return row["id"]


async def get_due_reminders() -> list[dict]:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, text, notify_at, recurrence
            FROM reminders
            WHERE notify_at <= now() AND is_sent = false
            """
        )
    return [dict(row) for row in rows]


async def mark_reminder_sent(reminder_id: int) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            "UPDATE reminders SET is_sent = true WHERE id = $1", reminder_id
        )


async def reschedule_reminder(reminder_id: int, recurrence: str) -> None:
    """Переносит повторяющееся напоминание на следующий срок, не помечая его отправленным."""
    interval = {"daily": "1 day", "weekly": "7 days", "monthly": "1 month"}[recurrence]
    async with get_pool().acquire() as conn:
        await conn.execute(
            f"UPDATE reminders SET notify_at = notify_at + interval '{interval}' WHERE id = $1",
            reminder_id,
        )


async def snooze_reminder(reminder_id: int, minutes: int = 60) -> None:
    """Откладывает напоминание на N минут и снова делает его активным."""
    async with get_pool().acquire() as conn:
        await conn.execute(
            f"UPDATE reminders SET notify_at = now() + interval '{minutes} minutes', is_sent = false WHERE id = $1",
            reminder_id,
        )


async def get_user_reminders(user_id: int) -> list[dict]:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, text, notify_at, is_sent, recurrence
            FROM reminders
            WHERE user_id = $1
            ORDER BY notify_at
            """,
            user_id,
        )
    return [dict(row) for row in rows]


async def delete_reminder(reminder_id: int, user_id: int) -> bool:
    """Удаляет напоминание, только если оно принадлежит этому же пользователю."""
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM reminders WHERE id = $1 AND user_id = $2",
            reminder_id, user_id,
        )
    return int(result.split()[-1]) > 0


# ----- Память (списки/удаление — сам поиск по смыслу остался в memory.py) -----
async def get_user_memories(user_id: int, limit: int = 10) -> list[dict]:
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, text, tag, created_at
            FROM memories
            WHERE user_id = $1
            ORDER BY created_at DESC
            LIMIT $2
            """,
            user_id, limit,
        )
    return [dict(row) for row in rows]


async def delete_memory(memory_id: int, user_id: int) -> bool:
    """Удаляет запись, только если она принадлежит этому же пользователю."""
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM memories WHERE id = $1 AND user_id = $2",
            memory_id, user_id,
        )
    return int(result.split()[-1]) > 0


async def get_recent_memories(user_id: int, hours: int = 24) -> list[dict]:
    """Для дневного дайджеста — записи за последние N часов."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            f"""
            SELECT text, tag, created_at
            FROM memories
            WHERE user_id = $1 AND created_at >= now() - interval '{hours} hours'
            ORDER BY created_at
            """,
            user_id,
        )
    return [dict(row) for row in rows]


# ----- Команды для desktop-агента Евы -----
async def add_eva_command(
    requested_by: int, command_text: str, action_json: Optional[str] = None, status: str = "pending"
) -> int:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            INSERT INTO eva_commands (requested_by, command_text, action_json, status)
            VALUES ($1, $2, $3, $4)
            RETURNING id
            """,
            requested_by, command_text, action_json, status,
        )
    return row["id"]


async def get_pending_eva_commands() -> list[dict]:
    """Команды, которые ещё не были отправлены ни одному агенту.
    Команды в статусе 'awaiting_confirmation' сюда не попадают —
    они ждут решения владельца в Telegram, а не подключения агента."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, requested_by, command_text, action_json
            FROM eva_commands
            WHERE status = 'pending'
            ORDER BY created_at
            """
        )
    return [dict(row) for row in rows]


async def get_eva_command(command_id: int) -> Optional[dict]:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            """
            SELECT id, requested_by, command_text, action_json, status, result_text
            FROM eva_commands WHERE id = $1
            """,
            command_id,
        )
    return dict(row) if row else None


async def update_eva_command_status(
    command_id: int, status: str, result_text: Optional[str] = None
) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            UPDATE eva_commands
            SET status = $2, result_text = $3, updated_at = now()
            WHERE id = $1
            """,
            command_id, status, result_text,
        )


# ----- Задачи (Tasks) -----
async def create_tasks_table_if_not_exists() -> None:
    """
    Создаёт таблицу tasks и таблицу task_counters, если их ещё нет.
    Выполняет бэкфилл user_seq для существующих строк.
    Идемпотентна — безопасна при каждом запуске.
    """
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            # 1. Добавляем колонку user_seq, если её нет
            await conn.execute(
                """
                ALTER TABLE tasks ADD COLUMN IF NOT EXISTS user_seq INT;
                """
            )

            # 2. Создаём таблицу счётчиков пользователей, если её нет
            await conn.execute(
                """
                CREATE TABLE IF NOT EXISTS task_counters (
                    user_id BIGINT PRIMARY KEY,
                    last_seq INT NOT NULL DEFAULT 0
                );
                """
            )

            # 3. Бэкфилл: назначаем user_seq там, где он NULL
            # ROW_NUMBER() даёт 1,2,3... в порядке created_at, id
            await conn.execute(
                """
                UPDATE tasks AS t
                SET user_seq = sub.user_seq
                FROM (
                    SELECT id, ROW_NUMBER() OVER (PARTITION BY user_id ORDER BY created_at, id) AS user_seq
                    FROM tasks
                ) AS sub
                WHERE t.id = sub.id AND t.user_seq IS NULL;
                """
            )

            # 4. Синхронизируем task_counters.last_seq = MAX(user_seq) по пользователю
            # UPSERT: вставляем новых, обновляем существующих
            await conn.execute(
                """
                INSERT INTO task_counters (user_id, last_seq)
                SELECT user_id, MAX(user_seq)
                FROM tasks
                GROUP BY user_id
                ON CONFLICT (user_id) DO UPDATE SET last_seq = EXCLUDED.last_seq;
                """
            )

            # 5. Создаём уникальный индекс на (user_id, user_seq)
            await conn.execute(
                """
                CREATE UNIQUE INDEX IF NOT EXISTS tasks_user_seq_uidx
                ON tasks (user_id, user_seq);
                """
            )


async def _next_user_seq(conn, user_id: int) -> int:
    """
    Следующий номер задачи пользователя = MAX(user_seq) + 1 по существующим задачам
    (при пустом списке — 1). Строка счётчика блокируется FOR UPDATE, чтобы два
    параллельных добавления не получили один и тот же номер.
    Вызывать только внутри транзакции.
    """
    # Гарантируем, что строка счётчика существует, и блокируем её
    await conn.execute(
        """
        INSERT INTO task_counters (user_id, last_seq)
        VALUES ($1, 0)
        ON CONFLICT (user_id) DO NOTHING
        """,
        user_id,
    )
    await conn.fetchval(
        "SELECT last_seq FROM task_counters WHERE user_id = $1 FOR UPDATE", user_id
    )
    # Считаем от реально существующих задач, а не от «залипшего» счётчика
    next_seq = await conn.fetchval(
        "SELECT COALESCE(MAX(user_seq), 0) + 1 FROM tasks WHERE user_id = $1", user_id
    )
    await conn.execute(
        "UPDATE task_counters SET last_seq = $2 WHERE user_id = $1", user_id, next_seq
    )
    return next_seq


async def add_single_task(user_id: int, title: str) -> int:
    """
    Добавляет одну задачу для пользователя.
    Номер = MAX(user_seq) + 1 (см. _next_user_seq), при пустом списке — 1.
    Возвращает user_seq (номер задачи для пользователя).
    """
    (user_seq,) = await add_tasks_batch(user_id, [title])
    return user_seq


async def add_tasks_batch(user_id: int, tasks_titles: list[str]) -> list[int]:
    """
    Массово добавляет список задач в одной транзакции.
    Номера идут подряд от MAX(user_seq) + 1 (см. _next_user_seq).
    Возвращает список user_seq (номера задач для пользователя).
    """
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            inserted_seqs = []
            for title in tasks_titles:
                user_seq = await _next_user_seq(conn, user_id)

                # Вставляем задачу с полученным номером
                await conn.execute(
                    """
                    INSERT INTO tasks (user_id, title, user_seq)
                    VALUES ($1, $2, $3)
                    """,
                    user_id, title, user_seq,
                )
                inserted_seqs.append(user_seq)
            return inserted_seqs


async def get_user_tasks(user_id: int) -> list[dict]:
    """Возвращает все задачи пользователя с их user_seq."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, user_id, title, status, created_at, user_seq
            FROM tasks
            WHERE user_id = $1
            ORDER BY created_at DESC
            """,
            user_id,
        )
    return [dict(row) for row in rows]


async def toggle_task_status(user_id: int, task_id: int) -> Optional[str]:
    """Переключает статус задачи владельца по её постоянному ID."""
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            row = await conn.fetchrow(
                "SELECT status FROM tasks WHERE user_id = $1 AND id = $2 FOR UPDATE",
                user_id, task_id,
            )
            if not row:
                return None
            new_status = "completed" if row["status"] == "pending" else "pending"
            await conn.execute(
                "UPDATE tasks SET status = $3 WHERE user_id = $1 AND id = $2",
                user_id, task_id, new_status,
            )
            return new_status


async def edit_task_title(user_id: int, user_seq: int, new_title: str) -> bool:
    """
    Обновляет название задачи.
    Использует (user_id, user_seq) вместо глобального id — безопасность.
    Возвращает True, если задача обновлена.
    """
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "UPDATE tasks SET title = $3 WHERE user_id = $1 AND user_seq = $2",
            user_id, user_seq, new_title,
        )
    return int(result.split()[-1]) > 0


async def clear_completed_tasks(user_id: int) -> int:
    """Удаляет все завершённые задачи пользователя."""
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM tasks WHERE user_id = $1 AND status = 'completed'", user_id
        )
    return int(result.split()[-1])


# ----- История диалога (контекст для Gemini и локального мозга) -----
async def create_chat_history_table_if_not_exists() -> None:
    """Создаёт таблицу chat_messages и индекс по (user_id, created_at). Идемпотентна."""
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS chat_messages (
                id BIGSERIAL PRIMARY KEY,
                user_id BIGINT NOT NULL,
                role TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
                text TEXT NOT NULL,
                created_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )
        await conn.execute(
            """
            CREATE INDEX IF NOT EXISTS chat_messages_user_created_idx
            ON chat_messages (user_id, created_at DESC)
            """
        )
        # Telegram выдаёт идентификаторы сообщений отдельно для каждого чата.
        await conn.execute(
            """
            ALTER TABLE chat_messages
                ADD COLUMN IF NOT EXISTS tg_message_id BIGINT,
                ADD COLUMN IF NOT EXISTS tg_chat_id BIGINT,
                ADD COLUMN IF NOT EXISTS memory_id BIGINT
            """
        )


async def _insert_chat_message(
    conn: asyncpg.Connection, user_id: int, role: str, text: str,
    tg_message_id: Optional[int], tg_chat_id: Optional[int],
    memory_id: Optional[int] = None,
) -> int:
    return await conn.fetchval(
        """
        INSERT INTO chat_messages (user_id, role, text, tg_message_id, tg_chat_id, memory_id)
        VALUES ($1, $2, $3, $4, $5, $6)
        RETURNING id
        """,
        user_id, role, text, tg_message_id, tg_chat_id, memory_id,
    )


async def add_chat_message(
    user_id: int, role: str, text: str, tg_message_id: Optional[int] = None
) -> int:
    """Сохраняет реплику агента. Переданные Telegram ID относятся к личному чату."""
    async with get_pool().acquire() as conn:
        return await _insert_chat_message(
            conn, user_id, role, text, tg_message_id,
            user_id if tg_message_id is not None else None,
        )


async def add_chat_exchange(
    user_id: int, user_text: str, assistant_text: str, tg_chat_id: Optional[int],
    user_tg_message_id: Optional[int], assistant_tg_message_id: Optional[int],
    embedding: Optional[list[float]] = None, tag: Optional[str] = None,
) -> tuple[int, int]:
    """Сохраняет пару реплик и, если передан эмбеддинг, связанную память."""
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            memory_id = None
            if embedding is not None:
                memory_id = await conn.fetchval(
                    """
                    INSERT INTO memories (user_id, text, embedding, tag)
                    VALUES ($1, $2, $3, $4)
                    RETURNING id
                    """,
                    user_id, user_text, embedding, tag,
                )
            user_row_id = await _insert_chat_message(
                conn, user_id, "user", user_text, user_tg_message_id, tg_chat_id, memory_id
            )
            assistant_row_id = await _insert_chat_message(
                conn, user_id, "assistant", assistant_text, assistant_tg_message_id, tg_chat_id
            )
    return user_row_id, assistant_row_id


async def get_recent_chat_messages(user_id: int, limit: int = 15) -> list[dict]:
    """Последние N сообщений диалога, от старых к новым (в таком порядке их ждёт модель)."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT role, text FROM (
                SELECT role, text, created_at, id
                FROM chat_messages
                WHERE user_id = $1
                ORDER BY created_at DESC, id DESC
                LIMIT $2
            ) AS last_msgs
            ORDER BY created_at, id
            """,
            user_id, limit,
        )
    return [dict(row) for row in rows]


async def get_chat_messages_with_ids(user_id: int, limit: int = 100) -> list[dict]:
    """Последние N реплик с id и временем (от старых к новым) — для окна приложения."""
    async with get_pool().acquire() as conn:
        rows = await conn.fetch(
            """
            SELECT id, role, text, created_at FROM (
                SELECT id, role, text, created_at
                FROM chat_messages
                WHERE user_id = $1
                ORDER BY created_at DESC, id DESC
                LIMIT $2
            ) AS last_msgs
            ORDER BY created_at, id
            """,
            user_id, limit,
        )
    return [
        {
            "id": r["id"],
            "role": r["role"],
            "text": r["text"],
            "created_at": r["created_at"].isoformat(),
        }
        for r in rows
    ]


@dataclass(frozen=True)
class ChatDeletion:
    message_ids: list[int]
    telegram_ids: list[int]
    memories_deleted: int


async def delete_dialog_data(user_id: int, ids: Optional[list[int]] = None) -> ChatDeletion:
    """Удаляет выбранные реплики и их память. Без списка стирает и всю память."""
    async with get_pool().acquire() as conn:
        result = await conn.fetchrow(
            """
            WITH deleted_messages AS (
                DELETE FROM chat_messages
                WHERE user_id = $1 AND ($2::bigint[] IS NULL OR id = ANY($2))
                RETURNING id, memory_id, tg_chat_id, tg_message_id, created_at
            ), deleted_memories AS (
                DELETE FROM memories
                WHERE user_id = $1
                  AND ($2::bigint[] IS NULL OR id IN (SELECT memory_id FROM deleted_messages))
                RETURNING id
            )
            SELECT
                ARRAY(SELECT id FROM deleted_messages ORDER BY id) AS message_ids,
                ARRAY(
                    SELECT DISTINCT tg_message_id
                    FROM deleted_messages
                    WHERE tg_chat_id = $1 AND tg_message_id IS NOT NULL
                      AND created_at > now() - INTERVAL '48 hours'
                    ORDER BY tg_message_id
                ) AS telegram_ids,
                (SELECT count(*) FROM deleted_memories) AS memories_deleted
            """,
            user_id, ids,
        )
    return ChatDeletion(
        result["message_ids"], result["telegram_ids"], result["memories_deleted"]
    )


async def delete_chat_messages(user_id: int, ids: list[int]) -> list[int]:
    """Совместимый ответ для агента. Возвращает удаляемые сообщения личного чата."""
    if not ids:
        return []
    return (await delete_dialog_data(user_id, ids)).telegram_ids


# ----- Состояния FSM (aiogram) -----
FSM_STALE_DAYS = 7


async def create_fsm_table_if_not_exists() -> None:
    """Создаёт таблицу состояний FSM, если её ещё нет."""
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            CREATE TABLE IF NOT EXISTS fsm_states (
                state_key TEXT PRIMARY KEY,
                state TEXT,
                data JSONB NOT NULL DEFAULT '{}'::jsonb,
                updated_at TIMESTAMPTZ NOT NULL DEFAULT now()
            )
            """
        )


async def _fsm_delete_if_empty(conn, state_key: str) -> None:
    """Если состояния и данных нет, удаляем строку, чтобы таблица не пухла."""
    await conn.execute(
        "DELETE FROM fsm_states WHERE state_key = $1 AND state IS NULL AND data = '{}'::jsonb",
        state_key,
    )


async def fsm_get_state(state_key: str) -> Optional[str]:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT state FROM fsm_states WHERE state_key = $1", state_key
        )
    return row["state"] if row else None


async def fsm_get_data(state_key: str) -> dict:
    async with get_pool().acquire() as conn:
        row = await conn.fetchrow(
            "SELECT data FROM fsm_states WHERE state_key = $1", state_key
        )
    if not row:
        return {}
    # asyncpg без кодека отдаёт jsonb строкой, поэтому разбираем сами
    return _deserialize_settings(row["data"])


async def fsm_set_state(state_key: str, state: Optional[str]) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            INSERT INTO fsm_states (state_key, state, data, updated_at)
            VALUES ($1, $2, '{}'::jsonb, now())
            ON CONFLICT (state_key) DO UPDATE
            SET state = EXCLUDED.state, updated_at = now()
            """,
            state_key, state,
        )
        await _fsm_delete_if_empty(conn, state_key)


async def fsm_set_data(state_key: str, data: dict) -> None:
    async with get_pool().acquire() as conn:
        await conn.execute(
            """
            INSERT INTO fsm_states (state_key, state, data, updated_at)
            VALUES ($1, NULL, $2::jsonb, now())
            ON CONFLICT (state_key) DO UPDATE
            SET data = EXCLUDED.data, updated_at = now()
            """,
            state_key, json.dumps(data or {}, ensure_ascii=False),
        )
        await _fsm_delete_if_empty(conn, state_key)


# ----- Повторная доставка вебхука Telegram -----
TELEGRAM_WEBHOOK_UPDATE_KEEP_HOURS = 48


async def create_telegram_webhook_updates_table_if_not_exists() -> None:
    async with get_pool().acquire() as conn:
        async with conn.transaction():
            await conn.execute("""
                CREATE TABLE IF NOT EXISTS telegram_webhook_updates (
                    bot_id BIGINT NOT NULL,
                    update_id BIGINT NOT NULL,
                    received_at TIMESTAMPTZ NOT NULL DEFAULT now(),
                    PRIMARY KEY (bot_id, update_id)
                )
            """)
            # Таблица нужна только серверному подключению PostgreSQL.
            await conn.execute("ALTER TABLE telegram_webhook_updates ENABLE ROW LEVEL SECURITY")


async def claim_telegram_webhook_update(bot_id: int, update_id: int) -> bool:
    """Регистрирует Update и возвращает True только для первой доставки."""
    async with get_pool().acquire() as conn:
        inserted = await conn.fetchval("""
            INSERT INTO telegram_webhook_updates (bot_id, update_id)
            VALUES ($1, $2)
            ON CONFLICT (bot_id, update_id) DO NOTHING
            RETURNING TRUE
        """, bot_id, update_id)
    return inserted is True


async def cleanup_telegram_webhook_updates() -> int:
    async with get_pool().acquire() as conn:
        result = await conn.execute("""
            DELETE FROM telegram_webhook_updates
            WHERE received_at < now() - make_interval(hours => $1)
        """, TELEGRAM_WEBHOOK_UPDATE_KEEP_HOURS)
    return int(result.split()[-1])


# ----- Очистка устаревших данных -----
EVA_COMMANDS_KEEP_DAYS = 30        # завершённые команды (done/error/cancelled) храним столько дней
EVA_COMMANDS_STALE_DAYS = 7        # зависшие pending / awaiting_confirmation старше этого срока не нужны
CHAT_MESSAGES_KEEP_PER_USER = 200  # сколько последних реплик диалога хранить на пользователя


async def cleanup_eva_commands() -> int:
    """Удаляет старые команды Евы. Возвращает, сколько строк удалено."""
    async with get_pool().acquire() as conn:
        # Завершённые команды: результат давно доставлен в Telegram, хранить незачем
        finished = await conn.execute(
            """
            DELETE FROM eva_commands
            WHERE status NOT IN ('pending', 'awaiting_confirmation')
              AND COALESCE(updated_at, created_at) < now() - make_interval(days => $1)
            """,
            EVA_COMMANDS_KEEP_DAYS,
        )
        # Зависшие команды: выполнять их спустя неделю уже небезопасно
        stale = await conn.execute(
            """
            DELETE FROM eva_commands
            WHERE status IN ('pending', 'awaiting_confirmation')
              AND COALESCE(updated_at, created_at) < now() - make_interval(days => $1)
            """,
            EVA_COMMANDS_STALE_DAYS,
        )
    return int(finished.split()[-1]) + int(stale.split()[-1])


async def cleanup_chat_messages() -> int:
    """Оставляет только последние CHAT_MESSAGES_KEEP_PER_USER реплик на пользователя."""
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            """
            DELETE FROM chat_messages
            WHERE id IN (
                SELECT id FROM (
                    SELECT id, ROW_NUMBER() OVER (
                        PARTITION BY user_id ORDER BY created_at DESC, id DESC
                    ) AS rn
                    FROM chat_messages
                ) AS ranked
                WHERE rn > $1
            )
            """,
            CHAT_MESSAGES_KEEP_PER_USER,
        )
    return int(result.split()[-1])


async def cleanup_fsm_states() -> int:
    """Удаляет неактивные состояния FSM и возвращает число удалённых записей."""
    async with get_pool().acquire() as conn:
        result = await conn.execute(
            "DELETE FROM fsm_states WHERE updated_at < now() - make_interval(days => $1)",
            FSM_STALE_DAYS,
        )
    return int(result.split()[-1])
