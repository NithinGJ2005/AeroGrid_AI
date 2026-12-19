"""Real unmocked integration tests for PostgreSQL pgvector (HNSW) + tsvector (GIN) hybrid RAG."""

from __future__ import annotations

import json
import math
from pathlib import Path

import pytest
from sqlalchemy import Engine

from app.audit import InMemoryAuditSink
from app.auth.service import Identity
from app.db.catalog import ENTERPRISE_QUERY_CATALOG
from app.db.service import DatabaseQueryService, create_read_only_engine
from app.documents.hybrid import (
    HybridDocumentStore,
    LocalOnnxEmbedder,
    reciprocal_rank_fusion,
)
from conftest import DeterministicHashEmbedder
from scripts.seed_enterprise_db import seed_enterprise_database


def test_rrf_fuses_both_legs_and_breaks_ties_deterministically() -> None:
    fused = reciprocal_rank_fusion([10, 20, 30], [20, 40, 10], k=60)
    assert {cid for cid, _ in fused[:2]} == {10, 20}
    assert math.isclose(dict(fused)[10], (1 / 61) + (1 / 63), rel_tol=1e-6)
    assert math.isclose(dict(fused)[20], (1 / 62) + (1 / 61), rel_tol=1e-6)


def test_hybrid_store_acl_department_clearance_and_fail_closed(tmp_path: Path, pg_clean: Engine) -> None:
    corpus = tmp_path / "corpus"
    emp_dir = corpus / "01_general_employee"
    hr_dir = corpus / "03_hr_people"
    sec_dir = corpus / "05_security_admin"
    emp_dir.mkdir(parents=True)
    hr_dir.mkdir(parents=True)
    sec_dir.mkdir(parents=True)

    (emp_dir / "_acl_policy.json").write_text(
        json.dumps({"allowed_roles": ["employee", "hr", "admin"], "min_clearance_level": 1}), encoding="utf-8"
    )
    (hr_dir / "_acl_policy.json").write_text(
        json.dumps({"allowed_roles": ["hr", "admin"], "department_code": "HR", "min_clearance_level": 2}),
        encoding="utf-8",
    )
    (sec_dir / "_acl_policy.json").write_text(
        json.dumps({"allowed_roles": ["admin"], "min_clearance_level": 4}), encoding="utf-8"
    )

    (emp_dir / "onboarding.md").write_text("# Onboarding\n\nWelcome guide for new employees and laptop setup.", encoding="utf-8")
    (hr_dir / "hr_bonus.md").write_text("# HR Bonus Policy\n\nAnnual compensation review guidelines.", encoding="utf-8")
    for i in range(15):
        (sec_dir / f"secret_{i}.md").write_text(
            f"# Incident Runbook {i}\n\nRotate cluster certificates and isolate privileged pods immediately.",
            encoding="utf-8",
        )
    (corpus / "untagged.md").write_text("# Untagged\n\nShould never be indexed without ACL.", encoding="utf-8")

    store = HybridDocumentStore(engine=pg_clean, embedder=DeterministicHashEmbedder())
    report = store.index_corpus(corpus)
    assert report["indexed_documents"] == 17
    assert report["skipped_documents"] == 1

    emp = Identity("alice.employee", frozenset({"employee"}), frozenset({"documents:search"}), department="OPS", clearance_level=1)
    hr_wrong_dept = Identity("hr.temp", frozenset({"hr"}), frozenset({"documents:search"}), department="OPS", clearance_level=2)
    hr_ok = Identity("carol.hr", frozenset({"hr"}), frozenset({"documents:search"}), department="HR", clearance_level=2)
    adm = Identity("admin.root", frozenset({"admin"}), frozenset({"documents:search"}), department="SEC", clearance_level=4)
    no_perm = Identity("admin.root", frozenset({"admin"}), frozenset(), department="SEC", clearance_level=4)

    for mode in ("hybrid", "fts", "dense"):
        emp_hits = store.search("rotate cluster certificates isolate pods", emp, top_k=5, mode=mode)
        assert all(h.rel_path.startswith("01_general_employee/") for h in emp_hits)

    # Department boundary blocks wrong-department HR user even with matching role & clearance
    wrong_dept_hits = store.search("annual compensation review", hr_wrong_dept, top_k=5, mode="hybrid")
    assert all(not h.rel_path.startswith("03_hr_people/") for h in wrong_dept_hits)
    assert any("hr_bonus.md" in h.rel_path for h in store.search("annual compensation review", hr_ok, top_k=5, mode="hybrid"))

    adm_hits = store.search("rotate cluster certificates isolate pods", adm, top_k=5, mode="hybrid")
    assert len(adm_hits) >= 1
    assert all(h.rel_path.startswith("05_security_admin/") for h in adm_hits)
    assert store.search("onboarding", no_perm) == []

    report2 = store.index_corpus(corpus)
    assert report2["reused_documents"] == 17
    assert report2["indexed_documents"] == 0


def test_real_bge_onnx_db_to_rag_multihop(pg_url: str, pg_clean: Engine) -> None:
    model_dir = Path("models/bge-small-en-v1.5")
    corpus_dir = Path("data/corpus_bundle")
    if not model_dir.is_dir() or not corpus_dir.is_dir():
        pytest.skip("Offline BGE model or staged corpus not present")

    seed_enterprise_database(pg_clean, seed=42)
    ro_engine = create_read_only_engine(pg_url, pool_size=2, max_overflow=2)
    try:
        db_svc = DatabaseQueryService(
            ro_engine,
            ENTERPRISE_QUERY_CATALOG,
            InMemoryAuditSink(),
            max_result_rows=50,
            timeout_seconds=5,
        )
        bob = Identity("bob.engineer", frozenset({"engineer"}), frozenset({"database:read", "engineering:read", "documents:search"}), department="ENG", clearance_level=2)
        alice = Identity("alice.employee", frozenset({"employee"}), frozenset({"database:read", "documents:search"}), department="OPS", clearance_level=1)

        svcs = db_svc.execute("engineering.service_catalog", {"tier": "tier0", "environment": "prod"}, bob, "req-db")
        assert svcs.rows
        runbook_doc_id = svcs.rows[0]["runbook_doc_id"]
        slug = svcs.rows[0]["service_slug"]

        embedder = LocalOnnxEmbedder(model_dir)
        store = HybridDocumentStore(engine=pg_clean, embedder=embedder)
        rb_report = store.index_corpus(corpus_dir / "02_engineering" / "runbooks", prune_missing=False)
        emp_report = store.index_corpus(corpus_dir / "01_general_employee", max_files=10, prune_missing=False)
        assert rb_report["indexed_documents"] == 45
        assert emp_report["indexed_documents"] >= 1

        hits = store.search(f"{slug} incident triage rollback", bob, top_k=5, mode="hybrid")
        assert any(slug in h.rel_path or runbook_doc_id in h.rel_path for h in hits)

        emp_hits = store.search(f"{slug} incident triage rollback", alice, top_k=5, mode="hybrid")
        assert all(not h.rel_path.startswith("svc-core-") for h in emp_hits)
    finally:
        ro_engine.dispose()
