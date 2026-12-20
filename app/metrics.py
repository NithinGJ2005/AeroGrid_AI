"""Low-cardinality Prometheus metrics for AeroGrid AI.

Never attach raw URLs, user subjects, document titles, or query strings as metric labels.
Supports multi-worker mode when PROMETHEUS_MULTIPROC_DIR is configured.
"""

from __future__ import annotations

import os
from typing import Any

try:
    from prometheus_client import (  # type: ignore[import-not-found]
        CONTENT_TYPE_LATEST,
        CollectorRegistry,
        Counter,
        Gauge,
        Histogram,
        generate_latest,
        multiprocess,
    )

    PROMETHEUS_AVAILABLE = True
except ImportError:  # pragma: no cover - optional dependency
    PROMETHEUS_AVAILABLE = False
    CONTENT_TYPE_LATEST = "text/plain; version=0.0.4; charset=utf-8"

if PROMETHEUS_AVAILABLE:
    HTTP_REQUESTS_TOTAL = Counter(
        "aerogrid_http_requests_total",
        "Total HTTP requests by method, normalized route template, and status class.",
        ["method", "route_template", "status_class"],
    )
    HTTP_REQUEST_DURATION_SECONDS = Histogram(
        "aerogrid_http_request_duration_seconds",
        "HTTP request duration in seconds.",
        ["method", "route_template"],
    )
    RAG_STAGE_DURATION_SECONDS = Histogram(
        "aerogrid_rag_stage_duration_seconds",
        "RAG stage latency in seconds (embed, dense, fts, rrf, total).",
        ["stage"],
    )
    CACHE_REQUESTS_TOTAL = Counter(
        "aerogrid_cache_requests_total",
        "Cache lookups by namespace (emb, rag, sql) and outcome (hit, miss, bypass, error).",
        ["namespace", "outcome"],
    )
    LLM_ADMISSION_IN_FLIGHT = Gauge(
        "aerogrid_llm_admission_in_flight",
        "Active LLM generations currently holding admission leases.",
        multiprocess_mode="livesum",
    )
    LLM_ADMISSION_WAIT_SECONDS = Histogram(
        "aerogrid_llm_admission_wait_seconds",
        "Wait time in seconds to acquire an LLM admission lease.",
    )
    DB_POOL_CHECKED_OUT = Gauge(
        "aerogrid_db_pool_checked_out",
        "PostgreSQL pool connections currently checked out.",
        ["pool"],
        multiprocess_mode="livesum",
    )
    INGESTION_JOBS_TOTAL = Counter(
        "aerogrid_ingestion_jobs_total",
        "Document ingestion job transitions by status.",
        ["status"],
    )
else:  # pragma: no cover
    HTTP_REQUESTS_TOTAL = None
    HTTP_REQUEST_DURATION_SECONDS = None
    RAG_STAGE_DURATION_SECONDS = None
    CACHE_REQUESTS_TOTAL = None
    LLM_ADMISSION_IN_FLIGHT = None
    LLM_ADMISSION_WAIT_SECONDS = None
    DB_POOL_CHECKED_OUT = None
    INGESTION_JOBS_TOTAL = None


def render_metrics() -> tuple[bytes, str]:
    """Render Prometheus exposition bytes, using MultiProcessCollector when configured."""
    if not PROMETHEUS_AVAILABLE:
        raise RuntimeError("prometheus-client is not installed")
    if os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        registry = CollectorRegistry()
        multiprocess.MultiProcessCollector(registry)
        return generate_latest(registry), CONTENT_TYPE_LATEST
    return generate_latest(), CONTENT_TYPE_LATEST


def record_cache_outcome(namespace: str, outcome: str) -> None:
    """Safely record a bounded cache lookup outcome without failing the request."""
    if CACHE_REQUESTS_TOTAL is not None:
        CACHE_REQUESTS_TOTAL.labels(namespace=namespace, outcome=outcome).inc()


def mark_worker_dead(pid: int) -> None:
    """Cleanup multiprocess Prometheus shards on worker shutdown."""
    if PROMETHEUS_AVAILABLE and os.environ.get("PROMETHEUS_MULTIPROC_DIR"):
        try:
            multiprocess.mark_process_dead(pid)
        except Exception:
            pass


def metrics_snapshot(app_state: Any) -> dict[str, Any]:
    """Lightweight JSON summary when Prometheus is not installed."""
    return {
        "prometheus_available": PROMETHEUS_AVAILABLE,
        "ready": bool(getattr(app_state, "ready", False)),
    }
