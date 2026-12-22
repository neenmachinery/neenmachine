"""Loopback HTTP client for encrypted iMessage document intake (NM-268 R4).

Streams bounded in-memory bytes directly to `POST /documents/api/documents` on
`127.0.0.1` and returns only an opaque receipt (`doc_<32 hex>`, literal
`"processing"`) or a fixed content-free error code. Owns no document
classification rules, vault keys, or disk files.
"""

from __future__ import annotations

import json
import re
import socket
import ssl
import time
from collections.abc import Callable
from contextlib import contextmanager, nullcontext, suppress
from dataclasses import dataclass
from http.client import HTTPConnection, HTTPException
from threading import Event, Lock
from typing import Any, Literal
from urllib.parse import urlencode

from nm_core.manifest import LOOPBACK, discover
from nm_core.web import REPO_ROOT

MAX_BYTES = 25 * 1024 * 1024  # 25 MiB
MAX_RESPONSE_BYTES = 64 * 1024  # 64 KiB cap on intake JSON replies
SEND_CHUNK_BYTES = 64 * 1024  # 64 KiB chunks so cancel/deadline stay responsive
TIMEOUT_SECONDS = 20  # one socket operation
DEADLINE_SECONDS = 120  # one whole loopback intake request

DOCUMENT_MIMES: frozenset[str] = frozenset(
    {
        "image/jpeg",
        "image/png",
        "image/webp",
        "application/pdf",
    }
)

_DOC_ID_RE = re.compile(r"^doc_[0-9a-f]{32}$")
_EXTERNAL_ID_RE = re.compile(r"^[A-Za-z0-9._:/+=-]{1,256}$")
_ROUTE_RE = re.compile(r"^/(?:[A-Za-z0-9._-]+(?:/[A-Za-z0-9._-]+)*)$")


class Canceled(Exception):
    """Operation canceled; active CDN and loopback connections were closed."""


class Cancel:
    """Thread-safe cancellation handle that immediately closes active connections."""

    def __init__(self, event: Event | None = None) -> None:
        self._event = event if event is not None else Event()
        self._lock = Lock()
        self._closers: list[Callable[[], None]] = []

    @property
    def event(self) -> Event:
        """Underlying `threading.Event` for helpers such as transcription."""
        return self._event

    def is_set(self) -> bool:
        return self._event.is_set()

    def set(self) -> None:
        with self._lock:
            self._event.set()
            closers = list(self._closers)
            self._closers.clear()
        for close in closers:
            with suppress(OSError, HTTPException):
                close()

    @contextmanager
    def track(self, close: Callable[[], None]):
        with self._lock:
            aborted = self._event.is_set()
            if not aborted:
                self._closers.append(close)
        if aborted:
            try:
                with suppress(OSError, HTTPException):
                    close()
            finally:
                raise Canceled
        try:
            yield
        finally:
            with self._lock:
                try:
                    self._closers.remove(close)
                except ValueError:
                    pass


def check_cancel(cancel: Cancel | Event | None) -> None:
    if cancel is not None and cancel.is_set():
        raise Canceled


def track_cancel(cancel: Cancel | Event | None, close: Callable[[], None]):
    if isinstance(cancel, Cancel):
        return cancel.track(close)
    check_cancel(cancel)
    return nullcontext()


@dataclass(frozen=True, slots=True)
class DocumentReceipt:
    """Opaque receipt from the local documents service."""

    id: str
    status: Literal["processing"] = "processing"


class DocumentIntakeError(Exception):
    """Documents intake failed. `reason` is a fixed code, never private data."""

    def __init__(self, reason: str, *, status: int | None = None) -> None:
        self.reason = reason
        self.status = status
        super().__init__(f"documents intake failed reason={reason}")


def _set_timeout(conn: Any, timeout: float, sock: Any = None) -> None:
    target = getattr(conn, "sock", None)
    if target is None:
        target = sock
    if target is None:
        return
    fileno = getattr(target, "fileno", None)
    if fileno is not None and fileno() == -1:
        return
    target.settimeout(timeout)


def _shutdown_socket(sock: Any) -> None:
    if sock is None:
        return
    with suppress(OSError):
        if isinstance(sock, ssl.SSLSocket):
            socket.socket.shutdown(sock, socket.SHUT_RDWR)
        else:
            shutdown = getattr(sock, "shutdown", None)
            if shutdown is not None:
                shutdown(socket.SHUT_RDWR)


