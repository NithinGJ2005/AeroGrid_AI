"""Initial PostgreSQL 16 + pgvector schema for AeroGrid AI.

Creates pgvector extension, normalized RBAC/users/sessions/audit tables,
document ACL & hybrid RAG tables (HNSW cosine index + tsvector GIN index),
chat_sessions/messages, LLM admission tables, and enterprise catalog tables.

Revision ID: 0001_initial_postgres_pgvector
Revises: None
Create Date: 2026-12-19
"""
from __future__ import annotations

from collections.abc import Sequence

from alembic import op

revision: str = "0001_initial_postgres_pgvector"
down_revision: str | None = None
branch_labels: str | Sequence[str] | None = None
depends_on: str | Sequence[str] | None = None


def upgrade() -> None:
    op.execute("CREATE EXTENSION IF NOT EXISTS vector;")

    # 1. Roles, permissions, users, and session revocations
    op.execute(
        """
        CREATE TABLE roles (
            role_name       TEXT PRIMARY KEY,
            description     TEXT NOT NULL DEFAULT '',
            clearance_level INTEGER NOT NULL DEFAULT 1 CHECK (clearance_level >= 0),
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE permissions (
            permission_name TEXT PRIMARY KEY,
            description     TEXT NOT NULL DEFAULT '',
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE role_permissions (
            role_name       TEXT NOT NULL REFERENCES roles(role_name) ON DELETE CASCADE,
            permission_name TEXT NOT NULL REFERENCES permissions(permission_name) ON DELETE CASCADE,
            PRIMARY KEY (role_name, permission_name)
        );

        CREATE TABLE users (
            username              TEXT PRIMARY KEY,
            full_name             TEXT NOT NULL,
            email                 TEXT UNIQUE,
            department_code       TEXT,
            clearance_level       INTEGER NOT NULL DEFAULT 1 CHECK (clearance_level >= 0),
            password_hash         TEXT NOT NULL,
            salt                  TEXT NOT NULL,
            iterations            INTEGER NOT NULL DEFAULT 600000,
            is_active             BOOLEAN NOT NULL DEFAULT TRUE,
            failed_login_attempts INTEGER NOT NULL DEFAULT 0,
            locked_until          DOUBLE PRECISION NOT NULL DEFAULT 0.0,
            token_version         INTEGER NOT NULL DEFAULT 1,
            is_demo               BOOLEAN NOT NULL DEFAULT FALSE,
            created_at            TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at            TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );

        CREATE TABLE user_roles (
            username  TEXT NOT NULL REFERENCES users(username) ON DELETE CASCADE,
            role_name TEXT NOT NULL REFERENCES roles(role_name) ON DELETE CASCADE,
            PRIMARY KEY (username, role_name)
        );
        CREATE INDEX idx_user_roles_role ON user_roles(role_name, username);

        CREATE TABLE session_revocations (
            jti        TEXT PRIMARY KEY,
            subject    TEXT NOT NULL DEFAULT '',
            revoked_at TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            expires_at DOUBLE PRECISION NOT NULL DEFAULT 0.0
        );
        CREATE INDEX idx_revocations_expires_at ON session_revocations(expires_at);

        CREATE TABLE audit_logs (
            id        BIGSERIAL PRIMARY KEY,
            actor     TEXT NOT NULL,
            action    TEXT NOT NULL,
            target    TEXT NOT NULL,
            details   JSONB NOT NULL DEFAULT '{}'::jsonb,
            outcome   TEXT NOT NULL,
            timestamp TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_audit_logs_actor ON audit_logs(actor);
        CREATE INDEX idx_audit_logs_timestamp ON audit_logs(timestamp DESC);
        """
    )

    # Seed baseline roles (application ROLE_PERMISSION_MAP remains authoritative for endpoint perms)
    op.execute(
        """
        INSERT INTO roles (role_name, description, clearance_level) VALUES
            ('employee', 'General employee access', 1),
            ('engineer', 'Engineering systems and runbooks', 2),
            ('hr', 'Human resources policies and personnel summaries', 2),
            ('analyst', 'Finance and legal contract analysis', 3),
            ('admin', 'Security and administrative diagnostics', 4)
        ON CONFLICT (role_name) DO NOTHING;

        INSERT INTO permissions (permission_name, description) VALUES
            ('chat:use', 'Use the assistant chat API'),
            ('documents:search', 'Search authorized internal documents'),
            ('database:read', 'Execute approved read-only catalog queries'),
            ('admin:diagnostics', 'Access admin diagnostics and financial reports'),
            ('engineering:read', 'Access engineering catalog queries'),
            ('hr:read', 'Access HR summary queries'),
            ('users:read', 'Read user directory accounts'),
            ('users:write', 'Provision and modify user accounts'),
            ('audit:read', 'Read administrative audit logs')
        ON CONFLICT (permission_name) DO NOTHING;
        """
    )

    # 2. Documents, ACLs, and hybrid chunks (pgvector HNSW + tsvector GIN)
    op.execute(
        """
        CREATE TABLE documents (
            doc_id              TEXT PRIMARY KEY,
            rel_path            TEXT NOT NULL UNIQUE,
            title               TEXT NOT NULL,
            file_sha256         TEXT NOT NULL,
            acl_sha256          TEXT NOT NULL,
            mime_type           TEXT NOT NULL,
            department_code     TEXT,
            min_clearance_level INTEGER NOT NULL DEFAULT 1 CHECK (min_clearance_level >= 0),
            indexed_at          TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_documents_dept_clearance ON documents(department_code, min_clearance_level);

        CREATE TABLE document_acls (
            doc_id    TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
            role_name TEXT NOT NULL,
            PRIMARY KEY (doc_id, role_name)
        );
        CREATE INDEX idx_doc_acls_role ON document_acls(role_name, doc_id);

        CREATE TABLE document_chunks (
            chunk_id       BIGSERIAL PRIMARY KEY,
            doc_id         TEXT NOT NULL REFERENCES documents(doc_id) ON DELETE CASCADE,
            chunk_index    INTEGER NOT NULL,
            title          TEXT NOT NULL DEFAULT '',
            section_path   TEXT NOT NULL DEFAULT '',
            page_number    INTEGER,
            content        TEXT NOT NULL,
            content_sha256 TEXT NOT NULL,
            embedding      vector(384) NOT NULL,
            search_vector  tsvector GENERATED ALWAYS AS (
                setweight(to_tsvector('english', coalesce(title, '')), 'A') ||
                setweight(to_tsvector('english', coalesce(section_path, '')), 'B') ||
                setweight(to_tsvector('english', coalesce(content, '')), 'C')
            ) STORED,
            UNIQUE (doc_id, chunk_index)
        );
        CREATE INDEX idx_document_chunks_doc_id ON document_chunks(doc_id);
        CREATE INDEX idx_document_chunks_search_vector_gin
            ON document_chunks USING gin (search_vector);
        CREATE INDEX idx_document_chunks_embedding_hnsw
            ON document_chunks USING hnsw (embedding vector_cosine_ops)
            WITH (m = 16, ef_construction = 64);
        """
    )

    # 3. Chat sessions and messages
    op.execute(
        """
        CREATE TABLE chat_sessions (
            conversation_id TEXT PRIMARY KEY,
            owner_subject   TEXT NOT NULL,
            title           TEXT NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW(),
            updated_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_chat_sessions_owner_updated
            ON chat_sessions(owner_subject, updated_at DESC);

        CREATE TABLE messages (
            id              BIGSERIAL PRIMARY KEY,
            conversation_id TEXT NOT NULL REFERENCES chat_sessions(conversation_id) ON DELETE CASCADE,
            role            TEXT NOT NULL CHECK (role IN ('user', 'assistant')),
            content         TEXT NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL DEFAULT NOW()
        );
        CREATE INDEX idx_messages_conversation_id ON messages(conversation_id, id);
        """
    )

    # 4. Cross-worker LLM admission control tables
    op.execute(
        """
        CREATE TABLE llm_leases (
            lease_id   TEXT PRIMARY KEY,
            expires_at DOUBLE PRECISION NOT NULL
        );
        CREATE INDEX idx_llm_leases_expires_at ON llm_leases(expires_at);

        CREATE TABLE llm_queue (
            ticket_id  TEXT PRIMARY KEY,
            created_at DOUBLE PRECISION NOT NULL,
            expires_at DOUBLE PRECISION NOT NULL
        );
        CREATE INDEX idx_llm_queue_order ON llm_queue(created_at ASC, ticket_id ASC);

        CREATE TABLE llm_metrics (
            id                    INTEGER PRIMARY KEY CHECK (id = 1),
            accepted              BIGINT NOT NULL DEFAULT 0,
            rejected              BIGINT NOT NULL DEFAULT 0,
            failed                BIGINT NOT NULL DEFAULT 0,
            completed             BIGINT NOT NULL DEFAULT 0,
            total_latency_seconds DOUBLE PRECISION NOT NULL DEFAULT 0.0
        );
        INSERT INTO llm_metrics (id) VALUES (1) ON CONFLICT (id) DO NOTHING;
        """
    )

    # 5. Enterprise relational catalog tables (+ sample employee_directory table)
    op.execute(
        """
        CREATE TABLE employee_directory (
            employee_id  TEXT PRIMARY KEY,
            display_name TEXT NOT NULL,
            department   TEXT NOT NULL
        );
        CREATE INDEX idx_employee_directory_dept ON employee_directory(department, display_name);

        CREATE TABLE departments (
            department_id     INTEGER PRIMARY KEY,
            code              TEXT NOT NULL UNIQUE,
            name              TEXT NOT NULL UNIQUE,
            cost_center       TEXT NOT NULL UNIQUE,
            annual_budget_usd INTEGER NOT NULL CHECK (annual_budget_usd >= 0),
            head_employee_sub TEXT
        );

        CREATE TABLE employees (
            employee_id     INTEGER PRIMARY KEY,
            sub             TEXT NOT NULL UNIQUE,
            full_name       TEXT NOT NULL,
            email           TEXT NOT NULL UNIQUE,
            department_code TEXT NOT NULL REFERENCES departments(code),
            role            TEXT NOT NULL CHECK (role IN ('employee', 'engineer', 'hr', 'analyst', 'admin')),
            title           TEXT NOT NULL,
            manager_sub     TEXT,
            location        TEXT NOT NULL,
            hire_date       DATE NOT NULL,
            status          TEXT NOT NULL CHECK (status IN ('active', 'on_leave', 'terminated'))
        );

        CREATE TABLE leave_balances (
            balance_id     INTEGER PRIMARY KEY,
            employee_sub   TEXT NOT NULL REFERENCES employees(sub),
            fiscal_year    INTEGER NOT NULL,
            leave_type     TEXT NOT NULL CHECK (leave_type IN ('pto', 'sick', 'parental', 'bereavement')),
            accrued_days   NUMERIC(6, 2) NOT NULL CHECK (accrued_days >= 0),
            used_days      NUMERIC(6, 2) NOT NULL CHECK (used_days >= 0),
            remaining_days NUMERIC(6, 2) NOT NULL CHECK (remaining_days >= 0),
            updated_at     TIMESTAMPTZ NOT NULL,
            UNIQUE (employee_sub, fiscal_year, leave_type)
        );

        CREATE TABLE it_tickets (
            ticket_id       INTEGER PRIMARY KEY,
            ticket_key      TEXT NOT NULL UNIQUE,
            requester_sub   TEXT NOT NULL REFERENCES employees(sub),
            assignee_sub    TEXT REFERENCES employees(sub),
            department_code TEXT NOT NULL REFERENCES departments(code),
            category        TEXT NOT NULL CHECK (category IN ('access', 'hardware', 'network', 'security', 'software')),
            priority        TEXT NOT NULL CHECK (priority IN ('P1', 'P2', 'P3', 'P4')),
            status          TEXT NOT NULL CHECK (status IN ('open', 'in_progress', 'blocked', 'resolved', 'closed')),
            summary         TEXT NOT NULL,
            created_at      TIMESTAMPTZ NOT NULL,
            updated_at      TIMESTAMPTZ NOT NULL
        );

        CREATE TABLE engineering_services (
            service_id       INTEGER PRIMARY KEY,
            service_slug     TEXT NOT NULL UNIQUE,
            service_name     TEXT NOT NULL,
            owner_dept_code  TEXT NOT NULL REFERENCES departments(code),
            oncall_sub       TEXT NOT NULL REFERENCES employees(sub),
            tier             TEXT NOT NULL CHECK (tier IN ('tier0', 'tier1', 'tier2', 'tier3')),
            environment      TEXT NOT NULL CHECK (environment IN ('prod', 'staging', 'internal')),
            slo_target_pct   NUMERIC(5, 2) NOT NULL CHECK (slo_target_pct > 0 AND slo_target_pct <= 100),
            last_incident_at TIMESTAMPTZ,
            runbook_doc_id   TEXT NOT NULL
        );

        CREATE TABLE budget_approvals (
            approval_id     INTEGER PRIMARY KEY,
            request_key     TEXT NOT NULL UNIQUE,
            department_code TEXT NOT NULL REFERENCES departments(code),
            requester_sub   TEXT NOT NULL REFERENCES employees(sub),
            approver_sub    TEXT REFERENCES employees(sub),
            fiscal_quarter  TEXT NOT NULL,
            category        TEXT NOT NULL CHECK (category IN ('cloud_infra', 'software_license', 'hardware', 'vendor_service', 'training')),
            amount_usd      INTEGER NOT NULL CHECK (amount_usd > 0),
            status          TEXT NOT NULL CHECK (status IN ('pending', 'approved', 'rejected')),
            justification   TEXT NOT NULL,
            submitted_at    TIMESTAMPTZ NOT NULL,
            decided_at      TIMESTAMPTZ
        );

        CREATE INDEX idx_employees_dept     ON employees(department_code, status);
        CREATE INDEX idx_leave_emp_year     ON leave_balances(employee_sub, fiscal_year);
        CREATE INDEX idx_tickets_dept_stat  ON it_tickets(department_code, status, priority);
        CREATE INDEX idx_tickets_requester  ON it_tickets(requester_sub, status);
        CREATE INDEX idx_services_dept_tier ON engineering_services(owner_dept_code, tier);
        CREATE INDEX idx_budgets_dept_qtr   ON budget_approvals(department_code, fiscal_quarter, status);
        """
    )


