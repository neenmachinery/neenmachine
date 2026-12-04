"""Deploy driver for a tasks release, with or without schema changes to tasks.db.

Run with the deploy checkout's Python from a clean checkout of the target, so
the driver file survives the checkout it makes in --repo. --added names every
object the target's startup adds (repeat it; TYPE:NAME as in sqlite_schema).
--added-columns names the plain nullable columns it appends to one existing
table (repeat per table; TABLE:COL[,COL...]): that table's sql must equal the
old sql once each `, COL TYPE` definition is removed, old rows must be equal
over the old columns, and every added column must be NULL. Added tables must
be empty. Nothing else may appear or change, so a release with neither flag
must leave every object, its sql and its columns exactly as they were:

  python deploy.py --repo <deploy> --target SHA --rollback SHA \
      --snapshots /Volumes/nm-data/backups \
      --added table:saved_views --added index:sqlite_autoindex_saved_views_1 \
      --added index:sqlite_autoindex_saved_views_2 \
      --added-columns docs:deleted_at,trash_batch_id  preflight only
  ... --apply                                         preflight, stop tasks,
      capture, snapshot + verify, checkout target, up, verify schema / rows /
      scheduler lock / schedule, read-only probes; on failure restore the
      snapshot, check out the rollback and bring it up again
  python deploy.py verify-snapshot <snapshot dir>
      read-only: snapshot files still match their manifest; live db vs capture

Origins come from the repo .env at run time (NM_GATEWAY_PORT, NM_PAGES_ORIGIN);
no value from .env is printed. --up/--down/--port/--tasks-origin/--local let a
rehearsal drive a scratch tasks server: --local skips the platform checks that
need launchd, Caddy and the dashboard (bin/nm status and doctor, gateway
routes, revision, dashboard schedule), the origin/main check and the
separate-device snapshot rule.
"""

import argparse
import contextlib
import datetime
import errno
import fcntl
import hashlib
import json
import os
import re
import shlex
import shutil
import socket
import sqlite3
import stat
import subprocess
import sys
import time
import traceback
import urllib.parse
import urllib.request
from dataclasses import dataclass
from pathlib import Path
from urllib.error import HTTPError

from nm_core.config import data_dir, load_env
from nm_core.manifest import discover

# The scheduler (nm_core.runs) rewrites these on every finished run and prunes old
# receipts, so verify checks their schema only, never their rows.
VOLATILE = frozenset({"run_receipts", "schedule_runs"})


def _trash_stamp(kind, table):
    """Trash, restore and purge change only deleted_at and trash_batch_id, with no updated_at
    bump; their change row is stamped after stop and matches the row's trash state."""
    return (
        "coalesce((SELECT max(occurred_at) FROM task_changes"
        f" WHERE entity_type='{kind}' AND entity_id={table}.id AND ("
        f"op='trash' AND occurred_at={table}.deleted_at"
        f" OR op='restore' AND {table}.deleted_at IS NULL"
        f" AND {table}.trash_batch_id IS NULL"
        f" OR op='purge' AND {table}.trash_batch_id IS NULL)), '')"
    )


# A pre-existing row may differ only when this column shows a write after stop.
STAMPED = {
    # a project delete sets only deleted_at
    "projects": "max(coalesce(deleted_at, updated_at), "
    + _trash_stamp("project", "projects")
    + ")",
    # An arc delete nulls arc_id (ON DELETE SET NULL) with no updated_at bump; it
    # writes a ticket update change row instead.
    "tickets": "max(updated_at, coalesce((SELECT max(occurred_at) FROM task_changes"
    " WHERE entity_type='ticket' AND entity_id=tickets.id AND op='update'"
    " AND tickets.arc_id IS NULL), ''), " + _trash_stamp("ticket", "tickets") + ")",
    "docs": f"max(updated_at, {_trash_stamp('doc', 'docs')})",
    "arcs": f"max(updated_at, {_trash_stamp('arc', 'arcs')})",
    "comments": "created_at",
    "events": "occurred_at",
    "task_changes": "occurred_at",
    "saved_views": "updated_at",
    "task_trash_batches": "deleted_at",
}

