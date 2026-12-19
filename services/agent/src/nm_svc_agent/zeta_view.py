"""Short-lived zeta serve controller connections for read/review panels.

Each panel negotiates its own optional features on a fresh controller
connection, leaving the resident session's MAIN_FEATURES unchanged.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime

from nm_core.agent import FEATURES, workspace_path
from nm_core.config import data_dir

from .zeta_client import Client, Problem, Rejected, Unavailable

STATE_PAGES = 10  # 200 rows each


def unavailable(retryable=True):
    return Problem(
        503,
        "engine_unavailable",
        "the agent engine is unavailable.",
        metadata={"retryable": retryable},
    )


def iso_ns(ns):
    if type(ns) is not int or ns < 0:
        return None
    try:
        return datetime.fromtimestamp(ns / 1e9, UTC).isoformat()
    except OverflowError, OSError, ValueError:
        return None


def text(value):
    return value if isinstance(value, str) else None


def bound_utf8(value: str, max_bytes: int) -> tuple[str, bool]:
    """Return `value` bounded to `max_bytes` UTF-8 bytes on a char boundary."""
    encoded = value.encode("utf-8", errors="replace")
    if len(encoded) <= max_bytes:
        return value, False
    return encoded[:max_bytes].decode("utf-8", errors="ignore"), True


class Session:
    """One negotiated controller; maps zeta refusals with the panel's mapper."""

    def __init__(self, client, refusal, *, not_found_detail, no_project):
        self.client = client
        self._refusal = refusal
        self._not_found_detail = not_found_detail
        self._no_project = no_project

    async def call(self, method, missing=False, **params):
        """`missing`: zeta answers an unknown id of this read with a bare
        invalid-params or internal error; say not found."""
        try:
            return await self.client.call(method, **params)
        except Rejected as exc:
            if missing and exc.code in (-32602, -32000):
                raise Problem(404, "not_found", self._not_found_detail) from None
            raise self._refusal(exc) from None
        except Unavailable:
            raise unavailable() from None

    async def project(self):
        """The id of the workspace project (registered by the main thread)."""
        workspace = workspace_path(data_dir())
        roots = {str(workspace), str(workspace.resolve())}
        listing = await self.call("list_projects", limit=1000)
        projects = listing["projects"]
        if not isinstance(projects, list):
            raise TypeError("invalid project listing")
        for project in projects:
            if not isinstance(project, dict):
                raise TypeError("invalid project row")
            project_roots = project.get("roots") or ()
            if not isinstance(project_roots, (list, tuple)):
                raise TypeError("invalid project roots")
            if any(isinstance(r, str) and r in roots for r in project_roots):
                project_id = project["id"]
                if not isinstance(project_id, str) or not project_id:
                    raise TypeError("invalid project id")
                return project_id
        code, detail = self._no_project
        raise Problem(409, code, detail)

    async def state_pages(self, method, *, limit=200, max_pages=STATE_PAGES, **params):
        """Read cursor-paginated `state_*` rows up to `max_pages` pages."""
        rows, cursor = [], None
        for _ in range(max_pages):
            page = await self.call(method, limit=limit, cursor=cursor, **params)
            items = page["items"]
            if not isinstance(items, list):
                raise TypeError("invalid state page")
            rows.extend(items)
            cursor = page.get("next_cursor")
            if cursor is None:
                break
            if not isinstance(cursor, str) or not cursor:
                raise TypeError("invalid state cursor")
        return rows


@asynccontextmanager
async def open_controller(
    path,
    features,
    *,
    unsupported,
    refusal,
    not_found_detail,
    no_project,
):
    """Connect to zeta serve, negotiate `features`, and yield a `Session`."""
    try:
        client = await Client.connect(path)
    except Unavailable:
        raise unavailable() from None
    try:
        try:
            info = await client.call(
                "hello",
                protocol_version="1.2",
                features=(*FEATURES, *features),
            )
            client.check_hello(info, FEATURES)
        except Unavailable, Rejected:
            raise unavailable() from None
        if not set(features) <= set(info["capabilities"]["features"]):
            code, detail = unsupported
            raise Problem(503, code, detail, metadata={"retryable": False})
        try:
            yield Session(
                client,
                refusal,
                not_found_detail=not_found_detail,
                no_project=no_project,
            )
        except KeyError, TypeError, ValueError, AttributeError:
            # A reply that does not match the pinned protocol.
            raise unavailable(False) from None
    finally:
        await client.close()
