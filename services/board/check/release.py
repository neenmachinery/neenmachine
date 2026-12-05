"""Rehearse the board cutover from a published platform backup set.

Use the clean candidate worktree's Python with -I and macOS sandbox-exec.
Scratch must be private (0700) and empty. Only rehearsal.json survives.
Audit checks the separate synthetic visual matrix; supply optional forbidden
strings in NM_BOARD_RELEASE_FORBIDDEN (one per line).
"""

import argparse
import hashlib
import json
import os
import re
import shutil
import signal
import sqlite3
import stat
import subprocess
import sys
import tempfile
from collections import defaultdict
from contextlib import closing, contextmanager
from itertools import count, product
from pathlib import Path
from string import Template
from types import MappingProxyType

from nm_core import backup
from nm_svc_board import collaboration, layout, migration, render, scene, storage
from nm_svc_board.model import BoardError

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
    "imported_undo_blocked",
    "candidate_gate_passed",
    "idempotent",
)

THRESHOLDS = (
    "node_aspect",
    "text_padding_x_px",
    "text_padding_y_px",
    "label_lines",
    "outside_frame",
    "expanded_overlap_px2",
    "connection_obstacles",
    "connection_crossings",
    "cluster_aspect",
    "cluster_density",
    "peer_row_alignment_px",
    "peer_column_alignment_px",
    "peer_gap_px",
)


class CheckFailed(Exception):
    pass


# Reserve these statuses for fixed guarded-child checks, not launcher errors.
_CHILD_CHECKS = MappingProxyType(
    {
        81: "candidate_imports",
        88: "v1_inventory",
        89: "v1_schema",
        90: "integrity",
        91: "migration",
        92: "v2_inventory",
        93: "board_list_urls",
        94: "history_mapping",
        95: "testing_board",
        96: "canonical_elements",
        97: "complete_elements",
        98: "element_metadata",
        99: "semantic_elements",
        100: "legacy_group_facts",
        101: "semantic_relationships",
        102: "relationships",
        103: "production_render",
        104: "candidate_metrics",
        105: "idempotence",
        106: "report_allowlist",
        107: "private_report",
        109: "reconciliation",
        110: "private_sandbox",
        111: "v2_schema",
        112: "foreign_keys",
        113: "imported_undo",
    }
)
_UNEXPECTED = "unexpected_or_interrupted"


def _guarded_exit(command, *args):
    try:
        return command(*args)
    except CheckFailed as exc:
        return next(
            (code for code, name in _CHILD_CHECKS.items() if exc.args == (name,)), 1
        )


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


def prove_revision(revision=None):
    def git(*args):
        return (
            subprocess.check_output(["git", *args], cwd=ROOT, stderr=subprocess.DEVNULL)
            .decode()
            .strip()
        )

    path = str(Path(__file__).resolve().relative_to(ROOT))
    with check("candidate_revision"):
        head = git("rev-parse", "HEAD")
        require(revision is None or revision == head, "candidate_revision")
        git("cat-file", "-e", f"HEAD:{path}")
        require(
            not git("status", "--porcelain", "--untracked-files=all"),
            "candidate_revision",
        )
        git("merge-base", "--is-ancestor", "origin/main", "HEAD")
        return head


@contextmanager
def read_db(path):
    with closing(sqlite3.connect(path.as_uri() + "?mode=ro", uri=True)) as db:
        db.row_factory = sqlite3.Row
        db.execute("BEGIN")
        yield db


def verify_db(db):
    require(
        [tuple(r) for r in db.execute("PRAGMA integrity_check")] == [("ok",)],
        "integrity",
    )
    require(not db.execute("PRAGMA foreign_key_check").fetchall(), "foreign_keys")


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
        verify_db(db)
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


