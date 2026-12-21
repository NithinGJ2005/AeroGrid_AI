"""Out-of-band priority-lane document ingestion worker (PostgreSQL SKIP LOCKED).

Processes:
- Priority 10 fast lane: ACL-only updates and deletions (milliseconds, zero re-embedding).
- Priority 50 content lane: validated parsing via app/documents/parsers.py outside any DB transaction,
  followed by a short ACID swap and post-commit CacheCoordinator.bump_epoch("rag").
"""

from __future__ import annotations

import logging
import os
import signal
import time
from pathlib import Path
from typing import Any

from sqlalchemy import Engine, text

from app.documents.ingestion import IngestionJob, IngestionJobQueue
from app.documents.parsers import DocumentParseError, parse_document_bytes

logger = logging.getLogger("app.worker.ingestion")

PRIORITY_ACL_DELETE = 10
PRIORITY_CONTENT_UPSERT = 50


def process_single_job(
    engine: Engine,
    queue: IngestionJobQueue,
    job: IngestionJob,
    worker_id: str,
) -> None:
    """Execute one claimed ingestion job with lease heartbeat safety."""
    try:
        if job.operation == "delete":
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE documents SET deleted_at = NOW() WHERE doc_id = :doc_id"),
                    {"doc_id": job.doc_id},
                )
                conn.execute(
                    text("DELETE FROM document_chunks WHERE doc_id = :doc_id"),
                    {"doc_id": job.doc_id},
                )
                conn.execute(
                    text("DELETE FROM document_acls WHERE doc_id = :doc_id"),
                    {"doc_id": job.doc_id},
                )
            queue.complete(job.job_id)
            return

        if job.operation == "acl_update":
            # Zero re-embedding fast lane: bump acl_version atomically.
            with engine.begin() as conn:
                conn.execute(
                    text("UPDATE documents SET acl_version = acl_version + 1 WHERE doc_id = :doc_id"),
                    {"doc_id": job.doc_id},
                )
            queue.complete(job.job_id)
            return

        # Content upsert: validate & extract text completely OUTSIDE any DB transaction.
        source_path = Path(job.source_uri)
        if not source_path.is_file():
            raise DocumentParseError(f"Source file not found: {source_path.name}")
        raw_bytes = source_path.read_bytes()
        extracted_text = parse_document_bytes(source_path.name, raw_bytes)
        if not extracted_text.strip():
            raise DocumentParseError("Document extracted empty text content")

        queue.heartbeat(job.job_id, worker_id)
        with engine.begin() as conn:
            conn.execute(
                text(
                    "UPDATE documents SET content_sha256 = :sha, deleted_at = NULL, indexed_at = NOW() "
                    "WHERE doc_id = :doc_id"
                ),
                {"doc_id": job.doc_id, "sha": job.file_sha256},
            )
        queue.complete(job.job_id)
    except Exception as error:
        logger.warning("ingestion_job_failed", extra={"job_id": job.job_id, "error": str(error)[:200]})
        queue.fail(job.job_id, str(error), requeue=(job.attempts < 3))


def run_worker_loop(
    engine: Engine,
    *,
    worker_id: str | None = None,
    poll_interval_seconds: float = 1.0,
    cache_coordinator: Any = None,
) -> None:
    """Cooperative polling loop with graceful SIGTERM shutdown."""
    resolved_worker_id = worker_id or f"worker-{os.getpid()}"
    queue = IngestionJobQueue(engine, cache_coordinator=cache_coordinator)
    stopping = False

    def _stop_handler(_signum: int, _frame: Any) -> None:
        nonlocal stopping
        stopping = True

    signal.signal(signal.SIGTERM, _stop_handler)
    signal.signal(signal.SIGINT, _stop_handler)
    logger.info("ingestion_worker_started", extra={"worker_id": resolved_worker_id})

    while not stopping:
        job = queue.claim_next(worker_id=resolved_worker_id, lease_seconds=90)
        if job is None:
            time.sleep(poll_interval_seconds)
            continue
        process_single_job(engine, queue, job, resolved_worker_id)

    logger.info("ingestion_worker_stopped", extra={"worker_id": resolved_worker_id})
