"""Steps of the main thread: tool calls and reasoning, as rows and live views.

Both views come from one zeta call and its result, or one thinking part (history
decides, D6). Every string goes through `redaction.bounded` first, so storage
and SSE frames never hold an unredacted value. Only named fields are read: no
thinking signature, encrypted content, redacted thinking data, image bytes, or
spill path is ever kept.
"""

import json
import os
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

from .conversations import key, now
from .redaction import MARGIN, bounded, stable_prefix

# Steps per turn, tool calls and reasoning together: zeta bounds each field;
# this bounds the transcript.
MAX_STEP_ROWS = 256
LINE = 200  # characters of a one-line field, before "…"
ARGS_BYTES = 16 * 1024
FIELD_BYTES = 8000  # zeta's own bound on each result string
CWD_BYTES = 1024
DETAIL_BYTES = 48 * 1024
_SUBJECTS = ("command", "cmd", "path", "url", "pattern", "query")
# zeta protocol.bounded (e30673e `server/protocol.py:1246-1251`)
_ENGINE_CUT = re.compile(r"\.\.\. \[truncated: [0-9]+ bytes\]\Z")
# zeta tools/_results.py:249-257: the note names a local spill file.
_SPILL = re.compile(r"(output saved to ).+?(?=(?: \([^)\n]*\))?\. Read it with read)")


@dataclass(frozen=True, slots=True)
class Call:
    """One top-level tool call of a turn, with its matched result, if any."""

    replies_before: int
    call_id: str
    name: str
    arguments: dict
    arguments_truncated: bool
    status: str  # "running" | "done" | "error" | "canceled"
    result: dict | None


@dataclass(frozen=True, slots=True)
class Reasoning:
    """One nonblank thinking part of a turn: its text, not its signature."""

    replies_before: int
    ordinal: int  # nonblank thinking parts before it in the turn
    text: str


def _fit(text, limit):
    """Redacted `text` of at most `limit` UTF-8 bytes, and whether it was cut."""
    text, cut = bounded(_SPILL.sub(r"\1[path omitted]", text), limit)
    fitted = text.encode()[:limit].decode(errors="ignore")
    return fitted, cut or fitted != text


def _line(text):
    """The first nonblank line, redacted, at most LINE characters plus "…"."""
    text = _SPILL.sub(r"\1[path omitted]", text.lstrip("\r\n\t "))
    kept, cut = bounded(text, LINE)
    line, newline, _ = kept.partition("\n")
    line = line.rstrip("\r")
    return line + "…" if cut and not newline else line


def _compact(value):
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def _subject(arguments):
    found = [k for k in _SUBJECTS if isinstance(arguments.get(k), str)]
    return arguments[found[0]] if len(found) == 1 else None


def args_line(arguments):
    subject = _subject(arguments)
    if subject is None:
        subject = ", ".join(f"{k}={_compact(v)}" for k, v in arguments.items())
    kept, cut = bounded(subject, LINE)
    kept = kept.replace("\r\n", "⏎").replace("\n", "⏎").replace("\r", "⏎")
    return kept + "…" if cut else kept


def _bash(result):
    """bash's structured fields, when zeta sent them."""
    value = result.get("structured_content")
    if isinstance(value, dict) and type(value.get("exit_code")) is int:
        return value
    return None


def result_line(result):
    if result is None:
        return None
    if bash := _bash(result):
        streams = (bash.get("stderr"), bash.get("stdout"))
        if bash["exit_code"] == 0:
            streams = streams[::-1]
        for text in (*streams, result.get("content")):
            if isinstance(text, str) and text.strip():
                return _line(text)
        return ""
    return _line(result.get("content") or "")


def view(call, observed=None):
    """The small fields of a step row: snapshot, SSE, and `messages.tool`.

    `observed` is the timing of `ObservedSteps`; without it the timing is null.
    """
    bash = _bash(call.result) if call.result else None
    return {
        "args": args_line(call.arguments),
        "result": result_line(call.result),
        "exit_code": bash["exit_code"] if bash else None,
        "started_at": None,
        "duration_ms": None,
        **(observed or {}),
        "detail": True,
    }


