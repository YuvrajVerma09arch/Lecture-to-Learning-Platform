"""Lecture ingestion: validation, transcoding, and silence-aware chunking.

Gnani's batch API accepts at most 10 MB per file. A 45-minute lecture is
~42 MB at 128 kbps, so chunking is not an optimisation here, it is a
requirement.

Two decisions matter for correctness:

1. **Transcode to 16 kHz mono MP3.** Prisma is a *telephonic* model, so
   16 kHz mono is not a downgrade -- it is the input distribution the model
   was trained on. It also cuts the byte size roughly fourfold, which
   reduces the number of chunks and therefore the number of chunk
   boundaries where sentences could break.

2. **Cut on silence, not on time.** A fixed-duration cut can land in the
   middle of a sentence. We locate the quietest point near each target
   boundary and cut there, so a chunk boundary is far more likely to fall
   between sentences.
"""

from __future__ import annotations

import hashlib
import json
import re
import shutil
import subprocess
import tempfile
from dataclasses import dataclass, field
from pathlib import Path

from ..config import get_settings
from ..logging_setup import get_logger

log = get_logger(__name__)

ALLOWED_SUFFIXES = {".wav", ".mp3", ".mp4", ".m4a", ".aac", ".flac", ".ogg", ".opus", ".webm", ".amr"}
# Gnani's documented batch-STT formats.
GNANI_SUPPORTED_SUFFIXES = {
    ".wav", ".mp3", ".mp4", ".flac", ".ogg", ".opus", ".m4a", ".aac", ".webm", ".amr",
}

# Gnani's documented limit on files per batch job.
MAX_FILES_PER_JOB = 100

# Magic-byte signatures for container sniffing. We do not rely on the
# filename extension alone.
_MAGIC = [
    (b"RIFF", ".wav"),
    (b"ID3", ".mp3"),
    (b"\xff\xfb", ".mp3"),
    (b"\xff\xf3", ".mp3"),
    (b"\xff\xf2", ".mp3"),
    (b"OggS", ".ogg"),
    (b"fLaC", ".flac"),
    (b"\x1a\x45\xdf\xa3", ".webm"),
    (b"\x00\x00\x00\x18ftyp", ".m4a"),
    (b"\x00\x00\x00\x20ftyp", ".m4a"),
    (b"\x00\x00\x00\x28ftyp", ".m4a"),
]


class IngestError(Exception):
    """Raised when a file cannot be accepted. The message is user-facing.

    ``status_code`` is the HTTP status the upload endpoint should answer
    with: 400 for anything the user should fix (empty, too short, wrong
    type), 415 for content that is not decodable audio at all, and 503
    when the server itself cannot validate (ffprobe missing).
    """

    def __init__(self, message: str, status_code: int = 400) -> None:
        super().__init__(message)
        self.status_code = status_code


@dataclass
class MediaInfo:
    duration_seconds: float
    sample_rate: int
    channels: int
    codec: str
    size_bytes: int
    detected_suffix: str


@dataclass
class Chunk:
    """One chunk of the source audio, ready to upload."""

    index: int
    path: Path
    start_seconds: float
    duration_seconds: float
    size_bytes: int
    # Set when the cut point was moved to a silence rather than landing on
    # the exact target boundary.
    cut_at_silence: bool = False
    silence_score: float | None = None

    @property
    def end_seconds(self) -> float:
        return self.start_seconds + self.duration_seconds


@dataclass
class IngestResult:
    content_hash: str
    source_path: Path
    media: MediaInfo
    chunks: list[Chunk] = field(default_factory=list)
    transcript_audio_path: Path | None = None

    @property
    def total_chunk_seconds(self) -> float:
        return sum(c.duration_seconds for c in self.chunks)


# --------------------------------------------------------------------------
# Validation
# --------------------------------------------------------------------------


def detect_suffix(path: Path) -> str | None:
    """Sniff the container from magic bytes, falling back to the extension."""
    try:
        with path.open("rb") as fh:
            head = fh.read(64)
    except OSError:
        return None

    for magic, suffix in _MAGIC:
        if head.startswith(magic):
            return suffix
    # mp4/m4a share the ftyp box at a variable offset.
    if len(head) >= 12 and head[4:8] == b"ftyp":
        return ".m4a"
    return path.suffix.lower() or None


