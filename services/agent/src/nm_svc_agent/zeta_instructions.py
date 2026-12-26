"""The zeta home-instruction seam for the learned prompt part (NM-265 S6).

`$ZETA_HOME/AGENTS.md` has two parts (`nm_core.agent.compose_overlay`): the
provisioned base and the learned part this workflow owns. To the improvement
state machine the learned part looks like one library item: `read` returns it
with its own revision (the SHA-256 of its bytes), `write` replaces only it,
and `delete` writes it empty. The base is always the live base, byte-exact.

Apply and rollback use a short-lived controller of their own
(`HOME_INSTRUCTION_FEATURES`), so they work with no healthy resident session.
Every write passes `refuse_secrets: true` and the live file revision (CAS);
`home_instruction_delete` is never called: an absent file would make zeta seed
its packaged identity and drop every product rule. Refresh and the activation
check run on the resident owner connection only. Documents never reach a log
or an error.
"""

import logging
import re
from dataclasses import dataclass

from nm_core.agent import (
    HOME_INSTRUCTION_FEATURES,
    OverlayError,
    check_base,
    check_learned,
    compose_overlay,
    split_overlay,
)

from .zeta_client import Problem, Rejected
from .zeta_library import Item, ZetaLibrary, revision_of
from .zeta_view import open_controller
from .zeta_view import unavailable as _unavailable

_LOG = logging.getLogger("nm_core.agent.zeta_instructions")
PROMPT = "prompt"
NAME = "home_instructions"
REVISION = re.compile(r"[0-9a-f]{64}")
UNSUPPORTED = "this engine cannot change the prompt."


def _problem(status, code, detail, *, retryable=None):
    metadata = {} if retryable is None else {"retryable": retryable}
    return Problem(status, code, detail, metadata=metadata)


def refusal(exc: Rejected) -> Problem:
    """The typed problem for a zeta refusal; never zeta's message or detail."""
    data = exc.data if isinstance(exc.data, dict) else {}
    reason = data.get("reason")
    if exc.code == -32602 and exc.safe_code == "secret_detected":
        return _problem(
            422,
            "secret_detected",
            "zeta refused the prompt because it looks like a secret. nothing was saved.",
        )
    if exc.code == -32602 and reason == "resource_not_found":
        return _problem(409, "prompt_unreadable", "the prompt file is missing.")
    if exc.code == -32602 and reason in (
        "contains_redaction_marker",
        "document_too_large",
        "invalid_document",
    ):
        return _problem(
            422, "invalid_document", "zeta refused the prompt. nothing was saved."
        )
    if exc.code in (-32602, -32007):
        return _problem(422, "invalid", "zeta refused this prompt request.")
    if exc.code == -32000:
        return _problem(
            409, "prompt_unreadable", "the prompt file is unsafe; nothing was changed."
        )
    if exc.code == -32009:
        return _problem(409, "library_stale", "the prompt changed since it was read.")
    if exc.code == -32004:
        return _problem(
            503, "library_busy", "the prompt file is busy. try again.", retryable=True
        )
    if exc.code in (-32005, -32008, -32601):
        return _problem(503, "library_unsupported", UNSUPPORTED, retryable=False)
    return _unavailable(False)


@dataclass(frozen=True, slots=True)
class PromptFile:
    """One strict read: the file revision (zeta's CAS value), the base, and
    the learned part with its own revision."""

    file_revision: str
    base: str
    learned: str
    active_revision: str | None

    @property
    def learned_revision(self) -> str:
        return revision_of(self.learned)


def parse(reply) -> PromptFile:
    """A strict `home_instruction_read` result, or a typed refusal: redacted,
    malformed, or a base without its protected rules is never written over."""
    revision = reply["revision"]
    if not isinstance(revision, str) or not REVISION.fullmatch(revision):
        raise ValueError("invalid home instruction revision")
    active = reply.get("active_revision")
    if active is not None and (
        not isinstance(active, str) or not REVISION.fullmatch(active)
    ):
        raise ValueError("invalid active revision")
    document = reply.get("document")
    if reply["redacted"] is not False or not isinstance(document, str):
        raise _problem(
            409, "prompt_unreadable", "zeta gives no exact copy of the prompt file."
        )
    if revision_of(document) != revision:
        raise ValueError("home instruction revision does not match its bytes")
    try:
        base, learned = split_overlay(document)
    except OverlayError:
        raise _problem(
            409,
            "prompt_unreadable",
            "the prompt file has no learned part; run bin/nm up agent.",
        ) from None
    try:
        check_base(base)
        check_learned(learned)
    except OverlayError:
        raise _problem(
            409, "protected_rules", "the prompt file would touch protected rules."
        ) from None
    return PromptFile(revision, base, learned, active)


