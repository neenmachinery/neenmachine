"""Locate a WAL source, rehearse the cutover, and audit final synthetic evidence.

Use the clean candidate worktree's Python with -I. Source commands require
macOS sandbox-exec and a proven SQLite Unix VFS read-only WAL path. Rehearsal
scratch must be empty, mode 0700 and disjoint from the source data root. Only
rehearsal.json survives. Audit requires the final separate synthetic matrix;
supply optional forbidden strings in NM_BOARD_RELEASE_FORBIDDEN (one per line).
"""

import argparse
import ctypes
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
from contextlib import ExitStack, closing, contextmanager
from itertools import count, product
from pathlib import Path
from string import Template
from types import MappingProxyType

from nm_core import config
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
    "source_wal_mode_verified",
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
        80: "candidate_revision",
        81: "candidate_imports",
        82: "source_config",
        83: "source_sandbox",
        84: "source_files",
        85: "source_read_only",
        86: "private_paths",
        87: "online_backup",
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
        108: "wal_vfs",
        109: "reconciliation",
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


def configured_source(config_root):
    with check("source_config"):
        env_file = _no_symlinks(config_root / ".env", "source_config")
        require(_private_file(env_file.lstat()), "source_config")
        root = config.data_dir(environ=config.read_env(env_file))
        require(root.is_absolute(), "source_config")
        return root / "board/board.db"


def _wal_paths(source):
    return source, Path(f"{source}-wal"), Path(f"{source}-shm")


def _source_file_status(path):
    try:
        info = path.lstat()
        if stat.S_ISLNK(info.st_mode):
            return "symlink"
        _no_symlinks(path, "source_files")
        if not stat.S_ISREG(info.st_mode):
            return "not_regular"
        if info.st_nlink != 1:
            return "multiple_links"
        if not os.access(path, os.R_OK):
            return "unreadable"
        return "empty" if info.st_size == 0 else "ready"
    except CheckFailed:
        return "symlink"
    except FileNotFoundError:
        return "missing"
    except (OSError, RuntimeError, ValueError):
        return "unavailable"


def _rollback_journal_status(source):
    try:
        Path(f"{source}-journal").lstat()
    except FileNotFoundError:
        return "absent"
    except (OSError, ValueError):
        return "unavailable"
    return "present"


def _source_readiness(source):
    keys = ("database_status", "wal_status", "shm_status", "rollback_journal_status")
    if source is None:
        return dict.fromkeys(keys, "not_checked")
    statuses = [
        *map(_source_file_status, _wal_paths(source)),
        _rollback_journal_status(source),
    ]
    return dict(zip(keys, statuses, strict=True))


def _require_source_ready(readiness):
    require(
        readiness["database_status"] == "ready"
        and readiness["wal_status"] in {"ready", "empty"}
        and readiness["shm_status"] == "ready"
        and readiness["rollback_journal_status"] == "absent",
        "source_files",
    )


def _read_authorizer(action, argument, value, *_):
    if action in {sqlite3.SQLITE_SELECT, sqlite3.SQLITE_READ} or (
        action == sqlite3.SQLITE_PRAGMA
        and value is None
        and argument in {"query_only", "journal_mode"}
    ):
        return sqlite3.SQLITE_OK
    return sqlite3.SQLITE_DENY


@contextmanager
def _open_wal(source):
    with (
        check("source_read_only"),
        closing(
            sqlite3.connect(
                source.absolute().as_uri() + "?mode=ro&readonly_shm=1", uri=True
            )
        ) as db,
    ):
        db.execute("PRAGMA query_only=ON")
        # Pin a WAL read transaction before making the destination.
        db.execute("BEGIN")
        db.set_authorizer(_read_authorizer)
        require(db.execute("PRAGMA query_only").fetchone() == (1,), "source_read_only")
        require(
            db.execute("PRAGMA journal_mode").fetchone() == ("wal",), "source_read_only"
        )
        db.execute("SELECT name FROM sqlite_schema LIMIT 1").fetchone()
        yield db


@contextmanager
def _source_connection(source):
    _require_source_ready(_source_readiness(source))
    with _open_wal(source) as db:
        yield db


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


def _scratch_path(source, scratch):
    with check("private_paths"):
        data_root = source.parent.parent.absolute()
        dest = _private_directory(scratch, "private_paths")
        require(
            not dest.is_relative_to(data_root)
            and not data_root.is_relative_to(dest)
            and not any(dest.iterdir()),
            "private_paths",
        )
        return dest


def _online_backup(db, target):
    with check("online_backup"):
        target.parent.mkdir(mode=0o700)
        target.touch(mode=0o600, exist_ok=False)
        with closing(sqlite3.connect(target.as_uri() + "?mode=rw", uri=True)) as copy:
            db.backup(copy, pages=256)
            require(
                copy.execute("PRAGMA journal_mode=DELETE").fetchone() == ("delete",),
                "online_backup",
            )