def _reconcile_inventory(before, events, turns, boards, operations):
    expected = [
        dict({key: b[key] for key in BOARD_FIELDS}, revision=b["version"])
        for b in before
    ]
    require(
        [{key: b[key] for key in (*BOARD_FIELDS, "revision")} for b in boards]
        == expected
        and board_list(boards) == board_list(expected),
        "board_list_urls",
    )
    require(
        [{k: v for k, v in op.items() if k != "cursor"} for op in operations]
        == imported_history(events, turns),
        "history_mapping",
    )
    return {
        "board_count": len(boards),
        "operation_count": len(operations),
        "event_count": len(events),
        "open_turn_count": len(turns),
    }


def _canonical_elements(board, records):
    with check("canonical_elements"):
        human, _ = scene.canonical_scene(json.loads(board["human_scene_json"]))
        actual = [json.loads(row["element_json"]) for row in records]
        canonical, _ = scene.canonical_scene(actual)
        require(
            actual == canonical and actual[: len(human)] == human, "complete_elements"
        )
    for i, (row, element) in enumerate(zip(records, actual, strict=True)):
        require(
            row["element_id"] == element["id"]
            and row["revision"] == board["version"]
            and row["actor_kind"] == ("human" if i < len(human) else "agent")
            and row["cluster_id"] == (None if i < len(human) else f"m_{board['id']}")
            and row["tombstone_json"] is None
            and (row["actor_name"], row["actor_login"], row["updated_at"])
            == (board["updated_by"], board["updated_login"], board["updated_at"]),
            "element_metadata",
        )
    return human, actual, actual[len(human) :]


_PRIMARY_PART = {"node": "node", "container": "container", "text": "text"}


def _source_parts(items):
    # Only semantic facts, not a second layout or a generated expected scene.
    for ident, item in items.items():
        match item["kind"]:
            case "node":
                shape = {
                    "box": "rectangle",
                    "database": "rectangle",
                    "ellipse": "ellipse",
                    "diamond": "diamond",
                }[item["shape"]]
                yield (ident, "node"), (shape, "primary", None)
                yield (ident, "node-label"), ("text", "primary", item["label"])
            case "text":
                yield (ident, "text"), ("text", "muted", item["text"])
            case "container":
                yield (ident, "container"), ("frame", "heading", None)
                yield (ident, "title"), ("text", "heading", item["label"])
            case "connection":
                yield (ident, "connection"), ("arrow", "connection", None)
                if item.get("label"):
                    yield (ident, "connection-label"), ("text", "muted", item["label"])
            case "group":
                pass  # A group has no element of its own.
            case _:
                raise CheckFailed("semantic_elements")


def _source_groups(items):
    memberships = defaultdict(set)
    for ident, item in items.items():
        if item["kind"] == "group":
            for member in item["members"]:
                require(
                    items[member]["kind"] in _PRIMARY_PART, "semantic_relationships"
                )
                memberships[member].add(ident)
    return memberships


def _visible_words(text):
    # Soft wraps and runs of breakable spaces may differ; NBSP and glyphs may not.
    trimmed = "\n".join(line.strip("\u00a0 ") for line in text.split("\n"))
    return re.findall(
        r"[^ \r\n\t\v\f\u1680\u2000-\u200A\u2028\u2029\u202F\u205F\u3000\uFEFF]+",
        trimmed,
    )


def _expected_metadata(layout_id, item, part, role, pattern):
    ident = item["id"]
    facts = {
        "semanticId": ident,
        "part": part,
        "role": role,
        "semanticType": item["kind"],
        "pattern": pattern,
        "layoutGroupId": layout_id,
    }
    if part == "node":
        facts["legacyShape"] = item["shape"]
    if part == "container":
        facts["legacyDirection"] = item["direction"]
    return facts


def _element_facts(items, generated, expected, names, layout_id):
    actual = {}
    pattern = (
        "flow" if any(i["kind"] == "connection" for i in items.values()) else "cluster"
    )
    for element in generated:
        meta = element["customData"]["board"]
        ident, part = key = (meta["semanticId"], meta["part"])
        require(key in expected and key not in actual, "semantic_elements")
        shape, role, text = expected[key]
        item = items[ident]
        facts = _expected_metadata(layout_id, item, part, role, pattern)
        require(meta == facts, "semantic_elements")
        require(element["id"] == names[f"{ident}:{part}"], "semantic_elements")
        require(element["type"] == shape and not element["locked"], "semantic_elements")
        if text is not None:
            require(
                element["originalText"] == text
                and _visible_words(element["text"]) == _visible_words(text),
                "semantic_elements",
            )
        actual[key] = element
    require(actual.keys() == expected.keys(), "semantic_elements")
    return actual


