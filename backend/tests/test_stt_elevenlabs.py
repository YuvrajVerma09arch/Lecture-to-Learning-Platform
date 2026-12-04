"""ElevenLabs Scribe batch transcription tests.

**These are mocked.** A local aiohttp server stands in for the API, so no
test here spends a credit or touches the network. The response shape is
the one measured live: a ``words`` array of ``word`` / ``spacing`` /
``audio_event`` entries with per-word start/end and a ``speaker_id``.
"""

from __future__ import annotations

from typing import Any

import pytest
from aiohttp import web

from app.pipeline import stt_elevenlabs as el
from app.pipeline.transcribe import TranscribeError


def _word(text: str, start: float, end: float, speaker: str = "speaker_0") -> dict[str, Any]:
    return {
        "text": text,
        "start": start,
        "end": end,
        "type": "word",
        "speaker_id": speaker,
        "logprob": -0.01,
    }


def _spacing(start: float, end: float, speaker: str = "speaker_0") -> dict[str, Any]:
    return {
        "text": " ",
        "start": start,
        "end": end,
        "type": "spacing",
        "speaker_id": speaker,
        "logprob": -0.01,
    }


class FakeScribeServer:
    """A minimal stand-in for ``POST /v1/speech-to-text``."""

    def __init__(self) -> None:
        self.requests: list[dict[str, Any]] = []
        self.payload: dict[str, Any] = {}
        self.fail_status: int | None = None
        self.fail_times: int = 0
        self._runner: web.AppRunner | None = None
        self._site: web.TCPSite | None = None

    async def start(self) -> str:
        app = web.Application()
        app.router.add_post("/v1/speech-to-text", self._handle)
        self._runner = web.AppRunner(app)
        await self._runner.setup()
        self._site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await self._site.start()
        port = self._runner.addresses[0][1]
        return f"http://127.0.0.1:{port}/v1"

    async def stop(self) -> None:
        if self._runner is not None:
            await self._runner.cleanup()

    async def _handle(self, request: web.Request) -> web.Response:
        body = await request.post()
        self.requests.append(
            {
                "model_id": body.get("model_id"),
                "language_code": body.get("language_code"),
                "diarize": body.get("diarize"),
                "num_speakers": body.get("num_speakers"),
                "keyterms": body.getall("keyterms", []),
                "timestamps_granularity": body.get("timestamps_granularity"),
                "file_name": body["file"].filename,
            }
        )
        if self.fail_status is not None and self.fail_times > 0:
            self.fail_times -= 1
            return web.json_response({"detail": "busy"}, status=self.fail_status)
        return web.json_response(self.payload)


@pytest.fixture
async def scribe():
    server = FakeScribeServer()
    base = await server.start()
    server.base_url = base
    yield server
    await server.stop()


class TestLanguageMapping:
    @pytest.mark.parametrize(
        ("bcp47", "iso3"),
        [
            ("hi-IN", "hin"),
            ("en-IN", "eng"),
            ("ta-IN", "tam"),
            ("te-IN", "tel"),
            ("gu-IN", "guj"),
            ("hi-en", "hin"),
            ("hi", "hin"),
            ("hi_IN", "hin"),
            ("xxx", "xxx"),
            (None, None),
            ("", None),
        ],
    )
    def test_the_app_code_maps_to_what_scribe_accepts(self, bcp47, iso3):
        # Scribe *rejects* "hi-IN" with a 400; every request must send
        # ISO-639-3. This table is the contract.
        assert el.to_iso3(bcp47) == iso3

    def test_the_reported_language_maps_back(self):
        assert el.to_bcp47("hin") == "hi-IN"
        assert el.to_bcp47("eng") == "en-IN"
        assert el.to_bcp47("tel") == "te-IN"

    def test_an_unknown_reported_language_falls_back(self):
        assert el.to_bcp47("xyz", fallback="ta-IN") == "ta-IN"
        assert el.to_bcp47(None, fallback="gu-IN") == "gu-IN"


