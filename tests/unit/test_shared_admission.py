"""Unit tests for shared cross-process SQLite WAL and Redis Lua LLM admission control."""

from __future__ import annotations

import asyncio
import time
from pathlib import Path
from typing import Any

import httpx
import pytest
from pydantic import ValidationError

from app.config import Settings
from app.llm.admission import RedisLeaseAdmission, SharedSqliteAdmission
from app.llm.service import ChatMessage, InferenceOverloaded, LocalLLMClient


def make_settings(**overrides) -> Settings:
    values = {
        "app_env": "test",
        "secret_key": "x" * 32,
        "dev_auth_signing_key": "y" * 32,
        "llm_enabled": True,
        "llm_base_url": "http://llm.internal:8000/v1",
        "llm_allowed_hosts": ["llm.internal"],
        "llm_model": "qwen2.5:1.5b",
        "llm_max_concurrent_generations": 2,
        "llm_max_queue_depth": 2,
        "llm_max_queue_wait_seconds": 1,
    }
    values.update(overrides)
    return Settings(_env_file=None, **values)


def test_settings_allows_high_web_concurrency_with_shared_admission(tmp_path: Path):
    # Local backend still rejects web_concurrency > llm_max_concurrent_generations
    with pytest.raises(ValidationError, match="exceeds LLM_MAX_CONCURRENT_GENERATIONS"):
        make_settings(
            web_concurrency=4, llm_max_concurrent_generations=2, llm_admission_backend="local"
        )

    # Redis backend requires REDIS_URL
    with pytest.raises(ValidationError, match="REDIS_URL"):
        make_settings(
            web_concurrency=4, llm_max_concurrent_generations=2, llm_admission_backend="redis"
        )

    # Shared sqlite / redis backends decouple web_concurrency from GPU slots
    cfg_sqlite = make_settings(
        web_concurrency=4,
        llm_max_concurrent_generations=2,
        llm_admission_backend="sqlite",
        llm_admission_db_path=tmp_path / "admission.sqlite3",
    )
    assert cfg_sqlite.web_concurrency == 4

    cfg_redis = make_settings(
        web_concurrency=8,
        llm_max_concurrent_generations=2,
        llm_admission_backend="redis",
        redis_url="redis://intranet-redis:6379/0",
    )
    assert cfg_redis.web_concurrency == 8


@pytest.mark.anyio
async def test_shared_sqlite_admission_enforces_global_cap_across_workers(tmp_path: Path):
    db_path = tmp_path / "shared_admission.sqlite3"
    worker1 = SharedSqliteAdmission(db_path, max_in_flight=2, max_queue_depth=1, max_wait_seconds=1)
    worker2 = SharedSqliteAdmission(db_path, max_in_flight=2, max_queue_depth=1, max_wait_seconds=1)

    # Worker 1 claims 1 slot, Worker 2 claims 1 slot -> global 2/2 full
    lease1 = await worker1.acquire_async()
    lease2 = await worker2.acquire_async()
    assert worker1.snapshot().in_flight == 2

    # Worker 1 queues 1 waiter (fills global queue depth=1)
    queued_task = asyncio.create_task(worker1.acquire_async())
    await asyncio.sleep(0.06)
    assert worker2.snapshot().queue_depth == 1

    # Worker 2 sees global queue is full and rejects immediately
    with pytest.raises(InferenceOverloaded, match="queue is full"):
        await worker2.acquire_async()

    # Worker 2 releases its slot -> Worker 1's queued waiter claims it
    worker2.release(succeeded=True, latency_seconds=0.1, lease_id=lease2)
    lease3 = await asyncio.wait_for(queued_task, timeout=1.0)
    assert worker1.snapshot().in_flight == 2

    worker1.release(succeeded=True, latency_seconds=0.05, lease_id=lease1)
    worker1.release(succeeded=False, latency_seconds=0.02, lease_id=lease3)
    snap = worker2.snapshot()
    assert snap.in_flight == 0
    assert snap.completed == 2
    assert snap.failed == 1
    assert snap.rejected == 1


def test_shared_sqlite_admission_recovers_crashed_worker_lease_after_ttl(tmp_path: Path):
    db_path = tmp_path / "lease_expiry.sqlite3"
    crashed_worker = SharedSqliteAdmission(
        db_path, max_in_flight=1, max_queue_depth=0, max_wait_seconds=0, lease_ttl_seconds=0.05
    )
    healthy_worker = SharedSqliteAdmission(
        db_path, max_in_flight=1, max_queue_depth=0, max_wait_seconds=0, lease_ttl_seconds=5
    )

    # Crashed worker acquires slot and never releases it
    crashed_worker.acquire()
    assert healthy_worker.snapshot().in_flight == 1

    time.sleep(0.08)
    # Expired lease is purged automatically so healthy worker acquires cleanly
    lease = healthy_worker.acquire()
    assert healthy_worker.snapshot().in_flight == 1
    healthy_worker.release(succeeded=True, latency_seconds=0.01, lease_id=lease)
    assert healthy_worker.snapshot().in_flight == 0


