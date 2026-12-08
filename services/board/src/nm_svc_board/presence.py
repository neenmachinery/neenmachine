"""Single-event-loop owner of ephemeral board sessions and their watch leases."""

from asyncio import Event, TimerHandle
from collections import deque
from dataclasses import asdict, dataclass, field
from secrets import token_urlsafe

from .model import Author, BoardError

GRACE = 45
ENDED = 1024  # recent done presence IDs kept so a repeated done stays idempotent
BACKLOG = 256  # undelivered presence events before a slow watch is closed


def _owner(author):
    return (author.kind, author.login, None if author.login else author.name)


def _expired():
    return BoardError(
        404,
        "presence_expired",
        "presence expired; create a new presence, watch it, and read the board again.",
    )


@dataclass(eq=False)
class Watch:
    wake: Event
    events: deque = field(default_factory=deque)
    title: str | None = None  # latest unsent rename; only the newest title matters
    done: bool = False
    error: BoardError | None = None  # why the server ended this watch; its last frame


@dataclass
class Session:
    board_id: str
    author: Author
    metadata: dict
    deadline: float = 0
    generation: int = 0
    timer: TimerHandle | None = None
    watch: Watch | None = None

    def view(self, identifier):
        return {
            "presence_id": identifier,
            "actor": asdict(self.author),
            "connected": self.watch is not None,
            **self.metadata,
        }


class Presence:
    def __init__(self, clock, schedule):
        self.clock = clock
        self.schedule = schedule
        self.sessions: dict[str, Session] = {}
        self.ended: dict[str, tuple] = {}
        self.generation = 0

    def _publish(self, identifier, session, kind):
        self.generation += 1
        event = {
            "generation": self.generation,
            "kind": kind,
            "presence": session.view(identifier),
        }
        for peer in self.sessions.values():
            watch = peer.watch
            if peer.board_id != session.board_id or watch is None or watch.done:
                continue
            watch.events.append(event)
            if len(watch.events) > BACKLOG:
                # Close a reader that fell behind; its reconnect gets a fresh snapshot.
                watch.events.clear()
                watch.done = True
            watch.wake.set()

    def _remove(self, identifier, session):
        if session.timer is not None:
            session.timer.cancel()
        self._publish(identifier, session, "remove")
        if session.watch is not None:
            session.watch.done = True
        del self.sessions[identifier]
        self.ended[identifier] = (session.board_id, _owner(session.author))
        if len(self.ended) > ENDED:
            del self.ended[next(iter(self.ended))]

    def _expire(self, identifier, generation):
        session = self.sessions.get(identifier)
        if (
            session is None
            or session.generation != generation
            or session.watch is not None
        ):
            return
        remaining = session.deadline - self.clock()
        if remaining <= 0:
            self._remove(identifier, session)
        else:
            session.timer = self.schedule(
                remaining, self._expire, identifier, generation
            )

    def _grace(self, identifier, session):
        session.generation += 1
        session.deadline = self.clock() + GRACE
        session.timer = self.schedule(
            GRACE, self._expire, identifier, session.generation
        )

    def _require(self, board_id, identifier, author):
        session = self.sessions.get(identifier)
        if session is None or (session.board_id, _owner(session.author)) != (
            board_id,
            _owner(author),
        ):
            raise _expired()
        if session.watch is None and self.clock() >= session.deadline:
            self._remove(identifier, session)
            raise _expired()
        return session

    def require(self, board_id, identifier, author):
        self._require(board_id, identifier, author)

    def create(self, board_id, author, metadata):
        identifier = "prs_" + token_urlsafe(24)
        session = Session(board_id, author, metadata)
        self.sessions[identifier] = session
        self._grace(identifier, session)
        self._publish(identifier, session, "upsert")
        return session.view(identifier)

    def update(self, board_id, identifier, author, metadata):
        session = self._require(board_id, identifier, author)
        session.author, session.metadata = author, metadata
        self._publish(identifier, session, "upsert")
        return session.view(identifier)

    def attach(self, board_id, identifier, author, watch):
        session = self._require(board_id, identifier, author)
        if session.watch is not None:
            raise BoardError(
                409,
                "presence_attached",
                "presence already has an attached watch.",
                fields={"retryable": False},
            )
        session.timer.cancel()
        session.timer = None
        session.generation += 1
        session.watch = watch
        self._publish(identifier, session, "upsert")
        watch.events.clear()  # The attach upsert is represented in this watch's snapshot.

    def detach(self, identifier, watch):
        session = self.sessions.get(identifier)
        if session is not None and session.watch is watch:
            session.watch = None
            self._grace(identifier, session)
            self._publish(identifier, session, "upsert")

    def snapshot(self, board_id):
        return [
            session.view(identifier)
            for identifier, session in self.sessions.items()
            if session.board_id == board_id
            and (session.watch is not None or self.clock() < session.deadline)
        ]

    def done(self, board_id, identifier, author):
        try:
            session = self._require(board_id, identifier, author)
        except BoardError:
            if self.ended.get(identifier) != (board_id, _owner(author)):
                raise
        else:
            self._remove(identifier, session)
        return {"presence_id": identifier, "done": True}

    def end_board(self, board_id, error):
        """Drop every session on a board that left; attached watches end with error."""
        for identifier, session in list(self.sessions.items()):
            if session.board_id == board_id:
                if session.watch is not None:
                    session.watch.error = error
                    session.watch.wake.set()
                self._remove(identifier, session)

    def close(self):
        for session in self.sessions.values():
            if session.timer is not None:
                session.timer.cancel()
