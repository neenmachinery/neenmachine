"""Read one multipart upload without Starlette's pre-handler form spooling."""

from hashlib import sha256
from typing import BinaryIO

from fastapi import HTTPException, Request
from python_multipart import MultipartParser
from python_multipart.exceptions import FormParserError
from python_multipart.multipart import parse_options_header
from starlette.requests import ClientDisconnect


async def read_upload(
    request: Request, target: BinaryIO, max_bytes: int, *, text_field: bytes | None
):
    media_type, options = parse_options_header(request.headers.get("content-type"))
    if media_type.lower() != b"multipart/form-data" or not options.get(b"boundary"):
        raise HTTPException(422, "Expected multipart/form-data with a file field")

    digest = sha256()
    size = 0
    filename = None
    mime = b""
    text = bytearray()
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
            or (part != b"file" and (text_field is None or part != text_field))
            or part in seen
            or ((part == b"file") != (b"filename" in params))
        ):
            raise HTTPException(422, "Unexpected or duplicate multipart field")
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
            if len(text) + end - start > 8192:
                raise HTTPException(422, "Text field exceeds 8192 bytes")
            text.extend(data[start:end])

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
                await request.app.state.run_storage(parser.write, chunk)
            if finished:
                break
    except (FormParserError, ClientDisconnect) as exc:
        raise HTTPException(422, "Invalid multipart upload") from exc

    # MultipartParser.finalize does not reject a truncated body.
    if not finished or filename is None:
        raise HTTPException(422, "A complete file field is required")
    return (
        filename.decode("utf-8", "replace"),
        text.decode("utf-8", "replace") if text_field in seen else None,
        mime.decode("ascii", "replace"),
        size,
        digest.hexdigest(),
    )
