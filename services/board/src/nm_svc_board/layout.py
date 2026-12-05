"""Bounded subprocess bridge to the board compositor."""

import json
import os
import shutil
import subprocess
import tempfile
from hashlib import sha256
from itertools import chain
from pathlib import Path

from .model import BoardError
from .scene import element_bounds, identity_claims

_MAX_OUTPUT = 4 * 1024 * 1024


def compose_context(elements, previous=None):
    neighbors = []
    for element in elements:
        bounds = element_bounds(element)
        neighbors.append(
            {
                **element,
                "x": bounds.min_x,
                "y": bounds.min_y,
                "width": bounds.width,
                "height": bounds.height,
            }
        )
    return {"neighbors": neighbors, "previous": previous}


def compose_cluster(request, context):
    return _invoke("boardLayoutCli", {"request": request, "context": context})


def materialize_cluster(request, context):
    return _invoke("boardLayoutCli", {"materialize": request, "context": context})


def _invalid_output():
    return BoardError(
        503,
        "layout_unavailable",
        "board layout returned invalid geometry; retry shortly.",
    )


def _invoke(entry, value):
    bun = shutil.which("bun")
    if bun is None:
        raise BoardError(
            503, "layout_unavailable", "board layout is unavailable; retry shortly."
        )
    repo = Path(__file__).resolve().parents[4]
    payload = json.dumps(value, ensure_ascii=False, separators=(",", ":")).encode()
    if len(payload) > _MAX_OUTPUT:
        raise BoardError(
            413, "board_too_large", "board layout input exceeds the 4 MiB limit."
        )
    try:
        with (
            tempfile.TemporaryFile() as stdout_file,
            tempfile.TemporaryFile() as stderr_file,
        ):
            process = subprocess.Popen(
                [bun, f"web/src/{entry}.ts"],
                cwd=repo,
                env={"PATH": os.environ.get("PATH", "")},
                stdin=subprocess.PIPE,
                stdout=stdout_file,
                stderr=stderr_file,
            )
            try:
                process.communicate(payload, timeout=3)
            except subprocess.TimeoutExpired as exc:
                process.kill()
                process.communicate()
                raise BoardError(
                    503, "layout_unavailable", "board layout timed out; retry shortly."
                ) from exc
            stdout_size, stderr_size = stdout_file.tell(), stderr_file.tell()
            stdout_file.seek(0)
            stdout = stdout_file.read(_MAX_OUTPUT + 1)
    except OSError as exc:
        raise BoardError(
            503, "layout_unavailable", "board layout failed; retry shortly."
        ) from exc
    if process.returncode or stdout_size > _MAX_OUTPUT or stderr_size > 64 * 1024:
        raise BoardError(
            503, "layout_unavailable", "board layout failed; retry shortly."
        )
    try:
        layout = json.loads(stdout)
        if "quality" in layout:
            raise BoardError(
                422,
                "layout_quality_failed",
                "candidate did not meet the board visual-quality gate",
                fields=layout["quality"],
            )
        if not isinstance(layout, dict):
            raise TypeError("expected layout result")
    except (ValueError, KeyError, TypeError) as exc:
        raise _invalid_output() from exc
    return layout


def _allocate(keys, occupied, candidate):
    names = {}
    for key in sorted(set(keys)):
        probe = 0
        while (name := candidate(key, probe)) in occupied:
            probe += 1
        names[key] = name
        occupied.add(name)
    return names


def allocate_ids(board_id, namespace, elements, groups, existing, reserved=()):
    """Pure board ID spec: sorted local keys, first free probe per identity domain.

    Elements use semanticId:part; native groups use namespace:semanticId.
    Layout membership uses the request namespace, not a semantic item ID.
    """
    element_ids, group_ids, layouts = set(), set(), set()
    for ids, groups_for_element, layouts_for_element in chain(
        map(identity_claims, existing), reserved
    ):
        element_ids.update(ids)
        group_ids.update(groups_for_element)
        layouts.update(layouts_for_element)

    def hashed(kind, key, probe):
        suffix = f"\0{probe}" if kind == "e" or probe else ""
        value = sha256(f"{board_id}\0{namespace}\0{key}{suffix}".encode()).hexdigest()
        return f"{kind}_{value[:40]}"

    names = _allocate(elements, element_ids, lambda key, i: hashed("e", key, i))
    memberships = _allocate(groups, group_ids, lambda key, i: hashed("g", key, i))
    layout = _allocate(
        [namespace], layouts, lambda key, i: hashed("l", key, i) if i else key
    )[namespace]
    return names, memberships, layout


def canonical_ids(elements, board_id: str, request: dict, existing, *, reserved=()):
    """Translate compositor-local IDs and all references before persistence."""
    kinds = {item["id"]: item["kind"] for item in request["items"]}
    names, groups, layout = allocate_ids(
        board_id,
        request["id"],
        (e["id"] for e in elements),
        (group for e in elements for group in e["groupIds"]),
        existing,
        reserved,
    )
    if len(names) != len(elements):
        raise _invalid_output()
    out = []
    for element in elements:
        element = dict(element, id=names[element["id"]], locked=False)
        metadata = element["customData"]["board"]
        element["customData"] = {
            "board": {
                **metadata,
                "semanticType": kinds[metadata["semanticId"]],
                "pattern": request["pattern"],
                "layoutGroupId": layout,
            }
        }
        element["groupIds"] = [groups[group] for group in element["groupIds"]]
        element["boundElements"] = [
            dict(ref, id=names[ref["id"]]) for ref in element["boundElements"] or ()
        ]
        for key in ("frameId", "containerId"):
            if element.get(key):
                element[key] = names[element[key]]
        for key in ("startBinding", "endBinding"):
            if element.get(key):
                element[key] = dict(
                    element[key], elementId=names[element[key]["elementId"]]
                )
        out.append(element)
    return out