# = nm_svc_tasks.storage.CHANGE_RETENTION; the scheduled prune deletes task_changes older than it.
CHANGE_RETENTION = datetime.timedelta(days=7)


def _gone(kind, key=":k", ops="'delete', 'purge'"):
    return (
        f"SELECT 1 FROM task_changes WHERE entity_type={kind} AND entity_id={key}"
        f" AND op IN ({ops}) AND occurred_at>=:after"
    )


def _deleted(kind):
    return _gone(f"'{kind}'")


# json_extract of a json_array key the capture keeps
def _part(i):
    return f"json_extract(:k, '$[{i}]')"


# A pre-existing row may be missing only when the live db shows the service deleted it after
# stop: table -> (sql value the capture keeps, query on that value). Other missing rows fail.
GONE = {
    "tickets": ("id", _deleted("ticket")),
    "docs": ("id", _deleted("doc")),
    "arcs": ("id", _deleted("arc")),
    # A ticket purge cascades to its comments without comment change rows.
    "comments": (
        "json_array(id, ticket_id)",
        _gone("'comment'", _part(0)) + " UNION ALL " + _gone("'ticket'", _part(1)),
    ),
    "saved_views": ("id", _deleted("view")),
    # A ticket edit deletes and reinserts these; a ticket delete cascades to them.
    **dict.fromkeys(
        ["ticket_labels", "ticket_links"],
        (
            "ticket_id",
            "SELECT 1 FROM tickets WHERE id=:k AND updated_at>=:after UNION ALL "
            + _deleted("ticket"),
        ),
    ),
    # A project delete or purge drops its events; a ticket purge drops the ticket's.
    "events": (
        "json_array(project_key, ticket_id)",
        f"SELECT 1 FROM projects WHERE key={_part(0)} AND deleted_at>=:after"
        " UNION ALL SELECT 1 FROM task_changes c JOIN projects p ON p.id=c.entity_id"
        f" WHERE c.entity_type='project' AND c.op='purge' AND p.key={_part(0)}"
        " AND c.occurred_at>=:after UNION ALL "
        + _gone("'ticket'", _part(1), "'purge'"),
    ),
    "task_changes": ("occurred_at", "SELECT 1 WHERE :k < :pruned"),
    # Restore and purge drop their batch; a project delete drops its children's batches.
    "task_trash_batches": (
        "json_array(root_type, root_id)",
        _gone(_part(0), _part(1), "'restore', 'purge', 'delete'"),
    ),
}


def now():
    return datetime.datetime.now(datetime.UTC)


def iso(t):
    return t.isoformat(timespec="microseconds").replace("+00:00", "Z")


def note(text):
    print(f"{now():%H:%M:%S.%fZ} {text}", flush=True)


def run(*args, check=True, **kwargs):
    p = subprocess.run(args, check=False, capture_output=True, text=True, **kwargs)
    if check and p.returncode:
        raise RuntimeError(
            f"command failed: {shlex.join(map(str, args))} rc={p.returncode}\n"
            f"{p.stdout[-2000:]}{p.stderr[-2000:]}"
        )
    return p


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def sidecar(path, suffix):
    return path.with_name(path.name + suffix)


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, *args, **kwargs):
        return None


_opener = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def get(origin, path, expected=200):
    try:
        res = _opener.open(origin + path, timeout=8)
    except HTTPError as e:
        res = e
    with res:
        assert res.code == expected, f"GET {path} -> {res.code}"
        return json.load(res)


# --- read-only probes; services/tasks/tests runs these against the real app ---


