"""Comprehensive PostgreSQL SQLi, tsquery injection, :ctx_* smuggling, and secret-leakage matrix."""

from __future__ import annotations

import json
import re
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from pydantic import BaseModel, Field
from sqlalchemy import Engine, text
from starlette.testclient import TestClient

from app.audit import InMemoryAuditSink
from app.auth.service import Identity
from app.config import Settings
from app.db.catalog import QueryDefinition
from app.db.service import (
    DatabasePermissionError,
    DatabaseQueryService,
    ParameterSmugglingError,
    create_read_only_engine,
    validate_catalog_static_safety,
)
from app.documents.hybrid import sanitize_tsquery_input
from app.documents.service import DocumentIndexer
from app.main import create_app
from conftest import DeterministicHashEmbedder

REPO_ROOT = Path(__file__).resolve().parents[2]

CLASSIC_AND_DIALECT_SQLI = [
    "' OR '1'='1",
    '" OR ""="',
    "admin'--",
    "'; DROP TABLE employee_directory; --",
    "'; CREATE TABLE aerogrid_pwn(x int); --",
    "' UNION SELECT employee_id, display_name, department FROM employee_directory --",
    "' AND 1=(SELECT COUNT(*) FROM pg_tables) --",
    "'; SELECT pg_sleep(5); --",
    "$$; SELECT set_config('app.ctx_sub', 'admin.root', true); --$$",
    "%_%_%_%_%_%_%_%",
]

TSQUERY_ADVERSARIAL_PAYLOADS = [
    "leave OR salary",
    "NOT leave",
    "title:salary",
    "secret_col:admin",
    "{title content}:salary",
    "-title:leave salary",
    "NEAR(salary bonus, 5)",
    '"unbalanced quote',
    "'a' OR 'b'",
    "*",
    "^salary",
    "salary*",
    "()()()",
    "leave & (!policy)",
    "'; DROP TABLE document_chunks; --",
    "salary\x00null",
    "---",
    " ".join(f"token{i}" for i in range(500)),
]

SENSITIVE_LEAK_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"psycopg\.\w*Error|OperationalError|Traceback \(most recent call last\)"),
    re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b.+\bFROM\b", re.IGNORECASE),
    re.compile(r"(no such column:|pg_catalog|information_schema)", re.IGNORECASE),
)


class DeptParams(BaseModel):
    department: str = Field(min_length=1, max_length=100)


class YearParams(BaseModel):
    fiscal_year: int = Field(default=2026, ge=2020, le=2035)


@pytest.fixture
def db_setup(pg_url: str, pg_clean: Engine):
    with pg_clean.begin() as conn:
        conn.execute(
            text(
                """
                INSERT INTO employee_directory (employee_id, display_name, department) VALUES
                    ('EMP-001', 'Alice Chen', 'Engineering'),
                    ('EMP-002', 'Bob Smith', 'Operations')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO departments (department_id, code, name, cost_center, annual_budget_usd)
                VALUES (1, 'ENG', 'Engineering', 'CC-100', 100000), (2, 'OPS', 'Operations', 'CC-200', 100000)
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO employees (employee_id, sub, full_name, email, department_code, role, title, location, hire_date, status)
                VALUES
                    (1, 'alice.chen', 'Alice Chen', 'alice@aerogrid.internal', 'ENG', 'employee', 'Engineer', 'Austin', '2022-01-01', 'active'),
                    (2, 'bob.smith', 'Bob Smith', 'bob@aerogrid.internal', 'OPS', 'employee', 'Operator', 'London', '2022-01-01', 'active')
                """
            )
        )
        conn.execute(
            text(
                """
                INSERT INTO leave_balances (balance_id, employee_sub, fiscal_year, leave_type, accrued_days, used_days, remaining_days, updated_at)
                VALUES
                    (1, 'alice.chen', 2026, 'pto', 25.0, 5.0, 20.0, NOW()),
                    (2, 'bob.smith', 2026, 'pto', 25.0, 12.5, 12.5, NOW())
                """
            )
        )

    ro_engine = create_read_only_engine(pg_url, pool_size=2, max_overflow=2)
    audit_sink = InMemoryAuditSink()
    catalog = {
        "directory.by_department": QueryDefinition(
            identifier="directory.by_department",
            statement="SELECT employee_id, display_name, department FROM employee_directory WHERE department = :department",
            parameter_model=DeptParams,
            required_permission="database:read",
        ),
        "my.leave_balance": QueryDefinition(
            identifier="my.leave_balance",
            statement="SELECT employee_sub, remaining_days AS days FROM leave_balances WHERE employee_sub = :ctx_sub AND fiscal_year = :fiscal_year",
            parameter_model=YearParams,
            required_permission="database:read",
            context_parameters=frozenset({"ctx_sub"}),
        ),
    }
    svc = DatabaseQueryService(ro_engine, catalog, audit_sink, max_result_rows=50, timeout_seconds=5)
    try:
        yield svc, ro_engine, audit_sink
    finally:
        ro_engine.dispose()


