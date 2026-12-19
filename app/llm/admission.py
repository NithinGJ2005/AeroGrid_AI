"""Shared cross-process LLM admission controllers (PostgreSQL advisory lock and Redis Lua leases)."""

from __future__ import annotations

import asyncio
import time
import uuid
from typing import Any, Protocol

from sqlalchemy import Engine, text

from app.db.pool import create_postgres_sync_engine
from app.llm.service import InferenceMetrics, InferenceOverloaded

_ADMISSION_LOCK_KEY = 724_910_234


class AdmissionController(Protocol):
    def acquire(self) -> str | None: ...
    async def acquire_async(self) -> str | None: ...
    def release(self, succeeded: bool, latency_seconds: float, lease_id: str | None = None) -> None: ...
    def snapshot(self) -> InferenceMetrics: ...


class PostgresAdmission:
    """Cross-process bounded admission using PostgreSQL transaction advisory locks and expiring leases.

    Enables multiple FastAPI/Uvicorn worker processes (or container replicas) to share a strict
    global GPU concurrency budget via ACID PostgreSQL transactions without external brokers.
    """

    def __init__(
        self,
        database_url: str | None = None,
        *,
        engine: Engine | None = None,
        max_in_flight: int,
        max_queue_depth: int,
        max_wait_seconds: int,
        lease_ttl_seconds: int = 90,
        poll_interval_seconds: float = 0.025,
    ) -> None:
        if engine is not None:
            self._engine = engine
            self._owns_engine = False
        elif database_url:
            self._engine = create_postgres_sync_engine(database_url, pool_size=4, max_overflow=8)
            self._owns_engine = True
        else:
            raise ValueError("PostgresAdmission requires a PostgreSQL database_url or engine")
        self._max_in_flight = max_in_flight
        self._max_queue_depth = max_queue_depth
        self._max_wait_seconds = max_wait_seconds
        self._lease_ttl_seconds = lease_ttl_seconds
        self._poll_interval = poll_interval_seconds

    def close(self) -> None:
        if self._owns_engine:
            self._engine.dispose()

    def _lock_and_purge(self, conn: Any, now: float) -> None:
        conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ADMISSION_LOCK_KEY})
        conn.execute(text("DELETE FROM llm_leases WHERE expires_at <= :now"), {"now": now})
        conn.execute(text("DELETE FROM llm_queue WHERE expires_at <= :now"), {"now": now})

    def _try_claim_immediate(self, lease_id: str) -> bool:
        now = time.time()
        with self._engine.begin() as conn:
            self._lock_and_purge(conn, now)
            active = int(conn.execute(text("SELECT COUNT(*) FROM llm_leases")).scalar_one())
            queued = int(conn.execute(text("SELECT COUNT(*) FROM llm_queue")).scalar_one())
            if active < self._max_in_flight and queued == 0:
                conn.execute(
                    text("INSERT INTO llm_leases (lease_id, expires_at) VALUES (:id, :exp)"),
                    {"id": lease_id, "exp": now + self._lease_ttl_seconds},
                )
                conn.execute(text("UPDATE llm_metrics SET accepted = accepted + 1 WHERE id = 1"))
                return True
            return False

    def _enqueue(self, ticket_id: str, deadline: float) -> None:
        now = time.time()
        overloaded = False
        with self._engine.begin() as conn:
            self._lock_and_purge(conn, now)
            queued = int(conn.execute(text("SELECT COUNT(*) FROM llm_queue")).scalar_one())
            if queued >= self._max_queue_depth:
                conn.execute(text("UPDATE llm_metrics SET rejected = rejected + 1 WHERE id = 1"))
                overloaded = True
            else:
                conn.execute(
                    text("INSERT INTO llm_queue (ticket_id, created_at, expires_at) VALUES (:id, :now, :exp)"),
                    {"id": ticket_id, "now": now, "exp": deadline},
                )
        if overloaded:
            raise InferenceOverloaded("Inference queue is full")

    def _try_promote(self, ticket_id: str, lease_id: str) -> bool:
        now = time.time()
        with self._engine.begin() as conn:
            self._lock_and_purge(conn, now)
            active = int(conn.execute(text("SELECT COUNT(*) FROM llm_leases")).scalar_one())
            head_id = conn.execute(
                text("SELECT ticket_id FROM llm_queue ORDER BY created_at ASC, ticket_id ASC LIMIT 1")
            ).scalar()
            if active < self._max_in_flight and (head_id is None or head_id == ticket_id):
                conn.execute(text("DELETE FROM llm_queue WHERE ticket_id = :id"), {"id": ticket_id})
                conn.execute(
                    text("INSERT INTO llm_leases (lease_id, expires_at) VALUES (:id, :exp)"),
                    {"id": lease_id, "exp": now + self._lease_ttl_seconds},
                )
                conn.execute(text("UPDATE llm_metrics SET accepted = accepted + 1 WHERE id = 1"))
                return True
            return False

    def _abandon_ticket(self, ticket_id: str, count_rejected: bool) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ADMISSION_LOCK_KEY})
            conn.execute(text("DELETE FROM llm_queue WHERE ticket_id = :id"), {"id": ticket_id})
            if count_rejected:
                conn.execute(text("UPDATE llm_metrics SET rejected = rejected + 1 WHERE id = 1"))

    def acquire(self) -> str:
        lease_id = str(uuid.uuid4())
        if self._try_claim_immediate(lease_id):
            return lease_id

        deadline = time.time() + self._max_wait_seconds
        ticket_id = str(uuid.uuid4())
        self._enqueue(ticket_id, deadline)
        try:
            while True:
                if time.time() >= deadline:
                    self._abandon_ticket(ticket_id, count_rejected=True)
                    raise InferenceOverloaded("Inference queue wait limit exceeded")
                if self._try_promote(ticket_id, lease_id):
                    return lease_id
                time.sleep(min(self._poll_interval, max(0.001, deadline - time.time())))
        except BaseException:
            self._abandon_ticket(ticket_id, count_rejected=False)
            raise

    async def acquire_async(self) -> str:
        lease_id = str(uuid.uuid4())
        if await asyncio.to_thread(self._try_claim_immediate, lease_id):
            return lease_id

        deadline = time.time() + self._max_wait_seconds
        ticket_id = str(uuid.uuid4())
        await asyncio.to_thread(self._enqueue, ticket_id, deadline)
        try:
            while True:
                if time.time() >= deadline:
                    await asyncio.to_thread(self._abandon_ticket, ticket_id, True)
                    raise InferenceOverloaded("Inference queue wait limit exceeded")
                if await asyncio.to_thread(self._try_promote, ticket_id, lease_id):
                    return lease_id
                await asyncio.sleep(min(self._poll_interval, max(0.001, deadline - time.time())))
        except BaseException:
            await asyncio.to_thread(self._abandon_ticket, ticket_id, False)
            raise

    def release(self, succeeded: bool, latency_seconds: float, lease_id: str | None = None) -> None:
        with self._engine.begin() as conn:
            conn.execute(text("SELECT pg_advisory_xact_lock(:k)"), {"k": _ADMISSION_LOCK_KEY})
            if lease_id is not None:
                conn.execute(text("DELETE FROM llm_leases WHERE lease_id = :id"), {"id": lease_id})
            else:
                conn.execute(
                    text("DELETE FROM llm_leases WHERE lease_id IN (SELECT lease_id FROM llm_leases LIMIT 1)")
                )
            if succeeded:
                conn.execute(
                    text(
                        """
                        UPDATE llm_metrics
                        SET completed = completed + 1,
                            total_latency_seconds = total_latency_seconds + :lat
                        WHERE id = 1
                        """
                    ),
                    {"lat": float(latency_seconds)},
                )
            else:
                conn.execute(
                    text(
                        """
                        UPDATE llm_metrics
                        SET failed = failed + 1,
                            total_latency_seconds = total_latency_seconds + :lat
                        WHERE id = 1
                        """
                    ),
                    {"lat": float(latency_seconds)},
                )

    def snapshot(self) -> InferenceMetrics:
        now = time.time()
        with self._engine.begin() as conn:
            self._lock_and_purge(conn, now)
            in_flight = int(conn.execute(text("SELECT COUNT(*) FROM llm_leases")).scalar_one())
            queue_depth = int(conn.execute(text("SELECT COUNT(*) FROM llm_queue")).scalar_one())
            row = conn.execute(
                text(
                    "SELECT accepted, rejected, failed, completed, total_latency_seconds "
                    "FROM llm_metrics WHERE id = 1"
                )
            ).fetchone()
            accepted, rejected, failed, completed, total_latency = (
                (int(row[0]), int(row[1]), int(row[2]), int(row[3]), float(row[4]))
                if row is not None
                else (0, 0, 0, 0, 0.0)
            )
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
