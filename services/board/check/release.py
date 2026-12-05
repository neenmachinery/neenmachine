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
from itertools import count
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
    _publish_report(args.scratch, wire)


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
