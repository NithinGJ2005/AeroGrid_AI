"""Add oidc_sessions, users.principal_version, and message_feedback tables.

Revision ID: 0005_oidc_sessions_and_feedback
Revises: 0004_connectors_and_acl_sync
Create Date: 2026-12-21
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0005_oidc_sessions_and_feedback"
down_revision: str | None = "0004_connectors_and_acl_sync"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE users
            ADD COLUMN IF NOT EXISTS principal_version BIGINT NOT NULL DEFAULT 1;

        CREATE TABLE IF NOT EXISTS oidc_sessions (
            session_id TEXT PRIMARY KEY,
            idp_issuer TEXT NOT NULL,
            idp_sid    TEXT,
            user_sub   TEXT NOT NULL,
            expires_at TIMESTAMPTZ NOT NULL,
            revoked_at TIMESTAMPTZ,
            created_at TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_oidc_sessions_user_sub
            ON oidc_sessions (user_sub)
            WHERE revoked_at IS NULL;
        CREATE INDEX IF NOT EXISTS idx_oidc_sessions_idp_sid
            ON oidc_sessions (idp_issuer, idp_sid)
            WHERE idp_sid IS NOT NULL AND revoked_at IS NULL;

        CREATE TABLE IF NOT EXISTS message_feedback (
            feedback_id    BIGSERIAL PRIMARY KEY,
            message_id     TEXT NOT NULL,
            user_sub       TEXT NOT NULL,
            rating         TEXT NOT NULL CHECK (rating IN ('up', 'down')),
            reason_code    TEXT CHECK (reason_code IN (
                'hallucination', 'stale_source', 'missing_doc', 'wrong_tool', 'wrong_access', 'helpful'
            )),
            note           TEXT NOT NULL DEFAULT '',
            chunk_ids_json JSONB NOT NULL DEFAULT '[]'::jsonb,
            created_at     TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX IF NOT EXISTS idx_message_feedback_rating
            ON message_feedback (rating, created_at DESC);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS message_feedback;
        DROP TABLE IF EXISTS oidc_sessions;
        ALTER TABLE users DROP COLUMN IF EXISTS principal_version;
        """
    )
