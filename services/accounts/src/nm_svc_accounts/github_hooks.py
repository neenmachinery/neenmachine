"""GitHub webhooks for each GitHub connection (NM-304 S10): created and kept by API.

A reconcile (every 15 min, after an import, and when activity reports a new repo)
makes one org hook on each org where the operator is an owner, and one repo hook on
each other repo where the operator has admin and no org hook covers it. Every hook
points at the public `/webhooks/github` URL and is signed with the connection's one
webhook secret (made and sealed by accounts). A hook is ours exactly when its
config URL is that URL or its id is the one we stored; no other hook is read,
changed, or deleted. Drift (URL, events, content type, TLS check, active, or a
secret set before a rotation) is PATCHed.

GitHub never retries a delivery and keeps them 3 days. While a hook's newest
delivery fails (activity is down or unreachable), each reconcile pings the hook;
once a delivery succeeds again, each reconcile asks GitHub to redeliver every
delivery of the window whose every attempt failed, at most REDELIVERIES times per
delivery, so an outage of any length up to the window loses nothing.

Repos with no healthy hook are what activity's poll backstop reads (`poll` in the
connection metadata): repos with no hook, and repos whose hook is failing. Logs
carry counts and fixed text only; the token and the secret stay inside this process.
"""

from __future__ import annotations

import logging
import os
import re
import threading
from datetime import datetime

from nm_core.webhooks import public_url

from . import github, store
from .github import Api, ApiError

_LOG = logging.getLogger("nm_core.accounts.github_hooks")
PATH = "/webhooks/github"
# The webhook events activity maps (design 2.1); `repository` makes a new repo
# trigger a reconcile.
EVENTS = (
    "create",
    "issue_comment",
    "issues",
    "pull_request",
    "pull_request_review",
    "pull_request_review_comment",
    "push",
    "release",
    "repository",
    "workflow_run",
)
DELIVERY_PAGES = 5
REDELIVERIES = (
    3  # per delivery (GUID): a delivery activity refuses is not asked forever
)
_NAME = re.compile(r"[A-Za-z0-9](?:[A-Za-z0-9-]{0,38})")
_REPO = re.compile(r"[A-Za-z0-9-]{1,39}/[A-Za-z0-9_.-]{1,100}")


def _base(target: str) -> str:
    """The API path of a hook target, "org:<login>" or "repo:<owner>/<name>"."""
    kind, _, name = target.partition(":")
    if kind == "org" and _NAME.fullmatch(name):
        return f"/orgs/{name}"
    if kind == "repo" and _REPO.fullmatch(name) and not name.endswith(("/.", "/..")):
        return f"/repos/{name}"
    raise ValueError("invalid hook target")


def _time(value: object) -> datetime | None:
    try:
        return datetime.fromisoformat(value) if isinstance(value, str) else None
    except ValueError:
        return None


def _config(hook: dict) -> dict:
    return hook["config"] if isinstance(hook.get("config"), dict) else {}


def _drifted(hook: dict, url: str) -> bool:
    config = _config(hook)
    events = hook.get("events") if isinstance(hook.get("events"), list) else []
    return (
        hook.get("active") is not True
        or config.get("url") != url
        or sorted(map(str, events)) != list(EVENTS)
        or config.get("content_type") != "json"
        or str(config.get("insecure_ssl")) != "0"
    )


