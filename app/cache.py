"""Lightweight, bounded, thread-safe in-memory TTL/LRU cache and split-Redis CacheCoordinator."""

from __future__ import annotations

import hashlib
import json
import threading
import time
from collections import OrderedDict
from collections.abc import Hashable, Iterable
from typing import Any, Generic, TypeVar

K = TypeVar("K", bound=Hashable)
V = TypeVar("V")


class BoundedTTLCache(Generic[K, V]):
    """Thread-safe LRU cache with strict entry cap and per-entry TTL expiration."""

    def __init__(self, max_size: int = 256, ttl_seconds: float = 30.0) -> None:
        if max_size < 1:
            raise ValueError("max_size must be at least 1")
        self._max_size = max_size
        self._ttl_seconds = ttl_seconds
        self._entries: OrderedDict[K, tuple[float, V]] = OrderedDict()
        self._lock = threading.Lock()
        self.hits = 0
        self.misses = 0

    def get(self, key: K) -> V | None:
        now = time.monotonic()
        with self._lock:
            entry = self._entries.get(key)
            if entry is None:
                self.misses += 1
                return None
            expires_at, value = entry
            if now >= expires_at:
                del self._entries[key]
                self.misses += 1
                return None
            self._entries.move_to_end(key)
            self.hits += 1
            return value

    def set(self, key: K, value: V) -> None:
        expires_at = time.monotonic() + self._ttl_seconds
        with self._lock:
            self._entries[key] = (expires_at, value)
            self._entries.move_to_end(key)
            while len(self._entries) > self._max_size:
                self._entries.popitem(last=False)

    def clear(self) -> None:
        with self._lock:
            self._entries.clear()

    def __len__(self) -> int:
        with self._lock:
            return len(self._entries)


def _sha256_hex(value: str, length: int = 64) -> str:
    return hashlib.sha256(value.encode("utf-8")).hexdigest()[:length]


