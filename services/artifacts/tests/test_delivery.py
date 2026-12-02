from concurrent.futures import ThreadPoolExecutor
from hashlib import sha256
from io import BytesIO
from threading import Event
from zipfile import ZipFile

import pytest
from fastapi.testclient import TestClient
from nm_svc_artifacts.app import app
from nm_svc_artifacts.file_response import SingleRangeFileResponse

_API = "/artifacts/api"
_DISPATCH = {"X-NM-Pages": "1"}
_CDN = "https://cdn.jsdelivr.net https://unpkg.com https://cdnjs.cloudflare.com https://esm.sh"
_P = "https://pages.test:10000"
_POLICY = (
    f"sandbox allow-scripts; default-src 'none'; script-src 'unsafe-inline' 'wasm-unsafe-eval' {_P} {_CDN}; "
    f"style-src 'unsafe-inline' {_P} {_CDN}; img-src {_P} data: blob:; font-src {_P} data:; "
    f"media-src {_P} blob:; connect-src {_P}; worker-src {_P} blob:; object-src 'none'; "
    "base-uri 'none'; form-action 'none'; frame-src 'none'; frame-ancestors https://pages.test"
)


@pytest.fixture
def client(monkeypatch, tmp_path):
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path))
    monkeypatch.setenv("NM_PAGES_ORIGIN", _P)
    monkeypatch.delenv("NM_ARTIFACTS_DIR", raising=False)
    with TestClient(app, follow_redirects=False) as client:
        yield client


def publish(client):
    bundle = BytesIO()
    with ZipFile(bundle, "w") as archive:
        for path, body in {
            "index.html": "<script>document.title='ran'</script>",
            "dir/index.html": "subdirectory",
            "doc.htm": "<p>alternate html</p>",
            "dir/café.js": "abcdef",
            "data.map": "{}",
            "asset.unknown": "???",
        }.items():
            archive.writestr(path, body)
    result = client.post(
        f"{_API}/pages", files={"file": ("bundle.zip", bundle.getvalue())}
    )
    assert result.status_code == 201, result.text
    return f"/p/{result.json()['id']}/"


def read(client, path, method="GET", **headers):
    response = client.request(method, path, headers={**_DISPATCH, **headers})
    assert response.headers.get_list("content-security-policy") == [_POLICY]
    assert response.headers["x-content-type-options"] == "nosniff"
    assert response.headers["referrer-policy"] == "no-referrer"
    assert response.headers["cross-origin-opener-policy"] == "same-origin"
    assert response.headers["permissions-policy"] == (
        "camera=(), microphone=(), geolocation=(), display-capture=(), usb=(), serial=(), "
        "bluetooth=(), payment=(), accelerometer=(), gyroscope=(), magnetometer=()"
    )
    assert "access-control-allow-credentials" not in response.headers
    assert "set-cookie" not in response.headers
    return response


def test_stable_and_preview_redirect_then_revocation(client):
    stable = publish(client)
    preview = client.post(
        f"{_API}/files", files={"file": ("preview.htm", b"<p>preview</p>")}
    )
    assert preview.status_code == 201
    artifact = preview.json()
    raw = client.get(artifact["raw_url"])
    assert raw.headers["content-type"].startswith("text/plain")
    assert raw.headers["content-security-policy"] == "sandbox"

    for url, delete_url in [
        (stable, f"{_API}/pages/{stable.split('/')[2]}"),
        (f"/a/{artifact['id']}/", f"{_API}/files/{artifact['id']}"),
    ]:
        slash = read(client, url[:-1] + "?secret=discard")
        assert slash.status_code == 302 and slash.headers["location"] == url
        redirect = read(
            client, url, "HEAD", Origin="null", Referer="https://other.test/"
        )
        assert redirect.status_code == 302 and redirect.content == b""
        assert redirect.headers["cache-control"] == "no-store"
        assert "access-control-allow-origin" not in redirect.headers
        cap = redirect.headers["location"]
        assert len(cap) == 47 and cap.startswith("/s/") and cap.endswith("/")
        assert read(client, cap, Origin="https://other.test").status_code == 200
        assert client.get(cap).status_code == 404
        assert client.delete(delete_url).status_code == 204
        revoked = read(client, cap)
        absent = read(client, f"/s/{'C' * 43}/")
        assert (
            revoked.status_code
            == absent.status_code
            == read(client, url).status_code
            == 404
        )
        assert (
            revoked.headers == absent.headers
            and revoked.content == absent.content == b"Not found"
        )
        assert "access-control-allow-origin" not in revoked.headers
        assert cap not in revoked.text and "location" not in revoked.headers
    assert client.get(artifact["raw_url"]).status_code == 404


