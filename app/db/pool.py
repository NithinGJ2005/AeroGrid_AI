"""PostgreSQL 16+ connection pooling (SQLAlchemy 2.0 async + psycopg v3)."""

from __future__ import annotations

from typing import Any

from sqlalchemy import Engine, create_engine, event, text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

_ALLOWED_PG_SCHEMES = frozenset(
    {"postgresql", "postgres", "postgresql+psycopg", "postgresql+psycopg_async"}
)


def normalize_postgres_url(database_url: str, *, async_driver: bool = False) -> str:
    """Validate and normalize a PostgreSQL URL to psycopg v3 (rejects SQLite and other schemes)."""
    raw = (database_url or "").strip()
    if not raw:
        raise ValueError("DATABASE_URL must be configured with a PostgreSQL connection string")
    parsed = make_url(raw)
    if parsed.drivername not in _ALLOWED_PG_SCHEMES:
        raise ValueError(
            f"Only PostgreSQL URLs are supported (got scheme {parsed.drivername!r}). "
            "Use postgresql:// or postgresql+psycopg://."
        )
    target_driver = "postgresql+psycopg_async" if async_driver else "postgresql+psycopg"
    return parsed.set(drivername=target_driver).render_as_string(hide_password=False)


def _register_pgvector(dbapi_connection: Any, _connection_record: Any) -> None:
    """Register pgvector codecs on new psycopg connections when available."""
    try:
        from pgvector.psycopg import register_vector

        register_vector(dbapi_connection)
    except Exception:
        # Extension may not yet be created on a fresh DB prior to Alembic upgrade head.
        pass


def create_postgres_async_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
    read_only: bool = False,
) -> AsyncEngine:
    """Create a pooled SQLAlchemy 2.0 AsyncEngine backed by psycopg v3."""
    url = normalize_postgres_url(database_url, async_driver=True)
    connect_args: dict[str, Any] = {}
    if read_only:
        connect_args["options"] = "-c default_transaction_read_only=on"
    engine = create_async_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args=connect_args,
    )
    event.listen(engine.sync_engine, "connect", _register_pgvector)
    return engine


def create_postgres_sync_engine(
    database_url: str,
    *,
    pool_size: int = 10,
    max_overflow: int = 20,
    read_only: bool = False,
) -> Engine:
    """Create a pooled SQLAlchemy 2.0 Engine backed by psycopg v3 for sync callers and CLI scripts."""
    url = normalize_postgres_url(database_url, async_driver=False)
    connect_args: dict[str, Any] = {}
    if read_only:
        connect_args["options"] = "-c default_transaction_read_only=on"
    engine = create_engine(
        url,
        pool_size=pool_size,
        max_overflow=max_overflow,
        pool_pre_ping=True,
        pool_recycle=1800,
        connect_args=connect_args,
    )
    event.listen(engine, "connect", _register_pgvector)
    return engine


class PostgresPool:
    """Unified lifecycle owner for primary async PostgreSQL pool + lazy sync engine."""

    def __init__(
        self,
        database_url: str,
        *,
        pool_size: int = 10,
        max_overflow: int = 20,
    ) -> None:
        self.database_url = normalize_postgres_url(database_url, async_driver=False)
        self._pool_size = pool_size
        self._max_overflow = max_overflow
        self.async_engine = create_postgres_async_engine(
            database_url,
            pool_size=pool_size,
            max_overflow=max_overflow,
        )
        self._sync_engine: Engine | None = None

    @property
    def sync_engine(self) -> Engine:
        """Lazily construct the sync engine only when a sync/CLI caller accesses it."""
        if self._sync_engine is None:
            self._sync_engine = create_postgres_sync_engine(
                self.database_url,
                pool_size=self._pool_size,
                max_overflow=self._max_overflow,
            )
        return self._sync_engine

    async def ping(self) -> bool:
        async with self.async_engine.connect() as conn:
            val = await conn.execute(text("SELECT 1"))
            return val.scalar() == 1

    async def aclose(self) -> None:
        await self.async_engine.dispose()
        if self._sync_engine is not None:
            self._sync_engine.dispose()

    def close(self) -> None:
        if self._sync_engine is not None:
            self._sync_engine.dispose()
