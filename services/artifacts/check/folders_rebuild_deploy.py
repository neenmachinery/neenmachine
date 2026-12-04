"""Read-only deploy verifier for the artifacts folders rebuild (slice 16).

  capture <artifacts dir> <pre.json>          before deploy, service stopped
  verify-rebuilt <artifacts dir> <pre.json>   after deploy, writes paused
  verify-restored <artifacts dir> <pre.json>  after a restore

<artifacts dir> holds artifacts.db; blobs are read from NM_ARTIFACTS_DIR or
<artifacts dir>/blobs, the same rule the service uses. Never writes the
database or blobs.
Exits 1 and prints the failing check name.
"""

import json
import os
import re
import sqlite3
import sys
from contextlib import closing
from hashlib import file_digest, sha256
from pathlib import Path

from nm_svc_artifacts.presentation import is_html

ROOT_NAME_SQL = (
    "CREATE UNIQUE INDEX folders_root_name ON folders"
    " (coalesce(parent_id, ''), name) WHERE deleted_at IS NULL"
)
FOLDER_COLUMNS = [
    "id",
    "parent_id",
    "name",
    "created_at",
    "deleted_at",
    "trash_batch_id",
]
FOLDER_INDEXES = ["folders_root_name", "folders_trash", "sqlite_autoindex_folders_1"]


class Failed(Exception):
    pass


def check(ok, name):
    if not ok:
        raise Failed(name)


def connect(db: Path):
    wal, shm = (db.with_name(db.name + s).exists() for s in ("-wal", "-shm"))
    check(db.is_file() and not db.is_symlink(), "db.file")
    check(wal == shm, "db.wal_shm_pair")
    check(not db.with_name(db.name + "-journal").exists(), "db.no_rollback_journal")
    # Without a WAL, read-only WAL databases cannot open unless immutable.
    mode = "?mode=ro" if wal else "?mode=ro&immutable=1"
    c = sqlite3.connect(db.as_uri() + mode, uri=True, isolation_level=None)
    c.execute("PRAGMA query_only=ON")
    c.execute("BEGIN")  # one snapshot for every read below
    return c


def quote(name):
    check(re.fullmatch(r"[A-Za-z_][A-Za-z0-9_]*", name), f"schema.name:{name}")
    return f'"{name}"'


def rows_hash(c, table, columns):
    # rowid is part of the hash: the rebuild must copy rows, not renumber them.
    digest = sha256()
    names = ",".join(quote(column) for column in columns)
    for row in c.execute(f"SELECT rowid, {names} FROM {quote(table)} ORDER BY rowid"):
        digest.update(repr(tuple(row)).encode() + b"\n")
    return digest.hexdigest()


def blob_inventory(root: Path):
    check(root.is_dir() and not root.is_symlink(), "blobs.root")
    blobs = {}
    for path in sorted(root.rglob("*")):
        check(not path.is_symlink(), f"blobs.symlink:{path}")
        if path.is_dir():
            continue
        check(path.is_file(), f"blobs.regular_file:{path}")
        with path.open("rb") as file:
            digest = file_digest(file, "sha256").hexdigest()
        relative = path.relative_to(root)
        check(relative.parts == (digest[:2], digest), f"blobs.digest_name:{relative}")
        blobs[digest] = path.stat().st_size
    return blobs


def state(c, blobs: Path):
    """Everything the rebuild must preserve, as JSON-compatible values."""
    blobs = blob_inventory(blobs)
    check(
        c.execute("PRAGMA integrity_check").fetchall() == [("ok",)],
        "db.integrity_check",
    )
    check(
        c.execute("PRAGMA foreign_key_check").fetchall() == [], "db.foreign_key_check"
    )
    schema = {
        name: [kind, table, sql]
        for kind, name, table, sql in c.execute(
            "SELECT type, name, tbl_name, sql FROM sqlite_schema ORDER BY name"
        )
    }
    tables = {}
    for name, (kind, _, _) in schema.items():
        if kind != "table":
            continue
        q = quote(name)
        columns = [list(r) for r in c.execute(f"PRAGMA table_xinfo({q})")]
        indexes = {
            index: [
                unique,
                origin,
                partial,
                [list(r) for r in c.execute(f"PRAGMA index_xinfo({quote(index)})")],
            ]
            for _, index, unique, origin, partial in c.execute(
                f"PRAGMA index_list({q})"
            )
        }
        tables[name] = {
            "columns": columns,
            "indexes": indexes,
            "foreign_keys": [
                list(r) for r in c.execute(f"PRAGMA foreign_key_list({q})")
            ],
            "rows": c.execute(f"SELECT COUNT(*) FROM {q}").fetchone()[0],
            "hash": rows_hash(c, name, [column[1] for column in columns]),
        }
    sizes = {
        table: list(
            c.execute(
                f"SELECT COALESCE(SUM(size), 0), COUNT(DISTINCT sha256) FROM {table}"
            ).fetchone()
        )
        for table in ("files", "page_assets")
    }
    referenced = {r[0] for r in c.execute("SELECT sha256 FROM blob_references")}
    check(referenced <= blobs.keys(), "blobs.referenced_present")
    return {
        "schema": schema,
        "tables": tables,
        "sizes": sizes,
        "blobs": blobs,
    }, referenced


