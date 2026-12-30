"""Read-only GitHub queries using the local gh CLI session."""

import json
import os
import re
import selectors
import subprocess
from collections.abc import Iterator, Mapping
from dataclasses import dataclass
from pathlib import Path
from time import monotonic
from urllib.parse import quote, urlencode

from .config import load_env
from .detail_limits import CONVERSATION_ITEMS, UPSTREAM_BYTES, DetailDeadline
from .errors import SafeError

_REPO = re.compile(
    r"[a-z0-9]+(?:-[a-z0-9]+)*/[a-z0-9_.-]{1,100}", re.IGNORECASE | re.ASCII
)
_HEX_SHA = re.compile(r"[0-9a-fA-F]{40}")
_EVENT_ID = re.compile(r"[0-9]+")
_LOGIN = re.compile(r"[a-zA-Z0-9]+(?:-[a-zA-Z0-9]+)*")
_PAGE_CAP = 10
_TIMEOUT = 10


class GitHubError(SafeError):
    """A safe diagnostic; child output and query arguments are never included."""

    def __init__(
        self,
        kind: str,
        message: str,
        *,
        status: int | None = None,
        retry_after: int | None = None,
        reset_at: int | None = None,
    ):
        super().__init__(message if status is None else f"{message} (HTTP {status})")
        self.kind = kind
        self.status = status
        self.retry_after = retry_after  # seconds
        self.reset_at = reset_at  # Unix timestamp


@dataclass(frozen=True)
class PullRequest:
    number: int
    title: str
    updated_at: str
    head_sha: str
    draft: bool
    requested_reviewers: tuple[str, ...]
    requested_teams: tuple[str, ...]
    mergeable: bool | None
    mergeable_state: str


@dataclass(frozen=True)
class WorkflowRun:
    id: int
    name: str
    head_sha: str
    status: str
    conclusion: str | None


@dataclass(frozen=True)
class CompletedRun:
    """One finished Actions run attempt on any branch."""

    id: int
    attempt: int
    name: str
    head_sha: str
    branch: str | None
    event: str
    conclusion: str | None
    pr: int | None  # the first associated PR in this repo; forks list none
    updated_at: str


@dataclass(frozen=True)
class RepositoryEvent:
    id: str
    type: str
    created_at: str
    actor: str


@dataclass(frozen=True)
class EventPoll:
    events: tuple[RepositoryEvent, ...]
    cursor: str | None


def _invalid_response() -> GitHubError:
    return GitHubError("response", "unexpected GitHub response")


def _read_cli(command, env, *, timeout=_TIMEOUT):
    deadline = monotonic() + timeout
    output = bytearray()
    with subprocess.Popen(
        command,
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
        env=env,
    ) as process:
        try:
            with selectors.DefaultSelector() as selector:
                selector.register(process.stdout, selectors.EVENT_READ)
                while True:
                    remaining = deadline - monotonic()
                    if remaining <= 0 or not selector.select(remaining):
                        raise subprocess.TimeoutExpired(command, timeout)
                    chunk = os.read(
                        process.stdout.fileno(),
                        min(65536, UPSTREAM_BYTES + 1 - len(output)),
                    )
                    if not chunk:
                        break
                    output.extend(chunk)
                    if len(output) > UPSTREAM_BYTES:
                        raise GitHubError(
                            "payload_cap", "GitHub response exceeded the byte limit"
                        )
            return process.wait(timeout=max(0, deadline - monotonic())), bytes(output)
        finally:
            if process.poll() is None:
                process.kill()


