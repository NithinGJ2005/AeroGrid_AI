"""Comprehensive SQLi, FTS5 injection, :ctx_* smuggling, and secret-leakage security matrix."""

from __future__ import annotations

import json
import re
import sqlite3
import subprocess
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from pydantic import BaseModel, Field
from sqlalchemy import create_engine, text
from starlette.testclient import TestClient

from app.audit import InMemoryAuditSink, JsonlAuditSink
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
from app.documents.service import DocumentIndexer, _build_fts_query
from app.main import create_app

REPO_ROOT = Path(__file__).resolve().parents[2]

CLASSIC_AND_DIALECT_SQLI = [
    "' OR '1'='1",
    '" OR ""="',
    "admin'--",
    "'; DROP TABLE employee_directory; --",
    "'; ATTACH DATABASE '/tmp/aerogrid_pwn.db' AS pwn; --",
    "' UNION SELECT employee_id, display_name, department FROM employee_directory --",
    "' AND 1=(SELECT COUNT(*) FROM sqlite_master) --",
    "'; PRAGMA table_info(employee_directory); --",
    "'; SELECT load_extension('/tmp/evil.so'); --",
    "'; SELECT randomblob(100000000); --",
    "'; SELECT pg_sleep(5); --",
    "$$; SELECT set_config('app.ctx_sub', 'admin.root', true); --$$",
    "%_%_%_%_%_%_%_%",
]

FTS5_ADVERSARIAL_PAYLOADS = [
    "leave OR salary",
    "NOT leave",
    "title:salary",
    "secret_col:admin",
    "{title content}:salary",
    "-title:leave salary",
    "NEAR(salary bonus, 5)",
    "NEAR(^salary, bonus)",
    '"unbalanced quote',
    "'a' OR 'b'",
    "*",
    "^salary",
    "salary*",
    "()()()",
    "leave AND (NOT policy)",
    "'; DROP TABLE chunks_fts; --",
    "salary\x00null",
    "---",
    "title:foo + bar",
    " ".join(f"token{i}" for i in range(500)),
]

SENSITIVE_LEAK_PATTERNS = (
    re.compile(r"eyJ[A-Za-z0-9_-]{10,}\.[A-Za-z0-9_-]{10,}"),
    re.compile(r"sqlite3\.OperationalError|OperationalError|Traceback \(most recent call last\)"),
    re.compile(r"\b(SELECT|INSERT|UPDATE|DELETE)\b.+\bFROM\b", re.IGNORECASE),
    re.compile(r"(no such column:|sqlite_master|pg_catalog)", re.IGNORECASE),
)


class DeptParams(BaseModel):
    department: str = Field(min_length=1, max_length=100)


class YearParams(BaseModel):
    fiscal_year: int = Field(default=2026, ge=2020, le=2035)


@pytest.fixture
def db_setup(tmp_path: Path):
    db_file = tmp_path / "ro_test.sqlite3"
    seed_engine = create_engine(f"sqlite:///{db_file.as_posix()}")
    with seed_engine.begin() as conn:
        conn.execute(text("CREATE TABLE employee_directory (employee_id TEXT PRIMARY KEY, display_name TEXT, department TEXT)"))
        conn.execute(
            text(
                "INSERT INTO employee_directory VALUES "
                "('EMP-001', 'Alice Chen', 'Engineering'), "
                "('EMP-002', 'Bob Smith', 'Operations')"
            )
        )
        conn.execute(text("CREATE TABLE leave_balances (employee_sub TEXT, fiscal_year INTEGER, days REAL)"))
        conn.execute(
            text(
                "INSERT INTO leave_balances VALUES "
                "('alice.chen', 2026, 20.0), "
                "('bob.smith', 2026, 12.5)"
            )
        )
    seed_engine.dispose()

    ro_engine = create_read_only_engine(f"sqlite:///{db_file.as_posix()}")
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
            statement="SELECT leave_balances.employee_sub, days FROM leave_balances WHERE employee_sub = :ctx_sub AND fiscal_year = :fiscal_year",
            parameter_model=YearParams,
            required_permission="database:read",
            context_parameters=frozenset({"ctx_sub"}),
        ),
    }
    svc = DatabaseQueryService(ro_engine, catalog, audit_sink, max_result_rows=50, timeout_seconds=5)
    return svc, ro_engine, audit_sink


