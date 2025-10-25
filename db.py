# db.py
import sqlite3
from datetime import datetime
from typing import Optional, Tuple, Any
from config import DB_PATH

def _connect():
    return sqlite3.connect(DB_PATH)

def init_db() -> None:
    """Создаёт/мигрирует таблицы users и tasks."""
    with _connect() as conn:
        # --- users ---
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS users (
                user_id    INTEGER PRIMARY KEY,
                name       TEXT NOT NULL,
                username   TEXT,
                first_seen TEXT NOT NULL,
                updated_at TEXT NOT NULL,
                setting    TEXT
            )
            """
        )
        # на случай старых БД без колонки setting
        cur = conn.execute("PRAGMA table_info(users)")
        cols = [row[1] for row in cur.fetchall()]
        if "setting" not in cols:
            conn.execute("ALTER TABLE users ADD COLUMN setting TEXT")

        # --- tasks ---
        conn.execute(
            """
            CREATE TABLE IF NOT EXISTS tasks (
                id          INTEGER PRIMARY KEY AUTOINCREMENT,
                user_id     INTEGER NOT NULL,
                title       TEXT    NOT NULL,
                description TEXT,
                deadline    TEXT    NOT NULL,   -- формат HH:MM
                created_at  TEXT    NOT NULL,
                completed   INTEGER NOT NULL DEFAULT 0
            )
            """
        )
        # миграция description для старых БД
        cur = conn.execute("PRAGMA table_info(tasks)")
        tcols = [row[1] for row in cur.fetchall()]
        if "description" not in tcols:
            conn.execute("ALTER TABLE tasks ADD COLUMN description TEXT")

        # миграция completed_at для фиксации даты/времени завершения
        if "completed_at" not in tcols:
            conn.execute("ALTER TABLE tasks ADD COLUMN completed_at TEXT")

        conn.commit()

def save_user(user_id: int, name: str, username: Optional[str]) -> None:
    """Вставляет или обновляет имя пользователя по user_id."""
    now = datetime.utcnow().isoformat()
    with _connect() as conn:
        conn.execute(
            """
            INSERT INTO users (user_id, name, username, first_seen, updated_at)
            VALUES (?, ?, ?, ?, ?)
            ON CONFLICT(user_id) DO UPDATE SET
                name       = excluded.name,
                username   = excluded.username,
                updated_at = excluded.updated_at
            """,
            (user_id, name, username, now, now),
        )
        conn.commit()

def save_setting(user_id: int, setting_code: str) -> None:
    """Сохраняет выбранный пользователем сеттинг в users.setting."""
    now = datetime.utcnow().isoformat()
    with _connect() as conn:
        conn.execute(
            """
            UPDATE users
               SET setting = ?, updated_at = ?
             WHERE user_id = ?
            """,
            (setting_code, now, user_id),
        )
        conn.commit()

def get_user_name(user_id: int) -> Optional[str]:
    """Возвращает имя пользователя по user_id или None, если не найден."""
    with _connect() as conn:
        cur = conn.execute("SELECT name FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        return row[0] if row else None

def get_user_setting(user_id: int) -> Optional[str]:
    """Возвращает код сеттинга (например, 'scifi', 'fantasy', ...) или None."""
    with _connect() as conn:
        cur = conn.execute("SELECT setting FROM users WHERE user_id = ?", (user_id,))
        row = cur.fetchone()
        return row[0] if row else None

def add_task(user_id: int, title: str, deadline_hm: str, description: Optional[str] = None) -> int:
    """Создаёт задачу. Возвращает id созданной записи."""
    now = datetime.utcnow().isoformat()
    with _connect() as conn:
        cur = conn.execute(
            """
            INSERT INTO tasks (user_id, title, description, deadline, created_at, completed)
            VALUES (?, ?, ?, ?, ?, 0)
            """,
            (user_id, title, description, deadline_hm, now),
        )
        conn.commit()
        return cur.lastrowid
    
def mark_task_completed(user_id: int, task_id: int) -> bool:
    """Помечает задачу завершённой и проставляет completed_at. Возвращает True, если обновлена хотя бы одна запись."""
    now = datetime.utcnow().isoformat()
    with _connect() as conn:
        cur = conn.execute(
            """
            UPDATE tasks
               SET completed    = 1,
                   completed_at = ?
             WHERE user_id = ? AND id = ?
            """,
            (now, user_id, task_id),
        )
        conn.commit()
        return cur.rowcount > 0


def list_active_tasks(user_id: int):
    """
    Активные (незавершённые) задачи пользователя.
    Кортежи: (id, title, deadline, completed)
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT id, title, deadline, completed
              FROM tasks
             WHERE user_id = ? AND completed = 0
             ORDER BY deadline ASC, id ASC
            """,
            (user_id,),
        )
        return cur.fetchall()


def list_completed_tasks(user_id: int, limit: int = 50):
    """
    Завершённые задачи пользователя, свежие сверху.
    Кортежи: (id, title, deadline, completed)
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT id, title, deadline, completed
              FROM tasks
             WHERE user_id = ? AND completed = 1
             ORDER BY COALESCE(completed_at, created_at) DESC, id DESC
             LIMIT ?
            """,
            (user_id, limit),
        )
        return cur.fetchall()


def count_completed_today(user_id: int) -> int:
    """
    Кол-во задач, завершённых СЕГОДНЯ (по локальной дате сервера).
    """
    today = datetime.now().date()
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT completed_at
              FROM tasks
             WHERE user_id = ? AND completed = 1 AND completed_at IS NOT NULL
            """,
            (user_id,),
        )
        rows = cur.fetchall()

    n = 0
    for (ts,) in rows:
        try:
            d = datetime.fromisoformat(ts).date()
            if d == today:
                n += 1
        except Exception:
            pass
    return n

def list_tasks(user_id: int):
    """
    Возвращает список задач пользователя.
    Кортежи формата: (id, title, deadline, completed)
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT id, title, deadline, completed
              FROM tasks
             WHERE user_id = ?
             ORDER BY completed ASC, deadline ASC, id ASC
            """,
            (user_id,),
        )
        return cur.fetchall()

def get_task(user_id: int, task_id: int) -> Optional[Tuple[Any, ...]]:
    """
    Возвращает задачу пользователя по id.
    Формат: (id, title, description, deadline, completed)
    """
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT id, title, description, deadline, completed
              FROM tasks
             WHERE user_id = ? AND id = ?
            """,
            (user_id, task_id),
        )
        return cur.fetchone()

def set_task_image_file_id(user_id: int, task_id: int, file_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE tasks SET image_file_id = ? WHERE user_id = ? AND id = ?",
            (file_id, user_id, task_id),
        )


def list_completed_titles_today(user_id: int) -> list[str]:
    """
    Возвращает список названий задач, завершённых сегодня (локальная дата сервера).
    Порядок — от самых свежих к более ранним.
    """
    today = datetime.now().date()
    with _connect() as conn:
        cur = conn.execute(
            """
            SELECT title, completed_at
              FROM tasks
             WHERE user_id = ? AND completed = 1 AND completed_at IS NOT NULL
             ORDER BY completed_at DESC
            """,
            (user_id,),
        )
        rows = cur.fetchall()

    titles = []
    for title, completed_at in rows:
        try:
            dt = datetime.fromisoformat(completed_at)
        except Exception:
            continue
        if dt.date() == today:
            titles.append(title)
    return titles