def _endpoint(items, ident):
    return ident, _PRIMARY_PART[items[ident]["kind"]]


def _source_parent(items, item, part):
    if part == "title":
        return item["id"]
    if item["kind"] != "connection":
        return item["parent"]
    left, right = (items[item[key]]["parent"] for key in ("from", "to"))
    return left if left == right else "root"


def _edge_facts(items, parts):
    bound = defaultdict(set)
    for (ident, part), element in parts.items():
        item = items[ident]
        endpoints = []
        if part == "connection":
            endpoints = [
                parts[_endpoint(items, item[key])]["id"] for key in ("from", "to")
            ]
            require(
                [element[k]["elementId"] for k in ("startBinding", "endBinding")]
                == endpoints,
                "semantic_relationships",
            )
            require(
                (element["startArrowhead"], element["endArrowhead"]) == (None, "arrow"),
                "semantic_relationships",
            )
        for endpoint in endpoints:
            bound[endpoint].add((element["id"], "arrow"))
        owner = parts[(ident, "node")]["id"] if part == "node-label" else None
        require(element.get("containerId") == owner, "semantic_relationships")
        if owner is not None:
            bound[owner].add((element["id"], "text"))
    return bound


def _semantic_relationships(items, groups, parts):
    bound = _edge_facts(items, parts)
    for (ident, part), element in parts.items():
        parent = _source_parent(items, items[ident], part)
        frame = parts[(parent, "container")]["id"] if parent != "root" else None
        require(
            element["frameId"] == frame and set(element["groupIds"]) == groups[ident],
            "semantic_relationships",
        )
        require(
            {(r["id"], r["type"]) for r in element["boundElements"] or ()}
            == bound[element["id"]],
            "semantic_relationships",
        )


def _container_direction(items, parts):
    children = defaultdict(list)
    for ident, item in items.items():
        if item["kind"] in _PRIMARY_PART:
            children[item["parent"]].append(parts[_endpoint(items, ident)])
    for ident, children_in_frame in children.items():
        if ident == "root" or len(children_in_frame) < 2:
            continue
        a, b = children_in_frame[:2]
        arranged = (
            (b["x"] > a["x"] and b["y"] == a["y"])
            if items[ident]["direction"] == "right"
            else (b["x"] == a["x"] and b["y"] > a["y"])
        )
        require(arranged, "semantic_relationships")


def _expected_names(board_id, namespace, domain, keys, occupied):
    """Release-only oracle for the documented persisted naming contract."""
    result = {}
    for key in sorted(set(keys)):
        for probe in count():
            if domain == "l" and probe == 0:
                candidate = namespace
            else:
                tokens = [board_id, namespace, key]
                if domain == "e" or probe:
                    tokens.append(str(probe))
                digest = hashlib.sha256("\0".join(tokens).encode("utf-8")).hexdigest()
                candidate = f"{domain}_{digest[:40]}"
            if candidate not in occupied:
                occupied.add(candidate)
                result[key] = candidate
                break
    return result


def _source_element_claims(human):
    ids = {element["id"] for element in human}
    for element in human:
        ids.update(
            element[key] for key in ("frameId", "containerId") if element.get(key)
        )
        ids.update(ref["id"] for ref in element.get("boundElements") or ())
        ids.update(
            element[key]["elementId"]
            for key in ("startBinding", "endBinding")
            if element.get(key)
        )
    return ids


