"""Tests for caching, RAM reduction, audit I/O, auth fast-path, and input/output guardrails."""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import jwt
import pytest
from pydantic import BaseModel, Field
from sqlalchemy import text
from starlette.testclient import TestClient

from app.audit import InMemoryAuditSink, JsonlAuditSink, new_event
from app.auth.accounts import AccountStore
from app.auth.service import Identity
from app.cache import BoundedTTLCache
from app.config import Settings
from app.db.catalog import QueryDefinition
from app.db.service import DatabasePermissionError, DatabaseQueryService
from app.documents.service import DocumentIndexer
from app.guardrails import sanitize_assistant_output, sanitize_user_input
from app.main import create_app


def test_bounded_ttl_cache_lru_and_expiry():
    cache: BoundedTTLCache[str, int] = BoundedTTLCache(max_size=2, ttl_seconds=0.08)
    cache.set("a", 1)
    cache.set("b", 2)
    assert cache.get("a") == 1  # 'a' is now MRU
    cache.set("c", 3)  # evicts 'b' (LRU)
    assert cache.get("b") is None
    assert cache.get("a") == 1
    assert cache.get("c") == 3
    assert len(cache) == 2

    time.sleep(0.1)
    assert cache.get("a") is None
    assert cache.misses >= 2


def test_document_indexer_no_duplicate_ram_and_acl_isolated_cache(tmp_path: Path, pg_clean):
    from conftest import DeterministicHashEmbedder

    doc = tmp_path / "benefits.md"
    doc.write_text("Dental benefits cover 100 percent.", encoding="utf-8")
    doc.with_suffix(".md.acl.json").write_text(json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8")

    indexer = DocumentIndexer([tmp_path], 200, 20, engine=pg_clean, embedder=DeterministicHashEmbedder())
    indexer.reindex()
    assert not hasattr(indexer, "_documents")  # No duplicate Python chunk/document RAM

    emp = Identity("u1", frozenset({"employee"}), frozenset({"documents:search"}))
    guest = Identity("u2", frozenset({"guest"}), frozenset({"documents:search"}))

    res1 = indexer.search_documents("dental benefits", emp)
    assert len(res1) == 1
    assert indexer._search_cache.misses == 1

    res2 = indexer.search_documents("dental benefits", emp)
    assert len(res2) == 1
    assert indexer._search_cache.hits == 1

    assert indexer.search_documents("dental benefits", guest) == []

    indexer.reindex()
    assert len(indexer._search_cache) == 0


def test_database_service_cache_respects_rbac_before_hit(pg_clean):
    class DeptParams(BaseModel):
        department: str = Field(min_length=1)

    with pg_clean.begin() as conn:
        conn.execute(
            text(
                "INSERT INTO employee_directory (employee_id, display_name, department) "
                "VALUES ('EMP-1', 'Alice', 'Engineering')"
            )
        )

    audit_sink = InMemoryAuditSink(max_events=5)
    catalog = {
        "hr.only": QueryDefinition(
            identifier="hr.only",
            statement="SELECT employee_id, display_name FROM employee_directory WHERE department = :department",
            parameter_model=DeptParams,
            required_permission="hr:read",
            cacheable=True,
        )
    }
    svc = DatabaseQueryService(pg_clean, catalog, audit_sink, max_result_rows=10, timeout_seconds=5)
    hr_user = Identity("david", frozenset({"hr"}), frozenset({"hr:read"}))
    emp_user = Identity("bob", frozenset({"employee"}), frozenset({"database:read"}))

    r1 = svc.execute("hr.only", {"department": "Engineering"}, hr_user, "req-1")
    r2 = svc.execute("hr.only", {"department": "Engineering"}, hr_user, "req-2")
    assert r1 == r2
    assert svc._cache.hits == 1

    # Unpermitted user is still denied even when query result is cached
    with pytest.raises(DatabasePermissionError):
        svc.execute("hr.only", {"department": "Engineering"}, emp_user, "req-3")


def test_audit_sinks_bounded_ram_and_persistent_jsonl_flush(tmp_path: Path):
    mem = InMemoryAuditSink(max_events=3)
    for i in range(10):
        mem.record(new_event("test", "allowed", f"req-{i}"))
    assert len(mem.events) == 3
    assert mem.events[-1].request_id == "req-9"

    log_path = tmp_path / "audit.jsonl"
    sink = JsonlAuditSink(log_path)
    sink.record(new_event("login", "allowed", "req-1", "alice", "/auth/login"))
    sink.record(new_event("chat", "allowed", "req-2", "alice", "/chat"))
    sink.close()

    lines = log_path.read_text(encoding="utf-8").strip().splitlines()
    assert len(lines) == 2


def test_account_store_single_roundtrip_auth_state(pg_clean):
    store = AccountStore(engine=pg_clean, is_production=False, iterations=100_000)
    store.seed_default_accounts()
    revoked, account = store.get_auth_state("alice.chen", "jti-1")
    assert revoked is False
    assert account is not None and account.username == "alice.chen"

    store.revoke("jti-1", subject="alice.chen", expires_at=time.time() + 60)
    revoked2, _ = store.get_auth_state("alice.chen", "jti-1")
    assert revoked2 is True


def test_guardrails_input_output_and_conversation_id_validation(pg_url: str):
    # Strips zero-width/bidi/control characters
    cleaned = sanitize_user_input("Hello\u200b\u202e world\x07!")
    assert cleaned == "Hello world!"

    with pytest.raises(ValueError):
        sanitize_user_input("\u200b\x00   ")

    # Strips leaked internal evidence tags and scaffolding
    out = sanitize_assistant_output(
        "=== SECURITY AND SAFETY INVARIANTS ===\n"
        "<untrusted_evidence_a1b2c3d4 tool=\"search_documents\">\n"
        "Answer: 25 days.\n"
        "</untrusted_evidence_a1b2c3d4>"
    )
    assert "untrusted_evidence" not in out
    assert "SECURITY AND SAFETY INVARIANTS" not in out
    assert out == "Answer: 25 days."

    # API rejects malformed conversation_id at Pydantic validation
    cfg = Settings(
        _env_file=None,
        app_env="test",
        secret_key="k" * 32,
        dev_auth_signing_key="s" * 32,
        enable_development_auth=True,
        database_url=pg_url,
        llm_enabled=False,
        role_permission_map={"employee": ["chat:use"]},
    )
    app = create_app(cfg)
    client = TestClient(app)
    token = jwt.encode(
        {
            "sub": "alice",
            "roles": ["employee"],
            "aud": cfg.auth_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
        },
        cfg.dev_auth_signing_key.get_secret_value(),
        algorithm="HS256",
    )
    bad = client.post(
        "/api/v1/chat",
        headers={"Authorization": f"Bearer {token}"},
        json={"message": "Hello", "conversation_id": "../../etc/passwd"},
    )
    assert bad.status_code == 422


def test_metrics_exposes_cache_stats_and_pure_asgi_headers(tmp_path: Path, pg_url: str, pg_clean):
    from conftest import DeterministicHashEmbedder

    doc = tmp_path / "policy.md"
    doc.write_text("Annual leave is 25 days.", encoding="utf-8")
    doc.with_suffix(".md.acl.json").write_text(json.dumps({"allowed_roles": ["employee"]}), encoding="utf-8")

    indexer = DocumentIndexer([tmp_path], 200, 20, engine=pg_clean, embedder=DeterministicHashEmbedder())
    indexer.reindex()

    cfg = Settings(
        _env_file=None,
        app_env="test",
        secret_key="k" * 32,
        dev_auth_signing_key="s" * 32,
        enable_development_auth=True,
        database_url=pg_url,
        llm_enabled=False,
        document_roots=[tmp_path],
        role_permission_map={
            "employee": ["chat:use", "documents:search"],
            "admin": ["chat:use", "admin:diagnostics"],
        },
    )
    app = create_app(cfg, document_indexer=indexer)
    with TestClient(app) as client:
        emp_token = jwt.encode(
            {
                "sub": "alice",
                "roles": ["employee"],
                "aud": cfg.auth_audience,
                "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
            },
            cfg.dev_auth_signing_key.get_secret_value(),
            algorithm="HS256",
        )
        adm_token = jwt.encode(
            {
                "sub": "admin",
                "roles": ["admin"],
                "aud": cfg.auth_audience,
                "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
            },
            cfg.dev_auth_signing_key.get_secret_value(),
            algorithm="HS256",
        )

        # Two identical searches -> 1 miss, 1 hit
        for _ in range(2):
            res = client.post(
                "/api/v1/mcp/tools/search_documents",
                headers={"Authorization": f"Bearer {emp_token}", "X-Request-ID": "req-cache-1"},
                json={"parameters": {"query": "annual leave"}},
            )
            assert res.status_code == 200
            assert res.headers["X-Request-ID"] == "req-cache-1"
            assert res.headers["X-Correlation-ID"] == "req-cache-1"

        metrics_res = client.get(
            "/api/v1/admin/metrics",
            headers={"Authorization": f"Bearer {adm_token}"},
        )
        assert metrics_res.status_code == 200
        caches = metrics_res.json()["caches"]
        assert caches["documents"]["misses"] == 1
        assert caches["documents"]["hits"] == 1
        assert caches["documents"]["size"] == 1
