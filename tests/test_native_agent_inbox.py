"""NM-257 S4: inbound iMessage media. Fakes only: no Linq, no CDN, no network."""

import asyncio
import hashlib
import io
import logging
import os
import stat
import subprocess
import sys
import threading
import time
from datetime import timedelta
from pathlib import Path

import pytest
from nm_core.config import data_dir
from nm_svc_agent import cdn, documents_client, imessage, inbox, transcribe
from nm_svc_agent.imessage import IMessageAdapter, inbound
from nm_svc_agent.transcribe import Transcriber
from test_native_agent_imessage import (
    BODY,
    CHAT,
    ENV,
    SENDER,
    FakeLinq,
    events,
    message,
    reply,
    text_event,
    within,
)
from test_native_agent_imessage import setup as setup_adapter
from test_native_agent_main_thread import inbound as web_event
from test_native_agent_main_thread import rows

TOKEN = "SENTINELSIG"
PHOTO = f"https://cdn.linqapp.com/attachments/p1/a1/SENTINEL-NAME.jpg?signature={TOKEN}"
JPEG = b"\xff\xd8\xff" + b"j" * 5000
CSV_URL = (
    f"https://cdn.linqapp.com/attachments/p1/a1/SENTINEL-NAME.csv?signature={TOKEN}"
)
CSV = b"a,b\n" + b"1,2\n" * 1250


@pytest.fixture(autouse=True)
def _no_network(monkeypatch):
    def refuse(*args, **kwargs):
        raise AssertionError("real network")

    monkeypatch.setattr(imessage, "HTTPSConnection", refuse)
    monkeypatch.setattr(cdn, "_RESOLVE", "raise SystemExit(1)")
    monkeypatch.setattr(documents_client, "HTTPConnection", refuse)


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


def test_non_document_media_becomes_an_event_with_a_private_file():
    async def check():
        cdn = CDN(**{"a1/SENTINEL-NAME.csv": (200, CSV)})
        _, _, adapter, linq, clock = await setup(cdn)
        media_only(linq, clock, 1, part(CSV_URL, "text/csv", len(CSV)))
        await adapter.poll()
        [event] = events()
        assert event["state"] in ("queued", "active")
        head, line = event["text"].split("\n")
        assert head == "(no text)"
        root = data_dir() / "agent" / "inbox"
        [folder] = list(root.iterdir())
        path = folder / "1.csv"
        assert line == f"[attachment 1: text/csv, 5 KB, path {path}]"
        assert path.read_bytes() == CSV
        assert (mode(root), mode(folder), mode(path)) == (0o700, 0o700, 0o600)
        assert os.listdir(folder) == ["1.csv"]
        assert cdn.calls == [CSV_URL.removeprefix("https://cdn.linqapp.com")]
        assert all(r.closed for r in cdn.responses)
        assert linq.texts() == []  # no refusal notice

    asyncio.run(within(check()))


VOICE = PHOTO.replace("SENTINEL-NAME.jpg", "v.m4a")
SPOKEN = "SENTINEL-SPOKEN buy milk"


class Seconds:
    """A monotonic fake clock."""

    def __init__(self):
        self.now = 1000.0

    def __call__(self):
        return self.now


class Engine:
    """A fake speech engine: the segments it yields, or an error to raise."""

    def __init__(self, segments=(SPOKEN,), seconds=42.0, heard=None, error=None):
        self.segments_, self.seconds, self.error = segments, seconds, error
        self.heard = seconds if heard is None else heard
        self.loads, self.paths = 0, []

    def load(self, directory):
        self.loads += 1
        return self

    def segments(self, path):
        self.paths.append(path)
        if self.error:
            raise self.error
        return self.seconds, self.heard, iter(self.segments_)


def weights(tmp_path):
    directory = tmp_path / "weights"
    directory.mkdir(exist_ok=True)
    for name in transcribe.FILES:
        (directory / name).write_bytes(b"")
    return directory


def transcriber(tmp_path, engine, clock=time.monotonic):
    """The real Transcriber; its child process runs `local` in this process."""

    def run(directory, path, cancel):
        return transcribe.local(directory, path, load=engine.load, clock=clock)

    return Transcriber(directory=weights(tmp_path), run=run, clock=clock)