def _reconcile_semantics(board, facts, human, generated):
    with check("semantic_elements"):
        document = json.loads(board["structure_json"])
        require(document["format"] == "board/v1", "semantic_elements")
        items = {item["id"]: item for item in document["items"]}
        require(len(items) == len(document["items"]), "semantic_elements")
        expected = dict(_source_parts(items))
        namespace = f"m_{board['id']}"
        names = _expected_names(
            board["id"],
            namespace,
            "e",
            (f"{ident}:{part}" for ident, part in expected),
            _source_element_claims(human),
        )
        group_ids = _expected_names(
            board["id"],
            namespace,
            "g",
            (
                f"{namespace}:{ident}"
                for ident, item in items.items()
                if item["kind"] == "group"
            ),
            {group for element in human for group in element["groupIds"]},
        )
        layout_id = _expected_names(
            board["id"],
            namespace,
            "l",
            [namespace],
            {
                element.get("customData", {}).get("board", {}).get("layoutGroupId")
                for element in human
            },
        )[namespace]
        parts = _element_facts(items, generated, expected, names, layout_id)
    with check("legacy_group_facts"):
        expected = {
            ident: item["label"]
            for ident, item in items.items()
            if item["kind"] == "group"
        }
        require(
            facts
            == json.dumps(
                expected, ensure_ascii=False, separators=(",", ":"), sort_keys=True
            ),
            "legacy_group_facts",
        )
    with check("semantic_relationships"):
        groups = defaultdict(
            set,
            {
                ident: {group_ids[f"{namespace}:{group}"] for group in memberships}
                for ident, memberships in _source_groups(items).items()
            },
        )
        require(
            len(set(group_ids.values())) == len(group_ids), "semantic_relationships"
        )
        _semantic_relationships(items, groups, parts)
        _container_direction(items, parts)


def _reconcile_relationships(human, actual):
    with check("relationships"):
        by_id = {e["id"]: e for e in actual}
        human_ids = {e["id"] for e in human}
        for element in human:
            require(
                scene.relations(element) == scene.relations(by_id[element["id"]]),
                "relationships",
            )
        generated_ids = by_id.keys() - human_ids
        for domain in (human_ids, generated_ids):
            require(
                all(scene.relations(by_id[i]) <= domain for i in domain),
                "relationships",
            )
        require(scene.closure(human_ids, by_id) == human_ids, "relationships")


def _render_metrics(actual, generated, testing):
    with check("production_render"):
        png, warnings = render.render_png(actual)
        require(png.startswith(b"\x89PNG\r\n\x1a\n"), "production_render")
    if testing:
        with check("candidate_metrics"):
            ids = sorted(e["id"] for e in generated)
            require(ids, "candidate_metrics")
            layout.compose_cluster(
                {"validate": ids, "existing": actual}, layout.compose_context(actual)
            )
            image, _ = render.render_png(actual, candidate_ids=ids)
            require(image.startswith(b"\x89PNG\r\n\x1a\n"), "candidate_metrics")
    return {
        "rendered_board_count": 1,
        "render_warning_count": len(warnings),
        "relationship_edge_count": sum(len(scene.relations(e)) for e in actual),
        "point_pair_count": sum(len(e.get("points", [])) for e in actual),
        "pressure_value_count": sum(len(e.get("pressures", [])) for e in actual),
    }


def reconcile(legacy, migrated, counts):
    before, events, turns = legacy
    boards, elements, operations = migrated
    counts.update(_reconcile_inventory(before, events, turns, boards, operations))
    testing = [b["id"] for b in boards if b["title"] == "testing"]
    require(len(testing) == 1, "testing_board")
    per_board = by_board(elements)
    facts = {b["id"]: b["legacy_group_facts_json"] for b in boards}
    for board in before:
        human, actual, generated = _canonical_elements(board, per_board[board["id"]])
        _reconcile_semantics(board, facts[board["id"]], human, generated)
        _reconcile_relationships(human, actual)
        counts["human_element_count"] += len(human)
        counts["semantic_element_count"] += len(generated)
        for name, value in _render_metrics(
            actual, generated, board["id"] == testing[0]
        ).items():
            counts[name] += value


