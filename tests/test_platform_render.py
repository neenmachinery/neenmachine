import os
import plistlib
import subprocess
import sys
from pathlib import Path

from nm_core.manifest import Manifest
from nm_platform.cli import Jobs
from nm_platform.render import caddyfile, service_plist
from nm_platform.scaffold import create


def test_scaffold_generates_formatted_app(tmp_path):
    directory = tmp_path / "sample-app"
    create(directory, "sample-app", 8103, [])
    source = directory / "src/nm_svc_sample_app/app.py"
    result = subprocess.run(
        [sys.executable, "-m", "ruff", "format", "--check", str(source)],
        check=False,
        capture_output=True,
        text=True,
        timeout=10,
    )
    assert result.returncode == 0, result.stdout + result.stderr


def manifest(name: str, route: str, port: int) -> Manifest:
    return Manifest(name, route, port, Path("services") / name)


def test_gateway_matches_full_prefix_before_dashboard():
    config = caddyfile(
        [
            manifest("dashboard", "/", 8100),
            manifest("tts", "/tts", 8101),
            manifest("ttsx", "/ttsx", 8102),
            manifest("tts-admin", "/tts/admin", 8103),
        ],
        8080,
    )
    assert config.startswith(
        "{\n\tauto_https off\n\tadmin 127.0.0.1:2019\n}\n\n"
        "http://127.0.0.1:8080 {\n\tbind 127.0.0.1\n\troute {\n"
    )
    routes = [
        "path /tts/admin /tts/admin/*",
        "path /ttsx /ttsx/*",
        "path /tts /tts/*",
        "handle {\n\t\t\treverse_proxy 127.0.0.1:8100",
    ]
    offsets = [config.index(route) for route in routes]
    assert offsets == sorted(offsets)
    for index, port in enumerate((8103, 8102, 8101)):
        assert (
            f"handle @service{index} {{\n\t\t\treverse_proxy 127.0.0.1:{port}" in config
        )
    for directive in ("0.0.0.0", "handle_path", "strip_prefix", "rewrite", "header_up"):
        assert directive not in config


def test_gateway_without_dashboard_returns_not_found():
    config = caddyfile([], 8180)
    assert "http://127.0.0.1:8180 {" in config
    assert 'respond "Not found" 404' in config
    assert "reverse_proxy" not in config


def test_service_agent_uses_repo_python_and_loopback(tmp_path):
    repo, logs = tmp_path / "repo", tmp_path / "logs"
    service = manifest("tts-admin", "/tts/admin", 8103)
    data = tmp_path / "data"
    exported = {
        "PATH": "/example/bin:/usr/bin",
        "NM_TZ": "UTC",
        "NM_EXAMPLE_SETTING": "enabled",
        "NM_HOME": "~/repo",
        "NM_LOG_DIR": "~/logs",
        "NM_DATA_DIR": "~/data",
        "SECRET_X": "not-for-launchd",
    }
    job = plistlib.loads(service_plist(service, repo, logs, data, repo, exported))
    assert job["EnvironmentVariables"] == {
        "PATH": exported["PATH"],
        "NM_TZ": "UTC",
        "NM_EXAMPLE_SETTING": "enabled",
        "NM_HOME": str(repo),
        "NM_LOG_DIR": str(logs),
        "NM_DATA_DIR": str(data),
    }
    assert job["Label"] == "dev.neenmachine.tts-admin"
    assert job["ProgramArguments"] == [
        str(repo / ".venv/bin/python"),
        "-m",
        "uvicorn",
        "nm_svc_tts_admin.app:app",
        "--host",
        "127.0.0.1",
        "--port",
        "8103",
    ]
    assert job["WorkingDirectory"] == str(repo)
    assert job["RunAtLoad"] is True
    assert job["KeepAlive"] is True
    assert job["ThrottleInterval"] > 0
    assert job["StandardOutPath"] == str(logs / "tts-admin.out.log")
    assert job["StandardErrorPath"] == str(logs / "tts-admin.err.log")


def test_jobs_up_restarts_unchanged_running_service(tmp_path, monkeypatch):
    calls = []

    def record(*args, **kwargs):
        calls.append(args)

    monkeypatch.setattr(Jobs, "call", staticmethod(record))
    jobs = Jobs(tmp_path)
    calls.clear()  # Ignore the constructor's GUI domain check.
    label = "dev.neenmachine.example"
    path = tmp_path / f"{label}.plist"
    content = plistlib.dumps({"Label": label})
    path.write_bytes(content)

    jobs.up("example", path, "running", content)

    assert calls == [("kickstart", "-k", f"gui/{os.getuid()}/{label}")]