async def poll_voice(adapter):
    """Without the run loop: start the voice note, wait for it, then admit it."""
    await adapter.poll()
    await within(asyncio.gather(*(v.task for v in adapter._voices.values())))
    await adapter.poll()


async def voice_event(tmp_path, engine):
    cdn = CDN(**{"a1/v.m4a": (200, b"m4a" * 100)})
    _, _, adapter, linq, clock = await setup(cdn)
    adapter._transcriber = transcriber(tmp_path, engine)
    linq.inbound(
        1,
        "listen",
        at=clock(),
        parts=[{"type": "text", "value": "listen"}, part(VOICE, "audio/mp4", 300)],
    )
    linq.inbound(2, "next one", at=clock() + timedelta(seconds=1))
    await poll_voice(adapter)
    assert adapter.status()["state"] == "ready"
    texts = [e["text"] for e in events()]
    assert texts[1] == "next one"
    head, line = texts[0].split("\n")
    assert head == "listen"
    return line, data_dir() / "agent" / "inbox"


def test_voice_note_line_carries_the_local_transcript(tmp_path):
    engine = Engine(segments=(" SENTINEL-SPOKEN \n buy", " milk "))

    async def check():
        line, root = await voice_event(tmp_path, engine)
        [folder] = list(root.iterdir())
        path = folder / "1.m4a"
        assert line == f"[voice note 1: 0:42, 1 KB, path {path}, transcript: {SPOKEN}]"
        assert engine.paths == [path] and mode(path) == 0o600

    asyncio.run(within(check()))


@pytest.mark.parametrize("error", [RuntimeError("decoder"), MemoryError()])
def test_a_failed_transcription_keeps_the_path_and_the_event(tmp_path, error):
    async def check():
        line, root = await voice_event(tmp_path, Engine(error=error))
        [folder] = list(root.iterdir())
        assert line == (
            f"[voice note 1: audio/mp4, 1 KB, path {folder / '1.m4a'}, "
            "transcript unavailable]"
        )

    asyncio.run(within(check()))


def test_a_slow_transcription_stops_at_twice_the_audio_plus_30s(tmp_path):
    clock = Seconds()

    def slow():  # each segment takes 31 s of a 20 s note: 2 * 20 + 30 = 70 s
        for text in ("one", "two", "three"):
            clock.now += 31
            yield text

    engine = Engine(seconds=20.0)
    engine.segments_ = slow()
    assert transcriber(tmp_path, engine, clock).transcribe(tmp_path / "1.m4a") is None
    fast = Engine(seconds=20.0)
    result = transcriber(tmp_path, fast, clock).transcribe(tmp_path / "1.m4a")
    assert result == transcribe.Transcript(SPOKEN, 20.0, 20.0)


def test_a_child_past_the_hard_limit_is_a_timeout(tmp_path):
    def hung(directory, path, cancel):
        raise subprocess.TimeoutExpired("python", transcribe.HARD_SECONDS)

    speech = Transcriber(directory=weights(tmp_path), run=hung)
    assert speech.transcribe(tmp_path / "1.m4a") is None


def test_missing_weights_never_start_a_child(tmp_path):
    calls = []
    missing = Transcriber(directory=tmp_path / "none", run=lambda *a: calls.append(a))
    assert missing.transcribe(tmp_path / "1.m4a") is None and calls == []


def test_long_and_silent_notes_say_so():
    path = Path("/inbox/x/1.m4a")
    long = transcribe.Transcript("hello", 432.4, 300.0)
    assert inbox._voice_line(1, "audio/mp4", 2048, path, long) == (
        f"[voice note 1: 7:12, 2 KB, path {path}, transcript of the first 5:00: hello]"
    )
    silent = transcribe.Transcript("", 3.0, 3.0)
    assert inbox._voice_line(1, "audio/mp4", 2048, path, silent).endswith(
        "transcript: (no speech heard)]"
    )


def test_later_notes_of_a_message_skip_transcription_after_the_deadline(tmp_path):
    clock = Seconds()
    calls = []

    def slow(path):
        calls.append(path)
        clock.now += inbox.TRANSCRIBE_DEADLINE_SECONDS
        return transcribe.Transcript("hi", 1.0, 1.0)

    cdn = CDN(**{"a1/v.m4a": (200, b"m4a" * 100)})
    voice = inbox.media(part(VOICE, "audio/mp4", 300))
    lines = inbox.save(
        [voice, voice],
        "d" * 32,
        inbox=tmp_path,
        opener=cdn,
        clock=clock,
        transcribe=slow,
    )
    assert len(calls) == 1
    assert lines[0].endswith("transcript: hi]")
    assert lines[1].endswith("transcript unavailable]")