def _no_symlinks(path, name):
    path = path.absolute()
    require(path.resolve(strict=True) == path, name)
    return path


def _private_file(info):
    return (
        stat.S_ISREG(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o600
        and info.st_uid == os.getuid()
        and info.st_nlink == 1
    )


def _private_directory(path, name):
    path = _no_symlinks(path, name)
    info = path.lstat()
    require(
        stat.S_ISDIR(info.st_mode)
        and stat.S_IMODE(info.st_mode) == 0o700
        and info.st_uid == os.getuid(),
        name,
    )
    return path


def _scratch_path(backup_set, scratch):
    with check("private_paths"):
        dest = _private_directory(scratch, "private_paths")
        require(
            not dest.is_relative_to(backup_set)
            and not backup_set.is_relative_to(dest)
            and not any(dest.iterdir()),
            "private_paths",
        )
        return dest


def _copy_board(backup_set, target):
    with check("backup_set"):
        require(backup.set_timestamp(backup_set.name) is not None, "backup_set")
        directory = os.open(
            _no_symlinks(backup_set, "backup_set"),
            os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW,
        )
    try:
        with check("backup_board"):
            info = os.stat("board.db", dir_fd=directory, follow_symlinks=False)
            require(stat.S_ISREG(info.st_mode) and info.st_nlink == 1, "backup_board")
            fd = os.open(
                "board.db",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            with os.fdopen(fd, "rb") as original:
                opened = os.fstat(fd)
                require(opened == info, "backup_board")
                with (
                    check("private_copy"),
                    os.fdopen(
                        os.open(target, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600),
                        "wb",
                    ) as copy,
                ):
                    os.fchmod(copy.fileno(), 0o600)
                    shutil.copyfileobj(original, copy)
                finished = os.fstat(fd)
                require(
                    (finished.st_size, finished.st_mtime_ns, finished.st_ctime_ns)
                    == (opened.st_size, opened.st_mtime_ns, opened.st_ctime_ns),
                    "backup_board",
                )
    finally:
        os.close(directory)


def _sandbox_profile(work):
    path = json.dumps(str(work), ensure_ascii=False)
    return (
        "(version 1)\n(allow default)\n"
        "(deny file-write* (with no-log))\n"
        f"(allow file-write* (subpath {path}))\n"
        f"(deny file-write* (literal {path}) (with no-log))\n"
        "(deny file-link (with no-log))\n"
    )


def _sandbox_run(work, revision):
    with check("private_sandbox"):
        # SQLite and renderer temporaries need a writable directory inside the profile.
        tmp = work / "tmp"
        tmp.mkdir(mode=0o700)
        command = [
            "/usr/bin/sandbox-exec",
            "-p",
            _sandbox_profile(work),
            sys.executable,
            "-IBc",
            (
                "import runpy, sys; from pathlib import Path; d = runpy.run_path(sys.argv[1]); "
                'sys.exit(d["_guarded_exit"](d["_check_copy"], Path(sys.argv[2]), sys.argv[3]))'
            ),
            str(Path(__file__).resolve()),
            str(work),
            revision,
        ]
        with subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            cwd=work,
            env={"PATH": os.environ.get("PATH", ""), "TMPDIR": str(tmp)},
        ) as child:
            try:
                status = child.wait()
            except KeyboardInterrupt:
                os.killpg(child.pid, signal.SIGKILL)
                child.wait()
                raise CheckFailed(_UNEXPECTED) from None
        if status:
            raise CheckFailed(_CHILD_CHECKS.get(status, _UNEXPECTED))


@contextmanager
def _must_deny():
    try:
        yield
    except PermissionError:
        return
    raise CheckFailed("private_sandbox")


def _prove_sandbox(work):
    # The launcher owns these disposable paths; neither is the backup.
    with check("private_sandbox"):
        outside = work.parent / "probe"
        inside = work / "probe"
        inside.touch(mode=0o600, exist_ok=False)
        with _must_deny():
            outside.write_bytes(b"changed")
        with _must_deny():
            outside.with_suffix(".new").touch(exist_ok=False)
        with _must_deny():
            outside.chmod(0o644)
        with _must_deny():
            outside.rename(work / "outside")
        with _must_deny():
            inside.rename(outside.with_suffix(".new"))
        with _must_deny():
            outside.unlink()
        with _must_deny():
            (work / "alias").hardlink_to(outside)
        with _must_deny():
            (work / "alias").hardlink_to(inside)
        with _must_deny():
            work.chmod(0o755)
        inside.unlink()


def rehearse(backup_set, scratch, revision):
    prove_imports()
    backup_set = backup_set.absolute()
    dest = _scratch_path(backup_set, scratch)
    with tempfile.TemporaryDirectory(dir=dest, prefix="board-release-") as staging:
        work = Path(staging) / "private"
        work.mkdir(mode=0o700)
        target = work / "board.db"
        _copy_board(backup_set, target)
        with check("integrity"), read_db(target) as db:
            verify_db(db)
            require(
                db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "integrity"
            )
        (work.parent / "probe").touch(mode=0o600)
        _sandbox_run(work, revision)
        wire = _private_text(work / "rehearsal.json")
    _publish_report(dest, wire)


def _check_copy(work, revision):
    _prove_sandbox(work)
    prove_imports()
    report = _verify_snapshot(work / "board.db")
    _publish_report(work, serialize({**report, "revision": revision}, revision))
    return 0


def _verify_snapshot(target):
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
    with check("migration"):
        migration.migrate(database=target)
    with check("v2_inventory"):
        migrated = capture_v2(target)
    with check("reconciliation"):
        counts = dict.fromkeys(COUNTS, 0)
        reconcile(legacy, migrated, counts)
    with check("imported_undo"), read_db(target) as db:
        if migrated[2]:
            op = migrated[2][0]
            try:
                collaboration._undo_fact(db, op["board_id"], op["id"])
            except BoardError as exc:
                require(
                    exc.status == 409 and exc.body["code"] == "undo_conflict",
                    "imported_undo",
                )
            else:
                raise CheckFailed("imported_undo")
    with check("idempotence"):
        migration.migrate(database=target)
        require(migrated == capture_v2(target), "idempotence")
    return {
        **counts,
        **dict.fromkeys(FLAGS, True),
        "candidate_thresholds": dict.fromkeys(THRESHOLDS, True),
    }


def _validate_report(report, revision):
    require(
        set(report) == {*COUNTS, *FLAGS, "revision", "candidate_thresholds"},
        "report_allowlist",
    )
    require(
        all(
            type(report[key]) is int and 0 <= report[key] <= 2**63 - 1 for key in COUNTS
        ),
        "report_allowlist",
    )
    require(
        all(report[key] is True for key in FLAGS),
        "report_allowlist",
    )
    thresholds = report["candidate_thresholds"]
    require(
        set(thresholds) == set(THRESHOLDS)
        and all(thresholds[key] is True for key in THRESHOLDS),
        "report_allowlist",
    )
    require(
        re.fullmatch(r"[0-9a-f]{40}", revision) and report["revision"] == revision,
        "report_allowlist",
    )


def serialize(report, revision):
    with check("report_allowlist"):
        _validate_report(report, revision)
        return json.dumps(report, sort_keys=True) + "\n"


def _publish_report(scratch, wire):
    with (
        check("private_report"),
        tempfile.NamedTemporaryFile(mode="w", dir=scratch, delete=False) as file,
    ):
        pending = Path(file.name)
        try:
            file.write(wire)
            file.flush()
            os.fsync(file.fileno())
            pending.replace(scratch / "rehearsal.json")
        finally:
            pending.unlink(missing_ok=True)


def _unique_object(pairs):
    value = dict(pairs)
    require(len(value) == len(pairs), "audit_content")
    return value


def _private_text(path):
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK)
    with os.fdopen(fd, "rb") as file:
        require(_private_file(os.fstat(file.fileno())), "audit_paths")
        blob = file.read(65537)
    require(len(blob) <= 65536, "audit_content")
    text = blob.decode("utf-8")
    forbidden = os.environ.get("NM_BOARD_RELEASE_FORBIDDEN", "").splitlines()
    require(not any(value and value in text for value in forbidden), "audit_content")
    return text


