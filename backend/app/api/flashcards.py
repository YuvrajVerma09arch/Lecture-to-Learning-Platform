"""Flashcards and spaced repetition.

The scheduling is deliberately simple and deterministic: an SM-2 style
interval, with a fixed ease per card, so a test can assert the exact
next due date. The brief asks for "basic spaced repetition", and
anything cleverer would be harder to trust than to use.
"""

from __future__ import annotations

import json
import time
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel, Field

from .. import db as db_mod
from ..logging_setup import get_logger
from .auth import require_user

log = get_logger(__name__)

router = APIRouter(prefix="/api/flashcards", tags=["flashcards"])

#: The starting ease factor, as in SM-2.
DEFAULT_EASE = 2.5
#: The first interval, in days.
FIRST_INTERVAL_DAYS = 1.0
#: The second interval, in days.
SECOND_INTERVAL_DAYS = 6.0


@router.post("/lecture/{lecture_id}")
async def generate_for_lecture(
    lecture_id: str,
    count: int = 20,
    user: dict[str, Any] = Depends(require_user),  # noqa: B008 - FastAPI dependency
) -> dict[str, Any]:
    """Generate flashcards for a lecture and store them.

    Generation is idempotent: a card whose question already exists is not
    added again, so running this twice does not duplicate anything.
    """
    from ..pipeline import flashcards as cards_mod

    with db_mod.get_conn() as conn:
        if db_mod.owned_lecture(conn, lecture_id, user["id"]) is None:
            raise HTTPException(status_code=404, detail="No such lecture")

        try:
            cards = await cards_mod.generate_flashcards(conn, lecture_id, count=count)
        except Exception as exc:  # noqa: BLE001
            log.error(
                "flashcard generation failed",
                extra={"lecture_id": lecture_id, "error": str(exc)[:200]},
            )
            raise HTTPException(
                status_code=502,
                detail="Could not generate flashcards from this lecture.",
            ) from exc

        added = cards_mod.store_flashcards(conn, lecture_id, cards)
        total = conn.execute(
            "SELECT COUNT(*) FROM flashcards WHERE lecture_id=?", (lecture_id,)
        ).fetchone()[0]

    return {
        "lecture_id": lecture_id,
        "generated": len(cards),
        "added": added,
        "total": total,
    }


class ReviewRequest(BaseModel):
    #: The grade the student gave themselves, as in SM-2.
    #: 0-2 means they got it wrong, 3-5 means they got it right.
    quality: int = Field(ge=0, le=5)


def schedule(repetitions: int, ease: float, quality: int, interval_days: float) -> tuple[int, float, float]:
    """The next review state.

    Returns ``(repetitions, ease, interval_days)``. Pure, so it can be
    tested against a fake clock.

    The rule is SM-2's, with one simplification: a wrong answer resets
    the repetitions and the interval, which is what a student revising
    for an exam needs.
    """
    if quality < 3:
        return 0, max(ease - 0.2, 1.3), FIRST_INTERVAL_DAYS

    ease = max(ease + (0.1 - (5 - quality) * (0.08 + (5 - quality) * 0.02)), 1.3)
    repetitions += 1
    if repetitions == 1:
        interval = FIRST_INTERVAL_DAYS
    elif repetitions == 2:
        interval = SECOND_INTERVAL_DAYS
    else:
        interval = round(interval_days * ease, 2)
    return repetitions, round(ease, 2), interval


