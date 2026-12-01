import json
import re
from pathlib import Path

PUBLIC = Path(__file__).resolve().parents[3] / "web" / "public"


def test_service_worker_caches_only_static_shell():
    worker = (PUBLIC / "sw.js").read_text()
    match = re.search(r"const SHELL = (\[.*?\]);", worker, re.DOTALL)
    assert match, "sw.js must declare its cache allowlist as `const SHELL = [...]`"
    shell = json.loads(match[1])
    for path in shell:
        assert re.fullmatch(r"/pwa/[a-z0-9-]+\.png", path), path
        assert (PUBLIC / path.removeprefix("/")).is_file(), path
    # Only allowlisted requests reach the cache; no runtime cache.put of responses.
    assert ".put(" not in worker
