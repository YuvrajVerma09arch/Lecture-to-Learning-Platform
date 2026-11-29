"""Provider-fallback tests.

These cover the failure that actually bit during the end-to-end run:
Google's free tier allows 20 requests per model per day, and its quota
error is a 429 -- the same status code as a per-minute rate limit.
Retrying a quota error burns the rest of the daily allowance and still
fails, so the pipeline must recognise it and switch provider instead.
"""

from __future__ import annotations

import pytest
from pydantic import BaseModel

from app.llm import factory
from app.llm.factory import ErrorKind, LLMError, classify_error
from app.pipeline import notes as notes_mod
from app.pipeline.segment import Segment

from .conftest import FakeLLM


def settings_model() -> str:
    from app.config import get_settings

    return get_settings().llm_model_chat


class TestErrorClassification:
    def test_a_daily_quota_error_is_not_retryable(self):
        exc = classify_error(
            Exception(
                "ClientError: 429 Too Many Requests. 'Quota exceeded for metric: "
                "generate_content_free_tier_requests, limit: 20, model: gemini-3.6-flash. "
                "Please retry in 20h38m.'"
            )
        )
        assert exc.kind == ErrorKind.QUOTA
        assert exc.is_quota is True
        assert exc.retryable is False

    def test_a_per_minute_rate_limit_is_retryable(self):
        exc = classify_error(Exception("429 Too Many Requests, rate limit reached"))
        assert exc.kind == ErrorKind.RATE_LIMIT
        assert exc.retryable is True

    def test_a_server_error_is_retryable(self):
        exc = classify_error(Exception("503 UNAVAILABLE: high demand"))
        assert exc.kind == ErrorKind.SERVER
        assert exc.retryable is True

    def test_a_wrapped_timeout_is_a_transient_server_error(self):
        # This is what LiveKit leaves behind after a provider deadline: the
        # status code is gone, and so is any hint of what went wrong.
        exc = classify_error(
            Exception("failed to generate LLM completion after 4 attempts (caused by CancelledError)")
        )
        assert exc.kind == ErrorKind.SERVER
        assert exc.retryable is True

    def test_an_auth_error_is_not_retryable(self):
        exc = classify_error(Exception("401 invalid_api_key"))
        assert exc.kind == ErrorKind.CLIENT
        assert exc.retryable is False

    def test_a_shape_error_is_retryable(self):
        exc = classify_error(Exception("Model response was not valid JSON: nope"))
        assert exc.kind == ErrorKind.SHAPE
        assert exc.retryable is True

    def test_an_unknown_error_is_not_retried_by_default(self):
        exc = classify_error(Exception("something odd happened"))
        assert exc.kind == ErrorKind.UNKNOWN
        assert exc.retryable is False


class _QuotaExhaustedLLM(FakeLLM):
    """A provider whose quota is spent."""

    def chat(self, *, chat_ctx, **kwargs):
        self.calls.append({"chat_ctx": chat_ctx, "kwargs": kwargs})
        raise LLMError("429 quota exhausted", kind=ErrorKind.QUOTA)


class TestProviderFallback:
    async def test_a_quota_error_switches_to_the_fallback_provider(self):
        primary = _QuotaExhaustedLLM()
        def note(i: int) -> dict:
            return {
                "heading": f"Networks {i}",
                "explanation": f"An explanation for segment {i}, long enough to be useful.",
                "key_terms": [],
                "equations": [],
                "uncertainty_note": "",
            }
        fallback = FakeLLM(
            # Batching sends several segments in one call; the fake must
            # answer with the same list shape a real provider returns.
            default=[note(i) for i in range(3)]
        )
        segments = [
            Segment(index=i, start_seconds=i * 60, end_seconds=i * 60 + 45,
                    text=f"Segment {i} text.")
            for i in range(3)
        ]

        produced = await notes_mod.generate_segment_notes(
            segments, chain=[primary, fallback]
        )

        # Every segment got a note, produced on the fallback.
        assert len(produced) == 3
        assert primary.calls, "the primary should have been tried first"
        assert fallback.calls, "the fallback should have been used"

    async def test_a_quota_error_is_not_retried_on_the_same_provider(self):
        """Retrying a quota error burns the remaining daily allowance."""
        primary = _QuotaExhaustedLLM()
        segment = Segment(
            index=0, start_seconds=0, end_seconds=45, text="Segment 0 text."
        )

        with pytest.raises(LLMError) as exc:
            await notes_mod.generate_segment_note(primary, segment)

        assert exc.value.is_quota
        # Exactly one attempt: the quota error propagates immediately.
        assert len(primary.calls) == 1

    async def test_a_rate_limit_is_retried_on_the_same_provider(self):
        class FlakyLLM(FakeLLM):
            def __init__(self):
                super().__init__()
                self.attempts = 0

            def chat(self, *, chat_ctx, **kwargs):
                self.attempts += 1
                if self.attempts == 1:
                    raise LLMError("429 rate limit", kind=ErrorKind.RATE_LIMIT)
                return super().chat(chat_ctx=chat_ctx, **kwargs)

        llm = FlakyLLM()
        llm.responses = [
            {
                "heading": "Networks",
                "explanation": "An explanation long enough to be useful.",
                "key_terms": [],
                "equations": [],
                "uncertainty_note": "",
            }
        ]
        segment = Segment(
            index=0, start_seconds=0, end_seconds=45, text="Segment 0 text."
        )
        note = await notes_mod.generate_segment_note(llm, segment)
        assert note.heading == "Networks"
        assert llm.attempts == 2


