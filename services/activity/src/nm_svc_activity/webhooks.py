"""The activity webhook listener: its own loopback port, never behind Caddy.

It serves the activity rows of `nm_core.webhooks.PUBLIC_WEBHOOKS`, so the Funnel
mappings that `bin/nm expose` makes and doctor checks always have a target. Paths
without a handler yet answer 401 to everything; `/webhooks/slack` is served by
`slack.ROUTE`, and `/webhooks/google` checks Calendar channel notifications
(`calendar.Channels`).

`/webhooks/github` (NM-304 S10): `X-Hub-Signature-256` is HMAC-SHA256 over the raw
body with the connection's webhook secret (current, or previous for 24 h after a
rotation), from the accounts broker; it is compared in constant time before the
body is decoded. A verified delivery is mapped by `github.map_github` (the same ids
the poll backstop gives), and its receipt (`X-GitHub-Delivery`, kept 7 days) and
its events commit in one transaction: a redelivery of a stored id is a no-op, and a
500 before the commit leaves no receipt, so accounts' redelivery does the work. A
finished CI run also wakes the GitHub poll for the CI edges; a new repo asks
accounts to reconcile hooks. Responses are constant, rejections are counted by
reason, and nothing is logged per request.
"""

import asyncio
import hashlib
import hmac
import json
import logging
import os
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime

from nm_core import accounts
from nm_core.manifest import LOOPBACK
from nm_core.webhook_listener import Headers, Listener, Route, unconfigured
from nm_core.webhooks import ACTIVITY_LISTENER, owned_paths

from . import calendar, github, runner, slack, store
from .model import utc_timestamp

GITHUB_PATH = "/webhooks/github"
GITHUB_MAX_BODY = (
    1024 * 1024
)  # GitHub sends up to 25 MB; larger is 413, the poll catches it
GITHUB_HEADERS = frozenset(
    {"x-hub-signature-256", "x-github-event", "x-github-delivery"}
)
REFRESH_SECONDS = 60.0  # secrets are read again this often
STALE_SECONDS = 10.0  # and at most this often after a signature that did not match
_SIGNATURE = re.compile(r"sha256=[0-9a-f]{64}")
_EVENT = re.compile(r"[a-z_]{1,64}")
_DELIVERY = re.compile(r"[0-9A-Fa-f-]{1,64}")
_CLIENT = "activity"
_LOG = logging.getLogger("nm_core.activity.webhooks")


