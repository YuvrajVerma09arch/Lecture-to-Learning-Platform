"""Schema-migration tests.

The derived tables -- segments, topics, notes, flashcards -- can be
dropped and rebuilt; the transcript cannot, because it cost real credits
to produce. A schema bump has to keep two invariants:

* the transcript survives;
* a lecture that loses its derived rows stops claiming to be ready, so
  the UI never shows a "ready" lecture with no notes behind it.
"""

from __future__ import annotations

from app import db as db_mod


def _seed_ready_lecture(conn) -> str:
    """A finished lecture: transcript, segments, and a notes document."""
    lecture_id = db_mod.new_id("lec")
    conn.execute(
        """INSERT INTO lectures
             (id, title, original_filename, content_hash, audio_seconds,
              language_code, status, created_at, updated_at)
           VALUES (?,?,?,?,?,?,?,?,?)""",
        (
            lecture_id,
            "Lecture",
            "lecture.mp3",
            "src-hash",
            12.0,
            "en-IN",
            db_mod.STATUS_READY,
            db_mod.now(),
            db_mod.now(),
        ),
    )
    db_mod.store_transcript(
        conn,
        content_hash=db_mod.transcript_key("src-hash", language_code="en-IN", model="m"),
        source_hash="src-hash",
        source_path="/tmp/lecture.mp3",
        language_code="en-IN",
        audio_seconds=12.0,
        segments=[{"start_seconds": 0.0, "end_seconds": 4.0, "text": "hello"}],
        full_text="hello",
        model="m",
        gnani_job_id="job-1",
    )
    db_mod.replace_segments(
        conn, lecture_id, [{"start_seconds": 0.0, "end_seconds": 4.0, "text": "hello"}]
    )
    conn.execute(
        "INSERT INTO notes (id, lecture_id, document, summary, created_at) "
        "VALUES (?,?,?,?,?)",
        (db_mod.new_id("nt"), lecture_id, "# Notes", "", db_mod.now()),
    )
    conn.commit()
    return lecture_id


def _claim_previous_schema() -> None:
    """Record that the database was written by the previous schema."""
    with db_mod.get_conn() as conn:
        conn.execute("DELETE FROM schema_version")
        conn.execute("INSERT INTO schema_version (version) VALUES (1)")


