"""Rehearse the board cutover from a published platform backup set.

Use the clean candidate worktree's Python with -I and macOS sandbox-exec.
Scratch must be private (0700) and empty. Only rehearsal.json survives.
Audit checks the separate synthetic visual matrix; supply optional forbidden
strings in NM_BOARD_RELEASE_FORBIDDEN (one per line). The private report may
include exact orphan history keys; do not publish it.
"""

import argparse
import asyncio
import fcntl
import hashlib
import importlib.metadata
import json
import logging
import os
import re
import secrets
import shutil
import signal
import stat
import subprocess
import sys
import sysconfig
from collections import defaultdict
from contextlib import closing, contextmanager
from datetime import UTC, datetime, timedelta
from itertools import count, product
from pathlib import Path
from string import Template
from types import MappingProxyType

from nm_core import backup, manifest
from nm_core.config import load_env, log_dir
from nm_svc_board import collaboration, layout, migration, render, scene, storage
from nm_svc_board.model import MAX_INTEGER, BoardError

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
        121: "private_paths",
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
    with closing(storage._connection(path, read_only=True)) as db:
        db.execute("BEGIN")
        yield db


def verify_integrity(db):
    require(
        [tuple(r) for r in db.execute("PRAGMA integrity_check")] == [("ok",)],
        "integrity",
    )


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
            forward_json=storage._json(storage.operation_fact({}, [])),
            inverse_json=None,
            revisions_json="{}",
            closure_json="{}",
        )
        for fact in facts
    ]


def capture_v2(path):
    with read_db(path) as db:
        verify_integrity(db)
        require(migration._schema(db) == migration._known().v4, "v2_schema")
        require(
            db.execute("PRAGMA foreign_key_check").fetchone() is None, "foreign_keys"
        )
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


_DIRECTORY = os.O_RDONLY | os.O_DIRECTORY | os.O_NOFOLLOW


def _absolute_parts(path):
    raw = os.fspath(path)
    if not raw.startswith("/"):
        raw = f"{os.getcwd()}/{raw}"
    parts = raw.split("/")[1:]
    if any(part in {"", ".", ".."} for part in parts):
        raise ValueError("invalid directory components")
    return parts


@contextmanager
def _closing_fd(fd):
    try:
        yield fd
    finally:
        os.close(fd)


@contextmanager
def _directory(path):
    parts = _absolute_parts(path)
    fd = os.open("/", _DIRECTORY)
    try:
        for part in parts:
            expected = os.stat(part, dir_fd=fd, follow_symlinks=False)
            child = os.open(part, _DIRECTORY, dir_fd=fd)
            os.close(fd)
            fd = child
            if _identity(expected) != _identity(os.fstat(fd)):
                raise OSError("directory changed during acquisition")
        yield fd
    finally:
        os.close(fd)


def _identity(info):
    return info.st_dev, info.st_ino


def _bound(path, fd, stage):
    with _directory(path) as current:
        require(_identity(os.fstat(current)) == _identity(os.fstat(fd)), stage)


def _owner_directory(fd, stage):
    info = os.fstat(fd)
    require(stat.S_IMODE(info.st_mode) == 0o700 and info.st_uid == os.getuid(), stage)
    return info


def _signature(info):
    return (
        _identity(info),
        info.st_mode,
        info.st_uid,
        info.st_gid,
        info.st_nlink,
        info.st_size,
        info.st_mtime_ns,
        info.st_ctime_ns,
    )


def _create(fd, name, mode):
    return os.fdopen(
        os.open(
            name, os.O_WRONLY | os.O_CREAT | os.O_EXCL | os.O_NOFOLLOW, 0o600, dir_fd=fd
        ),
        mode,
    )


def _set_entries(directory, allowed):
    entries = {}
    for name in os.listdir(directory):
        require(name in allowed and name not in entries, "backup_set")
        info = os.stat(name, dir_fd=directory, follow_symlinks=False)
        require(
            _private_file(info), "backup_board" if name == "board.db" else "backup_set"
        )
        entries[name] = _signature(info)
    require("board.db" in entries, "backup_board")
    return entries