def test_local_llm_client_with_sqlite_shared_admission(tmp_path: Path):
    db_path = tmp_path / "client_shared.sqlite3"
    cfg = make_settings(
        web_concurrency=4,
        llm_max_concurrent_generations=1,
        llm_max_queue_depth=0,
        llm_max_queue_wait_seconds=0,
        llm_admission_backend="sqlite",
        llm_admission_db_path=db_path,
    )

    def ok_handler(request: httpx.Request) -> httpx.Response:
        return httpx.Response(
            200,
            request=request,
            json={"model": "qwen2.5:1.5b", "choices": [{"message": {"content": "OK"}}]},
        )

    client_a = LocalLLMClient(cfg, client=httpx.Client(transport=httpx.MockTransport(ok_handler)))
    client_b = LocalLLMClient(cfg, client=httpx.Client(transport=httpx.MockTransport(ok_handler)))

    res = client_a.generate([ChatMessage(role="user", content="Hi")])
    assert res.content == "OK"
    assert client_b.metrics().completed == 1
    client_a.close()
    client_b.close()


class FakeRedisForAdmission:
    """In-memory test double implementing the sorted-set and hash ops used by RedisLeaseAdmission."""

    def __init__(self) -> None:
        self.zsets: dict[str, dict[str, float]] = {}
        self.hashes: dict[str, dict[str, str]] = {}

    def zremrangebyscore(self, key: str, min_score: Any, max_score: float) -> int:
        zset = self.zsets.setdefault(key, {})
        to_del = [member for member, score in zset.items() if score <= float(max_score)]
        for member in to_del:
            del zset[member]
        return len(to_del)

    def zcard(self, key: str) -> int:
        return len(self.zsets.get(key, {}))

    def zadd(self, key: str, mapping: dict[str, float]) -> int:
        zset = self.zsets.setdefault(key, {})
        zset.update(mapping)
        return len(mapping)

    def zrem(self, key: str, member: str) -> int:
        return 1 if self.zsets.get(key, {}).pop(member, None) is not None else 0

    def hincrby(self, key: str, field: str, amount: int) -> int:
        h = self.hashes.setdefault(key, {})
        val = int(h.get(field, 0)) + amount
        h[field] = str(val)
        return val

    def hincrbyfloat(self, key: str, field: str, amount: float) -> float:
        h = self.hashes.setdefault(key, {})
        val = float(h.get(field, 0.0)) + amount
        h[field] = str(val)
        return val

    def hgetall(self, key: str) -> dict[str, str]:
        return dict(self.hashes.get(key, {}))

    def eval(self, script: str, numkeys: int, *keys_and_args: Any) -> int:
        keys = keys_and_args[:numkeys]
        args = keys_and_args[numkeys:]
        if "ZADD" in script:
            inflight_key, metrics_key = keys
            now, ttl, max_inflight, lease_id = (
                float(args[0]),
                float(args[1]),
                int(args[2]),
                str(args[3]),
            )
            self.zremrangebyscore(inflight_key, "-inf", now)
            if self.zcard(inflight_key) < max_inflight:
                self.zadd(inflight_key, {lease_id: now + ttl})
                self.hincrby(metrics_key, "accepted", 1)
                return 1
            return 0
        inflight_key, metrics_key = keys
        lease_id, succeeded, latency = str(args[0]), int(args[1]), float(args[2])
        self.zrem(inflight_key, lease_id)
        self.hincrby(metrics_key, "completed" if succeeded == 1 else "failed", 1)
        self.hincrbyfloat(metrics_key, "total_latency_seconds", latency)
        return 1


def test_redis_lease_admission_shared_budget_and_metrics():
    fake_redis = FakeRedisForAdmission()
    worker_a = RedisLeaseAdmission(
        None, max_in_flight=1, max_queue_depth=1, max_wait_seconds=0, client=fake_redis
    )
    worker_b = RedisLeaseAdmission(
        None, max_in_flight=1, max_queue_depth=1, max_wait_seconds=0, client=fake_redis
    )

    lease = worker_a.acquire()
    assert worker_b.snapshot().in_flight == 1

    with pytest.raises(InferenceOverloaded):
        worker_b.acquire()

    worker_a.release(succeeded=True, latency_seconds=0.25, lease_id=lease)
    snap = worker_b.snapshot()
    assert snap.in_flight == 0
    assert snap.accepted == 1
    assert snap.completed == 1
    assert snap.rejected == 1
