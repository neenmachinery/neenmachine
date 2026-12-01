import json
import re

from nm_svc_dashboard.app import PWA_DIR, SERVICE_WORKER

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
    for path in shell:
        if path != "/_nm/base.css":
            assert (PWA_DIR / path.removeprefix("/pwa/")).is_file(), path
    # Only allowlisted requests reach the cache; no runtime cache.put of responses.
    assert "cache.put" not in SERVICE_WORKER and ".put(" not in SERVICE_WORKER
