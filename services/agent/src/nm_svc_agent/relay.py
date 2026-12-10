"""The agent's own relay participant. Never expose either bearer to the model."""

import asyncio
import json
import os
import re
import stat
import tempfile
import threading
import time
from http.client import HTTPConnection, HTTPException
from pathlib import Path
from urllib.parse import urlencode

from nm_core.config import data_dir
from nm_core.manifest import LOOPBACK

MAX_UPSTREAM = 2**20
SECRET = re.compile(r"[A-Za-z0-9_-]{43}")
NOT_ENROLLED = {
    "error": "not_enrolled",
    "detail": "Run bin/nm agent-relay-enroll <token> on the host.",
}


def relay_file():
    return data_dir() / "agent" / "relay-bearer"


def load_bearer():
    try:
        with os.fdopen(
            os.open(relay_file(), os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK),
            "r",
            encoding="ascii",
        ) as file:
            info = os.fstat(file.fileno())
            if (
                not stat.S_ISREG(info.st_mode)
                or stat.S_IMODE(info.st_mode) != 0o600
                or info.st_uid != os.getuid()
            ):
                return None
            value = file.read(44)
            return value if SECRET.fullmatch(value) else None
    except OSError, UnicodeError:
        return None


class UpstreamTooLarge(ValueError):
    pass


def request(
    manifest,
    method,
    path,
    payload=None,
    bearer=None,
    *,
    inbox=False,
    author=False,
    strict_result=False,
):
    headers = {"X-Neenmachine-Author": "agent"} if author else {}
    if bearer:
        headers["Authorization"] = f"Bearer {bearer}"
    if payload is not None:
        headers["Content-Type"] = "application/json"
    conn = HTTPConnection(LOOPBACK, manifest.port, timeout=3)
    try:
        conn.request(
            method,
            f"{manifest.route}/api{path}",
            json.dumps(payload) if payload is not None else None,
            headers,
        )
        with conn.getresponse() as response:
            if inbox and response.status == 200:
                messages = []
                remaining = MAX_UPSTREAM
                deadline = time.monotonic() + 2
                try:
                    while len(messages) < 10 and time.monotonic() < deadline:
                        line = response.readline(
                            min(131072, remaining + 1) if strict_result else 131072
                        )
                        if strict_result:
                            remaining -= len(line)
                            if remaining < 0:
                                raise UpstreamTooLarge
                        if not line:
                            break
                        if line.startswith(b"data: "):
                            message = json.loads(line[6:])
                            if isinstance(message, dict):
                                messages.append(
                                    {
                                        k: v[:4000]
                                        for k, v in message.items()
                                        if k
                                        in {
                                            "id",
                                            "from",
                                            "to",
                                            "sender",
                                            "kind",
                                            "title",
                                            "body",
                                            "in_reply_to",
                                        }
                                        and isinstance(v, str)
                                    }
                                )
                except TimeoutError:
                    pass
                return 200, {"messages": messages}
            raw = response.read(MAX_UPSTREAM + 1)
            if len(raw) > MAX_UPSTREAM:
                if strict_result:
                    raise UpstreamTooLarge
                return response.status, {}
            try:
                return response.status, json.loads(raw) if raw else {}
            except ValueError:
                if strict_result and 200 <= response.status < 300:
                    raise
                return response.status, {}
    finally:
        conn.close()


def enroll(token, manifest):
    if not SECRET.fullmatch(token):
        raise ValueError("Invalid relay enrollment token.")
    path = relay_file()
    path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    if path.exists() or path.is_symlink():
        raise ValueError("The agent is already enrolled in relay.")
    # Reserve a private file before consuming the one-use token.
    with tempfile.NamedTemporaryFile(mode="w", dir=path.parent, delete=False) as file:
        try:
            try:
                status, outcome = request(
                    manifest, "POST", "/enroll", {"slug": "nm-agent", "token": token}
                )
                bearer = outcome.get("bearer", "")
                if (
                    status != 201
                    or not isinstance(bearer, str)
                    or not SECRET.fullmatch(bearer)
                ):
                    raise ValueError("Relay enrollment was not accepted.")
            except OSError, HTTPException, AttributeError:
                raise ValueError("Relay enrollment failed.") from None
            file.write(bearer)
            file.flush()
            os.fsync(file.fileno())
            os.link(file.name, path)
        finally:
            os.unlink(file.name)


class Relay:
    def __init__(self, manifest):
        self.manifest = manifest
        self.lock = threading.Lock()
        self.join = None

    def token(self):
        machine = load_bearer()
        if machine is None:
            return None
        with self.lock:
            if self.join and self.join[0] == machine:
                status, _ = request(
                    self.manifest, "POST", "/renew", bearer=self.join[1]
                )
                if status == 200:
                    return self.join[1]
            status, value = request(
                self.manifest,
                "POST",
                "/join",
                {
                    "project_id": "agent",
                    "session_id": "00000000000000000000000000000000",
                    "name": "agent",
                },
                machine,
            )
            bearer = value.get("bearer") if isinstance(value, dict) else None
            if (
                status != 201
                or not isinstance(bearer, str)
                or not SECRET.fullmatch(bearer)
            ):
                raise ValueError("Relay join failed.")
            self.join = (machine, bearer)
            return bearer

    async def maintain(self):
        while True:
            try:
                await asyncio.to_thread(self.token)
            except OSError, HTTPException, ValueError:
                pass
            await asyncio.sleep(30)

    def read(self, name, args):
        try:
            bearer = self.token()
            if bearer is None:
                return NOT_ENROLLED
            inbox = name == "relay_inbox"
            status, value = request(
                self.manifest,
                "GET",
                "/stream" if inbox else "/addresses?" + urlencode(args),
                bearer=bearer,
                inbox=inbox,
            )
            if status == 200 and isinstance(value, dict):
                return (
                    value
                    if inbox
                    else {k: value[k] for k in ("items", "next_cursor") if k in value}
                )
        except OSError, HTTPException, ValueError:
            pass
        return {"error": "relay_unavailable"}


if __name__ == "__main__":
    import sys

    from nm_core.manifest import discover

    try:
        enroll(
            sys.stdin.read(44),
            next(m for m in discover(Path.cwd()) if m.name == "relay"),
        )
    except OSError, ValueError, StopIteration:
        raise SystemExit(1) from None