def _evidence_panels(revision):
    fixtures = sorted(
        p.stem for p in (ROOT / "services/board/tests/fixtures/visual").glob("*.json")
    )
    require(len(fixtures) == 5, "evidence_matrix")
    for fixture, viewport, theme in product(
        fixtures, ("1440x900", "320x568"), ("light", "dark")
    ):
        key = f"{fixture}-{viewport}-{theme}"
        yield {
            "fixture": fixture,
            "viewport": viewport,
            "theme": theme,
            "panel": f"{key}.html",
            "review": "pending canvas theme decision"
            if theme == "dark"
            else "pending fresh visual review",
            "captures": [
                {"engine": engine, "file": f"{key}-{engine}.png"}
                for engine in ("chromium", "webkit")
            ],
        }


def _panel_text(template, revision, panel):
    width, height = panel["viewport"].split("x")
    label = " · ".join(panel[key] for key in ("fixture", "viewport", "theme"))
    return template.substitute(
        label=label,
        revision=revision,
        width=width,
        height=height,
        review=panel["review"],
        **{c["engine"]: c["file"] for c in panel["captures"]},
    )


def audit_report(report, evidence, revision):
    with check("audit_content"):
        report = _no_symlinks(report, "audit_paths")
        require(report.name == "rehearsal.json", "audit_paths")
        value = json.loads(_private_text(report), object_pairs_hook=_unique_object)
        _validate_report(value, revision)
        evidence = _private_directory(evidence, "audit_paths")
        panels = list(_evidence_panels(revision))
        names = {
            "manifest.json",
            *(p["panel"] for p in panels),
            *(c["file"] for p in panels for c in p["captures"]),
        }
        require({p.name for p in evidence.iterdir()} == names, "evidence_matrix")
        require(
            all(_private_file((evidence / name).lstat()) for name in names),
            "audit_paths",
        )
        manifest = json.loads(
            _private_text(evidence / "manifest.json"), object_pairs_hook=_unique_object
        )
        manifest["panels"].sort(key=lambda panel: panel["panel"])
        require(
            manifest
            == {
                "revision": revision,
                "panels": sorted(panels, key=lambda panel: panel["panel"]),
            },
            "evidence_matrix",
        )
        template = Template(
            (ROOT / "web/check/board-release-panel.html").read_text().rstrip()
        )
        for panel in panels:
            require(
                _private_text(evidence / panel["panel"])
                == _panel_text(template, revision, panel),
                "evidence_matrix",
            )


