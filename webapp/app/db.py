"""SQLite persistence for chats.

Two tables: ``conversations`` and ``messages``. Assistant messages keep the
tool-call trace (``steps``) as JSON so the UI can replay how an answer was
produced after a page reload.
"""

from __future__ import annotations

import json
import sqlite3
import time
import uuid
from typing import Any, Iterable

from . import config

SCHEMA = """
CREATE TABLE IF NOT EXISTS conversations (
    id          TEXT PRIMARY KEY,
    title       TEXT NOT NULL,
    created_at  REAL NOT NULL,
    updated_at  REAL NOT NULL
);
CREATE TABLE IF NOT EXISTS messages (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    conversation_id TEXT NOT NULL,
    role            TEXT NOT NULL,
    content         TEXT NOT NULL,
    steps           TEXT,
    created_at      REAL NOT NULL,
    FOREIGN KEY (conversation_id) REFERENCES conversations(id) ON DELETE CASCADE
);
CREATE INDEX IF NOT EXISTS idx_messages_conversation
    ON messages(conversation_id, id);
"""


def _connect() -> sqlite3.Connection:
    config.DATA_DIR.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(config.DB_PATH), timeout=15)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA foreign_keys = ON")
    conn.execute("PRAGMA journal_mode = WAL")
    return conn


def init_db() -> None:
    with _connect() as conn:
        conn.executescript(SCHEMA)


def _title_from(text: str) -> str:
    clean = " ".join((text or "").split())
    if not clean:
        return "New chat"
    return clean[:60] + ("…" if len(clean) > 60 else "")


def create_conversation(title: str = "New chat") -> dict[str, Any]:
    now = time.time()
    conv_id = uuid.uuid4().hex[:12]
    with _connect() as conn:
        conn.execute(
            "INSERT INTO conversations (id, title, created_at, updated_at) VALUES (?, ?, ?, ?)",
            (conv_id, title or "New chat", now, now),
        )
    return {"id": conv_id, "title": title or "New chat", "created_at": now, "updated_at": now}


def list_conversations() -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT c.id, c.title, c.created_at, c.updated_at,
                   (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
            FROM conversations c
            ORDER BY c.updated_at DESC
            """
        ).fetchall()
    return [dict(row) for row in rows]


def get_conversation(conv_id: str) -> dict[str, Any] | None:
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversations WHERE id = ?",
            (conv_id,),
        ).fetchone()
    return dict(row) if row else None


def ensure_conversation(conv_id: str | None, first_message: str) -> dict[str, Any]:
    """Return an existing conversation or create one titled from the message."""
    if conv_id:
        existing = get_conversation(conv_id)
        if existing:
            return existing
    return create_conversation(_title_from(first_message))


def rename_conversation(conv_id: str, title: str) -> dict[str, Any] | None:
    with _connect() as conn:
        conn.execute(
            "UPDATE conversations SET title = ?, updated_at = ? WHERE id = ?",
            (title.strip()[:120] or "Untitled", time.time(), conv_id),
        )
    return get_conversation(conv_id)


def touch_conversation(conv_id: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?", (time.time(), conv_id)
        )


def delete_conversation(conv_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM conversations WHERE id = ?", (conv_id,))
        conn.execute("DELETE FROM messages WHERE conversation_id = ?", (conv_id,))
    return cur.rowcount > 0


def add_message(
    conv_id: str,
    role: str,
    content: str,
    steps: Iterable[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    now = time.time()
    steps_json = json.dumps(list(steps), ensure_ascii=False) if steps else None
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO messages (conversation_id, role, content, steps, created_at)"
            " VALUES (?, ?, ?, ?, ?)",
            (conv_id, role, content, steps_json, now),
        )
        conn.execute(
            "UPDATE conversations SET updated_at = ? WHERE id = ?", (now, conv_id)
        )
    return {
        "id": cur.lastrowid,
        "conversation_id": conv_id,
        "role": role,
        "content": content,
        "steps": list(steps) if steps else [],
        "created_at": now,
    }


def get_messages(conv_id: str) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, role, content, steps, created_at FROM messages"
            " WHERE conversation_id = ? ORDER BY id ASC",
            (conv_id,),
        ).fetchall()
    messages = []
    for row in rows:
        item = dict(row)
        try:
            item["steps"] = json.loads(item["steps"]) if item["steps"] else []
        except (json.JSONDecodeError, TypeError):
            item["steps"] = []
        messages.append(item)
    return messages
