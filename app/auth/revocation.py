"""Atomic offboarding/transfer revocation cascade and declarative group-to-role mapping."""

from __future__ import annotations

import hashlib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml
from sqlalchemy import Engine, text


@dataclass(frozen=True)
class MappedPrincipal:
    roles: frozenset[str]
    department_code: str | None
    clearance_level: int


def resolve_group_mappings(
    groups: list[str],
    config_path: Path = Path("config/rbac_group_mapping.yaml"),
) -> MappedPrincipal:
    """Resolve immutable IdP group paths/GUIDs into roles, department, and clearance (fail-closed)."""
    if not config_path.is_file():
        return MappedPrincipal(roles=frozenset({"employee"}), department_code=None, clearance_level=1)
    raw = yaml.safe_load(config_path.read_text(encoding="utf-8")) or {}
    default_role = str(raw.get("default_role") or "employee")
    default_clearance = int(raw.get("default_clearance") or 1)
    mappings: dict[str, dict[str, Any]] = raw.get("group_mappings") or {}

    roles: set[str] = set()
    dept: str | None = None
    clearance = default_clearance
    for group in groups:
        rule = mappings.get(group)
        if not rule:
            continue
        roles.update(str(r) for r in rule.get("roles", ()))
        if dept is None and rule.get("department"):
            dept = str(rule["department"])
        clearance = max(clearance, int(rule.get("clearance", default_clearance)))
    if not roles:
        roles.add(default_role)
    return MappedPrincipal(roles=frozenset(roles), department_code=dept, clearance_level=clearance)


class RevocationCascade:
    """Three-tier atomic revocation cascade: PostgreSQL -> redis-state -> redis-cache O(1) miss."""

    def __init__(self, engine: Engine, state_client: Any = None, cache_coordinator: Any = None) -> None:
        self._engine = engine
        self._state = state_client
        self._cache = cache_coordinator

    def revoke_user(self, user_sub: str, *, deactivate: bool = False, reason: str = "offboard") -> dict[str, Any]:
        """Deactivate or bump principal_version, revoke oidc_sessions, and mark redis-state."""
        with self._engine.begin() as conn:
            if deactivate:
                conn.execute(
                    text(
                        "UPDATE users SET is_active = FALSE, principal_version = principal_version + 1, "
                        "token_version = token_version + 1, updated_at = NOW() WHERE username = :sub"
                    ),
                    {"sub": user_sub},
                )
            else:
                conn.execute(
                    text(
                        "UPDATE users SET principal_version = principal_version + 1, "
                        "token_version = token_version + 1, updated_at = NOW() WHERE username = :sub"
                    ),
                    {"sub": user_sub},
                )
            revoked_sessions = conn.execute(
                text(
                    "UPDATE oidc_sessions SET revoked_at = NOW() "
                    "WHERE user_sub = :sub AND revoked_at IS NULL"
                ),
                {"sub": user_sub},
            ).rowcount
            conn.execute(
                text(
                    "INSERT INTO audit_logs (actor, action, target, outcome, details_json) "
                    "VALUES (:actor, :action, :target, 'allowed', CAST(:details AS jsonb))"
                ),
                {
                    "actor": "revocation_cascade",
                    "action": "user_offboarded" if deactivate else "principal_transferred",
                    "target": user_sub,
                    "details": f'{{"reason": "{reason[:64]}"}}',
                },
            )

        sub_hash = hashlib.sha256(user_sub.encode("utf-8")).hexdigest()[:16]
        if self._state is not None:
            try:
                self._state.setex(f"ag:revoked:sub:{sub_hash}", 3600, "1")
            except Exception:
                pass
        if self._cache is not None and hasattr(self._cache, "bump_epoch"):
            self._cache.bump_epoch("rag")
            self._cache.bump_epoch("sql")

        return {"user_sub": user_sub, "deactivated": deactivate, "revoked_sessions": revoked_sessions}
