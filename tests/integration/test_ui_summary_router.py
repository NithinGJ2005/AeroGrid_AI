"""Integration test for role-scoped GET /api/v1/ui/summary."""

from __future__ import annotations

import secrets

import pytest
from fastapi.testclient import TestClient
from sqlalchemy import text

from app.config import AuthMode, Environment, Settings
from app.main import create_app


def test_ui_summary_requires_auth_and_scopes_by_role(pg_url, pg_clean, tmp_path):
    settings = Settings(
        _env_file=None,
        app_env=Environment.TEST,
        auth_mode=AuthMode.LOCAL,
        database_url=pg_url,
        secret_key="test-secret-key-at-least-32-characters-long!",
        audit_log_path=str(tmp_path / "audit.jsonl"),
        enable_development_auth=False,
        role_permission_map={
            "employee": ["chat:use", "documents:search", "database:read"],
            "admin": ["chat:use", "documents:search", "database:read", "admin:diagnostics", "audit:read"],
        },
    )
    app = create_app(settings=settings)
    client = TestClient(app)

    # Unauthenticated fails closed
    assert client.get("/api/v1/ui/summary").status_code == 401

    # Seed 1 public doc (clearance 1) + 1 restricted admin doc (clearance 4)
    with app.state.db_pool.sync_engine.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO documents (doc_id, rel_path, title, file_sha256, acl_sha256, mime_type, department_code, min_clearance_level) "
                "VALUES ('pub-1', 'pub.md', 'Public Policy', 'aaa', 'acl1', 'text/markdown', NULL, 1), "
                "       ('sec-1', 'sec.md', 'Admin Runbook', 'bbb', 'acl2', 'text/markdown', 'SEC', 4) "
                "ON CONFLICT (doc_id) DO NOTHING"
            )
        )
        conn.execute(
            text(
                "INSERT INTO document_acls (doc_id, role_name) VALUES ('pub-1', 'employee'), ('sec-1', 'admin') "
                "ON CONFLICT DO NOTHING"
            )
        )

    emp_pw = f"Ui-{secrets.token_urlsafe(14)}!"
    adm_pw = f"Adm-{secrets.token_urlsafe(14)}!"
    app.state.account_store.create_user(
        username="emp.summary",
        full_name="Emp Summary",
        password=emp_pw,
        roles=["employee"],
    )
    app.state.account_store.create_user(
        username="adm.summary",
        full_name="Adm Summary",
        password=adm_pw,
        roles=["admin"],
    )

    emp_tok = client.post(
        "/api/v1/auth/login", json={"username": "emp.summary", "password": emp_pw}
    ).json()["access_token"]
    adm_tok = client.post(
        "/api/v1/auth/login", json={"username": "adm.summary", "password": adm_pw}
    ).json()["access_token"]

    emp_data = client.get("/api/v1/ui/summary", headers={"Authorization": f"Bearer {emp_tok}"}).json()
    adm_data = client.get("/api/v1/ui/summary", headers={"Authorization": f"Bearer {adm_tok}"}).json()

    assert emp_data["documents"]["authorized_count"] == 1
    assert adm_data["documents"]["authorized_count"] == 2
