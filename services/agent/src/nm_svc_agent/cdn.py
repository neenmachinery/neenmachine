"""Cancelable HTTPS downloads from the allowlisted iMessage media CDN.

The intake worker owns the whole transfer, including redirects and cleanup.
Cancellation only sets a flag; nobody closes a socket or response from another
thread. All peer-controlled waits check that flag at least every 50 ms.
"""

from __future__ import annotations

import errno
import io
import json
import selectors
import socket
import ssl
import subprocess
import sys
import time
from collections.abc import Callable
from contextlib import ExitStack, closing, contextmanager
from http.client import HTTPConnection, HTTPException, HTTPResponse
from threading import Event
from typing import Any
from urllib.parse import urljoin, urlsplit

from .documents_client import Cancel, check_cancel, track_cancel

CDN_HOST = "cdn.linqapp.com"
MAX_REDIRECTS = 3
_REDIRECTS = (301, 302, 303, 307, 308)
_CANCEL_INTERVAL = 0.05
_CONNECT_PENDING = (errno.EINPROGRESS, errno.EWOULDBLOCK, errno.EALREADY, errno.EINTR)
# Use the system's resolver (including split DNS on macOS) without giving it
# the ability to strand the intake worker. No URL or service environment enters
# this stdlib-only child. Cap stdout even if DNS returns many records.
_RESOLVE = """
import json, socket, sys
rows = socket.getaddrinfo(sys.argv[1], 443, type=socket.SOCK_STREAM)
print(json.dumps([(af, kind, proto, sa) for af, kind, proto, _, sa in rows[:64]]))
"""


class DownloadFailed(Exception):
    """A fixed, content-free download failure reason."""


def _target(url: str) -> str:
    parts = urlsplit(url)
    if (
        parts.scheme != "https"
        or parts.hostname != CDN_HOST
        or parts.port not in (None, 443)
        or parts.username is not None
        or parts.password is not None
    ):
        raise DownloadFailed("host")
    return (parts.path or "/") + (f"?{parts.query}" if parts.query else "")


