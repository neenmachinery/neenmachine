import io
import json
from contextlib import closing
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_core import github
from nm_core.db import connect
from nm_svc_activity import detail, image, linear, store
from nm_svc_activity.app import app
from nm_svc_activity.model import Event

_REPO = "example/project"
_UUID = "907230a0-009e-4426-afa8-ef2dd21f8439"
_ASSET = f"https://github.com/user-attachments/assets/{_UUID}"
_SIGNED_PATH = f"/1/2-{_UUID}.png?jwt=signed&x=1"
_SIGNED = f"https://private-user-images.githubusercontent.com{_SIGNED_PATH}"
_UPLOAD = "https://uploads.linear.app/a/b/c"
_PNG = b"\x89PNG\r\n\x1a\n" + b"x" * 100


class _Response:
    def __init__(self, status, headers, body):
        self.status, self._headers, self._body = status, headers, io.BytesIO(body)

    def getheader(self, name):
        return self._headers.get(name)

    def read(self, size=-1):
        return self._body.read(size)


@pytest.fixture
def proxy(tmp_path, monkeypatch, linear_broker):
    """Serve two stored events and record every outgoing image request."""
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    linear_broker({"example": "lin-key"})
    monkeypatch.setattr(detail, "_cache", {})
    monkeypatch.setattr(image, "_signed", {})
    gh_calls, sent, replies = [], [], {}
    pull = {
        "number": 9,
        "state": "open",
        "comments": 0,
        "title": "t",
        "body": f"![shot]({_ASSET})\n![raw]({_SIGNED})\n",
    }

    def gh_get(path, accept=None, *, client, deadline=None):
        gh_calls.append((path, accept))
        if accept:
            body_html = f'<img src="{_SIGNED.replace("&", "&amp;")}">'
            return {"body_html": body_html}, {}
        return {
            f"repos/{_REPO}/pulls/9": pull,
            f"repos/{_REPO}/pulls/9/files?per_page=21": [],
            f"repos/{_REPO}/pulls/9/reviews?per_page=1": [],
            f"repos/{_REPO}/pulls/9/reviews?per_page=20": [],
        }[path], {}

    data = json.loads(
        (Path(__file__).parent / "fixtures" / "linear-detail.json").read_text()
    )["data"]["issue"]
    data["description"] = f"see ![upload]({_UPLOAD})."

    class Connection:
        def __init__(self, host, timeout):
            self.host = host

        def request(self, method, path, headers):
            sent.append((self.host, method, path, dict(headers)))
            self.reply = replies[(self.host, path)]

        def getresponse(self):
            if isinstance(self.reply, Exception):
                raise self.reply
            return _Response(*self.reply)

        def close(self):
            pass

    monkeypatch.setattr(github, "_get", gh_get)
    monkeypatch.setattr(
        linear, "issue_detail", lambda workspace, identifier, *, deadline: data
    )
    monkeypatch.setattr(image, "HTTPSConnection", Connection)
    store.initialize()
    with closing(connect("activity")) as db, db:
        store.upsert_events(
            db,
            [
                Event(
                    "github",
                    "pr_opened",
                    "#9",
                    f"https://github.com/{_REPO}/pull/9",
                    _REPO,
                    "a",
                    "2026-12-01T03:00:00Z",
                    "1",
                    {},
                ),
                Event(
                    "linear",
                    "issue_created",
                    "ENG-12",
                    "https://linear.app/example/issue/ENG-12/fix-the-preview",
                    "ENG",
                    "a",
                    "2026-12-01T03:00:00Z",
                    "2",
                    {},
                ),
            ],
        )
    with closing(TestClient(app)) as client:

        def get(event_id, url):
            return client.get(
                f"/activity/api/events/{event_id}/image", params={"url": url}
            )

        yield get, sent, replies, gh_calls


_SIGNED_KEY = ("private-user-images.githubusercontent.com", _SIGNED_PATH)
_UPLOAD_KEY = ("uploads.linear.app", "/a/b/c")
_OK = (200, {"Content-Type": "image/png", "Content-Length": str(len(_PNG))}, _PNG)