def probe_tasks(origin, cli, project, ticket):
    """Read the tasks API and the tk cli the way clients do. Returns a note."""
    ch = get(origin, "/tasks/api/changes")
    assert isinstance(ch["next_cursor"], int), ch
    assert isinstance(ch["items"], list) and ch["reset_required"] is False, ch
    tickets = get(origin, "/tasks/api/tickets?limit=5")
    assert isinstance(tickets["items"], list), tickets
    assert isinstance(tickets["has_more"], bool), tickets
    events = get(origin, "/tasks/api/events")["events"]
    assert isinstance(events, list), events
    views = get(origin, "/tasks/api/views")
    assert isinstance(views["items"], list), views

    def tk(*args):
        cmd = [sys.executable, str(cli), "--server", origin, "--json"]
        try:
            return json.loads(run(*cmd, *args).stdout)
        except RuntimeError as e:  # the origin is the tailnet host; never print it
            raise RuntimeError(str(e).replace(origin, "<tailnet origin>")) from None

    todo = tk("ticket", "list", "--project", project, "--status", "todo")
    assert all(i["status"] == "todo" for i in todo["items"]), todo
    shown = tk("ticket", "show", ticket)
    assert shown["key"] == ticket, shown
    tk_views = tk("view", "list")
    assert tk_views["total"] == views["total"], tk_views
    return (
        f"probes PASS on tailnet origin: changes cursor {ch['next_cursor']} "
        f"({len(ch['items'])} items); tickets {len(tickets['items'])} "
        f"(has_more {tickets['has_more']}); events {len(events)}; "
        f"views {views['total']}; tk todo {len(todo['items'])}; "
        f"tk show {ticket} status {shown['status']}"
    )


# --- sqlite capture and verify ---------------------------------------------


@contextlib.contextmanager
def reader(db, live=False):
    has_wal = sidecar(db, "-wal").exists()
    assert live or not sidecar(db, "-journal").exists(), "rollback journal present"
    # A stopped db without a WAL opens read-only only when immutable.
    mode = "?mode=ro" + ("" if live or has_wal else "&immutable=1")
    with contextlib.closing(sqlite3.connect(db.as_uri() + mode, uri=True)) as c:
        c.execute("PRAGMA query_only=ON")
        c.execute("BEGIN")  # one snapshot for every read
        yield c


def capture(db, live=False, base=None):
    """Integrity, schema and per-row hashes. With `base` (an earlier capture), a table the base
    has hashes over the base's columns, so appending columns keeps every old row hash, and
    `extra_not_null` counts rows where an appended column is not NULL."""
    with reader(db, live) as c:
        integrity = [r[0] for r in c.execute("PRAGMA integrity_check")]
        fk = [list(r) for r in c.execute("PRAGMA foreign_key_check")]
        schema = sorted(
            map(list, c.execute("SELECT type,name,tbl_name,sql FROM sqlite_schema")),
            key=lambda r: (r[0], r[1]),
        )
        tables = {}
        names = "SELECT name FROM sqlite_schema WHERE type='table' ORDER BY name"
        for (t,) in c.execute(names).fetchall():
            assert re.fullmatch("[a-z_]+", t), t
            columns = [list(r) for r in c.execute(f'PRAGMA table_xinfo("{t}")')]
            have = [col[1] for col in columns]
            hashed = (
                base["tables"][t]["hashed"]
                if t in (base or {}).get("tables", {})
                else have
            )
            assert set(hashed) <= set(have), f"{t} lost columns"
            projection = ",".join(f'"{n}"' for n in hashed)
            rows = {
                str(r[0]): hashlib.sha256(
                    json.dumps(r[1:], default=repr).encode()
                ).hexdigest()
                for r in c.execute(
                    f'SELECT rowid,{projection} FROM "{t}" ORDER BY rowid'
                )
            }
            whole = hashlib.sha256(json.dumps(list(rows.items())).encode())
            extra = [f'"{n}" IS NOT NULL' for n in have if n not in hashed]
            extra_not_null = (
                c.execute(
                    f'SELECT count(1) FROM "{t}" WHERE {" OR ".join(extra)}'
                ).fetchone()[0]
                if extra
                else 0
            )
            tables[t] = {
                "count": len(rows),
                "hash": whole.hexdigest(),
                "rows": rows,
                "columns": columns,
                "hashed": hashed,
                "extra_not_null": extra_not_null,
            }
            if t in GONE:
                keyed = f'SELECT rowid, {GONE[t][0]} FROM "{t}"'
                tables[t]["keys"] = {str(r): k for r, k in c.execute(keyed)}
    return {"integrity": integrity, "fk": fk, "schema": schema, "tables": tables}


def summary(cap):
    return {
        "integrity": cap["integrity"],
        "fk": cap["fk"],
        "objects": len(cap["schema"]),
        "counts": {t: v["count"] for t, v in cap["tables"].items()},
    }


