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

After all of the above the entry transfer (JS, the runtime chunk, CSS and
both small head scripts) is **134,706 bytes** gzipped, down from 710,477.

## Attempted and deliberately not kept

| Idea | Result | Why it was dropped |
|---|---|---|
| Line-regex extraction of headings instead of a markdown parse | 3.07 ms -> 0.016 ms | It would not match the ids `remark` assigns for headings with emphasis, escapes, fenced blocks or Setext headings, and the table of contents and the document would disagree. Correctness beats the 3 ms. |
| Query-shape rewrite of the rate limiter | 0.893 ms -> 0.893 ms, inside noise | The cost is the fsync on the INSERT's commit, not the statements. It runs once per *write*, where the handler itself is far more expensive, so there was nothing worth buying. |
| Memoising `extractHeadings` | 3 ms per document, run once per document | The notes screen already memoises it on the document text; there is no second call to cache. |
| Dropping the `/api/lectures/{id}` `credit_usage` scan | unused by the frontend | The endpoint is not called by the app; changing it would be maintenance for no measured load. |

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
