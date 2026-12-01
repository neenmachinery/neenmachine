import plistlib
from pathlib import Path

from nm_core.manifest import Manifest
from nm_platform.render import agent_plist, caddyfile, service_args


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
    job = plistlib.loads(
        agent_plist(service.name, service_args(repo, service), repo, logs, {})
    )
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