def _get(
    endpoint: str,
    accept: str | None = None,
    environ: Mapping[str, str] = os.environ,
    *,
    deadline: DetailDeadline | None = None,
) -> tuple[object, dict[bytes, bytes]]:
    env = {
        key: environ[key]
        for key in (
            "PATH",
            "HOME",
            "GH_CONFIG_DIR",
            "GH_HOST",
            "GH_TOKEN",
            "GITHUB_TOKEN",
            "GH_ENTERPRISE_TOKEN",
            "GITHUB_ENTERPRISE_TOKEN",
            "XDG_CONFIG_HOME",
            "XDG_RUNTIME_DIR",
            "DBUS_SESSION_BUS_ADDRESS",
        )
        if key in environ
    }
    env.update(
        GH_NO_UPDATE_NOTIFIER="1",
        GH_PROMPT_DISABLED="1",
        GH_NO_EXTENSION_UPDATE_NOTIFIER="1",
        GH_TELEMETRY="0",
    )
    try:
        command = (
            "gh",
            "api",
            "--method",
            "GET",
            "--include",
            *(("--header", f"Accept: {accept}") if accept else ()),
            "--",
            endpoint,
        )
        timeout = min(_TIMEOUT, deadline.remaining()) if deadline else _TIMEOUT
        returncode, stdout = _read_cli(command, env, timeout=timeout)
        if deadline:
            deadline.remaining()
    except subprocess.TimeoutExpired:
        if deadline:
            deadline.remaining()
        raise GitHubError("timeout", "GitHub query timed out") from None
    except FileNotFoundError:
        raise GitHubError("cli_missing", "GitHub CLI is not installed") from None
    except OSError:
        raise GitHubError("cli", "could not run the GitHub CLI") from None
    if returncode == 4:  # gh exit code for authentication required
        raise GitHubError("auth", "GitHub CLI is not logged in")

    # Only fixed diagnostics and validated numeric metadata leave this function on errors.
    parts = re.split(rb"\r?\n\r?\n", stdout, maxsplit=1)
    lines = parts[0].splitlines()
    match = (
        re.fullmatch(rb"HTTP/\S+ ([1-5][0-9]{2})(?: .*)?", lines[0]) if lines else None
    )
    if not match or len(parts) != 2:
        if returncode:
            raise GitHubError("cli", "GitHub CLI could not complete the query")
        raise _invalid_response()
    status = int(match[1])
    headers = {}
    for line in lines[1:]:
        name, sep, value = line.partition(b":")
        if sep:
            headers[name.lower()] = value.strip()
    body = parts[1]

    if status == 429 or (
        status == 403
        and (
            headers.get(b"x-ratelimit-remaining") == b"0"
            or b"retry-after" in headers
            or b"rate limit" in body.lower()
        )
    ):

        def number(name: bytes) -> int | None:
            value = headers.get(name, b"")
            return int(value) if re.fullmatch(rb"[0-9]{1,12}", value) else None

        raise GitHubError(
            "rate_limit",
            "GitHub rate limit reached",
            status=status,
            retry_after=number(b"retry-after"),
            reset_at=number(b"x-ratelimit-reset"),
        )
    if not 200 <= status < 300 or returncode:
        raise GitHubError("http", "GitHub query failed", status=status)
    try:
        return json.loads(body), headers
    except ValueError, RecursionError:
        raise _invalid_response() from None


def _repository(name: str) -> str:
    if not isinstance(name, str) or not _REPO.fullmatch(name):
        raise GitHubError("repository", "invalid GitHub repository name")
    owner, repo = name.split("/")
    if len(owner) > 39 or repo in {".", ".."}:
        raise GitHubError("repository", "invalid GitHub repository name")
    return name.lower()


def _field[T](record: object, key: str, expected: type[T]) -> T:
    value = record.get(key) if isinstance(record, dict) else None
    if type(value) is not expected:
        raise _invalid_response()
    return value


def _check_repo(record: object, key: str, repo: str) -> None:
    name = _field(record, key, str)
    if not name.isascii() or name.lower() != repo:
        raise _invalid_response()


def _pull_repo(data: object) -> dict:
    return _field(_field(data, "base", dict), "repo", dict)


