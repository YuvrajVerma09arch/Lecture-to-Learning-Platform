"""ElevenLabs Scribe batch transcription.

One HTTP request in, one transcript out. The Gnani path had to create a
job, start it, poll it every ten seconds and then download one pre-signed
URL per file; Scribe takes the audio and returns the whole transcript in
the response. Measured on this project's 10.6-minute lecture: **21.9 s**
for the full file, against a Gnani job that had not started after ten
minutes of polling.

Two decisions make that speed usable:

* **The whole file goes in one request.** Scribe accepts files under
  5 GB, so the 10 MB chunking that Gnani's per-file limit forced is not
  needed. The ingest stage still transcodes once, to the model's own
  quality floor, and uploads that single file.
* **Timestamps come from words, not segments.** Scribe returns per-word
  timings, which are exact; grouping them keeps every source segment
  aligned to the audio the way the RAG corpus and the "play this moment"
  feature need.

The response's word list is the single source of truth. Entries with
``type == "audio_event"`` are non-speech tags like ``(laughter)``: they are
dropped from the text and do not move the clock.
"""

from __future__ import annotations

import asyncio
import random
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import aiohttp

from ..config import get_settings
from ..logging_setup import get_logger
from ..outbound import outbound_permit
from .transcribe import TranscribeError, TranscriptResult, TranscriptSegment

log = get_logger(__name__)

API_BASE = "https://api.elevenlabs.io/v1"

RETRYABLE_STATUS = {408, 425, 429, 500, 502, 503, 504}

#: Scribe returns ISO-639-3 codes; the rest of this app speaks BCP-47.
_ISO3_TO_BCP47 = {
    "eng": "en-IN",
    "hin": "hi-IN",
    "ben": "bn-IN",
    "tel": "te-IN",
    "tam": "ta-IN",
    "guj": "gu-IN",
    "pan": "pa-IN",
    "mar": "mr-IN",
    "mal": "ml-IN",
    "kan": "kn-IN",
    "urd": "ur-IN",
    "asm": "as-IN",
}

#: And the other way: Scribe *rejects* BCP-47 codes like ``hi-IN`` with a
#: 400, so every request maps down to ISO-639-3 first. Hinglish has no
#: ISO-639-3 code of its own; the model writes English technical terms in
#: Latin script anyway, so ``hi-en`` is transcribed as Hindi.
_BCP47_TO_ISO3 = {value: key for key, value in _ISO3_TO_BCP47.items()}
_BCP47_TO_ISO3.update({"hi-en": "hin", "en-GB": "eng", "en-US": "eng"})


def to_iso3(language_code: str | None) -> str | None:
    """Map the app's ``hi-IN`` shape onto the code Scribe accepts."""
    if not language_code:
        return None
    value = language_code.strip()
    if not value:
        return None
    if value in _BCP47_TO_ISO3:
        return _BCP47_TO_ISO3[value]
    if len(value) == 3 and value.isalpha():
        return value.lower()
    primary = value.replace("_", "-").split("-", 1)[0].lower()
    return _BCP47_TO_ISO3.get(f"{primary}-IN") or primary


def to_bcp47(model_language: str | None, fallback: str = "en-IN") -> str:
    """Map Scribe's reported language back onto the app's codes."""
    if not model_language:
        return fallback
    return _ISO3_TO_BCP47.get(model_language.lower(), fallback)


@dataclass
class _Word:
    text: str
    start: float
    end: float
    speaker: int | None


def _speaker_index(speaker_id: Any) -> int | None:
    """Scribe writes ``speaker_0``; the DB wants an int."""
    if speaker_id is None:
        return None
    if isinstance(speaker_id, int):
        return speaker_id
    text = str(speaker_id).strip()
    if text.startswith("speaker_"):
        text = text[len("speaker_") :]
    try:
        return int(text)
    except ValueError:
        return None


