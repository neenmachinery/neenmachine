"""Image generation for the hosted agent: a stdio MCP server with one tool.

zeta launches it as `python -m nm_svc_agent.imagegen --out-dir <abs dir>`.
`generate_image` asks the OpenAI Images API for one PNG, saves it under the
out dir (0700 dir, 0600 file, atomic rename), and returns the saved path so
the agent can attach it with `message(attachments=[path])`.

Transport: newline-delimited JSON-RPC 2.0 on stdin/stdout. stdout carries only
protocol messages; nothing here prints a prompt, the key, or a response body.
Calls run one at a time. Standard library only, no limits of our own: the
provider's are the only ones.
"""

from __future__ import annotations

import argparse
import base64
import binascii
import json
import os
import secrets
import sys
from collections.abc import Callable
from datetime import UTC, datetime
from http.client import HTTPException
from pathlib import Path
from typing import BinaryIO
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen

# Handshake-based MCP revisions this server speaks, newest first.
PROTOCOL_VERSIONS = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")
SERVER_INFO = {"name": "nm-imagegen", "version": "1"}
DEFAULT_MODEL = "gpt-image-2.6-sunburst"
API_URL = "https://api.openai.com/v1/images/generations"
TIMEOUT_SECONDS = 240  # zeta's MCP tool call deadline is 300 s
# The largest attachment `message` accepts (media.MAX_BYTES); a local copy so
# this process stays standard-library only.
MAX_BYTES = 25 * 1024 * 1024
# base64 of MAX_BYTES plus room for the rest of the JSON body.
MAX_BODY = MAX_BYTES * 4 // 3 + 64 * 1024
MAX_PROMPT = 32000
PNG_SIGNATURE = b"\x89PNG\r\n\x1a\n"
# Values the Images API documents for the GPT image models (omitted: API default).
SIZES = ("auto", "1024x1024", "1536x1024", "1024x1536")
QUALITIES = ("auto", "low", "medium", "high", "xhigh", "max")

TOOL = {
    "name": "generate_image",
    "description": (
        "Create one PNG image from a text prompt with OpenAI image generation. "
        "Returns the saved file path; attach it with "
        'message(attachments=[{"path": <path>}]). Takes up to a few minutes.'
    ),
    "inputSchema": {
        "type": "object",
        "properties": {
            "prompt": {
                "type": "string",
                "minLength": 1,
                "maxLength": MAX_PROMPT,
                "description": "What the image shows.",
            },
            "size": {
                "type": "string",
                "enum": list(SIZES),
                "description": "Width x height; omit for the API default (auto).",
            },
            "quality": {
                "type": "string",
                "enum": list(QUALITIES),
                "description": "Rendering quality; omit for the API default (auto).",
            },
        },
        "required": ["prompt"],
        "additionalProperties": False,
    },
}

PARSE_ERROR = -32700
INVALID_REQUEST = -32600
METHOD_NOT_FOUND = -32601
INVALID_PARAMS = -32602
INTERNAL_ERROR = -32603


class InvalidParams(ValueError):
    pass


class ToolFailed(Exception):
    """A tool execution error: reported as a result with `isError: true`."""


def serve(stdin: BinaryIO, stdout: BinaryIO, *, out_dir: Path, model: str) -> None:
    """Answer each JSON-RPC line on stdin until EOF."""

    def send(message: dict) -> None:
        stdout.write(json.dumps(message, separators=(",", ":")).encode() + b"\n")
        stdout.flush()

    for raw in stdin:
        if not raw.strip():
            continue
        reply = handle_line(raw, out_dir=out_dir, model=model)
        if reply is not None:
            send(reply)


def handle_line(raw: bytes, *, out_dir: Path, model: str) -> dict | None:
    try:
        message = json.loads(raw)
    except ValueError, UnicodeDecodeError:
        return _error(None, PARSE_ERROR, "parse error")
    if not isinstance(message, dict):
        return _error(None, INVALID_REQUEST, "invalid request")
    method = message.get("method")
    if "id" not in message:
        return None  # a notification (or a response to us): never answered
    request_id = message["id"]
    if (
        isinstance(request_id, bool)
        or not isinstance(request_id, (str, int))
        or message.get("jsonrpc") != "2.0"
        or not isinstance(method, str)
    ):
        valid_id = isinstance(request_id, (str, int)) and not isinstance(
            request_id, bool
        )
        return _error(
            request_id if valid_id else None, INVALID_REQUEST, "invalid request"
        )
    params = message.get("params", {})
    handler = METHODS.get(method)
    if handler is None:
        return _error(request_id, METHOD_NOT_FOUND, "method not found")
    try:
        if not isinstance(params, dict):
            raise InvalidParams("params must be an object")
        result = handler(params, out_dir=out_dir, model=model)
    except InvalidParams as exc:
        return _error(request_id, INVALID_PARAMS, str(exc))
    except Exception as exc:  # noqa: BLE001 -- one bad request never ends the server
        print(f"nm-imagegen: internal error {type(exc).__name__}", file=sys.stderr)
        return _error(request_id, INTERNAL_ERROR, "internal error")
    return {"jsonrpc": "2.0", "id": request_id, "result": result}


def _error(request_id: str | int | None, code: int, text: str) -> dict:
    return {
        "jsonrpc": "2.0",
        "id": request_id,
        "error": {"code": code, "message": text},
    }