def _copy_board(backup_set, target):
    with check("backup_set"), _directory(backup_set) as directory:
        require(backup.set_timestamp(Path(backup_set).name) is not None, "backup_set")
        directory_state = _signature(_owner_directory(directory, "backup_set"))
        allowed = {f"{item.name}.db" for item in manifest.discover(ROOT)}
        entries = _set_entries(directory, allowed)
        _bound(backup_set, directory, "backup_set")
        with check("backup_board"):
            fd = os.open(
                "board.db",
                os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                dir_fd=directory,
            )
            with os.fdopen(fd, "rb") as original:
                require(_signature(os.fstat(fd)) == entries["board.db"], "backup_board")
                with check("private_copy"), _create(target, "board.db", "wb") as copy:
                    os.fchmod(copy.fileno(), 0o600)
                    shutil.copyfileobj(original, copy)
                require(_signature(os.fstat(fd)) == entries["board.db"], "backup_board")
        _bound(backup_set, directory, "backup_set")
        require(_set_entries(directory, allowed) == entries, "backup_set")
        require(_signature(os.fstat(directory)) == directory_state, "backup_set")


def _runtime_files():
    site = Path(sysconfig.get_path("purelib"))
    files = {site / "typing_extensions.py", site / "six.py"}
    for name in (
        "annotated-types",
        "croniter",
        "python-dateutil",
        "pydantic",
        "pydantic-core",
        "typing-inspection",
    ):
        files.update(
            site / file
            for file in importlib.metadata.files(name)
            if file.suffix in {".py", ".so"} and ".." not in file.parts
        )
    code = [Path(backup.__file__).parent, Path(migration.__file__).parent]
    tracked = subprocess.check_output(
        ["git", "ls-files", "-z", "--", *(str(p.relative_to(ROOT)) for p in code)],
        cwd=ROOT,
        stderr=subprocess.DEVNULL,
    ).split(b"\0")
    files.update(ROOT / os.fsdecode(p) for p in tracked if p.endswith(b".py"))
    modules = ROOT / "web/node_modules"
    arch = {"arm64": "arm64", "x86_64": "x64"}[os.uname().machine]
    for line in (
        Path(__file__).with_name("rehearsal-bun-inputs.txt").read_text().splitlines()
    ):
        if line and not line.startswith("#"):
            files.add(modules / line.format(arch=arch))
    return files


def _sandbox_profile(work):
    bun = Path(shutil.which("bun")).resolve(strict=True)
    python = Path(sys.executable)
    files = _runtime_files() | {
        Path("/dev/null"),
        Path("/dev/urandom"),
        python,
        python.resolve(),
        bun,
        Path(sys.prefix) / "pyvenv.cfg",
        Path(__file__).resolve(),
        Path(sys.base_prefix) / "lib" / sysconfig.get_config_var("LDLIBRARY"),
        ROOT / "web/package.json",
        ROOT / "web/tsconfig.json",
    }
    files.update(
        ROOT / "web/src" / f"{name}.ts"
        for name in (
            "boardCompositor",
            "boardFont",
            "boardFontFamily",
            "boardLayoutCli",
            "boardRasterCli",
        )
    )
    fonts = Path(render.__file__).parent / "assets/fonts"
    files.update(
        fonts / name
        for name in (
            "NotoSans-Regular-v2.015.ttf",
            "OFL.txt",
            "NotoSans-Regular-v2.015.metrics.json",
        )
    )
    system = [Path("/System/Library"), Path("/usr/lib")]
    stdlib = Path(sysconfig.get_path("stdlib")).resolve()
    # Python needs to list interpreter directories, not arbitrary files alongside its library.
    stdlib_pattern = str(stdlib).replace(".", "[.]")
    require(re.fullmatch(r"[a-zA-Z0-9_./ -]+", str(stdlib)), "private_sandbox")
    ancestors = {
        parent for entry in (*files, *system, stdlib, work) for parent in entry.parents
    }
    directories = {p for p in ancestors if p.is_relative_to(ROOT)} | {Path("/")}

    def filters(kind, paths):
        return " ".join(
            f"({kind} {json.dumps(str(p), ensure_ascii=False)})" for p in sorted(paths)
        )

    path = filters("literal", [work])
    return (
        "(version 1)\n(deny default (with no-log))\n"
        "(allow process-fork sysctl-read)\n"
        f"(allow process-exec {filters('literal', [python.resolve(), bun])})\n"
        f"(allow file-read* file-map-executable {filters('literal', files)} {filters('subpath', system)})\n"
        f"(allow file-read* (subpath {json.dumps(str(work), ensure_ascii=False)}))\n"
        f'(allow file-read* file-map-executable (regex #"^{stdlib_pattern}/.*[.](py|so|pyc)$"))\n'
        f"(allow file-read-metadata {filters('literal', ancestors)})\n"
        f"(allow file-read* (require-all (vnode-type DIRECTORY) (require-any {filters('literal', directories)} "
        f"{filters('subpath', [stdlib])})))\n"
        f"(allow file-write* {filters('subpath', [work])})\n"
        f"(deny file-write* {path} (with no-log))\n"
        "(deny file-link (with no-log))\n"
    )