@router.get("")
async def list_cards(
    lecture_id: str | None = None,
    due_only: bool = False,
    user: dict[str, Any] = Depends(require_user),  # noqa: B008 - FastAPI dependency
) -> dict[str, Any]:
    with db_mod.get_conn() as conn:
        if lecture_id and db_mod.owned_lecture(conn, lecture_id, user["id"]) is None:
            raise HTTPException(status_code=404, detail="No such lecture")

        # Scoped through the lecture's owner: without it, the deck view
        # with no lecture id would show every student's cards.
        sql = (
            "SELECT f.*, l.title AS lecture_title FROM flashcards f "
            "JOIN lectures l ON l.id = f.lecture_id WHERE l.owner_id = ?"
        )
        params: list[Any] = [user["id"]]
        if lecture_id:
            sql += " AND f.lecture_id = ?"
            params.append(lecture_id)
        sql += " ORDER BY f.id"
        cards = conn.execute(sql, params).fetchall()

        # Only the reviews for the cards being returned. Selecting the whole
        # table would read every student's review rows to decorate one
        # deck, and its cost grows with the number of users, not the size
        # of the deck.
        if cards:
            placeholders = ",".join("?" for _ in cards)
            reviews = {
                r["flashcard_id"]: r
                for r in conn.execute(
                    f"SELECT * FROM flashcard_reviews "  # noqa: S608 - only placeholders interpolated
                    f"WHERE flashcard_id IN ({placeholders})",
                    [card["id"] for card in cards],
                ).fetchall()
            }
        else:
            reviews = {}

    now = time.time()
    out: list[dict[str, Any]] = []
    for card in cards:
        review = reviews.get(card["id"])
        due_at = review["due_at"] if review else now
        out.append(
            {
                "id": card["id"],
                "lecture_id": card["lecture_id"],
                "lecture_title": card["lecture_title"],
                "question": card["question"],
                "answer": card["answer"],
                # Provenance: the exact moments this card came from, so a
                # mixed queue can jump to the source lecture and timestamp.
                "segment_ids": json.loads(card["segment_ids"] or "[]"),
                "due_at": due_at,
                "is_due": due_at <= now,
                "repetitions": review["repetitions"] if review else 0,
                "lapses": review["lapses"] if review else 0,
                "ease": review["ease"] if review else DEFAULT_EASE,
            }
        )

    if due_only:
        out = [c for c in out if c["is_due"]]
    return {"cards": out, "count": len(out)}


@router.post("/{card_id}/review")
async def review_card(
    card_id: str,
    request: ReviewRequest,
    user: dict[str, Any] = Depends(require_user),  # noqa: B008 - FastAPI dependency
) -> dict[str, Any]:
    """Record a review and schedule the next one."""
    with db_mod.get_conn() as conn:
        card = conn.execute(
            """SELECT f.* FROM flashcards f
               JOIN lectures l ON l.id = f.lecture_id
               WHERE f.id = ? AND l.owner_id = ?""",
            (card_id, user["id"]),
        ).fetchone()
        if card is None:
            raise HTTPException(status_code=404, detail="No such flashcard")

        review = conn.execute(
            "SELECT * FROM flashcard_reviews WHERE flashcard_id=?", (card_id,)
        ).fetchone()

        repetitions = review["repetitions"] if review else 0
        ease = review["ease"] if review else DEFAULT_EASE
        interval = review["interval_days"] if review else 0.0

        new_reps, new_ease, new_interval = schedule(
            repetitions, ease, request.quality, interval
        )
        due_at = time.time() + new_interval * 24 * 3600
        # Compute lapses in Python so a first "Again" counts too. The old
        # SQL applied the increment only in ON CONFLICT, so the very first
        # wrong answer was recorded as zero misses.
        new_lapses = (review["lapses"] if review else 0) + (
            1 if request.quality < 3 else 0
        )

        conn.execute(
            """INSERT INTO flashcard_reviews
                 (flashcard_id, ease, interval_days, repetitions, lapses, due_at, last_reviewed_at)
               VALUES (?,?,?,?,?,?,?)
               ON CONFLICT(flashcard_id) DO UPDATE SET
                 ease=excluded.ease, interval_days=excluded.interval_days,
                 repetitions=excluded.repetitions, lapses=excluded.lapses,
                 due_at=excluded.due_at, last_reviewed_at=excluded.last_reviewed_at""",
            (
                card_id,
                new_ease,
                new_interval,
                new_reps,
                new_lapses,
                due_at,
                time.time(),
            ),
        )
        conn.commit()

    return {
        "id": card_id,
        "repetitions": new_reps,
        "ease": new_ease,
        "interval_days": new_interval,
        "due_at": due_at,
    }