def detail(call):
    """The redacted full detail of a step, at most DETAIL_BYTES of JSON."""
    # The bare subject only when it is the whole call: an edit's strings or a
    # write's content must stay in the detail (first write wins).
    subject = _subject(call.arguments)
    text = (
        subject
        if subject is not None and len(call.arguments) == 1
        else json.dumps(call.arguments, ensure_ascii=False, indent=2)
    )
    args, cut = _fit(text, ARGS_BYTES)
    value = {"args": {"text": args, "truncated": cut or call.arguments_truncated}}
    if call.result is not None:
        value["result"] = _result_detail(call.result)
    encoded = json.dumps(value, ensure_ascii=False)
    # Escapes can grow the JSON past the bound: halve the longest text.
    while len(encoded.encode()) > DETAIL_BYTES:
        part, field = max(
            (
                (part, field)
                for part in (value["args"], value.get("result") or {})
                for field in ("text", "stdout", "stderr")
                if part.get(field)
            ),
            key=lambda found: len(json.dumps(found[0][found[1]])),
        )
        size = len(part[field].encode()) // 2
        part[field] = part[field].encode()[:size].decode(errors="ignore")
        part["truncated"] = True
        encoded = json.dumps(value, ensure_ascii=False)
    return encoded


def _result_detail(result):
    content = result.get("content") or ""
    text, cut = _fit(content, FIELD_BYTES)
    bash = _bash(result) or {}
    blocks = result.get("content_blocks") or []
    value = {
        "text": text,
        "truncated": cut
        or bool(_ENGINE_CUT.search(content))
        or result.get("structured_content_truncated") is True
        or bash.get("stdout_truncated") is True
        or bash.get("stderr_truncated") is True,
        "exit_code": bash.get("exit_code"),
        "stdout": None,
        "stderr": None,
        "cwd_after": None,
        "images": sum(block.get("type") == "image" for block in blocks),
    }
    for field, limit in (("stdout", FIELD_BYTES), ("stderr", FIELD_BYTES)):
        if isinstance(bash.get(field), str):
            value[field], cut = _fit(bash[field], limit)
            value["truncated"] |= cut or bool(_ENGINE_CUT.search(bash[field]))
    if isinstance(bash.get("cwd_after"), str):
        value["cwd_after"] = _fit(bash["cwd_after"], CWD_BYTES)[0]
    return value


class ObservedSteps:
    """The live tool frames this process saw, newest MAX_STEP_ROWS steps.

    For each step row id it keeps the redacted detail (the steps endpoint
    answers a running or uncommitted call from it) and the observed timing:
    the receive time of `tool_start` and `tool_end`. A row commits with that
    timing only when this process saw both frames; after a restart or a
    missed frame it stays null. Delete the timing part when zeta's durable
    tool timing (tool_timing_v1) is pinned.
    """

    def __init__(self):
        self._steps = OrderedDict()

    def observe(self, id, call):
        """The view fields of a live frame; `call.status` "running" is a start."""
        clock = time.monotonic()
        step = self._steps.pop(id, None) or {
            "started_at": None,
            "clock": None,
            "duration_ms": None,
        }
        if call.status == "running":
            if step["clock"] is None:  # a rejoin repeats the start
                step.update(started_at=now(), clock=clock)
        elif step["clock"] is not None and step["duration_ms"] is None:
            step["duration_ms"] = max(0, round((clock - step["clock"]) * 1000))
        step["detail"] = detail(call)
        self._steps[id] = step
        while len(self._steps) > MAX_STEP_ROWS:
            self._steps.popitem(last=False)
        return view(call, self._timing(step))

    @staticmethod
    def _timing(step):
        return {"started_at": step["started_at"], "duration_ms": step["duration_ms"]}

    def detail(self, id):
        """The detail JSON of a step seen live and not yet committed, or None."""
        step = self._steps.get(id)
        return step and step["detail"]

    def timings(self):
        """Row id -> timing of each step whose start and end were both seen."""
        return {
            id: self._timing(step)
            for id, step in self._steps.items()
            if step["duration_ms"] is not None
        }

    def committed(self, ids):
        for id in ids:
            self._steps.pop(id, None)


PREVIEW = 280  # characters of a reasoning row's preview, before "…"
PREVIEW_WORD = 20  # a cut preview ends at a space in its last characters
# The live text of one reasoning block; the redactor reads a bounded window.
LIVE_CHARS = 4 * FIELD_BYTES
# zeta's provider of the main thread (see MainThreadRunner._sync_settings).
PROVIDER_ENV = "NM_AGENT_PROVIDER"
# Frames that end a run of thinking deltas: another content block starts, the
# message commits or restarts, or the provider segment or turn ends.
_RUN_ENDS = {
    "assistant_delta",
    "assistant_message",
    "assistant_reset",
    "tool_start",
    "tool_end",
    "turn_start",
    "agent_end",
    "error",
    "turn_aborted",
}


def reasoning_id(session, turn, ordinal):
    """A reasoning row's id, the same for its live view and its committed row:
    the served turn and the part's ordinal among the turn's nonblank thinking."""
    return key("main-reasoning", session, turn, ordinal)


def provider_summary():
    """Whether the reasoning text is a provider summary (Codex) of hidden
    reasoning, not the model's own text (Claude thinking)."""
    return os.environ.get(PROVIDER_ENV, "codex") == "codex"


