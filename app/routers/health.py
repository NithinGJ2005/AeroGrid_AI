"""Operational health and internal Prometheus metrics router."""

from __future__ import annotations

from fastapi import APIRouter, Request, Response, status
from fastapi.responses import JSONResponse

from app.metrics import PROMETHEUS_AVAILABLE, render_metrics
from app.schemas import ErrorResponse, HealthResponse

router = APIRouter(tags=["operations"])


@router.get("/health/live", response_model=HealthResponse)
async def liveness(request: Request) -> HealthResponse:
    return HealthResponse(status="alive", request_id=request.state.request_id)


@router.get("/health/ready", response_model=HealthResponse)
async def readiness(request: Request):
    if not getattr(request.app.state, "ready", False):
        return JSONResponse(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            content=ErrorResponse(
                error="not_ready",
                message="The service is not ready.",
                request_id=request.state.request_id,
            ).model_dump(),
        )
    return HealthResponse(status="ready", request_id=request.state.request_id)


@router.get("/metrics", include_in_schema=False)
async def prometheus_metrics() -> Response:
    """Internal Prometheus scrape endpoint (must be blocked externally at Nginx)."""
    if not PROMETHEUS_AVAILABLE:
        return Response(
            content="# prometheus-client optional extra not installed\n",
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            media_type="text/plain; charset=utf-8",
        )
    payload, content_type = render_metrics()
    return Response(content=payload, media_type=content_type)
