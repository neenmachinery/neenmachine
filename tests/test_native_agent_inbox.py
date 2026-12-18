"""NM-257 S4: inbound iMessage media. Fakes only: no Linq, no CDN, no network."""

import asyncio
import logging
import os
import stat
from datetime import timedelta

import pytest
from nm_core.config import data_dir
from nm_svc_agent import imessage, inbox
from nm_svc_agent.imessage import IMessageAdapter, inbound
from test_native_agent_imessage import (
    CHAT,
    ENV,
    SENDER,
    events,
    message,
    within,
)
from test_native_agent_imessage import setup as setup_adapter
from test_native_agent_main_thread import rows

TOKEN = "SENTINELSIG"
PHOTO = f"https://cdn.linqapp.com/attachments/p1/a1/SENTINEL-NAME.jpg?signature={TOKEN}"
JPEG = b"\xff\xd8\xff" + b"j" * 5000


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("real network")

    monkeypatch.setattr(imessage, "HTTPSConnection", refuse)
    monkeypatch.setattr(inbox, "HTTPSConnection", refuse)


class Response:
    """A fake CDN response. Reads ask `left()` first, like the real one."""

    def __init__(self, status, body=b"", headers=None, left=None, chunk=1000):
        self.status, self.headers = status, headers or {}
        self.body = body  # bytes, or an iterator of chunks (endless allowed)
        self.left, self.chunk, self.reads, self.closed = left, chunk, 0, False

    def header(self, name):
        return self.headers.get(name.lower())

    def read(self, size):
        self.left()
        self.reads += 1
        if isinstance(self.body, bytes):
            piece = self.body[: min(size, self.chunk)]
            self.body = self.body[len(piece) :]
            return piece
        return next(self.body, b"")[:size]

    def close(self):
        self.closed = True


class CDN:
    """Answers queued responses by target path; records every requested target."""

    def __init__(self, **answers):
        self.answers = {f"/{k}": v for k, v in answers.items()}
        self.calls, self.responses = [], []

    def __call__(self, target, left):
        self.calls.append(target)
        answer = self.answers[target.split("?")[0].removeprefix("/attachments/p1")]
        if isinstance(answer, Exception):
            raise answer
        response = Response(*answer, left=left) if isinstance(answer, tuple) else None
        response = response or answer(left)
        self.responses.append(response)
        return response


def part(url=PHOTO, mime="image/jpeg", size=5003):
    return {
        "type": "media",
        "id": "abc12345-1234-5678-9abc-def012345678",
        "url": url,
        "filename": "SENTINEL-NAME.jpg",
        "mime_type": mime,
        "size_bytes": size,
        "reactions": None,
    }


async def setup(cdn):
    main, service, adapter, linq, clock = await setup_adapter()
    adapter._media_opener = cdn
    clock.advance(minutes=1)
    return main, service, adapter, linq, clock


def media_only(linq, clock, n, *parts):
    return linq.inbound(n, at=clock(), parts=list(parts))


def mode(path):
    return stat.S_IMODE(os.stat(path).st_mode)


def test_inbound_media_kind_and_lenient_parts():
    allow = frozenset({SENDER})
    photo = inbound(message(parts=[part()]), CHAT, allow)
    assert photo.kind == "media" and photo.text == ""
    assert [m.mime_type for m in photo.media] == ["image/jpeg"]
    # A bad field never refuses the record: it makes the part unsupported.
    odd = inbound(
        message(parts=[part(mime="application/zip"), part(url=7)]), CHAT, allow
    )
    assert odd.kind == "media" and [m.mime_type for m in odd.media] == [
        None,
        "image/jpeg",
    ]
    only_bad = inbound(message(parts=[part(mime=None)]), CHAT, allow)
    assert only_bad.kind == "attachment_only"
    assert "SENTINEL" not in repr(photo) + repr(photo.media)


