# Performance work

Measured, not guessed. Every number below was taken on this machine with
the repository's own code; the command that produces it is noted beside
the result. Re-measure before trusting a figure that matters.

## What was fixed, with before/after

| Change | Metric | Before | After |
|---|---|---|---|
| gzip + immutable caching for hashed assets | entry resources on the wire | 710,477 B, revalidated every load | 220,500 B, cached for a year |
| schema fast path | one warm `get_conn()` | 0.802 ms | 0.502 ms |
| KaTeX behind a dynamic import | entry JS raw / gzip | 608.92 kB / 185.0 kB | 335.44 kB / 105.5 kB |
| lectures index + scoped review read | flashcard deck query | 1.506 ms | 0.052 ms |
| one-pass semantic ranking | semantic search, 2,640 segments | 180.1 ms | 72.7 ms |
| ffprobe in a worker thread | upload handler blocks the loop | ~50 ms per upload | 0 ms |
| single-chunk ingest fast path | `ingest()`, 34-min one-chunk fixture | 7.94 s | **3.50 s** (2.26x) |
| batch segment notes 4-at-a-time | model calls, 8 segments + merge | 9 calls, 14 s pacing floor | **3 calls, ~4 s floor** |

After all of the above the entry transfer (JS, the runtime chunk, CSS and
both small head scripts) is **134,706 bytes** gzipped, down from 710,477.

## Attempted and deliberately not kept

| Idea | Result | Why it was dropped |
|---|---|---|
| Line-regex extraction of headings instead of a markdown parse | 3.07 ms -> 0.016 ms | It would not match the ids `remark` assigns for headings with emphasis, escapes, fenced blocks or Setext headings, and the table of contents and the document would disagree. Correctness beats the 3 ms. |
| Query-shape rewrite of the rate limiter | 0.893 ms -> 0.893 ms, inside noise | The cost is the fsync on the INSERT's commit, not the statements. It runs once per *write*, where the handler itself is far more expensive, so there was nothing worth buying. |
| Memoising `extractHeadings` | 3 ms per document, run once per document | The notes screen already memoises it on the document text; there is no second call to cache. |
| Dropping the `/api/lectures/{id}` `credit_usage` scan | unused by the frontend | The endpoint is not called by the app; changing it would be maintenance for no measured load. |
| Fold `silencedetect` into the transcode pass | 1.257 s -> 1.305 s on a 180 s file | Slower: filtering the larger stereo source costs more than decoding the small mono MP3. Byte hashes and detected gaps were identical, so it buys nothing. |
| Raise embedding `BATCH_SIZE` 32 -> 128 | 66 segments: store 0.7 ms, search 1.3 ms | No local CPU win; saves one remote request that cannot be measured without provider keys. Deferred. |
| Rewrite the backend or the agent in Rust | pipeline is 66% remote STT/LLM calls; voice p50 is ~80% provider network time | Rust cannot speed up a remote API. There is no Rust LiveKit Agents SDK, and ffmpeg is already native C. See the section below. |

## Streaming voice

The stock LiveKit sentence stream holds its first token until a *second*
sentence boundary arrives. `VoiceOrb`'s sibling change in `build_tts` uses an
eager tokenizer that flushes on the first complete sentence, so synthesis
starts one sentence earlier. The deterministic regression test counts how
many input pushes are needed before the TTS sees a token: **2 -> 1**. The
missing `token_to_audio_s` marker is now recorded in `TurnTimings` so the
real gain can be measured on live sessions.

The Gnani Timbre WebSocket still accepts a whole text per synthesis request,
so "speech from the very first generated token" is not achievable with this
provider. Sentence-level streaming with barge-in is the working behaviour.

## Why not Rust

Measured on this project (see `docs/BENCHMARK.md`): a 34-minute lecture
spends 66.4 s in Gnani batch STT and 163.7 s in notes LLM calls out of a
347.3 s cold run — 66% is remote. A 21-turn voice benchmark put end-of-speech
to first audio at p50 4.437 s, of which ~1.9 s is STT endpointing, ~1 s is
TTS first byte and two ~0.35 s LLM calls are remote. The local retrieval
score is 72.7 ms even at 2,640 segments. There is no CPU loop left worth
rewriting, and a Rust MP3 encoder would call the same C libmp3lame that
ffmpeg already uses. The two wins above were Python changes that delete
work; that is the right shape of optimization here.

## How to reproduce

```bash
# Entry transfer, gzip, with the backend serving web/dist
PYTHONPATH=backend .venv/bin/python - <<'PY'
import os, tempfile, re
os.environ["DATA_DIR"] = tempfile.mkdtemp()
os.environ["DB_PATH"] = os.environ["DATA_DIR"] + "/t.sqlite3"
os.environ["CACHE_DIR"] = os.environ["DATA_DIR"] + "/cache"
os.environ["OPEN_MODE"] = "true"
from fastapi.testclient import TestClient
from app.main import app
c = TestClient(app, headers={"accept-encoding": "gzip"})
html = c.get("/").text
total = 0
for ref in re.findall(r'(?:src|href)="(/assets/[^"]+)"', html):
    total += c.get(ref).num_bytes_downloaded
print(total, "bytes")
PY

# Connection cost: 700 interleaved opens
PYTHONPATH=backend .venv/bin/python -m pytest backend/tests/test_db.py -q

# Semantic ranking equivalence and cost
PYTHONPATH=backend .venv/bin/python -m pytest backend/tests/test_embeddings.py -q
```

## Rules this work follows

1. Measure the bottleneck before changing it.
2. One change per measurement, so the result is attributable.
3. Keep a change only when the before/after difference beats run-to-run
   noise and the suite stays green; revert otherwise.
4. Record the attempts that did not survive, so they are not re-tried.
