"""Guard HTTP mutations behind a loopback gateway and Tailscale Serve."""

import logging
import os

from starlette.datastructures import Headers
from starlette.responses import JSONResponse
from starlette.types import ASGIApp, Receive, Scope, Send

_LOG = logging.getLogger(__name__)
_MUTATIONS = {"POST", "PUT", "PATCH", "DELETE"}
_IDENTITY = (
    "tailscale-user-login",
    "tailscale-user-name",
    "tailscale-user-profile-pic",
)


def _same_origin(headers: Headers) -> bool:
    site = headers.getlist("sec-fetch-site")
    if site and site not in (["same-origin"], ["none"]):
        return False
    origins = headers.getlist("origin")
    if not origins:
        return True  # Non-browser tailnet clients need neither header.
    hosts = headers.getlist("host")
    if len(origins) != 1 or len(hosts) != 1 or not hosts[0]:
        return False
    # Serve terminates TLS, so the app's hop scheme can be HTTP for HTTPS clients.
    return origins[0].lower() in (
        f"https://{hosts[0].lower()}",
        f"http://{hosts[0].lower()}",
    )


class RequestGuard:
    def __init__(self, app: ASGIApp, *, origin_exempt_paths: frozenset[str]) -> None:
        self.app = app
        self.origin_exempt_paths = origin_exempt_paths

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] == "http" and scope["method"] in _MUTATIONS:
            headers = Headers(scope=scope)
            if scope["path"] not in self.origin_exempt_paths and not _same_origin(
                headers
            ):
                await JSONResponse({"detail": "Cross-origin mutation denied"}, 403)(
                    scope, receive, send
                )
                return
            allowed = {
                login.strip() for login in os.getenv("NM_ALLOWED_LOGINS", "").split(",")
            } - {""}
            if allowed:
                if not any(name in headers for name in _IDENTITY):
                    _LOG.info("Mutation allowed without Tailscale user identity")
                else:
                    logins = headers.getlist(_IDENTITY[0])
                    if len(logins) != 1 or logins[0] not in allowed:
                        await JSONResponse(
                            {"detail": "Tailnet login not allowed"}, 403
                        )(scope, receive, send)
                        return
        await self.app(scope, receive, send)