def test_image_only_message_becomes_an_event_with_a_private_file():
    async def check():
        cdn = CDN(**{"a1/SENTINEL-NAME.jpg": (200, JPEG)})
        _, _, adapter, linq, clock = await setup(cdn)
        media_only(linq, clock, 1, part())
        await adapter.poll()
        [event] = events()
        assert event["state"] in ("queued", "active")
        head, line = event["text"].split("\n")
        assert head == "(no text)"
        root = data_dir() / "agent" / "inbox"
        [folder] = list(root.iterdir())
        path = folder / "1.jpeg"
        assert line == f"[attachment 1: image/jpeg, 5 KB, path {path}]"
        assert path.read_bytes() == JPEG
        assert (mode(root), mode(folder), mode(path)) == (0o700, 0o700, 0o600)
        assert os.listdir(folder) == ["1.jpeg"]
        assert cdn.calls == [PHOTO.removeprefix("https://cdn.linqapp.com")]
        assert all(r.closed for r in cdn.responses)
        assert linq.texts() == []  # no refusal notice

    asyncio.run(within(check()))


def test_voice_note_is_stored_and_marked_not_transcribed():
    async def check():
        voice = PHOTO.replace("SENTINEL-NAME.jpg", "v.m4a")
        cdn = CDN(**{"a1/v.m4a": (200, b"m4a" * 100)})
        _, _, adapter, linq, clock = await setup(cdn)
        linq.inbound(
            1,
            "listen",
            at=clock(),
            parts=[{"type": "text", "value": "listen"}, part(voice, "audio/mp4", 300)],
        )
        await adapter.poll()
        text = events()[0]["text"]
        assert text.startswith(
            "listen\n[attachment 1: audio/mp4 voice note, not yet transcribed, 1 KB, path "
        )
        assert text.endswith("/1.m4a]")

    asyncio.run(within(check()))


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/attachments/p1/a1/x.jpg",
        "http://cdn.linqapp.com/attachments/p1/a1/x.jpg",
        "https://cdn.linqapp.com:8443/attachments/p1/a1/x.jpg",
        "https://user@cdn.linqapp.com/attachments/p1/a1/x.jpg",
        "https://cdn.linqapp.com.evil.example/attachments/p1/a1/x.jpg",
        "https://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
    ],
)
def test_only_the_cdn_host_is_ever_contacted(url, tmp_path):
    cdn = CDN()
    lines = inbox.save([inbox.media(part(url))], "a" * 32, inbox=tmp_path, opener=cdn)
    assert cdn.calls == []
    assert lines == ["[attachment 1: image/jpeg, could not be saved]"]
    assert list((tmp_path / ("a" * 32)).iterdir()) == []


def test_redirects_stay_on_the_cdn_host(tmp_path):
    off = CDN(**{"a1/x.jpg": (302, b"", {"location": "https://evil.example/x.jpg"})})
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.jpg"
    lines = inbox.save([inbox.media(part(url))], "a" * 32, inbox=tmp_path, opener=off)
    assert lines == ["[attachment 1: image/jpeg, could not be saved]"]
    assert off.calls == ["/attachments/p1/a1/x.jpg"]  # the second hop never opened
    same = CDN(
        **{
            "a1/x.jpg": (302, b"", {"location": "/attachments/p1/a1/y.jpg?s=1"}),
            "a1/y.jpg": (200, JPEG),
        }
    )
    lines = inbox.save([inbox.media(part(url))], "b" * 32, inbox=tmp_path, opener=same)
    assert same.calls == ["/attachments/p1/a1/x.jpg", "/attachments/p1/a1/y.jpg?s=1"]
    assert (tmp_path / ("b" * 32) / "1.jpeg").read_bytes() == JPEG
    loop = CDN(**{"a1/x.jpg": (302, b"", {"location": "/attachments/p1/a1/x.jpg"})})
    lines = inbox.save([inbox.media(part(url))], "c" * 32, inbox=tmp_path, opener=loop)
    assert "could not be saved" in lines[0]
    assert len(loop.calls) == inbox.MAX_REDIRECTS + 1