def probe_media(path: Path) -> MediaInfo:
    """Run ffprobe and return media facts. Raises IngestError on bad media."""
    if not shutil.which("ffprobe"):
        raise IngestError("ffprobe is not available on this system", status_code=503)

    cmd = [
        "ffprobe", "-v", "error", "-print_format", "json",
        "-show_format", "-show_streams", str(path),
    ]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    except subprocess.TimeoutExpired as exc:
        raise IngestError("Reading the audio file timed out") from exc

    if proc.returncode != 0:
        raise IngestError("The file is not readable as audio", status_code=415)

    try:
        info = json.loads(proc.stdout)
    except json.JSONDecodeError as exc:
        raise IngestError("Could not interpret the audio file", status_code=415) from exc

    audio_streams = [s for s in info.get("streams", []) if s.get("codec_type") == "audio"]
    if not audio_streams:
        raise IngestError("The file contains no audio track", status_code=415)

    stream = audio_streams[0]
    duration = float(info.get("format", {}).get("duration") or stream.get("duration") or 0.0)
    if duration <= 0:
        raise IngestError("The audio duration could not be determined", status_code=415)

    settings = get_settings()
    size = path.stat().st_size
    if size > settings.max_upload_bytes:
        raise IngestError(
            f"File is too large ({size / 1024 / 1024:.0f} MB). "
            f"The limit is {settings.max_upload_bytes / 1024 / 1024:.0f} MB."
        )
    if duration > settings.max_audio_duration_seconds:
        raise IngestError(
            f"Audio is too long ({duration / 60:.0f} minutes). "
            f"The limit is {settings.max_audio_duration_seconds // 60} minutes."
        )

    suffix = detect_suffix(path) or path.suffix.lower()
    return MediaInfo(
        duration_seconds=duration,
        sample_rate=int(stream.get("sample_rate") or 0),
        channels=int(stream.get("channels") or 0),
        codec=str(stream.get("codec_name") or "unknown"),
        size_bytes=size,
        detected_suffix=suffix,
    )


#: Containers the speech-to-text APIs accept, beyond the Gnani-only list.
#: Video-only files are still rejected by the audio-stream probe above, so
#: this only widens the *container* set, never the "there must be audio" rule.
_SCRIBE_CONTAINERS = frozenset(
    {".wav", ".mp3", ".mp4", ".flac", ".ogg", ".opus", ".m4a", ".aac",
     ".webm", ".amr", ".mov", ".avi", ".mkv"}
)


def _scribe_accepts(suffix: str) -> bool:
    return suffix in _SCRIBE_CONTAINERS


def validate_upload(path: Path) -> MediaInfo:
    """Full upload validation: existence, type, size, duration, decodability."""
    if not path.exists() or not path.is_file():
        raise IngestError("The uploaded file could not be read")

    suffix = path.suffix.lower()
    if suffix not in ALLOWED_SUFFIXES:
        raise IngestError(
            f"Unsupported file type '{suffix or path.name}'. "
            f"Supported: {', '.join(sorted(ALLOWED_SUFFIXES))}."
        )

    media = probe_media(path)

    if not _scribe_accepts(media.detected_suffix):
        raise IngestError(
            f"'{media.detected_suffix}' is not a format the speech-to-text API accepts. "
            f"Supported: {', '.join(sorted(_SCRIBE_CONTAINERS))}.",
            status_code=415,
        )

    # A lecture floor, not a media floor: chunk probes call probe_media on
    # sub-minute slices, so this check lives here rather than there.
    settings = get_settings()
    if media.duration_seconds < settings.min_audio_duration_seconds:
        raise IngestError(
            f"The recording is too short ({media.duration_seconds:.1f}s). "
            f"A lecture must be at least {settings.min_audio_duration_seconds:g} seconds long."
        )

    log.info(
        "upload validated",
        extra={
            "source_name": path.name,
            "duration_seconds": round(media.duration_seconds, 2),
            "size_bytes": media.size_bytes,
            "codec": media.codec,
            "sample_rate": media.sample_rate,
            "channels": media.channels,
        },
    )
    return media


# --------------------------------------------------------------------------
# Hashing
# --------------------------------------------------------------------------


