"""Durable per-user conversation history store with strict principal isolation."""

from __future__ import annotations

import sqlite3
import threading
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from app.llm.service import ChatMessage


class ConversationAccessError(PermissionError):
    """Raised when a user attempts to access or modify another user's conversation."""


class ConversationNotFoundError(LookupError):
    """Raised when a requested conversation does not exist."""


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def _sanitize_title(text: str | None) -> str:
    if not text:
        return "New conversation"
    collapsed = " ".join(text.split()).strip()
    if not collapsed:
        return "New conversation"
    return collapsed[:77] + "..." if len(collapsed) > 80 else collapsed


class ConversationStore:
    """SQLite-backed conversation store enforcing owner-level isolation and retention limits."""

    def __init__(self, db_path: Path | str = Path("conversations.sqlite3")) -> None:
        self._db_path_str = str(db_path)
        self._is_memory = self._db_path_str == ":memory:"
        if not self._is_memory:
            Path(self._db_path_str).parent.mkdir(parents=True, exist_ok=True)
        self._lock = threading.Lock()
        self._local = threading.local()
        self._memory_conn = (
            sqlite3.connect(":memory:", check_same_thread=False) if self._is_memory else None
        )
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is None:
            conn = sqlite3.connect(self._db_path_str, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL;")
            conn.execute("PRAGMA synchronous=NORMAL;")
            self._local.conn = conn
        return conn

    def _close_if_needed(self, conn: sqlite3.Connection) -> None:
        del conn

    def close(self) -> None:
        if self._memory_conn is not None:
            self._memory_conn.close()
            self._memory_conn = None
            return
        conn: sqlite3.Connection | None = getattr(self._local, "conn", None)
        if conn is not None:
            conn.close()
            self._local.conn = None

    def _init_schema(self) -> None:
        with self._lock:
            conn = self._connect()
            try:
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversations (
                        conversation_id TEXT PRIMARY KEY,
                        owner_subject TEXT NOT NULL,
                        title TEXT NOT NULL,
                        created_at TEXT NOT NULL,
                        updated_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_conversations_owner_updated
                    ON conversations (owner_subject, updated_at DESC)
                    """
                )
                conn.execute(
                    """
                    CREATE TABLE IF NOT EXISTS conversation_messages (
                        id INTEGER PRIMARY KEY AUTOINCREMENT,
                        conversation_id TEXT NOT NULL,
                        role TEXT NOT NULL,
                        content TEXT NOT NULL,
                        created_at TEXT NOT NULL
                    )
                    """
                )
                conn.execute(
                    """
                    CREATE INDEX IF NOT EXISTS idx_conv_messages_conv_id
                    ON conversation_messages (conversation_id, id)
                    """
                )
                conn.commit()
            finally:
                self._close_if_needed(conn)

    def ensure_conversation(
        self,
        conversation_id: str | None,
        owner_subject: str,
        first_user_message: str | None = None,
    ) -> str:
        """Validate ownership of an existing conversation or create a new one for owner_subject."""
        cid = conversation_id.strip() if conversation_id and conversation_id.strip() else str(uuid.uuid4())
        now = _utc_now_iso()
        with self._lock:
            conn = self._connect()
            try:
                row = conn.execute(
                    "SELECT owner_subject FROM conversations WHERE conversation_id = ?",
                    (cid,),
                ).fetchone()
                if row is not None:
                    if row[0] != owner_subject:
                        raise ConversationAccessError("Conversation belongs to another principal")
                    return cid
                conn.execute(
                    """
                    INSERT INTO conversations (conversation_id, owner_subject, title, created_at, updated_at)
                    VALUES (?, ?, ?, ?, ?)
                    """,
                    (cid, owner_subject, _sanitize_title(first_user_message), now, now),
                )
                conn.commit()
                return cid
            finally:
                self._close_if_needed(conn)

    def get_history(
        self,
        conversation_id: str,
        owner_subject: str,
        max_messages: int = 10,
        max_chars: int = 6000,
    ) -> list[ChatMessage]:
        """Load recent conversation turns strictly for the owning principal within budget."""
        if max_messages <= 0:
            # Still verify ownership so cross-user probing cannot succeed silently.
            self.ensure_conversation(conversation_id, owner_subject)
            return []
        with self._lock:
            conn = self._connect()
            try:
                owner_row = conn.execute(
                    "SELECT owner_subject FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if owner_row is None:
                    return []
                if owner_row[0] != owner_subject:
                    raise ConversationAccessError("Conversation belongs to another principal")
                rows = conn.execute(
                    """
                    SELECT role, content
                    FROM conversation_messages
                    WHERE conversation_id = ?
                    ORDER BY id DESC
                    LIMIT ?
                    """,
                    (conversation_id, max_messages),
                ).fetchall()
            finally:
                self._close_if_needed(conn)

        selected: list[ChatMessage] = []
        used_chars = 0
        for role, content in rows:
            if role not in ("user", "assistant"):
                continue
            if used_chars + len(content) > max_chars and selected:
                break
            used_chars += len(content)
            selected.append(ChatMessage(role=role, content=content[:max_chars]))
        selected.reverse()
        return selected

    def append_turn(
        self,
        conversation_id: str,
        owner_subject: str,
        user_message: str,
        assistant_message: str,
    ) -> None:
        """Persist a completed user/assistant turn (never raw intermediate tool outputs)."""
        now = _utc_now_iso()
        with self._lock:
            conn = self._connect()
            try:
                owner_row = conn.execute(
                    "SELECT owner_subject FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if owner_row is None:
                    conn.execute(
                        """
                        INSERT INTO conversations (conversation_id, owner_subject, title, created_at, updated_at)
                        VALUES (?, ?, ?, ?, ?)
                        """,
                        (conversation_id, owner_subject, _sanitize_title(user_message), now, now),
                    )
                elif owner_row[0] != owner_subject:
                    raise ConversationAccessError("Conversation belongs to another principal")
                else:
                    conn.execute(
                        "UPDATE conversations SET updated_at = ? WHERE conversation_id = ?",
                        (now, conversation_id),
                    )
                conn.executemany(
                    """
                    INSERT INTO conversation_messages (conversation_id, role, content, created_at)
                    VALUES (?, ?, ?, ?)
                    """,
                    [
                        (conversation_id, "user", user_message, now),
                        (conversation_id, "assistant", assistant_message, now),
                    ],
                )
                conn.commit()
            finally:
                self._close_if_needed(conn)

    def list_conversations(self, owner_subject: str, limit: int = 50) -> list[dict[str, Any]]:
        """List conversations owned by owner_subject, newest first."""
        bounded_limit = max(1, min(limit, 200))
        with self._lock:
            conn = self._connect()
            try:
                rows = conn.execute(
                    """
                    SELECT conversation_id, title, created_at, updated_at
                    FROM conversations
                    WHERE owner_subject = ?
                    ORDER BY updated_at DESC
                    LIMIT ?
                    """,
                    (owner_subject, bounded_limit),
                ).fetchall()
            finally:
                self._close_if_needed(conn)
        return [
            {
                "conversation_id": row[0],
                "title": row[1],
                "created_at": row[2],
                "updated_at": row[3],
            }
            for row in rows
        ]

    def get_conversation(self, conversation_id: str, owner_subject: str) -> dict[str, Any]:
        """Return conversation metadata and messages for the owning principal."""
        with self._lock:
            conn = self._connect()
            try:
                meta = conn.execute(
                    """
                    SELECT owner_subject, title, created_at, updated_at
                    FROM conversations
                    WHERE conversation_id = ?
                    """,
                    (conversation_id,),
                ).fetchone()
                if meta is None:
                    raise ConversationNotFoundError("Conversation not found")
                if meta[0] != owner_subject:
                    raise ConversationAccessError("Conversation belongs to another principal")
                msg_rows = conn.execute(
                    """
                    SELECT role, content, created_at
                    FROM conversation_messages
                    WHERE conversation_id = ?
                    ORDER BY id ASC
                    """,
                    (conversation_id,),
                ).fetchall()
            finally:
                self._close_if_needed(conn)
        return {
            "conversation_id": conversation_id,
            "title": meta[1],
            "created_at": meta[2],
            "updated_at": meta[3],
            "messages": [
                {"role": row[0], "content": row[1], "created_at": row[2]}
                for row in msg_rows
            ],
        }

    def delete_conversation(self, conversation_id: str, owner_subject: str) -> bool:
        """Delete a conversation owned by owner_subject."""
        with self._lock:
            conn = self._connect()
            try:
                meta = conn.execute(
                    "SELECT owner_subject FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                ).fetchone()
                if meta is None:
                    raise ConversationNotFoundError("Conversation not found")
                if meta[0] != owner_subject:
                    raise ConversationAccessError("Conversation belongs to another principal")
                conn.execute(
                    "DELETE FROM conversation_messages WHERE conversation_id = ?",
                    (conversation_id,),
                )
                conn.execute(
                    "DELETE FROM conversations WHERE conversation_id = ?",
                    (conversation_id,),
                )
                conn.commit()
                return True
            finally:
                self._close_if_needed(conn)

    def purge_expired(self, retention_days: int) -> int:
        """Delete conversations older than retention_days."""
        cutoff = (datetime.now(timezone.utc) - timedelta(days=retention_days)).isoformat()
        with self._lock:
            conn = self._connect()
            try:
                expired_ids = [
                    row[0]
                    for row in conn.execute(
                        "SELECT conversation_id FROM conversations WHERE updated_at < ?",
                        (cutoff,),
                    ).fetchall()
                ]
                if not expired_ids:
                    return 0
                placeholders = ",".join("?" for _ in expired_ids)
                conn.execute(
                    f"DELETE FROM conversation_messages WHERE conversation_id IN ({placeholders})",
                    expired_ids,
                )
                conn.execute(
                    f"DELETE FROM conversations WHERE conversation_id IN ({placeholders})",
                    expired_ids,
                )
                conn.commit()
                return len(expired_ids)
            finally:
                self._close_if_needed(conn)