def _sandbox_run(work, revision, fd):
    with check("private_sandbox"):
        # SQLite and renderer temporaries need a writable directory inside the profile.
        tmp = work / "tmp"
        os.mkdir("tmp", mode=0o700, dir_fd=fd)
        command = [
            "/usr/bin/sandbox-exec",
            "-p",
            _sandbox_profile(work),
            str(Path(sys.executable).resolve()),
            "-ISBc",
            (
                "import os, runpy, sys; from pathlib import Path; "
                "os.umask(0o077); i = os.stat('.'); "
                "sys.exit(121) if (str(i.st_dev), str(i.st_ino)) != tuple(sys.argv[4:6]) else None; "
                "sys.path[:0] = sys.argv[6:]; d = runpy.run_path(sys.argv[1]); "
                'sys.exit(d["_guarded_exit"](d["_check_copy"], Path(sys.argv[2]), sys.argv[3]))'
            ),
            str(Path(__file__).resolve()),
            str(work),
            revision,
            *map(str, _identity(os.fstat(fd))),
            str(Path(backup.__file__).parent.parent),
            str(Path(migration.__file__).parent.parent),
            sysconfig.get_path("purelib"),
        ]
        env = {
            "PATH": str(Path(shutil.which("bun")).parent),
            "TMPDIR": str(tmp),
            "BUN_CONFIG_NO_DOTENV": "1",
        }
        with check("private_paths"):
            _bound(work, fd, "private_paths")
        with subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            close_fds=True,
            start_new_session=True,
            cwd=work,
            env=env,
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
            outside.read_bytes()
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
    with check("private_paths"), _directory(scratch) as dest:
        _owner_directory(dest, "private_paths")
        require(not os.listdir(dest), "private_paths")
        source, root = Path(backup_set).absolute(), Path(scratch).absolute()
        require(
            not root.is_relative_to(source) and not source.is_relative_to(root),
            "private_paths",
        )
        _bound(root, dest, "private_paths")
        with _staging(root, dest) as (work, fd):
            _copy_board(backup_set, fd)
            _bound(root, dest, "private_paths")
            with _create(dest, "probe", "wb"):
                pass
            try:
                _sandbox_run(work, revision, fd)
            finally:
                os.unlink("probe", dir_fd=dest)
            with (
                check("private_report"),
                os.fdopen(
                    os.open(
                        "rehearsal.json",
                        os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK,
                        dir_fd=fd,
                    )
                ) as file,
            ):
                require(_private_file(os.fstat(file.fileno())), "private_report")
                wire = serialize(
                    json.load(file, object_pairs_hook=_unique_object), revision
                )
        _bound(root, dest, "private_paths")
        _publish_report(dest, wire)


def _clean_stage(dest, name, fd):
    for entry in os.listdir(fd):
        if stat.S_ISDIR(os.stat(entry, dir_fd=fd, follow_symlinks=False).st_mode):
            shutil.rmtree(entry, dir_fd=fd)
        else:
            os.unlink(entry, dir_fd=fd)
    try:
        current = os.stat(name, dir_fd=dest, follow_symlinks=False)
    except FileNotFoundError:
        return
    if _identity(current) == _identity(os.fstat(fd)):
        os.rmdir(name, dir_fd=dest)


@contextmanager
def _staging(root, dest):
    name = "board-release-" + secrets.token_hex(16)
    os.mkdir(name, 0o700, dir_fd=dest)
    with _closing_fd(os.open(name, _DIRECTORY, dir_fd=dest)) as fd:
        try:
            _owner_directory(fd, "private_paths")
            work = root / name
            if sys.platform == "darwin":
                raw = fcntl.fcntl(fd, fcntl.F_GETPATH, bytes(1024))
                canonical = Path(os.fsdecode(raw.split(b"\0", 1)[0]))
                require(canonical == work, "private_paths")
                work = canonical
            _bound(work, fd, "private_paths")
            yield work, fd
        finally:
            _clean_stage(dest, name, fd)