def _sandbox_verified(source):
    # sandbox_check uses a variadic path argument on arm64.
    with check("source_sandbox"):
        call = ctypes.CDLL("/usr/lib/libsandbox.1.dylib").sandbox_check
        call.argtypes = (ctypes.c_int, ctypes.c_char_p, ctypes.c_int)
        call.restype = ctypes.c_int
        no_report = 0x40000000
        if call(os.getpid(), b"file-link", no_report) != 1:
            return False
        return all(
            call(
                os.getpid(),
                operation,
                1 | no_report,
                ctypes.c_char_p(os.fsencode(path)),
            )
            == 1
            for path in _wal_paths(source)
            for operation in (
                b"file-write-data",
                b"file-write-create",
                b"file-write-unlink",
            )
        )


def _sandbox_run(source, python_args, *, timeout):
    with (
        check(_UNEXPECTED),
        tempfile.TemporaryDirectory(prefix="board-sandbox-") as work,
    ):
        profile = Path(work) / "source.sb"

        def literals(paths):
            return " ".join(
                f"(literal {json.dumps(str(path), ensure_ascii=False)})"
                for path in paths
            )

        with os.fdopen(
            os.open(profile, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as file:
            file.write(
                "(version 1)\n(allow default)\n(deny file-link (with no-log))\n"
                f"(deny file-write* {literals(_wal_paths(source))} (with no-log))\n"
                # Keep the literals bound to the source if a directory could be renamed.
                f"(deny file-write-unlink {literals(source.parents)} (with no-log))\n"
            )
        command = [
            "/usr/bin/sandbox-exec",
            "-f",
            str(profile),
            sys.executable,
            "-IB",
            *python_args,
        ]
        with subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            env={**os.environ, "_NM_BOARD_RELEASE_SANDBOX": "1"},
        ) as child:
            try:
                status = child.wait(timeout=timeout)
            except (KeyboardInterrupt, subprocess.TimeoutExpired):
                child.terminate()
                child.wait()
                raise CheckFailed(_UNEXPECTED) from None
        if status:
            raise CheckFailed(_CHILD_CHECKS.get(status, _UNEXPECTED))


def _synthetic_backup(source, target):
    with _source_connection(source) as db:
        _online_backup(db, target)
    with closing(sqlite3.connect(target.as_uri() + "?mode=ro", uri=True)) as copy:
        require(copy.execute("SELECT value FROM probe").fetchall() == [(1,)], "wal_vfs")


@contextmanager
def _must_deny():
    try:
        yield
    except PermissionError:
        return
    raise CheckFailed("source_sandbox")


def _synthetic_sandbox(source, target):
    _synthetic_backup(source, target)
    for path in _wal_paths(source):
        alias = target.parent / path.name
        with _must_deny():
            os.link(path, alias)
        with _must_deny():
            path.rename(alias)
        with _must_deny():
            path.unlink()
        with _must_deny():
            path.chmod(0o400)
        with _must_deny(), path.open("r+b", buffering=0) as file:
            file.write(b"\0")
    with _must_deny():
        source.parent.rename(target.parent / "moved-source")


def _synthetic_race(source):
    # Start after the pre-open check: a writer can remove sidecars between that check and SELECT.
    require(_sandbox_verified(source), "source_sandbox")
    try:
        with _open_wal(source):
            pass
    except CheckFailed:
        require(
            not Path(f"{source}-wal").exists() and not Path(f"{source}-shm").exists(),
            "wal_vfs",
        )
    else:
        raise CheckFailed("wal_vfs")


def _file_state(path):
    info = path.stat()
    # Reading may update atime; kernel lock bookkeeping is not a file write.
    return (
        path.read_bytes(),
        info.st_mode,
        info.st_size,
        info.st_dev,
        info.st_ino,
        info.st_nlink,
        info.st_uid,
        info.st_gid,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def prove_wal_vfs():
    """Test Unix VFS readonly_shm behavior on writable, uncheckpointed synthetic WAL."""
    with (
        check("wal_vfs"),
        tempfile.TemporaryDirectory(prefix="board-wal-probe-") as work,
    ):
        root = Path(work).resolve()
        source = root / "source/source.db"
        source.parent.mkdir(mode=0o700)
        target = root / "copy/sample.db"
        with closing(sqlite3.connect(source)) as writer:
            writer.execute("PRAGMA journal_mode=WAL")
            writer.execute("PRAGMA wal_autocheckpoint=0")
            writer.execute("CREATE TABLE probe(value)")
            writer.execute("INSERT INTO probe VALUES (1)")
            writer.commit()
            paths = _wal_paths(source)
            require(all(os.access(path, os.W_OK) for path in paths), "wal_vfs")
            before = [_file_state(path) for path in paths]
            # Separate process: SQLite can reuse a writer's writable SHM mapping in-process.
            result = subprocess.run(
                [
                    sys.executable,
                    "-IB",
                    *_probe_args("_synthetic_backup", source, target),
                ],
                stdin=subprocess.DEVNULL,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.DEVNULL,
                timeout=10,
                check=False,
            )
            require(
                result.returncode == 0
                and before == [_file_state(path) for path in paths],
                "wal_vfs",
            )
            target.unlink()
            target.parent.rmdir()
            _sandbox_run(
                source, _probe_args("_synthetic_sandbox", source, target), timeout=10
            )
            require(
                before == [_file_state(path) for path in paths]
                and set(target.parent.iterdir()) == {target}
                and target.is_file(),
                "wal_vfs",
            )
        before = _file_state(source)
        _sandbox_run(source, _probe_args("_synthetic_race", source), timeout=10)
        require(
            _file_state(source) == before and set(source.parent.iterdir()) == {source},
            "wal_vfs",
        )


def _probe_args(function, *paths):
    return [
        "-c",
        """
import runpy, sys
from pathlib import Path
driver = runpy.run_path(sys.argv[1])
sys.exit(driver["_guarded_exit"](driver[sys.argv[2]], *map(Path, sys.argv[3:])))
""",
        str(Path(__file__).resolve()),
        function,
        *map(str, paths),
    ]


def rehearse(source, scratch):
    prove_imports()
    dest = _scratch_path(source, scratch)
    with ExitStack() as stack:
        with _source_connection(source) as db:
            work = stack.enter_context(
                tempfile.TemporaryDirectory(dir=dest, prefix="board-release-")
            )
            target = Path(work) / "board/board.db"
            _online_backup(db, target)
        return _verify_snapshot(target, work)


def _verify_snapshot(target, work):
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
        with check("reconciliation"):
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
    locate = commands.add_parser(
        "locate", help="check candidate configuration and read-only WAL readiness"
    )
    run = commands.add_parser(
        "rehearse",
        help="verify a private WAL snapshot and retain only a scrubbed report",
    )
    audit = commands.add_parser(
        "audit-report",
        help="check the report and complete synthetic visual manifest, names and panels",
    )
    for sub in (locate, run):
        sub.add_argument("--config-root", type=Path, required=True, metavar="DEPLOY")
    run.add_argument("--scratch", type=Path, required=True, metavar="ROOT")
    run.add_argument("--revision", required=True, metavar="FULL_SHA")
    audit.add_argument("--report", type=Path, required=True, metavar="FILE")
    audit.add_argument("--evidence", type=Path, required=True, metavar="DIR")
    args = parser.parse_args()
    if args.command != "audit-report":
        return _source_command(args)
    revision = prove_revision()
    prove_imports()
    audit_report(args.report, args.evidence, revision)
    return 0


def _source_command(args):
    guarded = os.environ.get("_NM_BOARD_RELEASE_SANDBOX") == "1"
    locate = args.command == "locate" and not guarded
    readiness = _source_readiness(None)
    ready = False
    try:
        revision = prove_revision(getattr(args, "revision", None))
        prove_imports()
        if guarded:
            _guarded_command(args, revision)
        else:
            source = configured_source(args.config_root)
            readiness = _source_readiness(source)
            _require_source_ready(readiness)
            prove_wal_vfs()
            _sandbox_run(
                source, [str(Path(__file__).resolve()), *sys.argv[1:]], timeout=None
            )
        ready = True
    except CheckFailed:
        if not locate:
            raise
    if locate:
        print(
            json.dumps(
                {"candidate_ready": ready, "source_wal_read_only": ready, **readiness}
            )
        )
    return 0 if ready else 1


def _guarded_command(args, revision):
    source = configured_source(args.config_root)
    require(_sandbox_verified(source), "source_sandbox")
    if args.command == "locate":
        with _source_connection(source):
            return
    report = {**rehearse(source, args.scratch), "revision": revision}
    _publish_report(args.scratch, serialize(report, revision))


def interrupted(*_):
    raise KeyboardInterrupt


if __name__ == "__main__":
    signal.signal(signal.SIGTERM, interrupted)
    signal.signal(signal.SIGHUP, interrupted)
    try:
        if os.environ.get("_NM_BOARD_RELEASE_SANDBOX") == "1":
            sys.exit(_guarded_exit(main))
        sys.exit(main())
    except CheckFailed as exc:
        sys.exit(f"release check failed: {exc}")
    except (Exception, KeyboardInterrupt):  # noqa: BLE001 - Fail closed without private diagnostics.
        sys.exit(f"release check failed: {_UNEXPECTED}")
