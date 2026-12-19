"""Security gates for hardcoded secrets, placeholder rejection, and secret_key_file support."""

from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

import pytest
from pydantic import ValidationError

from app.config import Settings

REPO_ROOT = Path(__file__).resolve().parents[2]


def _prod_base(tmp_path: Path, **overrides) -> dict:
    values = {
        "app_env": "production",
        "debug": False,
        "enable_development_auth": False,
        "auth_mode": "local",
        "audit_log_path": tmp_path / "audit.jsonl",
        "llm_enabled": True,
        "llm_base_url": "http://llm-service:8000/v1",
        "llm_allowed_hosts": ["llm-service"],
        "allowed_origins": ["https://intranet.company.internal"],
        "password_hash_iterations": 600_000,
    }
    values.update(overrides)
    return values


@pytest.mark.parametrize(
    "bad_secret",
    [
        "",
        "too-short",
        "s" * 32,
        "d" * 32,
        "enterprise-intranet-assistant-secret-key-32chars",
        "replace-with-a-secret-at-least-32-characters",
        "CHANGE_ME_GENERATE_WITH_PYTHON_SECRETS_MIN_32_CHARS",
        "my-dev-secret-value-at-least-32-characters-long",
        "super-password123-value-at-least-32-chars",
    ],
)
def test_production_rejects_missing_short_and_placeholder_secrets(tmp_path: Path, bad_secret: str) -> None:
    with pytest.raises(ValidationError):
        Settings(_env_file=None, **_prod_base(tmp_path, secret_key=bad_secret))


def test_secret_key_file_loads_and_purges_demo_accounts_in_production(tmp_path: Path) -> None:
    secret_file = tmp_path / "secret_key"
    secret_file.write_text("9f3a8c1b7e4d2065a1c9e8b7d6f50432a9b8c7d6e5f4", encoding="utf-8")

    cfg = Settings(_env_file=None, **_prod_base(tmp_path, secret_key_file=secret_file))
    assert cfg.secret_key is not None
    assert cfg.secret_key.get_secret_value() == "9f3a8c1b7e4d2065a1c9e8b7d6f50432a9b8c7d6e5f4"
    assert cfg.dev_demo_accounts == []


def test_no_embedded_jwts_private_keys_or_shell_fallbacks_in_production_paths() -> None:
    proc = subprocess.run(
        [sys.executable, str(REPO_ROOT / "scripts" / "audit_hardcoded_secrets.py"), str(REPO_ROOT)],
        capture_output=True,
        text=True,
        check=False,
    )
    report = json.loads(proc.stdout)
    critical_kinds = {"embedded_jwt_or_private_key", "shell_env_fallback", "hardcoded_literal_default"}
    critical = [f for f in report["findings"] if f["kind"] in critical_kinds]
    assert critical == [], f"Unexpected critical secret findings:\n{json.dumps(critical, indent=2)}"

    # Only the single dev-only DEFAULT_DEV_DEMO_ACCOUNTS module may carry fallback dev passwords.
    non_demo = [
        f for f in report["findings"]
        if not (f["file"] == "app/auth/accounts.py" and f["symbol"].startswith("DEV_DEMO_"))
        and not (f["file"] == "app/config.py" and f["symbol"] == "dev_demo_accounts")
    ]
    assert non_demo == [], f"Unexpected secret fallback findings:\n{json.dumps(non_demo, indent=2)}"
