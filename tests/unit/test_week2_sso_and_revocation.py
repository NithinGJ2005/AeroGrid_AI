"""Unit tests for Week 2 Keycloak realm invariants, group mapping, and principal_version cache isolation."""

from __future__ import annotations

import json
from pathlib import Path

from app.auth.revocation import resolve_group_mappings
from app.cache import CacheCoordinator


class _FakeRedis:
    def __init__(self) -> None:
        self.data: dict[str, bytes | str] = {}

    def get(self, key: str):
        return self.data.get(key)

    def set(self, key: str, value, nx: bool = False):
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    def setex(self, key: str, _ttl: int, value):
        self.data[key] = value
        return True


def test_principal_version_bump_causes_instant_cache_miss():
    coord = CacheCoordinator(state_client=_FakeRedis(), cache_client=_FakeRedis())
    coord.set_rag_results(
        "hybrid", 5, ["analyst"], 3, "FIN", False, "q4 budget", [{"doc_id": "fin-1"}], principal_version=1
    )
    # Same version hits
    assert coord.get_rag_results(
        "hybrid", 5, ["analyst"], 3, "FIN", False, "q4 budget", principal_version=1
    ) == [{"doc_id": "fin-1"}]
    # After department transfer / revocation bump -> instant O(1) miss
    assert coord.get_rag_results(
        "hybrid", 5, ["analyst"], 3, "FIN", False, "q4 budget", principal_version=2
    ) is None


def test_group_mapping_resolves_roles_and_fails_closed():
    eng = resolve_group_mappings(["/departments/engineering"])
    assert eng.roles == frozenset({"engineer"})
    assert eng.department_code == "ENG"
    assert eng.clearance_level == 2

    admin = resolve_group_mappings(["/security/admins"])
    assert "admin" in admin.roles and admin.clearance_level == 4

    unknown = resolve_group_mappings(["/unmapped/group"])
    assert unknown.roles == frozenset({"employee"})
    assert unknown.department_code is None
    assert unknown.clearance_level == 1


def test_keycloak_realm_enforces_pkce_s256_and_backchannel_logout():
    realm = json.loads(Path("deploy/keycloak/realm-aerogrid.json").read_text(encoding="utf-8"))
    client = realm["clients"][0]
    assert client["attributes"]["pkce.code.challenge.method"] == "S256"
    assert client["attributes"]["backchannel.logout.url"].startswith("https://")
    assert client["directAccessGrantsEnabled"] is False
    assert "secret" not in client
    mappers = client["protocolMappers"]
    assert any(m["config"].get("full.path") == "true" for m in mappers)