def test_one_transcription_at_a_time(tmp_path):
    entered, release = threading.Event(), threading.Event()
    running, peak = [0], [0]
    lock = threading.Lock()

    class Blocking(Engine):
        def segments(self, path):
            with lock:
                running[0] += 1
                peak[0] = max(peak[0], running[0])
            entered.set()
            assert release.wait(10)
            with lock:
                running[0] -= 1
            return 1.0, 1.0, iter(("hi",))

    engine = Blocking()
    speech = transcriber(tmp_path, engine)
    threads = [
        threading.Thread(target=speech.transcribe, args=(tmp_path / "1.m4a",))
        for _ in range(3)
    ]
    for thread in threads:
        thread.start()
    try:
        assert entered.wait(10)
        time.sleep(0.2)  # time for the others to enter, were they not serialized
        assert peak[0] == 1
    finally:
        release.set()
        for thread in threads:
            thread.join(10)
    assert peak[0] == 1 and engine.loads == 3  # each note loads its own model


def test_logs_carry_no_transcript_path_or_id(tmp_path, caplog):
    caplog.set_level(logging.DEBUG)

    asyncio.run(within(voice_event(tmp_path, Engine())))
    failing = transcriber(tmp_path, Engine(error=RuntimeError(f"{SPOKEN} {tmp_path}")))
    assert failing.transcribe(tmp_path / "1.m4a") is None
    assert "voice note transcription outcome=ok audio_seconds=42" in caplog.text
    assert "outcome=failed error=RuntimeError" in caplog.text
    for secret in ("SENTINEL", "m4a", str(tmp_path), "milk", CHAT, SENDER):
        assert secret not in caplog.text


def test_fetch_keeps_only_files_that_match_the_pin(tmp_path, monkeypatch):
    monkeypatch.setattr(
        transcribe, "FILES", {"a.txt": (3, hashlib.sha256(b"abc").hexdigest())}
    )
    served = {}

    def opener(url, timeout):
        served[url] = True
        return io.BytesIO(body)

    body = b"abd"
    with pytest.raises(ValueError, match="sha256"):
        transcribe.fetch(tmp_path, opener=opener)
    assert list(tmp_path.iterdir()) == []
    body = b"abcd"
    with pytest.raises(ValueError, match="larger"):
        transcribe.fetch(tmp_path, opener=opener)
    body = b"abc"
    transcribe.fetch(tmp_path, opener=opener)
    assert (tmp_path / "a.txt").read_bytes() == b"abc"
    assert list(served) == [
        f"https://huggingface.co/{transcribe.REPO}/resolve/{transcribe.REVISION}/a.txt"
    ]
    body = b"bad"
    transcribe.fetch(tmp_path, opener=opener)  # a verified file is kept


@pytest.mark.parametrize(
    "url",
    [
        "https://evil.example/attachments/p1/a1/x.csv",
        "http://cdn.linqapp.com/attachments/p1/a1/x.csv",
        "https://cdn.linqapp.com:8443/attachments/p1/a1/x.csv",
        "https://user@cdn.linqapp.com/attachments/p1/a1/x.csv",
        "https://cdn.linqapp.com.evil.example/attachments/p1/a1/x.csv",
        "https://169.254.169.254/latest/meta-data",
        "file:///etc/passwd",
    ],
)
def test_only_the_cdn_host_is_ever_contacted(url, tmp_path):
    cdn = CDN()
    lines = inbox.save(
        [inbox.media(part(url, mime="text/csv"))], "a" * 32, inbox=tmp_path, opener=cdn
    )
    assert cdn.calls == []
    assert lines == ["[attachment 1: text/csv, could not be saved]"]
    assert list((tmp_path / ("a" * 32)).iterdir()) == []


