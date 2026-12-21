"""Add live connector configs, sync cursors, external group ACLs, and ingestion priority lanes.

Revision ID: 0004_connectors_and_acl_sync
Revises: 0003_ingestion_job_leases
Create Date: 2026-12-21
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0004_connectors_and_acl_sync"
down_revision: str | None = "0003_ingestion_job_leases"
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute(
        """
        CREATE TABLE IF NOT EXISTS connector_configs (
            id                UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            name              TEXT NOT NULL UNIQUE,
            connector_type    TEXT NOT NULL CHECK (connector_type IN (
                'local_fs', 's3', 'git', 'google_drive', 'sharepoint',
                'confluence', 'notion', 'slack', 'teams', 'jira', 'linear', 'github_issues'
            )),
            enabled           BOOLEAN NOT NULL DEFAULT TRUE,
            authority_tier    SMALLINT NOT NULL DEFAULT 2 CHECK (authority_tier BETWEEN 1 AND 4),
            poll_interval_sec INTEGER NOT NULL DEFAULT 300 CHECK (poll_interval_sec >= 30),
            config_json       JSONB NOT NULL DEFAULT '{}'::jsonb,
            default_acl_json  JSONB NOT NULL DEFAULT '{}'::jsonb,
            secret_ref        TEXT NOT NULL DEFAULT '',
            created_by        TEXT NOT NULL DEFAULT 'system',
            created_at        TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at        TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE IF NOT EXISTS connector_sync_cursors (
            id                  UUID PRIMARY KEY DEFAULT gen_random_uuid(),
            connector_id        UUID NOT NULL REFERENCES connector_configs(id) ON DELETE CASCADE,
            scope_key           TEXT NOT NULL,
            cursor_token        TEXT,
            last_full_reconcile TIMESTAMPTZ,
            last_sync_started   TIMESTAMPTZ,
            last_sync_completed TIMESTAMPTZ,
            last_status         TEXT NOT NULL DEFAULT 'idle'
                CHECK (last_status IN ('idle', 'running', 'succeeded', 'failed', 'resync_required')),
            last_error          TEXT,
            items_synced        INTEGER NOT NULL DEFAULT 0,
            items_deleted       INTEGER NOT NULL DEFAULT 0,
            consecutive_errors  INTEGER NOT NULL DEFAULT 0,
            updated_at          TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            UNIQUE (connector_id, scope_key)
        );
        CREATE INDEX IF NOT EXISTS idx_connector_cursors_due
            ON connector_sync_cursors (last_sync_completed NULLS FIRST)
            WHERE last_status <> 'running';

        CREATE TABLE IF NOT EXISTS external_group_memberships (
            provider          TEXT NOT NULL,
            external_group_id TEXT NOT NULL,
            user_sub          TEXT NOT NULL,
            synced_at         TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            PRIMARY KEY (provider, external_group_id, user_sub)
        );
        CREATE INDEX IF NOT EXISTS idx_ext_group_members_sub
            ON external_group_memberships (user_sub, provider);

        ALTER TABLE documents
            ADD COLUMN IF NOT EXISTS connector_id      UUID REFERENCES connector_configs(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS external_id       TEXT,
            ADD COLUMN IF NOT EXISTS source_url        TEXT,
            ADD COLUMN IF NOT EXISTS source_updated_at TIMESTAMPTZ,
            ADD COLUMN IF NOT EXISTS content_sha256    TEXT,
            ADD COLUMN IF NOT EXISTS acl_version       BIGINT NOT NULL DEFAULT 1,
            ADD COLUMN IF NOT EXISTS authority_tier    SMALLINT NOT NULL DEFAULT 2 CHECK (authority_tier BETWEEN 1 AND 4),
            ADD COLUMN IF NOT EXISTS deleted_at        TIMESTAMPTZ;

        CREATE UNIQUE INDEX IF NOT EXISTS uq_documents_connector_external
            ON documents (connector_id, external_id)
            WHERE connector_id IS NOT NULL AND external_id IS NOT NULL;

        ALTER TABLE document_acls
            ADD COLUMN IF NOT EXISTS principal_type TEXT NOT NULL DEFAULT 'role'
                CHECK (principal_type IN ('role', 'user_sub', 'external_group')),
            ADD COLUMN IF NOT EXISTS principal_id   TEXT;

        CREATE INDEX IF NOT EXISTS idx_document_acls_principal
            ON document_acls (principal_type, principal_id)
            WHERE principal_id IS NOT NULL;

        ALTER TABLE ingestion_jobs
            ADD COLUMN IF NOT EXISTS connector_id UUID REFERENCES connector_configs(id) ON DELETE SET NULL,
            ADD COLUMN IF NOT EXISTS priority     SMALLINT NOT NULL DEFAULT 50;

        CREATE INDEX IF NOT EXISTS idx_ingestion_jobs_claim_priority
            ON ingestion_jobs (priority ASC, created_at ASC)
            WHERE status = 'queued';
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP INDEX IF EXISTS idx_ingestion_jobs_claim_priority;
        ALTER TABLE ingestion_jobs
            DROP COLUMN IF EXISTS priority,
            DROP COLUMN IF EXISTS connector_id;

        DROP INDEX IF EXISTS idx_document_acls_principal;
        ALTER TABLE document_acls
            DROP COLUMN IF EXISTS principal_id,
            DROP COLUMN IF EXISTS principal_type;

        DROP INDEX IF EXISTS uq_documents_connector_external;
        ALTER TABLE documents
            DROP COLUMN IF EXISTS deleted_at,
            DROP COLUMN IF EXISTS authority_tier,
            DROP COLUMN IF EXISTS acl_version,
            DROP COLUMN IF EXISTS content_sha256,
            DROP COLUMN IF EXISTS source_updated_at,
            DROP COLUMN IF EXISTS source_url,
            DROP COLUMN IF EXISTS external_id,
            DROP COLUMN IF EXISTS connector_id;

        DROP TABLE IF EXISTS external_group_memberships;
        DROP TABLE IF EXISTS connector_sync_cursors;
        DROP TABLE IF EXISTS connector_configs;
        """
    )