def _nullable[T](record: dict, key: str, expected: type[T]) -> T | None:
    return (
        None if key in record and record[key] is None else _field(record, key, expected)
    )


def _pages(
    endpoint: str,
    *,
    query: dict[str, str] | None = None,
    items_key: str | None = None,
    environ: Mapping[str, str] = os.environ,
    page_cap: int = _PAGE_CAP,
    deadline: DetailDeadline | None = None,
) -> Iterator[list]:
    for page in range(1, page_cap + 1):
        try:
            params = urlencode(dict(query or {}, per_page=100, page=page))
        except UnicodeEncodeError:
            raise GitHubError("ref", "invalid GitHub branch encoding") from None
        payload, headers = _get(
            f"{endpoint}?{params}", environ=environ, deadline=deadline
        )
        items = _field(payload, items_key, list) if items_key else payload
        if not isinstance(items, list):
            raise _invalid_response()
        yield items
        # Follow the next relation, but rebuild the URL from the known endpoint and query.
        if not re.search(rb';\s*rel="next"', headers.get(b"link", b"")):
            return
    raise GitHubError("page_cap", "GitHub query exceeded the page limit")


def user_events(cursor: str | None = None) -> tuple[list[dict], str | None, str]:
    """Read the authenticated user's retained activity, without a repository query.

    Returns (events newest first, the next cursor, the authenticated login).
    """
    user, _ = _get("user")
    login = _field(user, "login", str)
    if len(login) > 39 or not _LOGIN.fullmatch(login):
        raise _invalid_response()

    # If the old ID aged out, take the remaining window and let the store deduplicate.
    events: dict[str, dict] = {}
    for page in _pages(f"users/{login}/events"):
        for row in page:
            event_id = _field(row, "id", str)
            if not _EVENT_ID.fullmatch(event_id):
                raise _invalid_response()
            if event_id == cursor:
                return list(events.values()), next(iter(events), cursor), login
            events.setdefault(event_id, row)
    return list(events.values()), next(iter(events), cursor), login


