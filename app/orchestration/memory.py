"""Durable per-user conversation history store backed by PostgreSQL (chat_sessions + messages)."""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta, timezone
from typing import Any

from sqlalchemy import Engine, text

from app.db.pool import create_postgres_sync_engine
from app.llm.service import ChatMessage


class ConversationAccessError(PermissionError):
    """Raised when a user attempts to access or modify another user's conversation."""


class ConversationNotFoundError(LookupError):
    """Raised when a requested conversation does not exist."""


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _iso(val: Any) -> str:
    if isinstance(val, datetime):
        return val.isoformat()
    return str(val)


def _sanitize_title(title_text: str | None) -> str:
    if not title_text:
        return "New conversation"
    collapsed = " ".join(title_text.split()).strip()
    if not collapsed:
        return "New conversation"
    return collapsed[:77] + "..." if len(collapsed) > 80 else collapsed


class ConversationStore:
    """PostgreSQL-backed conversation store enforcing owner-level isolation and retention limits."""

    def __init__(
        self,
        database_url: str | None = None,
        *,
        engine: Engine | None = None,
        pool_size: int = 10,
        max_overflow: int = 20,
    ) -> None:
        if engine is not None:
            self._engine = engine
            self._owns_engine = False
        elif database_url:
            self._engine = create_postgres_sync_engine(
                database_url, pool_size=pool_size, max_overflow=max_overflow
            )
            self._owns_engine = True
        else:
            raise ValueError("ConversationStore requires a PostgreSQL database_url or engine")

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    def ensure_conversation(
        self,
        conversation_id: str | None,
        owner_subject: str,
        first_user_message: str | None = None,
    ) -> str:
        """Validate ownership of an existing conversation or create a new one for owner_subject."""
        cid = conversation_id.strip() if conversation_id and conversation_id.strip() else str(uuid.uuid4())
        now = _utc_now()
        with self._engine.begin() as conn:
            row = conn.execute(
                text("SELECT owner_subject FROM chat_sessions WHERE conversation_id = :cid FOR UPDATE"),
                {"cid": cid},
            ).fetchone()
            if row is not None:
                if row[0] != owner_subject:
                    raise ConversationAccessError("Conversation belongs to another principal")
                return cid
            conn.execute(
                text(
                    """
                    INSERT INTO chat_sessions (conversation_id, owner_subject, title, created_at, updated_at)
                    VALUES (:cid, :owner, :title, :now, :now)
                    ON CONFLICT (conversation_id) DO NOTHING
                    """
                ),
                {"cid": cid, "owner": owner_subject, "title": _sanitize_title(first_user_message), "now": now},
            )
            verify = conn.execute(
                text("SELECT owner_subject FROM chat_sessions WHERE conversation_id = :cid"),
                {"cid": cid},
            ).fetchone()
            if verify is None or verify[0] != owner_subject:
                raise ConversationAccessError("Conversation belongs to another principal")
            return cid

    def get_history(
        self,
        conversation_id: str,
        owner_subject: str,
        max_messages: int = 10,
        max_chars: int = 6000,
    ) -> list[ChatMessage]:
        """Load recent conversation turns strictly for the owning principal within budget."""
        if max_messages <= 0:
            self.ensure_conversation(conversation_id, owner_subject)
            return []
        with self._engine.connect() as conn:
            owner_row = conn.execute(
                text("SELECT owner_subject FROM chat_sessions WHERE conversation_id = :cid"),
                {"cid": conversation_id},
            ).fetchone()
            if owner_row is None:
                return []
            if owner_row[0] != owner_subject:
                raise ConversationAccessError("Conversation belongs to another principal")
            rows = conn.execute(
                text(
                    """
                    SELECT role, content
                    FROM messages
                    WHERE conversation_id = :cid
                    ORDER BY id DESC
                    LIMIT :lim
                    """
                ),
                {"cid": conversation_id, "lim": max_messages},
            ).fetchall()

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
        """Persist a completed user/assistant turn atomically (never raw intermediate tool outputs)."""
        now = _utc_now()
        with self._engine.begin() as conn:
            owner_row = conn.execute(
                text("SELECT owner_subject FROM chat_sessions WHERE conversation_id = :cid FOR UPDATE"),
                {"cid": conversation_id},
            ).fetchone()
            if owner_row is None:
                conn.execute(
                    text(
                        """
                        INSERT INTO chat_sessions (conversation_id, owner_subject, title, created_at, updated_at)
                        VALUES (:cid, :owner, :title, :now, :now)
                        """
                    ),
                    {"cid": conversation_id, "owner": owner_subject, "title": _sanitize_title(user_message), "now": now},
                )
            elif owner_row[0] != owner_subject:
                raise ConversationAccessError("Conversation belongs to another principal")
            else:
                conn.execute(
                    text("UPDATE chat_sessions SET updated_at = :now WHERE conversation_id = :cid"),
                    {"now": now, "cid": conversation_id},
                )
            conn.execute(
                text(
                    """
                    INSERT INTO messages (conversation_id, role, content, created_at)
                    VALUES (:cid, :role, :content, :now)
                    """
                ),
                [
                    {"cid": conversation_id, "role": "user", "content": user_message, "now": now},
                    {"cid": conversation_id, "role": "assistant", "content": assistant_message, "now": now},
                ],
            )

    def list_conversations(self, owner_subject: str, limit: int = 50) -> list[dict[str, Any]]:
        """List conversations owned by owner_subject, newest first."""
        bounded_limit = max(1, min(limit, 200))
        with self._engine.connect() as conn:
            rows = conn.execute(
                text(
                    """
                    SELECT conversation_id, title, created_at, updated_at
                    FROM chat_sessions
                    WHERE owner_subject = :owner
                    ORDER BY updated_at DESC
                    LIMIT :lim
                    """
                ),
                {"owner": owner_subject, "lim": bounded_limit},
            ).fetchall()
        return [
            {
                "conversation_id": row[0],
                "title": row[1],
                "created_at": _iso(row[2]),
                "updated_at": _iso(row[3]),
            }
            for row in rows
        ]

    def get_conversation(self, conversation_id: str, owner_subject: str) -> dict[str, Any]:
        """Return conversation metadata and messages for the owning principal."""
        with self._engine.connect() as conn:
            meta = conn.execute(
                text(
                    """
                    SELECT owner_subject, title, created_at, updated_at
                    FROM chat_sessions
                    WHERE conversation_id = :cid
                    """
                ),
                {"cid": conversation_id},
            ).fetchone()
            if meta is None:
                raise ConversationNotFoundError("Conversation not found")
            if meta[0] != owner_subject:
                raise ConversationAccessError("Conversation belongs to another principal")
            msg_rows = conn.execute(
                text(
                    """
                    SELECT role, content, created_at
                    FROM messages
                    WHERE conversation_id = :cid
                    ORDER BY id ASC
                    """
                ),
                {"cid": conversation_id},
            ).fetchall()
        return {
            "conversation_id": conversation_id,
            "title": meta[1],
            "created_at": _iso(meta[2]),
            "updated_at": _iso(meta[3]),
            "messages": [
                {"role": row[0], "content": row[1], "created_at": _iso(row[2])}
                for row in msg_rows
            ],
        }

    def delete_conversation(self, conversation_id: str, owner_subject: str) -> bool:
        """Delete a conversation owned by owner_subject (messages cascade via FK)."""
        with self._engine.begin() as conn:
            meta = conn.execute(
                text("SELECT owner_subject FROM chat_sessions WHERE conversation_id = :cid FOR UPDATE"),
                {"cid": conversation_id},
            ).fetchone()
            if meta is None:
                raise ConversationNotFoundError("Conversation not found")
            if meta[0] != owner_subject:
                raise ConversationAccessError("Conversation belongs to another principal")
            conn.execute(
                text("DELETE FROM chat_sessions WHERE conversation_id = :cid"),
                {"cid": conversation_id},
            )
            return True

    def purge_expired(self, retention_days: int) -> int:
        """Delete conversations older than retention_days (messages cascade via FK)."""
        cutoff = _utc_now() - timedelta(days=retention_days)
        with self._engine.begin() as conn:
            result = conn.execute(
                text("DELETE FROM chat_sessions WHERE updated_at < :cutoff"),
                {"cutoff": cutoff},
            )
            return int(result.rowcount or 0)
