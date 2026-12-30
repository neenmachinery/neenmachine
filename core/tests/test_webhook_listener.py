import asyncio

from nm_core import webhook_listener
from nm_core.webhook_listener import Listener, Route

PATH = "/webhooks/test"


async def send(port, raw):
    """Send raw bytes; return the reply's status (None when closed without one)."""
    reader, writer = await asyncio.open_connection("127.0.0.1", port)
    try:
        writer.write(raw)
        await writer.drain()
        try:
            reply = await asyncio.wait_for(reader.read(), 10)
        except ConnectionResetError:  # closed with our bytes unread
            reply = b""
    finally:
        writer.close()
    return int(reply.split(b" ")[1]) if reply else None


def test_slow_and_excess_clients_are_cut_off(monkeypatch):
    monkeypatch.setattr(webhook_listener, "READ_SECONDS", 0.2)
    handled = []

    async def handle(headers, body):
        handled.append(body)
        return "accepted"

    listener = Listener("test", [Route(PATH, 64, lambda _h, _b: True, handle)])

    async def check():
        server = await listener.serve("127.0.0.1", 0)
        port = server.sockets[0].getsockname()[1]
        try:
            assert await send(port, f"POST {PATH} HTTP/1.1\r\n".encode()) is None
            idle = [
                await asyncio.open_connection("127.0.0.1", port)
                for _ in range(webhook_listener.CONCURRENCY)
            ]
            try:
                while not listener._slots.locked():
                    await asyncio.sleep(0.01)
                # Refused unread: the 503 can be lost to the reset.
                raw = f"POST {PATH} HTTP/1.1\r\nContent-Length: 2\r\n\r\n{{}}"
                assert await send(port, raw.encode()) in (503, None)
            finally:
                for _, writer in idle:
                    writer.close()
        finally:
            server.close()
            server.close_clients()
            await asyncio.wait_for(server.wait_closed(), 10)

    asyncio.run(asyncio.wait_for(check(), 30))
    counts = listener.counts()
    assert counts["busy"] == 1 and counts["timeout"] >= 1
    assert handled == []