def test_exact_assets_path_and_http_semantics(client, caplog, monkeypatch):
    cap = read(client, publish(client)).headers["location"]
    for path in ("", "doc.htm", "dir/index.html"):
        doc = read(client, cap + path)
        assert doc.status_code == 200
        assert doc.headers["content-type"] == "text/html"
        assert doc.headers["content-disposition"] == "inline"
        assert doc.headers["cross-origin-resource-policy"] == "cross-origin"
        assert doc.headers["cache-control"] == "no-cache"
        assert "access-control-allow-origin" not in doc.headers
    for invalid in (
        "dir/",
        "/index.html",
        "dir//index.html",
        "dir%2Findex.html",
        "dir%5cindex.html",
        "%2e/index.html",
        "dir/%2e%2e/index.html",
        "%2569ndex.html",
        "dir/cafe%CC%81.js",
        "%FF",
        "%00",
        "%",
        "%GG",
    ):
        assert read(client, cap + invalid).status_code == 404, invalid
    for path in (cap[:-1], "/s/", "/artifacts/api/pages", "/api/services", "/"):
        assert read(client, path).status_code == 404
    for method in ("POST", "PATCH", "DELETE", "OPTIONS"):
        rejected = read(client, cap, method, Origin="null")
        assert rejected.status_code == 405 and rejected.headers["allow"] == "GET, HEAD"
        assert "access-control-allow-origin" not in rejected.headers

    asset = cap + "dir/caf%C3%A9.js"
    full = read(client, asset)
    assert full.content == b"abcdef"
    assert full.headers["content-type"] == "text/javascript"
    assert full.headers["etag"] == f'"{sha256(full.content).hexdigest()}"'
    assert full.headers["cache-control"] == "public, max-age=31536000, immutable"
    assert full.headers["access-control-allow-origin"] == "null"
    assert full.headers["vary"] == "Origin"
    assert read(client, cap + "data.map").headers["content-type"] == "application/json"
    assert (
        read(client, cap + "asset.unknown").headers["content-type"]
        == "application/octet-stream"
    )
    head = read(client, asset, "HEAD")
    assert head.headers == full.headers and not head.content
    partial = read(client, asset, Range="bytes=1-2")
    assert partial.status_code == 206 and partial.content == b"bc"
    assert partial.headers["content-range"] == "bytes 1-2/6"
    assert read(client, asset, Range="bytes=1-2,4-5").content == full.content
    not_modified = read(client, asset, **{"If-None-Match": f"W/{full.headers['etag']}"})
    assert not_modified.status_code == 304 and not not_modified.content
    for value, status in [("invalid", 400), ("bytes=9-10", 416)]:
        error = read(client, asset, Range=value)
        assert error.status_code == status
        assert "access-control-allow-origin" not in error.headers
        assert error.headers["cache-control"] == "no-cache"

    async def broken(*_):
        raise OSError(f"{cap} private-header")

    monkeypatch.setattr(SingleRangeFileResponse, "__call__", broken)
    failed = read(client, asset, Referer=f"https://pages.test{cap}")
    assert failed.status_code == 500 and failed.text == "Pages unavailable"
    assert "access-control-allow-origin" not in failed.headers
    assert cap not in caplog.text and "private-header" not in caplog.text


def test_deletion_revokes_new_reads_but_keeps_stream_pinned(client, monkeypatch):
    stable = publish(client)
    cap = read(client, stable).headers["location"]
    started, proceed = Event(), Event()
    original = SingleRangeFileResponse.__call__

    async def pause(self, *args):
        from anyio import to_thread

        started.set()
        assert await to_thread.run_sync(proceed.wait, 5)
        assert self.path.exists()
        await original(self, *args)

    monkeypatch.setattr(SingleRangeFileResponse, "__call__", pause)
    with ThreadPoolExecutor(max_workers=1) as executor:
        pending = executor.submit(read, client, cap + "dir/caf%C3%A9.js")
        try:
            assert started.wait(5)
            assert (
                client.delete(f"{_API}/pages/{stable.split('/')[2]}").status_code == 204
            )
            assert read(client, cap).status_code == 404
        finally:
            proceed.set()
        assert pending.result(timeout=5).content == b"abcdef"