def words_to_segments(
    raw_words: list[dict[str, Any]],
    *,
    offset_seconds: float = 0.0,
    first_index: int = 0,
) -> list[TranscriptSegment]:
    """Group Scribe's word timings into sentence-ish segments.

    A segment closes on sentence punctuation or after ``max_seconds`` of
    speech, whichever comes first, and never spans a speaker change. The
    timings are the API's own word boundaries, so a segment's start and
    end are exact.
    """
    max_seconds = 20.0
    segments: list[TranscriptSegment] = []

    buffer: list[_Word] = []
    speaker: int | None = None

    def flush() -> None:
        nonlocal buffer, first_index
        if not buffer:
            return
        text = "".join(word.text for word in buffer).strip()
        if text:
            segments.append(
                TranscriptSegment(
                    index=first_index,
                    start_seconds=round(buffer[0].start + offset_seconds, 3),
                    end_seconds=round(buffer[-1].end + offset_seconds, 3),
                    text=text,
                    speaker_id=buffer[0].speaker,
                )
            )
            first_index += 1
        buffer = []

    for raw in raw_words:
        kind = raw.get("type")
        if kind not in ("word", "spacing"):
            # An audio_event: not speech.
            continue
        start, end = raw.get("start"), raw.get("end")
        if start is None or end is None:
            continue
        word = _Word(
            text=str(raw.get("text") or ""),
            start=float(start),
            end=float(end),
            speaker=_speaker_index(raw.get("speaker_id")),
        )
        if word.speaker != speaker and buffer:
            flush()
        speaker = word.speaker
        if not buffer and not word.text.strip():
            continue
        buffer.append(word)
        stripped = word.text.rstrip()
        ends_sentence = bool(stripped) and stripped[-1] in ".!?।॥\"'"
        long_enough = (word.end - buffer[0].start) >= max_seconds
        if ends_sentence or long_enough:
            flush()

    flush()
    return segments


