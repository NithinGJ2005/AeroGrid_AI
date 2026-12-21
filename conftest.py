"""Pytest configuration providing PostgreSQL 16 + pgvector fixtures and test-only dev credentials."""

from __future__ import annotations

import os
import secrets
import subprocess
import sys
from pathlib import Path

import pytest
from sqlalchemy import Engine, text

from app.db.pool import create_postgres_sync_engine

REPO_ROOT = Path(__file__).resolve().parent


def make_test_credential(prefix: str = "ephemeral", nbytes: int = 18) -> str:
    """Generate a non-static runtime test credential without embedding a literal secret."""
    return f"{prefix}-{secrets.token_urlsafe(nbytes)}"


class DeterministicHashEmbedder:
    """Offline zero-download 384-dim unit embedder for deterministic PostgreSQL pgvector tests."""

    dimension = 384

    def _embed(self, body: str) -> list[float]:
        import math

        vec = [0.0] * self.dimension
        for token in body.lower().replace("-", " ").split():
            h = sum(ord(ch) * (idx + 1) for idx, ch in enumerate(token))
            vec[h % self.dimension] += 1.0
        norm = math.sqrt(sum(v * v for v in vec))
        if norm > 0.0:
            vec = [v / norm for v in vec]
        return vec

    def embed_documents(self, texts):
        return [self._embed(t) for t in texts]

    def embed_query(self, query: str) -> list[float]:
        return self._embed(query)


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _test_only_demo_account_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Populate legacy test demo accounts strictly inside pytest (never in app code)."""
    import app.auth.accounts as accounts_mod

    test_defaults = {
        "DEV_DEMO_PASSWORD_ALICE": "EngineeringLead2026!",  # pragma: allowlist secret
        "DEV_DEMO_PASSWORD_DAVID": "HRPartner2026!",  # pragma: allowlist secret
        "DEV_DEMO_PASSWORD_BOB": "StaffEngineer2026!",  # pragma: allowlist secret
        "DEV_DEMO_PASSWORD_EMMA": "FinanceAnalyst2026!",  # pragma: allowlist secret
        "DEV_DEMO_ADMIN_PASSWORD": "AdminSecurity2026!",  # pragma: allowlist secret
    }
    for key, value in test_defaults.items():
        monkeypatch.setenv(key, value)

    def _legacy_test_demo_accounts() -> list[dict[str, object]]:
        return [
            {"username": "alice.chen", "label": "Alice Chen (Engineer)", "roles": ["engineer"], "full_name": "Alice Chen", "password": os.environ["DEV_DEMO_PASSWORD_ALICE"]},
            {"username": "david.miller", "label": "David Miller (HR)", "roles": ["hr"], "full_name": "David Miller", "password": os.environ["DEV_DEMO_PASSWORD_DAVID"]},
            {"username": "bob.smith", "label": "Bob Smith (Employee)", "roles": ["employee"], "full_name": "Bob Smith", "password": os.environ["DEV_DEMO_PASSWORD_BOB"]},
            {"username": "emma.watson", "label": "Emma Watson (Analyst)", "roles": ["analyst"], "full_name": "Emma Watson", "password": os.environ["DEV_DEMO_PASSWORD_EMMA"]},
            {"username": "admin.system", "label": "Admin (Security)", "roles": ["admin"], "full_name": "Security Administrator", "password": os.environ["DEV_DEMO_ADMIN_PASSWORD"]},
        ]

    monkeypatch.setattr(accounts_mod, "get_default_dev_demo_accounts", _legacy_test_demo_accounts)


@pytest.fixture(scope="session")
def pg_url() -> str:
    """Return TEST_DATABASE_URL pointing to PostgreSQL 16+ with pgvector, or skip cleanly."""
    url = os.environ.get("TEST_DATABASE_URL", "").strip()
    if not url:
        pytest.skip("TEST_DATABASE_URL not set; start PostgreSQL 16 + pgvector to run database tests.")
    return url


@pytest.fixture(scope="session")
def pg_engine(pg_url: str) -> Engine:
    """Apply Alembic migrations once per session and return a pooled PostgreSQL Engine."""
    env = os.environ.copy()
    env["DATABASE_URL"] = pg_url
    subprocess.run(
        [sys.executable, "-m", "alembic", "upgrade", "head"],
        cwd=str(REPO_ROOT),
        env=env,
        check=True,
    )
    engine = create_postgres_sync_engine(pg_url, pool_size=4, max_overflow=4)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
def pg_clean(pg_engine: Engine) -> Engine:
    """Truncate mutable tables so every test runs against clean isolated PostgreSQL state."""
    with pg_engine.begin() as conn:
        conn.execute(
            text(
                """
                TRUNCATE TABLE
                    budget_approvals,
                    engineering_services,
                    it_tickets,
                    leave_balances,
                    employees,
                    departments,
                    employee_directory,
                    messages,
                    chat_sessions,
                    document_chunks,
                    document_acls,
                    documents,
                    llm_leases,
                    llm_queue,
                    audit_logs,
                    session_revocations,
                    user_roles,
                    users
                RESTART IDENTITY CASCADE
                """
            )
        )
        conn.execute(
            text(
                """
                UPDATE llm_metrics
                SET accepted = 0, rejected = 0, failed = 0, completed = 0, total_latency_seconds = 0.0
                WHERE id = 1
                """
            )
        )
    return pg_engine