# (case, event id, url, upstream replies, status, hosts contacted)
@pytest.mark.parametrize(
    "event_id, url, upstream, status, hosts",
    [
        # GitHub attachment: resolved through body_html, fetched with no credential.
        (1, _ASSET, {_SIGNED_KEY: _OK}, 200, [_SIGNED_KEY[0]]),
        # A signed URL that appears in the body itself.
        (1, _SIGNED, {_SIGNED_KEY: _OK}, 200, [_SIGNED_KEY[0]]),
        # Not in the body, a prefix of a URL in the body, or another event's URL.
        (
            1,
            f"https://github.com/user-attachments/assets/{'0' * 8}-{_UUID[9:]}",
            {},
            404,
            [],
        ),
        (2, "https://uploads.linear.app/a/b", {}, 404, []),
        (1, _UPLOAD, {}, 400, []),
        (2, _ASSET, {}, 400, []),
        # Hosts and schemes outside the allowlist.
        (1, "https://example.com/x.png", {}, 400, []),
        (1, _ASSET.replace("https", "http"), {}, 400, []),
        (
            2,
            _UPLOAD.replace("uploads.linear.app", "uploads.linear.app:8443"),
            {},
            400,
            [],
        ),
        (2, _UPLOAD.replace("https://", "https://user@"), {}, 400, []),
        (1, "https://github.com/example/project/raw/main/a.png", {}, 400, []),
        # Not an image, including SVG.
        (
            1,
            _ASSET,
            {_SIGNED_KEY: (200, {"Content-Type": "text/html"}, b"<p>")},
            415,
            [_SIGNED_KEY[0]],
        ),
        (
            1,
            _ASSET,
            {_SIGNED_KEY: (200, {"Content-Type": "image/svg+xml"}, b"<svg>")},
            415,
            [_SIGNED_KEY[0]],
        ),
        # Declared too large.
        (
            1,
            _ASSET,
            {
                _SIGNED_KEY: (
                    200,
                    {
                        "Content-Type": "image/png",
                        "Content-Length": str(image.MAX_BYTES + 1),
                    },
                    b"",
                )
            },
            413,
            [_SIGNED_KEY[0]],
        ),
        # Linear upload, then a redirect on the same host and one to another host.
        (2, _UPLOAD, {_UPLOAD_KEY: _OK}, 200, [_UPLOAD_KEY[0]]),
        (
            2,
            _UPLOAD,
            {
                _UPLOAD_KEY: (302, {"Location": "/a/b/d"}, b""),
                ("uploads.linear.app", "/a/b/d"): _OK,
            },
            200,
            [_UPLOAD_KEY[0]] * 2,
        ),
        (
            2,
            _UPLOAD,
            {_UPLOAD_KEY: (302, {"Location": "https://evil.example/c"}, b"")},
            502,
            [_UPLOAD_KEY[0]],
        ),
        (
            2,
            _UPLOAD,
            {_UPLOAD_KEY: (302, {"Location": "http://uploads.linear.app/c"}, b"")},
            502,
            [_UPLOAD_KEY[0]],
        ),
        # Upstream errors.
        (
            2,
            _UPLOAD,
            {_UPLOAD_KEY: (401, {"Content-Type": "image/png"}, b"")},
            502,
            [_UPLOAD_KEY[0]],
        ),
        (2, _UPLOAD, {_UPLOAD_KEY: OSError("down")}, 502, [_UPLOAD_KEY[0]]),
        # Unknown event.
        (99, _UPLOAD, {}, 404, []),
    ],
)
def test_image_proxy(proxy, event_id, url, upstream, status, hosts):
    get, sent, replies, _ = proxy
    replies.update(upstream)
    response = get(event_id, url)
    assert response.status_code == status, response.text
    assert [host for host, *_ in sent] == hosts
    for host, method, _, headers in sent:
        # The Linear key only ever goes to Linear's upload host; nothing else is sent.
        assert method == "GET"
        assert ("Authorization" in headers) == (host == "uploads.linear.app")
        assert headers.get("Authorization") in (None, "lin-key")
    if status == 200:
        assert response.content == _PNG
        assert response.headers["content-type"] == "image/png"
        assert response.headers["cache-control"] == "private, max-age=3600"
        assert response.headers["x-content-type-options"] == "nosniff"
    else:
        assert response.headers["cache-control"] == "no-store"


def test_image_stream_is_cut_at_the_size_cap(proxy, monkeypatch):
    get, _, replies, _ = proxy
    monkeypatch.setattr(image, "MAX_BYTES", 10)
    replies[_UPLOAD_KEY] = (200, {"Content-Type": "image/png"}, _PNG)
    response = get(2, _UPLOAD)
    assert response.status_code == 200 and response.content == _PNG[:10]


def test_signed_urls_are_cached_briefly(proxy, monkeypatch):
    get, _, replies, gh_calls = proxy
    replies[_SIGNED_KEY] = _OK
    now = [1000.0]
    monkeypatch.setattr(image, "monotonic", lambda: now[0])

    def lookups():
        return sum(accept is not None for _, accept in gh_calls)

    assert get(1, _ASSET).status_code == 200 and lookups() == 1
    now[0] += 239
    assert get(1, _ASSET).status_code == 200 and lookups() == 1
    now[0] += 2  # past four minutes: resolve again, signed URLs expire
    assert get(1, _ASSET).status_code == 200 and lookups() == 2


def test_image_without_a_github_connection_fails_closed(proxy, monkeypatch):
    get, sent, _, _ = proxy

    def not_connected(*_args, **_kwargs):
        raise github.GitHubError("not_connected", "GitHub is not connected")

    monkeypatch.setattr(github, "_get", not_connected)
    response = get(1, _ASSET)
    assert response.status_code == 503 and sent == []