class TestSchemaBump:
    def test_the_transcript_survives_and_ready_lectures_are_parked(self):
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            lecture_id = _seed_ready_lecture(conn)

        _claim_previous_schema()

        # The next connection runs the migration.
        with db_mod.get_conn() as conn:
            lecture = conn.execute(
                "SELECT * FROM lectures WHERE id=?", (lecture_id,)
            ).fetchone()
            assert lecture["status"] == db_mod.STATUS_FAILED
            assert lecture["failed_stage"] == db_mod.STAGE_SEGMENT
            assert "Upload the original recording again" in lecture["failure_reason"]

            # The expensive artefact is untouched...
            assert conn.execute("SELECT COUNT(*) c FROM transcripts").fetchone()["c"] == 1
            # ...and the rebuildable ones are gone.
            assert conn.execute("SELECT COUNT(*) c FROM segments").fetchone()["c"] == 0
            assert conn.execute("SELECT COUNT(*) c FROM notes").fetchone()["c"] == 0

            version = conn.execute("SELECT version FROM schema_version").fetchone()["version"]
            assert version == db_mod.SCHEMA_VERSION

    def test_a_lecture_that_already_failed_keeps_its_reason(self):
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            lecture_id = db_mod.new_id("lec")
            conn.execute(
                """INSERT INTO lectures
                     (id, title, original_filename, content_hash, audio_seconds,
                      language_code, status, failed_stage, failure_reason,
                      created_at, updated_at)
                   VALUES (?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    lecture_id,
                    "Lecture",
                    "lecture.mp3",
                    "src-hash",
                    12.0,
                    "en-IN",
                    db_mod.STATUS_FAILED,
                    db_mod.STAGE_NOTE,
                    "the model exploded",
                    db_mod.now(),
                    db_mod.now(),
                ),
            )
            conn.commit()

        _claim_previous_schema()

        with db_mod.get_conn() as conn:
            lecture = conn.execute(
                "SELECT * FROM lectures WHERE id=?", (lecture_id,)
            ).fetchone()
            assert lecture["status"] == db_mod.STATUS_FAILED
            assert lecture["failed_stage"] == db_mod.STAGE_NOTE
            assert lecture["failure_reason"] == "the model exploded"


class TestSchemaFastPath:
    """The per-request shortcut must never skip work that is still needed.

    ``get_conn`` runs on every request, so it checks the schema version and
    returns immediately when the database is already current. Every other
    case -- a fresh file, an old version, a newer build, the additive
    ``owner_id`` column, a version row with no tables -- has to fall through
    to the full migration.
    """

    def test_a_current_database_takes_the_fast_path(self):
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            assert db_mod._schema_is_current(conn) is True

    def test_a_fresh_file_is_not_current(self, tmp_path):
        path = tmp_path / "fresh.sqlite3"
        conn = db_mod._connect(path)
        try:
            assert db_mod._schema_is_current(conn) is False
        finally:
            conn.close()

    def test_an_older_version_is_not_current(self):
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version (version) VALUES (1)")
            conn.commit()
            assert db_mod._schema_is_current(conn) is False

    def test_a_newer_version_is_not_current(self):
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            conn.execute("DELETE FROM schema_version")
            conn.execute(
                "INSERT INTO schema_version (version) VALUES (?)",
                (db_mod.SCHEMA_VERSION + 1,),
            )
            conn.commit()
            assert db_mod._schema_is_current(conn) is False

    def test_a_missing_version_row_is_not_current(self):
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            conn.execute("DELETE FROM schema_version")
            conn.commit()
            assert db_mod._schema_is_current(conn) is False

    def test_a_missing_owner_column_is_not_current(self):
        """The additive migration does not bump the version, so a matching
        version row alone must not be taken as proof the schema is ready."""
        db_mod.init_db()
        # SQLite cannot drop a column on every version it has supported, so
        # rebuild the table without it to model an older file. Foreign keys
        # are off because the child rows have to survive the swap.
        with db_mod.get_conn() as conn:
            conn.executescript(
                """
                PRAGMA foreign_keys=OFF;
                CREATE TABLE lectures_old (
                    id TEXT PRIMARY KEY,
                    title TEXT NOT NULL,
                    original_filename TEXT NOT NULL,
                    content_hash TEXT NOT NULL,
                    audio_seconds REAL NOT NULL DEFAULT 0,
                    language_code TEXT NOT NULL DEFAULT 'en-IN',
                    status TEXT NOT NULL DEFAULT 'uploaded',
                    failed_stage TEXT,
                    failure_reason TEXT,
                    created_at REAL NOT NULL,
                    updated_at REAL NOT NULL
                );
                DROP TABLE lectures;
                ALTER TABLE lectures_old RENAME TO lectures;
                PRAGMA foreign_keys=ON;
                """
            )
            conn.commit()
            assert db_mod._schema_is_current(conn) is False

    def test_a_file_missing_the_new_indexes_still_gets_them(self):
        """The indexes were added without a version bump.

        A database written before they existed has the right version row
        and the right columns, so a check that only read those would take
        the fast path forever and never create the index.
        """
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            for index in db_mod.REQUIRED_LECTURE_INDEXES:
                conn.execute(f"DROP INDEX IF EXISTS {index}")
            conn.commit()
            assert db_mod._schema_is_current(conn) is False

        # The next request falls through to the full path once.
        with db_mod.get_conn() as conn:
            present = {r["name"] for r in conn.execute("PRAGMA index_list(lectures)")}
            assert db_mod.REQUIRED_LECTURE_INDEXES <= present
            assert db_mod._schema_is_current(conn) is True

            # The full path puts the column back.
            db_mod._ensure_schema(conn)
            columns = {r["name"] for r in conn.execute("PRAGMA table_info(lectures)")}
            assert "owner_id" in columns
            assert db_mod._schema_is_current(conn) is True


class TestMigrationStillRuns:
    def test_a_previous_version_still_rebuilds_the_derived_tables(self):
        """The shortcut must not stop a real upgrade from happening."""
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            _seed_ready_lecture(conn)
            conn.execute("DELETE FROM schema_version")
            conn.execute("INSERT INTO schema_version (version) VALUES (1)")
            conn.commit()

        with db_mod.get_conn() as conn:
            # The fast path declined, so the migration ran and cleared the
            # derived rows while keeping the transcript.
            assert conn.execute("SELECT COUNT(*) c FROM segments").fetchone()["c"] == 0
            assert conn.execute("SELECT COUNT(*) c FROM transcripts").fetchone()["c"] == 1


class TestLectureIndexes:
    """The indexes the lecture list and the flashcard deck depend on."""

    def test_the_list_query_uses_the_owner_index(self):
        db_mod.init_db()
        with db_mod.get_conn() as conn:
            plan = [
                row[3]
                for row in conn.execute(
                    "EXPLAIN QUERY PLAN "
                    "SELECT * FROM lectures WHERE owner_id=? "
                    "ORDER BY created_at DESC LIMIT 100",
                    ("anonymous",),
                )
            ]
        joined = " ".join(plan)
        # Without the index this is a SCAN of every lecture plus a temp
        # B-tree for the sort; with it, the owner bounds the scan and the
        # order comes from the index.
        assert "SEARCH lectures USING INDEX idx_lectures_owner_created" in joined
        assert "TEMP B-TREE" not in joined
