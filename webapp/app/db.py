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
    updated_at  REAL NOT NULL,
    archived    INTEGER NOT NULL DEFAULT 0,
    archived_at REAL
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
    severity      TEXT NOT NULL DEFAULT 'warning',
    first_seen    REAL NOT NULL,
    last_seen     REAL NOT NULL,
    seen_count    INTEGER NOT NULL DEFAULT 1,
    -- feature #3/#4: resource_type distinguishes pod/node/pvc alerts
    resource_type TEXT NOT NULL DEFAULT 'pod',
    -- feature #15: which cluster this event came from
    cluster       TEXT NOT NULL DEFAULT ''
);
CREATE INDEX IF NOT EXISTS idx_watcher_events_last_seen
    ON watcher_events(last_seen DESC);

CREATE TABLE IF NOT EXISTS alert_mutes (
    id          INTEGER PRIMARY KEY AUTOINCREMENT,
    namespace   TEXT NOT NULL,
    pod         TEXT NOT NULL,
    reason      TEXT,
    created_at  REAL NOT NULL,
    expires_at  REAL NOT NULL
);
CREATE INDEX IF NOT EXISTS idx_alert_mutes_expires
    ON alert_mutes(expires_at);
CREATE UNIQUE INDEX IF NOT EXISTS idx_alert_mutes_target
    ON alert_mutes(namespace, pod);

-- feature #11: tracks in-flight deployment rollout checks
CREATE TABLE IF NOT EXISTS rollout_checks (
    id              INTEGER PRIMARY KEY AUTOINCREMENT,
    cluster         TEXT NOT NULL DEFAULT '',
    namespace       TEXT NOT NULL,
    deployment      TEXT NOT NULL,
    triggered_at    REAL NOT NULL,
    check_after     REAL NOT NULL,
    give_up_at      REAL NOT NULL,
    status          TEXT NOT NULL DEFAULT 'pending',
    result          TEXT
);
CREATE INDEX IF NOT EXISTS idx_rollout_checks_pending
    ON rollout_checks(status, check_after);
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
        # Backwards-compatible migrations
        cols = {row["name"] for row in conn.execute("PRAGMA table_info(watcher_events)").fetchall()}
        if "rca" not in cols:
            conn.execute("ALTER TABLE watcher_events ADD COLUMN rca TEXT")
        if "severity" not in cols:
            conn.execute(
                "ALTER TABLE watcher_events ADD COLUMN severity TEXT NOT NULL DEFAULT 'warning'"
            )
        if "resource_type" not in cols:
            conn.execute(
                "ALTER TABLE watcher_events ADD COLUMN resource_type TEXT NOT NULL DEFAULT 'pod'"
            )
        if "cluster" not in cols:
            conn.execute(
                "ALTER TABLE watcher_events ADD COLUMN cluster TEXT NOT NULL DEFAULT ''"
            )
        # Archive columns on conversations
        conv_cols = {row["name"] for row in conn.execute("PRAGMA table_info(conversations)").fetchall()}
        if "archived" not in conv_cols:
            conn.execute("ALTER TABLE conversations ADD COLUMN archived INTEGER NOT NULL DEFAULT 0")
        if "archived_at" not in conv_cols:
            conn.execute("ALTER TABLE conversations ADD COLUMN archived_at REAL")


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
                   COALESCE(c.archived, 0) AS archived,
                   c.archived_at,
                   (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
            FROM conversations c
            WHERE COALESCE(c.archived, 0) = 0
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
    severity: str = "warning",
    resource_type: str = "pod",
    cluster: str = "",
) -> bool:
    """Insert a new watcher event. Returns True if it was newly inserted."""
    with _connect() as conn:
        cur = conn.execute(
            "INSERT OR IGNORE INTO watcher_events "
            "(hash, namespace, pod, container, reason, restart_count, phase, rca, "
            " severity, first_seen, last_seen, seen_count, resource_type, cluster) "
            "VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, 1, ?, ?)",
            (
                digest, namespace, pod, container, reason, restart_count,
                phase, rca, severity, now, now, resource_type, cluster,
            ),
        )
        if cur.rowcount and cur.rowcount > 0:
            return True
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
            "phase, rca, severity, first_seen, last_seen, seen_count, "
            "COALESCE(resource_type,'pod') AS resource_type, "
            "COALESCE(cluster,'') AS cluster "
            "FROM watcher_events ORDER BY last_seen DESC LIMIT ?",
            (limit,),
        ).fetchall()
    return [dict(row) for row in rows]