def content_hash(path: Path, chunk_size: int = 1024 * 1024) -> str:
    """SHA-256 of the file bytes.

    Stable across restarts, which is what makes the transcript cache
    survive an application restart. We hash the *original* upload, not the
    transcoded output, so re-uploading the same file is a cache hit even if
    the transcode settings change.
    """
    digest = hashlib.sha256()
    with path.open("rb") as fh:
        while block := fh.read(chunk_size):
            digest.update(block)
    return digest.hexdigest()


# --------------------------------------------------------------------------
# Silence detection
# --------------------------------------------------------------------------

_SILENCE_START = re.compile(r"silence_start:\s*(-?[\d.]+)")
_SILENCE_END = re.compile(r"silence_end:\s*(-?[\d.]+)")


@dataclass
class Silence:
    start: float
    end: float

    @property
    def duration(self) -> float:
        return self.end - self.start

    @property
    def midpoint(self) -> float:
        return (self.start + self.end) / 2


def detect_silences(path: Path, threshold_db: int = -40, min_duration: float = 0.35) -> list[Silence]:
    """Find quiet stretches in the audio.

    ffmpeg's silencedetect is the cheapest reliable way to do this without
    decoding the whole file twice.
    """
    cmd = [
        "ffmpeg", "-hide_banner", "-nostats", "-i", str(path),
        "-af", f"silencedetect=noise={threshold_db}dB:d={min_duration}",
        "-f", "null", "-",
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=600)
    # ffmpeg exits non-zero for null output on some builds; stderr still has
    # the detections, so we parse regardless of the return code.
    stderr = proc.stderr or ""

    silences: list[Silence] = []
    pending_start: float | None = None
    for line in stderr.splitlines():
        if m := _SILENCE_START.search(line):
            pending_start = float(m.group(1))
        elif m := _SILENCE_END.search(line):
            if pending_start is not None:
                silences.append(Silence(pending_start, float(m.group(1))))
                pending_start = None

    silences.sort(key=lambda s: s.start)
    return silences


def _best_cut_point(
    silences: list[Silence],
    target: float,
    window: float,
    *,
    latest_allowed: float | None = None,
) -> tuple[float, bool, float | None]:
    """Pick the cut point nearest to ``target``.

    Prefers the midpoint of a silence, because that maximises the gap
    between the two chunks. If no silence is near the target, falls back to
    the target itself and reports that the cut was not silence-aligned.

    ``latest_allowed`` caps how far *later* the cut may move. A later cut
    means a bigger chunk, and the chunk has to stay inside the byte budget
    that Gnani's 10 MB limit imposes.
    """
    if not silences:
        return target, False, None

    candidates = [s for s in silences if abs(s.midpoint - target) <= window]
    if latest_allowed is not None:
        candidates = [s for s in candidates if s.midpoint <= latest_allowed]
    if not candidates:
        return target, False, None

    # Prefer longer silences when several are equally close.
    best = min(candidates, key=lambda s: (abs(s.midpoint - target), -s.duration))
    return best.midpoint, True, best.duration


# --------------------------------------------------------------------------
# Transcoding
# --------------------------------------------------------------------------