def _unexplained(c, table, rowid, after):
    """Why a changed pre-existing row is not a write made after `after`."""
    if table in STAMPED:
        sql = f'SELECT {STAMPED[table]} FROM "{table}" WHERE rowid=?'
        return c.execute(sql, (rowid,)).fetchone()[0] < after
    if table in ("ticket_labels", "ticket_links"):
        sql = (
            f'SELECT t.updated_at FROM "{table}" x JOIN tickets t ON t.id=x.ticket_id'
            " WHERE x.rowid=?"
        )
        v = c.execute(sql, (rowid,)).fetchone()
        return not v or v[0] < after
    if table == "sqlite_sequence":
        sql = "SELECT name FROM sqlite_sequence WHERE rowid=?"
        (name,) = c.execute(sql, (rowid,)).fetchone()
        if name == "task_changes" or name in VOLATILE:
            return False
        recent = "SELECT 1 FROM events WHERE occurred_at >= ? LIMIT 1"
        return name != "events" or not c.execute(recent, (after,)).fetchone()
    return True


def _unexplained_delete(c, table, keys, rowid, after, pruned):
    """Why a missing pre-existing row is not a delete the service made after `after`."""
    if table not in GONE:
        return True
    params = {"k": keys[rowid], "after": after, "pruned": pruned}
    return not c.execute(GONE[table][1], params).fetchone()


def _grown(pre, post, table, columns, old_sql, new_sql):
    """`table` only gained `columns`, appended as plain nullable columns that are all NULL."""
    a, b = pre["tables"][table]["columns"], post["tables"][table]["columns"]
    assert b[: len(a)] == a, f"{table}: existing columns changed"
    appended = b[len(a) :]
    got = [col[1] for col in appended]
    assert len(got) == len(columns) and set(got) == columns, f"{table}: added {got}"
    # table_xinfo row: cid, name, type, notnull, dflt_value, pk, hidden
    assert all(col[3:] == [0, None, 0, 0] for col in appended), f"{table}: not plain"
    # ADD COLUMN inserts `, name TYPE` after the last column, before table constraints.
    for col in appended:
        definition = f", {col[1]} {col[2]}"
        assert new_sql.count(definition) == 1, f"{table}: {definition!r} not found once"
        new_sql = new_sql.replace(definition, "")
    assert new_sql == old_sql, f"{table}: sql changed beyond the added columns"
    assert post["tables"][table]["extra_not_null"] == 0, f"{table}: added column set"


def verify(pre, post, since, db, added, added_columns=frozenset()):
    """The target only added `added` and the (table, column) pairs `added_columns`; old rows
    changed only by writes after since. `post` must be captured with base=pre."""
    assert post["integrity"] == ["ok"] and post["fk"] == [], "integrity or fk"
    old = {(r[0], r[1]): r for r in pre["schema"]}
    new = {(r[0], r[1]): r for r in post["schema"]}
    assert new.keys() - old.keys() == added, f"added {sorted(new.keys() - old.keys())}"
    assert old.keys() <= new.keys(), f"removed {sorted(old.keys() - new.keys())}"
    grown = {}
    for table, column in added_columns:
        grown.setdefault(table, set()).add(column)
    for table, columns in grown.items():
        key = ("table", table)
        _grown(pre, post, table, columns, old[key][3], new[key][3])
    same = [k for k in old if not (k[0] == "table" and k[1] in grown)]
    assert all(old[k] == new[k] for k in same), "pre-existing schema sql changed"
    assert all(
        post["tables"][t]["hashed"] == v["hashed"] for t, v in pre["tables"].items()
    ), "post rows not hashed over the pre columns"
    for kind, name in added:
        if kind == "table" and name not in VOLATILE:
            assert post["tables"][name]["count"] == 0, f"added table {name} has rows"
    after = iso(since)
    pruned = iso(now() - CHANGE_RETENTION)
    diffs = {}
    with reader(db, live=True) as c:
        for t, a in pre["tables"].items():
            b = post["tables"][t]
            if t in VOLATILE or a["hash"] == b["hash"]:
                continue
            ra, rb = a["rows"], b["rows"]
            same = ra.keys() & rb.keys()
            changed = (ra.keys() ^ rb.keys()) | {k for k in same if ra[k] != rb[k]}
            bad = [
                k
                for k in sorted(changed, key=int)
                if (
                    _unexplained_delete(c, t, a.get("keys"), k, after, pruned)
                    if k not in rb
                    else _unexplained(c, t, int(k), after)
                )
            ]
            diffs[t] = {"changed": sorted(changed, key=int), "unexplained": bad}
    note(f"row diffs after {after}: {json.dumps(diffs) if diffs else 'none'}")
    assert not any(d["unexplained"] for d in diffs.values()), "unexplained row diff"
    counts = {
        name: post["tables"][name]["count"] for kind, name in added if kind == "table"
    }
    note(f"verify PASS: +{sorted(added)}; {len(old)} old objects same; rows {counts}")
    return diffs


