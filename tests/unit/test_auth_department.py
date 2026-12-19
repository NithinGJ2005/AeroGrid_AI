"""Tests verifying Identity.department auto-population across JWT and LocalAccountAuthenticator."""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from unittest.mock import MagicMock

import jwt
from cryptography.hazmat.primitives.asymmetric import rsa
from sqlalchemy import Engine
from starlette.testclient import TestClient

from app.auth.service import DevelopmentTokenAuthenticator, OIDCAuthenticator
from app.config import AuthMode, Environment, Settings
from app.main import create_app
from scripts.seed_enterprise_db import seed_enterprise_database


def test_dev_and_oidc_authenticators_extract_department_claim() -> None:
    dev_key = "d" * 32
    cfg = Settings(
        _env_file=None,
        app_env=Environment.TEST,
        auth_mode=AuthMode.DEVELOPMENT,
        enable_development_auth=True,
        secret_key="s" * 32,
        dev_auth_signing_key=dev_key,
        role_permission_map={"employee": ["chat:use", "database:read"]},
    )
    tok = jwt.encode(
        {
            "sub": "alice.employee",
            "roles": ["employee"],
            "department": "OPS",
            "aud": cfg.auth_audience,
            "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
        },
        dev_key,
        algorithm="HS256",
    )
    ident = DevelopmentTokenAuthenticator(cfg).authenticate(tok)
    assert ident.department == "OPS"

    priv = rsa.generate_private_key(public_exponent=65537, key_size=2048)
    oidc_cfg = Settings(
        _env_file=None,
        app_env=Environment.TEST,
        auth_mode=AuthMode.OIDC,
        enable_development_auth=False,
        secret_key="s" * 32,
        oidc_issuer="https://sso.acme.internal/auth",
        oidc_jwks_url="https://sso.acme.internal/auth/jwks.json",
        role_permission_map={"engineer": ["chat:use", "database:read"]},
    )
    auth = OIDCAuthenticator(oidc_cfg)
    mk = MagicMock()
    mk.key = priv.public_key()
    auth._jwks_client.get_signing_key_from_jwt = MagicMock(return_value=mk)
    oidc_tok = jwt.encode(
        {
            "iss": oidc_cfg.oidc_issuer,
            "aud": oidc_cfg.auth_audience,
            "sub": "bob.engineer",
            "roles": ["engineer"],
            "department": "ENG",
            "exp": datetime.now(timezone.utc) + timedelta(minutes=10),
        },
        priv,
        algorithm="RS256",
        headers={"kid": "k1"},
    )
    oidc_ident = auth.authenticate(oidc_tok)
    assert oidc_ident.department == "ENG"


def test_local_auth_auto_populates_department_for_live_my_department_open_tickets(
    pg_url: str, pg_clean: Engine
) -> None:
    seed_enterprise_database(pg_clean, seed=42)
    cfg = Settings(
        _env_file=None,
        app_env=Environment.TEST,
        auth_mode=AuthMode.LOCAL,
        enable_development_auth=True,
        secret_key="k" * 32,
        dev_auth_signing_key="s" * 32,
        password_hash_iterations=100_000,
        database_url=pg_url,
        db_catalog="enterprise",
        role_permission_map={"employee": ["chat:use", "database:read"]},
    )
    app = create_app(cfg)
    app.state.account_store.create_user("alice.employee", "StrongTestPass2026!", "Alice Rivera", ["employee"])
    with TestClient(app) as client:
        login = client.post(
            "/api/v1/auth/token",
            json={"username": "alice.employee", "password": "StrongTestPass2026!"},
        )
        assert login.status_code == 200
        tok = login.json()["access_token"]
        res = client.post(
            "/api/v1/mcp/tools/query_database",
            headers={"Authorization": f"Bearer {tok}"},
            json={"parameters": {"query_id": "my.department_open_tickets", "parameters": {"limit": 10}}},
        )
        assert res.status_code == 200
        assert "IT-" in res.json()["content"]
