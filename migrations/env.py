"""Alembic environment configured for PostgreSQL 16 + pgvector via psycopg v3."""

from __future__ import annotations

import os
from logging.config import fileConfig

from alembic import context
from sqlalchemy import engine_from_config, pool

config = context.config

if config.config_file_name is not None:
    fileConfig(config.config_file_name)


def _normalize_sync_postgres_url(url: str) -> str:
    """Ensure SQLAlchemy + psycopg v3 URL is used for migrations."""
    if url.startswith("postgresql+psycopg_async://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql+psycopg_async://")
    if url.startswith("postgresql://"):
        return "postgresql+psycopg://" + url.removeprefix("postgresql://")
    if url.startswith("postgres://"):
        return "postgresql+psycopg://" + url.removeprefix("postgres://")
    return url


def _get_database_url() -> str:
    url = config.get_main_option("sqlalchemy.url") or os.environ.get("DATABASE_URL", "")
    url = url.strip()
    if not url:
        raise RuntimeError(
            "DATABASE_URL must be configured (or set sqlalchemy.url) to run Alembic migrations."
        )
    if not (
        url.startswith("postgresql://")
        or url.startswith("postgres://")
        or url.startswith("postgresql+")
    ):
        raise RuntimeError(f"Only PostgreSQL URLs are supported by Alembic migrations, got scheme in {url!r}")
    return _normalize_sync_postgres_url(url)


def run_migrations_offline() -> None:
    url = _get_database_url()
    context.configure(
        url=url,
        literal_binds=True,
        dialect_opts={"paramstyle": "named"},
        compare_type=True,
    )
    with context.begin_transaction():
        context.run_migrations()


def run_migrations_online() -> None:
    section = config.get_section(config.config_ini_section, {})
    section["sqlalchemy.url"] = _get_database_url()
    connectable = engine_from_config(
        section,
        prefix="sqlalchemy.",
        poolclass=pool.NullPool,
    )
    with connectable.connect() as connection:
        context.configure(connection=connection, compare_type=True)
        with context.begin_transaction():
            context.run_migrations()


if context.is_offline_mode():
    run_migrations_offline()
else:
    run_migrations_online()
