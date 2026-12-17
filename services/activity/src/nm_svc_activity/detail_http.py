"""Bounded HTTP reads for detail providers called from synchronous workers."""

import asyncio
from collections.abc import Coroutine
from contextlib import aclosing, closing

from httpx2 import AsyncClient, HTTPError
from nm_core.detail_limits import DetailDeadline, DetailTooLarge


def run_detail[T](operation: Coroutine[None, None, T]) -> T:
    # Do not join the default executor on close: cancellation stops awaiting DNS,
    # but the OS resolver can still be running.
    with closing(asyncio.new_event_loop()) as loop:
        return loop.run_until_complete(operation)


class DetailReadFailed(Exception):
    pass


def client() -> AsyncClient:
    return AsyncClient(
        trust_env=False, follow_redirects=False, headers={"Accept-Encoding": "identity"}
    )


async def read_page(
    conn: AsyncClient,
    method: str,
    url: str,
    *,
    deadline: DetailDeadline,
    request_seconds: float,
    byte_limit: int,
    read_error_body: bool = False,
    **kwargs,
) -> tuple[int, bytearray]:
    timeout = min(request_seconds, deadline.remaining())
    data = bytearray()
    try:
        # An idle timeout alone lets a trickle feed keep the worker occupied.
        async with asyncio.timeout(timeout):
            async with conn.stream(method, url, timeout=timeout, **kwargs) as response:
                status = response.status_code
                if status == 200 or read_error_body:
                    async with aclosing(response.aiter_raw()) as chunks:
                        async for chunk in chunks:
                            if len(data) + len(chunk) > byte_limit:
                                raise DetailTooLarge
                            data.extend(chunk)
    except HTTPError, TimeoutError:
        deadline.remaining()
        raise DetailReadFailed from None
    deadline.remaining()
    return status, data