def transcode_for_gnani(src: Path, out_dir: Path, *, bitrate: str = "32k") -> Path:
    """Transcode to 16 kHz mono MP3 at the given bitrate.

    16 kHz mono is the native input distribution for a telephonic ASR model.
    At 32 kbps a 45-minute lecture is ~10.5 MB, which still needs chunking,
    but a 30-minute lecture fits in a single chunk.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{src.stem}-16k-mono.mp3"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-vn",                       # drop any video stream
        "-ar", "16000",              # telephony sample rate
        "-ac", "1",                  # mono
        "-c:a", "libmp3lame",
        "-b:a", bitrate,
        "-ar", "16000",
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0 or not out_path.exists():
        raise IngestError(f"Audio conversion failed: {proc.stderr.strip()[:300]}")
    return out_path


def transcode_for_scribe(src: Path, out_dir: Path, *, bitrate: str = "64k") -> Path:
    """Transcode to mono MP3 with Scribe's own quality floor.

    Scribe is a full speech model, not a telephonic one, so the 16 kHz
    ceiling the Gnani path imposed would throw away bandwidth the model
    can use. The recording is downmixed to mono (the transcript has one
    channel of text per moment) and re-encoded at 24 kHz / 64 kbps, which
    is transparent enough for ASR and still small: a 45-minute lecture
    stays well inside one request's budget.

    The video stream is dropped, because a screen recording's video would
    otherwise dominate the upload.
    """
    out_dir.mkdir(parents=True, exist_ok=True)
    out_path = out_dir / f"{src.stem}-24k-mono.mp3"
    cmd = [
        "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
        "-i", str(src),
        "-vn",
        "-ar", "24000",
        "-ac", "1",
        "-c:a", "libmp3lame",
        "-b:a", bitrate,
        str(out_path),
    ]
    proc = subprocess.run(cmd, capture_output=True, text=True, timeout=3600)
    if proc.returncode != 0 or not out_path.exists():
        raise IngestError(f"Audio conversion failed: {proc.stderr.strip()[:300]}")
    return out_path


# --------------------------------------------------------------------------
# Chunking
# --------------------------------------------------------------------------


def plan_chunks(
    *,
    total_duration: float,
    total_size_bytes: int,
    target_bytes: int,
    max_bytes: int,
    silences: list[Silence],
) -> list[tuple[float, float, bool, float | None]]:
    """Work out chunk boundaries.

    Returns ``(start, end, cut_at_silence, silence_duration)`` tuples.
    Boundaries are placed at silences where possible.

    The size estimate assumes a constant bitrate, which is true for the MP3
    we produce. We verify the real size after encoding and re-split if a
    chunk came out over the limit.
    """
    if total_size_bytes <= target_bytes:
        return [(0.0, total_duration, False, None)]

    bytes_per_second = total_size_bytes / total_duration if total_duration else 0
    if bytes_per_second <= 0:
        return [(0.0, total_duration, False, None)]

    # The chunk duration follows the byte target, but two hard limits apply.
    #
    # 1. Gnani accepts at most 100 files per job, so a chunk can never be
    #    shorter than total_duration / 100.
    # 2. A chunk must stay under the hard per-file byte limit, so the
    #    duration is capped by that limit too.
    min_chunk_duration = total_duration / MAX_FILES_PER_JOB
    chunk_duration = max(target_bytes / bytes_per_second, min_chunk_duration)

    # How far we are willing to move a boundary to find a silence. A wider
    # window finds better sentence breaks but risks a chunk that is too big.
    window = min(chunk_duration * 0.35, 60.0)

    # A boundary may never produce a chunk larger than the byte budget, so
    # moving a cut *later* to reach a silence is only allowed while the
    # chunk still fits. Moving it *earlier* is always safe. The 0.95 factor
    # keeps a margin under the hard limit, because the size estimate is an
    # average and the encoder can overshoot it locally.
    max_chunk_duration = (max_bytes * 0.95 / bytes_per_second) if bytes_per_second else chunk_duration

    boundaries: list[tuple[float, bool, float | None]] = []
    position = 0.0
    while position + chunk_duration < total_duration:
        target = position + chunk_duration
        latest_allowed = position + max_chunk_duration
        cut, at_silence, sil_dur = _best_cut_point(
            silences, target, window, latest_allowed=latest_allowed
        )
        # Never cut before the previous boundary, and always make progress.
        if cut <= position + 1.0:
            cut = target
            at_silence, sil_dur = False, None
        boundaries.append((cut, at_silence, sil_dur))
        position = cut

    chunks: list[tuple[float, float, bool, float | None]] = []
    start = 0.0
    for cut, at_silence, sil_dur in boundaries:
        chunks.append((start, cut, at_silence, sil_dur))
        start = cut
    chunks.append((start, total_duration, False, None))
    return chunks


def split_audio(
    src: Path,
    out_dir: Path,
    *,
    target_bytes: int,
    silences: list[Silence] | None = None,
    max_parts: int = MAX_FILES_PER_JOB,
    _depth: int = 0,
) -> list[Chunk]:
    """Split an audio file into chunks, each under ``target_bytes``.

    Cuts are aligned to silence so sentences survive the boundary. Each
    chunk's start time is recorded so the transcript can be reassembled with
    correct absolute timestamps.
    """
    settings = get_settings()
    out_dir.mkdir(parents=True, exist_ok=True)
    media = probe_media(src)
    total_size = src.stat().st_size

    # Single-chunk fast path. The caller has already produced audio at the
    # target bitrate. When it fits in one chunk, ``plan_chunks`` returns a
    # whole-file span and never looks at the silences, so detecting them
    # would be wasted work and re-encoding the file to itself would add a
    # second lossy generation. Return the transcoded file directly: same
    # duration, same size, one fewer pass.
    #
    # ``max_parts == 1`` is the ElevenLabs path: Scribe accepts the whole
    # recording in one request, so there is no reason to cut it at all.
    if total_size <= target_bytes and total_size <= settings.gnani_max_file_bytes:
        log.info(
            "single chunk reuses the transcoded audio",
            extra={"size_bytes": total_size, "duration_seconds": round(media.duration_seconds, 2)},
        )
        return [
            Chunk(
                index=0,
                path=src,
                start_seconds=0.0,
                duration_seconds=media.duration_seconds,
                size_bytes=total_size,
                cut_at_silence=False,
                silence_score=0.0,
            )
        ]
    if max_parts == 1:
        return [
            Chunk(
                index=0,
                path=src,
                start_seconds=0.0,
                duration_seconds=media.duration_seconds,
                size_bytes=total_size,
                cut_at_silence=False,
                silence_score=0.0,
            )
        ]

    if silences is None:
        silences = detect_silences(src)

    plan = plan_chunks(
        total_duration=media.duration_seconds,
        total_size_bytes=total_size,
        target_bytes=target_bytes,
        max_bytes=settings.gnani_max_file_bytes,
        silences=silences,
    )

    chunks: list[Chunk] = []
    for index, (start, end, at_silence, sil_dur) in enumerate(plan):
        length = end - start
        if length <= 0.5:
            continue
        out_path = out_dir / f"{src.stem}-chunk{index:03d}.mp3"
        cmd = [
            "ffmpeg", "-hide_banner", "-loglevel", "error", "-y",
            "-ss", f"{start:.3f}", "-i", str(src),
            "-t", f"{length:.3f}",
            "-ar", "16000", "-ac", "1",
            "-c:a", "libmp3lame", "-b:a", "32k",
            str(out_path),
        ]
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=1800)
        if proc.returncode != 0 or not out_path.exists():
            raise IngestError(f"Failed to split audio at chunk {index}: {proc.stderr.strip()[:200]}")

        size = out_path.stat().st_size
        actual_duration = length
        # Re-probe: seeking can land slightly off, and the true duration is
        # what the transcript offsets must be based on.
        try:
            actual_duration = probe_media(out_path).duration_seconds
        except IngestError:
            pass

        chunks.append(
            Chunk(
                index=index,
                path=out_path,
                start_seconds=start,
                duration_seconds=actual_duration,
                size_bytes=size,
                cut_at_silence=at_silence,
                silence_score=sil_dur,
            )
        )

    over = [c for c in chunks if c.size_bytes > settings.gnani_max_file_bytes]
    if over:
        if _depth >= 3:
            raise IngestError(
                f"Could not split the audio below Gnani's "
                f"{settings.gnani_max_file_bytes // (1024 * 1024)} MB per-file limit."
            )
        # The size estimate assumed a constant bitrate, and a cut moved to a
        # silence can overshoot. Rather than failing the upload, split
        # again with a proportionally smaller target, into a fresh
        # directory so the superseded files cannot be mistaken for chunks.
        log.warning(
            "chunks exceeded the Gnani file limit, re-splitting",
            extra={
                "oversized_count": len(over),
                "largest_bytes": max(c.size_bytes for c in over),
                "depth": _depth,
            },
        )
        for chunk in chunks:
            chunk.path.unlink(missing_ok=True)
        return split_audio(
            src,
            out_dir / f"pass{_depth + 1}",
            target_bytes=max(target_bytes // 2, 512 * 1024),
            silences=silences,
            _depth=_depth + 1,
        )

    log.info(
        "audio chunked",
        extra={
            "chunk_count": len(chunks),
            "source_size_bytes": total_size,
            "silence_aligned_cuts": sum(1 for c in chunks if c.cut_at_silence),
            "largest_chunk_bytes": max((c.size_bytes for c in chunks), default=0),
            "total_duration_seconds": round(media.duration_seconds, 2),
        },
    )
    return chunks


def ingest(
    src: Path,
    work_dir: Path,
    *,
    copy_source: bool = True,
) -> IngestResult:
    """Validate, transcode, and chunk a lecture upload.

    The provider decides both the transcode target and the chunk budget:

    * **ElevenLabs** takes the whole recording in one request under 5 GB at
      its own quality floor, so the file is prepared once and uploaded
      once. On this project's 10.6-minute lecture that returned a
      transcript in 21.9 s.

      The source is still transcoded once, down to mono 24 kHz, for a
      non-obvious reason: Scribe decodes and uploads the file, and a
      four-channel 48 kHz source uploads several times more audio than the
      transcript needs. Measured on this project's lecture, the
      ~1.7 s transcode paid for itself in a faster request than sending
      the original stereo 48 kHz file, so the transcode stays. What is
      skipped is only the second copy: the source is copied once and the
      transcoded file is the upload, never both.
    * **Gnani** caps a file at 10 MB, which forces silence-aligned
      chunking, and expects the 16 kHz mono its model was trained on.
    """
    settings = get_settings()
    media = validate_upload(src)
    digest = content_hash(src)

    work_dir.mkdir(parents=True, exist_ok=True)
    source_copy = work_dir / f"source-{digest[:12]}{src.suffix.lower()}"
    if copy_source and not source_copy.exists():
        shutil.copy2(src, source_copy)

    if settings.active_stt_provider() == "elevenlabs":
        transcript_audio = prepare_for_scribe(
            source_copy, work_dir / "audio", media
        )
        chunks = split_audio(
            transcript_audio,
            work_dir / "chunks",
            target_bytes=settings.elevenlabs_max_part_bytes,
            max_parts=1,
        )
    else:
        transcript_audio = transcode_for_gnani(source_copy, work_dir / "audio")
        chunks = split_audio(
            transcript_audio,
            work_dir / "chunks",
            target_bytes=settings.gnani_chunk_target_bytes,
        )

    return IngestResult(
        content_hash=digest,
        source_path=source_copy,
        media=media,
        chunks=chunks,
        transcript_audio_path=transcript_audio,
    )


#: Containers whose video stream would dominate a single-request upload.
#: Audio-only sources never need the video strip, and stripping a 500 MB
#: screen recording is the whole point of transcoding it.
_HEAVY_CONTAINERS = frozenset({".mp4", ".webm", ".m4a", ".mov", ".avi", ".mkv"})


def prepare_for_scribe(src: Path, out_dir: Path, media: MediaInfo) -> Path:
    """Produce the file to upload to Scribe.

    Always transcodes, for two measured reasons:

    * the API bills and uploads bytes, and a stereo 48 kHz lecture is
      several times the audio of the mono 24 kHz copy the transcript
      needs; and
    * an ``mp4``/``webm`` screen recording's video stream would otherwise
      travel for nothing.

    The transcode skips only work it can: a mono 24 kHz file at or below
    the target already has nothing to strip, so it is returned as-is
    rather than re-encoded into a second lossy generation.
    """
    settings = get_settings()
    if (
        media.detected_suffix not in _HEAVY_CONTAINERS
        and media.channels == 1
        and media.sample_rate <= 24000
        and media.size_bytes <= settings.elevenlabs_transcode_skip_bytes
    ):
        log.info(
            "elevenlabs: source is already the target shape, no transcode",
            extra={
                "suffix": media.detected_suffix,
                "size_bytes": media.size_bytes,
                "sample_rate": media.sample_rate,
                "channels": media.channels,
            },
        )
        return src
    return transcode_for_scribe(src, out_dir)


def work_dir_for(content_hash: str) -> Path:
    settings = get_settings()
    return settings.cache_dir / "ingest" / content_hash[:16]


def cleanup_temp_upload(path: Path) -> None:
    """Remove a temporary upload. Best-effort; never raises."""
    try:
        if path.exists() and path.is_file():
            path.unlink()
    except OSError:
        pass


def temp_upload_dir() -> Path:
    return Path(tempfile.gettempdir()) / "gnani-lecture-uploads"
