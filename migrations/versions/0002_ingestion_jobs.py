"""Add PostgreSQL-native ingestion_jobs queue table (FOR UPDATE SKIP LOCKED).

Revision ID: 0002_ingestion_jobs
Revises: 0001_initial_postgres_pgvector
Create Date: 2026-12-19
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0002_ingestion_jobs"
down_revision: str | None = "0001_initial_postgres_pgvector"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE ingestion_jobs (
            job_id       BIGSERIAL PRIMARY KEY,
            doc_id       TEXT NOT NULL,
            operation    TEXT NOT NULL CHECK (operation IN ('upsert', 'acl_update', 'delete')),
            source_uri   TEXT NOT NULL DEFAULT '',
            file_sha256  TEXT NOT NULL DEFAULT '',
            acl_sha256   TEXT NOT NULL DEFAULT '',
            status       TEXT NOT NULL DEFAULT 'queued' CHECK (status IN ('queued', 'running', 'completed', 'failed')),
            attempts     INTEGER NOT NULL DEFAULT 0 CHECK (attempts >= 0),
            error        TEXT,
            created_at   TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at   TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE INDEX idx_ingestion_jobs_poll
            ON ingestion_jobs (status, created_at)
            WHERE status = 'queued';

        CREATE UNIQUE INDEX uq_ingestion_jobs_active_key
            ON ingestion_jobs (doc_id, operation, file_sha256, acl_sha256)
            WHERE status IN ('queued', 'running');
        """
    )


def downgrade() -> None:
    op.execute("DROP TABLE IF EXISTS ingestion_jobs;")
