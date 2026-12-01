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

CREATE TABLE IF NOT EXISTS watcher_events (
    id            INTEGER PRIMARY KEY AUTOINCREMENT,
    hash          TEXT NOT NULL UNIQUE,
    namespace     TEXT NOT NULL,
    pod           TEXT NOT NULL,
    container     TEXT,
    reason        TEXT NOT NULL,
    restart_count INTEGER NOT NULL DEFAULT 0,
    phase         TEXT,
    rca           TEXT,
    first_seen    REAL NOT NULL,
    last_seen     REAL NOT NULL,
    seen_count    INTEGER NOT NULL DEFAULT 1
);
CREATE INDEX IF NOT EXISTS idx_watcher_events_last_seen
    ON watcher_events(last_seen DESC);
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
        # Backwards-compatible migration for watcher_events.rca.
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(watcher_events)").fetchall()}
        if "rca" not in cols:
            conn.execute("ALTER TABLE watcher_events ADD COLUMN rca TEXT")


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


def load_watcher_hashes() -> set[str]:
    with _connect() as conn:
        rows = conn.execute("SELECT hash FROM watcher_events").fetchall()
    return {row["hash"] for row in rows}


def record_watcher_event(
    digest: str,
    namespace: str,
    pod: str,
    container: str,
    reason: str,
    restart_count: int,
    phase: str | None,
    now: float,
    rca: str | None = None,
) -> bool:
    """Insert a new watcher event. Returns True if it was newly inserted."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO watcher_events "
            "(hash, namespace, pod, container, reason, restart_count, phase, rca, "
            " first_seen, last_seen, seen_count) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1)",
            (digest, namespace, pod, container, reason, restart_count, phase, rca, now, now),
        )
        if cur.rowcount and cur.rowcount > 0:
            return True
        # Already existed: bump last_seen/seen_count (keep rca if provided).
        if rca:
            conn.execute(
                "UPDATE watcher_events SET last_seen = ?, seen_count = seen_count + 1, rca = ? "
                "WHERE hash = ?",
                (now, rca, digest),
            )
        else:
            conn.execute(
                "UPDATE watcher_events SET last_seen = ?, seen_count = seen_count + 1 "
                "WHERE hash = ?",
                (now, digest),
            )
    return False


def touch_watcher_event(digest: str, now: float) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE watcher_events SET last_seen = ?, seen_count = seen_count + 1 "
            "WHERE hash = ?",
            (now, digest),
        )


def list_watcher_events(limit: int = 50) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 500))
    with _connect() as conn:
        rows = conn.execute(
            "SELECT id, hash, namespace, pod, container, reason, restart_count, "
            "phase, rca, first_seen, last_seen, seen_count FROM watcher_events "
            "ORDER BY last_seen DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def count_watcher_events() -> int:
    with _connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM watcher_events").fetchone()
    return int(row["c"]) if row else 0


WATCHER_CONVERSATION_TITLE = "⚠ Watcher alerts"


def get_or_create_watcher_conversation() -> dict[str, Any]:
    """Return the dedicated conversation used to surface watcher alerts in chat."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversations WHERE title = ?",
            (WATCHER_CONVERSATION_TITLE,),
        ).fetchone()
    if row:
        return dict(row)
    return create_conversation(WATCHER_CONVERSATION_TITLE)
