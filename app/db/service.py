"""SQLAlchemy execution of reviewed, parameterized PostgreSQL catalog queries with identity binding."""

from __future__ import annotations

import json
import re
from dataclasses import dataclass
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Engine, text
from sqlalchemy.ext.asyncio import AsyncEngine

from app.audit import AuditSink, new_event
from app.auth.service import Identity
from app.cache import BoundedTTLCache, CacheCoordinator
from app.metrics import record_cache_outcome
from app.db.catalog import QueryDefinition
from app.db.pool import create_postgres_async_engine, create_postgres_sync_engine

RESERVED_PARAMETER_PREFIXES: tuple[str, ...] = ("ctx_", "_ctx_", "sys_", "internal_")
_FORBIDDEN_SQL_RE = re.compile(
    r"(;|--|/\*|\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|GRANT|REVOKE|COPY|TRUNCATE)\b)",
    re.IGNORECASE,
)


class DatabaseQueryError(Exception):
    pass


class UnknownQueryError(DatabaseQueryError):
    pass


class QueryInputError(DatabaseQueryError):
    pass


class DatabasePermissionError(DatabaseQueryError):
    pass


class ParameterSmugglingError(DatabasePermissionError):
    """Raised when an untrusted caller attempts to pass reserved :ctx_* identity parameters."""


@dataclass(frozen=True)
class QueryResult:
    query_id: str
    columns: list[str]
    rows: list[dict[str, Any]]
    truncated: bool


def validate_catalog_static_safety(catalog: dict[str, QueryDefinition]) -> None:
    """Startup gate verifying every catalog query is a single read-only SELECT statement."""
    for name, definition in catalog.items():
        stripped = definition.statement.strip()
        if not stripped.lower().startswith("select"):
            raise ValueError(f"Catalog query {name!r} must start with SELECT")
        if _FORBIDDEN_SQL_RE.search(stripped):
            raise ValueError(f"Catalog query {name!r} contains forbidden SQL token or comment")


def create_read_only_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
) -> Engine:
    """Create a pooled PostgreSQL read-only SQLAlchemy Engine (default_transaction_read_only=on)."""
    return create_postgres_sync_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        read_only=True,
    )


def create_read_only_async_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
) -> AsyncEngine:
    """Create a pooled PostgreSQL read-only AsyncEngine (default_transaction_read_only=on)."""
    return create_postgres_async_engine(
        database_url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        read_only=True,
    )


def _resolve_context_parameters(
    definition: QueryDefinition,
    identity: Identity,
) -> dict[str, Any]:
    if not definition.context_parameters:
        return {}
    context_map: dict[str, Any] = {
        "ctx_sub": identity.subject,
        "ctx_department": identity.department,
        "ctx_roles": ",".join(sorted(identity.roles)),
    }
    resolved: dict[str, Any] = {}
    for ctx_key in definition.context_parameters:
        value = context_map.get(ctx_key)
        if not value:
            raise DatabasePermissionError(f"Missing verified identity claim for {ctx_key}")
        resolved[ctx_key] = value
    return resolved