def endless():
    while True:
        yield b"x" * 1000


def test_caps_are_enforced_while_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(inbox, "FILE_CAP", 10_000)
    monkeypatch.setattr(inbox, "MESSAGE_CAP", 15_000)
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.jpg"
    # No content-length and an endless body: the read stops just past the cap.
    cdn = CDN(**{"a1/x.jpg": lambda left: Response(200, endless(), left=left)})
    lines = inbox.save(
        [inbox.media(part(url, size=1))], "a" * 32, inbox=tmp_path, opener=cdn
    )
    assert lines == ["[attachment 1: image/jpeg, could not be saved]"]
    assert cdn.responses[0].reads == 11
    assert list((tmp_path / ("a" * 32)).iterdir()) == []  # no file, no .part
    # A declared length over the cap is refused before the body is read.
    big = CDN(**{"a1/x.jpg": (200, b"x" * 20, {"content-length": "10001"})})
    inbox.save([inbox.media(part(url, size=1))], "b" * 32, inbox=tmp_path, opener=big)
    assert big.responses[0].reads == 0
    # Per message: the second 8,000 byte file passes its own cap but not the
    # message budget left after the first, and stops mid-stream.
    two = CDN(
        **{
            "a1/x.jpg": (200, b"1" * 8000),
            "a1/y.jpg": (200, b"2" * 8000),
        }
    )
    y = url.replace("x.jpg", "y.jpg")
    lines = inbox.save(
        [inbox.media(part(url, size=1)), inbox.media(part(y, size=1))],
        "c" * 32,
        inbox=tmp_path,
        opener=two,
    )
    assert lines[0].startswith("[attachment 1: image/jpeg, 8 KB, path ")
    assert lines[1] == "[attachment 2: image/jpeg, could not be saved]"
    assert sorted(os.listdir(tmp_path / ("c" * 32))) == ["1.jpeg"]
    # A declared size over the remaining budget is not even requested.
    lines = inbox.save(
        [inbox.media(part(url, size=1)), inbox.media(part(y, size=9000))],
        "d" * 32,
        inbox=tmp_path,
        opener=two,
    )
    assert two.calls[-1] == "/attachments/p1/a1/x.jpg"


def test_a_body_shorter_than_its_content_length_is_not_saved(tmp_path):
    # The peer closes early: read returns b"" after 3,000 of 5,000 bytes.
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.jpg"
    cdn = CDN(**{"a1/x.jpg": (200, b"x" * 3000, {"content-length": "5000"})})
    lines = inbox.save(
        [inbox.media(part(url, size=None))], "a" * 32, inbox=tmp_path, opener=cdn
    )
    assert lines == ["[attachment 1: image/jpeg, could not be saved]"]
    assert list((tmp_path / ("a" * 32)).iterdir()) == []  # no file, no .part


def test_each_download_has_a_deadline(tmp_path):
    ticks = iter(range(0, 10_000, 30))
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.jpg"
    cdn = CDN(**{"a1/x.jpg": lambda left: Response(200, endless(), left=left)})
    lines = inbox.save(
        [inbox.media(part(url, size=1))],
        "a" * 32,
        inbox=tmp_path,
        opener=cdn,
        clock=lambda: next(ticks),
    )
    assert lines == ["[attachment 1: image/jpeg, could not be saved]"]
    assert cdn.responses[0].reads <= inbox.DEADLINE_SECONDS // 30
    assert list((tmp_path / ("a" * 32)).iterdir()) == []


def test_unsupported_types_keep_the_notice_and_are_listed_beside_text():
    async def check():
        cdn = CDN()
        _, _, adapter, linq, clock = await setup(cdn)
        media_only(linq, clock, 1, part(mime="application/zip"))
        linq.inbound(
            2,
            at=clock() + timedelta(seconds=1),
            parts=[{"type": "text", "value": "see"}, part(mime="video/quicktime")],
        )
        await adapter.poll()
        assert linq.texts() == ["text only for now; please send it as text"]
        assert [e["text"] for e in events()] == [
            "see\n[attachment 1: unsupported type, not saved]"
        ]
        assert cdn.calls == []

    asyncio.run(within(check()))


