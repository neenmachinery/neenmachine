"""Rehearse board v1 cutover offline; only rehearsal.json survives in --scratch.

Use the candidate worktree's Python with -I. The existing scratch directory
must be empty, mode 0700, and outside the configured data root.
"""

import argparse
import hashlib
import json
import os
import re
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections import defaultdict
from contextlib import closing, contextmanager
from pathlib import Path

from nm_core import backup, config
from nm_svc_board import collaboration, layout, migration, render, scene, storage

ROOT = Path(__file__).resolve().parents[3]
BOARD_FIELDS = (
    "id",
    "title",
    "created_at",
    "updated_at",
    "created_by",
    "created_login",
    "updated_by",
    "updated_login",
)
COUNTS = (
    "board_count",
    "human_element_count",
    "semantic_element_count",
    "relationship_edge_count",
    "operation_count",
    "event_count",
    "open_turn_count",
    "point_pair_count",
    "pressure_value_count",
    "rendered_board_count",
    "render_warning_count",
)
FLAGS = (
    "board_list_urls_match",
    "history_matches",
    "candidate_gate_passed",
    "idempotent",
)


class CheckFailed(Exception):
    pass


def require(condition, check):
    if not condition:
        raise CheckFailed(check)


@contextmanager
def check(name):
    try:
        yield
    except CheckFailed:
        raise
    except Exception:  # noqa: BLE001 - Never disclose exceptions carrying copied content.
        raise CheckFailed(name) from None


def prove_imports():
    for module in (
        backup,
        config,
        collaboration,
        layout,
        migration,
        render,
        scene,
        storage,
    ):
        require(
            Path(module.__file__).resolve().is_relative_to(ROOT), "candidate_imports"
        )


def prove_revision(revision):
    def git(*args):
        return (
            subprocess.check_output(["git", *args], cwd=ROOT, stderr=subprocess.DEVNULL)
            .decode()
            .strip()
        )

    path = str(Path(__file__).resolve().relative_to(ROOT))
    with check("candidate_revision"):
        require(revision == git("rev-parse", "HEAD"), "candidate_revision")
        git("cat-file", "-e", f"HEAD:{path}")
        require(
            not git("status", "--porcelain", "--untracked-files=all"),
            "candidate_revision",
        )
        git("merge-base", "--is-ancestor", "origin/main", "HEAD")


