"""The private zeta serve wire protocol. Never expose error bodies to callers."""

import asyncio
import json
import stat

FEATURES = (
    "session_mcp_bindings",
    "delivery_id",
    "delivery_session_guard",
    "user_message_delivery_id",
    "multi_controller",
    "approval_reconnect",
    "turn_reconnect",
    "resume_attach",
    "session_replay_seq",
    "in_flight_replay",
    "served_turn_end",
)


def socket_path(data):
    return data / "agent" / "s" / "z"


class Unavailable(Exception):
    pass


class Rejected(Exception):
    def __init__(self, code):
        self.code = code


class Client:
    def __init__(self, reader, writer):
        self.writer = writer
        self.requests = {}
        self.events = asyncio.Queue(maxsize=256)
        self.number = 0
        self.reader = asyncio.create_task(self._read(reader))

    @classmethod
    async def connect(cls, path):
        try:
            if stat.S_IMODE(path.parent.stat().st_mode) != 0o700:
                raise Unavailable("engine socket directory is not private")
            if not stat.S_ISSOCK(path.lstat().st_mode):
                raise Unavailable("engine socket is invalid")
            async with asyncio.timeout(2):
                return cls(*await asyncio.open_unix_connection(path, limit=2**20))
        except OSError, TimeoutError:
            raise Unavailable("engine socket unavailable") from None

    async def hello(self):
        info = await self.call("hello", protocol_version="1.2", features=FEATURES)
        if (
            info.get("enforce_approvals") is not True
            or info.get("default_approval_mode") != "ask"
            or info.get("persistent_approval_grants_allowed") is not False
        ):
            raise Unavailable("engine approval enforcement is not active")
        if (
            info.get("protocol_version") != "1.2"
            or not set(FEATURES)
            <= set(info.get("capabilities", {}).get("features", []))
            or not isinstance(info.get("instance_id"), str)
        ):
            raise Unavailable("engine capabilities do not match the pin")
        return info["instance_id"]

    async def call(self, method, **params):
        if self.reader.done():
            raise Unavailable("engine disconnected")
        self.number += 1
        number = self.number
        future = asyncio.get_running_loop().create_future()
        self.requests[number] = future
        try:
            async with asyncio.timeout(15 if method != "hello" else 3):
                self.writer.write(
                    json.dumps(
                        {
                            "jsonrpc": "2.0",
                            "id": number,
                            "method": method,
                            "params": params,
                        }
                    ).encode()
                    + b"\n"
                )
                await self.writer.drain()
                frame = await future
            if frame is None:
                raise Unavailable("engine disconnected")
            if "error" in frame:
                raise Rejected(frame["error"].get("code"))
            result = frame.get("result")
            if not isinstance(result, dict):
                raise Unavailable("invalid engine reply")
            return result
        except OSError, TimeoutError:
            self.writer.close()
            raise Unavailable("engine did not respond") from None
        finally:
            self.requests.pop(number, None)

    async def _read(self, reader):
        try:
            while line := await reader.readline():
                frame = json.loads(line)
                if frame.get("method") == "event":
                    self.events.put_nowait(frame["params"])
                elif (
                    future := self.requests.get(frame.get("id"))
                ) and not future.done():
                    future.set_result(frame)
        except (
            ValueError,
            TypeError,
            AttributeError,
            KeyError,
            OSError,
            asyncio.QueueFull,
        ):
            pass
        finally:
            self.writer.close()
            for future in self.requests.values():
                if not future.done():
                    future.set_result(None)
            if self.events.full():
                self.events.get_nowait()
            self.events.put_nowait(None)

    async def close(self):
        self.writer.close()
        self.reader.cancel()
        await asyncio.gather(self.reader, return_exceptions=True)
        try:
            async with asyncio.timeout(1):
                await self.writer.wait_closed()
        except OSError, TimeoutError:
            pass


async def probe(path):
    client = await Client.connect(path)
    try:
        await client.hello()
    finally:
        await client.close()