def _epoch_ms() -> str:
    return str(time.time_ns() // 1_000_000)


class _CircuitBreaker:
    """Minimal per-instance circuit breaker (opens for cooldown after N consecutive errors)."""

    def __init__(self, failure_threshold: int = 3, open_seconds: float = 15.0) -> None:
        self._threshold = failure_threshold
        self._open_seconds = open_seconds
        self._failures = 0
        self._opened_until = 0.0
        self._lock = threading.Lock()

    def is_open(self) -> bool:
        with self._lock:
            return time.monotonic() < self._opened_until

    def record_success(self) -> None:
        with self._lock:
            self._failures = 0
            self._opened_until = 0.0

    def record_failure(self) -> None:
        with self._lock:
            self._failures += 1
            if self._failures >= self._threshold:
                self._opened_until = time.monotonic() + self._open_seconds


class CacheCoordinator:
    """Split Redis coordinator separating non-evictable epochs (redis-state) from disposable caches (redis-cache).

    Invariants:
    1. Canonical principal hashing (sorted roles + is_admin + clearance_level + dept_code) prevents cross-principal bleed.
    2. Missing epochs initialize to current UTC ms (never 0/1) so restarts cannot re-match stale entries.
    3. Fail-closed degradation: if redis-state or redis-cache is unreachable, ACL-scoped RAG/SQL lookups return None
       (bypassing directly to PostgreSQL) rather than falling back to process-local caches.
       Only non-ACL deterministic query embeddings may fall back to BoundedTTLCache.
    """

    def __init__(
        self,
        state_client: Any = None,
        cache_client: Any = None,
        local_embedding_fallback: BoundedTTLCache[str, bytes] | None = None,
        rag_ttl_seconds: int = 300,
        sql_ttl_seconds: int = 90,
        embedding_ttl_seconds: int = 86400,
    ) -> None:
        self._state = state_client
        self._cache = cache_client
        self._local_emb = local_embedding_fallback or BoundedTTLCache(max_size=512, ttl_seconds=600.0)
        self._rag_ttl = rag_ttl_seconds
        self._sql_ttl = sql_ttl_seconds
        self._emb_ttl = embedding_ttl_seconds
        self._state_cb = _CircuitBreaker()
        self._cache_cb = _CircuitBreaker()

    @staticmethod
    def principal_key_parts(
        roles: Iterable[str],
        clearance_level: int,
        department_code: str | None,
        is_admin: bool = False,
        principal_version: int = 1,
    ) -> tuple[str, str, int]:
        canonical_roles = (
            ",".join(sorted(set(roles)))
            + f"|admin={int(bool(is_admin))}|pv={int(principal_version)}"
        )
        roles_h16 = _sha256_hex(canonical_roles, length=16)
        dept_h8 = _sha256_hex(department_code or "__NONE__", length=8)
        return roles_h16, dept_h8, int(clearance_level)

    @staticmethod
    def embedding_key(model_tag: str, query_text: str) -> str:
        model_h8 = _sha256_hex(model_tag, length=8)
        q_sha = _sha256_hex(query_text.strip().lower(), length=64)
        return f"ag:v1:emb:{model_h8}:{q_sha}"

    def _read_epoch(self, name: str) -> str | None:
        if self._state is None or self._state_cb.is_open():
            return None
        key = f"ag:epoch:{name}"
        try:
            value = self._state.get(key)
            if value is None:
                seeded = _epoch_ms()
                self._state.set(key, seeded, nx=True)
                value = self._state.get(key) or seeded
            if isinstance(value, bytes):
                value = value.decode("utf-8")
            self._state_cb.record_success()
            return str(value)
        except Exception:
            self._state_cb.record_failure()
            return None

    def bump_epoch(self, name: str) -> str | None:
        """Advance an invalidation epoch strictly monotonically after PostgreSQL commit."""
        if self._state is None:
            return None
        key = f"ag:epoch:{name}"
        now_ms = time.time_ns() // 1_000_000
        try:
            current = self._state.get(key)
            if isinstance(current, bytes):
                current = current.decode("utf-8")
            prev_ms = int(current) if current and str(current).isdigit() else 0
            new_epoch = str(max(now_ms, prev_ms + 1))
            self._state.set(key, new_epoch)
            self._state_cb.record_success()
            return new_epoch
        except Exception:
            self._state_cb.record_failure()
            return None

    def get_embedding(self, model_tag: str, query_text: str) -> bytes | None:
        key = self.embedding_key(model_tag, query_text)
        if self._cache is not None and not self._cache_cb.is_open():
            try:
                raw = self._cache.get(key)
                self._cache_cb.record_success()
                if raw is not None:
                    return raw if isinstance(raw, bytes) else bytes(raw)
                return None
            except Exception:
                self._cache_cb.record_failure()
        return self._local_emb.get(key)

    def set_embedding(self, model_tag: str, query_text: str, vector_bytes: bytes) -> None:
        key = self.embedding_key(model_tag, query_text)
        if self._cache is not None and not self._cache_cb.is_open():
            try:
                self._cache.setex(key, self._emb_ttl, vector_bytes)
                self._cache_cb.record_success()
                return
            except Exception:
                self._cache_cb.record_failure()
        self._local_emb.set(key, vector_bytes)

    def build_rag_key(
        self,
        epoch: str,
        mode: str,
        top_k: int,
        roles: Iterable[str],
        clearance_level: int,
        department_code: str | None,
        is_admin: bool,
        query_text: str,
        principal_version: int = 1,
    ) -> str:
        roles_h16, dept_h8, clr = self.principal_key_parts(
            roles, clearance_level, department_code, is_admin, principal_version
        )
        q_sha = _sha256_hex(query_text.strip(), length=64)
        return f"ag:v1:rag:{epoch}:{mode}:{top_k}:c{clr}:d{dept_h8}:r{roles_h16}:{q_sha}"

    def get_rag_results(
        self,
        mode: str,
        top_k: int,
        roles: Iterable[str],
        clearance_level: int,
        department_code: str | None,
        is_admin: bool,
        query_text: str,
        principal_version: int = 1,
    ) -> list[dict[str, Any]] | None:
        if self._cache is None or self._cache_cb.is_open():
            return None
        epoch = self._read_epoch("rag")
        if epoch is None:
            return None
        key = self.build_rag_key(
            epoch, mode, top_k, roles, clearance_level, department_code, is_admin, query_text, principal_version
        )
        try:
            raw = self._cache.get(key)
            self._cache_cb.record_success()
            if not raw:
                return None
            return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except Exception:
            self._cache_cb.record_failure()
            return None

    def set_rag_results(
        self,
        mode: str,
        top_k: int,
        roles: Iterable[str],
        clearance_level: int,
        department_code: str | None,
        is_admin: bool,
        query_text: str,
        payload: list[dict[str, Any]],
        principal_version: int = 1,
    ) -> None:
        if self._cache is None or self._cache_cb.is_open():
            return
        epoch = self._read_epoch("rag")
        if epoch is None:
            return
        key = self.build_rag_key(
            epoch, mode, top_k, roles, clearance_level, department_code, is_admin, query_text, principal_version
        )
        try:
            self._cache.setex(key, self._rag_ttl, json.dumps(payload, separators=(",", ":")))
            self._cache_cb.record_success()
        except Exception:
            self._cache_cb.record_failure()

    def build_sql_key(
        self,
        epoch: str,
        query_id: str,
        roles: Iterable[str],
        clearance_level: int,
        department_code: str | None,
        is_admin: bool,
        params: dict[str, Any],
    ) -> str:
        roles_h16, dept_h8, _clr = self.principal_key_parts(roles, clearance_level, department_code, is_admin)
        params_sha = _sha256_hex(json.dumps(params, sort_keys=True, default=str), length=64)
        return f"ag:v1:sql:{epoch}:{query_id}:d{dept_h8}:r{roles_h16}:{params_sha}"

    def get_sql_results(
        self,
        query_id: str,
        roles: Iterable[str],
        clearance_level: int,
        department_code: str | None,
        is_admin: bool,
        params: dict[str, Any],
    ) -> dict[str, Any] | None:
        if self._cache is None or self._cache_cb.is_open():
            return None
        epoch = self._read_epoch("sql")
        if epoch is None:
            return None
        key = self.build_sql_key(epoch, query_id, roles, clearance_level, department_code, is_admin, params)
        try:
            raw = self._cache.get(key)
            self._cache_cb.record_success()
            if not raw:
                return None
            return json.loads(raw.decode("utf-8") if isinstance(raw, bytes) else raw)
        except Exception:
            self._cache_cb.record_failure()
            return None

    def set_sql_results(
        self,
        query_id: str,
        roles: Iterable[str],
        clearance_level: int,
        department_code: str | None,
        is_admin: bool,
        params: dict[str, Any],
        payload: dict[str, Any],
    ) -> None:
        if self._cache is None or self._cache_cb.is_open():
            return
        epoch = self._read_epoch("sql")
        if epoch is None:
            return
        key = self.build_sql_key(epoch, query_id, roles, clearance_level, department_code, is_admin, params)
        try:
            self._cache.setex(key, self._sql_ttl, json.dumps(payload, separators=(",", ":"), default=str))
            self._cache_cb.record_success()
        except Exception:
            self._cache_cb.record_failure()

    def status(self) -> dict[str, Any]:
        return {
            "state_circuit_open": self._state_cb.is_open(),
            "cache_circuit_open": self._cache_cb.is_open(),
            "local_embedding_entries": len(self._local_emb),
            "local_embedding_hits": self._local_emb.hits,
            "local_embedding_misses": self._local_emb.misses,
        }
