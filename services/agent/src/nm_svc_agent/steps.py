"""Tool steps of the main thread: one-line view fields and the redacted detail.

Both views come from one zeta call and its result (history decides, D6). Every
string goes through `redaction.bounded` first, so storage and SSE frames never
hold an unredacted value. Only named fields are read: no thinking signature,
encrypted content, image bytes, or spill path is ever kept.
"""

import json
import re
import time
from collections import OrderedDict
from dataclasses import dataclass

from .conversations import now
from .redaction import bounded

# Tool steps per turn: zeta bounds each field; this bounds the transcript.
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
    status: str  # "running" | "done" | "error"; a canceled call is "error" for now
    result: dict | None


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
