"""Owner scoping of the course-wide revision queue."""

from __future__ import annotations

import pytest

from .test_ownership import (  # noqa: F401 - shared sign-in fixtures
    ALICE_MARKER,
    BOB_MARKER,
    Student,
    _seed_lecture,
    _sign_in_as,
    clean_jwks,
    oauth,
    signing_key,
)


@pytest.fixture
def students_fixture(request):
    """Two signed-in students with separate cookie jars."""
    request.getfixturevalue("oauth")
    key = request.getfixturevalue("signing_key")
    from fastapi.testclient import TestClient

    from app.main import app

    with TestClient(app) as alice_client, TestClient(app) as bob_client:
        alice_id = _sign_in_as(
            alice_client, key, sub="sub-alice", email="alice@example.com"
        )
        bob_id = _sign_in_as(bob_client, key, sub="sub-bob", email="bob@example.com")
        yield (
            type("S", (), {"id": alice_id, "client": alice_client})(),
            type("S", (), {"id": bob_id, "client": bob_client})(),
        )


class TestRevisionScope:
    def test_the_global_due_queue_contains_only_my_cards(self, students_fixture):
        alice, bob = students_fixture
        _seed_lecture(alice.id, marker=ALICE_MARKER)
        _seed_lecture(bob.id, marker=BOB_MARKER)

        mine = alice.client.get("/api/flashcards?due_only=true")
        theirs = bob.client.get("/api/flashcards?due_only=true")

        assert mine.status_code == theirs.status_code == 200
        alice_ids = {card["id"] for card in mine.json()["cards"]}
        bob_ids = {card["id"] for card in theirs.json()["cards"]}
        assert alice_ids and bob_ids
        assert alice_ids.isdisjoint(bob_ids)
        card = next(iter(mine.json()["cards"]))
        assert "lecture_title" in card and isinstance(card["segment_ids"], list)