def db_parts(db):
    parts = {}
    for s in ("", "-wal", "-shm"):
        q = sidecar(db, s)
        if q.exists():
            st = q.lstat()
            assert stat.S_ISREG(st.st_mode), q
            parts[s] = [st.st_size, stat.S_IMODE(st.st_mode), digest(q)]
    assert "" in parts and not sidecar(db, "-journal").exists(), parts
    return parts


def fsync(path):
    fd = os.open(path, os.O_RDONLY)
    try:
        os.fsync(fd)
    finally:
        os.close(fd)


def make_snapshot(db, cap, root, name, meta):
    snap = root / name
    snap.mkdir(mode=0o700)
    (snap / "raw").mkdir(mode=0o700)
    raw = snap / "raw" / db.name
    parts = db_parts(db)
    for s in parts:
        shutil.copy2(sidecar(db, s), sidecar(raw, s))
    assert db_parts(raw) == parts == db_parts(db), "raw copy digest"
    uri = db.as_uri() + "?mode=ro" + ("" if "-wal" in parts else "&immutable=1")
    with (
        contextlib.closing(sqlite3.connect(uri, uri=True)) as a,
        contextlib.closing(sqlite3.connect(snap / db.name)) as b,
    ):
        a.backup(b)
    assert capture(snap / db.name) == cap, "backup-API snapshot differs from capture"
    assert capture(raw) == cap and db_parts(raw) == parts, "raw snapshot differs"
    (snap / "capture.json").write_text(json.dumps(cap, sort_keys=True))
    manifest = meta | {
        "db": str(db),
        "raw_parts": parts,
        "backup_api_sha256": digest(snap / db.name),
        "summary": summary(cap),
    }
    (snap / "manifest.json").write_text(json.dumps(manifest, sort_keys=True))
    files = [snap / db.name, snap / "capture.json", snap / "manifest.json"]
    for f in files + [sidecar(raw, s) for s in parts] + [snap / "raw", snap, root]:
        fsync(f)
    note(f"snapshot VERIFIED {snap}: backup and raw {sorted(parts)} equal the capture")
    return snap, parts


def verify_snapshot(snap):
    manifest = json.loads((snap / "manifest.json").read_text())
    cap = json.loads((snap / "capture.json").read_text())
    db = Path(manifest["db"])
    raw = snap / "raw" / db.name
    assert digest(snap / db.name) == manifest["backup_api_sha256"], "backup digest"
    assert db_parts(raw) == manifest["raw_parts"], "raw parts digest"
    assert capture(snap / db.name) == cap == capture(raw), "snapshot vs capture"
    return db, cap


# --- service control ----------------------------------------------------------