class ElevenLabsBatchClient:
    """Async client for ElevenLabs' batch speech-to-text API."""

    def __init__(self, api_key: str | None = None, base_url: str | None = None) -> None:
        settings = get_settings()
        self.api_key = api_key or settings.elevenlabs_api_key
        self.base_url = (base_url or API_BASE).rstrip("/")
        self.model = settings.elevenlabs_stt_model
        if not self.api_key:
            raise TranscribeError(
                "ELEVENLABS_API_KEY is not set. Add it to your .env file."
            )

    def _headers(self) -> dict[str, str]:
        return {"xi-api-key": self.api_key}

    async def _post_file(
        self,
        path: Path,
        *,
        session: aiohttp.ClientSession,
        language_code: str | None,
        with_diarization: bool,
        num_speakers: int | None,
        bias_list: list[str] | None,
        max_attempts: int = 4,
    ) -> dict[str, Any]:
        """One transcription request, with bounded retries.

        The multipart body is rebuilt per attempt: it holds an open file
        handle and is consumed on the first try, so reusing it would
        upload an empty file.
        """
        settings = get_settings()
        url = f"{self.base_url}/speech-to-text"
        timeout = aiohttp.ClientTimeout(
            connect=settings.http_connect_timeout,
            # A long lecture on a slow link needs more than the default
            # read timeout: upload and inference both count.
            total=max(settings.http_read_timeout, 900.0),
        )

        last_error: Exception | None = None
        for attempt in range(max_attempts):
            form = aiohttp.FormData()
            form.add_field("model_id", self.model)
            form.add_field("timestamps_granularity", "word")
            iso3 = to_iso3(language_code)
            if iso3:
                form.add_field("language_code", iso3)
            if with_diarization:
                form.add_field("diarize", "true")
                if num_speakers:
                    form.add_field("num_speakers", str(min(int(num_speakers), 32)))
            if bias_list:
                # ``keyterms`` biases recognition towards course vocabulary.
                # Each term is capped at 50 characters / 5 words; anything
                # else is rejected, so it is filtered here.
                for term in bias_list:
                    cleaned = " ".join(str(term).split())[:50]
                    if cleaned and len(cleaned.split()) <= 5:
                        form.add_field("keyterms", cleaned)

            handle = path.open("rb")
            form.add_field(
                "file", handle, filename=path.name, content_type="application/octet-stream"
            )
            try:
                async with outbound_permit("elevenlabs"), session.post(
                    url, data=form, headers=self._headers(), timeout=timeout
                ) as resp:
                    if resp.status in RETRYABLE_STATUS:
                        body = await resp.text()
                        last_error = TranscribeError(
                            f"Transient error {resp.status} from ElevenLabs: {body[:200]}"
                        )
                        retry_after = resp.headers.get("Retry-After")
                        delay = float(retry_after) if retry_after else None
                        await self._backoff(attempt, delay)
                        continue
                    if resp.status >= 400:
                        body = await resp.text()
                        raise TranscribeError(
                            f"ElevenLabs rejected the request ({resp.status}): {body[:300]}"
                        )
                    return await resp.json()
            except (TimeoutError, aiohttp.ClientError) as exc:
                last_error = exc
                await self._backoff(attempt)
            finally:
                handle.close()

        raise TranscribeError(
            f"Request to ElevenLabs failed after {max_attempts} attempts: {last_error}"
        )

    @staticmethod
    async def _backoff(attempt: int, server_delay: float | None = None) -> None:
        if server_delay is not None:
            delay = server_delay
        else:
            delay = min(2.0**attempt, 30.0)
            delay += random.uniform(0, delay * 0.3)
        await asyncio.sleep(delay)

    async def transcribe(
        self,
        files: list[Path],
        *,
        language_code: str,
        chunk_offsets: list[float] | None = None,
        with_diarization: bool = False,
        num_speakers: int | None = None,
        with_denoise: bool = False,
        bias_list: list[str] | None = None,
        on_progress: Any = None,
    ) -> TranscriptResult:
        """Transcribe one or more audio parts and merge the results.

        The signature matches :class:`GnaniBatchClient` so the orchestrator
        does not care which provider is active. ``with_denoise`` has no
        Scribe equivalent and is accepted only to keep that signature.
        """
        if chunk_offsets is None:
            chunk_offsets = [0.0] * len(files)
        if len(chunk_offsets) != len(files):
            raise TranscribeError("chunk_offsets must have one entry per file")

        started = time.monotonic()
        segments: list[TranscriptSegment] = []
        detected: str | None = None
        total_seconds = 0.0

        async with aiohttp.ClientSession() as session:
            for index, (path, offset) in enumerate(zip(files, chunk_offsets, strict=True)):
                if on_progress is not None:
                    on_progress(
                        "IN_PROGRESS",
                        {"total_files": len(files), "completed_files": index},
                    )
                payload = await self._post_file(
                    path,
                    session=session,
                    language_code=language_code,
                    with_diarization=with_diarization,
                    num_speakers=num_speakers,
                    bias_list=bias_list,
                )
                detected = detected or payload.get("language_code")
                total_seconds += float(payload.get("audio_duration_secs") or 0.0)
                raw_words = payload.get("words") or []
                if raw_words:
                    segments.extend(
                        words_to_segments(
                            raw_words,
                            offset_seconds=offset,
                            first_index=len(segments),
                        )
                    )
                else:
                    # No word timings: keep the whole-part text at the
                    # part's own start rather than losing the content.
                    text = str(payload.get("text") or "").strip()
                    if text:
                        segments.append(
                            TranscriptSegment(
                                index=len(segments),
                                start_seconds=round(offset, 3),
                                end_seconds=round(offset + total_seconds, 3),
                                text=text,
                            )
                        )
                log.info(
                    "elevenlabs part transcribed",
                    extra={
                        "part": index + 1,
                        "parts": len(files),
                        "elapsed_seconds": round(time.monotonic() - started, 1),
                        "words": len(raw_words),
                    },
                )

        segments.sort(key=lambda segment: segment.start_seconds)
        for position, segment in enumerate(segments):
            segment.index = position

        if on_progress is not None:
            on_progress(
                "COMPLETED", {"total_files": len(files), "completed_files": len(files)}
            )

        return TranscriptResult(
            segments=segments,
            full_text=" ".join(segment.text for segment in segments).strip(),
            audio_seconds=total_seconds,
            language_code=to_bcp47(detected, fallback=language_code),
            job_id=None,
        )