def _check_copy(work, revision, _fd=None):
    _prove_sandbox(work)
    prove_imports()
    target = work / "board.db"
    with check("integrity"), read_db(target) as db:
        verify_integrity(db)
        require(
            db.execute("PRAGMA journal_mode").fetchone()[0] == "delete", "integrity"
        )
    report = _verify_snapshot(target)
    with _closing_fd(os.open(work, _DIRECTORY)) as directory:
        _publish_report(
            directory, serialize({**report, "revision": revision}, revision)
        )
    return 0


def _verify_snapshot(target):
    with check("v1_inventory"), read_db(target) as db:
        require(migration._schema(db) == migration._known().v1, "v1_schema")
        legacy = (
            rows(db, "SELECT * FROM boards ORDER BY updated_at DESC,id"),
            rows(
                db,
                "SELECT e.* FROM board_events e JOIN boards b ON b.id=e.board_id ORDER BY e.id",
            ),
            rows(
                db,
                """SELECT t.id,t.board_id,b.version,b.updated_at FROM board_turns t
                JOIN boards b ON b.id=t.board_id WHERE t.state IN ('waiting','active') ORDER BY t.id""",
            ),
        )
    with check("migration"):
        cleanup = migration.migrate(database=target)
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
        require(migration.migrate(database=target) == [], "idempotence")
        require(migrated == capture_v2(target), "idempotence")
    return {
        **counts,
        "orphan_cleanup": cleanup,
        "orphan_cleanup_count": len(cleanup),
        **dict.fromkeys(FLAGS, True),
        "candidate_thresholds": dict.fromkeys(THRESHOLDS, True),
    }