def count_watcher_events() -> int:
    with _connect() as conn:
        row = conn.execute("SELECT COUNT(*) AS c FROM watcher_events").fetchone()
    return int(row["c"]) if row else 0


# ---------------------------------------------------------------------------
# Alert muting
# ---------------------------------------------------------------------------

def add_alert_mute(namespace: str, pod: str, reason: str | None, hours: float) -> dict[str, Any]:
    """Mute alerts for one workload until ``hours`` from now (replaces any)."""
    now = time.time()
    expires = now + max(hours, 0.05) * 3600
    with _connect() as conn:
        conn.execute(
            "INSERT INTO alert_mutes (namespace, pod, reason, created_at, expires_at)"
            " VALUES (?, ?, ?, ?, ?)"
            " ON CONFLICT(namespace, pod) DO UPDATE SET"
            " reason = excluded.reason, created_at = excluded.created_at,"
            " expires_at = excluded.expires_at",
            (namespace, pod, reason, now, expires),
        )
    return {
        "namespace": namespace,
        "pod": pod,
        "reason": reason,
        "created_at": now,
        "expires_at": expires,
    }


def list_alert_mutes(active_only: bool = True) -> list[dict[str, Any]]:
    with _connect() as conn:
        if active_only:
            rows = conn.execute(
                "SELECT id, namespace, pod, reason, created_at, expires_at"
                " FROM alert_mutes WHERE expires_at > ? ORDER BY expires_at ASC",
                (time.time(),),
            ).fetchall()
        else:
            rows = conn.execute(
                "SELECT id, namespace, pod, reason, created_at, expires_at"
                " FROM alert_mutes ORDER BY expires_at ASC"
            ).fetchall()
    return [dict(row) for row in rows]


def is_alert_muted(namespace: str, pod: str) -> bool:
    with _connect() as conn:
        row = conn.execute(
            "SELECT 1 FROM alert_mutes WHERE namespace = ? AND pod = ?"
            " AND expires_at > ?",
            (namespace, pod, time.time()),
        ).fetchone()
    return row is not None


def remove_alert_mute(namespace: str, pod: str) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "DELETE FROM alert_mutes WHERE namespace = ? AND pod = ?",
            (namespace, pod),
        )
    return cur.rowcount > 0


def purge_expired_mutes() -> int:
    with _connect() as conn:
        cur = conn.execute("DELETE FROM alert_mutes WHERE expires_at <= ?", (time.time(),))
    return cur.rowcount


# ---------------------------------------------------------------------------
# Feature — Archive / unarchive conversations
# ---------------------------------------------------------------------------

def archive_conversation(conv_id: str) -> bool:
    now = time.time()
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE conversations SET archived = 1, archived_at = ? WHERE id = ? AND COALESCE(archived,0) = 0",
            (now, conv_id),
        )
    return cur.rowcount > 0


def unarchive_conversation(conv_id: str) -> bool:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE conversations SET archived = 0, archived_at = NULL WHERE id = ?",
            (conv_id,),
        )
    return cur.rowcount > 0


