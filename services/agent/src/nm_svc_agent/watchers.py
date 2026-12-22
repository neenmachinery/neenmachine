"""Watchers: stored filters (and an optional judge) over the activity stream.

A watcher is a pure filter on activity events plus an optional judge
question. The runner (`watch_runner.py`) evaluates enabled watchers in id
order and records one `watch_hits` row per matched event and watcher. A hit
never texts: the only action is to hand the event to the main thread, where
the agent decides.

Hit outcomes:
- `delivered`: the main thread accepted the event (`main_event_id`).
- `refused_admission`: the main thread refused it (daily admission; `detail`).
- `delivery_failed`: the main thread rejected the event as invalid (its
  kind, key, or payload; `detail`). It is not retried: the same event would
  fail again, and the runner goes on to the next one.
- `judge_unavailable`: the judge failed, timed out, or is out of its daily
  calls; recorded and not delivered.
- `judge_rejected`: the judge answered below the watcher's threshold.
- `gap`: activity ids are missing between two events the runner read
  (deleted or pruned before it read them).
- `suppressed_open`: a failure whose key (a built-in's `OpenKey`) is open:
  a failure of it was delivered and no recovery since; recorded and not
  delivered.
- `recovery_not_needed`: a recovery event whose key is not open; recorded
  and not delivered.

Dedupe: one hit per `(watcher_id, source, external_id)`, beside the activity
stream's own `UNIQUE(source, external_id)`.
"""

import json
import re
import re._constants as sre
import re._parser as sre_parse
from contextlib import closing
from datetime import UTC, datetime, timedelta
from typing import Annotated, Literal

from nm_core.db import connect, transaction
from pydantic import BaseModel, ConfigDict, Field, StringConstraints, ValidationError

from . import improvements

MAX_WATCHERS = 50
MAX_PATTERN = 200
# Each matched field value is cut to this many characters.
MAX_FIELD = 512
MAX_RULES = 8
# Choice points: a repeat whose count can vary (`?`, `*`, `+`, `{0,1}`, ...) and
# each alternative beyond the first. A failing search can retry every
# combination of them, so their number is the exponent.
MAX_CHOICES = 3
# Repeats that can match more than one character. A failing `re.search`
# tries every start and every length of each one, so two of them cost about
# n^3 steps, each as long as the rest of the pattern: 9.3 s for
# `\w*\w*\w?` + 93 `\B` + `x` on 512 `a`s. With one, the slowest pattern
# found took 0.11 s on one MAX_FIELD value (`\w*\w?\w?` + 92 `\B` + `x` on
# 512 `a`s, M4 host, over 22 shape families). So `a.*b.*c` is refused: use one
# pattern per field path.
MAX_WIDE_REPEATS = 1
OUTCOMES = (
    "delivered",
    "refused_admission",
    "delivery_failed",
    "judge_unavailable",
    "judge_rejected",
    "gap",
    "suppressed_open",
    "recovery_not_needed",
)
_HIT_COLUMNS = (
    "id,watcher_id,watcher_version,activity_id,source,external_id,judge_json,"
    + "outcome,detail,main_event_id,created_at"
)

# No foreign key to watchers: a deleted watcher's hits stay as its trace;
# AUTOINCREMENT never gives its id to a new watcher.
_HITS = f"""CREATE TABLE IF NOT EXISTS watch_hits (
        id INTEGER PRIMARY KEY AUTOINCREMENT, watcher_id INTEGER NOT NULL,
        watcher_version INTEGER NOT NULL, activity_id INTEGER NOT NULL,
        source TEXT NOT NULL, external_id TEXT NOT NULL, judge_json TEXT,
        outcome TEXT NOT NULL CHECK (outcome IN ({",".join(f"'{o}'" for o in OUTCOMES)})),
        detail TEXT, main_event_id TEXT, created_at TEXT NOT NULL,
        kind TEXT, title TEXT,
        UNIQUE(watcher_id, source, external_id)
    )"""

