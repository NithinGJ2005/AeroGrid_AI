"""Real unmocked integration tests against the 6-table, 1,233-row enterprise SQLite database."""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import text

from app.audit import InMemoryAuditSink
from app.auth.service import Identity
from app.db.catalog import ENTERPRISE_QUERY_CATALOG
from app.db.service import (
    DatabasePermissionError,
    DatabaseQueryService,
    ParameterSmugglingError,
    create_read_only_engine,
    validate_catalog_static_safety,
)
from scripts.seed_enterprise_db import seed_database


@pytest.fixture(scope="module")
def real_enterprise_db(tmp_path_factory: pytest.TempPathFactory):
    db_file: Path = tmp_path_factory.mktemp("enterprise") / "enterprise.sqlite3"
    counts = seed_database(db_file, seed=42)
    engine = create_read_only_engine(f"sqlite:///{db_file.as_posix()}")
    audit_sink = InMemoryAuditSink()
    svc = DatabaseQueryService(
        engine=engine,
        catalog=ENTERPRISE_QUERY_CATALOG,
        audit_sink=audit_sink,
        max_result_rows=50,
        timeout_seconds=5,
    )
    return svc, engine, counts, audit_sink


def test_seeded_enterprise_schema_counts_and_static_safety(real_enterprise_db) -> None:
    _, engine, counts, _ = real_enterprise_db
    assert counts == {
        "departments": 8,
        "employees": 150,
        "leave_balances": 450,
        "it_tickets": 400,
        "engineering_services": 45,
        "budget_approvals": 180,
    }
    assert sum(counts.values()) == 1233
    validate_catalog_static_safety(ENTERPRISE_QUERY_CATALOG)

    with engine.connect() as conn:
        assert conn.execute(text("PRAGMA foreign_key_check")).fetchall() == []


def test_self_service_identity_isolation_and_smuggling_block(real_enterprise_db) -> None:
    svc, _, _, _ = real_enterprise_db
    alice = Identity("alice.employee", frozenset({"employee"}), frozenset({"database:read"}), department="OPS")
    bob = Identity("bob.engineer", frozenset({"engineer"}), frozenset({"database:read", "engineering:read"}), department="ENG")

    alice_leave = svc.execute("my.leave_balance", {"fiscal_year": 2026}, alice, "req-l1")
    bob_leave = svc.execute("my.leave_balance", {"fiscal_year": 2026}, bob, "req-l2")
    assert len(alice_leave.rows) == 3
    assert len(bob_leave.rows) == 3
    assert alice_leave.rows != bob_leave.rows

    alice_tickets = svc.execute("my.open_tickets", {"limit": 20}, alice, "req-t1")
    bob_tickets = svc.execute("my.open_tickets", {"limit": 20}, bob, "req-t2")
    assert len(alice_tickets.rows) >= 4
    assert len(bob_tickets.rows) >= 4
    assert {r["ticket_key"] for r in alice_tickets.rows}.isdisjoint(
        {r["ticket_key"] for r in bob_tickets.rows}
    )

    # Department-scoped tickets return distinct OPS vs ENG rows
    ops_dept = svc.execute("my.department_open_tickets", {"limit": 25}, alice, "req-d1")
    eng_dept = svc.execute("my.department_open_tickets", {"limit": 25}, bob, "req-d2")
    assert ops_dept.rows and eng_dept.rows
    assert {r["ticket_key"] for r in ops_dept.rows}.isdisjoint(
        {r["ticket_key"] for r in eng_dept.rows}
    )

    # Smuggling attempts are blocked
    for evil in (
        {"ctx_sub": "bob.engineer", "fiscal_year": 2026},
        {"CTX_DEPARTMENT": "ENG", "limit": 10},
        {"_ctx_roles": "admin", "fiscal_year": 2026},
    ):
        qid = "my.department_open_tickets" if "CTX_DEPARTMENT" in evil else "my.leave_balance"
        with pytest.raises(ParameterSmugglingError):
            svc.execute(qid, evil, alice, "req-smug")


def test_like_escaping_and_role_scoped_enterprise_queries(real_enterprise_db) -> None:
    svc, _, _, _ = real_enterprise_db
    alice = Identity("alice.employee", frozenset({"employee"}), frozenset({"database:read"}), department="OPS")
    bob = Identity("bob.engineer", frozenset({"engineer"}), frozenset({"database:read", "engineering:read"}), department="ENG")
    carol = Identity("carol.hr", frozenset({"hr"}), frozenset({"database:read", "hr:read"}), department="HR")
    admin = Identity("admin.root", frozenset({"admin"}), frozenset({"database:read", "admin:diagnostics", "hr:read", "engineering:read"}), department="SEC")

    # Exact substring match finds Alice Rivera, while wildcard storm '%' returns 0 rows
    found = svc.execute("enterprise.employee_directory_search", {"search_pattern": "Rivera"}, alice, "req-dir1")
    assert any(r["sub"] == "alice.employee" for r in found.rows)
    assert svc.execute("enterprise.employee_directory_search", {"search_pattern": "%_%"}, alice, "req-dir2").rows == []

    # RBAC enforced on engineering, HR, and finance queries
    with pytest.raises(DatabasePermissionError):
        svc.execute("engineering.service_catalog", {"tier": "tier0"}, alice, "req-eng-deny")
    with pytest.raises(DatabasePermissionError):
        svc.execute("hr.department_leave_summary", {"fiscal_year": 2026}, bob, "req-hr-deny")
    with pytest.raises(DatabasePermissionError):
        svc.execute("finance.budget_approvals", {"fiscal_quarter": "2026-Q4"}, alice, "req-fin-deny")

    # Authorized calls succeed with real relational rows & runbook links
    eng_svcs = svc.execute("engineering.service_catalog", {"tier": "tier0", "environment": "prod"}, bob, "req-eng-ok")
    assert len(eng_svcs.rows) >= 1
    assert eng_svcs.rows[0]["runbook_doc_id"].startswith("runbooks/svc-core-")

    hr_summary = svc.execute("hr.department_leave_summary", {"fiscal_year": 2026, "department_code": "ENG"}, carol, "req-hr-ok")
    assert len(hr_summary.rows) == 3  # pto, sick, parental

    budgets = svc.execute("finance.budget_approvals", {"fiscal_quarter": "2026-Q4", "status": "approved"}, admin, "req-fin-ok")
    assert len(budgets.rows) >= 1
    util = svc.execute("finance.department_budget_utilization", {}, admin, "req-util-ok")
    assert len(util.rows) == 8