def test_redirects_stay_on_the_cdn_host(tmp_path):
    off = CDN(**{"a1/x.csv": (302, b"", {"location": "https://evil.example/x.csv"})})
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.csv"
    lines = inbox.save(
        [inbox.media(part(url, mime="text/csv"))], "a" * 32, inbox=tmp_path, opener=off
    )
    assert lines == ["[attachment 1: text/csv, could not be saved]"]
    assert off.calls == ["/attachments/p1/a1/x.csv"]  # the second hop never opened
    same = CDN(
        **{
            "a1/x.csv": (302, b"", {"location": "/attachments/p1/a1/y.csv?s=1"}),
            "a1/y.csv": (200, CSV),
        }
    )
    lines = inbox.save(
        [inbox.media(part(url, mime="text/csv"))], "b" * 32, inbox=tmp_path, opener=same
    )
    assert same.calls == ["/attachments/p1/a1/x.csv", "/attachments/p1/a1/y.csv?s=1"]
    assert (tmp_path / ("b" * 32) / "1.csv").read_bytes() == CSV
    loop = CDN(**{"a1/x.csv": (302, b"", {"location": "/attachments/p1/a1/x.csv"})})
    lines = inbox.save(
        [inbox.media(part(url, mime="text/csv"))], "c" * 32, inbox=tmp_path, opener=loop
    )
    assert "could not be saved" in lines[0]
    assert len(loop.calls) == cdn.MAX_REDIRECTS + 1


def endless():
    while True:
        yield b"x" * 1000


def test_caps_are_enforced_while_reading(tmp_path, monkeypatch):
    monkeypatch.setattr(inbox, "FILE_CAP", 10_000)
    monkeypatch.setattr(inbox, "MESSAGE_CAP", 15_000)
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.csv"
    # No content-length and an endless body: the read stops just past the cap.
    cdn = CDN(**{"a1/x.csv": lambda left: Response(200, endless(), left=left)})
    lines = inbox.save(
        [inbox.media(part(url, mime="text/csv", size=1))],
        "a" * 32,
        inbox=tmp_path,
        opener=cdn,
    )
    assert lines == ["[attachment 1: text/csv, could not be saved]"]
    assert cdn.responses[0].reads == 11
    assert list((tmp_path / ("a" * 32)).iterdir()) == []  # no file, no .part
    # A declared length over the cap is refused before the body is read.
    big = CDN(**{"a1/x.csv": (200, b"x" * 20, {"content-length": "10001"})})
    inbox.save(
        [inbox.media(part(url, mime="text/csv", size=1))],
        "b" * 32,
        inbox=tmp_path,
        opener=big,
    )
    assert big.responses[0].reads == 0
    # Per message: the second 8,000 byte file passes its own cap but not the
    # message budget left after the first, and stops mid-stream.
    two = CDN(
        **{
            "a1/x.csv": (200, b"1" * 8000),
            "a1/y.csv": (200, b"2" * 8000),
        }
    )
    y = url.replace("x.csv", "y.csv")
    lines = inbox.save(
        [
            inbox.media(part(url, mime="text/csv", size=1)),
            inbox.media(part(y, mime="text/csv", size=1)),
        ],
        "c" * 32,
        inbox=tmp_path,
        opener=two,
    )
    assert lines[0].startswith("[attachment 1: text/csv, 8 KB, path ")
    assert lines[1] == "[attachment 2: text/csv, could not be saved]"
    assert sorted(os.listdir(tmp_path / ("c" * 32))) == ["1.csv"]
    # A declared size over the remaining budget is not even requested.
    lines = inbox.save(
        [
            inbox.media(part(url, mime="text/csv", size=1)),
            inbox.media(part(y, mime="text/csv", size=9000)),
        ],
        "d" * 32,
        inbox=tmp_path,
        opener=two,
    )
    assert two.calls[-1] == "/attachments/p1/a1/x.csv"


def test_a_body_shorter_than_its_content_length_is_not_saved(tmp_path):
    # The peer closes early: read returns b"" after 3,000 of 5,000 bytes.
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.csv"
    cdn = CDN(**{"a1/x.csv": (200, b"x" * 3000, {"content-length": "5000"})})
    lines = inbox.save(
        [inbox.media(part(url, mime="text/csv", size=None))],
        "a" * 32,
        inbox=tmp_path,
        opener=cdn,
    )
    assert lines == ["[attachment 1: text/csv, could not be saved]"]
    assert list((tmp_path / ("a" * 32)).iterdir()) == []  # no file, no .part


