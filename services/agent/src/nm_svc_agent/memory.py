"""Review and correct what the hosted agent remembers (NM-260 R12, NM-280).

Every read and write goes through zeta serve on a short-lived controller
connection of its own; no zeta file is read here. Memory content never goes
to a log: errors carry fixed text and zeta's safe codes only.

Grouping: with `memory_profile_kinds` negotiated, `state_memory` reports each
entry's real kind (for example `people`, `preferences`, `routines`, `threads`,
`commitments`), and whole-kind `set` documents report `legacy`.
"""

import re
import tomllib
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path

from nm_core.agent import FEATURES, MEMORY_FEATURES, workspace_path, zeta_environment
from nm_core.config import data_dir

from .zeta_client import Client, Problem, Rejected, Unavailable

# zeta's prompt projection cap for the memory block (prompt_projection.py).
PROMPT_CAP = 32 * 1024
# zeta's format-2 entry text cap (entry_store.MAX_ENTRY_TEXT_BYTES).
MAX_CONTENT_BYTES = 4 * 1024
ENTRY_ID = r"[A-Za-z0-9_-]{1,128}"
KIND_KEY = r"[a-z][a-z0-9_-]{0,31}"
REVISION = r"[0-9a-f]{64}"
VERSION_ID = r"[0-9a-f]{32}"
_STATE_PAGES = 10  # 200 rows each: more than zeta keeps active
MESSAGING_DESCRIPTIONS = {
    "people": "Stable facts needed to identify or understand people.",
    "preferences": "Stated likes, dislikes, communication preferences, and corrections.",
    "routines": "Repeated schedules and habits.",
    "threads": "Open conversation topics and follow-ups.",
    "commitments": "Promises, requests, deadlines, and obligations until completed.",
}


def _unavailable(retryable=True):
    return Problem(
        503,
        "engine_unavailable",
        "the agent engine is unavailable.",
        metadata={"retryable": retryable},
    )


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
            "zeta refused the change: the entry, kind, or version is gone, or there is nothing to undo.",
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


def _iso(ns):
    if type(ns) is not int or ns < 0:
        return None
    return datetime.fromtimestamp(ns / 1e9, UTC).isoformat()


def _text(value):
    return value if isinstance(value, str) else None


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


def validate_content(content: str) -> str:
    """Normalize line endings and enforce zeta's entry text rules."""
    text = content.replace("\r\n", "\n").replace("\r", "\n")
    if not text.strip():
        raise Problem(422, "content_blank", "memory text cannot be blank.")
    if any(ord(ch) < 32 and ch not in "\n\t" for ch in text):
        raise Problem(
            422,
            "invalid",
            "memory text contains unsupported control characters.",
        )
    if len(text.encode("utf-8")) > MAX_CONTENT_BYTES:
        raise Problem(
            422,
            "content_too_long",
            f"memory text is too long (limit is {MAX_CONTENT_BYTES} bytes).",
        )
    return text


def _entry(row, kind=None):
    return {
        "id": row["memory_id"],
        "kind": kind if kind is not None else (_text(row.get("kind")) or "legacy"),
        "summary": _text(row.get("summary")) or "",
        "automatic": row.get("automatic") is True,
        "accepted": row.get("accepted") is True,
        "source_session_id": _text(row.get("source_session_id")),
        "created_at": _iso(row.get("created_ns")),
        "updated_at": _iso(row.get("updated_ns")),
    }


def group(memory, rows):
    """Group `state_memory` rows by their real kind (`memory_profile_kinds`).

    `memory` is the `project_show` entry view. Whole-kind `set` documents
    report `legacy` and stay in `other`, alongside any row whose kind is not
    in the project's schema.
    """
    kinds = memory.get("kinds")
    if not isinstance(kinds, list):
        raise TypeError("memory is not in the entry format")
    result = []
    for kind in kinds:
        key = kind["key"]
        if not isinstance(key, str):
            raise TypeError("invalid memory kind")
        result.append(
            {
                "key": key,
                "name": _text(kind.get("name")) or key,
                "description": _text(kind.get("description"))
                or MESSAGING_DESCRIPTIONS.get(key, ""),
                "entries": [],
            }
        )
    by_key = {kind["key"]: kind for kind in result}
    other = []
    for row in rows:
        if not isinstance(row.get("memory_id"), str) or not isinstance(
            row.get("kind"), str
        ):
            raise TypeError("invalid memory row")
        row_kind = row["kind"]
        # zeta's default profile names the schema kind `decisions` and reports
        # state rows as `decision`; keep `legacy` documents out of entry kinds.
        target_key = (
            "decisions"
            if row_kind == "decision" and "decisions" in by_key
            else row_kind
        )
        target = by_key.get(target_key)
        entry = _entry(row, target_key if target else row_kind)
        (target["entries"] if target else other).append(entry)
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


