import sqlite3
from contextlib import closing

import pytest
from nm_core import db as nm_db

SCHEMA = """
CREATE TABLE parent (id INTEGER PRIMARY KEY);
CREATE TABLE child (
    id INTEGER PRIMARY KEY,
    parent INTEGER REFERENCES parent(id) DEFERRABLE INITIALLY DEFERRED
);
CREATE TABLE pet (owner INTEGER REFERENCES parent(id));
INSERT INTO parent VALUES (1);
"""


def busy(db):
    with closing(nm_db.connect("probe")) as other:
        other.execute("BEGIN IMMEDIATE")
        with nm_db.transaction(db, write=True):
            pass


def error_in_body(db):
    with nm_db.transaction(db, write=True):
        db.execute("INSERT INTO child VALUES (10, 1)")
        raise ValueError("body failed")


def failed_commit(db):
    with nm_db.transaction(db, write=True):
        db.execute("INSERT INTO child VALUES (10, 1)")
        db.execute("INSERT INTO child VALUES (11, 99)")  # checked at commit


def missing_parent(db):
    with nm_db.transaction(db, write=True):
        db.execute("INSERT INTO child VALUES (10, 1)")
        db.execute("INSERT INTO pet VALUES (99)")  # checked at once


@pytest.mark.parametrize(
    ("case", "raised", "match"),
    [
        (busy, nm_db.DatabaseBusy, "busy"),
        (error_in_body, ValueError, "body failed"),
        (failed_commit, sqlite3.IntegrityError, "FOREIGN KEY"),
        (missing_parent, sqlite3.IntegrityError, "FOREIGN KEY"),
    ],
)
def test_transaction_rolls_back_and_names_busy(
    case, raised, match, monkeypatch, tmp_path
):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setattr(nm_db, "BUSY_TIMEOUT", 0.001)
    with closing(nm_db.connect("probe")) as db:
        db.executescript(SCHEMA)
        with pytest.raises(raised, match=match):
            case(db)
        assert not db.in_transaction
        assert db.execute("SELECT count(*) AS n FROM child").fetchone()["n"] == 0
        with nm_db.transaction(db, write=True):
            db.execute("INSERT INTO child VALUES (12, 1)")
    with closing(nm_db.connect_file(tmp_path / "probe/probe.db", read_only=True)) as db:
        assert [tuple(row) for row in db.execute("SELECT * FROM child")] == [(12, 1)]


class FailingRollback(sqlite3.Connection):
    def rollback(self):
        raise sqlite3.OperationalError("rollback failed")


def test_failed_rollback_keeps_the_original_error(tmp_path, caplog):
    db = sqlite3.connect(tmp_path / "probe.db", factory=FailingRollback)
    with (
        closing(db),
        pytest.raises(ValueError, match="body failed"),
        nm_db.transaction(db, write=True),
    ):
        raise ValueError("body failed")
    assert "rollback failed" in caplog.text