def _validate_report(report, revision):
    require(
        set(report)
        == {
            *COUNTS,
            *FLAGS,
            "revision",
            "candidate_thresholds",
            "orphan_cleanup",
            "orphan_cleanup_count",
        },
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

    entries, count = report["orphan_cleanup"], report["orphan_cleanup_count"]
    require(
        type(entries) is list
        and type(count) is int
        and count == len(entries) <= migration.ORPHAN_HISTORY_LIMIT,
        "report_allowlist",
    )
    previous = None
    # V1 public board IDs came from uuid4().hex; free-form text is not reportable.
    for entry in entries:
        require(
            type(entry) is dict
            and set(entry) == {"table", "id", "board_id"}
            and entry["table"] in migration.ORPHAN_HISTORY_TABLES
            and type(entry["id"]) is int
            and -(2**63) <= entry["id"] < 2**63
            and type(entry["board_id"]) is str
            and re.fullmatch(r"[0-9a-f]{32}", entry["board_id"]) is not None,
            "report_allowlist",
        )
        key = (entry["table"], entry["id"])
        require(previous is None or previous < key, "report_allowlist")
        previous = key


def serialize(report, revision):
    with check("report_allowlist"):
        _validate_report(report, revision)
        return json.dumps(report, sort_keys=True) + "\n"


def _publish_report(directory, wire):
    with check("private_report"):
        pending = ".report-" + secrets.token_hex(16)
        with _create(directory, pending, "w") as file:
            try:
                os.fchmod(file.fileno(), 0o600)
                file.write(wire)
                file.flush()
                os.fsync(file.fileno())
                os.replace(
                    pending,
                    "rehearsal.json",
                    src_dir_fd=directory,
                    dst_dir_fd=directory,
                )
            finally:
                try:
                    os.unlink(pending, dir_fd=directory)
                except FileNotFoundError:
                    pass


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


_LIVE_READY = "board startup ready:"
_LIVE_STATUS = re.compile(
    r"board startup ready: orphan_cleanup=(0|[1-9][0-9]?) schema=v4 integrity=ok foreign_keys=ok"
)
_LIVE_BODY_LIMIT = 16 * 1024 * 1024
_LIVE_BOARD_LIMIT = 1000


def _startup_receipt(path, since):
    with check("startup_log"):
        with os.fdopen(os.open(path, os.O_RDONLY | os.O_NONBLOCK), "rb") as log:
            info = os.fstat(log.fileno())
            require(stat.S_ISREG(info.st_mode), "startup_log")
            offset = max(0, info.st_size - 128 * 1024)
            log.seek(offset)
            if offset:
                log.readline(info.st_size - offset)
            entries = log.read(info.st_size - log.tell()).splitlines()
        receipts = []
        for line in entries:
            entry = json.loads(line, object_pairs_hook=_unique_object)
            message = entry["message"]
            if not message.startswith(_LIVE_READY):
                continue
            timestamp = datetime.fromisoformat(entry["time"])
            if timestamp < since:
                continue
            match = _LIVE_STATUS.fullmatch(message)
            require(
                entry.keys() == {"time", "level", "logger", "message"}
                and entry["level"] == "INFO"
                and entry["logger"] == "nm_core.board"
                and timestamp <= datetime.now(UTC)
                and match is not None
                and int(match[1]) <= migration.ORPHAN_HISTORY_LIMIT,
                "startup_log",
            )
            receipts.append((timestamp, int(match[1])))
        require(len(receipts) == 1, "startup_log")
        return receipts[0]


def _live_headers(response, status, media, name):
    require(
        response.status_code == status
        and response.headers.get("content-type", "").split(";", 1)[0] == media
        and response.headers.get("content-encoding", "identity") == "identity",
        name,
    )


async def _live_request(
    client, name, path, *, method="GET", status=200, png=False, **kwargs
):
    media = "image/png" if png else "application/json"
    with check(name):
        async with (
            asyncio.timeout(25),
            client.stream(method, path, **kwargs) as response,
        ):
            _live_headers(response, status, media, name)
            body = bytearray()
            async for chunk in response.aiter_bytes():
                body.extend(chunk)
                require(len(body) <= _LIVE_BODY_LIMIT, name)
        if png:
            require(body.startswith(b"\x89PNG\r\n\x1a\n") and len(body) > 8, name)
            return None
        value = json.loads(body, object_pairs_hook=_unique_object)
        require(isinstance(value, dict), name)
        return value


def _live_integer(value):
    return type(value) is int and 0 <= value <= MAX_INTEGER


async def _live_inventory(client):
    boards = {}
    total = None
    with check("board_inventory"):
        for offset in range(0, _LIVE_BOARD_LIMIT, 50):
            page = await _live_request(
                client,
                "board_inventory",
                "/board/api/boards",
                params={"offset": offset, "limit": 50},
            )
            if total is None:
                total = page["total"]
            require(
                _live_integer(page["total"])
                and page["total"] == total
                and 0 < total <= _LIVE_BOARD_LIMIT
                and page["offset"] == offset
                and page["limit"] == 50
                and isinstance(page["items"], list)
                and len(page["items"]) == min(50, total - offset),
                "board_inventory",
            )
            for item in page["items"]:
                identifier, revision = item["id"], item["revision"]
                require(
                    re.fullmatch(r"[0-9a-f]{32}", identifier)
                    and identifier not in boards
                    and _live_integer(revision),
                    "board_inventory",
                )
                boards[identifier] = revision
            if len(boards) == total:
                return boards
        raise CheckFailed("board_inventory")


async def _live_snapshot(client, path, kind, identifier, revision):
    snapshot = await _live_request(client, kind, f"{path}/{kind}")
    with check(kind):
        require(
            snapshot["id"] == identifier
            and _live_integer(snapshot["revision"])
            and snapshot["revision"] == revision
            and _live_integer(snapshot["cursor"])
            and isinstance(snapshot["elements"], list)
            and len(snapshot["elements"]) <= scene.MAX_ELEMENTS
            and all(isinstance(item["element"], dict) for item in snapshot["elements"])
            and isinstance(snapshot["presence"], list),
            kind,
        )
    return snapshot


async def _live_heartbeat(client, path, presence_id, cursor):
    with check("watch_heartbeat"):
        async with (
            asyncio.timeout(25),
            client.stream(
                "GET",
                f"{path}/watch",
                params={"after": cursor, "presence_id": presence_id},
            ) as response,
        ):
            _live_headers(response, 200, "text/event-stream", "watch_heartbeat")
            pending = bytearray()
            received = 0
            async for chunk in response.aiter_bytes():
                received += len(chunk)
                require(received <= _LIVE_BODY_LIMIT, "watch_heartbeat")
                pending.extend(chunk)
                while (end := pending.find(b"\n\n")) >= 0:
                    if pending[:end] == b": heartbeat":
                        return
                    del pending[: end + 2]
        raise CheckFailed("watch_heartbeat")


async def _live_presence(client, identifier, revision, before):
    path = f"/board/api/boards/{identifier}"
    cursor = before["cursor"]
    history = await _live_request(client, "history", f"{path}/history?limit=1")
    require(
        isinstance(history.get("items"), list) and len(history["items"]) <= 1, "history"
    )
    presence_id = None
    try:
        created = await _live_request(
            client,
            "presence_create",
            f"{path}/presence",
            method="POST",
            status=201,
            json={"status": "release verification"},
        )
        candidate = created.get("presence_id")
        require(
            isinstance(candidate, str)
            and re.fullmatch(r"prs_[A-Za-z0-9_-]{32}", candidate),
            "presence_create",
        )
        presence_id = candidate
        require(created.get("cursor") == cursor, "presence_cursor")
        active = await _live_snapshot(client, path, "scene", identifier, revision)
        require(
            any(item.get("presence_id") == presence_id for item in active["presence"]),
            "presence_visible",
        )
        await _live_heartbeat(client, path, presence_id, cursor)
    finally:
        if presence_id is not None:
            done = await _live_request(
                client,
                "presence_delete",
                f"{path}/presence/{presence_id}",
                method="DELETE",
            )
            require(
                done == {"presence_id": presence_id, "done": True}, "presence_delete"
            )
            after = await _live_snapshot(client, path, "scene", identifier, revision)
            require(
                all(
                    item.get("presence_id") != presence_id for item in after["presence"]
                ),
                "presence_cleanup",
            )
            require(
                after["cursor"] == cursor
                and await _live_request(client, "history", f"{path}/history?limit=1")
                == history,
                "presence_history",
            )


async def _live_verify(client, since):
    with check("live_config"):
        load_env(ROOT)
        log = log_dir() / "board.log"
    receipt = _startup_receipt(log, since)
    async with asyncio.timeout(300):
        require(
            await _live_request(client, "health", "/board/healthz") == {"status": "ok"},
            "health",
        )
        boards = await _live_inventory(client)
        probe = next(iter(boards))
        for identifier, revision in boards.items():
            path = f"/board/api/boards/{identifier}"
            await _live_snapshot(client, path, "read", identifier, revision)
            snapshot = await _live_snapshot(client, path, "scene", identifier, revision)
            if identifier == probe:
                before = snapshot
            await _live_request(
                client,
                "render_png",
                f"{path}/render.png",
                png=True,
                params={"revision": revision},
            )
        require(await _live_inventory(client) == boards, "board_inventory_changed")
    await _live_presence(client, probe, boards[probe], before)
    require(_startup_receipt(log, since) == receipt, "startup_log_changed")
    return len(boards), receipt[1]


async def _run_live_verify(origin: str, since_text: str):
    from httpx2 import AsyncClient

    logging.getLogger("httpx2").disabled = True

    with check("live_arguments"):
        since = datetime.fromisoformat(since_text)
        require(since.utcoffset() == timedelta(0), "live_arguments")
        loopback = re.fullmatch(r"http://127\.0\.0\.1:([0-9]{1,5})", origin)
        require(
            loopback is not None and 1 <= int(loopback[1]) <= 65535, "live_arguments"
        )
    async with AsyncClient(
        base_url=origin,
        trust_env=False,
        follow_redirects=False,
        timeout=25,
        headers={
            "Accept-Encoding": "identity",
            "X-Neenmachine-Author": "board release verifier",
        },
    ) as client:
        count, cleanup = await _live_verify(client, since)
    print(
        f"live verification passed: boards={count} orphan_cleanup={cleanup} schema=v4 integrity=ok foreign_keys=ok"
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
    run.add_argument("--backup-set", required=True, metavar="DIR")
    run.add_argument("--scratch", required=True, metavar="ROOT")
    run.add_argument("--revision", required=True, metavar="FULL_SHA")
    audit.add_argument("--report", type=Path, required=True, metavar="FILE")
    audit.add_argument("--evidence", type=Path, required=True, metavar="DIR")
    live = commands.add_parser(
        "live-verify",
        help="verify the running loopback board without durable writes",
        description="Verify loopback board and its startup receipt using deploy configuration.",
    )
    live.add_argument(
        "--origin", required=True, help="board loopback origin (http://127.0.0.1:8106)"
    )
    live.add_argument(
        "--since",
        required=True,
        help="ISO 8601 UTC timestamp (Z or +00:00), taken before startup",
    )
    args = parser.parse_args()
    if args.command == "live-verify":
        asyncio.run(_run_live_verify(args.origin, args.since))
        return 0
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
    except Exception, KeyboardInterrupt:  # noqa: BLE001 - Fail closed without private diagnostics.
        sys.exit(f"release check failed: {_UNEXPECTED}")
