"""Focused tests for media SQLite v1 foundation, random IDs, and active-only dedupe."""

from __future__ import annotations

import re
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest
from nm_svc_media import storage
from nm_svc_media.model import (
    CANDIDATE_STATES,
    CandidateFileInput,
    ConflictError,
    ValidationError,
)


def _video_file(
    relpath: str = "incoming/sample_2001.mkv",
    *,
    dev: int = 100,
    ino: int = 2000,
    size: int = 4096,
    mtime_ns: int = 1_700_000_000_000_000_000,
    sha256: str | None = None,
) -> CandidateFileInput:
    return CandidateFileInput(
        kind="video",
        current_relpath=relpath,
        source_dev=dev,
        source_ino=ino,
        size=size,
        mtime_ns=mtime_ns,
        sha256=sha256,
    )


def test_initialize_creates_v1_tables_and_is_idempotent(tmp_path: Path):
    db_path = tmp_path / "media" / "media.db"
    storage.initialize(db_path)
    storage.initialize(db_path)  # additive & idempotent

    with closing(sqlite3.connect(db_path)) as conn:
        tables = {
            row[0]
            for row in conn.execute(
                "SELECT name FROM sqlite_master WHERE type = 'table'"
            ).fetchall()
        }
        assert storage.V1_TABLES <= tables
        assert conn.execute("PRAGMA journal_mode").fetchone()[0] == "wal"


def test_random_candidate_ids_and_active_observation_correlation(tmp_path: Path):
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    sha = "a" * 64
    c1 = storage.create_observed_candidate(
        source_relpath="incoming/fixture_a.mkv",
        files=[_video_file("incoming/fixture_a.mkv", sha256=sha)],
        database=db_path,
    )
    assert re.fullmatch(r"[0-9a-f]{32}", c1.id)
    assert c1.state == "observing"
    assert c1.version == 1
    assert len(c1.files) == 1
    assert c1.files[0].is_active is True

    # Exact active observation correlates to c1.
    found = storage.find_active_observation(
        current_relpath="incoming/fixture_a.mkv",
        source_dev=100,
        source_ino=2000,
        size=4096,
        mtime_ns=1_700_000_000_000_000_000,
        sha256=sha,
        database=db_path,
    )
    assert found is not None
    assert found.id == c1.id

    # Changed inode or size does NOT match active observation.
    assert (
        storage.find_active_observation(
            current_relpath="incoming/fixture_a.mkv",
            source_dev=100,
            source_ino=2001,
            size=4096,
            mtime_ns=1_700_000_000_000_000_000,
            sha256=sha,
            database=db_path,
        )
        is None
    )
    assert (
        storage.find_active_observation(
            current_relpath="incoming/fixture_a.mkv",
            source_dev=100,
            source_ino=2000,
            size=8192,
            mtime_ns=1_700_000_000_000_000_000,
            sha256=sha,
            database=db_path,
        )
        is None
    )

    # Duplicate active observation on same current_relpath is rejected by SQLite index.
    with pytest.raises(ConflictError) as exc:
        storage.create_observed_candidate(
            source_relpath="incoming/fixture_a.mkv",
            files=[_video_file("incoming/fixture_a.mkv", ino=9999, sha256=sha)],
            database=db_path,
        )
    assert exc.value.code == "active_observation_conflict"


def test_terminal_states_release_path_and_inode_for_new_random_candidate(
    tmp_path: Path,
):
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    obs = _video_file("incoming/reused.mkv", dev=7, ino=42, size=100, mtime_ns=500)
    c1 = storage.create_observed_candidate(
        source_relpath="incoming/reused.mkv",
        files=[obs],
        database=db_path,
    )

    # Transition c1 to terminal `conflict`; trigger clears is_active on candidate_files.
    c1_terminal = storage.transition_candidate_state(
        c1.id,
        expected_version=1,
        new_state="conflict",
        review_reason="source_changed",
        database=db_path,
    )
    assert c1_terminal.state == "conflict"
    assert c1_terminal.version == 2
    assert c1_terminal.files[0].is_active is False
    assert (
        storage.find_active_by_relpath("incoming/reused.mkv", database=db_path) is None
    )

    # Exact same path + (dev, ino) + fingerprint can now create a new active candidate with a new random ID.
    c2 = storage.create_observed_candidate(
        source_relpath="incoming/reused.mkv",
        files=[obs],
        database=db_path,
    )
    assert c2.id != c1.id
    assert c2.files[0].is_active is True

    # Transition c2 to `imported`, then create c3 with identical path/inode/fingerprint too.
    storage.transition_candidate_state(
        c2.id,
        expected_version=1,
        new_state="imported",
        location="movies",
        database=db_path,
    )
    c3 = storage.create_observed_candidate(
        source_relpath="incoming/reused.mkv",
        files=[obs],
        database=db_path,
    )
    assert len({c1.id, c2.id, c3.id}) == 3

    # Stale expected_version fails CAS transition.
    with pytest.raises(ConflictError) as exc:
        storage.transition_candidate_state(
            c3.id,
            expected_version=99,
            new_state="failed",
            database=db_path,
        )
    assert exc.value.code == "version_conflict"