class GitHub:
    """Query an allowlisted repo; raises GitHubError on rejection or query failure."""

    def __init__(self, repo_root: Path, *, deadline: DetailDeadline | None = None):
        self._deadline = deadline
        # gh runs with these settings, so callers need not load .env into os.environ.
        self._env = settings = dict(os.environ)
        try:
            load_env(repo_root, environ=settings)
        except OSError, ValueError, RuntimeError:
            raise GitHubError("config", "could not load GitHub configuration") from None
        raw = settings.get("NM_GITHUB_REPOS", "")
        self._allowed = (
            frozenset(_repository(name.strip()) for name in raw.split(","))
            if raw.strip()
            else frozenset()
        )

    def credential_status(self) -> str:
        """Probe the configured gh credential only when configured; return a safe category."""
        if not self._allowed:
            return "not configured"
        try:
            user, _ = _get("user", environ=self._env)
            return "ok" if _field(user, "login", str) else "other"
        except GitHubError as exc:
            if exc.status == 401:
                return "not logged in"
            return {
                "cli_missing": "gh missing",
                "auth": "not logged in",
                "timeout": "timeout",
                "rate_limit": "rate limited",
            }.get(exc.kind, "other")

    @property
    def repos(self) -> list[str]:
        """The allowlisted repos (NM_GITHUB_REPOS), sorted."""
        return sorted(self._allowed)

    def _repo(self, name: str) -> str:
        repo = _repository(name)
        if repo not in self._allowed:
            raise GitHubError("allowlist", "GitHub repository is not allowlisted")
        return repo

    def repo_json(
        self, repo: str, *segments: str, accept: str | None = None, **query: int
    ) -> object:
        """Read one JSON response from an allowlisted repo, with escaped path segments."""
        return self.repo_json_with_headers(repo, *segments, accept=accept, **query)[0]

    def repo_json_with_headers(
        self, repo: str, *segments: str, accept: str | None = None, **query: int | str
    ) -> tuple[object, dict[bytes, bytes]]:
        """Read one allowlisted response and its headers without following pagination."""
        path = self._repo_path(repo, segments)
        return _get(
            path + (f"?{urlencode(query)}" if query else ""),
            accept,
            self._env,
            deadline=self._deadline,
        )

    def _repo_path(self, repo: str, segments: tuple[str, ...]) -> str:
        repo = self._repo(repo)
        if any(
            not part or {".", ".."}.intersection(part.split("/")) for part in segments
        ):
            raise GitHubError("ref", "invalid GitHub path segment")
        return f"repos/{repo}/" + "/".join(quote(part, safe="") for part in segments)

    def repo_items(self, repo: str, *segments: str) -> Iterator[dict]:
        """Read a complete repo collection or raise; consume before publishing any result."""
        count = 0
        for page in _pages(
            self._repo_path(repo, segments),
            environ=self._env,
            page_cap=CONVERSATION_ITEMS // 100,
            deadline=self._deadline or DetailDeadline(),
        ):
            count += len(page)
            if count > CONVERSATION_ITEMS:
                raise GitHubError(
                    "page_cap", "GitHub conversation exceeded the item limit"
                )
            yield from page

    def pull_review_count(self, repo: str, number: int) -> int | None:
        """Use the last page number at one review per page, without following links."""
        repo = self._repo(repo)
        if type(number) is not int or number < 1:
            raise GitHubError("ref", "invalid GitHub pull request number")
        payload, headers = _get(
            f"repos/{repo}/pulls/{number}/reviews?per_page=1",
            environ=self._env,
            deadline=self._deadline,
        )
        if not isinstance(payload, list) or len(payload) > 1:
            raise _invalid_response()
        link = headers.get(b"link", b"")
        if not re.search(rb';\s*rel="next"', link):
            return len(payload)
        last = re.search(rb'[?&]page=([0-9]{1,12})(?=[&>])[^>]*>;\s*rel="last"', link)
        return int(last[1]) if last else None

    def open_pull_requests(self, repo: str) -> list[PullRequest]:
        """Read open PRs and their mergeability (None while GitHub computes it)."""
        repo = self._repo(repo)
        endpoint = f"repos/{repo}/pulls"
        numbers = {}
        for page in _pages(endpoint, query={"state": "open"}, environ=self._env):
            for pr in page:
                _check_repo(_pull_repo(pr), "full_name", repo)
                numbers[_field(pr, "number", int)] = None
        pulls = []
        for number in numbers:
            if number <= 0:
                raise _invalid_response()
            data, _ = _get(f"{endpoint}/{number}", environ=self._env)
            _check_repo(_pull_repo(data), "full_name", repo)
            if _field(data, "state", str) != "open":
                continue
            pulls.append(
                PullRequest(
                    number=number,
                    title=_field(data, "title", str),
                    updated_at=_field(data, "updated_at", str),
                    head_sha=_field(_field(data, "head", dict), "sha", str),
                    draft=_field(data, "draft", bool),
                    requested_reviewers=tuple(
                        _field(user, "login", str)
                        for user in _field(data, "requested_reviewers", list)
                    ),
                    requested_teams=tuple(
                        _field(team, "slug", str)
                        for team in _field(data, "requested_teams", list)
                    ),
                    mergeable=_nullable(data, "mergeable", bool),
                    mergeable_state=_field(data, "mergeable_state", str),
                )
            )
        return pulls

    def workflow_runs(
        self,
        repo: str,
        *,
        head_sha: str | None = None,
        branch: str | None = None,
        event: str | None = None,
        newest_only: bool = False,
    ) -> list[WorkflowRun]:
        """Read Actions run outcomes by exact head SHA or branch, not required-check policy.

        Runs come newest first; `newest_only` reads just the first page (100 runs).
        `event` keeps only runs of that trigger (for example `push`): the branch
        filter matches any head branch of that name, including a fork's.
        """
        repo = self._repo(repo)
        endpoint = f"repos/{repo}/actions/runs"
        if (
            isinstance(head_sha, str)
            and branch is None
            and _HEX_SHA.fullmatch(head_sha)
        ):
            query = {"head_sha": head_sha}
        elif (
            head_sha is None
            and isinstance(branch, str)
            and branch
            and branch.strip() == branch
        ):
            query = {"branch": branch}
        else:
            raise GitHubError("ref", "supply exactly one head SHA or branch")
        if event is not None:
            if not isinstance(event, str) or not re.fullmatch(r"[a-z_]{1,64}", event):
                raise GitHubError("event", "invalid workflow event")
            query["event"] = event
        runs = []
        for page in _pages(
            endpoint, query=query, items_key="workflow_runs", environ=self._env
        ):
            for run in page:
                _check_repo(_field(run, "repository", dict), "full_name", repo)
                runs.append(
                    WorkflowRun(
                        id=_field(run, "id", int),
                        name=_field(run, "name", str),
                        head_sha=_field(run, "head_sha", str),
                        status=_field(run, "status", str),
                        conclusion=_nullable(run, "conclusion", str),
                    )
                )
            if newest_only:
                break
        return runs

    def completed_runs(self, repo: str) -> list[CompletedRun]:
        """The newest 100 completed runs of every branch and trigger, newest first."""
        repo = self._repo(repo)
        payload, _ = _get(
            f"repos/{repo}/actions/runs?"
            + urlencode({"status": "completed", "per_page": 100}),
            environ=self._env,
        )
        runs = []
        for run in _field(payload, "workflow_runs", list):
            _check_repo(_field(run, "repository", dict), "full_name", repo)
            pulls = _field(run, "pull_requests", list)
            first = pulls[0] if pulls else None
            runs.append(
                CompletedRun(
                    id=_field(run, "id", int),
                    attempt=_field(run, "run_attempt", int),
                    name=_field(run, "name", str),
                    head_sha=_field(run, "head_sha", str),
                    branch=_nullable(run, "head_branch", str),
                    event=_field(run, "event", str),
                    conclusion=_nullable(run, "conclusion", str),
                    pr=None if first is None else _field(first, "number", int),
                    updated_at=_field(run, "updated_at", str),
                )
            )
        return runs

    def poll_events(self, repo: str, cursor: str | None = None) -> EventPoll:
        """Read retained events, stopping at the last seen ID. An absent old ID is a gap."""
        repo = self._repo(repo)
        endpoint = f"repos/{repo}/events"
        if cursor is not None and (
            not isinstance(cursor, str) or not _EVENT_ID.fullmatch(cursor)
        ):
            raise GitHubError("cursor", "invalid GitHub event cursor")
        seen: dict[str, RepositoryEvent] = {}
        for page in _pages(endpoint, environ=self._env):
            for row in page:
                _check_repo(_field(row, "repo", dict), "name", repo)
                event_id = _field(row, "id", str)
                if not _EVENT_ID.fullmatch(event_id):
                    raise _invalid_response()
                if event_id == cursor:
                    return _event_poll(seen, cursor)
                if event_id not in seen:
                    seen[event_id] = RepositoryEvent(
                        id=event_id,
                        type=_field(row, "type", str),
                        created_at=_field(row, "created_at", str),
                        actor=_field(_field(row, "actor", dict), "login", str),
                    )
        if cursor is not None:
            raise GitHubError(
                "cursor_expired", "GitHub event cursor is no longer visible"
            )
        return _event_poll(seen, cursor)


def _event_poll(seen: dict[str, RepositoryEvent], cursor: str | None) -> EventPoll:
    events = list(reversed(seen.values()))
    events.sort(key=lambda event: event.created_at)
    return EventPoll(tuple(events), next(iter(seen), cursor))