class ZetaInstructions:
    """The learned part of the home `AGENTS.md`, in the library item shape."""

    def __init__(self, path):
        self.path = path

    def _controller(self):
        return open_controller(
            self.path,
            HOME_INSTRUCTION_FEATURES,
            unsupported=("library_unsupported", UNSUPPORTED),
            refusal=refusal,
            not_found_detail="the prompt file is missing.",
            no_project=("library_unsupported", "no project."),
        )

    async def read_file(self) -> PromptFile:
        async with self._controller() as zeta:
            return parse(await zeta.call("home_instruction_read"))

    async def read(self, kind, name, *, scope="home") -> Item | None:
        """The learned part as a home item, or None when it is empty."""
        _check(kind, name)
        current = await self.read_file()
        if not current.learned:
            return None
        return Item(
            revision=current.learned_revision,
            source="home",
            editable=True,
            redacted=False,
            truncated=False,
            document=current.learned,
        )

    async def write(self, kind, name, learned, *, revision) -> str | None:
        """Replace the learned part whose revision is `revision` (None: it is
        empty); returns the new learned revision, None when it is now empty.

        The base is the live base read on the same connection, and the CAS
        value is that read's file revision, so neither a deploy's new base nor
        a concurrent write is ever reverted."""
        _check(kind, name)
        try:
            check_learned(learned)
        except OverlayError as exc:
            if exc.code == "malformed":
                # Never normalize here: the caller's revision must name the
                # exact bytes written.
                raise _problem(
                    422,
                    "invalid_library_target",
                    "the learned text must end in exactly one newline.",
                ) from None
            raise _problem(
                422, "protected_rules", "the prompt change would touch protected rules."
            ) from None
        async with self._controller() as zeta:
            current = parse(await zeta.call("home_instruction_read"))
            expected = revision_of("") if revision is None else revision
            if current.learned_revision != expected:
                raise _problem(
                    409, "library_stale", "the prompt changed since it was read."
                )
            document = compose_overlay(current.base, learned)
            reply = await zeta.call(
                "home_instruction_write",
                revision=current.file_revision,
                refuse_secrets=True,
                mutation={"document": document},
            )
            if reply["redacted"] is not False or reply["revision"] != revision_of(
                document
            ):
                # Not the bytes sent: only a read can tell what is installed.
                raise ValueError("home instruction write stored other bytes")
        return revision_of(learned) if learned else None

    async def delete(self, kind, name, *, revision) -> None:
        """Empty the learned part; the file itself always stays."""
        await self.write(kind, name, "", revision=revision)


def _check(kind, name):
    if kind != PROMPT or name != NAME:
        raise ValueError("the prompt seam serves only the home instructions")


# Refusals of `home_instruction_refresh` that a later idle pass can clear: a
# running turn or wake, or another writer holding the home instruction lock.
CATALOG_REFRESH_RETRY = frozenset({"home_instruction_refresh_busy", "operation_busy"})


class Targets:
    """The improvement library seam: skills and role briefs through
    `ZetaLibrary`, the learned prompt part through `ZetaInstructions`.

    zeta (ZETA-464) keeps a running session's skill index and agent profiles
    until a refresh, so after a skill or role write the idle resident runs
    `refresh_catalogs`: the next turn sees the skill, and later children the
    role brief. A resume (a zeta restart) rediscovers both by itself."""

    def __init__(self, path):
        self.library = ZetaLibrary(path)
        self.prompt = ZetaInstructions(path)
        self.catalogs_due = False

    def _for(self, kind):
        return self.prompt if kind == PROMPT else self.library

    def _writing(self, kind):
        if kind != PROMPT:
            # Before the call: a write whose reply is lost may still land.
            self.catalogs_due = True
        return self._for(kind)

    async def read(self, kind, name, **kwargs):
        return await self._for(kind).read(kind, name, **kwargs)

    async def write(self, kind, name, document, *, revision):
        return await self._writing(kind).write(kind, name, document, revision=revision)

    async def delete(self, kind, name, *, revision):
        return await self._writing(kind).delete(kind, name, revision=revision)

    async def refresh_catalogs(self, client, session_id) -> None:
        """Load written skills and role briefs into the idle resident on its
        owner `client`. Busy and a lost connection stay due for the next idle
        pass; any other refusal gives up and the change loads at the next zeta
        restart, so a refresh (which cancels zeta's armed idle compaction) is
        never repeated on every idle pass."""
        if not self.catalogs_due:
            return
        self.catalogs_due = False
        try:
            await refresh(client, session_id)
        except Rejected as exc:
            if exc.safe_code in CATALOG_REFRESH_RETRY:
                self.catalogs_due = True
            _LOG.info("catalog refresh pending code=%s", exc.safe_code or exc.code)
        except KeyError, TypeError, ValueError:
            _LOG.info("catalog refresh skipped: invalid engine reply")
        except BaseException:
            self.catalogs_due = True
            raise


# ---- resident owner connection: activation of the written prompt ----


async def owner_read(client) -> PromptFile:
    """The file and the resident's active revision, on the owner connection
    (only there does zeta report `active_revision`)."""
    return parse(await client.call("home_instruction_read"))


async def refresh(client, session_id) -> str:
    """Install the current file as the idle resident's prompt; zeta refuses
    while a turn or wake runs (`home_instruction_refresh_busy`)."""
    reply = await client.call("home_instruction_refresh", session_id=session_id)
    active = reply["active_revision"]
    if not isinstance(active, str) or not REVISION.fullmatch(active):
        raise ValueError("invalid active revision")
    return active
