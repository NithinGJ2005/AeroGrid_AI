"""Real unmocked integration tests for sqlite-vec + FTS5 hybrid RAG and DB->RAG multi-hop."""

from __future__ import annotations

import json
import math
import sqlite3
from pathlib import Path

import numpy as np
import pytest

from app.audit import InMemoryAuditSink
from app.auth.service import Identity
from app.db.catalog import ENTERPRISE_QUERY_CATALOG
from app.db.service import DatabaseQueryService, create_read_only_engine
from app.documents.hybrid import (
    EMBEDDING_DIM,
    HybridDocumentStore,
    LocalOnnxEmbedder,
    reciprocal_rank_fusion,
)
from scripts.seed_enterprise_db import seed_database


class DeterministicHashEmbedder:
    """Offline zero-download 384-dim unit embedder for deterministic unit/CI tests."""

    dimension = EMBEDDING_DIM

    def _embed(self, text: str) -> bytes:
        vec = np.zeros(self.dimension, dtype=np.float32)
        for token in text.lower().replace("-", " ").split():
            h = sum(ord(ch) * (idx + 1) for idx, ch in enumerate(token))
            vec[h % self.dimension] += 1.0
        norm = float(np.linalg.norm(vec))
        if norm > 0.0:
            vec /= norm
        return vec.tobytes()

    def embed_documents(self, texts):
        return [self._embed(t) for t in texts]

    def embed_query(self, query: str) -> bytes:
        return self._embed(query)


def test_rrf_fuses_both_legs_and_breaks_ties_deterministically() -> None:
    fused = reciprocal_rank_fusion([10, 20, 30], [20, 40, 10], k=60)
    assert [cid for cid, _ in fused[:2]] == [10, 20] or {cid for cid, _ in fused[:2]} == {10, 20}
    assert math.isclose(dict(fused)[10], (1 / 61) + (1 / 63), rel_tol=1e-6)
    assert math.isclose(dict(fused)[20], (1 / 62) + (1 / 61), rel_tol=1e-6)


def test_hybrid_store_acl_prefiltering_and_fail_closed(tmp_path: Path) -> None:
    corpus = tmp_path / "corpus"
    emp_dir = corpus / "01_general_employee"
    sec_dir = corpus / "05_security_admin"
    emp_dir.mkdir(parents=True)
    sec_dir.mkdir(parents=True)

    (emp_dir / "_acl_policy.json").write_text(json.dumps({"allowed_roles": ["employee", "admin"]}), encoding="utf-8")
    (sec_dir / "_acl_policy.json").write_text(json.dumps({"allowed_roles": ["admin"]}), encoding="utf-8")

    (emp_dir / "onboarding.md").write_text("# Onboarding\n\nWelcome guide for new employees and laptop setup.", encoding="utf-8")
    for i in range(15):
        (sec_dir / f"secret_{i}.md").write_text(
            f"# Incident Runbook {i}\n\nRotate cluster certificates and isolate privileged pods immediately.",
            encoding="utf-8",
        )
    # Document with no ACL anywhere must be skipped (fail closed)
    (corpus / "untagged.md").write_text("# Untagged\n\nShould never be indexed without ACL.", encoding="utf-8")

    db_path = tmp_path / "hybrid.sqlite3"
    store = HybridDocumentStore(db_path, embedder=DeterministicHashEmbedder())
    report = store.index_corpus(corpus)
    assert report["indexed_documents"] == 16
    assert report["skipped_documents"] == 1

    emp = Identity("alice.employee", frozenset({"employee"}), frozenset({"documents:search"}))
    adm = Identity("admin.root", frozenset({"admin"}), frozenset({"documents:search"}))
    no_perm = Identity("admin.root", frozenset({"admin"}), frozenset())

    # Employee never receives any restricted security document in hybrid, bm25, or dense modes
    for mode in ("hybrid", "bm25", "dense"):
        emp_hits = store.search("rotate cluster certificates isolate pods", emp, top_k=5, mode=mode)
        assert all(h.rel_path.startswith("01_general_employee/") for h in emp_hits)

    # Admin receives the restricted security documents
    adm_hits = store.search("rotate cluster certificates isolate pods", adm, top_k=5, mode="hybrid")
    assert len(adm_hits) >= 1
    assert all(h.rel_path.startswith("05_security_admin/") for h in adm_hits)

    # Missing documents:search permission returns empty list (fail closed)
    assert store.search("onboarding", no_perm) == []

    # Incremental reindex reuses all 16 unchanged documents
    report2 = store.index_corpus(corpus)
    assert report2["reused_documents"] == 16
    assert report2["indexed_documents"] == 0
    store.close()


def test_real_bge_onnx_db_to_rag_multihop(tmp_path: Path) -> None:
    model_dir = Path("models/bge-small-en-v1.5")
    corpus_dir = Path("data/corpus_bundle")
    if not model_dir.is_dir() or not corpus_dir.is_dir():
        pytest.skip("Offline BGE model or staged corpus not present")

    # 1. Seed real 1,233-row enterprise DB
    db_file = tmp_path / "enterprise.sqlite3"
    seed_database(db_file, seed=42)
    db_svc = DatabaseQueryService(
        create_read_only_engine(f"sqlite:///{db_file.as_posix()}"),
        ENTERPRISE_QUERY_CATALOG,
        InMemoryAuditSink(),
        max_result_rows=50,
        timeout_seconds=5,
    )
    bob = Identity("bob.engineer", frozenset({"engineer"}), frozenset({"database:read", "engineering:read", "documents:search"}), department="ENG")
    alice = Identity("alice.employee", frozenset({"employee"}), frozenset({"database:read", "documents:search"}), department="OPS")

    svcs = db_svc.execute("engineering.service_catalog", {"tier": "tier0", "environment": "prod"}, bob, "req-db")
    assert svcs.rows
    runbook_doc_id = svcs.rows[0]["runbook_doc_id"]  # e.g. runbooks/svc-core-01.md
    slug = svcs.rows[0]["service_slug"]

    # 2. Index real runbooks + general employee docs using real BGE-small ONNX
    embedder = LocalOnnxEmbedder(model_dir)
    store = HybridDocumentStore(tmp_path / "hybrid_real.sqlite3", embedder=embedder)
    rb_report = store.index_corpus(corpus_dir / "02_engineering" / "runbooks", prune_missing=False)
    emp_report = store.index_corpus(corpus_dir / "01_general_employee", max_files=10, prune_missing=False)
    assert rb_report["indexed_documents"] == 45
    assert emp_report["indexed_documents"] >= 1

    hits = store.search(f"{slug} incident triage rollback", bob, top_k=5, mode="hybrid")
    assert any(slug in h.rel_path or runbook_doc_id in h.rel_path for h in hits)

    # Employee cannot retrieve engineering runbooks
    emp_hits = store.search(f"{slug} incident triage rollback", alice, top_k=5, mode="hybrid")
    assert all(not h.rel_path.startswith("svc-core-") for h in emp_hits)
    store.close()
