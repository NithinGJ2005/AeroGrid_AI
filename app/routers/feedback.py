"""Message thumbs-up/down feedback router feeding the real-world RAG evaluation loop."""

from __future__ import annotations

import json
from typing import Any, Literal

from fastapi import APIRouter, Depends, HTTPException, Request, status
from pydantic import BaseModel, Field
from sqlalchemy import text

from app.auth.service import Identity
from app.security import current_identity

router = APIRouter(prefix="/api/v1/chat", tags=["feedback"])


class FeedbackRequest(BaseModel):
    rating: Literal["up", "down"]
    reason_code: Literal[
        "hallucination",
        "stale_source",
        "missing_doc",
        "wrong_tool",
        "wrong_access",
        "helpful",
    ] | None = None
    note: str = Field(default="", max_length=1000)
    chunk_ids: list[str] = Field(default_factory=list, max_length=25)


@router.post("/messages/{message_id}/feedback", status_code=status.HTTP_201_CREATED)
async def submit_feedback(
    message_id: str,
    body: FeedbackRequest,
    request: Request,
    identity: Identity = Depends(current_identity),
) -> dict[str, Any]:
    """Persist structured employee feedback on an assistant message for eval triage."""
    db_pool = getattr(request.app.state, "db_pool", None)
    if db_pool is None:
        raise HTTPException(status_code=status.HTTP_503_SERVICE_UNAVAILABLE, detail="Database unavailable")
    with db_pool.sync_engine.begin() as conn:
        row = conn.execute(
            text(
                """
                INSERT INTO message_feedback (message_id, user_sub, rating, reason_code, note, chunk_ids_json)
                VALUES (:mid, :sub, :rating, :reason, :note, CAST(:chunks AS jsonb))
                RETURNING feedback_id
                """
            ),
            {
                "mid": message_id[:128],
                "sub": identity.subject,
                "rating": body.rating,
                "reason": body.reason_code,
                "note": body.note.strip(),
                "chunks": json.dumps(body.chunk_ids),
            },
        ).fetchone()
    return {"feedback_id": int(row[0]) if row else None, "status": "recorded"}