class DatabaseQueryService:
    """Executes reviewed read-only catalog queries against PostgreSQL with strict parameter & RLS context binding."""

    def __init__(
        self,
        engine: Engine,
        catalog: dict[str, QueryDefinition],
        audit_sink: AuditSink,
        max_result_rows: int,
        timeout_seconds: int,
        cache_ttl_seconds: float = 15.0,
        cache_max_size: int = 128,
        async_engine: AsyncEngine | None = None,
        cache_coordinator: CacheCoordinator | None = None,
    ) -> None:
        validate_catalog_static_safety(catalog)
        self._engine = engine
        self._async_engine = async_engine
        self._catalog = catalog
        self._audit_sink = audit_sink
        self._max_result_rows = max_result_rows
        self._timeout_seconds = timeout_seconds
        self._cache_coordinator = cache_coordinator
        self._cache: BoundedTTLCache[tuple[str, str, str], QueryResult] = BoundedTTLCache(
            max_size=cache_max_size,
            ttl_seconds=cache_ttl_seconds,
        )

    def _prepare(
        self,
        query_id: str,
        raw_parameters: dict[str, Any],
        identity: Identity,
        request_id: str,
    ) -> tuple[QueryDefinition, dict[str, Any], dict[str, Any], tuple[str, str, str]]:
        definition = self._catalog.get(query_id)
        if definition is None:
            self._audit_sink.record(new_event("database_query", "denied", request_id, identity.subject, query_id))
            raise UnknownQueryError("The requested query is not approved")
        if definition.required_permission not in identity.permissions:
            self._audit_sink.record(new_event("database_query", "denied", request_id, identity.subject, query_id))
            raise DatabasePermissionError("Database access is not permitted")
        if not isinstance(raw_parameters, dict):
            self._audit_sink.record(new_event("database_query", "denied", request_id, identity.subject, query_id))
            raise QueryInputError("Query parameters must be an object")

        # 1. Block reserved-prefix parameter smuggling before schema validation.
        for key in raw_parameters:
            normalized_key = str(key).strip().lower()
            if normalized_key.startswith(RESERVED_PARAMETER_PREFIXES):
                self._audit_sink.record(
                    new_event("db_param_smuggling_blocked", "denied", request_id, identity.subject, query_id)
                )
                raise ParameterSmugglingError("Reserved identity context parameters are not accepted from callers")

        # 2. Validate user/LLM-supplied parameters strictly against Pydantic model.
        try:
            user_parameters = definition.parameter_model.model_validate(raw_parameters).model_dump()
        except ValidationError as error:
            self._audit_sink.record(new_event("database_query", "denied", request_id, identity.subject, query_id))
            raise QueryInputError("Query parameters are invalid") from error

        # 3. Inject server-verified identity context parameters (fail closed on missing claim).
        try:
            context_parameters = _resolve_context_parameters(definition, identity)
        except DatabasePermissionError:
            self._audit_sink.record(new_event("database_query", "denied", request_id, identity.subject, query_id))
            raise

        cache_key = (
            query_id,
            json.dumps(user_parameters, sort_keys=True, default=str),
            json.dumps(context_parameters, sort_keys=True, default=str),
        )
        return definition, user_parameters, context_parameters, cache_key

    def _rls_params(self, identity: Identity) -> dict[str, str]:
        return {
            "rls_sub": identity.subject,
            "rls_dept": identity.department or "",
            "rls_roles": ",".join(sorted(identity.roles)),
        }

    def _can_cache(self, definition: QueryDefinition) -> bool:
        return bool(definition.cacheable and not definition.identifier.startswith("my."))

    def _get_cached_result(
        self,
        definition: QueryDefinition,
        user_parameters: dict[str, Any],
        identity: Identity,
        cache_key: tuple[str, str, str],
    ) -> QueryResult | None:
        if not self._can_cache(definition):
            return None
        if self._cache_coordinator is not None:
            payload = self._cache_coordinator.get_sql_results(
                query_id=definition.identifier,
                roles=identity.roles,
                clearance_level=identity.clearance_level or 1,
                department_code=identity.department,
                is_admin=("admin" in identity.roles),
                params=user_parameters,
            )
            if payload is not None:
                record_cache_outcome("sql", "hit")
                return QueryResult(**payload)
            record_cache_outcome("sql", "miss")
            return None
        hit = self._cache.get(cache_key)
        record_cache_outcome("sql", "hit" if hit is not None else "miss")
        return hit

    def _store_cached_result(
        self,
        definition: QueryDefinition,
        user_parameters: dict[str, Any],
        identity: Identity,
        cache_key: tuple[str, str, str],
        query_result: QueryResult,
    ) -> None:
        if not self._can_cache(definition):
            return
        if self._cache_coordinator is not None:
            self._cache_coordinator.set_sql_results(
                query_id=definition.identifier,
                roles=identity.roles,
                clearance_level=identity.clearance_level or 1,
                department_code=identity.department,
                is_admin=("admin" in identity.roles),
                params=user_parameters,
                payload={
                    "query_id": query_result.query_id,
                    "columns": query_result.columns,
                    "rows": query_result.rows,
                    "truncated": query_result.truncated,
                },
            )
            return
        self._cache.set(cache_key, query_result)

    def execute(self, query_id: str, raw_parameters: dict[str, Any], identity: Identity, request_id: str) -> QueryResult:
        definition, user_parameters, context_parameters, cache_key = self._prepare(
            query_id, raw_parameters, identity, request_id
        )
        cached = self._get_cached_result(definition, user_parameters, identity, cache_key)
        if cached is not None:
            self._audit_sink.record(new_event("database_query", "allowed", request_id, identity.subject, query_id))
            return cached

        bound_parameters = {**user_parameters, **context_parameters}
        timeout_ms = max(1000, int(self._timeout_seconds) * 1000)
        try:
            with self._engine.begin() as connection:
                connection.execute(text("SET TRANSACTION READ ONLY"))
                connection.execute(
                    text("SELECT set_config('statement_timeout', :timeout_ms, true)"),
                    {"timeout_ms": str(timeout_ms)},
                )
                connection.execute(
                    text(
                        "SELECT set_config('app.ctx_sub', :rls_sub, true), "
                        "set_config('app.ctx_department', :rls_dept, true), "
                        "set_config('app.ctx_roles', :rls_roles, true)"
                    ),
                    self._rls_params(identity),
                )
                result = connection.execute(text(definition.statement), bound_parameters)
                mappings = result.mappings().fetchmany(self._max_result_rows + 1)
        except Exception as error:
            self._audit_sink.record(new_event("database_query", "failed", request_id, identity.subject, query_id))
            raise DatabaseQueryError("Approved query execution failed") from error

        truncated = len(mappings) > self._max_result_rows
        rows = [dict(row) for row in mappings[: self._max_result_rows]]
        columns = list(rows[0].keys()) if rows else list(result.keys())
        query_result = QueryResult(query_id=query_id, columns=columns, rows=rows, truncated=truncated)
        self._store_cached_result(definition, user_parameters, identity, cache_key, query_result)
        self._audit_sink.record(new_event("database_query", "allowed", request_id, identity.subject, query_id))
        return query_result

    async def execute_async(
        self,
        query_id: str,
        raw_parameters: dict[str, Any],
        identity: Identity,
        request_id: str,
    ) -> QueryResult:
        if self._async_engine is None:
            import asyncio

            return await asyncio.to_thread(self.execute, query_id, raw_parameters, identity, request_id)

        definition, user_parameters, context_parameters, cache_key = self._prepare(
            query_id, raw_parameters, identity, request_id
        )
        cached = self._get_cached_result(definition, user_parameters, identity, cache_key)
        if cached is not None:
            self._audit_sink.record(new_event("database_query", "allowed", request_id, identity.subject, query_id))
            return cached

        bound_parameters = {**user_parameters, **context_parameters}
        timeout_ms = max(1000, int(self._timeout_seconds) * 1000)
        try:
            async with self._async_engine.begin() as connection:
                await connection.execute(text("SET TRANSACTION READ ONLY"))
                await connection.execute(
                    text("SELECT set_config('statement_timeout', :timeout_ms, true)"),
                    {"timeout_ms": str(timeout_ms)},
                )
                await connection.execute(
                    text(
                        "SELECT set_config('app.ctx_sub', :rls_sub, true), "
                        "set_config('app.ctx_department', :rls_dept, true), "
                        "set_config('app.ctx_roles', :rls_roles, true)"
                    ),
                    self._rls_params(identity),
                )
                result = await connection.execute(text(definition.statement), bound_parameters)
                mappings = result.mappings().fetchmany(self._max_result_rows + 1)
        except Exception as error:
            self._audit_sink.record(new_event("database_query", "failed", request_id, identity.subject, query_id))
            raise DatabaseQueryError("Approved query execution failed") from error

        truncated = len(mappings) > self._max_result_rows
        rows = [dict(row) for row in mappings[: self._max_result_rows]]
        columns = list(rows[0].keys()) if rows else list(result.keys())
        query_result = QueryResult(query_id=query_id, columns=columns, rows=rows, truncated=truncated)
        self._store_cached_result(definition, user_parameters, identity, cache_key, query_result)
        self._audit_sink.record(new_event("database_query", "allowed", request_id, identity.subject, query_id))
        return query_result
