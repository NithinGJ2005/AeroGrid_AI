"""Unit tests for CacheCoordinator principal isolation, O(1) epochs, and fail-closed fallback."""

from __future__ import annotations

from app.cache import BoundedTTLCache, CacheCoordinator


class _FakeRedis:
    def __init__(self, fail: bool = False) -> None:
        self.data: dict[str, bytes | str] = {}
        self.fail = fail
        self.last_ttl: dict[str, int] = {}

    def get(self, key: str):
        if self.fail:
            raise ConnectionError("redis down")
        return self.data.get(key)

    def set(self, key: str, value, nx: bool = False):
        if self.fail:
            raise ConnectionError("redis down")
        if nx and key in self.data:
            return False
        self.data[key] = value
        return True

    def setex(self, key: str, ttl: int, value):
        if self.fail:
            raise ConnectionError("redis down")
        self.data[key] = value
        self.last_ttl[key] = ttl
        return True


def test_principal_key_isolation_prevents_cross_role_and_clearance_bleed():
    state = _FakeRedis()
    cache = _FakeRedis()
    coord = CacheCoordinator(state_client=state, cache_client=cache)

    coord.set_rag_results(
        mode="hybrid",
        top_k=5,
        roles=["engineer"],
        clearance_level=2,
        department_code="ENG",
        is_admin=False,
        query_text="incident runbook",
        payload=[{"doc_id": "eng-1", "score": 0.9}],
    )

    # Same principal hits cache
    hit = coord.get_rag_results(
        mode="hybrid",
        top_k=5,
        roles=["engineer"],
        clearance_level=2,
        department_code="ENG",
        is_admin=False,
        query_text="incident runbook",
    )
    assert hit == [{"doc_id": "eng-1", "score": 0.9}]

    # Lower clearance, different department, or different role MUST miss
    assert coord.get_rag_results("hybrid", 5, ["engineer"], 1, "ENG", False, "incident runbook") is None
    assert coord.get_rag_results("hybrid", 5, ["engineer"], 2, "HR", False, "incident runbook") is None
    assert coord.get_rag_results("hybrid", 5, ["employee"], 2, "ENG", False, "incident runbook") is None
    assert coord.get_rag_results("hybrid", 5, ["engineer"], 2, "ENG", True, "incident runbook") is None


def test_epoch_bump_invalidates_rag_results_in_o1():
    state = _FakeRedis()
    cache = _FakeRedis()
    coord = CacheCoordinator(state_client=state, cache_client=cache)

    coord.set_rag_results("hybrid", 5, ["hr"], 2, "HR", False, "leave policy", [{"doc_id": "hr-1"}])
    assert coord.get_rag_results("hybrid", 5, ["hr"], 2, "HR", False, "leave policy") == [{"doc_id": "hr-1"}]

    new_epoch = coord.bump_epoch("rag")
    assert new_epoch is not None and len(new_epoch) >= 13
    assert coord.get_rag_results("hybrid", 5, ["hr"], 2, "HR", False, "leave policy") is None


def test_fail_closed_when_state_or_cache_unavailable():
    state = _FakeRedis(fail=False)
    cache = _FakeRedis(fail=False)
    fallback = BoundedTTLCache[str, bytes](max_size=16, ttl_seconds=60.0)
    coord = CacheCoordinator(state_client=state, cache_client=cache, local_embedding_fallback=fallback)

    # Seed both RAG and embedding caches
    coord.set_rag_results("hybrid", 5, ["employee"], 1, "OPS", False, "pto", [{"doc_id": "gen-1"}])
    coord.set_embedding("bge-small-en-v1.5", "pto", b"\x01\x02\x03\x04")

    # Simulate redis-state outage: ACL-scoped RAG MUST return None (fail-closed)
    state.fail = True
    assert coord.get_rag_results("hybrid", 5, ["employee"], 1, "OPS", False, "pto") is None

    # Simulate redis-cache outage: non-ACL embedding may fall back to process-local cache
    cache.fail = True
    coord.set_embedding("bge-small-en-v1.5", "pto-local", b"\x05\x06\x07\x08")
    assert coord.get_embedding("bge-small-en-v1.5", "pto-local") == b"\x05\x06\x07\x08"

    # Circuit breaker opens on state outage first
    coord.get_rag_results("hybrid", 5, ["employee"], 1, "OPS", False, "pto")
    coord.get_rag_results("hybrid", 5, ["employee"], 1, "OPS", False, "pto")
    assert coord.status()["state_circuit_open"] is True

    # Recover state and verify cache circuit breaker opens after 3 cache failures
    state.fail = False
    coord._state_cb.record_success()
    coord.get_rag_results("hybrid", 5, ["employee"], 1, "OPS", False, "pto")
    coord.get_rag_results("hybrid", 5, ["employee"], 1, "OPS", False, "pto")
    assert coord.status()["cache_circuit_open"] is True
