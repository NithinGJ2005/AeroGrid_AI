"""SQLAlchemy execution of reviewed, parameterized catalog entries with identity binding."""

from __future__ import annotations

import json
import re
import sqlite3
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from pydantic import ValidationError
from sqlalchemy import Engine, create_engine, text
from sqlalchemy.engine import make_url

from app.audit import AuditSink, new_event
from app.auth.service import Identity
from app.cache import BoundedTTLCache
from app.db.catalog import QueryDefinition

RESERVED_PARAMETER_PREFIXES: tuple[str, ...] = ("ctx_", "_ctx_", "sys_", "internal_")
_FORBIDDEN_SQL_RE = re.compile(
    r"(;|--|/\*|\b(?:INSERT|UPDATE|DELETE|DROP|ALTER|CREATE|REPLACE|ATTACH|DETACH|PRAGMA|VACUUM|GRANT|REVOKE|COPY)\b)",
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


def create_read_only_engine(database_url: str) -> Engine:
    """Create a read-only engine; enforces SQLite URI mode=ro for existing local files."""
    url = make_url(database_url)
    is_sqlite = url.drivername.startswith("sqlite")
    if is_sqlite and url.database and url.database != ":memory:":
        db_path = Path(url.database)
        if db_path.exists():
            ro_uri = f"file:{db_path.resolve().as_posix()}?mode=ro"
            return create_engine(
                f"{url.drivername}://",
                creator=lambda uri=ro_uri: sqlite3.connect(uri, uri=True, check_same_thread=False),
                pool_pre_ping=False,
            )
    return create_engine(url, pool_pre_ping=not is_sqlite)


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
    def __init__(
        self,
        engine: Engine,
        catalog: dict[str, QueryDefinition],
        audit_sink: AuditSink,
        max_result_rows: int,
        timeout_seconds: int,
        cache_ttl_seconds: float = 15.0,
        cache_max_size: int = 128,
    ) -> None:
        validate_catalog_static_safety(catalog)
        self._engine = engine
        self._catalog = catalog
        self._audit_sink = audit_sink
        self._max_result_rows = max_result_rows
        self._timeout_seconds = timeout_seconds
        self._cache: BoundedTTLCache[tuple[str, str, str], QueryResult] = BoundedTTLCache(
            max_size=cache_max_size,
            ttl_seconds=cache_ttl_seconds,
        )

    def execute(self, query_id: str, raw_parameters: dict[str, Any], identity: Identity, request_id: str) -> QueryResult:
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

        bound_parameters = {**user_parameters, **context_parameters}
        cache_key = (
            query_id,
            json.dumps(user_parameters, sort_keys=True, default=str),
            json.dumps(context_parameters, sort_keys=True, default=str),
        )
        cached = self._cache.get(cache_key)
        if cached is not None:
            self._audit_sink.record(new_event("database_query", "allowed", request_id, identity.subject, query_id))
            return cached

        try:
            with self._engine.connect() as connection:
                if self._engine.dialect.name == "sqlite":
                    connection.execute(text("PRAGMA query_only = ON"))
                result = connection.execute(
                    text(definition.statement).execution_options(timeout=self._timeout_seconds),
                    bound_parameters,
                )
                mappings = result.mappings().fetchmany(self._max_result_rows + 1)
        except Exception as error:
            self._audit_sink.record(new_event("database_query", "failed", request_id, identity.subject, query_id))
            raise DatabaseQueryError("Approved query execution failed") from error

        truncated = len(mappings) > self._max_result_rows
        rows = [dict(row) for row in mappings[: self._max_result_rows]]
        columns = list(rows[0].keys()) if rows else list(result.keys())
        query_result = QueryResult(query_id=query_id, columns=columns, rows=rows, truncated=truncated)
        self._cache.set(cache_key, query_result)
        self._audit_sink.record(new_event("database_query", "allowed", request_id, identity.subject, query_id))
        return query_result
