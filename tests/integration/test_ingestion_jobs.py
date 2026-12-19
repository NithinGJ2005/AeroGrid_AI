"""Integration tests for PostgreSQL-native IngestionJobQueue (FOR UPDATE SKIP LOCKED)."""

from __future__ import annotations

from sqlalchemy import text

from app.documents.ingestion import IngestionJobQueue


class _DummyCache:
    def __init__(self) -> None:
        self.bumps: list[str] = []

    def bump_epoch(self, name: str) -> str:
        self.bumps.append(name)
        return "1797690000000"


def test_ingestion_queue_idempotent_claim_retry_and_complete(pg_engine, pg_clean):
    with pg_engine.begin() as conn:
        conn.execute(text("DELETE FROM ingestion_jobs"))

    cache = _DummyCache()
    q = IngestionJobQueue(pg_engine, cache_coordinator=cache)

    job_id = q.enqueue("doc-1", "upsert", "/data/doc1.md", "sha-a", "acl-1")
    assert job_id is not None

    # Duplicate active job is deduplicated by partial unique index
    dup = q.enqueue("doc-1", "upsert", "/data/doc1.md", "sha-a", "acl-1")
    assert dup is None

    claimed = q.claim_next()
    assert claimed is not None
    assert claimed.job_id == job_id
    assert claimed.attempts == 1
    assert q.claim_next() is None

    # Requeue on transient error and reclaim
    q.fail(job_id, "transient IO error", requeue=True)
    reclaimed = q.claim_next()
    assert reclaimed is not None and reclaimed.attempts == 2

    # Complete bumps RAG cache epoch immediately after commit
    q.complete(job_id)
    assert cache.bumps == ["rag"]
    assert q.claim_next() is None
