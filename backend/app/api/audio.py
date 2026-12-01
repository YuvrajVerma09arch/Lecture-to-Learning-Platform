"""Replay the original audio behind a timestamped note or citation.

The upload temp copy is deleted after processing, but the ingest cache
keeps the source audio for as long as the lecture references it. This
router serves that cached copy to the lecture's owner only, confined to
the configured cache root. Range requests are supported by FileResponse,
so a browser can seek straight to the cited moment.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import FileResponse

from .. import db as db_mod
from ..config import get_settings
from ..logging_setup import get_logger
from .auth import require_user

log = get_logger(__name__)
router = APIRouter(prefix="/api/lectures", tags=["audio"])

_AUDIO_SUFFIXES = {".mp3", ".wav", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".webm", ".mp4"}


@router.get("/{lecture_id}/audio")
async def lecture_audio(
    lecture_id: str,
    user: dict[str, Any] = Depends(require_user),  # noqa: B008
) -> FileResponse:
    """Stream the cached original recording for one owned lecture."""
    settings = get_settings()
    root = Path(settings.cache_dir).resolve() / "ingest"

    with db_mod.get_conn() as conn:
        lecture = db_mod.owned_lecture(conn, lecture_id, user["id"])
        if lecture is None:
            raise HTTPException(status_code=404, detail="No such lecture")
        row = conn.execute(
            "SELECT source_path FROM transcripts WHERE source_hash=? LIMIT 1",
            (lecture["content_hash"],),
        ).fetchone()

    if row is None:
        raise HTTPException(
            status_code=404, detail="The original recording is no longer cached."
        )

    try:
        candidate = Path(row["source_path"]).resolve()
        # Confinement: a DB value is not a safe path by itself. The file must
        # live directly under the configured ingest cache root.
        if candidate.parent != root and root not in candidate.parents:
            raise ValueError("path outside the ingest cache")
        if not candidate.is_file() or candidate.suffix.lower() not in _AUDIO_SUFFIXES:
            raise ValueError("cached audio is missing")
    except (OSError, ValueError):
        log.warning(
            "lecture audio unavailable",
            extra={"lecture_id": lecture_id, "reason": "cached file not found or unsafe"},
        )
        raise HTTPException(
            status_code=404, detail="The original recording is no longer cached."
        ) from None

    media = {
        ".mp3": "audio/mpeg",
        ".wav": "audio/wav",
        ".m4a": "audio/mp4",
        ".aac": "audio/aac",
        ".flac": "audio/flac",
        ".ogg": "audio/ogg",
        ".opus": "audio/ogg",
        ".webm": "audio/webm",
        ".mp4": "audio/mp4",
    }.get(candidate.suffix.lower(), "application/octet-stream")
    return FileResponse(candidate, media_type=media)
