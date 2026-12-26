"""The zeta library seam for home-scope skills and role briefs (NM-265 S5).

Every call opens a short-lived controller connection of its own and negotiates
`LIBRARY_FEATURES`, so it works with no healthy resident session. Scope is
always the host's choice (`home`); nothing here reads or writes zeta files.
Every write passes `refuse_secrets: true`: zeta refuses a secret-looking
document before any file change. Documents never reach a log or an error:
refusals carry fixed text and zeta's safe codes only.
"""

import hashlib
import re
from dataclasses import dataclass
from typing import Literal

from nm_core.agent import LIBRARY_FEATURES

from .zeta_client import Problem, Rejected
from .zeta_view import open_controller
from .zeta_view import unavailable as _unavailable

Kind = Literal["skill", "role"]
METHODS = {
    "skill": ("skill_read", "skill_write", "skill_delete"),
    "role": ("agent_profile_read", "agent_profile_write", "agent_profile_delete"),
}
SCOPE = "home"
REVISION = re.compile(r"[0-9a-f]{64}")
_INVALID_DOCUMENT = frozenset(
    {
        "invalid_document",
        "contains_redaction_marker",
        "name_mismatch",
        "document_too_large",
        "unsafe_path",
        "name_too_long",
    }
)


def revision_of(document: str) -> str:
    """zeta's file revision: the SHA-256 of the exact UTF-8 bytes."""
    return hashlib.sha256(document.encode("utf-8")).hexdigest()


@dataclass(frozen=True, slots=True)
class Item:
    """A detail read. `document` is the round-trip copy, or None when zeta
    gives none (redacted, too large, built-in)."""

    revision: str
    source: str
    editable: bool
    redacted: bool
    truncated: bool
    document: str | None


def refusal(exc: Rejected) -> Problem:
    """The typed problem for a zeta refusal; never zeta's message or detail."""
    data = exc.data if isinstance(exc.data, dict) else {}
    reason = data.get("reason")
    if exc.code == -32602 and exc.safe_code == "secret_detected":
        return Problem(
            422,
            "secret_detected",
            "zeta refused the document because it looks like a secret. nothing was saved.",
        )
    if exc.code == -32602 and reason == "resource_not_found":
        return Problem(404, "not_found", "the skill or role brief was not found.")
    if exc.code == -32602 and reason == "packaged_read_only":
        return Problem(
            422, "packaged_read_only", "a packaged skill or role brief is read-only."
        )
    if exc.code == -32602 and reason in _INVALID_DOCUMENT:
        return Problem(
            422, "invalid_document", "zeta refused the document. nothing was saved."
        )
    if exc.code == -32602:
        return Problem(422, "invalid", "zeta refused this library request.")
    if exc.code == -32009:
        return Problem(
            409, "library_stale", "the skill or role brief changed since it was read."
        )
    if exc.code == -32004:
        return Problem(
            503,
            "library_busy",
            "the library is busy. try again.",
            metadata={"retryable": True},
        )
    if exc.code in (-32005, -32008, -32601):
        return Problem(
            503,
            "library_unsupported",
            "this engine cannot change skills or role briefs.",
            metadata={"retryable": False},
        )
    return _unavailable(False)


def _revision(value) -> str:
    if not isinstance(value, str) or not REVISION.fullmatch(value):
        raise ValueError("invalid library revision")
    return value


class ZetaLibrary:
    """Home-scope reads, CAS writes, and deletes of skills and role briefs."""

    def __init__(self, path):
        self.path = path

    def _controller(self):
        return open_controller(
            self.path,
            LIBRARY_FEATURES,
            unsupported=(
                "library_unsupported",
                "this engine cannot change skills or role briefs.",
            ),
            refusal=refusal,
            not_found_detail="the skill or role brief was not found.",
            no_project=("library_unsupported", "no library project."),
        )

    async def read(self, kind: Kind, name: str, *, scope: str = SCOPE) -> Item | None:
        """The detail read, or None when `scope` defines no such name.
        `effective` is only for finding a packaged definition of a new name."""
        if scope not in (SCOPE, "effective"):
            raise ValueError("library reads use home or effective scope")
        method = METHODS[kind][0]
        async with self._controller() as zeta:
            try:
                reply = await zeta.call(method, name=name, scope=scope)
            except Problem as exc:
                if exc.code == "not_found":
                    return None
                raise
            data = reply["data"]
            source = data["source"]
            if data["name"] != name or source not in ("home", "packaged", "project"):
                raise ValueError("library read names another item")
            if scope == SCOPE and source != SCOPE:
                raise ValueError("home read returned another source")
            if source == "packaged":
                # Read-only, whatever flags it carries: a built-in agent
                # profile has no file, only a display-only revision.
                return Item(
                    revision=str(reply.get("revision", "")),
                    source=source,
                    editable=False,
                    redacted=data.get("redacted") is True,
                    truncated=data.get("truncated") is True,
                    document=None,
                )
            document = data.get("document")
            if document is not None and not isinstance(document, str):
                raise TypeError("invalid library document")
            editable, redacted = data["editable"], data["redacted"]
            truncated = data.get("truncated", False)
            if not all(type(v) is bool for v in (editable, redacted, truncated)):
                raise TypeError("invalid library flags")
            return Item(
                revision=_revision(reply["revision"]),
                source=source,
                editable=editable,
                redacted=redacted,
                truncated=truncated,
                document=document,
            )

    async def write(
        self, kind: Kind, name: str, document: str, *, revision: str | None
    ) -> str:
        """Create (`revision` None) or replace the home document; returns the
        new revision. A reply that names another item, another scope, or a
        redacted store is not a success."""
        params = {
            "name": name,
            "scope": SCOPE,
            "refuse_secrets": True,
            "mutation": {"document": document},
        }
        if revision is not None:
            params["revision"] = revision
        async with self._controller() as zeta:
            reply = await zeta.call(METHODS[kind][1], **params)
            data = reply["data"]
            if data["name"] != name or data["scope"] != SCOPE:
                raise ValueError("library write names another item")
            if data["redacted"] is not False:
                raise ValueError("library write stored a redacted document")
            return _revision(reply["revision"])

    async def delete(self, kind: Kind, name: str, *, revision: str) -> None:
        """Remove the home file that defines `name` at exactly `revision`."""
        async with self._controller() as zeta:
            reply = await zeta.call(
                METHODS[kind][2], name=name, scope=SCOPE, revision=revision
            )
            data = reply["data"]
            if data["name"] != name or data["scope"] != SCOPE:
                raise ValueError("library delete names another item")
