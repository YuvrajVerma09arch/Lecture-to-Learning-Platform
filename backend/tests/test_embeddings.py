"""Semantic ranking.

The corpus search is a brute-force cosine over a few hundred vectors, so
the arithmetic is the hot path of every doubt question. These tests pin
the behaviour the rewrite must preserve: the same ranking, the same
scores, and a sensible answer for degenerate vectors.
"""

from __future__ import annotations

import math

import pytest

from app.retrieval import embeddings as emb


def _seed(conn, vectors: list[list[float]]) -> list[int]:
    conn.execute(
        "INSERT INTO lectures (id, title, original_filename, content_hash, "
        "audio_seconds, language_code, status, created_at, updated_at) "
        "VALUES ('lec_sem','Sem','s.mp3','h',60.0,'en-IN','ready',0,0)"
    )
    ids: list[int] = []
    for seq in range(len(vectors)):
        cur = conn.execute(
            "INSERT INTO segments (lecture_id, seq, start_seconds, end_seconds, text) "
            "VALUES ('lec_sem', ?, ?, ?, ?)",
            (seq, seq * 5.0, seq * 5.0 + 4.0, f"segment {seq}"),
        )
        ids.append(cur.lastrowid)
    emb.store_embeddings(conn, segment_ids=ids, vectors=vectors)
    conn.commit()
    return ids


def _reference_cosine(a: list[float], b: list[float]) -> float:
    """The original implementation, kept here as the oracle."""
    dot = 0.0
    na = 0.0
    nb = 0.0
    for x, y in zip(a, b, strict=False):
        dot += x * y
        na += x * x
        nb += y * y
    if na == 0.0 or nb == 0.0:
        return 0.0
    return dot / (math.sqrt(na) * math.sqrt(nb))


class TestCosine:
    def test_it_matches_the_reference_implementation(self):
        a = [0.3, -0.7, 1.2, 0.0, 2.5]
        b = [-0.2, 0.4, 0.9, 3.0, -1.1]
        assert emb.cosine(a, b) == pytest.approx(_reference_cosine(a, b), abs=1e-12)

    def test_identical_vectors_are_one(self):
        v = [0.5, -1.5, 2.0]
        assert emb.cosine(v, v) == pytest.approx(1.0)

    def test_orthogonal_vectors_are_zero(self):
        assert emb.cosine([1.0, 0.0], [0.0, 1.0]) == pytest.approx(0.0)

    def test_mismatched_lengths_are_zero(self):
        assert emb.cosine([1.0, 2.0], [1.0]) == 0.0

    def test_an_empty_vector_is_zero(self):
        assert emb.cosine([], []) == 0.0
        assert emb.cosine([1.0, 2.0], [0.0, 0.0]) == 0.0


class TestRanking:
    def test_the_closest_vector_is_first(self, db_conn):
        query = [1.0, 0.0, 0.0]
        ids = _seed(
            db_conn,
            [
                [0.9, 0.1, 0.0],   # close
                [0.0, 1.0, 0.0],   # orthogonal
                [0.7, 0.7, 0.0],   # further
            ],
        )
        ranked = emb.semantic_search(db_conn, query, lecture_id="lec_sem", limit=3)
        assert [seg.segment_id for seg, _ in ranked][0] == ids[0]

    def test_scores_match_the_reference_ranking(self, db_conn):
        query = [0.4, -0.2, 1.0, 0.7]
        vectors = [
            [0.1, 0.9, -0.3, 0.2],
            [0.5, 0.5, 0.5, 0.5],
            [-0.4, 0.1, 0.8, 0.6],
        ]
        _seed(db_conn, vectors)
        ranked = emb.semantic_search(
            db_conn, query, lecture_id="lec_sem", limit=10
        )
        expected = sorted(
            (_reference_cosine(query, v) for v in vectors), reverse=True
        )
        # The corpus round-trips through float32 (the storage format), so
        # the scores agree to float32 precision, not to float64's last bit.
        assert [score for _, score in ranked] == pytest.approx(expected, abs=1e-6)

    def test_a_stored_vector_with_no_magnitude_is_skipped(self, db_conn):
        _seed(db_conn, [[0.0, 0.0, 0.0], [1.0, 0.0, 0.0]])
        ranked = emb.semantic_search(
            db_conn, [1.0, 0.0, 0.0], lecture_id="lec_sem", limit=10
        )
        # A zero vector has no direction; it must not divide by zero or
        # rank as a match.
        assert len(ranked) == 1

    def test_an_empty_query_returns_nothing(self, db_conn):
        _seed(db_conn, [[1.0, 0.0, 0.0]])
        assert emb.semantic_search(
            db_conn, [0.0, 0.0, 0.0], lecture_id="lec_sem", limit=10
        ) == []

    def test_the_limit_is_honoured(self, db_conn):
        _seed(db_conn, [[float(i + 1), 1.0, 0.0] for i in range(6)])
        ranked = emb.semantic_search(
            db_conn, [1.0, 0.0, 0.0], lecture_id="lec_sem", limit=2
        )
        assert len(ranked) == 2
