"""End-to-end FastAPI + MCP wiring tests for hybrid RAG and ENTERPRISE_QUERY_CATALOG."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from starlette.testclient import TestClient

from app.config import Settings
from app.main import create_app


def _make_token(cfg: Settings, subject: str, roles: list[str]) -> str:
    return jwt.encode(
        {
            "sub": subject,
            "roles": roles,
            "aud": cfg.auth_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
        },
        cfg.dev_auth_signing_key.get_secret_value(),
        algorithm="HS256",
    )


def test_app_wires_hybrid_rag_and_enterprise_catalog_end_to_end() -> None:
    model_dir = Path("models/bge-small-en-v1.5")
    hybrid_db = Path("data/eval_hybrid.sqlite3")
    ent_db = Path("enterprise.sqlite3")
    if not (model_dir.is_dir() and hybrid_db.is_file() and ent_db.is_file()):
        pytest.skip("Pre-staged offline BGE model, hybrid index, or enterprise DB not present")

    cfg = Settings(
        _env_file=None,
        app_env="test",
        secret_key="k" * 32,
        dev_auth_signing_key="s" * 32,
        enable_development_auth=True,
        rag_backend="hybrid",
        rag_embedding_model_dir=model_dir,
        rag_hybrid_index_db_path=hybrid_db,
        database_url=f"sqlite:///{ent_db.as_posix()}",
        db_catalog="enterprise",
        role_permission_map={
            "employee": ["chat:use", "documents:search", "database:read"],
            "engineer": ["chat:use", "documents:search", "database:read", "engineering:read"],
            "admin": ["chat:use", "documents:search", "database:read", "admin:diagnostics"],
        },
    )
    app = create_app(cfg)
    with TestClient(app) as client:
        eng_h = {"Authorization": f"Bearer {_make_token(cfg, 'bob.engineer', ['engineer'])}"}
        emp_h = {"Authorization": f"Bearer {_make_token(cfg, 'alice.employee', ['employee'])}"}
        adm_h = {"Authorization": f"Bearer {_make_token(cfg, 'admin.root', ['admin'])}"}

        # 1. Engineer queries real enterprise service catalog via MCP
        db_res = client.post(
            "/api/v1/mcp/tools/query_database",
            headers=eng_h,
            json={"parameters": {"query_id": "engineering.service_catalog", "parameters": {"tier": "tier0", "environment": "prod"}}},
        )
        assert db_res.status_code == 200
        assert "svc-core-" in db_res.json()["content"]

        # 2. Employee is denied engineering.service_catalog AND blocked from ctx_sub smuggling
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

        # 3. Engineer searches real hybrid RAG index twice (1 miss, 1 hit)
        for _ in range(2):
            rag_res = client.post(
                "/api/v1/mcp/tools/search_documents",
                headers=eng_h,
                json={"parameters": {"query": "svc-core-12 incident triage rollback"}},
            )
            assert rag_res.status_code == 200
            assert any("svc-core-12" in c["filename"] for c in rag_res.json()["citations"])

        # 4. Employee cannot retrieve engineering runbooks through FastAPI MCP boundary
        emp_rag = client.post(
            "/api/v1/mcp/tools/search_documents",
            headers=emp_h,
            json={"parameters": {"query": "svc-core-12 incident triage rollback"}},
        )
        assert emp_rag.status_code == 200
        assert all("svc-core-" not in c["filename"] for c in emp_rag.json()["citations"])

        # 5. Cache telemetry reports hybrid cache miss/hit counters
        metrics = client.get("/api/v1/admin/metrics", headers=adm_h)
        assert metrics.status_code == 200
        doc_cache = metrics.json()["caches"]["documents"]
        assert doc_cache["misses"] >= 1
        assert doc_cache["hits"] >= 1