_SCHEMA = (
    """CREATE TABLE IF NOT EXISTS watchers (
        id INTEGER PRIMARY KEY AUTOINCREMENT, name TEXT NOT NULL UNIQUE,
        enabled INTEGER NOT NULL DEFAULT 1,
        created_by TEXT NOT NULL CHECK (created_by IN ('agent','operator')),
        version INTEGER NOT NULL DEFAULT 1,
        created_at TEXT NOT NULL, updated_at TEXT NOT NULL,
        filter_json TEXT NOT NULL, judge_json TEXT
    )""",
    # The open keys (`OpenKey`): a failure of the key was delivered and no
    # recovery since.
    """CREATE TABLE IF NOT EXISTS watch_open_keys (
        watcher_id INTEGER NOT NULL, key TEXT NOT NULL, PRIMARY KEY (watcher_id, key)
    )""",
    # One row: the last activity id the runner finished, and the judge's calls
    # on `judge_day` (UTC).
    """CREATE TABLE IF NOT EXISTS watch_cursor (
        singleton INTEGER PRIMARY KEY CHECK (singleton = 1),
        activity_id INTEGER NOT NULL, judge_day TEXT, judge_calls INTEGER NOT NULL DEFAULT 0
    )""",
    _HITS,
)
_HITS_INDEX = (
    "CREATE INDEX IF NOT EXISTS watch_hits_watcher ON watch_hits(watcher_id, id)"
)


class WatcherError(Exception):
    """`code` is one of invalid, limit, name_taken, not_found, conflict."""

    def __init__(self, code, message):
        super().__init__(message)
        self.code = code


_REPEATS = (sre.MAX_REPEAT, sre.MIN_REPEAT, sre.POSSESSIVE_REPEAT)
_REFUSED = (sre.GROUPREF, sre.GROUPREF_EXISTS, sre.ASSERT, sre.ASSERT_NOT)


def _choices(items, inside_repeat=False):
    """(choice points, wide repeats) of a parsed pattern; refuses the shapes
    that backtrack badly at any count."""
    choices = wide = 0
    for op, arg in items:
        if op in _REFUSED:
            raise ValueError(
                "a pattern cannot use backreferences, lookarounds, or conditionals"
            )
        if op in _REPEATS and inside_repeat:
            raise ValueError("a pattern cannot repeat inside a repeat")
        if op == sre.BRANCH and inside_repeat:
            raise ValueError("a pattern cannot repeat an alternation")
        if op in _REPEATS:
            low, high, body = arg
            choices += high > low
            wide += high > 1
            parts = [body]
        elif op == sre.BRANCH:
            choices += len(arg[1]) - 1
            parts = arg[1]
        elif op == sre.SUBPATTERN:
            parts = [arg[-1]]
        elif op == sre.ATOMIC_GROUP:
            parts = [arg]
        else:
            continue
        for part in parts:
            inner = _choices(part, inside_repeat or op in _REPEATS)
            choices += inner[0]
            wide += inner[1]
    return choices, wide


def _pattern(value: str) -> str:
    """Compile `value` with the backtracking guard: Python's `re` has no time
    limit, so refuse the shapes that backtrack badly instead. No
    backreference, lookaround, or conditional; nothing that repeats inside a
    repeat (`(a+)+`, `(a|a)*`); at most MAX_CHOICES choice points, of which at
    most MAX_WIDE_REPEATS are repeats that match more than one character.
    Field values are cut to MAX_FIELD characters."""
    if len(value) > MAX_PATTERN:
        raise ValueError(f"a pattern is at most {MAX_PATTERN} characters")
    try:
        tree = sre_parse.parse(value)
    except re.error as exc:
        raise ValueError(f"invalid pattern: {exc.msg}") from None
    choices, wide = _choices(tree.data)
    if choices > MAX_CHOICES:
        raise ValueError(
            f"a pattern has at most {MAX_CHOICES} optional parts or alternatives"
        )
    if wide > MAX_WIDE_REPEATS:
        raise ValueError(
            f"a pattern has at most {MAX_WIDE_REPEATS} open repeat (`*`, `+`, `{{2,}}`); "
            "use one pattern per field path"
        )
    re.compile(value)
    return value


Pattern = Annotated[str, StringConstraints(min_length=1)]
# `title`, `kind`, `url`, ... or `extra.<key>`.
FieldPath = Annotated[
    str, StringConstraints(pattern=r"^(?:[a-z_]{1,32}|extra\.[A-Za-z0-9_.-]{1,64})$")
]
Rules = Annotated[dict[FieldPath, Pattern], Field(max_length=MAX_RULES)]


