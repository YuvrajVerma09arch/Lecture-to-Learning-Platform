"""Owner-scoped replay of the cached original recording."""

from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest
from fastapi.testclient import TestClient

from app import config as config_mod
from app import db as db_mod


@pytest.fixture
def client() -> Any:
    from app.main import app

    with TestClient(app) as test_client:
        yield test_client


@pytest.fixture
def lecture_id() -> str:
    lecture_id = "lec_audio"
    now = 0.0
    with db_mod.get_conn() as conn:
        conn.execute(
            "INSERT INTO lectures (id, title, original_filename, content_hash, "
            "language_code, status, owner_id, created_at, updated_at) "
            "VALUES (?, 'Audio lecture', 'x.mp3', ?, 'en-IN', 'ready', 'anonymous', ?, ?)",
            (lecture_id, "b" * 64, now, now),
        )
    return lecture_id


def _cache_audio(source_hash: str) -> Path:
    settings = config_mod.get_settings()
    path = Path(settings.cache_dir) / "ingest" / source_hash[:16] / "source.mp3"
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(b"ID3fake-audio-bytes")
    return path


class TestLectureAudio:
    def test_it_serves_a_cached_recording(self, client, lecture_id):
        path = _cache_audio("b" * 64)
        with db_mod.get_conn() as conn:
            conn.execute(
                "INSERT INTO transcripts (id, content_hash, source_hash, source_path, "
                "language_code, model, audio_seconds, segments_json, full_text, created_at) "
                "VALUES ('tr_audio', 'h', ?, ?, 'en-IN', 't', 1.0, '[]', '', 0)",
                ("b" * 64, str(path)),
            )

        response = client.get(f"/api/lectures/{lecture_id}/audio")
        assert response.status_code == 200
        assert response.headers["content-type"].startswith("audio/mpeg")
        assert response.content == b"ID3fake-audio-bytes"
        assert response.headers["accept-ranges"] == "bytes"

    def test_a_missing_cache_is_honest(self, client, lecture_id):
        response = client.get(f"/api/lectures/{lecture_id}/audio")
        assert response.status_code == 404
        assert "no longer cached" in response.json()["detail"]

    def test_a_path_outside_the_cache_is_refused(self, client, lecture_id, tmp_path):
        outside = tmp_path / "outside.mp3"
        outside.write_bytes(b"secret")
        with db_mod.get_conn() as conn:
            conn.execute(
                "UPDATE lectures SET content_hash=? WHERE id=?", ("c" * 64, lecture_id)
            )
            conn.execute(
                "INSERT INTO transcripts (id, content_hash, source_hash, source_path, "
                "language_code, model, audio_seconds, segments_json, full_text, created_at) "
                "VALUES ('tr_evil', 'h2', ?, ?, 'en-IN', 't', 1.0, '[]', '', 0)",
                ("c" * 64, str(outside)),
            )
        response = client.get(f"/api/lectures/{lecture_id}/audio")
        assert response.status_code == 404
        assert "no longer cached" in response.json()["detail"]