@contextmanager
def read_db(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        require(
            [tuple(r) for r in db.execute("PRAGMA integrity_check")] == [("ok",)],
            "integrity",
        )
        require(not db.execute("PRAGMA foreign_key_check").fetchall(), "foreign_keys")
        yield db


def rows(db, query):
    return [dict(row) for row in db.execute(query)]


def by_board(rows):
    grouped = defaultdict(list)
    for row in rows:
        grouped[row["board_id"]].append(row)
    return grouped


def imported_history(events, turns):
    facts = [
        {
            **{
                key: event[key]
                for key in (
                    "board_id",
                    "actor_kind",
                    "actor_name",
                    "actor_login",
                    "occurred_at",
                )
            },
            "id": f"v1_event_{event['id']}",
            "board_revision": event["version"],
            "summary": event["summary"] or event["kind"].replace("_", " "),
        }
        for event in events
    ] + [
        {
            "id": f"v1_upgrade_{turn['id']}",
            "board_id": turn["board_id"],
            "board_revision": turn["version"],
            "occurred_at": turn["updated_at"],
            "actor_kind": "system",
            "actor_name": "board migration",
            "actor_login": None,
            "summary": "collaboration model upgraded",
        }
        for turn in turns
    ]
    return [
        dict(
            fact,
            forward_json="{}",
            inverse_json=None,
            revisions_json="{}",
            closure_json="{}",
        )
        for fact in facts
    ]


def capture_v2(path):
    with read_db(path) as db:
        require(migration._schema(db) == migration._known()[2], "v2_schema")
        return (
            rows(db, "SELECT * FROM boards ORDER BY updated_at DESC,id"),
            rows(db, "SELECT * FROM board_elements ORDER BY rowid"),
            rows(db, "SELECT * FROM board_operations ORDER BY cursor"),
        )


def board_list(boards):
    return [
        (f"/board/{b['id']}", b["title"], b["revision"], b["updated_at"])
        for b in boards
    ]


def reconcile(legacy, migrated, counts):
    before, events, turns = legacy
    boards, elements, operations = migrated
    expected = [
        dict({key: b[key] for key in BOARD_FIELDS}, revision=b["version"])
        for b in before
    ]
    require(
        boards == expected and board_list(boards) == board_list(expected),
        "board_list_urls",
    )
    require(
        [{k: v for k, v in op.items() if k != "cursor"} for op in operations]
        == imported_history(events, turns),
        "history_mapping",
    )
    counts.update(
        board_count=len(boards),
        operation_count=len(operations),
        event_count=len(events),
        open_turn_count=len(turns),
    )
    testing = [b["id"] for b in boards if b["title"] == "testing"]
    require(len(testing) == 1, "testing_board")
    per_board = by_board(elements)
    for board in before:
        records = per_board[board["id"]]
        with check("canonical_elements"):
            human, _ = scene.canonical_scene(json.loads(board["human_scene_json"]))
            # Recompute using the same production compositor and deterministic ID allocator,
            # then check semantic coverage independently against the original structure.
            expected_scene, _ = migration._convert(board)
            actual = [json.loads(row["element_json"]) for row in records]
            canonical, _ = scene.canonical_scene(actual)
            require(
                actual == canonical == expected_scene and actual[: len(human)] == human,
                "complete_elements",
            )
            generated = actual[len(human) :]
            require(
                {e["customData"]["board"]["semanticId"] for e in generated}
                == {
                    item["id"]
                    for item in json.loads(board["structure_json"])["items"]
                    if item["kind"] != "group"
                },
                "semantic_coverage",
            )
            for i, (row, element) in enumerate(zip(records, actual, strict=True)):
                require(
                    row["element_id"] == element["id"]
                    and row["revision"] == board["version"]
                    and row["actor_kind"] == ("human" if i < len(human) else "agent")
                    and (row["actor_name"], row["actor_login"], row["updated_at"])
                    == (
                        board["updated_by"],
                        board["updated_login"],
                        board["updated_at"],
                    ),
                    "element_metadata",
                )
        by_id = {e["id"]: e for e in actual}
        human_ids = {e["id"] for e in human}
        with check("relationships"):
            for element in human:
                require(
                    scene.relations(element) == scene.relations(by_id[element["id"]]),
                    "relationships",
                )
            for element in actual:
                require(scene.relations(element) <= by_id.keys(), "relationships")
            require(scene.closure(human_ids, by_id) == human_ids, "relationships")
        with check("production_render"):
            png, warnings = render.render_png(actual)
            require(png.startswith(b"\x89PNG\r\n\x1a\n"), "production_render")
        if board["id"] == testing[0]:
            with check("candidate_metrics"):
                ids = sorted(e["id"] for e in generated)
                require(ids, "candidate_metrics")
                layout.compose_cluster(
                    {"validate": ids, "existing": actual},
                    layout.compose_context(actual),
                )
                image, _ = render.render_png(actual, candidate_ids=ids)
                require(image.startswith(b"\x89PNG\r\n\x1a\n"), "candidate_metrics")
        counts["human_element_count"] += len(human)
        counts["semantic_element_count"] += len(generated)
        counts["relationship_edge_count"] += sum(
            len(scene.relations(e)) for e in actual
        )
        counts["point_pair_count"] += sum(len(e.get("points", [])) for e in actual)
        counts["pressure_value_count"] += sum(
            len(e.get("pressures", [])) for e in actual
        )
        counts["rendered_board_count"] += 1
        counts["render_warning_count"] += len(warnings)


def rehearse(source, scratch):
    prove_imports()
    with check("private_paths"):
        data_root = source.parent.parent.resolve(strict=True)
        resolved = source.resolve(strict=True)
        require(
            resolved == data_root / "board/board.db" and source.is_file(),
            "private_paths",
        )
        dest = scratch.resolve(strict=True)
        info = dest.stat()
        require(
            not scratch.is_symlink()
            and stat.S_ISDIR(info.st_mode)
            and stat.S_IMODE(info.st_mode) == 0o700
            and info.st_uid == os.getuid()
            and not dest.is_relative_to(data_root)
            and not data_root.is_relative_to(dest)
            and not any(dest.iterdir()),
            "private_paths",
        )
    with tempfile.TemporaryDirectory(dir=dest, prefix="board-release-") as work:
        target = Path(work) / "board/board.db"
        with check("online_backup"):
            target.parent.mkdir(mode=0o700)
            target.touch(mode=0o600, exist_ok=False)
            backup._snapshot(resolved, target)
            with target.open("rb") as file:
                digest = hashlib.file_digest(file, "sha256").hexdigest()
        with check("v1_inventory"), read_db(target) as db:
            require(migration._schema(db) == migration._known()[0], "v1_schema")
            legacy = (
                rows(db, "SELECT * FROM boards ORDER BY updated_at DESC,id"),
                rows(db, "SELECT * FROM board_events ORDER BY id"),
                rows(
                    db,
                    """SELECT t.id,t.board_id,b.version,b.updated_at FROM board_turns t
                    JOIN boards b ON b.id=t.board_id WHERE t.state IN ('waiting','active') ORDER BY t.id""",
                ),
            )
        previous = os.environ.get("NM_DATA_DIR")
        try:
            os.environ["NM_DATA_DIR"] = work
            with check("migration"):
                migration.migrate()
            with check("v2_inventory"):
                migrated = capture_v2(target)
            counts = dict.fromkeys(COUNTS, 0)
            reconcile(legacy, migrated, counts)
            with check("idempotence"):
                migration.migrate()
                require(migrated == capture_v2(target), "idempotence")
        finally:
            if previous is None:
                os.environ.pop("NM_DATA_DIR", None)
            else:
                os.environ["NM_DATA_DIR"] = previous
    return {
        "report_version": 1,
        "schema_version": 2,
        "table_count": 3,
        **counts,
        **dict.fromkeys(FLAGS, True),
        "snapshot_sha256": digest,
    }


def serialize(report):
    wire = json.dumps(report, sort_keys=True) + "\n"
    value = json.loads(wire)
    integers = (*COUNTS, "report_version", "schema_version", "table_count")
    require(set(value) == {*integers, *FLAGS, "snapshot_sha256"}, "report_allowlist")
    require(
        all(type(value[key]) is int and value[key] >= 0 for key in integers),
        "report_allowlist",
    )
    require(all(value[key] is True for key in FLAGS), "report_allowlist")
    require(re.fullmatch(r"[0-9a-f]{64}", value["snapshot_sha256"]), "report_allowlist")
    return wire


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("command", choices=["rehearse"])
    parser.add_argument("--config-root", type=Path, required=True)
    parser.add_argument("--scratch", type=Path, required=True)
    parser.add_argument("--revision", required=True)
    args = parser.parse_args()
    prove_revision(args.revision)
    prove_imports()
    with check("source_config"):
        env_file = args.config_root / ".env"
        require(env_file.is_file(), "source_config")
        root = config.data_dir(environ=config.read_env(env_file))
        require(root.is_absolute(), "source_config")
    wire = serialize(rehearse(root / "board/board.db", args.scratch))
    with check("private_report"):
        fd = os.open(
            args.scratch / "rehearsal.json", os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600
        )
        with os.fdopen(fd, "w") as file:
            file.write(wire)


def interrupted(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        main()
    except CheckFailed as exc:
        sys.exit(f"release check failed: {exc}")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - Fail closed without private diagnostics.
        sys.exit("release check failed: unexpected_or_interrupted")
