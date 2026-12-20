"""Add lease expiration, worker identity, and max_attempts to ingestion_jobs.

Prevents permanently stuck 'running' rows when an ingestion worker crashes (OOM/SIGKILL)
from deadlocking re-ingests via uq_ingestion_jobs_active_key.

Revision ID: 0003_ingestion_job_leases
Revises: 0002_ingestion_jobs
Create Date: 2026-12-21
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0003_ingestion_job_leases"
down_revision: str | None = "0002_ingestion_jobs"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        ALTER TABLE ingestion_jobs
            ADD COLUMN IF NOT EXISTS lease_expires_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS worker_id TEXT,
            ADD COLUMN IF NOT EXISTS max_attempts INTEGER NOT NULL DEFAULT 3 CHECK (max_attempts >= 1);

        CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_expired_leases
            ON ingestion_jobs (lease_expires_at)
            WHERE status = 'running' AND lease_expires_at IS NOT NULL;
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS idx_ingestion_jobs_expired_leases;
        ALTER TABLE ingestion_jobs
            DROP COLUMN IF EXISTS max_attempts,
            DROP COLUMN IF EXISTS worker_id,
            DROP COLUMN IF EXISTS lease_expires_at;
        """
    )