def key_columns(index):
    # cid -2 is an expression key; the floor index keyed name (cid 2) alone.
    return [r[1] for r in index[3] if r[5]]


def capture(c, blobs: Path):
    pre, referenced = state(c, blobs)
    folders = pre["tables"]["folders"]
    check(
        [column[1] for column in folders["columns"]] == FOLDER_COLUMNS,
        "capture.floor_columns",
    )
    indexes = folders["indexes"]
    check(
        [name for name, index in indexes.items() if index[1] == "u"]
        == ["sqlite_autoindex_folders_2"],
        "capture.floor_unique_constraint",
    )
    check(key_columns(indexes["folders_root_name"]) == [2], "capture.floor_root_name")
    # Startup deletes unreferenced blobs and backfills HTML previews; either
    # would make verify-rebuilt fail after the deploy, so refuse up front.
    check(pre["blobs"].keys() <= referenced, "capture.no_unreferenced_blobs")
    missing = c.execute(
        "SELECT name FROM files f WHERE NOT EXISTS"
        " (SELECT 1 FROM artifact_previews p WHERE p.artifact_id = f.id)"
    )
    check(not any(is_html(name) for (name,) in missing), "capture.no_preview_backfill")
    return pre


def verify_rebuilt(c, blobs: Path, pre: dict):
    post, _ = state(c, blobs)
    expected = dict(pre["schema"])
    del expected["sqlite_autoindex_folders_2"]  # the table UNIQUE is gone
    check(post["schema"].keys() == expected.keys(), "schema.objects")
    for name, old in expected.items():
        if name not in ("folders", "folders_root_name"):
            check(post["schema"][name] == old, f"schema.sql_unchanged:{name}")
    kind, table, sql = post["schema"]["folders_root_name"]
    check(
        [kind, table, " ".join(sql.split())] == ["index", "folders", ROOT_NAME_SQL],
        "folders_root_name.sql",
    )
    old, new = pre["tables"]["folders"], post["tables"]["folders"]
    for key in ("columns", "foreign_keys", "rows", "hash"):
        check(new[key] == old[key], f"folders.{key}")
    check(sorted(new["indexes"]) == FOLDER_INDEXES, "folders.indexes")
    for name in ("folders_trash", "sqlite_autoindex_folders_1"):
        check(new["indexes"][name] == old["indexes"][name], f"folders.index:{name}")
    root_name = new["indexes"]["folders_root_name"]
    check(
        root_name[:3] == [1, "c", 1] and key_columns(root_name) == [-2, 2],
        "folders.root_name_index",
    )
    # files keeps its schema text, so it still references folders(id).
    for name, old in pre["tables"].items():
        if name != "folders":
            check(post["tables"][name] == old, f"{name}.unchanged")
    check(post["sizes"] == pre["sizes"], "sizes")
    check(post["blobs"] == pre["blobs"], "blobs")


def verify_restored(c, blobs: Path, pre: dict):
    post, _ = state(c, blobs)
    for key, value in pre.items():
        check(post[key] == value, f"restored.{key}")


def main(argv):
    command, data, path = argv
    data, path = Path(data).resolve(), Path(path).resolve()
    blobs = Path(os.getenv("NM_ARTIFACTS_DIR") or data / "blobs").expanduser()
    try:
        with closing(connect(data / "artifacts.db")) as c:
            if command == "capture":
                check(not path.exists(), "capture.output_absent")
                check(not path.is_relative_to(data), "capture.output_outside_data")
                check(
                    not path.is_relative_to(blobs.resolve()),
                    "capture.output_outside_blobs",
                )
                pre = capture(c, blobs)
                path.write_text(json.dumps(pre, indent=1, sort_keys=True))
            else:
                verify = {
                    "verify-rebuilt": verify_rebuilt,
                    "verify-restored": verify_restored,
                }
                pre = json.loads(path.read_text())
                verify[command](c, blobs, pre)
    except Failed as failure:
        print(f"FAIL {command}: {failure}", file=sys.stderr)
        return 1
    blobs = pre["blobs"]
    print(
        f"PASS {command}: {len(pre['tables'])} tables, {len(blobs)} blobs, {sum(blobs.values())} bytes"
    )
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