class Filter(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    source: Annotated[str, StringConstraints(pattern=r"^[a-z][a-z0-9_-]{0,31}$")]
    kinds: Annotated[
        list[Annotated[str, StringConstraints(min_length=1, max_length=64)]],
        Field(max_length=32),
    ] = []
    match: Rules = {}
    exclude: Rules = {}

    def model_post_init(self, _context):
        for where, rules in (("match", self.match), ("exclude", self.exclude)):
            for field, pattern in rules.items():
                try:
                    _pattern(pattern)
                except ValueError as exc:
                    raise ValueError(f"{where}.{field}: {exc}") from None


class Judge(BaseModel):
    model_config = ConfigDict(extra="forbid", strict=True)

    question: Annotated[str, StringConstraints(min_length=1, max_length=1000)]
    threshold: Annotated[float, Field(ge=0, le=1, allow_inf_nan=False)]


class OpenKey(BaseModel):
    """Dedupe per key, set only on built-in watchers (not part of Spec).

    The key is the event's source, its failure kind (a recovery kind maps to
    the failure kind it ends), and the values of the `key` fields. A
    delivered failure opens its key and a delivered recovery closes it. A
    failure is suppressed only while its key is open; a recovery is
    delivered only when its key is open. So the last delivered event of a
    key always matches its state. There is no time window."""

    model_config = ConfigDict(extra="forbid", strict=True)

    key: Annotated[list[FieldPath], Field(min_length=1, max_length=4)]
    # Recovery kind -> the failure kind it ends.
    recover: dict[
        Annotated[str, StringConstraints(min_length=1, max_length=64)],
        Annotated[str, StringConstraints(min_length=1, max_length=64)],
    ] = {}

    def key_of(self, event) -> tuple[str, bool]:
        """(the event's key, whether it is a recovery)."""
        kind = event.get("kind")
        values = [_field(event, path) for path in self.key]
        failure = self.recover.get(kind, kind)
        key = json.dumps([event.get("source"), failure, *values], ensure_ascii=False)
        return key, kind in self.recover


class Spec(BaseModel):
    """What a writer sets; the store owns id, version, owner, and times."""

    model_config = ConfigDict(extra="forbid", strict=True)

    name: Annotated[str, StringConstraints(pattern=r"^[a-z0-9][a-z0-9-]{0,63}$")]
    filter: Filter
    judge: Judge | None = None


def refusal(exc: ValidationError) -> str:
    """The first error as `path: reason` in lowercase, without pydantic's
    `Value error, ` prefix. A pattern guard error names its rule
    (`match.title: ...`), so its path continues the location's."""
    error = exc.errors()[0]
    where = ".".join(map(str, error["loc"]))
    reason = error["msg"].removeprefix("Value error, ")
    reason = reason[:1].lower() + reason[1:]
    if error["type"] == "value_error":
        return f"{where}.{reason}" if where else reason
    return f"{where}: {reason}" if where else reason


def parse_spec(value) -> Spec:
    try:
        return Spec.model_validate(value)
    except ValidationError as exc:
        raise WatcherError("invalid", refusal(exc)) from None


def _field(event, path):
    if path.startswith("extra."):
        value = (event.get("extra") or {}).get(path[6:])
    else:
        value = event.get(path)
    if value is None:
        return None
    if not isinstance(value, str):
        value = json.dumps(value)
    return value[:MAX_FIELD]


def matches(filter: Filter, event) -> bool:
    """The pure filter: same source, a listed kind (any when none are listed),
    every `match` pattern found in its field, and no `exclude` pattern found.
    A missing field fails a `match` and never triggers an `exclude`."""
    if event.get("source") != filter.source:
        return False
    if filter.kinds and event.get("kind") not in filter.kinds:
        return False
    for path, pattern in filter.match.items():
        value = _field(event, path)
        if value is None or not re.search(pattern, value):
            return False
    for path, pattern in filter.exclude.items():
        value = _field(event, path)
        if value is not None and re.search(pattern, value):
            return False
    return True


def now():
    return datetime.now(UTC).isoformat(timespec="milliseconds")


def initialize():
    with closing(connect("agent")) as db, transaction(db, write=True):
        for statement in _SCHEMA:
            db.execute(statement)
        # The event's kind and title, for the hit history (none on older rows
        # and gaps). Added before a rebuild, which copies columns in order.
        hit_columns = {
            row["name"] for row in db.execute("PRAGMA table_info(watch_hits)")
        }
        for column in ("kind", "title"):
            if column not in hit_columns:
                db.execute(f"ALTER TABLE watch_hits ADD COLUMN {column} TEXT")
        _widen_outcomes(db)
        db.execute(_HITS_INDEX)
        columns = {row["name"] for row in db.execute("PRAGMA table_info(watchers)")}
        if "open_key_json" not in columns:
            db.execute("ALTER TABLE watchers ADD COLUMN open_key_json TEXT")
        _drop_cooldown(db, columns)


def _drop_cooldown(db, columns):
    """Move the state of the time-based cooldown an earlier release wrote
    (`cooldown_json`, `watch_cooldowns`) to the open keys, then drop it: its
    key definition stays without `minutes`, and its open keys stay open."""
    if "cooldown_json" in columns:
        db.execute(
            """UPDATE watchers SET open_key_json=json_remove(cooldown_json,'$.minutes')
            WHERE cooldown_json IS NOT NULL AND open_key_json IS NULL"""
        )
        db.execute("ALTER TABLE watchers DROP COLUMN cooldown_json")
    old = db.execute(
        "SELECT 1 FROM sqlite_master WHERE type='table' AND name='watch_cooldowns'"
    ).fetchone()
    if old is not None:
        db.execute(
            """INSERT OR IGNORE INTO watch_open_keys
            SELECT watcher_id, key FROM watch_cooldowns WHERE open=1"""
        )
        db.execute("DROP TABLE watch_cooldowns")


def _widen_outcomes(db):
    """Rebuild a `watch_hits` table whose CHECK lacks an outcome of OUTCOMES
    (it was created by an older release); rows and ids stay. The earlier
    release's `suppressed_cooldown` hits become `suppressed_open`."""
    sql = db.execute(
        "SELECT sql FROM sqlite_master WHERE type='table' AND name='watch_hits'"
    ).fetchone()[0]
    if all(f"'{outcome}'" in sql for outcome in OUTCOMES):
        return
    db.execute("ALTER TABLE watch_hits RENAME TO watch_hits_old")
    db.execute(_HITS)
    outcome = "CASE outcome WHEN 'suppressed_cooldown' THEN 'suppressed_open' ELSE outcome END"
    db.execute(
        f"INSERT INTO watch_hits ({_HIT_COLUMNS}) "
        + f"SELECT {_HIT_COLUMNS.replace(',outcome,', f',{outcome},')} FROM watch_hits_old"
    )
    db.execute("DROP TABLE watch_hits_old")


def _watcher(row) -> dict:
    return {
        "id": row["id"],
        "name": row["name"],
        "enabled": bool(row["enabled"]),
        "created_by": row["created_by"],
        "version": row["version"],
        "created_at": row["created_at"],
        "updated_at": row["updated_at"],
        "filter": json.loads(row["filter_json"]),
        "judge": json.loads(row["judge_json"]) if row["judge_json"] else None,
        "open_key": json.loads(row["open_key_json"]) if row["open_key_json"] else None,
    }


def _encode(spec: Spec):
    judge = spec.judge.model_dump() if spec.judge else None
    return spec.filter.model_dump_json(), json.dumps(judge) if judge else None


def _get(db, id):
    row = db.execute("SELECT * FROM watchers WHERE id=?", (id,)).fetchone()
    if row is None:
        raise WatcherError("not_found", f"no watcher {id}")
    return row


def _at(db, id, version):
    row = _get(db, id)
    if row["version"] != version:
        raise WatcherError(
            "conflict", f"watcher {id} is at version {row['version']}; read it again"
        )
    return row


def _name_free(db, name, id=None):
    row = db.execute("SELECT id FROM watchers WHERE name=?", (name,)).fetchone()
    if row is not None and row["id"] != id:
        raise WatcherError("name_taken", f"a watcher named {name} exists")


def _open_key(value) -> str:
    return OpenKey.model_validate(value).model_dump_json()


def create(value, *, created_by: Literal["agent", "operator"], open_key=None) -> dict:
    """`open_key` (an OpenKey value) is set only by built-ins."""
    spec = parse_spec(value)
    filter_json, judge_json = _encode(spec)
    open_key_json = None if open_key is None else _open_key(open_key)
    with closing(connect("agent")) as db, transaction(db, write=True):
        if db.execute("SELECT count(*) FROM watchers").fetchone()[0] >= MAX_WATCHERS:
            raise WatcherError("limit", f"at most {MAX_WATCHERS} watchers")
        _name_free(db, spec.name)
        at = now()
        cursor = db.execute(
            """INSERT INTO watchers
            (name,created_by,created_at,updated_at,filter_json,judge_json,open_key_json)
            VALUES (?,?,?,?,?,?,?)""",
            (spec.name, created_by, at, at, filter_json, judge_json, open_key_json),
        )
        return _watcher(_get(db, cursor.lastrowid))


def _set(id, version, columns):
    """Compare-and-set: change `columns` only while the watcher is at `version`."""
    with closing(connect("agent")) as db, transaction(db, write=True):
        row = _at(db, id, version)
        if "name" in columns:
            _name_free(db, columns["name"], id)
        if columns.get("filter_json", row["filter_json"]) != row["filter_json"]:
            # A new filter can drop the recovery kinds: an open key would
            # then never close and hold back every later failure.
            db.execute("DELETE FROM watch_open_keys WHERE watcher_id=?", (id,))
        assignments = ",".join(f"{name}=?" for name in columns)
        db.execute(
            f"UPDATE watchers SET {assignments},version=version+1,updated_at=? WHERE id=?",
            (*columns.values(), now(), id),
        )
        return _watcher(_get(db, id))


def update(id: int, version: int, value, *, open_key=None) -> dict:
    """Replace the name, filter, and judge of watcher `id` at `version`. Its
    open key rule stays unless `open_key` is given (only built-ins set one);
    a changed filter closes its open keys."""
    spec = parse_spec(value)
    filter_json, judge_json = _encode(spec)
    columns = {"name": spec.name, "filter_json": filter_json, "judge_json": judge_json}
    if open_key is not None:
        columns["open_key_json"] = _open_key(open_key)
    return _set(id, version, columns)


def pause(id: int, version: int, paused: bool = True) -> dict:
    return _set(id, version, {"enabled": 0 if paused else 1})


def delete(id: int, version: int) -> None:
    """Delete watcher `id` at `version`; its hits stay."""
    with closing(connect("agent")) as db, transaction(db, write=True):
        _at(db, id, version)
        db.execute("DELETE FROM watchers WHERE id=?", (id,))
        db.execute("DELETE FROM watch_open_keys WHERE watcher_id=?", (id,))


def get(id: int) -> dict:
    with closing(connect("agent")) as db, transaction(db):
        return _watcher(_get(db, id))


def _hit_stats(db) -> dict:
    """Per watcher id: its newest hit time (`last`) and its hits in the last
    24 hours (`recent`)."""
    since = (datetime.now(UTC) - timedelta(days=1)).isoformat(timespec="milliseconds")
    return {
        row["watcher_id"]: row
        for row in db.execute(
            """SELECT watcher_id, max(created_at) AS last,
            sum(created_at >= ?) AS recent FROM watch_hits GROUP BY watcher_id""",
            (since,),
        )
    }


def list_watchers(*, enabled_only=False, stats=False) -> list[dict]:
    """Watchers in id order. With `stats`, each also carries `last_hit_at`
    (its newest hit, or None) and `hits_24h` (its hits in the last 24 hours)."""
    where = "WHERE enabled=1 " if enabled_only else ""
    with closing(connect("agent")) as db, transaction(db):
        rows = db.execute(f"SELECT * FROM watchers {where}ORDER BY id").fetchall()
        counts = _hit_stats(db) if stats else {}
    result = [_watcher(row) for row in rows]
    for watcher in result if stats else ():
        count = counts.get(watcher["id"])
        watcher["last_hit_at"] = count["last"] if count else None
        watcher["hits_24h"] = count["recent"] if count else 0
    return result


def _hit(row) -> dict:
    hit = dict(row)
    hit["judge"] = json.loads(hit.pop("judge_json") or "null")
    hit["messages"] = json.loads(hit["messages"])
    return hit


def hits(watcher_id: int | None = None, *, before: int | None = None, limit=50):
    """Hits newest first, of one watcher or all, below hit id `before`.

    `messages` is the trace's last step: each `message` the agent sent in the
    turn of the hit's main-thread event (`main_thread_messages.event_id`),
    with `acknowledged_at` set once the phone line accepted it."""
    filters, params = [], []
    if watcher_id is not None:
        filters.append("h.watcher_id=?")
        params.append(watcher_id)
    if before is not None:
        filters.append("h.id<?")
        params.append(before)
    where = "WHERE " + " AND ".join(filters) if filters else ""
    with closing(connect("agent")) as db, transaction(db):
        rows = db.execute(
            f"""SELECT h.*, (
                SELECT json_group_array(json_object(
                    'id', m.id, 'created_at', m.created_at,
                    'acknowledged_at', m.acknowledged_at))
                FROM (SELECT * FROM main_thread_messages
                      WHERE event_id=h.main_event_id ORDER BY seq) m
            ) AS messages
            FROM watch_hits h {where} ORDER BY h.id DESC LIMIT ?""",
            (*params, limit),
        ).fetchall()
    return [_hit(row) for row in rows]


# The runner's side of the store.


def cursor() -> int | None:
    """The last activity id the runner finished; None before its first poll."""
    with closing(connect("agent")) as db, transaction(db):
        row = db.execute("SELECT activity_id FROM watch_cursor").fetchone()
    return None if row is None else row["activity_id"]


def _advance(db, activity_id):
    db.execute(
        """INSERT INTO watch_cursor (singleton, activity_id) VALUES (1, ?)
        ON CONFLICT(singleton) DO UPDATE SET activity_id=excluded.activity_id""",
        (activity_id,),
    )


def seen(watcher_id, source, external_id) -> bool:
    with closing(connect("agent")) as db, transaction(db):
        return (
            db.execute(
                "SELECT 1 FROM watch_hits WHERE watcher_id=? AND source=? AND external_id=?",
                (watcher_id, source, external_id),
            ).fetchone()
            is not None
        )


def held(watcher_id, key, recovery) -> tuple[str, str] | None:
    """(outcome, detail) when the open key rule holds this event back; None
    to deliver it."""
    with closing(connect("agent")) as db, transaction(db):
        open = db.execute(
            "SELECT 1 FROM watch_open_keys WHERE watcher_id=? AND key=?",
            (watcher_id, key),
        ).fetchone()
    if recovery and open is None:
        return (
            "recovery_not_needed",
            "no failure of this key was delivered since its last recovery",
        )
    if not recovery and open is not None:
        return (
            "suppressed_open",
            "a failure of this key was delivered and no recovery since",
        )
    return None


def _toggle(db, hit):
    """A delivered failure opens its key; a delivered recovery closes it."""
    key, recovery = hit["open_key"]
    if recovery:
        db.execute(
            "DELETE FROM watch_open_keys WHERE watcher_id=? AND key=?",
            (hit["watcher_id"], key),
        )
    else:
        db.execute(
            "INSERT OR IGNORE INTO watch_open_keys VALUES (?,?)",
            (hit["watcher_id"], key),
        )


def commit(hits, activity_id=None) -> None:
    """Write `hits` and, when given, move the cursor to `activity_id`, in one
    transaction. A hit already recorded for its key stays as it is; a new
    delivered hit with an open key rule opens or closes its key."""
    with closing(connect("agent")) as db, transaction(db, write=True):
        at = now()
        for hit in hits:
            insert = db.execute(
                """INSERT OR IGNORE INTO watch_hits
                (watcher_id,watcher_version,activity_id,source,external_id,judge_json,
                 outcome,detail,main_event_id,created_at,kind,title)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    hit["watcher_id"],
                    hit["watcher_version"],
                    hit["activity_id"],
                    hit["source"],
                    hit["external_id"],
                    json.dumps(hit["judge"]) if hit.get("judge") is not None else None,
                    hit["outcome"],
                    hit.get("detail"),
                    hit.get("main_event_id"),
                    at,
                    hit.get("kind"),
                    hit.get("title"),
                ),
            )
            if insert.rowcount and hit["outcome"] == "delivered":
                if hit.get("open_key"):
                    _toggle(db, hit)
                if (
                    hit["source"] == "schedule"
                    and hit.get("kind") == "improvement-review"
                ):
                    improvements.attach_review_hit(
                        db, hit["main_event_id"], hit["activity_id"], insert.lastrowid
                    )
        if activity_id is not None:
            _advance(db, activity_id)


def take_judge_call(day: str, limit: int) -> bool:
    """Count one judge call on UTC `day`; False when `limit` calls are used."""
    with closing(connect("agent")) as db, transaction(db, write=True):
        row = db.execute("SELECT judge_day, judge_calls FROM watch_cursor").fetchone()
        if row is None:
            return False  # no cursor yet: the runner has not polled
        calls = row["judge_calls"] if row["judge_day"] == day else 0
        if calls >= limit:
            return False
        db.execute(
            "UPDATE watch_cursor SET judge_day=?, judge_calls=?", (day, calls + 1)
        )
        return True
