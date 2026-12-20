"""PostgreSQL-native incremental document ingestion queue (FOR UPDATE SKIP LOCKED + leases).

Eliminates external message brokers (Celery/RabbitMQ/Redis Streams) by keeping job
coordination inside PostgreSQL with transactional consistency, idempotency,
crash-safe lease reclamation, and retry tracking.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from sqlalchemy import Engine, text

VALID_OPERATIONS = frozenset({"upsert", "acl_update", "delete"})


@dataclass(frozen=True)
class IngestionJob:
    job_id: int
    doc_id: str
    operation: str
    source_uri: str
    file_sha256: str
    acl_sha256: str
    attempts: int
    worker_id: str | None = None


class IngestionJobQueue:
    """Idempotent PostgreSQL job queue consumed with SELECT ... FOR UPDATE SKIP LOCKED."""

    def __init__(self, engine: Engine, cache_coordinator: Any = None) -> None:
        self._engine = engine
        self._cache = cache_coordinator

    def enqueue(
        self,
        doc_id: str,
        operation: str,
        source_uri: str = "",
        file_sha256: str = "",
        acl_sha256: str = "",
    ) -> int | None:
        """Enqueue a job idempotently; returns job_id or None if an identical active job exists."""
        if operation not in VALID_OPERATIONS:
            raise ValueError(f"Unsupported ingestion operation: {operation}")
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    INSERT INTO ingestion_jobs (doc_id, operation, source_uri, file_sha256, acl_sha256)
                    VALUES (:doc_id, :op, :uri, :fsha, :asha)
                    ON CONFLICT DO NOTHING
                    RETURNING job_id
                    """
                ),
                {
                    "doc_id": doc_id,
                    "op": operation,
                    "uri": source_uri,
                    "fsha": file_sha256,
                    "asha": acl_sha256,
                },
            ).fetchone()
            return int(row[0]) if row is not None else None

    def claim_next(self, worker_id: str = "worker-default", lease_seconds: int = 120) -> IngestionJob | None:
        """Atomically claim the oldest queued job or reclaim an expired running lease."""
        bounded_lease = max(10, min(int(lease_seconds), 3600))
        with self._engine.begin() as conn:
            row = conn.execute(
                text(
                    """
                    WITH next_job AS (
                        SELECT job_id
                        FROM ingestion_jobs
                        WHERE (
                            status = 'queued'
                            OR (
                                status = 'running'
                                AND lease_expires_at IS NOT NULL
                                AND lease_expires_at < NOW()
                                AND attempts < max_attempts
                            )
                        )
                        ORDER BY created_at ASC, job_id ASC
                        FOR UPDATE SKIP LOCKED
                        LIMIT 1
                    )
                    UPDATE ingestion_jobs j
                    SET status = 'running',
                        worker_id = :worker_id,
                        lease_expires_at = NOW() + make_interval(secs => :lease_secs),
                        attempts = j.attempts + 1,
                        updated_at = NOW()
                    FROM next_job
                    WHERE j.job_id = next_job.job_id
                    RETURNING j.job_id, j.doc_id, j.operation, j.source_uri,
                              j.file_sha256, j.acl_sha256, j.attempts, j.worker_id
                    """
                ),
                {"worker_id": worker_id, "lease_secs": bounded_lease},
            ).mappings().first()
            if row is None:
                return None
            return IngestionJob(
                job_id=int(row["job_id"]),
                doc_id=str(row["doc_id"]),
                operation=str(row["operation"]),
                source_uri=str(row["source_uri"]),
                file_sha256=str(row["file_sha256"]),
                acl_sha256=str(row["acl_sha256"]),
                attempts=int(row["attempts"]),
                worker_id=str(row["worker_id"]) if row.get("worker_id") else None,
            )

    def heartbeat(self, job_id: int, worker_id: str, lease_seconds: int = 120) -> bool:
        """Extend the lease for an actively running job owned by worker_id."""
        bounded_lease = max(10, min(int(lease_seconds), 3600))
        with self._engine.begin() as conn:
            result = conn.execute(
                text(
                    """
                    UPDATE ingestion_jobs
                    SET lease_expires_at = NOW() + make_interval(secs => :lease_secs),
                        updated_at = NOW()
                    WHERE job_id = :id
                      AND status = 'running'
                      AND worker_id = :worker_id
                    """
                ),
                {"id": job_id, "worker_id": worker_id, "lease_secs": bounded_lease},
            )
            return result.rowcount == 1

    def complete(self, job_id: int) -> None:
        """Mark job completed, clear lease fields, and bump RAG cache epoch post-commit."""
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE ingestion_jobs
                    SET status = 'completed',
                        error = NULL,
                        worker_id = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE job_id = :id
                    """
                ),
                {"id": job_id},
            )
        if self._cache is not None and hasattr(self._cache, "bump_epoch"):
            self._cache.bump_epoch("rag")

    def fail(self, job_id: int, error_message: str, requeue: bool = False) -> None:
        """Record failure, clear lease fields, and optionally requeue for retry."""
        next_status = "queued" if requeue else "failed"
        with self._engine.begin() as conn:
            conn.execute(
                text(
                    """
                    UPDATE ingestion_jobs
                    SET status = :status,
                        error = :err,
                        worker_id = NULL,
                        lease_expires_at = NULL,
                        updated_at = NOW()
                    WHERE job_id = :id
                    """
                ),
                {"id": job_id, "status": next_status, "err": error_message[:1000]},
            )
