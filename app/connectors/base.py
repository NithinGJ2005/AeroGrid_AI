"""Uniform incremental connector contract with fail-closed ACL validation."""

from __future__ import annotations

import hashlib
import json
from abc import ABC, abstractmethod
from dataclasses import dataclass, field


@dataclass(frozen=True)
class ACLSpec:
    """Normalized fail-closed ACL attached to every synced document."""

    roles: tuple[str, ...] = ()
    department_code: str | None = None
    min_clearance_level: int = 1
    user_subs: tuple[str, ...] = ()
    external_groups: tuple[str, ...] = ()

    def validate(self) -> None:
        if not (self.roles or self.user_subs or self.external_groups):
            raise ValueError("ACL must declare at least one role, user_sub, or external_group (fail-closed)")
        if self.min_clearance_level < 0:
            raise ValueError("min_clearance_level must be >= 0")

    def sha256(self) -> str:
        payload = {
            "roles": sorted(set(self.roles)),
            "department_code": self.department_code or "",
            "min_clearance_level": self.min_clearance_level,
            "user_subs": sorted(set(self.user_subs)),
            "external_groups": sorted(set(self.external_groups)),
        }
        return hashlib.sha256(json.dumps(payload, sort_keys=True).encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SourceDocument:
    external_id: str
    title: str
    source_uri: str
    source_url: str
    mime_type: str
    content_sha256: str
    acl: ACLSpec
    authority_tier: int = 2
    raw_bytes: bytes | None = None


@dataclass
class SyncBatch:
    """Incremental delta emitted by a connector poll."""

    upserts: list[SourceDocument] = field(default_factory=list)
    acl_updates: list[tuple[str, ACLSpec]] = field(default_factory=list)  # (external_id, new_acl)
    deletions: list[str] = field(default_factory=list)  # external_id tombstones
    next_cursor: str | None = None


class BaseConnector(ABC):
    """Thin native connector interface returning incremental upserts, ACL edits, and deletions."""

    connector_type: str

    @abstractmethod
    def poll_changes(self, cursor: str | None = None) -> SyncBatch:
        """Fetch changes since `cursor` without mutating database state."""
