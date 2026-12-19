"""Review and correct what the hosted agent remembers (NM-260 R12).

Every read and write goes through zeta serve on a short-lived controller
connection of its own; no zeta file is read here. Memory content never goes
to a log: errors carry fixed text and zeta's safe codes only.

Grouping: zeta's `state_memory` maps every messaging-profile kind to `legacy`
(ZETA-543 pending), so the kind of each entry comes from the `project_show`
entry view, whose rendered kinds name each entry id.
"""

import asyncio
import re
import tomllib
from contextlib import asynccontextmanager
from pathlib import Path

from nm_core.agent import MEMORY_FEATURES, zeta_environment
from nm_core.config import data_dir
from nm_core.db import DatabaseBusy

from .main_thread import list_compactions
from .zeta_client import Problem, Rejected, Unavailable
from .zeta_view import iso_ns as _iso
from .zeta_view import open_controller
from .zeta_view import text as _text
from .zeta_view import unavailable as _unavailable

# zeta's prompt projection cap for the memory block (prompt_projection.py).
PROMPT_CAP = 32 * 1024
ENTRY_ID = r"[A-Za-z0-9_-]{1,128}"
REVISION = r"[0-9a-f]{64}"
VERSION_ID = r"[0-9a-f]{32}"
_RENDERED_ENTRY = re.compile(rf"^\s*- `({ENTRY_ID})` ", re.MULTILINE)


def refusal(exc: Rejected) -> Problem:
    """The typed problem for a zeta refusal; never zeta's message text."""
    data = exc.data if isinstance(exc.data, dict) else {}
    reason = data.get("reason")
    if exc.code == -32009 and exc.safe_code == "stale_project_memory_revision":
        return Problem(
            409,
            "memory_stale",
            "memory changed since this view was read. read it again.",
        )
    if exc.code == -32602 and reason == "secret_refused":
        return Problem(
            422,
            "secret_refused",
            "zeta refused the change because it looks like a secret. nothing was saved.",
        )
    if exc.code == -32602 and reason == "operation_rejected":
        return Problem(
            409,
            "memory_rejected",
            "zeta refused the change: the entry or version is gone, or there is nothing to undo.",
        )
    if exc.code == -32602 and exc.safe_code in (
        "project_not_found",
        "session_not_found",
    ):
        return Problem(404, "not_found", "memory item not found.")
    if exc.code == -32602:
        return Problem(422, "invalid", "zeta refused this memory request.")
    if exc.code == -32004:
        return Problem(
            503,
            "memory_busy",
            "memory is busy. try again.",
            metadata={"retryable": True},
        )
    return _unavailable(False)


def _automatic_enabled():
    """Read `[memory] auto` from the engine's rendered settings.toml, or None."""
    settings = Path(zeta_environment(data_dir())["ZETA_HOME"]) / "settings.toml"
    try:
        parsed = tomllib.loads(settings.read_text("utf-8"))
    except OSError, UnicodeDecodeError, tomllib.TOMLDecodeError:
        return None
    memory = parsed.get("memory")
    if not isinstance(memory, dict):
        return None
    auto = memory.get("auto")
    return auto if type(auto) is bool else None


def _entry(row):
    return {
        "id": row["memory_id"],
        "summary": _text(row.get("summary")) or "",
        "automatic": row.get("automatic") is True,
        "accepted": row.get("accepted") is True,
        "source_session_id": _text(row.get("source_session_id")),
        "created_at": _iso(row.get("created_ns")),
        "updated_at": _iso(row.get("updated_ns")),
    }


def group(memory, rows):
    """Group `state_memory` rows by the kind whose rendered view names them.

    `memory` is the `project_show` entry view. Rows no kind names (a rendered
    kind zeta shortened to fit a frame) go to `other`.
    """
    kinds = memory.get("kinds")
    if not isinstance(kinds, list):
        raise TypeError("memory is not in the entry format")
    placed = {}
    result = []
    for kind in kinds:
        key = kind["key"]
        if not isinstance(key, str):
            raise TypeError("invalid memory kind")
        for found in _RENDERED_ENTRY.findall(_text(kind.get("rendered")) or ""):
            placed.setdefault(found, key)
        result.append(
            {
                "key": key,
                "name": _text(kind.get("name")) or key,
                "description": _text(kind.get("description")) or "",
                "entries": [],
            }
        )
    by_key = {kind["key"]: kind for kind in result}
    other = []
    for row in rows:
        if not isinstance(row.get("memory_id"), str):
            raise TypeError("invalid memory row")
        target = by_key.get(placed.get(row["memory_id"]))
        (target["entries"] if target else other).append(_entry(row))
    return result, other


def prompt_block(session):
    """The memory block of a session's current system prompt, and its size."""
    prompt = session.get("system_prompt")
    components = session.get("prompt_components")
    if not isinstance(prompt, str) or not isinstance(components, dict):
        raise TypeError("invalid session metadata")
    component = components.get("project_memory")
    if component is None:
        return None
    offset, length = component.get("offset"), component.get("length")
    if (
        type(offset) is not int
        or type(length) is not int
        or offset < 0
        or length < 0
        or offset + length > len(prompt)
    ):
        raise ValueError("invalid memory block offsets")
    return prompt[offset : offset + length]


