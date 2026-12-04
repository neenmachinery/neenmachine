"""Read-only deploy verifier for the artifacts trash-schema expansion.

  capture <artifacts dir> <pre.json>          before deploy, service stopped
  verify-expanded <artifacts dir> <pre.json>  after deploy, writes paused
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

NEW_COLUMNS = ("deleted_at", "trash_batch_id")
ADDED_SQL = ", deleted_at TEXT, trash_batch_id TEXT"
TRASHABLE = ("files", "folders")
ADDED = {
    "files_trash": [
        "index",
        "files",
        "CREATE INDEX files_trash ON files (deleted_at, trash_batch_id)",
    ],
    "folders_trash": [
        "index",
        "folders",
        "CREATE INDEX folders_trash ON folders (deleted_at, trash_batch_id)",
    ],
    "artifact_trash_batches": [
        "table",
        "artifact_trash_batches",
        None,
    ],  # see verify_expanded
    "sqlite_autoindex_artifact_trash_batches_1": [
        "index",
        "artifact_trash_batches",
        None,
    ],
}
BATCH_COLUMNS = [
    [0, "id", "TEXT", 0, None, 1, 0],
    [1, "root_type", "TEXT", 0, None, 0, 0],
    [2, "root_id", "TEXT", 0, None, 0, 0],
    [3, "deleted_at", "TEXT", 0, None, 0, 0],
]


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
    digest = sha256()
    names = ",".join(quote(column) for column in columns)
    for row in c.execute(f"SELECT {names} FROM {quote(table)} ORDER BY rowid"):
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
    """Everything the expansion must preserve, as JSON-compatible values."""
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


def capture(c, blobs: Path):
    pre, referenced = state(c, blobs)
    for table in TRASHABLE:
        names = {column[1] for column in pre["tables"][table]["columns"]}
        check(not names & set(NEW_COLUMNS), f"capture.not_expanded:{table}")
    check(not ADDED.keys() & pre["schema"].keys(), "capture.not_expanded:schema")
    # Startup deletes unreferenced blobs and backfills HTML previews; either
    # would make verify-expanded fail after the deploy, so refuse up front.
    check(pre["blobs"].keys() <= referenced, "capture.no_unreferenced_blobs")
    missing = c.execute(
        "SELECT name FROM files f WHERE NOT EXISTS"
        " (SELECT 1 FROM artifact_previews p WHERE p.artifact_id = f.id)"
    )
    check(not any(is_html(name) for (name,) in missing), "capture.no_preview_backfill")
    return pre


def verify_expanded(c, blobs: Path, pre: dict):
    post, _ = state(c, blobs)
    check(
        post["schema"].keys() == pre["schema"].keys() | ADDED.keys(), "schema.objects"
    )
    for name, (kind, table, sql) in ADDED.items():
        new = post["schema"][name]
        # The batch table's sql text is free-form; its columns are checked below.
        check(
            new[:2] == [kind, table] and (sql is None or new[2] == sql),
            f"schema.added:{name}",
        )
    for name, old in pre["schema"].items():
        kind, table, sql = post["schema"][name]
        if name in TRASHABLE:
            check(sql.count(ADDED_SQL) == 1, f"schema.sql_added_once:{name}")
            sql = sql.replace(ADDED_SQL, "", 1)
        check([kind, table, sql] == old, f"schema.sql_unchanged:{name}")
    batches = post["tables"].pop("artifact_trash_batches")
    check(batches["columns"] == BATCH_COLUMNS, "trash_batches.columns")
    check(batches["rows"] == 0, "trash_batches.empty")
    for table in TRASHABLE:
        old, new = pre["tables"][table], post["tables"][table]
        n = len(old["columns"])
        added = [
            [n + i, name, "TEXT", 0, None, 0, 0] for i, name in enumerate(NEW_COLUMNS)
        ]
        check(new["columns"] == old["columns"] + added, f"{table}.columns")
        trash = new["indexes"].pop(f"{table}_trash", None)
        check(trash is not None and trash[:3] == [0, "c", 0], f"{table}.trash_index")
        check(
            [r[2] for r in trash[3] if r[5]] == list(NEW_COLUMNS),
            f"{table}.trash_index_columns",
        )
        check(new["indexes"] == old["indexes"], f"{table}.indexes")
        check(new["foreign_keys"] == old["foreign_keys"], f"{table}.foreign_keys")
        check(new["rows"] == old["rows"], f"{table}.rows")
        # The deploy runs with writes paused, so pre-existing rows must not change.
        pre_columns = [column[1] for column in old["columns"]]
        check(rows_hash(c, table, pre_columns) == old["hash"], f"{table}.hash")
        nulls = c.execute(
            f"SELECT COUNT(*) FROM {table} WHERE deleted_at IS NOT NULL OR trash_batch_id IS NOT NULL"
        ).fetchone()[0]
        check(nulls == 0, f"{table}.new_columns_null")
    for table, old in pre["tables"].items():
        if table not in TRASHABLE:
            check(post["tables"][table] == old, f"{table}.unchanged")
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
                    "verify-expanded": verify_expanded,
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