class _Reconcile:
    """One connection's reconcile: the API, the URL, the secret, the old rows."""

    def __init__(self, api: Api, url: str, secret: str, old: list[dict]):
        self.api = api
        self.url = url
        self.secret = secret
        self.fingerprint = store.fingerprint(secret)
        self.old = {row["target"]: row for row in old}
        self.started = store.now()
        self.rows: list[dict] = []
        self.sso_required: list[str] = []
        self.errors = 0

    def body(self) -> dict:
        config = {
            "url": self.url,
            "content_type": "json",
            "secret": self.secret,
            "insecure_ssl": "0",
        }
        return {"active": True, "events": list(EVENTS), "config": config}

    def ensure(self, target: str) -> bool:
        """Make or repair our hook on `target`, then redeliver its failures.
        True when the target has a hook after this call."""
        base = _base(target)
        old = self.old.get(target)
        stored = old["hook_id"] if old else None
        try:
            hooks, _ = self.api.list_all(f"{base}/hooks?per_page=100")
            ours = [
                hook
                for hook in hooks
                if isinstance(hook, dict)
                and type(hook.get("id")) is int
                and (hook["id"] == stored or _config(hook).get("url") == self.url)
            ]
            ours.sort(key=lambda hook: hook["id"] != stored)  # the stored one first
            if not ours:
                hook, _ = self.api.call(
                    "POST", f"{base}/hooks", {"name": "web"} | self.body()
                )
                if not isinstance(hook, dict) or type(hook.get("id")) is not int:
                    raise ApiError(200)
            else:
                hook = ours[0]
                for extra in ours[1:]:  # ours twice (a lost create reply): keep one
                    self.api.call("DELETE", f"{base}/hooks/{extra['id']}")
                stale = old is None or old["secret_fingerprint"] != self.fingerprint
                if stale or stored != hook["id"] or _drifted(hook, self.url):
                    self.api.call("PATCH", f"{base}/hooks/{hook['id']}", self.body())
            state, last = self.redeliver(base, hook["id"])
        except ApiError as error:
            if error.sso:
                self.sso_required.append(target)
            else:
                self.errors += 1
            if old is not None:  # keep what we know of a hook we could not read
                self.rows.append(old | {"state": "error"})
            return False
        self.rows.append(
            {
                "target": target,
                "hook_id": hook["id"],
                "secret_fingerprint": self.fingerprint,
                "state": state,
                "last_delivery_at": last,
                "reconciled_at": self.started,
            }
        )
        return True

    def redeliver(self, base: str, hook_id: int) -> tuple[str, str | None]:
        """The hook's state and last delivery time. While the newest delivery fails,
        ping the hook (its result shows the next reconcile whether the listener is
        back); else ask again for each listed delivery whose every attempt failed."""
        items, _ = self.api.list_all(
            f"{base}/hooks/{hook_id}/deliveries?per_page=100", pages=DELIVERY_PAGES
        )
        deliveries = [item for item in items if isinstance(item, dict)]
        if not deliveries:
            return "ok", None
        newest = deliveries[0]
        last = (
            newest["delivered_at"]
            if isinstance(newest.get("delivered_at"), str)
            else None
        )
        if not _succeeded(newest):
            try:
                self.api.call("POST", f"{base}/hooks/{hook_id}/pings")
            except ApiError:
                self.errors += 1
            return "failing", last
        attempts: dict[str, list[dict]] = {}
        for item in deliveries:
            if isinstance(item.get("guid"), str):
                attempts.setdefault(item["guid"], []).append(item)
        for tries in attempts.values():  # newest attempt first, the original last
            if any(_succeeded(item) for item in tries):
                continue
            if sum(item.get("redelivery") is True for item in tries) >= REDELIVERIES:
                continue
            if type(tries[-1].get("id")) is not int:
                continue
            try:
                self.api.call(
                    "POST",
                    f"{base}/hooks/{hook_id}/deliveries/{tries[-1]['id']}/attempts",
                )
            except ApiError:
                self.errors += 1
        return "ok", last

    def remove_stale(
        self, kept: set[str], listed: set[str], complete: set[str]
    ) -> None:
        """Delete our hooks on targets no longer wanted (admin lost, or an org hook
        now covers the repo), by the id we stored. A target its listing did not show
        is kept when that listing was cut short (`complete` names the kinds, "org"
        and "repo", listed in full): it may still be wanted."""
        for target, row in self.old.items():
            if target in kept:
                continue
            if target not in listed and target.partition(":")[0] not in complete:
                self.rows.append(row)
                continue
            try:
                self.api.call("DELETE", f"{_base(target)}/hooks/{row['hook_id']}")
            except ApiError as error:
                if error.status != 404:
                    self.errors += 1
                    self.rows.append(row | {"state": "error"})
            except ValueError:
                pass


def _succeeded(delivery: dict) -> bool:
    code = delivery.get("status_code")
    return type(code) is int and 200 <= code < 300


def _owner_orgs(api: Api) -> tuple[list[str], bool]:
    """(orgs where the account is an owner, whether every membership was listed)."""
    memberships, complete = api.list_all(
        "/user/memberships/orgs?state=active&per_page=100"
    )
    orgs = set()
    for item in memberships:
        org = item.get("organization") if isinstance(item, dict) else None
        login = org.get("login") if isinstance(org, dict) else None
        if (
            item.get("role") == "admin"
            and isinstance(login, str)
            and _NAME.fullmatch(login)
        ):
            orgs.add(login)
    return sorted(orgs, key=str.lower), complete


def _repos(api: Api) -> tuple[list[str], list[str], bool]:
    """(repos where the account has admin, every repo it reaches), unarchived,
    most recently pushed first, and whether every repo was listed."""
    repos, complete = api.list_all(
        "/user/repos?affiliation=owner,collaborator,organization_member"
        "&sort=pushed&direction=desc&per_page=100"
    )
    admin, reached = [], []
    for item in repos:
        if not isinstance(item, dict) or item.get("archived") is True:
            continue
        name = item.get("full_name")
        if not isinstance(name, str) or not _REPO.fullmatch(name) or name in reached:
            continue
        reached.append(name)
        permissions = item.get("permissions")
        if isinstance(permissions, dict) and permissions.get("admin") is True:
            admin.append(name)
    return admin, reached, complete