def _sources(entries):
    seen = {}
    for entry in entries:
        for source in entry.get("sources") or ():
            key = (
                source.get("session_id"),
                source.get("seq_start"),
                source.get("seq_end"),
            )
            if isinstance(key[0], str) and all(type(n) is int for n in key[1:]):
                seen.setdefault(
                    key,
                    {
                        "session_id": key[0],
                        "seq_start": key[1],
                        "seq_end": key[2],
                        "observed_at": _text(source.get("observed_at")),
                    },
                )
    return list(seen.values())


def _operations(record):
    return [
        {
            "type": op["type"],
            "automatic": op.get("automatic") is True,
            "reason": _text(op.get("reason")) or "",
            "entry_ids": list(dict.fromkeys((*op["target_ids"], *op["result_ids"]))),
        }
        for op in record.get("operations") or ()
    ]


def _version(record):
    return {
        "version": record["version"],
        "created_at": _text(record.get("created_at")),
        "kind": _text(record.get("kind")) or "",
        "operations": _operations(record),
    }


class Memory:
    """The memory review seam: reads, CAS writes, and the prompt block."""

    def __init__(self, path, runner):
        self.path = path
        self.runner = runner

    @asynccontextmanager
    async def _controller(self):
        async with open_controller(
            self.path,
            MEMORY_FEATURES,
            unsupported=("memory_unsupported", "this engine cannot show memory."),
            refusal=refusal,
            not_found_detail="memory item not found.",
            no_project=("memory_no_project", "the agent has no memory project yet."),
        ) as zeta:
            yield zeta

    async def overview(self):
        async with self._controller() as zeta:
            project = await zeta.project()
            show = await zeta.call("project_show", project_id=project)
            rows = await zeta.state_pages("state_memory", project_id=project)
            memory = show["memory"]
            if not isinstance(memory.get("kinds"), list):
                raise Problem(
                    409,
                    "memory_format",
                    "memory is not in the entry format; run bin/nm agent-memory-profile.",
                )
            kinds, other = group(memory, rows)
            return {
                "project_id": project,
                "revision": memory["digest"],
                "profile": _text(memory.get("profile")),
                "automatic": _automatic_enabled(),
                "kinds": kinds,
                "other": other,
            }

    async def entry(self, entry_id):
        async with self._controller() as zeta:
            project = await zeta.project()
            detail = await zeta.call(
                "state_memory_detail",
                missing=True,
                project_id=project,
                memory_id=entry_id,
            )
            log = await zeta.call(
                "project_memory_log", project_id=project, entry_id=entry_id, limit=1000
            )
            versions = [_version(v) for v in reversed(log["versions"])]
            sources = []
            if versions:
                touched = await zeta.call(
                    "project_memory_log",
                    project_id=project,
                    version_id=versions[0]["version"],
                    entry_id=entry_id,
                    source_limit=64,
                )
                version = touched["version"]
                sources = _sources(
                    version["after_entries"] or version["before_entries"]
                )
            return {
                **_entry(detail["memory"]),
                "body": _text(detail.get("body")) or "",
                "truncated": detail.get("truncated") is True,
                "sources": sources,
                "versions": versions,
            }

    async def log(self):
        async with self._controller() as zeta:
            project = await zeta.project()
            log = await zeta.call("project_memory_log", project_id=project, limit=1000)
            return {"versions": [_version(v) for v in reversed(log["versions"])]}

    async def version(self, version_id):
        async with self._controller() as zeta:
            project = await zeta.project()
            result = await zeta.call(
                "project_memory_log",
                missing=True,
                project_id=project,
                version_id=version_id,
                source_limit=64,
                limit=100,
            )
            record = result["version"]
            return {
                **_version(record),
                "diff": _text(record.get("diff")) or "",
                "diff_truncated": record.get("diff_truncated") is True,
                "sources": _sources(
                    [*record["after_entries"], *record["before_entries"]]
                ),
            }

    async def change(self, op, revision, target):
        mutation = {"format": 2, "op": op}
        if op == "resolve":
            mutation["entry_ids"] = [target]
        else:
            mutation["target"] = target
        async with self._controller() as zeta:
            project = await zeta.project()
            result = await zeta.call(
                "project_memory_update",
                project_id=project,
                revision=revision,
                mutation=mutation,
            )
            if not re.fullmatch(REVISION, result["revision"]):
                raise ValueError("invalid memory revision")
            return {"revision": result["revision"]}

    async def prompt(self):
        """What the resident session sees: its memory block and last resume."""
        session = (await self.runner.thread.checkpoint())["session_id"]
        if session is None:
            raise Problem(
                409, "session_unbound", "the main thread has no engine session yet."
            )
        try:
            async with self.runner.idle_controller() as client:
                status = await client.call("status", session_id=session)
        except Unavailable:
            raise _unavailable() from None
        except Rejected as exc:
            raise refusal(exc) from None
        try:
            block = prompt_block(status["session"])
        except KeyError, TypeError, ValueError:
            raise _unavailable(False) from None
        return {
            "session_id": session,
            "block": block,
            "bytes": None if block is None else len(block.encode()),
            "cap": PROMPT_CAP,
            "last_resume_at": self.runner.last_reconnect_at,
        }

    async def compactions(self, limit: int = 50):
        """Compaction history from agent.db, newest first, for the last 90 days."""
        try:
            return await asyncio.to_thread(list_compactions, limit)
        except DatabaseBusy:
            raise _unavailable(True) from None