class GitHubRoute:
    """The GitHub path: its secrets (held in memory only), verify, and handle."""

    def __init__(
        self,
        *,
        fetch: Callable[[], list[bytes]] = lambda: accounts.webhook_secrets(
            _CLIENT, "github"
        ),
        now: Callable[[], datetime] = lambda: datetime.now(UTC),
    ):
        self._fetch = fetch
        self._now = now
        self._secrets: tuple[bytes, ...] | None = None  # None: never read
        self._stale = asyncio.Event()
        self._last_refresh = 0.0
        self._tasks: set[asyncio.Task] = set()
        self.secret = "unavailable"
        self.last_verified_at: str | None = None

    def __repr__(self):
        return "GitHubRoute(<redacted>)"

    def route(self) -> Route:
        return Route(
            GITHUB_PATH,
            GITHUB_MAX_BODY,
            self._verify,
            self._handle,
            check_head=self._check_head,
            single_headers=GITHUB_HEADERS,
        )

    def refresh(self) -> None:
        """Read the secrets from the broker; keep the last ones when it cannot answer."""
        self._last_refresh = time.monotonic()
        try:
            found = tuple(self._fetch())
        except accounts.AccountsError:
            if self._secrets is None:
                self.secret = "unavailable"
            return
        self._secrets = found
        self.secret = "set" if found else "unset"

    async def run(self) -> None:
        """Refresh every REFRESH_SECONDS, and soon after a mismatch (a rotation)."""
        while True:
            await asyncio.to_thread(self.refresh)
            self._stale.clear()
            try:
                await asyncio.wait_for(self._stale.wait(), REFRESH_SECONDS)
            except TimeoutError:
                continue
            wait = self._last_refresh + STALE_SECONDS - time.monotonic()
            if wait > 0:
                await asyncio.sleep(wait)

    def _check_head(self, headers: Headers) -> bool | str:
        if self._secrets is None:
            return "secret_unset"  # 503: accounts not reachable yet
        if not self._secrets:
            return "unauthorized"
        return (
            bool(_SIGNATURE.fullmatch(headers.get("x-hub-signature-256", "")))
            and bool(_EVENT.fullmatch(headers.get("x-github-event", "")))
            and bool(_DELIVERY.fullmatch(headers.get("x-github-delivery", "")))
        ) or "unauthorized"

    def _verify(self, headers: Headers, body: bytes) -> bool | str:
        signature = headers["x-hub-signature-256"].removeprefix("sha256=").encode()
        matched = False
        for secret in self._secrets or ():
            digest = hmac.new(secret, body, hashlib.sha256).hexdigest().encode()
            matched |= hmac.compare_digest(digest, signature)
        if not matched:
            self._stale.set()
        return matched or "unauthorized"

    async def _handle(self, headers: Headers, body: bytes) -> str:
        now = self._now()
        self.last_verified_at = utc_timestamp(now)
        event = headers["x-github-event"]
        if event == "ping":  # sent once when a hook is made: nothing to store
            return "accepted"
        try:
            payload = json.loads(body)
        except ValueError, RecursionError:
            return "bad_request"
        if not isinstance(payload, dict):
            return "bad_request"
        events = github.map_github(event, payload, utc_timestamp(now))
        try:
            new = await asyncio.to_thread(
                store.record_delivery, headers["x-github-delivery"], events
            )
        except Exception:  # noqa: BLE001 - a 500 leaves no receipt; redelivery retries
            _LOG.error("github webhook receipt failed")
            return "db_error"
        if not new:
            return "replayed"
        action = payload.get("action")
        if event == "workflow_run" and action == "completed":
            runner.wake("github")
        elif event == "repository" and action == "created":
            self._spawn(asyncio.to_thread(accounts.reconcile, _CLIENT, "github"))
        return "accepted" if events else "ignored"

    def _spawn(self, work) -> None:
        task = asyncio.ensure_future(work)
        self._tasks.add(task)
        task.add_done_callback(self._done)

    def _done(self, task: asyncio.Task) -> None:
        self._tasks.discard(task)
        if not task.cancelled() and task.exception() is not None:
            _LOG.warning("github webhook: reconcile request failed")


class Ingress:
    """The activity listener: the GitHub, Slack, and Google routes, an unconfigured
    route for each other activity path, and the status `/activity/api/webhooks` shows."""

    def __init__(
        self,
        github_route: GitHubRoute | None = None,
        channels: calendar.Channels | None = None,
    ):
        self.github = github_route or GitHubRoute()
        self.channels = channels or runner.GOOGLE.channels
        self.slack = slack.ROUTE
        routes = {path: unconfigured(path) for path in owned_paths("activity")}
        routes[GITHUB_PATH] = self.github.route()
        routes[slack.PATH] = self.slack.route()
        routes[calendar.PATH] = self.channels.route()
        self.listener = Listener("activity", routes.values())

    def status(self) -> dict:
        """Names, states, counts, and times only."""
        return {
            "listener": self.listener.state,
            "counts": self.listener.counts(),
            "paths": {
                path: self._path_status(path) for path in owned_paths("activity")
            },
        }

    def _path_status(self, path: str) -> dict:
        if path == GITHUB_PATH:
            secret, verified = self.github.secret, self.github.last_verified_at
        elif path == slack.PATH:
            secret, verified = self.slack.secret, self.slack.last_verified_at
        elif path == calendar.PATH:
            secret, verified = self.channels.secret, self.channels.last_verified_at
        else:
            secret, verified = "unset", None
        return {"secret": secret, "last_verified_at": verified}

    async def serve(self) -> asyncio.Server | None:
        """The server on NM_ACTIVITY_WEBHOOK_PORT, or None when it cannot bind."""
        return await self.listener.serve(LOOPBACK, ACTIVITY_LISTENER.port(os.environ))
