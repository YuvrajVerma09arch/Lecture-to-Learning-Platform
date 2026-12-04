"""The notes API: upload, list, and read.

The upload endpoint runs the pipeline in the background and reports
progress, so a 45-minute lecture does not hold an HTTP request open for
six minutes. The job state lives in the database, so a browser reload
does not lose it.
"""

from __future__ import annotations

import asyncio
import tempfile
import time
from pathlib import Path
from typing import Any

from fastapi import (
    APIRouter,
    BackgroundTasks,
    Depends,
    File,
    Form,
    HTTPException,
    UploadFile,
)

from .. import db as db_mod
from ..config import get_settings
from ..logging_setup import get_logger
from ..pipeline import ingest as ingest_mod
from ..pipeline import orchestrator
from .auth import require_user

log = get_logger(__name__)

router = APIRouter(prefix="/api/lectures", tags=["lectures"])

#: Uploads are written here and removed once the pipeline has read them.
UPLOAD_DIR = Path(tempfile.gettempdir()) / "gnani-lecture-uploads"

#: Extensions the upload endpoint accepts. The pipeline validates the
#: file properly; this is the cheap first gate.
ALLOWED_SUFFIXES = {".wav", ".mp3", ".mp4", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".webm", ".amr"}


def _serialize_lecture(row: Any) -> dict[str, Any]:
    return {
        "id": row["id"],
        "title": row["title"],
        "original_filename": row["original_filename"],
        "audio_seconds": row["audio_seconds"],
        "language_code": row["language_code"],
        "status": row["status"],
        "failed_stage": row["failed_stage"],
        "failure_reason": row["failure_reason"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
    }


@router.post("/upload")
async def upload_lecture(
    background: BackgroundTasks,
    file: UploadFile = File(...),  # noqa: B008 - FastAPI dependency
    title: str = Form(...),
    language_code: str = Form("en-IN"),
    user: dict[str, Any] = Depends(require_user),  # noqa: B008 - FastAPI dependency
) -> dict[str, Any]:
    """Accept a lecture recording and start the pipeline.

    Returns immediately with the lecture id. Poll
    ``GET /api/lectures/{id}`` for the status.
    """
    settings = get_settings()
    if not settings.has_transcription_provider():
        raise HTTPException(
            status_code=503,
            detail="No transcription provider is configured. Set ELEVENLABS_API_KEY.",
        )

    # A quota on owned rows, checked before any bytes are written. Re-uploads
    # are safe: the pipeline reuses the lecture with the same source hash.
    if settings.max_lectures_per_user > 0 and not settings.is_admin(user.get("email", "")):
        with db_mod.get_conn() as conn:
            owned = conn.execute(
                "SELECT COUNT(*) FROM lectures WHERE owner_id=?", (user["id"],)
            ).fetchone()[0]
        if owned >= settings.max_lectures_per_user:
            raise HTTPException(
                status_code=429,
                detail=(
                    f"Lecture quota reached ({owned}/{settings.max_lectures_per_user}). "
                    "Delete a lecture before uploading another."
                ),
            )

    suffix = Path(file.filename or "").suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise HTTPException(
            status_code=400,
            detail=f"Unsupported file type '{suffix or file.filename}'. "
            f"Supported: {', '.join(sorted(ALLOWED_SUFFIXES))}.",
        )

    UPLOAD_DIR.mkdir(parents=True, exist_ok=True)
    # A unique name per upload: two students can upload the same
    # filename at the same time.
    stem = f"{int(time.time() * 1000)}-{abs(hash(file.filename or '')) % 100000}"
    target = UPLOAD_DIR / f"{stem}{suffix}"

    size = 0
    try:
        with target.open("wb") as out:
            while chunk := await file.read(1024 * 1024):
                size += len(chunk)
                if size > settings.max_upload_bytes:
                    raise HTTPException(
                        status_code=413,
                        detail=f"File is too large. The limit is "
                        f"{settings.max_upload_bytes // (1024 * 1024)} MB.",
                    )
                out.write(chunk)
    except HTTPException:
        target.unlink(missing_ok=True)
        raise
    finally:
        await file.close()

    if size == 0:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=400, detail="The uploaded file is empty.")

    # Prove the upload is decodable audio and long enough to be a lecture
    # before queueing it: a garbage file should fail here, in the request,
    # with a real HTTP status -- not minutes later as a pipeline error.
    #
    # The check shells out to ffprobe, which blocks for tens of
    # milliseconds and up to a minute on a pathological file. It runs in a
    # worker thread so one slow upload cannot stall every other request on
    # the event loop.
    try:
        await asyncio.to_thread(ingest_mod.validate_upload, target)
    except ingest_mod.IngestError as exc:
        target.unlink(missing_ok=True)
        raise HTTPException(status_code=exc.status_code, detail=str(exc)) from exc

    # Create the lecture row in the request, before returning. Previously the
    # row appeared only when the background pipeline reached its INSERT, so a
    # reload in that window showed an empty list and the upload vanished.
    # Re-uploading the same audio reuses the owner's existing row, matching
    # the pipeline's deduplication rule.
    source_hash = ingest_mod.content_hash(target)
    media = ingest_mod.probe_media(target)
    with db_mod.get_conn() as conn:
        existing = conn.execute(
            "SELECT id FROM lectures WHERE content_hash=? AND language_code=? "
            "AND owner_id=? ORDER BY created_at LIMIT 1",
            (source_hash, language_code, user["id"]),
        ).fetchone()
        lecture_id = existing["id"] if existing is not None else db_mod.new_id("lec")
        if existing is None:
            conn.execute(
                "INSERT INTO lectures (id, title, original_filename, content_hash, "
                "audio_seconds, language_code, status, owner_id, created_at, updated_at) "
                "VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    lecture_id,
                    title,
                    target.name,
                    source_hash,
                    media.duration_seconds,
                    language_code,
                    db_mod.STATUS_UPLOADED,
                    user["id"],
                    db_mod.now(),
                    db_mod.now(),
                ),
            )
        else:
            conn.execute(
                "UPDATE lectures SET title=?, status=?, updated_at=? WHERE id=?",
                (title, db_mod.STATUS_UPLOADED, db_mod.now(), lecture_id),
            )

    log.info(
        "lecture upload accepted",
        extra={
            "size_bytes": size,
            "language_code": language_code,
            "title": title[:120],
            "lecture_id": lecture_id,
        },
    )

    background.add_task(
        _run_pipeline,
        target,
        title,
        language_code,
        user["id"],
        settings.is_admin(user.get("email", "")),
        lecture_id,
    )
    return {
        "status": "accepted",
        "lecture_id": lecture_id,
        "filename": target.name,
        "size_bytes": size,
    }