class TestWordGrouping:
    def test_words_become_timed_segments(self):
        words = [
            _word("Recursion", 0.0, 0.4),
            _spacing(0.4, 0.5),
            _word("is", 0.5, 0.6),
            _spacing(0.6, 0.7),
            _word("self-reference.", 0.7, 1.4),
            _spacing(1.4, 1.5),
            _word("The", 1.5, 1.6),
            _spacing(1.6, 1.7),
            _word("base", 1.7, 1.9),
            _spacing(1.9, 2.0),
            _word("case.", 2.0, 2.4),
        ]
        segments = el.words_to_segments(words)

        # Two sentences, so two segments.
        assert [seg.text for seg in segments] == [
            "Recursion is self-reference.",
            "The base case.",
        ]
        assert segments[0].start_seconds == 0.0
        assert segments[0].end_seconds == 1.4
        assert segments[1].start_seconds == 1.5
        assert segments[1].end_seconds == 2.4

    def test_a_speaker_change_starts_a_new_segment(self):
        words = [
            _word("Hello", 0.0, 0.4, speaker="speaker_0"),
            _spacing(0.4, 0.5, speaker="speaker_0"),
            _word("there.", 0.5, 0.9, speaker="speaker_0"),
            _word("Yes", 1.0, 1.2, speaker="speaker_1"),
            _spacing(1.2, 1.3, speaker="speaker_1"),
            _word("indeed.", 1.3, 1.8, speaker="speaker_1"),
        ]
        segments = el.words_to_segments(words)
        assert len(segments) == 2
        assert segments[0].speaker_id == 0
        assert segments[1].speaker_id == 1

    def test_audio_events_are_dropped(self):
        words = [
            {"text": "(laughter)", "start": 0.0, "end": 0.5, "type": "audio_event"},
            _word("Real", 0.5, 0.8),
            _spacing(0.8, 0.9),
            _word("speech.", 0.9, 1.3),
        ]
        segments = el.words_to_segments(words)
        assert [seg.text for seg in segments] == ["Real speech."]

    def test_offsets_rebase_the_timeline(self):
        words = [_word("Later.", 0.0, 0.5)]
        segments = el.words_to_segments(words, offset_seconds=60.0)
        assert segments[0].start_seconds == 60.0
        assert segments[0].end_seconds == 60.5

    def test_a_run_on_segment_closes_at_the_time_cap(self):
        # 25 words of 1 s each with no punctuation: the segment must close
        # at the 20 s cap instead of becoming one unwieldy blob.
        words = []
        for index in range(25):
            words.append(_word(f"w{index}", float(index), float(index) + 0.9))
            words.append(_spacing(float(index) + 0.9, float(index) + 1.0))
        segments = el.words_to_segments(words)
        assert len(segments) >= 2
        for segment in segments:
            assert segment.end_seconds - segment.start_seconds <= 21.0


