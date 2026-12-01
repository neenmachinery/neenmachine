"""Read one multipart upload without Starlette's pre-handler form spooling."""

from hashlib import sha256
from typing import BinaryIO

from anyio import to_thread
from fastapi import HTTPException, Request
from python_multipart import MultipartParser
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect


async def read_upload(request: Request, target: BinaryIO, max_bytes: int):
    media_type, options = parse_options_header(request.headers.get("content-type"))
    if media_type.lower() != b"multipart/form-data" or not options.get(b"boundary"):
        raise HTTPException(422, "Expected multipart/form-data with a file field")

    digest = sha256()
    size = 0
    filename = None
    mime = b""
    name = bytearray()
    part = b""
    seen = set()
    headers = {}
    field = bytearray()
    value = bytearray()
    finished = False

    def header_end():
        headers[bytes(field).lower()] = bytes(value)
        field.clear()
        value.clear()

    def headers_finished():
        nonlocal part, filename, mime
        disposition, params = parse_options_header(headers.get(b"content-disposition"))
        part = params.get(b"name")
        if (
            disposition.lower() != b"form-data"
            or part not in (b"file", b"name")
            or part in seen
            or ((part == b"file") != (b"filename" in params))
        ):
            raise HTTPException(422, "Expected one file field and an optional name")
        seen.add(part)
        if part == b"file":
            filename = params[b"filename"]
            mime = headers.get(b"content-type", b"")
        headers.clear()

    def part_data(data: bytes, start: int, end: int):
        nonlocal size
        if part == b"file":
            size += end - start
            if size > max_bytes:
                raise HTTPException(413, f"File exceeds the {max_bytes} byte limit")
            chunk = memoryview(data)[start:end]
            target.write(chunk)
            digest.update(chunk)
        else:
            if len(name) + end - start > 8192:
                raise HTTPException(422, "Name field exceeds 8192 bytes")
            name.extend(data[start:end])

    def on_end():
        nonlocal finished
        finished = True

    try:
        parser = MultipartParser(
            options[b"boundary"],
            {
                "on_header_field": lambda data, start, end: field.extend(
                    data[start:end]
                ),
                "on_header_value": lambda data, start, end: value.extend(
                    data[start:end]
                ),
                "on_header_end": header_end,
                "on_headers_finished": headers_finished,
                "on_part_data": part_data,
                "on_end": on_end,
            },
            max_header_size=8192,
            max_header_count=8,
        )
        async for chunk in request.stream():
            if chunk:
                await to_thread.run_sync(parser.write, chunk)
            if finished:
                break
    except (FormParserError, ClientDisconnect) as exc:
        raise HTTPException(422, "Invalid multipart upload") from exc

    # MultipartParser.finalize does not reject a truncated body.
    if not finished or filename is None:
        raise HTTPException(422, "A complete file field is required")
    display_name = name if b"name" in seen else filename
    return (
        display_name.decode("utf-8", "replace"),
        mime.decode("ascii", "replace"),
        size,
        digest.hexdigest(),
    )