class TestChainConstruction:
    def _settings(self, monkeypatch, **keys):
        """Build settings with only the given providers configured.

        The conftest sets dummy provider keys in the environment, so the
        keys under test have to be removed explicitly.
        """
        from app import config as config_mod

        for name in ("GOOGLE_API_KEY", "GROQ_API_KEY"):
            monkeypatch.delenv(name, raising=False)
        monkeypatch.setattr(
            factory,
            "get_settings",
            lambda: config_mod.Settings(_env_file=None, **keys),
        )

    def test_the_chain_prefers_google_then_groq(self, monkeypatch):
        self._settings(monkeypatch, google_api_key="k", groq_api_key="k")
        chain = factory.notes_llm_chain(segment=True)
        # Google first, then the chat model, then its Groq fallbacks: the
        # free-tier budget is per model, so more entries means more headroom.
        assert len(chain) >= 2
        # The plugins report different `provider` strings, so identify them
        # by the model they were built with.
        assert chain[0].model.startswith("gemini")
        assert chain[1].model == settings_model()
        models = [llm.model for llm in chain]
        assert len(models) == len(set(models)), "no duplicate models in the chain"

    def test_the_chain_works_with_one_provider(self, monkeypatch):
        self._settings(monkeypatch, google_api_key="k")
        chain = factory.notes_llm_chain(segment=True)
        assert len(chain) == 1
        assert chain[0].model.startswith("gemini")

    def test_groq_only(self, monkeypatch):
        self._settings(monkeypatch, groq_api_key="k")
        chain = factory.notes_llm_chain(segment=True)
        assert len(chain) >= 1
        assert "/" in chain[0].model, "the groq model id contains a provider prefix"
        # The primary chat model leads, so a rate limit on it can fall
        # through to the other configured Groq models.
        assert chain[0].model == settings_model()

    def test_no_provider_raises(self, monkeypatch):
        self._settings(monkeypatch)
        with pytest.raises(LLMError, match="No LLM provider"):
            factory.notes_llm_chain()


class AnswerPayload(BaseModel):
    answer: str


class TestStructuredOutput:
    """The schema hand-off to providers, including batch requests."""

    async def test_a_plain_model_schema_is_sent_as_is(self):
        fake = FakeLLM(responses=[{"answer": "yes"}])

        reply = await factory.complete_json(fake, prompt="p", system="s", schema=AnswerPayload)

        assert fake.calls[0]["kwargs"]["response_format"] is AnswerPayload
        assert reply.data == {"answer": "yes"}

    async def test_a_batch_schema_is_wrapped_and_unwrapped(self):
        # LiveKit's plugins reject `list[Model]` outright, so the request has
        # to travel as an object and the reply comes back inside it.
        fake = FakeLLM(responses=[{"items": [{"answer": "a"}, {"answer": "b"}]}])

        reply = await factory.complete_json(fake, prompt="p", schema=list[AnswerPayload])

        sent = fake.calls[0]["kwargs"]["response_format"]
        assert set(sent.model_fields) == {"items"}
        assert reply.data == [{"answer": "a"}, {"answer": "b"}]

    async def test_a_bare_batch_is_accepted_too(self):
        # Some providers ignore the envelope and answer with the array.
        fake = FakeLLM(responses=[[{"answer": "a"}, {"answer": "b"}]])

        reply = await factory.complete_json(fake, prompt="p", schema=list[AnswerPayload])

        assert reply.data == [{"answer": "a"}, {"answer": "b"}]

    async def test_a_reply_missing_the_envelope_is_a_shape_error(self):
        fake = FakeLLM(responses=[{"wrong": []}])

        with pytest.raises(LLMError) as excinfo:
            await factory.complete_json(fake, prompt="p", schema=list[AnswerPayload])

        assert excinfo.value.kind == ErrorKind.SHAPE

    async def test_a_single_model_still_validates(self):
        fake = FakeLLM(responses=[{"wrong_field": "x"}])

        with pytest.raises(LLMError) as excinfo:
            await factory.complete_json(fake, prompt="p", schema=AnswerPayload)

        assert excinfo.value.kind == ErrorKind.SHAPE


class TestNotesCallBudget:
    async def test_eight_segments_use_two_model_calls_instead_of_eight(self):
        from app.pipeline.notes import generate_segment_notes

        note = {
            "heading": "A heading",
            "explanation": "An explanation long enough to pass validation.",
            "key_terms": [],
            "equations": [],
            "uncertainty_note": "",
        }
        fake = FakeLLM(default=[dict(note) for _ in range(4)])
        segments = [
            Segment(index=i, start_seconds=i * 60, end_seconds=i * 60 + 45,
                    text=f"Segment {i} text.")
            for i in range(8)
        ]

        produced = await generate_segment_notes(segments, llm=fake)

        assert len(fake.calls) == 2  # two batches of four
        assert [n.segment_index for n in produced] == list(range(8))


class TestBatchPartialReply:
    async def test_a_short_batch_reply_fills_in_the_missing_segments(self):
        from app.pipeline.notes import generate_segment_notes

        note = {
            "heading": "A heading",
            "explanation": "An explanation long enough to pass validation.",
            "key_terms": [],
            "equations": [],
            "uncertainty_note": "",
        }
        fake = FakeLLM(
            responses=[
                [dict(note, heading="First heading")],
                dict(note, heading="Second heading"),
            ]
        )
        segments = [
            Segment(index=0, start_seconds=0, end_seconds=45, text="Segment zero text."),
            Segment(index=1, start_seconds=45, end_seconds=90, text="Segment one text."),
        ]

        produced = await generate_segment_notes(segments, llm=fake)

        assert [n.segment_index for n in produced] == [0, 1]
        assert [n.heading for n in produced] == ["First heading", "Second heading"]
        assert len(fake.calls) == 2  # one batch call, one per-segment fill-in