class TestBatchClient:
    async def test_it_posts_the_file_and_parses_words(self, scribe, tmp_path, monkeypatch):
        monkeypatch.setenv("ELEVENLABS_API_KEY", "test-key")
        from app import config as config_mod

        config_mod.reset_settings_cache()

        scribe.payload = {
            "language_code": "eng",
            "audio_duration_secs": 2.4,
            "words": [
                _word("Hello", 0.0, 0.4),
                _spacing(0.4, 0.5),
                _word("world.", 0.5, 0.9),
            ],
        }
        audio = tmp_path / "part.mp3"
        audio.write_bytes(b"fake audio")

        client = el.ElevenLabsBatchClient(api_key="test-key", base_url=scribe.base_url)
        result = await client.transcribe([audio], language_code="en-IN")

        assert result.segment_count == 1
        assert result.segments[0].text == "Hello world."
        assert result.full_text == "Hello world."
        assert result.language_code == "en-IN"
        # The contract: the model id, ISO-639-3 language, word timings.
        sent = scribe.requests[0]
        assert sent["model_id"] == "scribe_v3"
        assert sent["language_code"] == "eng"
        assert sent["timestamps_granularity"] == "word"

    async def test_diarization_and_keyterms_are_forwarded(
        self, scribe, tmp_path, monkeypatch
    ):

        monkeypatch.setenv("ELEVENLABS_API_KEY", "test-key")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        scribe.payload = {"language_code": "hin", "words": [_word("x", 0.0, 0.1)]}
        audio = tmp_path / "a.mp3"
        audio.write_bytes(b"x")

        client = el.ElevenLabsBatchClient(api_key="test-key", base_url=scribe.base_url)
        await client.transcribe(
            [audio],
            language_code="hi-IN",
            with_diarization=True,
            num_speakers=3,
            bias_list=["recursion", "base case", "this is far too long a keyterm to send"],
        )
        sent = scribe.requests[0]
        assert sent["diarize"] == "true"
        assert sent["num_speakers"] == "3"
        assert sent["language_code"] == "hin"
        # The over-long keyterm is dropped; the two short ones are sent.
        assert sent["keyterms"] == ["recursion", "base case"]

    async def test_a_transient_error_is_retried(self, scribe, tmp_path, monkeypatch):
        monkeypatch.setenv("ELEVENLABS_API_KEY", "test-key")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        scribe.fail_status = 503
        scribe.fail_times = 1
        scribe.payload = {"language_code": "eng", "words": [_word("ok.", 0.0, 0.2)]}
        audio = tmp_path / "a.mp3"
        audio.write_bytes(b"x")

        client = el.ElevenLabsBatchClient(api_key="test-key", base_url=scribe.base_url)
        result = await client.transcribe([audio], language_code="en-IN")
        assert result.segment_count == 1
        assert len(scribe.requests) == 2

    async def test_a_validation_error_is_not_retried(self, scribe, tmp_path, monkeypatch):
        monkeypatch.setenv("ELEVENLABS_API_KEY", "test-key")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        scribe.fail_status = 400
        scribe.fail_times = 99
        audio = tmp_path / "a.mp3"
        audio.write_bytes(b"x")

        client = el.ElevenLabsBatchClient(api_key="test-key", base_url=scribe.base_url)
        with pytest.raises(TranscribeError, match="rejected the request"):
            await client.transcribe([audio], language_code="en-IN")
        assert len(scribe.requests) == 1

    async def test_a_missing_key_is_refused(self, monkeypatch):
        monkeypatch.setenv("ELEVENLABS_API_KEY", "")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        with pytest.raises(TranscribeError, match="ELEVENLABS_API_KEY"):
            el.ElevenLabsBatchClient(api_key=None)


class TestProviderSelection:
    def test_auto_prefers_elevenlabs_when_its_key_is_set(self, monkeypatch):
        monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
        monkeypatch.setenv("GNANI_API_KEY", "g")
        monkeypatch.setenv("STT_PROVIDER", "auto")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        settings = config_mod.get_settings()
        assert settings.active_stt_provider() == "elevenlabs"
        assert settings.has_transcription_provider() is True

    def test_auto_falls_back_to_gnani_without_an_elevenlabs_key(self, monkeypatch):
        monkeypatch.setenv("ELEVENLABS_API_KEY", "")
        monkeypatch.setenv("GNANI_API_KEY", "g")
        monkeypatch.setenv("STT_PROVIDER", "auto")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        assert config_mod.get_settings().active_stt_provider() == "gnani"

    def test_an_explicit_pin_wins(self, monkeypatch):
        monkeypatch.setenv("ELEVENLABS_API_KEY", "k")
        monkeypatch.setenv("STT_PROVIDER", "gnani")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        assert config_mod.get_settings().active_stt_provider() == "gnani"

    def test_the_legacy_underscore_env_name_is_read(self, monkeypatch):
        # The user's .env writes ELEVEN_LAB_API_KEY; when the canonical
        # name is absent, the legacy one must still be read.
        monkeypatch.delenv("ELEVENLABS_API_KEY", raising=False)
        monkeypatch.setenv("ELEVEN_LAB_API_KEY", "legacy-key")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        assert config_mod.get_settings().elevenlabs_api_key == "legacy-key"

    def test_the_canonical_name_wins_over_the_legacy_one(self, monkeypatch):
        # Precedence matters for test isolation: conftest pins the
        # canonical name to "" to keep a live key in .env from leaking
        # into the suite, and that empty pin must win.
        monkeypatch.setenv("ELEVENLABS_API_KEY", "")
        monkeypatch.setenv("ELEVEN_LAB_API_KEY", "legacy-key")
        from app import config as config_mod

        config_mod.reset_settings_cache()
        assert config_mod.get_settings().elevenlabs_api_key == ""
