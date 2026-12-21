"""Declarative YAML read-only SQL catalog loader with fail-closed static safety gates.

Preserves AeroGrid AI's zero-dynamic-SQL guarantee across external read-replica databases:
- Every template must be a single SELECT statement (no DDL/DML/comments/semicolons).
- Must contain an explicit LIMIT clause and must NOT use SELECT *.
- cacheable defaults to False; personal my.* templates can never be cached.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

_FORBIDDEN_SQL_RE = re.compile(
    r"(;|--|\b(insert|update|delete|drop|alter|create|truncate|grant|revoke|copy|call|do|set|exec)\b)",
    re.IGNORECASE,
)
_SELECT_STAR_RE = re.compile(r"\bselect\s+\*", re.IGNORECASE)
_LIMIT_RE = re.compile(r"\blimit\s+(:[a-zA-Z_][a-zA-Z0-9_]*|\d+)\b", re.IGNORECASE)
_PII_COLUMN_RE = re.compile(r"\b(ssn|password_hash|bank_account|salary_raw)\b", re.IGNORECASE)


@dataclass(frozen=True)
class ExternalSQLTemplate:
    id: str
    datasource: str
    description: str
    sql: str
    required_roles: tuple[str, ...]
    min_clearance: int = 1
    cacheable: bool = False
    default_limit: int = 25
    max_limit: int = 100
    timeout_ms: int = 4000
    identity_bindings: dict[str, str] = field(default_factory=dict)

    def validate(self) -> None:
        stripped = self.sql.strip()
        if not stripped.lower().startswith("select"):
            raise ValueError(f"YAML template {self.id!r} must start with SELECT")
        if _FORBIDDEN_SQL_RE.search(stripped):
            raise ValueError(f"YAML template {self.id!r} contains forbidden SQL token or comment")
        if _SELECT_STAR_RE.search(stripped):
            raise ValueError(f"YAML template {self.id!r} must not use SELECT *")
        if not _LIMIT_RE.search(stripped):
            raise ValueError(f"YAML template {self.id!r} must contain an explicit LIMIT clause")
        if _PII_COLUMN_RE.search(stripped):
            raise ValueError(f"YAML template {self.id!r} references a restricted PII column")
        if self.cacheable and self.id.startswith("my."):
            raise ValueError(f"Personal YAML template {self.id!r} must never be cacheable")
        if not self.required_roles:
            raise ValueError(f"YAML template {self.id!r} must declare required_roles (fail-closed)")


def load_yaml_sql_catalog(root_dir: Path = Path("config/sql_catalog")) -> dict[str, ExternalSQLTemplate]:
    """Load and strictly validate every YAML query template under root_dir."""
    catalog: dict[str, ExternalSQLTemplate] = {}
    if not root_dir.is_dir():
        return catalog
    for path in sorted(root_dir.rglob("*.yaml")):
        raw: dict[str, Any] = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
        policy = raw.get("policy") or {}
        tpl = ExternalSQLTemplate(
            id=str(raw["id"]),
            datasource=str(raw["datasource"]),
            description=str(raw.get("description", "")),
            sql=str(raw["sql"]),
            required_roles=tuple(str(r) for r in raw.get("required_roles", ())),
            min_clearance=int(raw.get("min_clearance", 1)),
            cacheable=bool(raw.get("cacheable", False)),
            default_limit=int(policy.get("default_limit", 25)),
            max_limit=int(policy.get("max_limit", 100)),
            timeout_ms=int(policy.get("timeout_ms", 4000)),
            identity_bindings={str(k): str(v) for k, v in (raw.get("identity_bindings") or {}).items()},
        )
        tpl.validate()
        if tpl.id in catalog:
            raise ValueError(f"Duplicate YAML SQL template id: {tpl.id!r}")
        catalog[tpl.id] = tpl
    return catalog