def reconcile(key: bytes, connection: store.Connection) -> dict:
    """Bring one connection's hooks to the wanted set; return and store the summary
    (metadata only: hooked orgs and repos, SSO-blocked orgs, the error count)."""
    old = store.hooks(connection.id)
    summary: dict = {"reconciled_at": store.now()}
    try:
        url = public_url(PATH, os.environ)
    except ValueError:
        # No public origin configured: nothing to point a hook at; polls cover all.
        summary |= {"state": "no_public_url", "orgs": [], "repos": [], "poll": []}
        store.set_webhooks(connection.id, summary)
        return summary
    token = store.open_secret(key, connection, github.KIND)
    run = _Reconcile(Api(token), url, store.webhook_secret(key, connection), old)
    try:
        orgs, orgs_complete = _owner_orgs(run.api)
        repos, reached, repos_complete = _repos(run.api)
    except ApiError as error:
        summary |= {"state": "unauthorized" if error.status == 401 else "error"}
        summary |= {"orgs": [], "repos": [], "poll": []}
        store.set_webhooks(connection.id, summary)
        return summary
    hooked_orgs = [org for org in orgs if run.ensure(f"org:{org}")]
    covered = {org.lower() for org in hooked_orgs}
    hooked_repos = [
        repo
        for repo in repos
        if repo.split("/")[0].lower() not in covered and run.ensure(f"repo:{repo}")
    ]
    run.remove_stale(
        {row["target"] for row in run.rows},
        {f"org:{org}" for org in orgs} | {f"repo:{repo}" for repo in reached},
        {
            kind
            for kind, done in (("org", orgs_complete), ("repo", repos_complete))
            if done
        },
    )
    store.replace_hooks(connection.id, run.rows)
    healthy = {row["target"].lower() for row in run.rows if row["state"] == "ok"}
    summary |= {
        "state": "ok" if not run.errors and not run.sso_required else "partial",
        "orgs": hooked_orgs,
        "repos": hooked_repos,
        # Reached repos no healthy hook covers, newest push first: activity polls
        # these (a failing hook's repos too, until its deliveries succeed again).
        "poll": [
            repo
            for repo in reached
            if f"org:{repo.split('/')[0]}".lower() not in healthy
            and f"repo:{repo}".lower() not in healthy
        ],
        "sso_required": [target.partition(":")[2] for target in run.sso_required],
        "errors": run.errors,
    }
    store.set_webhooks(connection.id, summary)
    _LOG.info(
        "github hooks reconciled: orgs=%d repos=%d sso_required=%d errors=%d",
        len(hooked_orgs),
        len(hooked_repos),
        len(run.sso_required),
        run.errors,
    )
    return summary


def remove(key: bytes, connection: store.Connection) -> None:
    """Delete every hook this connection made (on disconnect); best effort. Run
    under `run_lock`, so no reconcile makes a hook while this deletes them."""
    rows = store.hooks(connection.id)
    if not rows:
        return
    api = Api(store.open_secret(key, connection, github.KIND))
    failed = 0
    for row in rows:
        try:
            api.call("DELETE", f"{_base(row['target'])}/hooks/{row['hook_id']}")
        except ApiError as error:
            failed += error.status != 404
        except ValueError:
            failed += 1
    if failed:
        _LOG.warning("github hooks: %d could not be deleted on disconnect", failed)


run_lock = threading.Lock()


def reconcile_all(key: bytes | None) -> None:
    """Every connected GitHub connection, one reconcile at a time."""
    if key is None:
        return
    with run_lock:
        for connection in store.connected("github"):
            try:
                reconcile(key, connection)
            except Exception as exc:  # noqa: BLE001 - one connection never stops the rest
                _LOG.error("github hooks reconcile failed: %s", type(exc).__name__)


_guard = threading.Lock()
_again = False
_thread: threading.Thread | None = None


def request(vault) -> None:
    """Run `reconcile_all` soon on a background thread. A request while one runs
    makes it run once more after (never a queue)."""
    global _again, _thread
    with _guard:
        _again = True
        if _thread is None:
            _thread = threading.Thread(
                target=_loop, args=(vault,), name="github-hooks", daemon=True
            )
            _thread.start()


def _loop(vault) -> None:
    global _again, _thread
    while True:
        with _guard:
            if not _again:
                _thread = None
                return
            _again = False
        try:
            reconcile_all(vault.key)
        except Exception as exc:  # noqa: BLE001 - the thread must clear its slot
            _LOG.error("github hooks reconcile failed: %s", type(exc).__name__)