def test_each_download_has_a_deadline(tmp_path):
    ticks = iter(range(0, 10_000, 30))
    url = "https://cdn.linqapp.com/attachments/p1/a1/x.csv"
    cdn = CDN(**{"a1/x.csv": lambda left: Response(200, endless(), left=left)})
    lines = inbox.save(
        [inbox.media(part(url, mime="text/csv", size=1))],
        "a" * 32,
        inbox=tmp_path,
        opener=cdn,
        clock=lambda: next(ticks),
    )
    assert lines == ["[attachment 1: text/csv, could not be saved]"]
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
        cdn = CDN(**{"a1/SENTINEL-NAME.csv": TimeoutError("slow")})
        _, _, adapter, linq, clock = await setup(cdn)
        linq.inbound(
            1,
            at=clock(),
            parts=[{"type": "text", "value": "look"}, part(CSV_URL, "text/csv", 100)],
        )
        linq.inbound(2, "next one", at=clock() + timedelta(seconds=1))
        await adapter.poll()
        assert [e["text"] for e in events()] == [
            "look\n[attachment 1: text/csv, could not be saved]",
            "next one",
        ]
        assert adapter.status()["state"] == "ready"

    asyncio.run(within(check()))


def test_a_repoll_or_a_crash_before_enqueue_downloads_once():
    async def check():
        cdn = CDN(**{"a1/SENTINEL-NAME.csv": (200, CSV)})
        main, service, adapter, linq, clock = await setup(cdn)
        media_only(linq, clock, 1, part(CSV_URL, "text/csv", len(CSV)))

        async def crash(event):
            raise RuntimeError("process died")

        service.runner.enqueue = crash
        await adapter._guard(adapter.poll)
        assert events() == [] and len(cdn.calls) == 1
        # A stale partial file from a killed download is never taken as done.
        [folder] = list((data_dir() / "agent" / "inbox").iterdir())
        (folder / "2.csv.part").write_bytes(b"half")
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
        assert f"path {folder / '1.csv'}" in events()[0]["text"]
        assert len(rows("SELECT * FROM imessage_admission")) == 1

    asyncio.run(within(check()))


def test_prune_deletes_message_folders_after_30_days():
    async def check():
        cdn = CDN(**{"a1/SENTINEL-NAME.csv": (200, CSV)})
        _, _, adapter, linq, clock = await setup(cdn)
        media_only(linq, clock, 1, part(CSV_URL, "text/csv", len(CSV)))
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
                "a1/SENTINEL-NAME.csv": (200, CSV),
                "a1/bad.csv": (
                    302,
                    b"",
                    {"location": f"https://evil.example/?{TOKEN}"},
                ),
            }
        )
        _, _, adapter, linq, clock = await setup(cdn)
        bad = CSV_URL.replace("SENTINEL-NAME.csv", "bad.csv")
        media_only(
            linq,
            clock,
            1,
            part(CSV_URL, "text/csv", len(CSV)),
            part(bad, "text/csv", 100),
            part(f"https://evil.example/{TOKEN}", "text/csv", 100),
        )
        await adapter.poll()
        assert len(events()) == 1

    asyncio.run(within(check()))
    assert "inbox media parts=3 saved=1" in caplog.text
    for secret in (TOKEN, "SENTINEL-NAME", "linqapp", "evil", CHAT, SENDER):
        assert secret not in caplog.text


# NM-261a: a voice note transcribes off the adapter loop.


class Posted(FakeLinq):
    """FakeLinq that sets `seen` once a text containing `text` was posted."""

    def __init__(self, text):
        super().__init__()
        self.text, self.seen = text, threading.Event()

    def __call__(self, *args, **kwargs):
        answer = super().__call__(*args, **kwargs)
        if any(self.text in sent for sent in self.texts()):
            self.seen.set()
        return answer


def admitted(service, count):
    """An asyncio.Event set once `count` events were enqueued."""
    done, seen, enqueue = asyncio.Event(), [], service.runner.enqueue

    async def counting(event):
        receipt = await enqueue(event)
        seen.append(receipt)
        if len(seen) >= count:
            done.set()
        return receipt

    service.runner.enqueue = counting
    return done


