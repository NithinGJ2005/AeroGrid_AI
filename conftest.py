"""Pytest configuration ensuring anyio uses asyncio and test-only demo credentials exist."""

from __future__ import annotations

import pytest


@pytest.fixture
def anyio_backend():
    return "asyncio"


@pytest.fixture(autouse=True)
def _test_only_demo_account_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Populate dev demo account passwords strictly inside pytest (never in app code)."""
    test_defaults = {
        "DEV_DEMO_PASSWORD_ALICE": "EngineeringLead2026!",  # pragma: allowlist secret
        "DEV_DEMO_PASSWORD_DAVID": "HRPartner2026!",  # pragma: allowlist secret
        "DEV_DEMO_PASSWORD_BOB": "StaffEngineer2026!",  # pragma: allowlist secret
        "DEV_DEMO_PASSWORD_EMMA": "FinanceAnalyst2026!",  # pragma: allowlist secret
        "DEV_DEMO_ADMIN_PASSWORD": "AdminSecurity2026!",  # pragma: allowlist secret
    }
    for key, value in test_defaults.items():
        monkeypatch.setenv(key, value)