def test_a_failed_download_keeps_the_text_and_later_events():
    async def check():
        cdn = CDN(**{"a1/SENTINEL-NAME.jpg": TimeoutError("slow")})
        _, _, adapter, linq, clock = await setup(cdn)
        linq.inbound(1, at=clock(), parts=[{"type": "text", "value": "look"}, part()])
        linq.inbound(2, "next one", at=clock() + timedelta(seconds=1))
        await adapter.poll()
        assert [e["text"] for e in events()] == [
            "look\n[attachment 1: image/jpeg, could not be saved]",
            "next one",
        ]
        assert adapter.status()["state"] == "ready"

    asyncio.run(within(check()))


def test_a_repoll_or_a_crash_before_enqueue_downloads_once():
    async def check():
        cdn = CDN(**{"a1/SENTINEL-NAME.jpg": (200, JPEG)})
        main, service, adapter, linq, clock = await setup(cdn)
        media_only(linq, clock, 1, part())

        async def crash(event):
            raise RuntimeError("process died")

        service.runner.enqueue = crash
        await adapter._guard(adapter.poll)
        assert events() == [] and len(cdn.calls) == 1
        # A stale partial file from a killed download is never taken as done.
        [folder] = list((data_dir() / "agent" / "inbox").iterdir())
        (folder / "2.jpeg.part").write_bytes(b"half")
        service.runner.enqueue = main.enqueue
        restarted = IMessageAdapter(
            service,
            environ=ENV,
            transport=linq,
            sleep=lambda _: None,
            now=clock,
            media_opener=cdn,
        )
        await restarted.poll()
        await restarted.poll()  # the webhook wake and the backstop poll
        assert len(events()) == 1 and len(cdn.calls) == 1
        assert f"path {folder / '1.jpeg'}" in events()[0]["text"]
        assert len(rows("SELECT * FROM imessage_admission")) == 1

    asyncio.run(within(check()))


def test_prune_deletes_message_folders_after_30_days():
    async def check():
        cdn = CDN(**{"a1/SENTINEL-NAME.jpg": (200, JPEG)})
        _, _, adapter, linq, clock = await setup(cdn)
        media_only(linq, clock, 1, part())
        await adapter.poll()
        root = data_dir() / "agent" / "inbox"
        [folder] = list(root.iterdir())
        stray = root / "not-a-digest"
        stray.mkdir()
        made = clock().timestamp()
        for path in (folder, stray):
            os.utime(path, (made, made))
        clock.advance(days=29)
        await adapter.prune()
        assert folder.exists()
        clock.advance(minutes=30)
        await adapter.prune()  # at most once an hour
        clock.advance(days=1, hours=1)
        await adapter.prune()
        assert not folder.exists() and stray.exists()

    asyncio.run(within(check()))


def test_logs_carry_no_url_filename_or_chat(caplog):
    caplog.set_level(logging.DEBUG)

    async def check():
        cdn = CDN(
            **{
                "a1/SENTINEL-NAME.jpg": (200, JPEG),
                "a1/bad.jpg": (
                    302,
                    b"",
                    {"location": f"https://evil.example/?{TOKEN}"},
                ),
            }
        )
        _, _, adapter, linq, clock = await setup(cdn)
        bad = PHOTO.replace("SENTINEL-NAME.jpg", "bad.jpg")
        media_only(
            linq, clock, 1, part(), part(bad), part(f"https://evil.example/{TOKEN}")
        )
        await adapter.poll()
        assert len(events()) == 1

    asyncio.run(within(check()))
    assert "inbox media parts=3 saved=1" in caplog.text
    for secret in (TOKEN, "SENTINEL-NAME", "linqapp", "evil", CHAT, SENDER):
        assert secret not in caplog.text