def list_archived_conversations(q: str = "", limit: int = 100) -> list[dict[str, Any]]:
    limit = max(1, min(limit, 500))
    with _connect() as conn:
        if q:
            pattern = f"%{q}%"
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.created_at, c.updated_at,
                       c.archived_at,
                       (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                WHERE COALESCE(c.archived, 0) = 1
                  AND (c.title LIKE ?
                       OR EXISTS (SELECT 1 FROM messages m
                                  WHERE m.conversation_id = c.id AND m.content LIKE ?))
                ORDER BY c.archived_at DESC
                LIMIT ?
                """,
                (pattern, pattern, limit),
            ).fetchall()
        else:
            rows = conn.execute(
                """
                SELECT c.id, c.title, c.created_at, c.updated_at,
                       c.archived_at,
                       (SELECT COUNT(*) FROM messages m WHERE m.conversation_id = c.id) AS message_count
                FROM conversations c
                WHERE COALESCE(c.archived, 0) = 1
                ORDER BY c.archived_at DESC
                LIMIT ?
                """,
                (limit,),
            ).fetchall()
    return [dict(row) for row in rows]


def auto_archive_old_conversations(older_than_days: int = 15) -> int:
    """Archive all non-archived conversations not updated in ``older_than_days`` days."""
    cutoff = time.time() - older_than_days * 86400
    now = time.time()
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE conversations SET archived = 1, archived_at = ? "
            "WHERE COALESCE(archived, 0) = 0 AND updated_at < ?",
            (now, cutoff),
        )
    return cur.rowcount


# ---------------------------------------------------------------------------
# Feature #11 — Rollout tracking
# ---------------------------------------------------------------------------

def queue_rollout_check(
    namespace: str,
    deployment: str,
    check_after: float,
    give_up_at: float,
    cluster: str = "",
) -> int:
    now = time.time()
    with _connect() as conn:
        cur = conn.execute(
            "INSERT INTO rollout_checks "
            "(cluster, namespace, deployment, triggered_at, check_after, give_up_at, status) "
            "VALUES (?, ?, ?, ?, ?, ?, 'pending')",
            (cluster, namespace, deployment, now, check_after, give_up_at),
        )
    return cur.lastrowid  # type: ignore[return-value]


def get_due_rollout_checks(now: float) -> list[dict[str, Any]]:
    with _connect() as conn:
        rows = conn.execute(
            "SELECT * FROM rollout_checks WHERE status = 'pending' AND check_after <= ?",
            (now,),
        ).fetchall()
    return [dict(r) for r in rows]


def complete_rollout_check(check_id: int, status: str, result: str) -> None:
    with _connect() as conn:
        conn.execute(
            "UPDATE rollout_checks SET status = ?, result = ? WHERE id = ?",
            (status, result, check_id),
        )


def expire_rollout_checks(now: float) -> int:
    with _connect() as conn:
        cur = conn.execute(
            "UPDATE rollout_checks SET status = 'timed_out' "
            "WHERE status = 'pending' AND give_up_at < ?",
            (now,),
        )
    return cur.rowcount


# ---------------------------------------------------------------------------
# Feature #12 — Weekly restart report
# ---------------------------------------------------------------------------

def top_restarting_pods(since: float, limit: int = 10) -> list[dict[str, Any]]:
    """Return the pods with the most restart-count increments since ``since``."""
    with _connect() as conn:
        rows = conn.execute(
            """
            SELECT namespace, pod, container,
                   MAX(restart_count) AS max_restarts,
                   COUNT(*) AS alert_count,
                   MIN(first_seen) AS first_seen,
                   MAX(last_seen) AS last_seen,
                   COALESCE(cluster, '') AS cluster
            FROM watcher_events
            WHERE first_seen >= ? AND resource_type = 'pod'
            GROUP BY namespace, pod, container
            ORDER BY max_restarts DESC, alert_count DESC
            LIMIT ?
            """,
            (since, limit),
        ).fetchall()
    return [dict(r) for r in rows]


WATCHER_CONVERSATION_TITLE = "⚠ Watcher alerts"
DIGEST_CONVERSATION_TITLE = "🗓 Cluster digest"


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


def get_or_create_digest_conversation() -> dict[str, Any]:
    """Return the dedicated conversation holding scheduled cluster digests."""
    with _connect() as conn:
        row = conn.execute(
            "SELECT id, title, created_at, updated_at FROM conversations WHERE title = ?",
            (DIGEST_CONVERSATION_TITLE,),
        ).fetchone()
    if row:
        return dict(row)
    return create_conversation(DIGEST_CONVERSATION_TITLE)
