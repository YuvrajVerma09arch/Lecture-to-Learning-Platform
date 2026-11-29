"""Service-to-service endpoints for the hosted LiveKit agent.

The agent runs in LiveKit's infrastructure and cannot read this process's
SQLite file. It asks for orientation *and* for grounding over HTTPS with a
bearer token; every request is scoped to the lecture's owner, which the API
put in the room metadata when it minted the token.
"""

from __future__ import annotations

import hmac
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException, Request
from pydantic import BaseModel, Field

from .. import db as db_mod
from ..config import get_settings
from ..logging_setup import get_logger
from ..retrieval import fts, rerank
from .chat import MAX_CONTEXT_SEGMENTS, MIN_SCORE

log = get_logger(__name__)

router = APIRouter(prefix="/api/internal", tags=["internal"])


def _require_service_token(request: Request) -> None:
    settings = get_settings()
    if not settings.agent_api_token:
        raise HTTPException(status_code=503, detail="Agent API is not configured")
    supplied = request.headers.get("authorization", "")
    if not hmac.compare_digest(supplied, f"Bearer {settings.agent_api_token}"):
        raise HTTPException(status_code=401, detail="Invalid service token")


@router.get("/lectures/{lecture_id}/context")
async def lecture_context(
    lecture_id: str,
    request: Request,
    owner_id: str = "",
    _token: None = Depends(_require_service_token),  # noqa: B008
) -> dict[str, Any]:
    """Title, summary and notes document for one owned lecture."""
    with db_mod.get_conn() as conn:
        if db_mod.owned_lecture(conn, lecture_id, owner_id) is None:
            raise HTTPException(status_code=404, detail="No such lecture")
        row = conn.execute(
            "SELECT l.title, n.summary, n.document "
            "FROM lectures l LEFT JOIN notes n ON n.lecture_id = l.id "
            "WHERE l.id = ? AND l.owner_id = ?",
            (lecture_id, owner_id),
        ).fetchone()
    if row is None:
        raise HTTPException(status_code=404, detail="No such lecture")
    return {
        "title": row["title"] or "",
        "summary": row["summary"] or "",
        "document": row["document"] or "",
    }


class GroundRequest(BaseModel):
    """A lookup request from the hosted voice agent."""

    lecture_id: str = Field(min_length=1, max_length=64)
    owner_id: str = Field(min_length=1, max_length=128)
    question: str = Field(min_length=1, max_length=2000)


@router.post("/ground")
async def ground(
    request: GroundRequest,
    _token: None = Depends(_require_service_token),  # noqa: B008
) -> dict[str, Any]:
    """Run the same retrieval + rerank as the chat API, on the agent's behalf.

    This is the hosted agent's only way to search a lecture: its container
    has no copy of the SQLite corpus. Ownership is enforced here with the
    same ``owned_lecture`` helper the user-facing endpoints use, so a
    caller cannot search a lecture with a forged owner id.
    """
    started = time.monotonic()
    with db_mod.get_conn() as conn:
        if db_mod.owned_lecture(conn, request.lecture_id, request.owner_id) is None:
            raise HTTPException(status_code=404, detail="No such lecture")
        candidates = await fts.hybrid_search(
            conn,
            request.question,
            lecture_id=request.lecture_id,
            owner_id=request.owner_id,
        )

    candidates = fts.merge_adjacent(candidates)[:MAX_CONTEXT_SEGMENTS]
    if not fts.looks_answerable(candidates, min_score=MIN_SCORE):
        log.info(
            "agent ground abstained before the model",
            extra={
                "lecture_id": request.lecture_id,
                "question_length": len(request.question),
                "elapsed_ms": round((time.monotonic() - started) * 1000),
            },
        )
        return {
            "covered": False,
            "answer": "",
            "note": "No relevant lecture segments were found for this question.",
            "retrieval_ms": round((time.monotonic() - started) * 1000),
        }

    answer = await rerank.answer_grounded(request.question, candidates)
    return {
        "covered": answer.covered,
        "answer": answer.answer,
        "cited_segments": answer.cited_segments,
        "source_texts": [s.text for s in answer.retrieved],
        "note": answer.note,
        "retrieval_ms": round((time.monotonic() - started) * 1000),
    }
