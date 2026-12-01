import json
import re

from fastapi.testclient import TestClient
from nm_svc_dashboard.app import SERVICE_WORKER, app

STATIC_SUFFIXES = (".css", ".png", ".webmanifest")
PRIVATE_MARKERS = ("/api", "/healthz", ".html", ".wav", ".mp3")


def test_service_worker_caches_only_static_shell():
    match = re.search(r"const SHELL = (\[.*?\]);", SERVICE_WORKER, re.DOTALL)
    assert match, "sw.js must declare its cache allowlist as `const SHELL = [...]`"
    shell = json.loads(match[1])
    assert "__VERSION__" not in SERVICE_WORKER, "the cache name must be versioned"
    for path in shell:
        assert path.startswith(("/_nm/", "/pwa/")), f"{path} is not a shell asset"
        assert path.endswith(STATIC_SUFFIXES), f"{path} is not a static file"
        assert not any(marker in path for marker in PRIVATE_MARKERS), path
    # Every cached asset exists, so install cannot fail on a stale allowlist.
    with TestClient(app) as client:
        for path in shell:
            assert client.get(path).status_code == 200, path
        worker = client.get("/sw.js")
    assert worker.headers["content-type"].startswith("text/javascript")
    # Only allowlisted requests reach the cache; no runtime cache.put of responses.
    assert "cache.put" not in SERVICE_WORKER and ".put(" not in SERVICE_WORKER