def _initialize(params: dict, **_: object) -> dict:
    requested = params.get("protocolVersion")
    version = requested if requested in PROTOCOL_VERSIONS else PROTOCOL_VERSIONS[0]
    return {
        "protocolVersion": version,
        "capabilities": {"tools": {}},
        "serverInfo": SERVER_INFO,
    }


def _ping(params: dict, **_: object) -> dict:
    return {}


def _tools_list(params: dict, **_: object) -> dict:
    return {"tools": [TOOL]}


def _tools_call(params: dict, *, out_dir: Path, model: str) -> dict:
    if params.get("name") != TOOL["name"]:
        raise InvalidParams("unknown tool")
    arguments = params.get("arguments", {})
    if arguments is None:
        arguments = {}
    if not isinstance(arguments, dict):
        raise InvalidParams("arguments must be an object")
    request = _arguments(arguments)
    try:
        text = generate(request, out_dir=out_dir, model=model)
    except ToolFailed as exc:
        return {"content": [{"type": "text", "text": str(exc)}], "isError": True}
    return {"content": [{"type": "text", "text": text}], "isError": False}


METHODS: dict[str, Callable[..., dict]] = {
    "initialize": _initialize,
    "ping": _ping,
    "tools/list": _tools_list,
    "tools/call": _tools_call,
}


def _arguments(arguments: dict) -> dict:
    unknown = set(arguments) - {"prompt", "size", "quality"}
    if unknown:
        raise InvalidParams(f"unknown argument: {min(unknown)}")
    prompt = arguments.get("prompt")
    if not isinstance(prompt, str) or not 0 < len(prompt.strip()) <= MAX_PROMPT:
        raise InvalidParams(f"prompt must be 1 to {MAX_PROMPT} characters")
    request = {"prompt": prompt.strip()}
    for name, allowed in (("size", SIZES), ("quality", QUALITIES)):
        if name in arguments:
            if arguments[name] not in allowed:
                raise InvalidParams(f"{name} must be one of {', '.join(allowed)}")
            request[name] = arguments[name]
    return request


def generate(request: dict, *, out_dir: Path, model: str) -> str:
    """Call the Images API once and save the PNG; ToolFailed on any failure."""
    key = os.environ.get("OPENAI_API_KEY", "").strip()
    if not key:
        raise ToolFailed("OPENAI_API_KEY is not set")
    body = json.dumps({"model": model, "n": 1, **request}).encode()
    http = Request(
        API_URL,
        data=body,
        method="POST",
        headers={"Authorization": f"Bearer {key}", "Content-Type": "application/json"},
    )
    try:
        with urlopen(http, timeout=TIMEOUT_SECONDS) as response:
            raw = response.read(MAX_BODY + 1)
    except HTTPError as exc:
        raise ToolFailed(_scrub(_http_error(exc), key)) from None
    except URLError as exc:
        reason = exc.reason
        short = type(reason).__name__ if isinstance(reason, BaseException) else reason
        raise ToolFailed(
            _scrub(f"openai request failed: {str(short)[:200]}", key)
        ) from None
    except (OSError, HTTPException) as exc:  # a timeout is an OSError
        raise ToolFailed(f"openai request failed: {type(exc).__name__}") from None
    if len(raw) > MAX_BODY:
        raise ToolFailed("openai response too large")
    try:
        payload = json.loads(raw)
        item = payload["data"][0]
        image = base64.b64decode(item["b64_json"], validate=True)
    except ValueError, KeyError, IndexError, TypeError, binascii.Error:
        raise ToolFailed("openai response had no image") from None
    if not image.startswith(PNG_SIGNATURE):
        raise ToolFailed("openai response was not a PNG")
    if len(image) > MAX_BYTES:
        raise ToolFailed("image too large")
    path = _save(image, out_dir)
    text = f"saved {path}"
    revised = item.get("revised_prompt")
    if isinstance(revised, str) and revised.strip():
        text += f"\nrevised prompt: {revised.strip()}"
    return text


def _http_error(exc: HTTPError) -> str:
    text = f"openai error {exc.code}"
    try:
        detail = json.loads(exc.read(64 * 1024))["error"]["message"]
    except OSError, HTTPException, ValueError, KeyError, TypeError:
        return text
    if isinstance(detail, str) and detail.strip():
        text += f": {detail.strip()[:500]}"
    return text


def _scrub(text: str, key: str) -> str:
    return text.replace(key, "[redacted]")


def _save(image: bytes, out_dir: Path) -> Path:
    stamp = datetime.now(UTC).strftime("%Y%m%dT%H%M%SZ")
    final = out_dir / f"img-{stamp}-{secrets.token_hex(4)}.png"
    temp = out_dir / f".img-{secrets.token_hex(8)}.tmp"
    try:
        out_dir.mkdir(mode=0o700, parents=True, exist_ok=True)
        fd = os.open(temp, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600)
        with os.fdopen(fd, "wb") as file:
            file.write(image)
            file.flush()
            os.fsync(file.fileno())
        os.replace(temp, final)
    except OSError:
        temp.unlink(missing_ok=True)
        raise ToolFailed("could not save the image") from None
    return final


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="nm_svc_agent.imagegen")
    parser.add_argument("--out-dir", required=True, type=Path)
    parser.add_argument("--model", default=DEFAULT_MODEL)
    args = parser.parse_args(argv)
    if not args.out_dir.is_absolute():
        parser.error("--out-dir must be an absolute path")
    serve(sys.stdin.buffer, sys.stdout.buffer, out_dir=args.out_dir, model=args.model)
    return 0


if __name__ == "__main__":
    sys.exit(main())