def _abort_connection(conn: Any, sock: Any = None) -> None:
    conn_sock = getattr(conn, "sock", None) if conn is not None else None
    _shutdown_socket(conn_sock)
    if sock is not None and sock is not conn_sock:
        _shutdown_socket(sock)
    has_real_sock = isinstance(sock, socket.socket) or isinstance(
        conn_sock, socket.socket
    )
    if conn is not None and not has_real_sock:
        with suppress(OSError, HTTPException):
            conn.close()


def _close_connection(conn: Any, sock: Any = None) -> None:
    conn_sock = getattr(conn, "sock", None) if conn is not None else None
    _shutdown_socket(conn_sock)
    if sock is not None and sock is not conn_sock:
        _shutdown_socket(sock)
    if conn is not None:
        with suppress(OSError, HTTPException):
            conn.close()
    if sock is not None:
        with suppress(OSError):
            sock.close()


def _read_response_bytes(
    conn: Any,
    response: Any,
    sock: Any,
    left: Callable[[], float],
    cancel: Cancel | Event | None,
) -> bytes:
    reader = getattr(response, "read1", response.read)
    isclosed = getattr(response, "isclosed", None)
    raw = bytearray()
    while len(raw) <= MAX_RESPONSE_BYTES:
        check_cancel(cancel)
        if isclosed is not None and isclosed():
            break
        _set_timeout(conn, left(), sock)
        piece = reader(MAX_RESPONSE_BYTES + 1 - len(raw))
        if not piece:
            break
        raw.extend(piece)
    check_cancel(cancel)
    return bytes(raw)


def _error_code(raw: bytes) -> str | None:
    if not raw:
        return None
    try:
        parsed = json.loads(raw.decode("utf-8"))
    except UnicodeDecodeError, ValueError:
        return None
    if not isinstance(parsed, dict):
        return None
    code = parsed.get("code")
    return code if isinstance(code, str) else None


def _parse_response(status: int, raw: bytes) -> DocumentReceipt:
    if status == 202:
        try:
            parsed = json.loads(raw.decode("utf-8"))
        except UnicodeDecodeError, ValueError:
            raise DocumentIntakeError("bad_response", status=status) from None
        if not isinstance(parsed, dict):
            raise DocumentIntakeError("bad_response", status=status)
        doc_id = parsed.get("id")
        doc_status = parsed.get("status")
        if (
            not isinstance(doc_id, str)
            or _DOC_ID_RE.fullmatch(doc_id) is None
            or doc_status != "processing"
        ):
            raise DocumentIntakeError("bad_response", status=status)
        return DocumentReceipt(id=doc_id, status="processing")

    code = _error_code(raw)
    if status == 503:
        if code == "setup_required":
            raise DocumentIntakeError("setup_required", status=status)
        if code == "key_unavailable":
            raise DocumentIntakeError("key_unavailable", status=status)
        raise DocumentIntakeError("vault_unavailable", status=status)
    if status in (502, 504):
        raise DocumentIntakeError("vault_unavailable", status=status)
    if status >= 500:
        raise DocumentIntakeError("vault_error", status=status)
    if status == 413:
        raise DocumentIntakeError("file_too_large", status=status)
    if status == 415:
        raise DocumentIntakeError("mime_mismatch", status=status)
    if status == 422 and code == "empty_document":
        raise DocumentIntakeError("empty_document", status=status)
    if 400 <= status < 500:
        raise DocumentIntakeError("vault_rejected", status=status)
    raise DocumentIntakeError("bad_response", status=status)


def _validate_route(route: str) -> str:
    if not isinstance(route, str) or _ROUTE_RE.fullmatch(route) is None:
        raise DocumentIntakeError("vault_unavailable")
    if ".." in route.split("/") or "." in route.split("/"):
        raise DocumentIntakeError("vault_unavailable")
    return route


def _documents_manifest():
    try:
        manifests = discover(REPO_ROOT)
    except Exception:  # noqa: BLE001 - fail closed on manifest discovery errors
        return None
    for manifest in manifests:
        if manifest.name == "documents":
            return manifest
    return None


