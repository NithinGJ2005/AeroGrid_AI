"""Role-scoped UI summary router returning authorized counts and catalog metadata."""

from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends, Request
from sqlalchemy import text

from app.auth.service import Identity, resolve_clearance_level
from app.security import current_identity

router = APIRouter(prefix="/api/v1/ui", tags=["ui"])

_AUTHORIZED_DOC_SUMMARY_SQL = text(
    """
    SELECT
        COUNT(DISTINCT d.doc_id) AS doc_count,
        COUNT(dc.chunk_id) AS chunk_count
    FROM documents d
    LEFT JOIN document_chunks dc ON dc.doc_id = d.doc_id
    WHERE d.min_clearance_level <= :clearance_level
      AND (
          :is_admin = TRUE
          OR d.department_code IS NULL
          OR d.department_code = :department_code
          OR EXISTS (
              SELECT 1 FROM document_acls a
              WHERE a.doc_id = d.doc_id
                AND a.role_name = ANY(:roles)
          )
      )
    """
)


@router.get("/summary")
async def ui_summary(
    request: Request,
    identity: Identity = Depends(current_identity),
) -> dict[str, Any]:
    """Return real, ACL-scoped document/chunk counts, permitted MCP tools, and SQL templates."""
    roles = sorted(identity.roles)
    is_admin = "admin" in identity.roles
    clearance = resolve_clearance_level(identity.roles, identity.clearance_level)

    doc_count = 0
    chunk_count = 0
    db_pool = getattr(request.app.state, "db_pool", None)
    if db_pool is not None:
        with db_pool.sync_engine.connect() as conn:
            row = conn.execute(
                _AUTHORIZED_DOC_SUMMARY_SQL,
                {
                    "clearance_level": clearance,
                    "is_admin": is_admin,
                    "department_code": identity.department,
                    "roles": roles or ["__none__"],
                },
            ).mappings().first()
            if row is not None:
                doc_count = int(row["doc_count"] or 0)
                chunk_count = int(row["chunk_count"] or 0)

    mcp_registry = getattr(request.app.state, "mcp_registry", None)
    permitted_tools: list[str] = []
    if mcp_registry is not None and hasattr(mcp_registry, "list_tools"):
        for tool in mcp_registry.list_tools(identity=identity):
            name = getattr(tool, "name", None) or (tool.get("name") if isinstance(tool, dict) else None)
            if name:
                permitted_tools.append(str(name))

    db_service = getattr(request.app.state, "database_service", None)
    catalog_templates: list[str] = []
    if db_service is not None and hasattr(db_service, "_catalog"):
        for qid, spec in db_service._catalog.items():
            req_perm = getattr(spec, "required_permission", None)
            if not req_perm or req_perm in identity.permissions:
                catalog_templates.append(str(qid))

    return {
        "documents": {"authorized_count": doc_count, "authorized_chunks": chunk_count},
        "mcp_tools": sorted(permitted_tools),
        "sql_templates": sorted(catalog_templates),
        "clearance_level": clearance,
        "department_code": identity.department,
        "roles": roles,
    }