def downgrade() -> None:
    op.execute(
        """
        DROP TABLE IF EXISTS budget_approvals CASCADE;
        DROP TABLE IF EXISTS engineering_services CASCADE;
        DROP TABLE IF EXISTS it_tickets CASCADE;
        DROP TABLE IF EXISTS leave_balances CASCADE;
        DROP TABLE IF EXISTS employees CASCADE;
        DROP TABLE IF EXISTS departments CASCADE;
        DROP TABLE IF EXISTS employee_directory CASCADE;
        DROP TABLE IF EXISTS llm_metrics CASCADE;
        DROP TABLE IF EXISTS llm_queue CASCADE;
        DROP TABLE IF EXISTS llm_leases CASCADE;
        DROP TABLE IF EXISTS messages CASCADE;
        DROP TABLE IF EXISTS chat_sessions CASCADE;
        DROP TABLE IF EXISTS document_chunks CASCADE;
        DROP TABLE IF EXISTS document_acls CASCADE;
        DROP TABLE IF EXISTS documents CASCADE;
        DROP TABLE IF EXISTS audit_logs CASCADE;
        DROP TABLE IF EXISTS session_revocations CASCADE;
        DROP TABLE IF EXISTS user_roles CASCADE;
        DROP TABLE IF EXISTS users CASCADE;
        DROP TABLE IF EXISTS role_permissions CASCADE;
        DROP TABLE IF EXISTS permissions CASCADE;
        DROP TABLE IF EXISTS roles CASCADE;
        """
    )