def _run_pipeline(
    path: Path,
    title: str,
    language_code: str,
    owner_id: str,
    quota_exempt: bool = False,
    lecture_id: str | None = None,
) -> None:
    """Run the pipeline off the request thread."""
    from ..logging_setup import configure_logging

    configure_logging("INFO")

    async def go() -> None:
        try:
            result = await orchestrator.run_notes_pipeline(
                path,
                title=title,
                language_code=language_code,
                owner_id=owner_id,
                quota_exempt=quota_exempt,
                lecture_id=lecture_id,
            )
            log.info(
                "lecture processed",
                extra={
                    "lecture_id": result.lecture_id,
                    "cached": result.cached,
                    "elapsed_seconds": round(result.elapsed_seconds, 1),
                },
            )
        except Exception as exc:  # noqa: BLE001
            log.error("lecture pipeline failed", extra={"error": str(exc)[:300]})
        finally:
            path.unlink(missing_ok=True)

    try:
        asyncio.run(go())
    except Exception as exc:  # noqa: BLE001
        log.error("could not start the pipeline", extra={"error": str(exc)[:300]})
        path.unlink(missing_ok=True)


@router.get("")
async def list_lectures(
    user: dict[str, Any] = Depends(require_user),  # noqa: B008 - FastAPI dependency
) -> dict[str, Any]:
    with db_mod.get_conn() as conn:
        rows = conn.execute(
            "SELECT * FROM lectures WHERE owner_id=? ORDER BY created_at DESC LIMIT 100",
            (user["id"],),
        ).fetchall()
    return {"lectures": [_serialize_lecture(r) for r in rows]}


@router.get("/{lecture_id}")
async def get_lecture(
    lecture_id: str,
    user: dict[str, Any] = Depends(require_user),  # noqa: B008 - FastAPI dependency
) -> dict[str, Any]:
    with db_mod.get_conn() as conn:
        row = db_mod.owned_lecture(conn, lecture_id, user["id"])
        if row is None:
            raise HTTPException(status_code=404, detail="No such lecture")
        stages = db_mod.get_stage_states(conn, lecture_id)
        segments = conn.execute(
            "SELECT COUNT(*) AS n, SUM(visual_dependent) AS v FROM segments "
            "WHERE lecture_id=?",
            (lecture_id,),
        ).fetchone()
        usage = conn.execute(
            "SELECT kind, estimated, actual_seconds FROM credit_usage ORDER BY id DESC LIMIT 5"
        ).fetchall()

    payload = _serialize_lecture(row)
    payload["stages"] = stages
    payload["segment_count"] = segments["n"] or 0
    payload["visual_dependent_count"] = segments["v"] or 0
    payload["recent_credit_usage"] = [
        {
            "kind": u["kind"],
            "estimated": u["estimated"],
            "actual_seconds": u["actual_seconds"],
        }
        for u in usage
    ]
    return payload


@router.get("/{lecture_id}/notes")
async def get_notes(
    lecture_id: str,
    user: dict[str, Any] = Depends(require_user),  # noqa: B008 - FastAPI dependency
) -> dict[str, Any]:
    """The merged notes document, plus the source segments."""
    with db_mod.get_conn() as conn:
        lecture = db_mod.owned_lecture(conn, lecture_id, user["id"])
        if lecture is None:
            raise HTTPException(status_code=404, detail="No such lecture")
        note = conn.execute(
            "SELECT document, summary, created_at FROM notes WHERE lecture_id=?",
            (lecture_id,),
        ).fetchone()
        segments = conn.execute(
            "SELECT seq, start_seconds, end_seconds, text, visual_dependent "
            "FROM segments WHERE lecture_id=? ORDER BY seq",
            (lecture_id,),
        ).fetchall()

    return {
        "lecture_id": lecture_id,
        "title": lecture["title"],
        "status": lecture["status"],
        "document": note["document"] if note else None,
        "summary": note["summary"] if note else "",
        "segments": [
            {
                "seq": s["seq"],
                "start_seconds": s["start_seconds"],
                "end_seconds": s["end_seconds"],
                "text": s["text"],
                "visual_dependent": bool(s["visual_dependent"]),
            }
            for s in segments
        ],
    }