def test_sqlite_triggers_and_check_constraints_enforce_invariants(tmp_path: Path):
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    # Validation rejects absolute paths and traversal.
    for bad_path in (
        "/Volumes/nm-data/media/incoming/a.mkv",
        "../a.mkv",
        "incoming//a.mkv",
    ):
        with pytest.raises(ValidationError):
            storage.create_observed_candidate(
                source_relpath=bad_path,
                files=[_video_file("incoming/a.mkv")],
                database=db_path,
            )

    c1 = storage.create_observed_candidate(
        source_relpath="incoming/guard.mkv",
        files=[_video_file("incoming/guard.mkv")],
        database=db_path,
    )

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        # Direct attempt to desync is_active fails trigger.
        with pytest.raises(sqlite3.IntegrityError, match="is_active"):
            conn.execute(
                "UPDATE candidate_files SET is_active = 0 WHERE candidate_id = ?",
                (c1.id,),
            )
        # Direct attempt to insert absolute source_relpath fails CHECK.
        with pytest.raises(sqlite3.IntegrityError):
            conn.execute(
                """
                INSERT INTO candidates (
                  id, state, location, source_relpath, version, first_seen_at, updated_at
                ) VALUES (?, 'observing', 'incoming', '/abs/path.mkv', 1, '2026-01-01T00:00:00Z', '2026-01-01T00:00:00Z')
                """,
                ("b" * 32,),
            )


def test_status_summary_counts_and_oldest_pending_delivery(tmp_path: Path):
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    empty = storage.status_summary(database=db_path)
    assert set(empty.candidate_counts.keys()) == set(CANDIDATE_STATES)
    assert all(v == 0 for v in empty.candidate_counts.values())
    assert empty.pending_deliveries == 0
    assert empty.oldest_pending_delivery_at is None

    c1 = storage.create_observed_candidate(
        source_relpath="incoming/one.mkv",
        files=[_video_file("incoming/one.mkv", ino=1)],
        state="review",
        location="review",
        database=db_path,
    )
    c2 = storage.create_observed_candidate(
        source_relpath="incoming/two.mkv",
        files=[_video_file("incoming/two.mkv", ino=2)],
        state="imported",
        location="movies",
        database=db_path,
    )

    with closing(sqlite3.connect(db_path)) as conn:
        conn.execute("PRAGMA foreign_keys = ON")
        import_id = storage.new_id()
        conn.execute(
            """
            INSERT INTO imports (id, candidate_id, target_relpath, title, year, imported_at)
            VALUES (?, ?, 'Movies/Sample (2001)/Sample (2001).mkv', 'Sample', 2001, '2026-01-01T00:00:00Z')
            """,
            (import_id, c2.id),
        )
        conn.execute(
            """
            INSERT INTO delivery_outbox (import_id, kind, state, attempts, next_attempt_at)
            VALUES (?, 'jellyfin_refresh', 'delivered', 1, '2026-01-01T00:00:05Z')
            """,
            (import_id,),
        )
        conn.execute(
            """
            INSERT INTO delivery_outbox (import_id, kind, state, attempts, next_attempt_at)
            VALUES (?, 'timeline_post', 'pending', 2, '2026-01-01T00:05:00Z')
            """,
            (import_id,),
        )
        conn.commit()

    summary = storage.status_summary(database=db_path)
    assert summary.candidate_counts["review"] == 1
    assert summary.candidate_counts["imported"] == 1
    assert summary.candidate_counts["observing"] == 0
    assert summary.pending_deliveries == 1
    assert summary.oldest_pending_delivery_at == "2026-01-01T00:05:00Z"
    assert c1.id != c2.id
