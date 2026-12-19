-- Enterprise relational schema for AeroGrid AI (PostgreSQL 16+ with pgvector)
-- Canonical schema management lives in Alembic migrations (migrations/versions/).
-- This reference DDL mirrors the 6-table enterprise catalog plus sample employee_directory.

CREATE TABLE IF NOT EXISTS employee_directory (
    employee_id  TEXT PRIMARY KEY,
    display_name TEXT NOT NULL,
    department   TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS departments (
    department_id     INTEGER PRIMARY KEY,
    code              TEXT NOT NULL UNIQUE,
    name              TEXT NOT NULL UNIQUE,
    cost_center       TEXT NOT NULL UNIQUE,
    annual_budget_usd INTEGER NOT NULL CHECK (annual_budget_usd >= 0),
    head_employee_sub TEXT
);

CREATE TABLE IF NOT EXISTS employees (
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

CREATE TABLE IF NOT EXISTS leave_balances (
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

CREATE TABLE IF NOT EXISTS it_tickets (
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

CREATE TABLE IF NOT EXISTS engineering_services (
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

CREATE TABLE IF NOT EXISTS budget_approvals (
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

CREATE INDEX IF NOT EXISTS idx_employee_directory_dept ON employee_directory(department, display_name);
CREATE INDEX IF NOT EXISTS idx_employees_dept          ON employees(department_code, status);
CREATE INDEX IF NOT EXISTS idx_leave_emp_year          ON leave_balances(employee_sub, fiscal_year);
CREATE INDEX IF NOT EXISTS idx_tickets_dept_stat       ON it_tickets(department_code, status, priority);
CREATE INDEX IF NOT EXISTS idx_tickets_requester       ON it_tickets(requester_sub, status);
CREATE INDEX IF NOT EXISTS idx_services_dept_tier      ON engineering_services(owner_dept_code, tier);
CREATE INDEX IF NOT EXISTS idx_budgets_dept_qtr        ON budget_approvals(department_code, fiscal_quarter, status);
