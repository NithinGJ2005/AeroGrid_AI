"""Unit tests for Action 3 split Redis config validation and default-deny SQL caching."""

from __future__ import annotations

import secrets

import pytest

from app.config import AuthMode, Environment, Settings
from app.db.catalog import ENTERPRISE_QUERY_CATALOG, EmptyParameters, QueryDefinition


def _base_settings(**overrides):
    defaults = dict(
        _env_file=None,
        app_env=Environment.TEST,
        auth_mode=AuthMode.LOCAL,
        secret_key=f"test-{secrets.token_urlsafe(32)}",
        enable_development_auth=False,
    )
    defaults.update(overrides)
    return Settings(**defaults)


def test_rejects_identical_state_and_cache_redis_endpoints():
    pw = secrets.token_urlsafe(12)
    with pytest.raises(ValueError, match="distinct endpoints"):
        _base_settings(
            redis_state_url=f"redis://aerogrid_state:{pw}@redis:6379/0",
            redis_cache_url=f"redis://aerogrid_cache:{pw}@redis:6379/0",
        )


def test_allows_distinct_state_and_cache_redis_endpoints():
    pw = secrets.token_urlsafe(12)
    cfg = _base_settings(
        redis_state_url=f"redis://aerogrid_state:{pw}@redis-state:6379/0",
        redis_cache_url=f"redis://aerogrid_cache:{pw}@redis-cache:6379/0",
        llm_admission_backend="redis",
    )
    assert cfg.redis_state_url is not None and cfg.redis_cache_url is not None


def test_redis_admission_requires_state_or_legacy_url():
    with pytest.raises(ValueError, match="REDIS_STATE_URL"):
        _base_settings(llm_admission_backend="redis")


def test_production_rejects_unauthenticated_or_default_redis_user():
    pw = secrets.token_urlsafe(12)
    with pytest.raises(ValueError, match="password"):
        _base_settings(
            app_env=Environment.PRODUCTION,
            audit_log_path="/var/log/app/audit.jsonl",
            llm_enabled=True,
            llm_base_url="http://llm-service:8000/v1",
            llm_allowed_hosts=["llm-service"],
            allowed_origins=["https://intranet.internal"],
            redis_state_url="redis://redis-state:6379/0",
        )
    with pytest.raises(ValueError, match="default"):
        _base_settings(
            app_env=Environment.PRODUCTION,
            audit_log_path="/var/log/app/audit.jsonl",
            llm_enabled=True,
            llm_base_url="http://llm-service:8000/v1",
            llm_allowed_hosts=["llm-service"],
            allowed_origins=["https://intranet.internal"],
            redis_cache_url=f"redis://default:{pw}@redis-cache:6379/0",
        )


def test_personal_queries_cannot_be_marked_cacheable():
    with pytest.raises(ValueError, match="never be marked cacheable"):
        QueryDefinition(
            identifier="my.secret_balance",
            statement="SELECT 1",
            parameter_model=EmptyParameters,
            cacheable=True,
        )


def test_enterprise_catalog_default_deny_caching():
    cacheable = sorted(k for k, v in ENTERPRISE_QUERY_CATALOG.items() if v.cacheable)
    assert cacheable == [
        "engineering.service_catalog",
        "finance.budget_approvals",
        "finance.department_budget_utilization",
        "hr.department_leave_summary",
    ]
    assert all(not k.startswith("my.") for k in cacheable)