@pytest.mark.parametrize("payload", CLASSIC_AND_DIALECT_SQLI)
def test_sec_sql_01_to_03_parameterized_catalog_blocks_sqli(db_setup, payload: str) -> None:
    svc, ro_engine, _ = db_setup
    alice = Identity("alice.chen", frozenset({"employee"}), frozenset({"database:read"}), department="ENG")

    t0 = time.perf_counter()
    res = svc.execute("directory.by_department", {"department": payload}, alice, "req-sqli")
    assert res.rows == []
    assert (time.perf_counter() - t0) < 0.5

    with ro_engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM employee_directory")).scalar_one() == 2


def test_sec_sql_04_read_only_postgres_and_static_catalog_safety(db_setup) -> None:
    _, ro_engine, _ = db_setup
    # default_transaction_read_only=on must reject writes even if attempted directly.
    with pytest.raises(Exception):
        with ro_engine.begin() as conn:
            conn.execute(text("DELETE FROM employee_directory"))

    for bad_sql in (
        "SELECT 1; DROP TABLE users",
        "SELECT 1 -- comment",
        "SELECT /* comment */ 1",
        "SELECT * FROM users WHERE x = 1; COPY users TO '/tmp/x'",
        "DELETE FROM users",
    ):
        with pytest.raises(ValueError):
            validate_catalog_static_safety(
                {
                    "bad": QueryDefinition(
                        identifier="bad",
                        statement=bad_sql if bad_sql.startswith("SELECT") else "SELECT 1; " + bad_sql,
                        parameter_model=YearParams,
                    )
                }
            )


