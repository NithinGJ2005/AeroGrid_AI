"""Admin router for connector management, job queue inspection, and instant document takedown."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.auth.service import Identity
from app.documents.ingestion import IngestionJobQueue
from app.security import require_permission

router = APIRouter(prefix="/api/v1/admin", tags=["ingestion"])

ALLOWED_CONNECTOR_TYPES = (
    "local_fs",
    "s3",
    "git",
    "google_drive",
    "sharepoint",
    "confluence",
    "notion",
    "slack",
    "teams",
    "jira",
    "linear",
    "github_issues",
)


class ConnectorCreateRequest(BaseModel):
    name: str = Field(min_length=2, max_length=100)
    connector_type: str = Field(min_length=2, max_length=32)
    authority_tier: int = Field(default=2, ge=1, le=4)
    poll_interval_sec: int = Field(default=300, ge=30, le=86400)
    config_json: dict[str, Any] = Field(default_factory=dict)
    default_acl_json: dict[str, Any] = Field(default_factory=dict)
    secret_ref: str = Field(default="", max_length=200)


@router.get("/connectors")
async def list_connectors(
    request: Request,
    identity: Identity = Depends(require_permission("admin:diagnostics")),
) -> dict[str, Any]:
    db_pool = getattr(request.app.state, "db_pool", None)
    if db_pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")
    with db_pool.sync_engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT id::text, name, connector_type, enabled, authority_tier,
                       poll_interval_sec, secret_ref, created_by, updated_at
                FROM connector_configs
                ORDER BY name ASC
                """
            )
        ).mappings().all()
    return {"connectors": [dict(r) for r in rows]}


@router.post("/connectors", status_code=status.HTTP_201_CREATED)
async def create_connector(
    body: ConnectorCreateRequest,
    request: Request,
    identity: Identity = Depends(require_permission("admin:diagnostics")),
) -> dict[str, Any]:
    if body.connector_type not in ALLOWED_CONNECTOR_TYPES:
        raise HTTPException(status_code=status.HTTP_422_UNPROCESSABLE_ENTITY, detail="Unsupported connector_type")
    if not body.default_acl_json.get("roles") and not body.default_acl_json.get("external_groups"):
        raise HTTPException(
            status_code=status.HTTP_422_UNPROCESSABLE_ENTITY,
            detail="default_acl_json must declare roles or external_groups (fail-closed)",
        )
    db_pool = getattr(request.app.state, "db_pool", None)
    if db_pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")
    import json

    with db_pool.sync_engine.begin() as conn:
        row = conn.execute(
            text(
                """
                INSERT INTO connector_configs (
                    name, connector_type, authority_tier, poll_interval_sec,
                    config_json, default_acl_json, secret_ref, created_by
                )
                VALUES (
                    :name, :ctype, :tier, :interval,
                    CAST(:cfg AS jsonb), CAST(:acl AS jsonb), :sref, :actor
                )
                RETURNING id::text, name, connector_type, enabled, authority_tier
                """
            ),
            {
                "name": body.name.strip(),
                "ctype": body.connector_type,
                "tier": body.authority_tier,
                "interval": body.poll_interval_sec,
                "cfg": json.dumps(body.config_json),
                "acl": json.dumps(body.default_acl_json),
                "sref": body.secret_ref.strip(),
                "actor": identity.subject,
            },
        ).mappings().first()
    return {"connector": dict(row) if row else None}


@router.get("/ingestion-jobs")
async def list_ingestion_jobs(
    request: Request,
    limit: int = 50,
    identity: Identity = Depends(require_permission("admin:diagnostics")),
) -> dict[str, Any]:
    bounded = max(1, min(limit, 200))
    db_pool = getattr(request.app.state, "db_pool", None)
    if db_pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")
    with db_pool.sync_engine.connect() as conn:
        rows = conn.execute(
            text(
                """
                SELECT job_id, doc_id, operation, status, priority, attempts,
                       max_attempts, worker_id, lease_expires_at, error, updated_at
                FROM ingestion_jobs
                ORDER BY updated_at DESC, job_id DESC
                LIMIT :limit
                """
            ),
            {"limit": bounded},
        ).mappings().all()
    return {"jobs": [dict(r) for r in rows]}


@router.delete("/documents/{doc_id}")
async def takedown_document(
    doc_id: str,
    request: Request,
    identity: Identity = Depends(require_permission("admin:diagnostics")),
) -> dict[str, Any]:
    """Immediate soft-delete + RAG epoch bump + queued priority delete cleanup."""
    db_pool = getattr(request.app.state, "db_pool", None)
    if db_pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")
    with db_pool.sync_engine.begin() as conn:
        conn.execute(
            text("UPDATE documents SET deleted_at = NOW() WHERE doc_id = :doc_id"),
            {"doc_id": doc_id},
        )
    coord = getattr(request.app.state, "cache_coordinator", None)
    if coord is not None and hasattr(coord, "bump_epoch"):
        coord.bump_epoch("rag")
    queue = IngestionJobQueue(db_pool.sync_engine, cache_coordinator=coord)
    job_id = queue.enqueue(doc_id=doc_id, operation="delete")
    return {"status": "taken_down", "doc_id": doc_id, "cleanup_job_id": job_id}
