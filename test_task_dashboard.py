"""Проверки текста, кнопок и переключения состояния задач."""

from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

import db
import handlers
from test_postgres_maintenance import postgres


def test_dashboard_keeps_visible_numbers_and_marks_completed_tasks():
    tasks = [
        {"id": 101, "user_seq": 1, "title": "Купить молоко", "status": "pending"},
        {"id": 104, "user_seq": 4, "title": "Починить кран", "status": "completed"},
    ]

    assert handlers.render_dashboard_text(tasks).splitlines()[-2:] == [
        "⏳ #1 — Купить молоко",
        "✅ #4 — <s>Починить кран</s>",
    ]


def _callback(data):
    return SimpleNamespace(
        data=data,
        from_user=SimpleNamespace(id=1),
        answer=AsyncMock(),
        message=SimpleNamespace(edit_text=AsyncMock(), answer=AsyncMock()),
    )


@pytest.mark.asyncio
async def test_new_dashboard_button_toggles_the_task_by_id(monkeypatch):
    task = {"id": 999, "user_seq": 7, "title": "Купить молоко", "status": "pending"}
    keyboard = handlers.build_dashboard_keyboard([task], "pending")
    button = next(button for row in keyboard.inline_keyboard for button in row if "#7" in button.text)
    assert button.text == "✅ Сделать #7"
    assert button.callback_data == "taskdash_id:999:pending"

    toggle = AsyncMock(return_value="completed")
    monkeypatch.setattr(handlers, "toggle_task_status", toggle)
    get_tasks = AsyncMock(return_value=[dict(task, status="completed")])
    monkeypatch.setattr(handlers, "get_user_tasks", get_tasks)
    callback = _callback(button.callback_data)

    await handlers.router.propagate_event(update_type="callback_query", event=callback)

    toggle.assert_awaited_once_with(user_id=1, task_id=999)
    get_tasks.assert_awaited_once_with(user_id=1)
    callback.message.edit_text.assert_awaited_once()
    callback.answer.assert_awaited_once_with()


@pytest.mark.asyncio
@pytest.mark.parametrize("data", [
    "taskdash_t:7:all",
    "taskdash_toggle:999:all",
    "taskdash_id:bad:all",
    "taskdash_id:9223372036854775808:all",
    "taskdash_id:999:unknown",
])
async def test_stale_or_invalid_button_asks_to_refresh_without_toggling(monkeypatch, data):
    toggle = AsyncMock()
    monkeypatch.setattr(handlers, "toggle_task_status", toggle)
    callback = _callback(data)

    await handlers.router.propagate_event(update_type="callback_query", event=callback)

    toggle.assert_not_awaited()
    callback.message.edit_text.assert_not_awaited()
    callback.answer.assert_awaited_once_with("Дашборд устарел, открой заново: /dashboard", show_alert=True)


@pytest.mark.asyncio
async def test_button_for_deleted_task_does_not_refresh_dashboard(monkeypatch):
    toggle = AsyncMock(return_value=None)
    monkeypatch.setattr(handlers, "toggle_task_status", toggle)
    callback = _callback("taskdash_id:101:all")

    await handlers.router.propagate_event(update_type="callback_query", event=callback)

    toggle.assert_awaited_once_with(user_id=1, task_id=101)
    callback.message.edit_text.assert_not_awaited()
    callback.answer.assert_awaited_once_with("Задача не найдена!", show_alert=True)


@pytest.mark.asyncio
async def test_task_toggle_checks_owner_and_ignores_reused_display_number(postgres):
    await postgres.execute("""
        CREATE TEMP TABLE tasks (
            id BIGINT PRIMARY KEY,
            user_id BIGINT NOT NULL,
            user_seq INTEGER NOT NULL,
            status TEXT NOT NULL
        );
        INSERT INTO tasks (id, user_id, user_seq, status)
        VALUES (999, 1, 7, 'pending'), (1000, 2, 7, 'pending');
    """)

    assert await db.toggle_task_status(user_id=1, task_id=101) is None
    assert await db.toggle_task_status(user_id=1, task_id=1000) is None
    assert await db.toggle_task_status(user_id=1, task_id=999) == "completed"
    assert await db.toggle_task_status(user_id=1, task_id=999) == "pending"
    assert await postgres.fetchval("SELECT status FROM tasks WHERE id = 1000") == "pending"


# ----- Ручной чек-лист для миграции на реальной БД -----
"""
ЧЕК-ЛИСТ ПРОВЕРКИ МИГРАЦИИ НА РЕАЛЬНОЙ БД
==========================================

1. ПОДГОТОВКА
   □ Сделать дамп БД: pg_dump eva_db > backup_before_migration.sql
   □ Проверить, что в таблице tasks есть записи: SELECT COUNT(*) FROM tasks;
   □ Записать количество задач на пользователя: SELECT user_id, COUNT(*) FROM tasks GROUP BY user_id;

2. ЗАПУСК МИГРАЦИИ
   □ Запустить бота: python main.py
   □ Миграция выполнится автоматически в create_tasks_table_if_not_exists()
   □ Проверить логи — нет ошибок при старте

3. ПРОВЕРКА СТРУКТУРЫ
   □ Колонка user_seq существует:
     SELECT column_name FROM information_schema.columns
     WHERE table_name = 'tasks' AND column_name = 'user_seq';

   □ Таблица task_counters существует:
     SELECT COUNT(*) FROM task_counters;

   □ Индекс создан:
     SELECT indexname FROM pg_indexes WHERE indexname = 'tasks_user_seq_uidx';

4. ПРОВЕРКА ДАННЫХ
   □ user_seq заполнен для всех задач:
     SELECT COUNT(*) FROM tasks WHERE user_seq IS NULL;  -- должно быть 0

   □ user_seq уникален в рамках пользователя:
     SELECT user_id, user_seq, COUNT(*)
     FROM tasks GROUP BY user_id, user_seq HAVING COUNT(*) > 1;  -- должно быть пусто

   □ task_counters.last_seq соответствует MAX(user_seq):
     SELECT t.user_id, MAX(t.user_seq) as max_seq, tc.last_seq
     FROM tasks t
     LEFT JOIN task_counters tc ON t.user_id = tc.user_id
     GROUP BY t.user_id, tc.last_seq;  -- max_seq должен равняться last_seq

5. ПРОВЕРКА ФУНКЦИОНАЛА В TELEGRAM
   □ Открыть дашборд: /dashboard
   □ Проверить формат: "⏳ #1 — Название" (БЕЗ "1. ⏳ #")
   □ Добавить новую задачу → проверить, что номер следующий (не 1)
   □ Переключить статус задачи → проверить, что номер не изменился
   □ Применить фильтр "В работе" → номера остались те же
   □ Удалить задачу → номера остальных не изменились
   □ Нажать на старую кнопку (если есть) → увидеть "Дашборд устарел, открой заново"

6. РОЛЛБЭК (при необходимости)
   □ Восстановить из дампа: psql eva_db < backup_before_migration.sql
   □ Или вручную:
     ALTER TABLE tasks DROP COLUMN IF EXISTS user_seq;
     DROP TABLE IF EXISTS task_counters;
     DROP INDEX IF EXISTS tasks_user_seq_uidx;
"""