class _Transfer:
    def __init__(self, left: Callable[[], float], cancel: Cancel | Event | None):
        self.left = left
        self.cancel = cancel

    def _remaining(self, deadline: float) -> float:
        check_cancel(self.cancel)
        remaining = min(deadline - time.monotonic(), self.left())
        if remaining <= 0:
            raise TimeoutError("CDN operation timed out")
        return remaining

    def _resolve(self):
        check_cancel(self.cancel)
        deadline = time.monotonic() + self.left()
        with subprocess.Popen(
            [sys.executable, "-I", "-S", "-c", _RESOLVE, CDN_HOST],
            stdin=subprocess.DEVNULL,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            env={},
        ) as child:
            try:
                while True:
                    try:
                        raw, _ = child.communicate(
                            timeout=min(_CANCEL_INTERVAL, self._remaining(deadline))
                        )
                        break
                    except subprocess.TimeoutExpired:
                        continue
                self._remaining(deadline)
                if child.returncode != 0:
                    raise OSError("CDN name resolution failed")
                return json.loads(raw)
            finally:
                # No resolver thread or child may outlive this phase, including
                # on timeout. Reap after SIGKILL, never wait for DNS to return.
                if child.returncode is None:
                    child.kill()
                    child.wait()

    def _wait(self, sock, events: int, deadline: float) -> None:
        with selectors.DefaultSelector() as selector:
            selector.register(sock, events)
            while not selector.select(min(_CANCEL_INTERVAL, self._remaining(deadline))):
                pass
        self._remaining(deadline)

    def _connect(self, resources: ExitStack) -> socket.socket:
        for af, kind, proto, address in self._resolve():
            check_cancel(self.cancel)
            deadline = time.monotonic() + self.left()
            # Only numeric addresses reach connect_ex; it must never resolve a
            # hostname in this process. Preserve IPv6 flow info and scope ID.
            ip, port, *scope = address
            ip = socket.inet_ntop(af, socket.inet_pton(af, ip))
            with ExitStack() as attempt:
                sock = attempt.enter_context(socket.socket(af, kind, proto))
                try:
                    sock.setblocking(False)
                    err = sock.connect_ex((ip, port, *scope))
                    if err in _CONNECT_PENDING:
                        self._wait(sock, selectors.EVENT_WRITE, deadline)
                        err = sock.getsockopt(socket.SOL_SOCKET, socket.SO_ERROR)
                    if not err:
                        resources.enter_context(attempt.pop_all())
                        return sock
                except OSError:
                    check_cancel(self.cancel)
        raise OSError("CDN connection failed")

    def tls_io[T](self, sock: ssl.SSLSocket, operation: Callable[[], T]) -> T:
        deadline = time.monotonic() + self.left()
        while True:
            self._remaining(deadline)
            try:
                return operation()
            except ssl.SSLWantReadError:
                self._wait(sock, selectors.EVENT_READ, deadline)
            except ssl.SSLWantWriteError:
                self._wait(sock, selectors.EVENT_WRITE, deadline)

    @contextmanager
    def _open(self, target: str, opener: Callable | None):
        if opener is not None:
            # Injected response adapter used by inbox tests, not the CDN path.
            with (
                closing(opener(target, self.left)) as response,
                track_cancel(self.cancel, response.close),
            ):
                yield response
            return
        with ExitStack() as resources:
            raw = self._connect(resources)
            check_cancel(self.cancel)
            context = ssl.create_default_context()
            sock = resources.enter_context(
                context.wrap_socket(
                    raw, server_hostname=CDN_HOST, do_handshake_on_connect=False
                )
            )
            self.tls_io(sock, sock.do_handshake)
            conn = resources.enter_context(closing(HTTPConnection(CDN_HOST, 443)))
            conn.auto_open = False  # Never let http.client open its own connection.
            conn.sock = _Wire(self, sock)
            conn.request("GET", target, headers={"User-Agent": "neenmachine"})
            response = resources.enter_context(
                closing(HTTPResponse(conn.sock, method="GET"))
            )
            response.begin()
            yield response

    def fetch[T](
        self,
        url: str,
        cap: int,
        opener: Callable | None,
        consume: Callable[[Any, int | None], T],
    ) -> T:
        for _ in range(MAX_REDIRECTS + 1):
            check_cancel(self.cancel)
            try:
                with self._open(_target(url), opener) as response:
                    check_cancel(self.cancel)
                    header = response.getheader if opener is None else response.header
                    if response.status in _REDIRECTS:
                        url = urljoin(url, header("location") or "")
                        continue
                    if response.status != 200:
                        raise DownloadFailed("status")
                    length = (header("content-length") or "").strip()
                    expected = (
                        int(length) if (length.isascii() and length.isdigit()) else None
                    )
                    if expected is not None and expected > cap:
                        raise DownloadFailed("too_large")
                    reader = response.read1 if opener is None else response.read
                    return consume(reader, expected)
            except OSError, HTTPException, ValueError:
                check_cancel(self.cancel)
                raise
        check_cancel(self.cancel)
        raise DownloadFailed("redirects")


class _Wire:
    """Blocking interface for http.client, backed only by bounded TLS waits."""

    def __init__(self, transfer: _Transfer, sock: ssl.SSLSocket):
        self._transfer = transfer
        self._sock = sock

    def sendall(self, data: bytes) -> None:
        remaining = memoryview(data)
        while remaining:
            sent = self._transfer.tls_io(
                self._sock, lambda data=remaining: self._sock.send(data)
            )
            if not sent:
                raise OSError("CDN connection closed during send")
            remaining = remaining[sent:]

    def makefile(self, mode: str):
        # The transfer, not the HTTP parser or its reader, owns the socket.
        return io.BufferedReader(_Reader(self._transfer, self._sock))

    def close(self) -> None:
        pass


class _Reader(io.RawIOBase):
    def __init__(self, transfer: _Transfer, sock: ssl.SSLSocket):
        super().__init__()
        self._transfer = transfer
        self._sock = sock

    def readable(self) -> bool:
        return True

    def readinto(self, buf) -> int:
        return self._transfer.tls_io(self._sock, lambda: self._sock.recv_into(buf))


def fetch[T](
    url: str,
    cap: int,
    opener: Callable | None,
    left: Callable[[], float],
    cancel: Cancel | Event | None,
    consume: Callable[[Callable[[int], bytes], int | None], T],
) -> T:
    """Validate every hop and consume the body before releasing the transfer."""
    return _Transfer(left, cancel).fetch(url, cap, opener, consume)
