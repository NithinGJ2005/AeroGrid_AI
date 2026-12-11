"""Shared cross-process LLM admission controllers (SQLite WAL and Redis Lua leases)."""

from __future__ import annotations

import asyncio
import sqlite3
import time
import uuid
from pathlib import Path
from typing import Any, Protocol

from app.llm.service import InferenceMetrics, InferenceOverloaded


class AdmissionController(Protocol):
    def acquire(self) -> str | None: ...
    async def acquire_async(self) -> str | None: ...
    def release(self, succeeded: bool, latency_seconds: float, lease_id: str | None = None) -> None: ...
    def snapshot(self) -> InferenceMetrics: ...


class SharedSqliteAdmission:
    """Cross-process bounded admission using SQLite WAL transactions and expiring leases.

    Enables multiple FastAPI/Uvicorn worker processes on a single host to share a strict
    global GPU concurrency budget without needing an external broker container.
    """

    def __init__(
        self,
        db_path: Path | str,
        max_in_flight: int,
        max_queue_depth: int,
        max_wait_seconds: int,
        lease_ttl_seconds: int = 90,
        poll_interval_seconds: float = 0.025,
    ) -> None:
        self._db_path_str = str(db_path)
        self._is_memory = self._db_path_str == ":memory:"
        if not self._is_memory:
            Path(self._db_path_str).parent.mkdir(parents=True, exist_ok=True)
        self._max_in_flight = max_in_flight
        self._max_queue_depth = max_queue_depth
        self._max_wait_seconds = max_wait_seconds
        self._lease_ttl_seconds = lease_ttl_seconds
        self._poll_interval = poll_interval_seconds
        self._memory_conn = (
            sqlite3.connect(":memory:", check_same_thread=False) if self._is_memory else None
        )
        self._init_schema()

    def _connect(self) -> sqlite3.Connection:
        if self._memory_conn is not None:
            return self._memory_conn
        conn = sqlite3.connect(self._db_path_str, timeout=5.0, isolation_level=None, check_same_thread=False)
        conn.execute("PRAGMA journal_mode=WAL;")
        conn.execute("PRAGMA busy_timeout=5000;")
        return conn

    def _close_if_needed(self, conn: sqlite3.Connection) -> None:
        if self._memory_conn is None:
            conn.close()

    def _init_schema(self) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_leases (
                    lease_id TEXT PRIMARY KEY,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_queue (
                    ticket_id TEXT PRIMARY KEY,
                    created_at REAL NOT NULL,
                    expires_at REAL NOT NULL
                )
                """
            )
            conn.execute(
                """
                CREATE TABLE IF NOT EXISTS llm_metrics (
                    id INTEGER PRIMARY KEY CHECK (id = 1),
                    accepted INTEGER NOT NULL DEFAULT 0,
                    rejected INTEGER NOT NULL DEFAULT 0,
                    failed INTEGER NOT NULL DEFAULT 0,
                    completed INTEGER NOT NULL DEFAULT 0,
                    total_latency_seconds REAL NOT NULL DEFAULT 0.0
                )
                """
            )
            conn.execute("INSERT OR IGNORE INTO llm_metrics (id) VALUES (1)")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            self._close_if_needed(conn)

    def _purge_expired(self, conn: sqlite3.Connection, now: float) -> None:
        conn.execute("DELETE FROM llm_leases WHERE expires_at <= ?", (now,))
        conn.execute("DELETE FROM llm_queue WHERE expires_at <= ?", (now,))

    def _try_claim_immediate(self, lease_id: str) -> bool:
        now = time.monotonic()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._purge_expired(conn, now)
            active = conn.execute("SELECT COUNT(*) FROM llm_leases").fetchone()[0]
            queued = conn.execute("SELECT COUNT(*) FROM llm_queue").fetchone()[0]
            if active < self._max_in_flight and queued == 0:
                conn.execute(
                    "INSERT INTO llm_leases (lease_id, expires_at) VALUES (?, ?)",
                    (lease_id, now + self._lease_ttl_seconds),
                )
                conn.execute("UPDATE llm_metrics SET accepted = accepted + 1 WHERE id = 1")
                conn.execute("COMMIT")
                return True
            conn.execute("ROLLBACK")
            return False
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            self._close_if_needed(conn)

    def _enqueue(self, ticket_id: str, deadline: float) -> None:
        now = time.monotonic()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._purge_expired(conn, now)
            queued = conn.execute("SELECT COUNT(*) FROM llm_queue").fetchone()[0]
            if queued >= self._max_queue_depth:
                conn.execute("UPDATE llm_metrics SET rejected = rejected + 1 WHERE id = 1")
                conn.execute("COMMIT")
                raise InferenceOverloaded("Inference queue is full")
            conn.execute(
                "INSERT INTO llm_queue (ticket_id, created_at, expires_at) VALUES (?, ?, ?)",
                (ticket_id, now, deadline),
            )
            conn.execute("COMMIT")
        except InferenceOverloaded:
            raise
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            self._close_if_needed(conn)

    def _try_promote(self, ticket_id: str, lease_id: str) -> bool:
        now = time.monotonic()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._purge_expired(conn, now)
            active = conn.execute("SELECT COUNT(*) FROM llm_leases").fetchone()[0]
            head_row = conn.execute(
                "SELECT ticket_id FROM llm_queue ORDER BY created_at ASC, ticket_id ASC LIMIT 1"
            ).fetchone()
            if active < self._max_in_flight and (head_row is None or head_row[0] == ticket_id):
                conn.execute("DELETE FROM llm_queue WHERE ticket_id = ?", (ticket_id,))
                conn.execute(
                    "INSERT INTO llm_leases (lease_id, expires_at) VALUES (?, ?)",
                    (lease_id, now + self._lease_ttl_seconds),
                )
                conn.execute("UPDATE llm_metrics SET accepted = accepted + 1 WHERE id = 1")
                conn.execute("COMMIT")
                return True
            conn.execute("COMMIT")
            return False
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            self._close_if_needed(conn)

    def _abandon_ticket(self, ticket_id: str, count_rejected: bool) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            conn.execute("DELETE FROM llm_queue WHERE ticket_id = ?", (ticket_id,))
            if count_rejected:
                conn.execute("UPDATE llm_metrics SET rejected = rejected + 1 WHERE id = 1")
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            self._close_if_needed(conn)

    def acquire(self) -> str:
        lease_id = str(uuid.uuid4())
        if self._try_claim_immediate(lease_id):
            return lease_id

        deadline = time.monotonic() + self._max_wait_seconds
        ticket_id = str(uuid.uuid4())
        self._enqueue(ticket_id, deadline)
        try:
            while True:
                if time.monotonic() >= deadline:
                    self._abandon_ticket(ticket_id, count_rejected=True)
                    raise InferenceOverloaded("Inference queue wait limit exceeded")
                if self._try_promote(ticket_id, lease_id):
                    return lease_id
                time.sleep(min(self._poll_interval, max(0.001, deadline - time.monotonic())))
        except BaseException:
            self._abandon_ticket(ticket_id, count_rejected=False)
            raise

    async def acquire_async(self) -> str:
        lease_id = str(uuid.uuid4())
        if self._try_claim_immediate(lease_id):
            return lease_id

        deadline = time.monotonic() + self._max_wait_seconds
        ticket_id = str(uuid.uuid4())
        self._enqueue(ticket_id, deadline)
        try:
            while True:
                if time.monotonic() >= deadline:
                    self._abandon_ticket(ticket_id, count_rejected=True)
                    raise InferenceOverloaded("Inference queue wait limit exceeded")
                if self._try_promote(ticket_id, lease_id):
                    return lease_id
                await asyncio.sleep(min(self._poll_interval, max(0.001, deadline - time.monotonic())))
        except BaseException:
            self._abandon_ticket(ticket_id, count_rejected=False)
            raise

    def release(self, succeeded: bool, latency_seconds: float, lease_id: str | None = None) -> None:
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            if lease_id is not None:
                conn.execute("DELETE FROM llm_leases WHERE lease_id = ?", (lease_id,))
            else:
                conn.execute(
                    "DELETE FROM llm_leases WHERE rowid IN (SELECT rowid FROM llm_leases LIMIT 1)"
                )
            if succeeded:
                conn.execute(
                    """
                    UPDATE llm_metrics
                    SET completed = completed + 1,
                        total_latency_seconds = total_latency_seconds + ?
                    WHERE id = 1
                    """,
                    (latency_seconds,),
                )
            else:
                conn.execute(
                    """
                    UPDATE llm_metrics
                    SET failed = failed + 1,
                        total_latency_seconds = total_latency_seconds + ?
                    WHERE id = 1
                    """,
                    (latency_seconds,),
                )
            conn.execute("COMMIT")
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            self._close_if_needed(conn)

    def snapshot(self) -> InferenceMetrics:
        now = time.monotonic()
        conn = self._connect()
        try:
            conn.execute("BEGIN IMMEDIATE")
            self._purge_expired(conn, now)
            in_flight = conn.execute("SELECT COUNT(*) FROM llm_leases").fetchone()[0]
            queue_depth = conn.execute("SELECT COUNT(*) FROM llm_queue").fetchone()[0]
            accepted, rejected, failed, completed, total_latency = conn.execute(
                "SELECT accepted, rejected, failed, completed, total_latency_seconds FROM llm_metrics WHERE id = 1"
            ).fetchone()
            conn.execute("COMMIT")
            return InferenceMetrics(
                in_flight=in_flight,
                queue_depth=queue_depth,
                accepted=accepted,
                rejected=rejected,
                failed=failed,
                completed=completed,
                total_latency_seconds=total_latency,
                max_in_flight=self._max_in_flight,
                max_queue_depth=self._max_queue_depth,
            )
        except Exception:
            conn.execute("ROLLBACK")
            raise
        finally:
            self._close_if_needed(conn)


_LUA_ACQUIRE = """
local inflight_key = KEYS[1]
local metrics_key = KEYS[2]
local now = tonumber(ARGV[1])
local ttl = tonumber(ARGV[2])
local max_inflight = tonumber(ARGV[3])
local lease_id = ARGV[4]

redis.call('ZREMRANGEBYSCORE', inflight_key, '-inf', now)
local count = redis.call('ZCARD', inflight_key)
if count < max_inflight then
    redis.call('ZADD', inflight_key, now + ttl, lease_id)
    redis.call('HINCRBY', metrics_key, 'accepted', 1)
    return 1
end
return 0
"""

_LUA_RELEASE = """
local inflight_key = KEYS[1]
local metrics_key = KEYS[2]
local lease_id = ARGV[1]
local succeeded = tonumber(ARGV[2])
local latency = tonumber(ARGV[3])

redis.call('ZREM', inflight_key, lease_id)
if succeeded == 1 then
    redis.call('HINCRBY', metrics_key, 'completed', 1)
else
    redis.call('HINCRBY', metrics_key, 'failed', 1)
end
redis.call('HINCRBYFLOAT', metrics_key, 'total_latency_seconds', latency)
return 1
"""


class RedisLeaseAdmission:
    """Cluster-wide bounded admission backed by atomic Redis Lua Sorted-Set leases."""

    def __init__(
        self,
        redis_url: str | None,
        max_in_flight: int,
        max_queue_depth: int,
        max_wait_seconds: int,
        lease_ttl_seconds: int = 90,
        key_prefix: str = "aero:llm",
        client: Any = None,
        poll_interval_seconds: float = 0.025,
    ) -> None:
        if client is not None:
            self._redis = client
        else:
            try:
                import redis  # type: ignore[import-not-found]
            except ImportError as error:
                raise RuntimeError(
                    "The 'redis' package is required when LLM_ADMISSION_BACKEND='redis'"
                ) from error
            if not redis_url:
                raise ValueError("REDIS_URL is required when LLM_ADMISSION_BACKEND='redis'")
            self._redis = redis.Redis.from_url(redis_url, decode_responses=True)

        self._max_in_flight = max_in_flight
        self._max_queue_depth = max_queue_depth
        self._max_wait_seconds = max_wait_seconds
        self._lease_ttl_seconds = lease_ttl_seconds
        self._poll_interval = poll_interval_seconds
        self._inflight_key = f"{key_prefix}:inflight"
        self._queue_key = f"{key_prefix}:queue"
        self._metrics_key = f"{key_prefix}:metrics"

    def _try_acquire(self, lease_id: str) -> bool:
        now = time.time()
        granted = self._redis.eval(
            _LUA_ACQUIRE,
            2,
            self._inflight_key,
            self._metrics_key,
            now,
            self._lease_ttl_seconds,
            self._max_in_flight,
            lease_id,
        )
        return int(granted) == 1

    def _enter_queue(self, ticket_id: str, deadline: float) -> None:
        now = time.time()
        self._redis.zremrangebyscore(self._queue_key, "-inf", now)
        if int(self._redis.zcard(self._queue_key)) >= self._max_queue_depth:
            self._redis.hincrby(self._metrics_key, "rejected", 1)
            raise InferenceOverloaded("Inference queue is full")
        self._redis.zadd(self._queue_key, {ticket_id: deadline})

    def _leave_queue(self, ticket_id: str, count_rejected: bool) -> None:
        self._redis.zrem(self._queue_key, ticket_id)
        if count_rejected:
            self._redis.hincrby(self._metrics_key, "rejected", 1)

    def acquire(self) -> str:
        lease_id = str(uuid.uuid4())
        if self._try_acquire(lease_id):
            return lease_id

        deadline = time.time() + self._max_wait_seconds
        ticket_id = str(uuid.uuid4())
        self._enter_queue(ticket_id, deadline)
        try:
            while True:
                if time.time() >= deadline:
                    self._leave_queue(ticket_id, count_rejected=True)
                    raise InferenceOverloaded("Inference queue wait limit exceeded")
                if self._try_acquire(lease_id):
                    self._leave_queue(ticket_id, count_rejected=False)
                    return lease_id
                time.sleep(min(self._poll_interval, max(0.001, deadline - time.time())))
        except BaseException:
            self._leave_queue(ticket_id, count_rejected=False)
            raise

    async def acquire_async(self) -> str:
        lease_id = str(uuid.uuid4())
        if self._try_acquire(lease_id):
            return lease_id

        deadline = time.time() + self._max_wait_seconds
        ticket_id = str(uuid.uuid4())
        self._enter_queue(ticket_id, deadline)
        try:
            while True:
                if time.time() >= deadline:
                    self._leave_queue(ticket_id, count_rejected=True)
                    raise InferenceOverloaded("Inference queue wait limit exceeded")
                if self._try_acquire(lease_id):
                    self._leave_queue(ticket_id, count_rejected=False)
                    return lease_id
                await asyncio.sleep(min(self._poll_interval, max(0.001, deadline - time.time())))
        except BaseException:
            self._leave_queue(ticket_id, count_rejected=False)
            raise

    def release(self, succeeded: bool, latency_seconds: float, lease_id: str | None = None) -> None:
        self._redis.eval(
            _LUA_RELEASE,
            2,
            self._inflight_key,
            self._metrics_key,
            lease_id or "",
            1 if succeeded else 0,
            float(latency_seconds),
        )

    def snapshot(self) -> InferenceMetrics:
        now = time.time()
        self._redis.zremrangebyscore(self._inflight_key, "-inf", now)
        self._redis.zremrangebyscore(self._queue_key, "-inf", now)
        in_flight = int(self._redis.zcard(self._inflight_key))
        queue_depth = int(self._redis.zcard(self._queue_key))
        raw = self._redis.hgetall(self._metrics_key) or {}
        return InferenceMetrics(
            in_flight=in_flight,
            queue_depth=queue_depth,
            accepted=int(raw.get("accepted", 0)),
            rejected=int(raw.get("rejected", 0)),
            failed=int(raw.get("failed", 0)),
            completed=int(raw.get("completed", 0)),
            total_latency_seconds=float(raw.get("total_latency_seconds", 0.0)),
            max_in_flight=self._max_in_flight,
            max_queue_depth=self._max_queue_depth,
        )