async def _created_entry_id(zeta, project, version_id):
    """Read the resulting entry id from `project_memory_log` `after_entries`."""
    if not isinstance(version_id, str) or not re.fullmatch(VERSION_ID, version_id):
        return None
    try:
        logged = await zeta.call(
            "project_memory_log",
            project_id=project,
            version_id=version_id,
            limit=10,
        )
        after = logged["version"]["after_entries"]
        if isinstance(after, list) and len(after) == 1:
            found = after[0].get("id")
            if isinstance(found, str) and re.fullmatch(ENTRY_ID, found):
                return found
    except Problem, KeyError, TypeError, ValueError, AttributeError:
        return None
    return None


class Memory:
    """The memory review seam: reads, CAS writes, and the prompt block."""

    def __init__(self, path, runner):
        self.path = path
        self.runner = runner

    @asynccontextmanager
    async def _controller(self):
        try:
            client = await Client.connect(self.path)
        except Unavailable:
            raise _unavailable() from None
        try:
            try:
                info = await client.call(
                    "hello",
                    protocol_version="1.2",
                    features=(*FEATURES, *MEMORY_FEATURES),
                )
                client.check_hello(info, FEATURES)
            except Unavailable, Rejected:
                raise _unavailable() from None
            if not set(MEMORY_FEATURES) <= set(info["capabilities"]["features"]):
                raise Problem(
                    503,
                    "memory_unsupported",
                    "this engine cannot show memory.",
                    metadata={"retryable": False},
                )
            try:
                yield _Session(client)
            except KeyError, TypeError, ValueError, AttributeError:
                # A reply that does not match the pinned protocol.
                raise _unavailable(False) from None
        finally:
            await client.close()

    async def overview(self):
        async with self._controller() as zeta:
            project = await zeta.project()
            show = await zeta.call("project_show", project_id=project)
            rows = await zeta.state_rows(project)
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

    async def change(self, op, revision, target=None, *, kind=None, content=None):
        text = validate_content(content) if op in ("add", "update") else None
        async with self._controller() as zeta:
            project = await zeta.project()
            if op == "add":
                show = await zeta.call("project_show", project_id=project)
                kinds = show["memory"].get("kinds")
                if not isinstance(kinds, list):
                    raise Problem(
                        409,
                        "memory_format",
                        "memory is not in the entry format; run bin/nm agent-memory-profile.",
                    )
                allowed = {
                    item["key"]
                    for item in kinds
                    if isinstance(item, dict) and isinstance(item.get("key"), str)
                }
                if kind not in allowed:
                    raise Problem(422, "invalid_kind", "unknown memory kind.")
                mutation = {"format": 2, "op": "add", "kind": kind, "content": text}
            elif op == "update":
                mutation = {
                    "format": 2,
                    "op": "update",
                    "target": target,
                    "content": text,
                }
            elif op == "resolve":
                mutation = {"format": 2, "op": "resolve", "entry_ids": [target]}
            else:
                mutation = {"format": 2, "op": op, "target": target}
            result = await zeta.call(
                "project_memory_update",
                project_id=project,
                revision=revision,
                mutation=mutation,
            )
            if not re.fullmatch(REVISION, result["revision"]):
                raise ValueError("invalid memory revision")
            if op not in ("add", "update"):
                return {"revision": result["revision"]}
            data = result.get("data")
            version_id = data.get("version_id") if isinstance(data, dict) else None
            entry_id = await _created_entry_id(zeta, project, version_id)
            if entry_id is None and op == "update":
                entry_id = target
            return {"revision": result["revision"], "entry_id": entry_id}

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


class _Session:
    """One negotiated controller; maps every zeta refusal to a typed problem."""

    def __init__(self, client):
        self.client = client

    async def call(self, method, missing=False, **params):
        """`missing`: zeta answers an unknown id of this read with a bare
        invalid-params (entry) or internal error (version); say not found."""
        try:
            return await self.client.call(method, **params)
        except Rejected as exc:
            if missing and exc.code in (-32602, -32000):
                raise Problem(404, "not_found", "memory item not found.") from None
            raise refusal(exc) from None
        except Unavailable:
            raise _unavailable() from None

    async def project(self):
        """The id of the workspace project (registered by the main thread)."""
        workspace = workspace_path(data_dir())
        roots = {str(workspace), str(workspace.resolve())}
        listing = await self.call("list_projects", limit=1000)
        for project in listing["projects"]:
            if roots.intersection(project.get("roots") or ()):
                return project["id"]
        raise Problem(409, "memory_no_project", "the agent has no memory project yet.")

    async def state_rows(self, project):
        rows, cursor = [], None
        for _ in range(_STATE_PAGES):
            page = await self.call(
                "state_memory", project_id=project, limit=200, cursor=cursor
            )
            rows.extend(page["items"])
            cursor = page.get("next_cursor")
            if cursor is None:
                break
        return rows