def thinking_text(part):
    """The text of one thinking part or block; nothing else of it is read."""
    text = part.get("text") if isinstance(part, dict) else None
    return text if isinstance(text, str) and text.strip() else ""


def reasoning_view(text):
    """A reasoning row's preview text and its `tool` JSON fields."""
    kept, cut = bounded(text.strip(), PREVIEW)
    if cut:  # at the last space near the end, when there is one
        space = max(kept.rfind(c, len(kept) - PREVIEW_WORD) for c in " \t\n")
        kept = (kept[:space] if space > 0 else kept).rstrip() + "…"
    return kept, {"provider_summary": provider_summary(), "clipped": cut}


def reasoning_detail(text):
    """The redacted full reasoning text, at most FIELD_BYTES."""
    value = {"text": _fit(text.strip(), FIELD_BYTES)[0]}
    return json.dumps(value | {"provider_summary": provider_summary()})


def _nonblank_thinking(message):
    """How many nonblank thinking blocks a live `assistant_message` holds."""
    content = message.get("content") if isinstance(message, dict) else None
    blocks = content if isinstance(content, list) else ()
    return sum(
        1
        for block in blocks
        if isinstance(block, dict)
        and block.get("type") == "thinking"
        and thinking_text(block)
    )


class LiveReasoning:
    """The live views of the running turn's reasoning, one block per run of
    `kind: "thinking"` deltas.

    A block takes the id its committed row gets (`reasoning_id`): zeta streams
    each thinking block as one run, and history keeps it as one part, so the
    n-th nonblank run of a turn is its n-th nonblank part. Each
    `assistant_message` and each join count again from committed content, so
    a run that never became a part (a reset attempt) shifts no later id.
    Without a known turn id (a join during a delivery's first segment) no view
    is sent; the committed rows still come.

    A view is {id, text, replace, provider_summary}: `text` extends what was
    sent for the block, or replaces it when `replace` (a redaction or a reset
    changed earlier text). The whole text is redacted each time; while a run
    streams, only its `redaction.stable_prefix` is, so no part of a secret is
    sent before the redactor sees all of it. Only `type` and `text` of a block
    are read.
    """

    def __init__(self):
        self._turn = None
        self.join(None, 0)

    def join(self, turn, base):
        """Start at a (re)join or a new turn. `base` counts the turn's committed
        nonblank parts; zeta resends the streaming message's runs merged."""
        if turn is None or turn != self._turn:
            self._shown = {}  # block id -> redacted text sent
        self._turn, self._base, self._runs, self._run = turn, base, 0, None

    def observe(self, session, frame):
        """The views to send for one top-level live frame, in order."""
        event = frame.get("event")
        if event == "assistant_delta" and frame.get("kind") == "thinking":
            delta = frame.get("delta")
            if isinstance(delta, str):
                run = self._run = self._run or {"id": None, "raw": "", "stable": 0}
                run["raw"] = (run["raw"] + delta)[:LIVE_CHARS]
                return self._show(session, hold=True)
            return []
        if event not in _RUN_ENDS:
            return []
        views = self._show(session, hold=False) if self._run else []
        self._run = None
        if event == "turn_start":
            data = frame.get("data")
            turn = data.get("turn_id") if isinstance(data, dict) else None
            if isinstance(turn, str) and turn != self._turn:
                self.join(turn, 0)
        elif event == "assistant_message":
            self._base += _nonblank_thinking(frame.get("message"))
            self._runs = 0
        elif event == "assistant_reset":
            self._runs = 0  # the next attempt's runs take the same ids
        return views

    def _show(self, session, hold):
        run = self._run
        if hold and run["stable"] > FIELD_BYTES + MARGIN:
            # The kept text is full, so a delta adds nothing to show: skip the
            # redaction. The run's last frame (not held) redacts it all again.
            return []
        stable = stable_prefix(run["raw"]) if hold else run["raw"]
        if hold and len(stable) == run["stable"]:
            return []
        run["stable"] = len(stable)
        if not stable.strip() or self._turn is None:
            return []
        if run["id"] is None:
            ordinal = self._base + self._runs
            if ordinal >= MAX_STEP_ROWS:
                return []
            run["id"] = reasoning_id(session, self._turn, ordinal)
            self._runs += 1
        text = _fit(stable.strip(), FIELD_BYTES)[0]
        sent = self._shown.get(run["id"], "")
        if text == sent:
            return []
        # The first view of a block replaces: a reloaded page can keep text that
        # an earlier process sent for it.
        replace = run["id"] not in self._shown or not text.startswith(sent)
        self._shown[run["id"]] = text
        return [
            {
                "id": run["id"],
                "text": text if replace else text[len(sent) :],
                "replace": replace,
                "provider_summary": provider_summary(),
            }
        ]
