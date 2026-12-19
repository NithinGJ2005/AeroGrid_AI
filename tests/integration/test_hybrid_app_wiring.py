"""End-to-end FastAPI + MCP wiring tests for PostgreSQL pgvector hybrid RAG and ENTERPRISE_QUERY_CATALOG."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
from sqlalchemy import Engine
from starlette.testclient import TestClient

from app.config import Settings
from app.documents.hybrid import HybridDocumentStore
from app.main import create_app
from conftest import DeterministicHashEmbedder
from scripts.seed_enterprise_db import seed_enterprise_database


def _make_token(cfg: Settings, subject: str, roles: list[str], department: str | None = None) -> str:
    payload = {
        "sub": subject,
        "roles": roles,
        "aud": cfg.auth_audience,
        "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
    }
    if department:
        payload["department"] = department
    return jwt.encode(
        payload,
        cfg.dev_auth_signing_key.get_secret_value(),
        algorithm="HS256",
    )


def test_app_wires_hybrid_rag_and_enterprise_catalog_end_to_end(
    tmp_path: Path, pg_url: str, pg_clean: Engine
) -> None:
    seed_enterprise_database(pg_clean, seed=42)

    corpus = tmp_path / "corpus"
    eng_dir = corpus / "02_engineering" / "runbooks"
    emp_dir = corpus / "01_general_employee"
    eng_dir.mkdir(parents=True)
    emp_dir.mkdir(parents=True)
    (eng_dir / "_acl_policy.json").write_text(json.dumps({"allowed_roles": ["engineer", "admin"]}), encoding="utf-8")
    (emp_dir / "_acl_policy.json").write_text(json.dumps({"allowed_roles": ["employee", "engineer", "admin"]}), encoding="utf-8")
    (eng_dir / "svc-core-12.md").write_text("# Runbook svc-core-12\n\nIncident triage and rollback steps for svc-core-12.", encoding="utf-8")
    (emp_dir / "handbook.md").write_text("# Employee Handbook\n\nWelcome onboarding overview for employees.", encoding="utf-8")

    embedder = DeterministicHashEmbedder()
    store = HybridDocumentStore(engine=pg_clean, embedder=embedder)
    store.index_corpus(corpus)

    cfg = Settings(
        _env_file=None,
        app_env="test",
        secret_key="k" * 32,
        dev_auth_signing_key="s" * 32,
        enable_development_auth=True,
        rag_backend="hybrid",
        database_url=pg_url,
        db_catalog="enterprise",
        role_permission_map={
            "employee": ["chat:use", "documents:search", "database:read"],
            "engineer": ["chat:use", "documents:search", "database:read", "engineering:read"],
            "admin": ["chat:use", "documents:search", "database:read", "admin:diagnostics"],
        },
    )
    app = create_app(cfg, document_indexer=store)
    with TestClient(app) as client:
        eng_h = {"Authorization": f"Bearer {_make_token(cfg, 'bob.engineer', ['engineer'], 'ENG')}"}
        emp_h = {"Authorization": f"Bearer {_make_token(cfg, 'alice.employee', ['employee'], 'OPS')}"}
        adm_h = {"Authorization": f"Bearer {_make_token(cfg, 'admin.root', ['admin'], 'SEC')}"}

        db_res = client.post(
            "/api/v1/mcp/tools/query_database",
            headers=eng_h,
            json={"parameters": {"query_id": "engineering.service_catalog", "parameters": {"tier": "tier0", "environment": "prod"}}},
        )
        assert db_res.status_code == 200
        assert "svc-core-" in db_res.json()["content"]

        assert client.post(
            "/api/v1/mcp/tools/query_database",
            headers=emp_h,
            json={"parameters": {"query_id": "engineering.service_catalog", "parameters": {}}},
        ).status_code == 403
        assert client.post(
            "/api/v1/mcp/tools/query_database",
            headers=emp_h,
            json={"parameters": {"query_id": "my.leave_balance", "parameters": {"ctx_sub": "bob.engineer"}}},
        ).status_code == 403

        for _ in range(2):
            rag_res = client.post(
                "/api/v1/mcp/tools/search_documents",
                headers=eng_h,
                json={"parameters": {"query": "svc-core-12 incident triage rollback"}},
            )
            assert rag_res.status_code == 200
            assert any("svc-core-12" in c["filename"] for c in rag_res.json()["citations"])

        emp_rag = client.post(
            "/api/v1/mcp/tools/search_documents",
            headers=emp_h,
            json={"parameters": {"query": "svc-core-12 incident triage rollback"}},
        )
        assert emp_rag.status_code == 200
        assert all("svc-core-" not in c["filename"] for c in emp_rag.json()["citations"])

        metrics = client.get("/api/v1/admin/metrics", headers=adm_h)
        assert metrics.status_code == 200
        doc_cache = metrics.json()["caches"]["documents"]
        assert doc_cache["misses"] >= 1
        assert doc_cache["hits"] >= 1