def voice_then_text(linq, clock):
    """A voice note, then a text: both after the floor `run` sets at clock()."""
    at = clock() + timedelta(minutes=1)
    linq.inbound(
        2,
        "listen",
        at=at,
        parts=[{"type": "text", "value": "listen"}, part(VOICE, "audio/mp4", 300)],
    )
    linq.inbound(3, "after", at=at + timedelta(seconds=1))


def test_a_transcribing_note_holds_neither_replies_nor_the_order(tmp_path, monkeypatch):
    monkeypatch.setattr(imessage, "OUTBOX_SECONDS", 0.01)
    started, release = threading.Event(), threading.Event()

    def slow(directory, path, cancel=None):
        started.set()
        assert release.wait(10)
        return transcribe.Transcript("hi", 3.0, 3.0)

    async def check():
        main, service, adapter, linq, clock = await setup_adapter(Posted("answer"))
        adapter._media_opener = CDN(**{"a1/v.m4a": (200, b"m4a" * 100)})
        adapter._transcriber = Transcriber(directory=weights(tmp_path), run=slow)
        first = await text_event(adapter, linq, clock)
        voice_then_text(linq, clock)
        all_three = admitted(service, 2)
        stop = asyncio.Event()
        task = asyncio.create_task(adapter.run(stop))
        try:
            assert await asyncio.to_thread(started.wait, 10)
            await reply(main, first, "answer")
            # The reply goes out while the note still transcribes, and the
            # later text does not overtake the note.
            assert await asyncio.to_thread(linq.seen.wait, 5)
            assert [e["text"] for e in events()] == [BODY]
            release.set()
            await within(all_three.wait())
        finally:
            release.set()
            stop.set()
            await within(task)
        texts = [e["text"] for e in events()]
        assert texts[0] == BODY and texts[2] == "after"
        assert texts[1].startswith("listen\n[voice note 1: 0:03")
        assert texts[1].endswith("transcript: hi]")

    asyncio.run(within(check()))


def test_shutdown_kills_the_transcription_and_admits_the_note(tmp_path, caplog):
    caplog.set_level(logging.INFO)
    started, killed = threading.Event(), threading.Event()

    def hung(directory, path, cancel=None):  # like `child`: killed on cancel
        started.set()
        assert (cancel or threading.Event()).wait(10)
        killed.set()
        raise transcribe.Canceled

    async def check():
        main, _, adapter, linq, clock = await setup_adapter()
        adapter._media_opener = CDN(**{"a1/v.m4a": (200, b"m4a" * 100)})
        adapter._transcriber = Transcriber(directory=weights(tmp_path), run=hung)
        await main.enqueue(web_event(1))
        await main.claim_next()  # a turn runs: the note would be "queued"
        clock.advance(minutes=1)
        voice_then_text(linq, clock)
        stop = asyncio.Event()
        task = asyncio.create_task(adapter.run(stop))
        assert await asyncio.to_thread(started.wait, 10)
        stop.set()
        task.cancel()  # as the app's lifespan does
        await asyncio.wait_for(asyncio.gather(task, return_exceptions=True), 5)
        assert killed.is_set()
        # The next start's floor is past the note: it is admitted now, without
        # its transcript, never lost. Linq is closed: no send is tried, so no
        # queued notice is left unsent and the channel does not degrade.
        [event] = events()
        assert event["text"].startswith("listen\n[voice note 1: audio/mp4")
        assert event["text"].endswith("transcript unavailable]")
        assert linq.posts == []
        assert rows("SELECT kind FROM imessage_notices WHERE sent_at IS NULL") == []
        assert adapter.status()["state"] != "degraded"
        assert "not admitted at shutdown" not in caplog.text

    asyncio.run(within(check()))


def test_a_canceled_child_is_killed(tmp_path, monkeypatch):
    popen, spawned = subprocess.Popen, []

    def sleeper(args, **kwargs):  # the real child would load the model
        process = popen([sys.executable, "-c", "import time; time.sleep(60)"], **kwargs)
        spawned.append(process)
        return process

    monkeypatch.setattr(subprocess, "Popen", sleeper)
    cancel = threading.Event()
    cancel.set()
    with pytest.raises(transcribe.Canceled):
        transcribe.child(weights(tmp_path), tmp_path / "1.m4a", cancel)
    [process] = spawned
    assert process.returncode == -9  # killed and reaped, not left to finish