class ReleaseParser(argparse.ArgumentParser):
    def error(self, _message):
        self.exit(2, "release check failed: command_arguments (see --help)\n")


def main():
    parser = ReleaseParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    run = commands.add_parser(
        "rehearse",
        help="migrate and verify a private copy of a published backup set",
    )
    audit = commands.add_parser(
        "audit-report",
        help="check the report and complete synthetic visual manifest, names and panels",
    )
    run.add_argument("--backup-set", type=Path, required=True, metavar="DIR")
    run.add_argument("--scratch", type=Path, required=True, metavar="ROOT")
    run.add_argument("--revision", required=True, metavar="FULL_SHA")
    audit.add_argument("--report", type=Path, required=True, metavar="FILE")
    audit.add_argument("--evidence", type=Path, required=True, metavar="DIR")
    args = parser.parse_args()
    if args.command == "rehearse":
        rehearse(args.backup_set, args.scratch, prove_revision(args.revision))
        return 0
    revision = prove_revision()
    prove_imports()
    audit_report(args.report, args.evidence, revision)
    return 0


def interrupted(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        sys.exit(main())
    except CheckFailed as exc:
        sys.exit(f"release check failed: {exc}")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - Fail closed without private diagnostics.
        sys.exit(f"release check failed: {_UNEXPECTED}")