class DocumentsClient:
    """Loopback-only intake client for the local documents vault service."""

    def __init__(
        self,
        *,
        manifest=None,
        port: int | None = None,
        route: str | None = None,
        connection_factory: Callable[[str, int, float], Any] | None = None,
    ) -> None:
        self._manifest = manifest
        self._port = port
        self._route = route
        self._connection_factory = connection_factory

    def __repr__(self) -> str:
        return "DocumentsClient(loopback)"

    def _resolve_target(self) -> tuple[int, str]:
        if self._port is not None:
            if type(self._port) is not int or not (1 <= self._port <= 65535):
                raise DocumentIntakeError("vault_unavailable")
            route = "/documents" if self._route is None else self._route
            return self._port, _validate_route(route)
        manifest = (
            self._manifest if self._manifest is not None else _documents_manifest()
        )
        if manifest is None:
            raise DocumentIntakeError("vault_unavailable")
        if (
            getattr(manifest, "host", None) != LOOPBACK
            or type(getattr(manifest, "port", None)) is not int
            or not (1 <= manifest.port <= 65535)
        ):
            raise DocumentIntakeError("vault_unavailable")
        return manifest.port, _validate_route(getattr(manifest, "route", ""))

    def _open_connection(self, port: int, timeout: float) -> Any:
        if self._connection_factory is not None:
            return self._connection_factory(LOOPBACK, port, timeout)
        return HTTPConnection(LOOPBACK, port, timeout=timeout)

    def ingest(
        self,
        body: bytes | bytearray | memoryview,
        *,
        mime: str,
        external_id: str,
        source: str = "imessage",
        clock: Callable[[], float] = time.monotonic,
        limit: float | None = None,
        cancel: Cancel | Event | None = None,
    ) -> DocumentReceipt:
        """Stream bounded in-memory bytes directly to `POST /documents/api/documents`.

        Never writes to disk and never exposes response details or request values.
        """
        check_cancel(cancel)
        if source != "imessage":
            raise DocumentIntakeError("vault_rejected")
        if mime not in DOCUMENT_MIMES:
            raise DocumentIntakeError("mime_mismatch")
        if (
            not isinstance(external_id, str)
            or _EXTERNAL_ID_RE.fullmatch(external_id) is None
        ):
            raise DocumentIntakeError("vault_rejected")

        with memoryview(body).cast("B") as view:
            total = len(view)
            if total == 0:
                raise DocumentIntakeError("empty_document")
            if total > MAX_BYTES:
                raise DocumentIntakeError("file_too_large")

            deadline = (
                clock() + DEADLINE_SECONDS
                if limit is None
                else min(clock() + DEADLINE_SECONDS, limit)
            )

            def left() -> float:
                remaining = deadline - clock()
                if remaining <= 0:
                    raise TimeoutError("documents intake deadline")
                return min(TIMEOUT_SECONDS, remaining)

            port, route = self._resolve_target()
            query = urlencode({"source": source, "external_id": external_id})
            target = f"{route}/api/documents?{query}"

            check_cancel(cancel)
            conn: Any = None
            active_sock: Any = None
            sock_lock = Lock()

            def abort_conn() -> None:
                with sock_lock:
                    sock = active_sock
                _abort_connection(conn, sock)

            def close_conn() -> None:
                with sock_lock:
                    sock = active_sock
                _close_connection(conn, sock)

            try:
                conn = self._open_connection(port, left())
                with track_cancel(cancel, abort_conn):
                    check_cancel(cancel)
                    conn.connect()
                    with sock_lock:
                        active_sock = getattr(conn, "sock", None)
                    check_cancel(cancel)
                    _set_timeout(conn, left(), active_sock)
                    conn.putrequest("POST", target)
                    conn.putheader("Content-Type", mime)
                    conn.putheader("Content-Length", str(total))
                    conn.putheader("Connection", "close")
                    conn.endheaders()

                    offset = 0
                    while offset < total:
                        check_cancel(cancel)
                        _set_timeout(conn, left(), active_sock)
                        end = min(offset + SEND_CHUNK_BYTES, total)
                        # Copy one bounded 64 KiB chunk so no sub-memoryview
                        # remains pinned in a traceback if `send` raises.
                        chunk = bytes(view[offset:end])
                        try:
                            conn.send(chunk)
                        except BrokenPipeError, ConnectionResetError:
                            check_cancel(cancel)
                            # Server may have returned an early 503/413/415 before
                            # consuming the full body; read that response if present.
                            break
                        offset = end

                    check_cancel(cancel)
                    _set_timeout(conn, left(), active_sock)
                    response = conn.getresponse()
                    try:
                        check_cancel(cancel)
                        status = response.status
                        raw = _read_response_bytes(
                            conn, response, active_sock, left, cancel
                        )
                        if len(raw) > MAX_RESPONSE_BYTES:
                            raise DocumentIntakeError("bad_response", status=status)
                        return _parse_response(status, raw)
                    finally:
                        close_resp = getattr(response, "close", None)
                        if close_resp is not None:
                            close_resp()
            except Canceled:
                raise
            except DocumentIntakeError:
                raise
            except TimeoutError:
                check_cancel(cancel)
                raise DocumentIntakeError("vault_timeout") from None
            except OSError, HTTPException, ValueError:
                check_cancel(cancel)
                raise DocumentIntakeError("vault_unavailable") from None
            finally:
                close_conn()