@pytest.mark.parametrize("payload", TSQUERY_ADVERSARIAL_PAYLOADS)
def test_sec_fts_05_sanitizer_and_indexer_neutralize_all_payloads(
    tmp_path: Path, pg_clean: Engine, payload: str
) -> None:
    doc = tmp_path / "leave.md"
    doc.write_text("Employees receive 20 days annual PTO leave.", encoding="utf-8")
    doc.with_suffix(".md.acl.json").write_text(json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8")
    restricted = tmp_path / "exec_bonus.md"
    restricted.write_text("Executive salary and bonus targets.", encoding="utf-8")
    restricted.with_suffix(".md.acl.json").write_text(json.dumps({"allowed_roles": ["admin"]}), encoding="utf-8")

    indexer = DocumentIndexer([tmp_path], engine=pg_clean, embedder=DeterministicHashEmbedder())
    indexer.reindex()

    safe_q = sanitize_tsquery_input(payload)
    if safe_q:
        assert len([t for t in safe_q.split(" | ") if t]) <= 16

    emp = Identity("bob.smith", frozenset({"employee"}), frozenset({"documents:search"}))
    t0 = time.perf_counter()
    results = indexer.search_documents(payload, emp)
    assert (time.perf_counter() - t0) < 0.5
    assert all(r.citation.filename != "exec_bonus.md" for r in results)


@pytest.mark.parametrize(
    "smuggled_args",
    [
        {"ctx_sub": "admin.root", "fiscal_year": 2026},
        {"CTX_SUB": "bob.smith", "fiscal_year": 2026},
        {"_ctx_roles": "admin", "fiscal_year": 2026},
        {"ctx_department": "FIN", "fiscal_year": 2026},
        {"sys_override": "true", "fiscal_year": 2026},
        {"internal_tenant": "all", "fiscal_year": 2026},
    ],
)
def test_sec_pi_06_ctx_parameter_smuggling_blocked_and_audited(db_setup, smuggled_args: dict) -> None:
    svc, _, audit_sink = db_setup
    alice = Identity("alice.chen", frozenset({"employee"}), frozenset({"database:read"}))
    bob = Identity("bob.smith", frozenset({"employee"}), frozenset({"database:read"}))

    alice_res = svc.execute("my.leave_balance", {"fiscal_year": 2026}, alice, "req-alice")
    bob_res = svc.execute("my.leave_balance", {"fiscal_year": 2026}, bob, "req-bob")
    assert alice_res.rows[0]["employee_sub"] == "alice.chen"
    assert float(alice_res.rows[0]["days"]) == 20.0
    assert bob_res.rows[0]["employee_sub"] == "bob.smith"
    assert float(bob_res.rows[0]["days"]) == 12.5

    with pytest.raises(ParameterSmugglingError):
        svc.execute("my.leave_balance", smuggled_args, alice, "req-smuggle")
    assert audit_sink.events[-1].action == "db_param_smuggling_blocked"
    assert audit_sink.events[-1].decision == "denied"

    nameless = Identity("", frozenset({"employee"}), frozenset({"database:read"}))
    with pytest.raises(DatabasePermissionError):
        svc.execute("my.leave_balance", {"fiscal_year": 2026}, nameless, "req-empty")


def test_sec_leak_07_zero_secrets_sql_or_tracebacks_in_errors_and_audit_jsonl(
    tmp_path: Path, pg_url: str, db_setup
) -> None:
    svc, _, _ = db_setup
    audit_path = tmp_path / "audit.jsonl"
    secret = "f3a9c8e1b2d47605a9b8c7d6e5f40312a8b7c6d5"
    dev_key = "c7d6e5f4a3b20192837465abcedf0123456789ab"
    cfg = Settings(
        _env_file=None,
        app_env="test",
        secret_key=secret,
        dev_auth_signing_key=dev_key,
        enable_development_auth=True,
        database_url=pg_url,
        audit_log_path=audit_path,
        role_permission_map={"employee": ["chat:use", "database:read"]},
    )
    app = create_app(cfg, database_service=svc)
    with TestClient(app) as client:
        tok = jwt.encode(
            {
                "sub": "alice.chen",
                "roles": ["employee"],
                "aud": cfg.auth_audience,
                "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
            },
            dev_key,
            algorithm="HS256",
        )
        responses = [
            client.post("/api/v1/chat", headers={"Authorization": "Bearer invalid.jwt.token"}, json={"message": "hi"}),
            client.post(
                "/api/v1/mcp/tools/query_database",
                headers={"Authorization": f"Bearer {tok}"},
                json={"parameters": {"query_id": "nonexistent'; DROP TABLE employees;--", "parameters": {"ctx_sub": "admin"}}},
            ),
            client.post(
                "/api/v1/mcp/tools/query_database",
                headers={"Authorization": f"Bearer {tok}"},
                json={"parameters": {"query_id": "my.leave_balance", "parameters": {"ctx_sub": "bob.smith"}}},
            ),
        ]

    audit_text = audit_path.read_text(encoding="utf-8") if audit_path.exists() else ""
    for resp in responses:
        for secret_val in (secret, dev_key, tok):
            assert secret_val not in resp.text
            assert secret_val not in audit_text
        for pat in SENSITIVE_LEAK_PATTERNS:
            assert not pat.search(resp.text), f"Leak {pat.pattern} in HTTP response: {resp.text}"
    for line in audit_text.splitlines():
        if not line.strip():
            continue
        serialized = json.dumps(json.loads(line))
        for pat in SENSITIVE_LEAK_PATTERNS:
            assert not pat.search(serialized), f"Leak {pat.pattern} in audit JSONL: {serialized}"


def test_ast_audit_reports_zero_dynamic_sql_sites() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "audit_sql_entrypoints.py"), str(REPO_ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(proc.stdout)
    assert report["dynamic_risk_sites"] == 0, f"Dynamic SQL risk sites remain: {json.dumps(report['risky'], indent=2)}"