@dataclass
class Deploy:
    repo: Path
    target: str
    rollback: str
    snapshots: Path
    db: Path
    port: int
    tasks_origin: str
    gateways: list
    up: list
    down: list
    log_dir: Path
    project: str
    ticket: str
    local: bool
    added: frozenset
    added_columns: frozenset = frozenset()

    def git(self, *args, check=True):
        return run("git", "-C", str(self.repo), *args, check=check)

    def pid(self):
        listen = [f"-iTCP:{self.port}", "-sTCP:LISTEN"]
        pids = run("/usr/sbin/lsof", "-nP", "-t", *listen, check=False).stdout.split()
        assert len(pids) <= 1, f"several listeners on {self.port}: {pids}"
        return int(pids[0]) if pids else None

    def refused(self):
        with socket.socket() as s:
            s.settimeout(0.5)
            return s.connect_ex(("127.0.0.1", self.port)) == errno.ECONNREFUSED

    def healthy(self):
        try:
            url = f"http://127.0.0.1:{self.port}/tasks/healthz"
            with _opener.open(url, timeout=1) as r:
                return r.code == 200
        except OSError:
            return False

    def stop(self):
        pid = self.pid()
        run(*self.down, cwd=self.repo)
        for _ in range(80):
            gone = pid is None
            if pid:
                try:
                    os.kill(pid, 0)
                except ProcessLookupError:
                    gone = True
            if gone and self.refused():
                held = run("/usr/sbin/lsof", "-t", str(self.db), check=False)
                assert held.returncode == 1, f"db still held by {held.stdout.split()}"
                self.lock_held_only_by(None)
                note(
                    f"tasks stopped: pid {pid} gone, port {self.port} refused, db free"
                )
                return
            time.sleep(0.25)
        raise RuntimeError("stop gate: tasks still running")

    def start(self):
        run(*self.up, cwd=self.repo)
        for _ in range(150):
            if self.healthy():
                return now()
            time.sleep(0.2)
        raise RuntimeError("tasks never healthy")

    def ops(self, sha):
        assert self.git("rev-parse", "HEAD").stdout.strip() == sha, f"HEAD != {sha}"
        detached = self.git("symbolic-ref", "-q", "HEAD", check=False).returncode == 1
        assert detached, "checkout not detached"
        assert not self.git("status", "--porcelain").stdout, "dirty checkout"
        if self.local:
            assert self.healthy(), "tasks /healthz"
            note(f"ops PASS {sha} (local: clean detached checkout, tasks healthy)")
            return
        manifests = discover(self.repo)
        lines = set(run("bin/nm", "status", cwd=self.repo).stdout.splitlines())
        want = {f"{m.name}: running; healthz: ok" for m in manifests}
        want.add("caddy: running")
        assert lines == want, f"bin/nm status: {sorted(lines ^ want)}"
        run("bin/nm", "doctor", cwd=self.repo)
        for origin in self.gateways:
            for m in manifests:
                get(origin, m.route.rstrip("/") + "/healthz")
            rev = get(origin, "/api/services")["revision"]
            assert re.fullmatch("[0-9a-f]{7,40}", rev), rev
            assert self.git("rev-parse", rev).stdout.strip() == sha, f"revision {rev}"
        note(
            f"ops PASS {sha}: clean detached; status; doctor; {len(manifests)} routes"
            f" and revision on {len(self.gateways)} origins"
        )

    def lock_held_only_by(self, pid):
        """Only the running tasks listener (or nobody) may hold scheduler.lock."""
        lock = self.db.parent / "scheduler.lock"
        held = run("/usr/sbin/lsof", "-t", str(lock), check=False).stdout.split()
        allowed = {str(pid)} if pid else set()
        assert set(held) <= allowed, f"scheduler.lock held by {held}, allowed {allowed}"

    def scheduler(self):
        pid = self.pid()
        assert pid, "no tasks listener"
        lock = self.db.parent / "scheduler.lock"
        holders = run("/usr/sbin/lsof", "-t", str(lock), check=False).stdout.split()
        assert holders == [str(pid)], f"scheduler.lock holders {holders}, pid {pid}"
        cmd = run("/bin/ps", "-o", "command=", "-p", str(pid)).stdout
        assert "uvicorn" in cmd and "nm_svc_tasks.app:app" in cmd, cmd
        with lock.open("rb") as f:
            try:
                fcntl.flock(f, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                pass
            else:
                fcntl.flock(f, fcntl.LOCK_UN)
                raise AssertionError("scheduler.lock is not held exclusively")
        if not self.local:
            services = get(self.gateways[0], "/api/services")["services"]
            tasks = next(s for s in services if s["name"] == "tasks")
            jobs = [(j["name"], j["cron"]) for j in tasks["schedule"]]
            tasks_manifest = {m.name: m for m in discover(self.repo)}["tasks"]
            assert jobs == [(j.name, j.cron) for j in tasks_manifest.schedule], jobs
        err = self.log_dir / "tasks.err.log"
        tail = (
            err.read_text(errors="replace").splitlines()[-200:] if err.exists() else []
        )
        owner = [line for line in tail if "already has an owner" in line]
        assert not owner, owner
        note(f"scheduler PASS: pid {pid} holds scheduler.lock alone; no second owner")

    def preflight(self):
        self.ops(self.rollback)
        if not self.local:
            remote = self.git("ls-remote", "origin", "refs/heads/main").stdout.split()
            assert remote[0] == self.target, f"origin/main {remote[0]} != target"
            self.git("fetch", "-q", "origin")
        self.git("merge-base", "--is-ancestor", self.rollback, self.target)
        assert self.snapshots.is_dir(), "snapshot dir"
        if not self.local:
            mount = Path("/Volumes/nm-data")
            assert mount.is_mount(), "backup volume not mounted"
            dev = self.snapshots.stat().st_dev
            assert dev == mount.stat().st_dev != self.db.stat().st_dev, (
                "snapshot device"
            )
        free = shutil.disk_usage(self.snapshots).free
        assert free > 10 * self.db.stat().st_size + (1 << 30), f"free {free}"
        cap = capture(self.db, live=True)
        assert cap["integrity"] == ["ok"] and cap["fk"] == [], summary(cap)
        names = {(r[0], r[1]) for r in cap["schema"]}
        assert not names & self.added, "new objects already present"
        for table, column in self.added_columns:
            present = {col[1] for col in cap["tables"][table]["columns"]}
            assert column not in present, f"{table}.{column} already present"
        self.lock_held_only_by(self.pid())
        note(f"preflight PASS: free {free >> 30} GiB; live capture {summary(cap)}")

    def restore(self, snap, parts, cap):
        note(f"RESTORE start -> {self.db}")
        self.stop()  # always: a crash-looping target can sit between restarts
        aside = snap / ("failed-" + now().strftime("%Y%m%dT%H%M%S%fZ"))
        aside.mkdir(mode=0o700)
        for s in ("", "-wal", "-shm", "-journal"):
            if sidecar(self.db, s).exists():
                shutil.move(sidecar(self.db, s), aside / (self.db.name + s))
        for s in parts:
            shutil.copy2(sidecar(snap / "raw" / self.db.name, s), sidecar(self.db, s))
        assert db_parts(self.db) == parts, "restored parts digest"
        assert capture(self.db) == cap, "restored capture differs"
        note(f"RESTORE verified: db equals capture; replaced files moved to {aside}")

    def apply(self):
        snap = parts = cap = None
        try:
            stopped = now()
            note(f"DOWNTIME START {iso(stopped)}")
            self.stop()
            cap = capture(self.db)
            assert cap["integrity"] == ["ok"] and cap["fk"] == [], summary(cap)
            name = f"nm-tasks-{self.target[:12]}-{now():%Y%m%dT%H%M%SZ}"
            meta = {"source_revision": self.rollback, "target_revision": self.target}
            snap, parts = make_snapshot(self.db, cap, self.snapshots, name, meta)
            self.git("checkout", "-q", "--detach", self.target)
            healthy = self.start()
            downtime = (healthy - stopped).total_seconds()
            note(f"DOWNTIME END {iso(healthy)}; {downtime:.1f}s")
            self.ops(self.target)
            post = capture(self.db, live=True, base=cap)
            verify(cap, post, stopped, self.db, self.added, self.added_columns)
            self.scheduler()
            cli = self.repo / "web/public/tasks/cli"
            note(probe_tasks(self.tasks_origin, cli, self.project, self.ticket))
            note(f"APPLY PASS {self.target}; snapshot {snap}")
            return 0
        except BaseException as e:  # noqa: BLE001 - any failure, even ^C, restores
            note(f"FAILURE: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)
        try:
            if snap:
                self.restore(snap, parts, cap)
            if self.git("rev-parse", "HEAD").stdout.strip() != self.rollback:
                self.git("checkout", "-q", "--detach", self.rollback)
            if not self.healthy():
                self.start()
            self.ops(self.rollback)
            note(f"ROLLBACK done {iso(now())}")
        except BaseException as e:  # noqa: BLE001 - report, then exit 1
            note(f"ROLLBACK FAILURE: {type(e).__name__}: {e}")
            traceback.print_exc(file=sys.stdout)
        return 1


def build(args):
    repo = args.repo.resolve()
    env = dict(os.environ)
    load_env(repo, environ=env)
    db = (data_dir(environ=env) / "tasks" / "tasks.db").resolve(strict=True)
    gateways = []
    if not args.local:
        pages = urllib.parse.urlsplit(env["NM_PAGES_ORIGIN"])
        assert pages.scheme == "https" and pages.port == 10000, "NM_PAGES_ORIGIN"
        gateway = int(env.get("NM_GATEWAY_PORT") or 8080)
        gateways = [f"http://127.0.0.1:{gateway}", f"https://{pages.hostname}"]
    return Deploy(
        repo=repo,
        target=args.target,
        rollback=args.rollback,
        snapshots=args.snapshots.resolve(),
        db=db,
        port=args.port or {m.name: m.port for m in discover(repo)}["tasks"],
        tasks_origin=args.tasks_origin or gateways[-1],
        gateways=gateways,
        up=shlex.split(args.up),
        down=shlex.split(args.down),
        log_dir=Path(env.get("NM_LOG_DIR") or "~/.neenmachine/logs").expanduser(),
        project=args.project,
        ticket=args.ticket,
        local=args.local,
        added=frozenset(args.added),
        added_columns=frozenset(
            (table, column)
            for table, columns in args.added_columns
            for column in columns
        ),
    )


def schema_object(value):
    kind, _, name = value.partition(":")
    if kind not in ("table", "index", "view", "trigger") or not name:
        raise argparse.ArgumentTypeError(f"expected TYPE:NAME, got {value!r}")
    return kind, name


def table_columns(value):
    table, _, columns = value.partition(":")
    names = columns.split(",")
    if not table or not all(names):
        raise argparse.ArgumentTypeError(f"expected TABLE:COL[,COL...], got {value!r}")
    return table, names


def main(argv):
    if argv[:1] == ["verify-snapshot"]:
        db, cap = verify_snapshot(Path(argv[1]).resolve())
        live = capture(db, live=True, base=cap)
        assert live["integrity"] == ["ok"] and live["fk"] == []
        differ = sorted(
            t
            for t, v in live["tables"].items()
            if v["hash"] != cap["tables"].get(t, {}).get("hash")
        )
        same = live["schema"] == cap["schema"]
        note(
            f"snapshot matches its manifest; live schema {'==' if same else '!='}"
            f" capture; tables differing from capture: {differ or 'none'}"
        )
        return 0
    p = argparse.ArgumentParser()
    p.add_argument("--repo", type=Path, default=Path.cwd())
    p.add_argument("--target", required=True)
    p.add_argument("--rollback", required=True)
    p.add_argument("--snapshots", type=Path, required=True)
    p.add_argument("--apply", action="store_true")
    p.add_argument("--up", default="bin/nm up")
    p.add_argument("--down", default="bin/nm down tasks")
    p.add_argument("--port", type=int)
    p.add_argument("--tasks-origin")
    p.add_argument("--project", default="NM")
    p.add_argument("--ticket", default="NM-15")
    p.add_argument("--local", action="store_true")
    p.add_argument(
        "--added",
        type=schema_object,
        action="append",
        default=[],
        metavar="TYPE:NAME",
        help="a schema object the target adds (repeat for each)",
    )
    p.add_argument(
        "--added-columns",
        type=table_columns,
        action="append",
        default=[],
        metavar="TABLE:COL[,COL...]",
        help="nullable columns the target appends to one table (repeat per table)",
    )
    args = p.parse_args(argv)
    for sha in (args.target, args.rollback):
        assert re.fullmatch("[0-9a-f]{40}", sha), f"full sha required: {sha}"
    assert args.tasks_origin or not args.local, "--local needs --tasks-origin"
    deploy = build(args)
    deploy.preflight()
    if not args.apply:
        note("preflight only (no --apply): nothing stopped or changed")
        return 0
    return deploy.apply()


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