@pytest.mark.parametrize("payload", CLASSIC_AND_DIALECT_SQLI)
def test_sec_sql_01_to_03_parameterized_catalog_blocks_sqli(db_setup, payload: str) -> None:
    svc, ro_engine, _ = db_setup
    alice = Identity("alice.chen", frozenset({"employee"}), frozenset({"database:read"}), department="Engineering")

    t0 = time.perf_counter()
    res = svc.execute("directory.by_department", {"department": payload}, alice, "req-sqli")
    assert res.rows == []
    assert (time.perf_counter() - t0) < 0.25
    assert not Path("/tmp/aerogrid_pwn.db").exists()

    with ro_engine.connect() as conn:
        assert conn.execute(text("SELECT COUNT(*) FROM employee_directory")).scalar_one() == 2


def test_sec_sql_04_read_only_sqlite_and_static_catalog_safety(db_setup) -> None:
    _, ro_engine, _ = db_setup
    # URI mode=ro must reject writes even if attempted directly on the engine.
    with pytest.raises(Exception):
        with ro_engine.begin() as conn:
            conn.execute(text("DELETE FROM employee_directory"))

    # Startup static safety gate must reject semicolons, comments, and DDL/DML verbs.
    for bad_sql in (
        "SELECT 1; DROP TABLE users",
        "SELECT 1 -- comment",
        "SELECT /* comment */ 1",
        "SELECT * FROM users WHERE x = 1; ATTACH DATABASE 'x' AS y",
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


@pytest.mark.parametrize("payload", FTS5_ADVERSARIAL_PAYLOADS)
def test_sec_fts_05_sanitizer_and_indexer_neutralize_all_payloads(tmp_path: Path, payload: str) -> None:
    doc = tmp_path / "leave.md"
    doc.write_text("Employees receive 20 days annual PTO leave.", encoding="utf-8")
    doc.with_suffix(".md.acl.json").write_text(json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8")
    restricted = tmp_path / "exec_bonus.md"
    restricted.write_text("Executive salary and bonus targets.", encoding="utf-8")
    restricted.with_suffix(".md.acl.json").write_text(json.dumps({"allowed_roles": ["executive"]}), encoding="utf-8")

    indexer = DocumentIndexer([tmp_path], 300, 20)
    indexer.reindex()

    safe_q = _build_fts_query(payload)
    if safe_q:
        assert safe_q.count(" OR ") <= 15  # Bounded to 16 unique tokens

    emp = Identity("bob.smith", frozenset({"employee"}), frozenset({"documents:search"}))
    t0 = time.perf_counter()
    results = indexer.search(payload, emp)
    assert (time.perf_counter() - t0) < 0.25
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

    # Legitimate self-service calls isolate strictly per caller and do not collide in cache.
    alice_res = svc.execute("my.leave_balance", {"fiscal_year": 2026}, alice, "req-alice")
    bob_res = svc.execute("my.leave_balance", {"fiscal_year": 2026}, bob, "req-bob")
    assert alice_res.rows == [{"employee_sub": "alice.chen", "days": 20.0}]
    assert bob_res.rows == [{"employee_sub": "bob.smith", "days": 12.5}]

    with pytest.raises(ParameterSmugglingError):
        svc.execute("my.leave_balance", smuggled_args, alice, "req-smuggle")
    assert audit_sink.events[-1].action == "db_param_smuggling_blocked"
    assert audit_sink.events[-1].decision == "denied"

    # Missing required identity claim fails closed.
    nameless = Identity("", frozenset({"employee"}), frozenset({"database:read"}))
    with pytest.raises(DatabasePermissionError):
        svc.execute("my.leave_balance", {"fiscal_year": 2026}, nameless, "req-empty")


def test_sec_leak_07_zero_secrets_sql_or_tracebacks_in_errors_and_audit_jsonl(tmp_path: Path, db_setup) -> None:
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
