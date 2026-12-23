import io
import json
import os
import plistlib
import subprocess
import sys
import threading
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest
from nm_core.manifest import LOOPBACK
from nm_core.pages import isolation_headers
from nm_platform import cli
from nm_platform.doctor import exposed_listeners
from nm_platform.render import service_args

HOST = "host.example.invalid"
ORIGIN = f"https://{HOST}:10000"


def serve_status():
    return {
        "TCP": {str(port): {"HTTPS": True} for port in (443, 10000)},
        "Web": {
            f"{HOST}:{port}": {
                "Handlers": {"/": {"Proxy": f"http://127.0.0.1:{target}"}}
            }
            for port, target in ((443, 8080), (10000, 8181))
        },
    }


def adapted_caddy(bind="127.0.0.1"):
    csp = isolation_headers(ORIGIN, f"https://{HOST}")["Content-Security-Policy"]
    routes = [
        {
            "handle": [
                {
                    "routes": [
                        {
                            "handle": [
                                {
                                    "response": {
                                        "set": {"Content-Security-Policy": [csp]}
                                    }
                                }
                            ]
                        }
                    ]
                }
            ]
        }
    ]
    return {
        "admin": {"disabled": True},
        "apps": {
            "http": {
                "servers": {
                    "srv0": {
                        "listen": [f"{bind}:8080"],
                        "automatic_https": {"disable": True},
                    },
                    "pages": {
                        "listen": ["127.0.0.1:8181"],
                        "automatic_https": {"disable": True},
                        "routes": routes,
                        "errors": {"routes": routes},
                    },
                }
            }
        },
    }


# Recorded `netstat -anv -p tcp` rows (macOS 26); addresses are documentation values.
NETSTAT_HEADER = """Active Internet connections (including servers)
Proto Recv-Q Send-Q  Local Address          Foreign Address        (state)          rxbytes      txbytes  rhiwat  shiwat          process:pid    state  options           gencnt    flags   flags1 usecnt rtncnt fltrs
"""


def netstat_row(proto, local, process):
    return (
        f"{proto}       0      0  {local:<22} *.*                    LISTEN"
        f"                 0            0  131072  131072 {process:>20}  00100"
        " 00000006 0000000000f5b0d9 00000000 00000800      1      0 000000"
    )


@pytest.fixture(autouse=True)
def loopback_listeners(monkeypatch):
    table = NETSTAT_HEADER + netstat_row("tcp4", "127.0.0.1.8080", "caddy:1")
    monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: table)


@pytest.mark.parametrize(
    ("proto", "local", "process", "offender"),
    [
        ("tcp4", "127.0.0.1.8080", "caddy:42541", None),
        ("tcp6", "::1.2019", "caddy:42541", None),
        ("tcp4", "*.8080", "caddy:4715", "not loopback: pid 4715 caddy *:8080"),
        (
            "tcp46",
            "*.8102",
            "python3.14:3618",
            "not loopback: pid 3618 python3.14 *:8102",
        ),
        (
            "tcp4",
            "100.64.0.7.8080",
            "caddy:9",
            "not loopback: pid 9 caddy 100.64.0.7:8080",
        ),
        (
            "tcp4",
            "192.168.1.20.2019",
            "caddy:9",
            "not loopback: pid 9 caddy 192.168.1.20:2019",
        ),
        (
            "tcp6",
            "fd7a:115c:a1e0::.8102",
            "Google Chrome H:7",
            "not loopback: pid 7 Google Chrome H [fd7a:115c:a1e0::]:8102",
        ),
        ("tcp6", "*.443", "io.tailscale.ipn:2498", None),
        ("tcp4", "100.64.0.7.10000", "io.tailscale.ipn:2498", None),
        ("tcp4", f"{LOOPBACK}.8080", "io.tailscale.ipn:2498", None),
        (
            "tcp4",
            "*.8080",
            "io.tailscale.ipn:2498",
            "not loopback: pid 2498 io.tailscale.ipn *:8080",
        ),
        ("tcp4", "*.3283", "ARDAgent:68236", None),
        (
            "tcp4",
            "127.0.0.2.8080",
            "caddy:9",
            "not loopback: pid 9 caddy 127.0.0.2:8080",
        ),
    ],
)
def test_exposed_listeners(proto, local, process, offender):
    table = NETSTAT_HEADER + netstat_row(proto, local, process) + "\n"
    ports = {443, 10000, 8080, 2019, 8102}
    assert exposed_listeners(table, ports) == ([offender] if offender else [])


def test_exposed_listeners_ignore_tailscale_internal_ports():
    tailscale = "io.tailscale.ipn:2498"
    table = NETSTAT_HEADER + "\n".join(
        (
            netstat_row("tcp6", "*.443", tailscale),
            netstat_row("tcp4", "*.10000", tailscale),
            netstat_row("tcp4", "*.35215", tailscale),
            netstat_row("tcp6", "*.37356", tailscale),
            netstat_row("tcp4", f"{LOOPBACK}.49472", tailscale),
            netstat_row("tcp4", "*.8102", "python3.14:3618"),
        )
    )
    assert exposed_listeners(table, {443, 10000, 8102}) == [
        "not loopback: pid 3618 python3.14 *:8102"
    ]


@pytest.mark.parametrize(
    "table",
    [
        "",
        NETSTAT_HEADER,
        NETSTAT_HEADER + "tcp4  127.0.0.1.8080  *.*  LISTEN  caddy:1\n",
    ],
)
def test_exposed_listeners_fails_closed_without_rows(table):
    with pytest.raises(ValueError, match="could not parse any TCP listener"):
        exposed_listeners(table, {8080})


def artifacts_fixture(repo):
    service = repo / "services/artifacts"
    service.mkdir(parents=True)
    (service / "service.toml").write_text(
        'name = "artifacts"\nroute = "/artifacts"\nport = 8102\n'
    )
    return cli.discover(repo)[0]


def serve_env(monkeypatch):
    for key in (
        "NM_GATEWAY_PORT",
        "NM_PAGES_ORIGIN",
        "NM_PAGES_PORT",
    ):
        monkeypatch.delenv(key, raising=False)
    return f"NM_PAGES_ORIGIN={ORIGIN}\nNM_PAGES_PORT=8181\n"


@pytest.mark.parametrize(
    ("mode", "github", "funnel", "bind", "host", "loaded", "message"),
    [
        (0o600, False, False, "127.0.0.1", "127.0.0.1", True, "Funnel off"),
        (0o600, True, False, "127.0.0.1", "127.0.0.1", True, "github: not logged in"),
        (0o644, False, False, "127.0.0.1", "127.0.0.1", True, "unsafe mode 0644"),
        (0o600, False, True, "127.0.0.1", "127.0.0.1", True, "Funnel enabled"),
        (
            0o600,
            False,
            False,
            "0.0.0.0",
            "127.0.0.1",
            True,
            "Caddy listeners: not loopback only",
        ),
        (
            0o600,
            False,
            False,
            "127.0.0.1",
            "0.0.0.0",
            True,
            "hello listener: unexpected launch arguments",
        ),
        (0o600, False, False, "127.0.0.1", "127.0.0.1", False, "hello job: not loaded"),
    ],
)
def test_doctor_reports_problems_without_values(
    mode, github, funnel, bind, host, loaded, message, monkeypatch, tmp_path, capsys
):
    monkeypatch.setattr(cli, "REPO", tmp_path)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    monkeypatch.setenv("NM_HOME", str(tmp_path))
    for key in ("PRESENT_KEY", "OTHER_KEY", "NM_TAILSCALE", "NM_GITHUB_REPOS"):
        monkeypatch.setenv(key, "")
        monkeypatch.delenv(key)
    env = tmp_path / ".env"
    env.write_text(
        "PRESENT_KEY=dummy-value-never-printed\nNM_TAILSCALE=/example/Tailscale\n"
        "OTHER_KEY=other-dummy-value\n"
        + serve_env(monkeypatch)
        + ("NM_GITHUB_REPOS=example/dummy-repo\n" if github else "")
    )
    env.chmod(mode)
    service = tmp_path / "services/hello"
    service.mkdir(parents=True)
    (service / "service.toml").write_text(
        'name = "hello"\nroute = "/hello"\nport = 8101\nsecrets = ["PRESENT_KEY", "OTHER_KEY"]\n'
    )
    config = tmp_path / ".nm/Caddyfile"
    args = service_args(tmp_path, cli.discover(tmp_path)[0])
    artifacts = artifacts_fixture(tmp_path)
    args[5] = host
    for name, command_args in {
        "hello": args,
        "artifacts": service_args(tmp_path, artifacts),
        "caddy": ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"],
    }.items():
        (tmp_path / f"{name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": command_args})
        )

    def inspect(name):
        return (
            tmp_path / f"{name}.plist",
            "running" if loaded or name != "hello" else None,
        )

    class Jobs:
        def __init__(self, _agents):
            self.inspect = inspect

    monkeypatch.setattr(cli, "Jobs", Jobs)
    commands = []

    probes = []
    gh_env = {
        "PATH": "/example/bin",
        "HOME": str(tmp_path),
        "GH_CONFIG_DIR": str(tmp_path / "gh"),
        "GH_TOKEN": "dummy-gh-token",
    }
    for key in (
        "GH_HOST",
        "GITHUB_TOKEN",
        "GH_ENTERPRISE_TOKEN",
        "GITHUB_ENTERPRISE_TOKEN",
        "XDG_CONFIG_HOME",
        "XDG_RUNTIME_DIR",
        "DBUS_SESSION_BUS_ADDRESS",
    ):
        monkeypatch.delenv(key, raising=False)
    for key, value in gh_env.items():
        monkeypatch.setenv(key, value)
    monkeypatch.setenv("GH_DEBUG", "api")  # must not reach gh

    def auth_required(command, env, *, timeout):
        probes.append((command, env))
        return 4, b""

    monkeypatch.setattr("nm_core.github._read_cli", auth_required)

    def execute(command, **kwargs):
        commands.append(command)
        if command[0] == "caddy":
            data = adapted_caddy(bind)
        else:
            data = serve_status()
            data["AllowFunnel"] = {f"{HOST}:443": False}
            if funnel:
                data["Foreground"] = {"session": {"AllowFunnel": {f"{HOST}:443": True}}}
        return subprocess.CompletedProcess(
            command, 0, stdout=json.dumps(data), stderr="dummy-stderr"
        )

    monkeypatch.setattr(cli.subprocess, "run", execute)
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )
    monkeypatch.setattr(sys, "argv", ["nm", "doctor"])
    assert cli.main() == (0 if message == "Funnel off" else 1)
    output = capsys.readouterr()
    assert "PRESENT_KEY" not in os.environ
    assert message in output.out
    assert f"github: {'not logged in' if github else 'not configured'}" in output.out
    assert "hello secret PRESENT_KEY: present" in output.out
    assert "hello secret OTHER_KEY: present" in output.out
    assert "dummy-" not in output.out + output.err
    assert "host.example.invalid" not in output.out
    expected = (
        ("gh", "api", "--method", "GET", "--include", "--", "user"),
        dict(
            gh_env,
            GH_NO_UPDATE_NOTIFIER="1",
            GH_PROMPT_DISABLED="1",
            GH_NO_EXTENSION_UPDATE_NOTIFIER="1",
            GH_TELEMETRY="0",
        ),
    )
    assert probes == ([expected] if github else [])
    assert commands == [
        ("caddy", "adapt", "--config", str(config), "--adapter", "caddyfile"),
        ("/example/Tailscale", "serve", "status", "--json"),
    ]


@pytest.mark.parametrize(
    ("shell", "deployed", "dotenv", "expected"),
    [
        pytest.param("dummy-shell", {}, "", "missing", id="shell-only"),
        pytest.param(None, {"NM_KEY": "dummy-plist"}, "", "present", id="plist-only"),
        pytest.param(
            None, {"NM_KEY": ""}, "NM_KEY=dummy-file\n", "missing", id="empty-override"
        ),
        pytest.param("dummy-shell", None, "NM_KEY=dummy-file\n", None, id="no-plist"),
    ],
)
def test_doctor_uses_service_environment(
    shell, deployed, dotenv, expected, monkeypatch, tmp_path, capsys
):
    monkeypatch.delenv("NM_KEY", raising=False)
    if shell is not None:
        monkeypatch.setenv("NM_KEY", shell)
    (tmp_path / ".env").write_text(dotenv)
    (tmp_path / ".env").chmod(0o600)
    service_dir = tmp_path / "services/hello"
    service_dir.mkdir(parents=True)
    (service_dir / "service.toml").write_text(
        'name = "hello"\nroute = "/hello"\nport = 8101\nsecrets = ["NM_KEY"]\n'
    )
    service = cli.discover(tmp_path)[0]
    plist = tmp_path / "hello.plist"
    if deployed is not None:
        plist.write_bytes(
            plistlib.dumps(
                {
                    "ProgramArguments": service_args(tmp_path, service),
                    "EnvironmentVariables": deployed,
                }
            )
        )

    monkeypatch.setattr("nm_platform.doctor._read_json", lambda *_: {})
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    cli.doctor(
        tmp_path,
        tmp_path,
        {"hello": service},
        tmp_path / "Caddyfile",
        lambda: lambda name: (tmp_path / f"{name}.plist", None),
    )
    output = capsys.readouterr()
    assert "dummy-" not in output.out + output.err
    if expected is None:
        assert "hello launchd config: plist not installed" in output.out
        assert "hello secret NM_KEY" not in output.out
    else:
        assert f"hello secret NM_KEY: {expected}" in output.out


@pytest.mark.parametrize(
    ("root_state", "code", "device"),
    [
        ("absent", 1, None),
        ("file", 1, None),
        ("same", 0, "same device"),
        ("different", 0, "different devices"),
        (None, 0, None),
    ],
)
def test_doctor_checks_artifacts_root(
    root_state, code, device, monkeypatch, tmp_path, capsys
):
    root = tmp_path / "private-blob-root"
    data = tmp_path / "private-data-dir"
    data.mkdir()
    for key in ("NM_ARTIFACTS_DIR", "NM_DATA_DIR"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    env = tmp_path / ".env"
    configured_root = root / "absent" if root_state == "different" else root
    env.write_text(
        serve_env(monkeypatch)
        + f'NM_DATA_DIR="{data}"\n'
        + (f'NM_ARTIFACTS_DIR="{configured_root}"\n' if root_state else "")
    )
    env.chmod(0o600)
    if root_state == "file":
        root.touch()
    elif device:
        root.mkdir()
    if root_state == "different":
        monkeypatch.setenv("NM_ARTIFACTS_DIR", str(root))
        real_stat = Path.stat

        def stat(path, **kwargs):
            result = real_stat(path, **kwargs)
            if path == root:
                return SimpleNamespace(
                    st_mode=result.st_mode, st_dev=data.stat().st_dev + 1
                )
            return result

        monkeypatch.setattr(Path, "stat", stat)

    config = tmp_path / "Caddyfile"
    job = tmp_path / "caddy.plist"
    args = ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"]
    job.write_bytes(plistlib.dumps({"ProgramArguments": args}))
    artifacts = artifacts_fixture(tmp_path)
    (tmp_path / "artifacts.plist").write_bytes(
        plistlib.dumps(
            {
                "ProgramArguments": service_args(tmp_path, artifacts),
            }
        )
    )
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else serve_status(),
    )
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )
    result = cli.doctor(
        tmp_path,
        tmp_path,
        {"artifacts": artifacts},
        config,
        lambda: lambda name: (tmp_path / f"{name}.plist", "running"),
    )
    output = capsys.readouterr()
    assert result == code
    assert str(root) not in output.out + output.err
    assert str(data) not in output.out + output.err
    if root_state:
        message = "directory exists" if not code else "expected an existing directory"
        assert f"NM_ARTIFACTS_DIR: {message}" in output.out
    else:
        assert "NM_ARTIFACTS_DIR" not in output.out
    if device:
        assert f"artifact storage: {device}" in output.out
    if root_state == "absent":
        assert not root.exists()
    if root_state is None:
        assert not (data / "artifacts" / "blobs").exists()


@pytest.mark.parametrize(
    ("drift", "diagnostic"),
    [
        (None, "Serve HTTPS 10000 (pages): exact target"),
        ("backup stale", "stale (limit 36h)"),
        ("backup missing", "no complete backup sets yet"),
        ("gateway target", "Serve HTTPS 443 (gateway): missing or unexpected"),
        (
            "leftover 8443",
            "Serve entries: unexpected: TCP 8443, Web 8443; run bin/nm expose",
        ),
        ("pages target", "Serve HTTPS 10000 (pages): missing or unexpected"),
        ("pages host", "Serve HTTPS 10000 (pages): missing or unexpected"),
        ("pages extra mount", "Serve HTTPS 10000 (pages): missing or unexpected"),
        ("pages foreground", "Serve entries: unexpected: foreground session"),
        ("extra port", "Serve entries: unexpected: TCP 80, Web 80"),
        ("TCP forward", "Serve entries: unexpected: TCP 2019 forward"),
        ("forward on 443", "Serve entries: unexpected: TCP 443 forward"),
        ("service", "Serve entries: unexpected: Services svc:other"),
        ("Funnel elsewhere", "Serve status: Funnel enabled"),
        ("pages no TLS", "Serve HTTPS 10000 (pages): missing or unexpected"),
        ("reset", "Serve HTTPS 443 (gateway): missing or unexpected"),
        ("pages listener", "Caddy gateway and pages listeners: missing or unexpected"),
        ("pages policy", "Caddy pages origin: unexpected origin policy"),
        ("pages origin", "Serve configuration: NM_PAGES_ORIGIN"),
        ("launch origin", "artifacts launch NM_PAGES_ORIGIN: missing or differs"),
        ("Caddy launch", "Caddy launch arguments: do not use checked Caddyfile"),
        ("github rate limit", "github: rate limited (warning)"),
        ("exposed listener", "TCP listeners: not loopback: pid 4715 caddy *:8181"),
    ],
)
def test_doctor_checks_serve_and_launch_agreement(
    drift, diagnostic, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    env = tmp_path / ".env"
    env.write_text(serve_env(monkeypatch))
    env.chmod(0o600)
    artifacts = artifacts_fixture(tmp_path)
    config = tmp_path / "Caddyfile"
    status, caddy = serve_status(), adapted_caddy()
    servers = caddy["apps"]["http"]["servers"]
    web = status["Web"]
    pages_host = f"{HOST}:10000"
    if drift == "gateway target":
        web[f"{HOST}:443"]["Handlers"]["/"]["Proxy"] += "/not-root"
    elif drift == "leftover 8443":
        status["TCP"]["8443"] = {"HTTPS": True}
        web[f"{HOST}:8443"] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:5261"}}}
    elif drift == "pages target":
        web[pages_host]["Handlers"]["/"]["Proxy"] = "http://127.0.0.1:8080"
    elif drift == "pages host":
        web["other.example.invalid:10000"] = web.pop(pages_host)
    elif drift == "pages extra mount":
        web[pages_host]["Handlers"]["/other"] = {"Proxy": "http://127.0.0.1:8080"}
    elif drift == "pages foreground":
        status["Foreground"] = {"session": {"TCP": {"10000": {"HTTPS": True}}}}
    elif drift == "extra port":
        status["TCP"]["80"] = {"HTTP": True}
        web[f"{HOST}:80"] = {"Handlers": {"/": {"Proxy": "http://127.0.0.1:8100"}}}
    elif drift == "TCP forward":
        status["TCP"]["2019"] = {"TCPForward": "127.0.0.1:2019"}
    elif drift == "forward on 443":
        status["TCP"]["443"]["TCPForward"] = "127.0.0.1:8100"
    elif drift == "service":
        status["Services"] = {"svc:other": {"TCP": {"443": {"HTTPS": True}}}}
    elif drift == "Funnel elsewhere":
        status["AllowFunnel"] = {f"{HOST}:443": False, f"{HOST}:80": True}
    elif drift == "pages no TLS":
        status["TCP"]["10000"] = {"HTTP": True}
    elif drift == "reset":
        status.clear()
    elif drift == "pages listener":
        servers["pages"]["listen"] = ["0.0.0.0:8181"]
    elif drift == "pages policy":
        servers["pages"]["errors"] = {"routes": []}
    elif drift == "pages origin":
        monkeypatch.setenv("NM_PAGES_ORIGIN", f"https://{HOST}:8081")
    elif drift == "github rate limit":
        monkeypatch.setattr(
            "nm_platform.doctor.GitHub.credential_status", lambda _: "rate limited"
        )
    elif drift == "exposed listener":
        table = NETSTAT_HEADER + netstat_row("tcp4", "*.8181", "caddy:4715")
        monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: table)
    elif drift is None:
        # The retired upstream can keep running while Serve has only two mappings.
        table = NETSTAT_HEADER + netstat_row("tcp4", "127.0.0.1.5261", "uvicorn:6")
        monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: table)
    args = ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"]
    if drift == "Caddy launch":
        args[3] = str(tmp_path / "other-caddyfile")
    (tmp_path / "caddy.plist").write_bytes(plistlib.dumps({"ProgramArguments": args}))
    (tmp_path / "artifacts.plist").write_bytes(
        plistlib.dumps(
            {
                "ProgramArguments": service_args(tmp_path, artifacts),
                "EnvironmentVariables": {
                    "NM_PAGES_ORIGIN": "https://old.example.invalid:10000"
                }
                if drift == "launch origin"
                else {},
            }
        )
    )
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: caddy if args[0] == "caddy" else status,
    )
    monkeypatch.setenv("NM_BACKUP_DIR", "/backup-ssd/snapshots")

    def latest_backup(data, destination):
        assert data == Path(os.environ["NM_DATA_DIR"])
        assert destination == "/backup-ssd/snapshots"
        if drift == "backup missing":
            raise ValueError("no complete backup sets yet")
        return datetime.now(UTC) - timedelta(
            hours=37 if drift == "backup stale" else 24
        )

    monkeypatch.setattr("nm_platform.doctor.latest_backup", latest_backup)
    failed: list[str] = []
    assert cli.doctor(
        tmp_path,
        tmp_path,
        {"artifacts": artifacts},
        config,
        lambda: lambda name: (tmp_path / f"{name}.plist", "running"),
        failed,
    ) == (0 if drift in {None, "github rate limit"} else 1)
    output = capsys.readouterr().out
    assert diagnostic in output
    # Exactly the subjects of the failing lines, without their details.
    assert bool(failed) == (drift not in {None, "github rate limit"})
    assert all(f"\n{name}: " in f"\n{output}" for name in failed)
    if drift is None:
        assert "(24.0h old)" in output
    if drift == "reset":
        assert "Serve HTTPS 10000 (pages): missing or unexpected" in output


def test_agent_doctor_requires_main_features_and_two_controller_cap():
    from nm_core.agent import FEATURES, MAIN_FEATURES
    from nm_platform import agent_status

    pin = "a" * 40
    status = {
        "engine": "ready",
        "zeta_revision": pin,
        "protocol_version": "1.2",
        "capabilities": [*FEATURES, *MAIN_FEATURES],
        "resident": {
            "controllers": 2,
            "controller_limit": 2,
            "sessions": 1,
            "session_limit": 1,
        },
        "limits": {"daily": {"request_limit": 200, "token_limit": 5_000_000}},
    }
    assert all(value for _, value in agent_status.checks(status, pin))
    assert "controllers 2/2; residents 1/1" in agent_status.describe(status)
    status["channels"] = {
        "imessage": {"state": "degraded", "reason": "private sentinel"}
    }
    before = agent_status.describe(status)
    assert "imessage: degraded" in before and "private sentinel" not in before
    assert all(value for _, value in agent_status.checks(status, pin))
    status["channels"]["imessage"]["state"] = "private sentinel"
    after = agent_status.describe(status)
    assert "imessage: unknown" in after and "private sentinel" not in after
    status["capabilities"].remove("idempotent_new_session_v1")
    assert dict(agent_status.checks(status, pin))["required capabilities"] is False


def funnel_status():
    """`serve status --json` after expose with the agent: Funnel with set-path."""
    status = serve_status()
    status["TCP"]["8443"] = {"HTTPS": True}
    status["Web"][f"{HOST}:8443"] = {
        "Handlers": {"/webhooks/linq": {"Proxy": "http://127.0.0.1:8082/webhooks/linq"}}
    }
    status["AllowFunnel"] = {f"{HOST}:8443": True}
    return status


@pytest.mark.parametrize(
    ("drift", "diagnostic"),
    [
        (None, "Serve status: Funnel only on HTTPS 8443 (agent webhook)"),
        ("funnel on 443", "Serve status: Funnel missing or not only on HTTPS 8443"),
        ("funnel on 10000", "Serve status: Funnel missing or not only on HTTPS 8443"),
        ("funnel extra key", "Serve status: Funnel missing or not only on HTTPS 8443"),
        ("funnel foreground", "Serve status: Funnel missing or not only on HTTPS 8443"),
        ("missing funnel", "Serve status: Funnel missing or not only on HTTPS 8443"),
        ("missing mapping", "Serve HTTPS 8443 (agent webhook): missing or unexpected"),
        ("extra path", "Serve HTTPS 8443 (agent webhook): missing or unexpected"),
        ("root path", "Serve HTTPS 8443 (agent webhook): missing or unexpected"),
        ("wrong target", "Serve HTTPS 8443 (agent webhook): missing or unexpected"),
        ("wrong path", "Serve HTTPS 8443 (agent webhook): missing or unexpected"),
        ("TCP forward", "Serve entries: unexpected: TCP 8443 forward"),
        ("exposed webhook", "TCP listeners: not loopback: pid 6 python3.14 *:8082"),
    ],
)
def test_doctor_allows_only_the_webhook_funnel(
    drift, diagnostic, monkeypatch, tmp_path, capsys
):
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    monkeypatch.delenv("NM_AGENT_WEBHOOK_PORT", raising=False)
    monkeypatch.delenv("LINQ_WEBHOOK_SECRET", raising=False)
    env = tmp_path / ".env"
    env.write_text(serve_env(monkeypatch) + "LINQ_WEBHOOK_SECRET=dummy-secret\n")
    env.chmod(0o600)
    artifacts = artifacts_fixture(tmp_path)
    service = tmp_path / "services/agent"
    service.mkdir(parents=True)
    (service / "service.toml").write_text(
        'name = "agent"\nroute = "/agent"\nport = 8107\n'
    )
    agent = next(m for m in cli.discover(tmp_path) if m.name == "agent")
    config = tmp_path / "Caddyfile"
    args = ["caddy", "run", "--config", str(config), "--adapter", "caddyfile"]
    (tmp_path / "caddy.plist").write_bytes(plistlib.dumps({"ProgramArguments": args}))
    for manifest in (artifacts, agent):
        (tmp_path / f"{manifest.name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": service_args(tmp_path, manifest)})
        )
    status = funnel_status()
    funnel, web = status["AllowFunnel"], status["Web"]
    handlers = web[f"{HOST}:8443"]["Handlers"]
    if drift == "funnel on 443":
        funnel[f"{HOST}:443"] = True
    elif drift == "funnel on 10000":
        funnel[f"{HOST}:10000"] = True
    elif drift == "funnel extra key":
        funnel[f"{HOST}:443"] = False
    elif drift == "funnel foreground":
        status["Foreground"] = {"session": {"AllowFunnel": {f"{HOST}:8443": True}}}
    elif drift == "missing funnel":
        del status["AllowFunnel"]
    elif drift == "missing mapping":
        del status["TCP"]["8443"], web[f"{HOST}:8443"]
    elif drift == "extra path":
        handlers["/other"] = {"Proxy": "http://127.0.0.1:8082/other"}
    elif drift == "root path":
        handlers["/"] = {"Proxy": "http://127.0.0.1:8080"}
    elif drift == "wrong target":
        handlers["/webhooks/linq"]["Proxy"] = "http://127.0.0.1:8080/webhooks/linq"
    elif drift == "wrong path":
        handlers["/webhooks/linq"]["Proxy"] = "http://127.0.0.1:8082"
    elif drift == "TCP forward":
        status["TCP"]["8443"]["TCPForward"] = "127.0.0.1:8082"
    tailscale = "io.tailscale.ipn:2498"
    table = NETSTAT_HEADER + "\n".join(
        (
            netstat_row("tcp4", "127.0.0.1.8080", "caddy:1"),
            netstat_row("tcp6", "*.8443", tailscale),
            netstat_row(
                "tcp4",
                "*.8082" if drift == "exposed webhook" else "127.0.0.1.8082",
                "python3.14:6",
            ),
        )
    )
    monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: table)
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else status,
    )
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )
    result = cli.doctor(
        tmp_path,
        tmp_path,
        {"artifacts": artifacts, "agent": agent},
        config,
        lambda: lambda name: (tmp_path / f"{name}.plist", "running"),
    )
    output = capsys.readouterr().out
    assert diagnostic in output
    assert result == (0 if drift is None else 1), output
    assert "agent LINQ_WEBHOOK_SECRET: present (informational)" in output
    assert "dummy-secret" not in output


@pytest.mark.parametrize(
    ("scenario", "expected_rc", "expected_lines", "expected_failed"),
    [
        (
            "key_absent",
            1,
            (
                "documents key: key absent",
                "documents recovery: recovery not acknowledged",
                "documents self-test: key absent",
                "documents vault: key absent",
            ),
            [
                "documents key",
                "documents recovery",
                "documents self-test",
                "documents vault",
            ],
        ),
        (
            "keychain_locked",
            1,
            (
                "documents key: keychain locked",
                "documents recovery: acknowledged",
                "documents self-test: keychain locked",
                "documents vault: keychain locked",
            ),
            ["documents key", "documents self-test", "documents vault"],
        ),
        (
            "keychain_unavailable",
            1,
            (
                "documents key: keychain unavailable",
                "documents recovery: recovery not acknowledged",
                "documents self-test: keychain unavailable",
                "documents vault: keychain unavailable",
            ),
            [
                "documents key",
                "documents recovery",
                "documents self-test",
                "documents vault",
            ],
        ),
        (
            "recovery_not_acknowledged",
            1,
            (
                "documents key: present",
                "documents recovery: recovery not acknowledged",
                "documents self-test: recovery not acknowledged",
                "documents vault: recovery not acknowledged",
            ),
            ["documents recovery", "documents self-test", "documents vault"],
        ),
        (
            "self_test_failure",
            1,
            (
                "documents key: present",
                "documents recovery: acknowledged",
                "documents self-test: self-test failure",
                "documents vault: self-test failure",
            ),
            ["documents self-test", "documents vault"],
        ),
        (
            "ready",
            0,
            (
                "documents key: present",
                "documents recovery: acknowledged",
                "documents self-test: ok",
                "documents vault: ready",
            ),
            [],
        ),
    ],
)
def test_doctor_reports_documents_vault_states_without_secrets(
    scenario,
    expected_rc,
    expected_lines,
    expected_failed,
    monkeypatch,
    tmp_path,
    capsys,
):
    from nm_svc_documents import (
        DocumentStore,
        InMemoryKeyAdapter,
        UnsupportedPlatformKeyAdapter,
        encode_recovery_key,
        generate_master_key,
    )

    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    data_dir = tmp_path / "private-docs-data"
    data_dir.mkdir()
    monkeypatch.setenv("NM_DATA_DIR", str(data_dir))
    env = tmp_path / ".env"
    env.write_text(serve_env(monkeypatch))
    env.chmod(0o600)

    artifacts = artifacts_fixture(tmp_path)
    docs_dir = tmp_path / "services/documents"
    docs_dir.mkdir(parents=True)
    (docs_dir / "service.toml").write_text(
        'name = "documents"\nroute = "/documents"\nport = 8101\n'
    )
    documents = next(m for m in cli.discover(tmp_path) if m.name == "documents")
    config = tmp_path / "Caddyfile"
    (tmp_path / "caddy.plist").write_bytes(
        plistlib.dumps(
            {
                "ProgramArguments": [
                    "caddy",
                    "run",
                    "--config",
                    str(config),
                    "--adapter",
                    "caddyfile",
                ]
            }
        )
    )
    for manifest in (artifacts, documents):
        (tmp_path / f"{manifest.name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": service_args(tmp_path, manifest)})
        )

    db_path = data_dir / "documents" / "documents.db"
    raw_key = generate_master_key()
    recovery = encode_recovery_key(raw_key)
    wrong_key = generate_master_key()
    wrong_recovery = encode_recovery_key(wrong_key)
    doc_id = None

    if scenario == "key_absent":
        adapter = InMemoryKeyAdapter()
    elif scenario == "keychain_unavailable":
        adapter = UnsupportedPlatformKeyAdapter()
    elif scenario == "recovery_not_acknowledged":
        adapter = InMemoryKeyAdapter.from_key(raw_key)
    else:
        good_adapter = InMemoryKeyAdapter.from_key(raw_key)
        store = DocumentStore(key_adapter=good_adapter, db_path=db_path)
        store.initialize()
        store.acknowledge_recovery()
        receipt = store.ingest(
            b"%PDF-1.4\n% DOCTOR-SECRET-BODY-CANARY\n%%EOF\n",
            mime="application/pdf",
            source_kind="web",
            metadata={"display_name": "DOCTOR-CANARY-NAME"},
        )
        doc_id = receipt.id
        if scenario == "ready":
            adapter = good_adapter
        elif scenario == "keychain_locked":
            adapter = InMemoryKeyAdapter.unavailable("keychain_locked", present=True)
        elif scenario == "self_test_failure":
            adapter = InMemoryKeyAdapter.from_key(wrong_key)

    _patch_doctor_documents_helper(monkeypatch, adapter)
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else serve_status(),
    )
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )

    failed: list[str] = []
    result = cli.doctor(
        tmp_path,
        tmp_path,
        {"artifacts": artifacts, "documents": documents},
        config,
        lambda: lambda name: (tmp_path / f"{name}.plist", "running"),
        failed,
    )
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert result == expected_rc, combined
    assert failed == expected_failed
    for line in expected_lines:
        assert line in captured.out
    # Read-only doctor must never create documents.db when absent.
    if scenario in {"key_absent", "keychain_unavailable", "recovery_not_acknowledged"}:
        assert not db_path.exists()
    # Zero secret, recovery key, path, document id, or canary leakage.
    for forbidden in (
        recovery,
        raw_key.hex(),
        wrong_recovery,
        wrong_key.hex(),
        str(db_path),
        "private-docs-data",
        "DOCTOR-SECRET-BODY-CANARY",
        "DOCTOR-CANARY-NAME",
        *([] if doc_id is None else [doc_id]),
    ):
        assert forbidden not in combined


def test_doctor_json_documents_exposes_check_names_only(monkeypatch, tmp_path, capsys):
    from nm_svc_documents import (
        InMemoryKeyAdapter,
        encode_recovery_key,
        generate_master_key,
    )

    repo = tmp_path.resolve()
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: repo)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_DATA_DIR", str(repo / "data"))
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    env = repo / ".env"
    env.write_text(serve_env(monkeypatch))
    env.chmod(0o600)

    artifacts = artifacts_fixture(repo)
    docs_dir = repo / "services/documents"
    docs_dir.mkdir(parents=True)
    (docs_dir / "service.toml").write_text(
        'name = "documents"\nroute = "/documents"\nport = 8101\n'
    )
    documents = next(m for m in cli.discover(repo) if m.name == "documents")
    config = repo / ".nm/Caddyfile"
    config.parent.mkdir(parents=True, exist_ok=True)
    (repo / "caddy.plist").write_bytes(
        plistlib.dumps(
            {
                "ProgramArguments": [
                    "caddy",
                    "run",
                    "--config",
                    str(config),
                    "--adapter",
                    "caddyfile",
                ]
            }
        )
    )
    for manifest in (artifacts, documents):
        (repo / f"{manifest.name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": service_args(repo, manifest)})
        )

    class Jobs:
        def __init__(self, _agents):
            pass

        def inspect(self, name):
            return repo / f"{name}.plist", "running"

    raw_key = generate_master_key()
    recovery = encode_recovery_key(raw_key)
    monkeypatch.setattr(cli, "Jobs", Jobs)
    _patch_doctor_documents_helper(monkeypatch, InMemoryKeyAdapter.from_key(raw_key))
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else serve_status(),
    )
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )
    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == 1
    out = capsys.readouterr().out
    assert json.loads(out) == {
        "failed": ["documents recovery", "documents self-test", "documents vault"]
    }
    assert recovery not in out
    assert raw_key.hex() not in out


def _patch_doctor_documents_helper(monkeypatch, adapter):
    from nm_svc_documents.key_cli import run_cli

    class _DoctorPipeProcess:
        def __init__(self, argv: list[str]) -> None:
            self.returncode: int | None = None
            out_r, out_w = os.pipe()
            err_r, err_w = os.pipe()
            self.stdin = None
            self.stdout = os.fdopen(out_r, "rb", buffering=0)
            self.stderr = os.fdopen(err_r, "rb", buffering=0)
            self._done = threading.Event()

            def _worker() -> None:
                try:
                    with os.fdopen(out_w, "w", encoding="utf-8") as out_stream:
                        self.returncode = run_cli(
                            argv,
                            key_adapter=adapter,
                            stdin=io.StringIO(""),
                            stdout=out_stream,
                        )
                finally:
                    os.close(err_w)
                    if self.returncode is None:
                        self.returncode = 1
                    self._done.set()

            threading.Thread(target=_worker, daemon=True).start()

        def wait(self, timeout: float | None = None) -> int:
            if not self._done.wait(timeout=timeout):
                raise subprocess.TimeoutExpired(
                    ["nm_svc_documents.key_cli"], timeout or 0
                )
            assert self.returncode is not None
            return self.returncode

        def kill(self) -> None:
            pass

        def __enter__(self):
            return self

        def __exit__(self, *_exc):
            for stream in (self.stdout, self.stderr):
                try:
                    stream.close()
                except OSError:
                    pass
            self._done.wait(timeout=2)

    def fake_popen(args, **_kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        assert len(args) == 6
        assert args[4] == "doctor"
        return _DoctorPipeProcess(args[4:])

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)


@pytest.mark.parametrize(
    "script",
    [
        "import time; time.sleep(10)",
        "import sys; sys.stderr.write('DOCTOR_STDERR_CANARY_4411\\n'); sys.stderr.flush(); sys.exit(1)",
        "print('not-json')",
        'print(\'{"schema_version":1,"ok":true,"action":"doctor","checks":[{"subject":"documents key","good":true,"success":"DOCTOR_CANARY_VALUE","failure":""}]}\')',
    ],
    ids=["timeout", "nonzero", "malformed-json", "bad-schema"],
)
def test_doctor_documents_helper_failures_fail_closed_without_leak(
    monkeypatch, tmp_path, capsys, script
):
    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen[bytes]] = []

    def fake_popen(args, **kwargs):
        assert args[:4] == [sys.executable, "-I", "-m", "nm_svc_documents.key_cli"]
        assert args[4] == "doctor"
        proc = real_popen([sys.executable, "-I", "-c", script], **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(cli.documents_key.subprocess, "Popen", fake_popen)
    checks = cli.documents_key.doctor_checks(tmp_path / "data", timeout=0.3)
    captured = capsys.readouterr()
    assert checks == (
        ("documents key", False, "", "keychain unavailable"),
        ("documents recovery", False, "", "recovery not acknowledged"),
        ("documents self-test", False, "", "keychain unavailable"),
        ("documents vault", False, "", "keychain unavailable"),
    )
    rendered = f"{checks!r} {captured.out} {captured.err}"
    assert "DOCTOR_STDERR_CANARY_4411" not in rendered
    assert "DOCTOR_CANARY_VALUE" not in rendered
    assert len(spawned) == 1
    assert spawned[0].returncode is not None


def _seed_acknowledged_vault_for_doctor(
    db_path: Path, raw_key: bytes
) -> tuple[object, str]:
    from nm_svc_documents import DocumentStore, InMemoryKeyAdapter

    adapter = InMemoryKeyAdapter.from_key(raw_key)
    store = DocumentStore(key_adapter=adapter, db_path=db_path)
    store.initialize()
    store.acknowledge_recovery()
    receipt = store.ingest(
        b"%PDF-1.4\n% DOCTOR-MATRIX-BODY-CANARY-9102\n%%EOF\n",
        mime="application/pdf",
        source_kind="web",
        metadata={
            "display_name": "DOCTOR-MATRIX-NAME-CANARY-9102",
            "tags": ["doctor-tag-canary-9102"],
        },
    )
    return adapter, receipt.id


def _tamper_vault_db(db_path: Path, *, mode: str) -> None:
    import sqlite3
    from contextlib import closing

    with closing(sqlite3.connect(db_path)) as conn:
        if mode == "self_test_tampered":
            blob = bytes(
                conn.execute(
                    "SELECT self_test_ciphertext FROM vault_state WHERE singleton = 1"
                ).fetchone()[0]
            )
            flipped = bytes([blob[0] ^ 0xFF]) + blob[1:]
            conn.execute(
                "UPDATE vault_state SET self_test_ciphertext = ? WHERE singleton = 1",
                (flipped,),
            )
        elif mode == "vault_corrupted":
            conn.execute(
                "UPDATE vault_state SET recovery_acknowledged_at = NULL, "
                "self_test_nonce = NULL, self_test_ciphertext = NULL "
                "WHERE singleton = 1"
            )
        conn.commit()


def _build_documents_doctor_scenario(
    scenario: str, db_path: Path
) -> tuple[object, tuple[str, ...]]:
    from nm_svc_documents import (
        InMemoryKeyAdapter,
        encode_recovery_key,
        generate_master_key,
    )

    raw_key = generate_master_key()
    wrong_key = generate_master_key()
    canaries = [
        encode_recovery_key(raw_key),
        raw_key.hex(),
        encode_recovery_key(wrong_key),
        wrong_key.hex(),
        "DOCTOR-MATRIX-BODY-CANARY-9102",
        "DOCTOR-MATRIX-NAME-CANARY-9102",
        "doctor-tag-canary-9102",
    ]
    if scenario == "key_absent":
        return InMemoryKeyAdapter(), tuple(canaries)
    if scenario == "recovery_not_acknowledged":
        return InMemoryKeyAdapter.from_key(raw_key), tuple(canaries)

    good_adapter, doc_id = _seed_acknowledged_vault_for_doctor(db_path, raw_key)
    canaries.append(doc_id)
    if scenario == "key_absent_with_db":
        return InMemoryKeyAdapter(), tuple(canaries)
    if scenario == "keychain_locked":
        return InMemoryKeyAdapter.unavailable("keychain_locked", present=True), tuple(
            canaries
        )
    if scenario == "wrong_key":
        return InMemoryKeyAdapter.from_key(wrong_key), tuple(canaries)
    if scenario in {"self_test_tampered", "vault_corrupted"}:
        _tamper_vault_db(db_path, mode=scenario)
        return good_adapter, tuple(canaries)
    return good_adapter, tuple(canaries)


def _setup_documents_doctor_repo(
    monkeypatch, tmp_path: Path, *, backup_mode: str
) -> tuple[Path, Path]:
    repo = tmp_path.resolve()
    data_dir = repo / "private-docs-data-canary"
    backup_dir = repo / "private-backup-ssd-canary"
    data_dir.mkdir()
    backup_dir.mkdir()

    if backup_mode == "fresh":
        stamp = (datetime.now(UTC) - timedelta(hours=1)).strftime("%Y%m%dT%H%M%S.%fZ")
        (backup_dir / f"nm-backup-{stamp}").mkdir()
    elif backup_mode == "stale":
        stamp = (datetime.now(UTC) - timedelta(hours=37)).strftime("%Y%m%dT%H%M%S.%fZ")
        (backup_dir / f"nm-backup-{stamp}").mkdir()
    elif backup_mode == "missing":
        (backup_dir / ".pending-incomplete-set").mkdir()

    real_stat = Path.stat

    def _separate_device_stat(path: Path, *args, **kwargs):
        result = real_stat(path, *args, **kwargs)
        if path == data_dir:
            fields = list(result)
            fields[2] = real_stat(backup_dir).st_dev + 1
            return os.stat_result(fields)
        return result

    monkeypatch.setattr(Path, "stat", _separate_device_stat)
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: repo)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NM_BACKUP_DIR", str(backup_dir))
    monkeypatch.setenv("NM_GITHUB_REPOS", "")

    env = repo / ".env"
    env.write_text(serve_env(monkeypatch))
    env.chmod(0o600)

    artifacts = artifacts_fixture(repo)
    docs_dir = repo / "services/documents"
    docs_dir.mkdir(parents=True)
    (docs_dir / "service.toml").write_text(
        'name = "documents"\nroute = "/documents"\nport = 8101\n'
    )
    documents = next(m for m in cli.discover(repo) if m.name == "documents")
    config = repo / ".nm/Caddyfile"
    config.parent.mkdir(parents=True, exist_ok=True)
    (repo / "caddy.plist").write_bytes(
        plistlib.dumps(
            {
                "ProgramArguments": [
                    "caddy",
                    "run",
                    "--config",
                    str(config),
                    "--adapter",
                    "caddyfile",
                ]
            }
        )
    )
    for manifest in (artifacts, documents):
        (repo / f"{manifest.name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": service_args(repo, manifest)})
        )

    class _Jobs:
        def __init__(self, _agents):
            pass

        def inspect(self, name):
            return repo / f"{name}.plist", "running"

    monkeypatch.setattr(cli, "Jobs", _Jobs)
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else serve_status(),
    )
    return data_dir, backup_dir


@pytest.mark.parametrize(
    ("scenario", "backup_mode", "expected_rc", "expected_lines", "expected_failed"),
    [
        (
            "key_absent",
            "fresh",
            1,
            (
                "documents key: key absent",
                "documents recovery: recovery not acknowledged",
                "documents self-test: key absent",
                "documents vault: key absent",
            ),
            [
                "documents key",
                "documents recovery",
                "documents self-test",
                "documents vault",
            ],
        ),
        (
            "key_absent_with_db",
            "fresh",
            1,
            (
                "documents key: key absent",
                "documents recovery: acknowledged",
                "documents self-test: key absent",
                "documents vault: key absent",
            ),
            ["documents key", "documents self-test", "documents vault"],
        ),
        (
            "keychain_locked",
            "fresh",
            1,
            (
                "documents key: keychain locked",
                "documents recovery: acknowledged",
                "documents self-test: keychain locked",
                "documents vault: keychain locked",
            ),
            ["documents key", "documents self-test", "documents vault"],
        ),
        (
            "wrong_key",
            "fresh",
            1,
            (
                "documents key: present",
                "documents recovery: acknowledged",
                "documents self-test: self-test failure",
                "documents vault: self-test failure",
            ),
            ["documents self-test", "documents vault"],
        ),
        (
            "recovery_not_acknowledged",
            "fresh",
            1,
            (
                "documents key: present",
                "documents recovery: recovery not acknowledged",
                "documents self-test: recovery not acknowledged",
                "documents vault: recovery not acknowledged",
            ),
            ["documents recovery", "documents self-test", "documents vault"],
        ),
        (
            "self_test_tampered",
            "fresh",
            1,
            (
                "documents key: present",
                "documents recovery: acknowledged",
                "documents self-test: self-test failure",
                "documents vault: self-test failure",
            ),
            ["documents self-test", "documents vault"],
        ),
        (
            "vault_corrupted",
            "fresh",
            1,
            (
                "documents key: present",
                "documents recovery: corrupted",
                "documents self-test: self-test failure",
                "documents vault: self-test failure",
            ),
            ["documents recovery", "documents self-test", "documents vault"],
        ),
        (
            "stale_backup",
            "stale",
            1,
            (
                "stale (limit 36h)",
                "documents key: present",
                "documents recovery: acknowledged",
                "documents self-test: ok",
                "documents vault: ready",
            ),
            ["backup"],
        ),
        (
            "missing_backup",
            "missing",
            1,
            (
                "backup: no complete backup sets yet",
                "documents key: present",
                "documents recovery: acknowledged",
                "documents self-test: ok",
                "documents vault: ready",
            ),
            ["backup"],
        ),
        (
            "ready",
            "fresh",
            0,
            (
                "backup: newest complete set:",
                "documents key: present",
                "documents recovery: acknowledged",
                "documents self-test: ok",
                "documents vault: ready",
            ),
            [],
        ),
    ],
)
def test_doctor_documents_text_and_json_names_only_matrix(
    scenario,
    backup_mode,
    expected_rc,
    expected_lines,
    expected_failed,
    monkeypatch,
    tmp_path,
    capsys,
):
    data_dir, backup_dir = _setup_documents_doctor_repo(
        monkeypatch, tmp_path, backup_mode=backup_mode
    )
    db_path = data_dir / "documents" / "documents.db"
    adapter, canaries = _build_documents_doctor_scenario(scenario, db_path)
    _patch_doctor_documents_helper(monkeypatch, adapter)

    monkeypatch.setattr(sys, "argv", ["nm", "doctor"])
    assert cli.main() == expected_rc
    text_out = capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == expected_rc
    json_out = capsys.readouterr()

    for line in expected_lines:
        assert line in text_out.out
    assert json.loads(json_out.out) == {"failed": expected_failed}
    if scenario in {"key_absent", "recovery_not_acknowledged"}:
        assert not db_path.exists()

    combined = text_out.out + text_out.err + json_out.out + json_out.err
    forbidden = (
        *canaries,
        str(db_path),
        str(data_dir),
        str(backup_dir),
        "private-docs-data-canary",
        "private-backup-ssd-canary",
    )
    for token in forbidden:
        assert token not in combined


MEDIA_CANARY_UUID = "11111111-2222-4333-8444-555555555555"
MEDIA_OTHER_UUID = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
MEDIA_CANARY_API_KEY = "canary-media-jellyfin-key-5511"
MEDIA_CANARY_WEB_URL = "https://canary-media-box.example.ts.net:8920"
MEDIA_CANARY_VOL_NAME = "CANARY-MEDIA-VOLUME-5511"
MEDIA_CANARY_DEVICE = "/dev/disk88s1"
MEDIA_CANARY_FILENAME = "Secret Movie Canary (2024).mkv"


def _patch_doctor_media_helper(
    monkeypatch,
    *,
    mount_checker,
    jellyfin_prober,
    captured_envs: list[dict[str, str]] | None = None,
):
    from nm_platform import media_doctor
    from nm_svc_media.config import load_config
    from nm_svc_media.doctor_cli import run_cli

    class _MediaDoctorPipeProcess:
        def __init__(self, argv: list[str], env: dict[str, str]) -> None:
            self.returncode: int | None = None
            out_r, out_w = os.pipe()
            err_r, err_w = os.pipe()
            self.stdin = None
            self.stdout = os.fdopen(out_r, "rb", buffering=0)
            self.stderr = os.fdopen(err_r, "rb", buffering=0)
            self._done = threading.Event()

            def _worker() -> None:
                try:
                    with os.fdopen(out_w, "w", encoding="utf-8") as out_stream:
                        self.returncode = run_cli(
                            argv,
                            config_loader=lambda: load_config(env),
                            mount_checker=mount_checker,
                            jellyfin_prober=jellyfin_prober,
                            stdout=out_stream,
                        )
                finally:
                    os.close(err_w)
                    if self.returncode is None:
                        self.returncode = 1
                    self._done.set()

            threading.Thread(target=_worker, daemon=True).start()

        def wait(self, timeout: float | None = None) -> int:
            if not self._done.wait(timeout=timeout):
                raise subprocess.TimeoutExpired(
                    ["nm_svc_media.doctor_cli"], timeout or 0
                )
            assert self.returncode is not None
            return self.returncode

        def kill(self) -> None:
            pass

    def fake_popen(args, **kwargs):
        assert args == [sys.executable, "-I", "-m", "nm_svc_media.doctor_cli"]
        env = dict(kwargs.get("env") or {})
        if captured_envs is not None:
            captured_envs.append(env)
        return _MediaDoctorPipeProcess([], env)

    monkeypatch.setattr(media_doctor.subprocess, "Popen", fake_popen)


def _setup_media_doctor_repo(
    monkeypatch,
    tmp_path: Path,
    *,
    media_env_lines: str,
    jellyfin_app_present: bool = True,
    launchd_state: str = "running",
) -> tuple[Path, Path]:
    from nm_platform import media_doctor

    repo = tmp_path.resolve()
    mount_point = repo / "canary-external-volume"
    media_root = mount_point / "canary-media-root"
    for child in ("incoming", ".staging", "review", "Movies"):
        (media_root / child).mkdir(parents=True, exist_ok=True)
    (media_root / "incoming" / MEDIA_CANARY_FILENAME).write_bytes(b"fixture")
    (media_root / "Movies" / MEDIA_CANARY_FILENAME).write_bytes(b"fixture")

    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: repo)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    for key in (
        "NM_MEDIA_ROOT",
        "NM_MEDIA_VOLUME_UUID",
        "NM_MEDIA_RESERVE_BYTES",
        "NM_MEDIA_WARNING_BYTES",
        "NM_MEDIA_STABLE_SECONDS",
        "NM_JELLYFIN_API_ORIGIN",
        "NM_JELLYFIN_WEB_URL",
        "JELLYFIN_API_KEY",
    ):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("LINQ_API_KEY", "unrelated-linq-secret-canary-5511")

    env_file = repo / ".env"
    env_file.write_text(
        serve_env(monkeypatch) + f"NM_MEDIA_ROOT={media_root}\n" + media_env_lines
    )
    env_file.chmod(0o600)

    artifacts = artifacts_fixture(repo)
    media_dir = repo / "services/media"
    media_dir.mkdir(parents=True)
    (media_dir / "service.toml").write_text(
        'name = "media"\nroute = "/media"\nport = 8109\nsecrets = ["JELLYFIN_API_KEY"]\n'
    )
    media = next(m for m in cli.discover(repo) if m.name == "media")
    config = repo / ".nm/Caddyfile"
    config.parent.mkdir(parents=True, exist_ok=True)
    (repo / "caddy.plist").write_bytes(
        plistlib.dumps(
            {
                "ProgramArguments": [
                    "caddy",
                    "run",
                    "--config",
                    str(config),
                    "--adapter",
                    "caddyfile",
                ]
            }
        )
    )
    for manifest in (artifacts, media):
        (repo / f"{manifest.name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": service_args(repo, manifest)})
        )

    class _Jobs:
        def __init__(self, _agents):
            pass

        def inspect(self, name):
            return repo / f"{name}.plist", "running"

    monkeypatch.setattr(cli, "Jobs", _Jobs)
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else serve_status(),
    )
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )
    monkeypatch.setattr(
        media_doctor,
        "inspect_jellyfin_host",
        lambda **_kwargs: media_doctor.JellyfinHostMetadata(
            app_state="present" if jellyfin_app_present else "absent",
            plist_summary=(
                "plist=present label_ok=true run_at_load=true "
                "keep_alive=true executable=present"
            ),
            job_state=launchd_state,
        ),
    )
    return mount_point, media_root


@pytest.mark.parametrize(
    (
        "extra_env",
        "free_bytes",
        "expected_rc",
        "expected_line",
        "expected_failed",
    ),
    [
        # Default 200 GiB reserve, 100 GiB warning margin
        (
            "",
            214_748_364_800 + 107_374_182_400,
            0,
            "media capacity: ok (free=322122547200B, reserve=214748364800B, warning_margin=107374182400B, headroom=107374182400B)",
            [],
        ),
        (
            "",
            214_748_364_800 + 107_374_182_400 - 1,
            0,
            "media capacity: warning (below_warning; free=322122547199B, reserve=214748364800B, warning_margin=107374182400B, headroom=107374182399B)",
            [],
        ),
        (
            "",
            214_748_364_800,
            0,
            "media capacity: warning (below_warning; free=214748364800B, reserve=214748364800B, warning_margin=107374182400B, headroom=0B)",
            [],
        ),
        (
            "",
            214_748_364_800 - 1,
            1,
            "media capacity: failed (below_reserve; free=214748364799B, reserve=214748364800B, warning_margin=107374182400B)",
            ["media capacity"],
        ),
        (
            "",
            None,
            1,
            "media capacity: failed (capacity_unknown)",
            ["media capacity"],
        ),
        # Custom configurable reserve (50 GiB) and warning margin (20 GiB)
        (
            f"NM_MEDIA_RESERVE_BYTES={50 * 1024**3}\nNM_MEDIA_WARNING_BYTES={20 * 1024**3}\n",
            70 * 1024**3,
            0,
            f"media capacity: ok (free={70 * 1024**3}B, reserve={50 * 1024**3}B, warning_margin={20 * 1024**3}B, headroom={20 * 1024**3}B)",
            [],
        ),
        (
            f"NM_MEDIA_RESERVE_BYTES={50 * 1024**3}\nNM_MEDIA_WARNING_BYTES={20 * 1024**3}\n",
            70 * 1024**3 - 1,
            0,
            f"media capacity: warning (below_warning; free={70 * 1024**3 - 1}B, reserve={50 * 1024**3}B, warning_margin={20 * 1024**3}B, headroom={20 * 1024**3 - 1}B)",
            [],
        ),
        (
            f"NM_MEDIA_RESERVE_BYTES={50 * 1024**3}\nNM_MEDIA_WARNING_BYTES={20 * 1024**3}\n",
            50 * 1024**3 - 1,
            1,
            f"media capacity: failed (below_reserve; free={50 * 1024**3 - 1}B, reserve={50 * 1024**3}B, warning_margin={20 * 1024**3}B)",
            ["media capacity"],
        ),
        # Configurable zero warning margin: exact reserve passes
        (
            f"NM_MEDIA_RESERVE_BYTES={10 * 1024**3}\nNM_MEDIA_WARNING_BYTES=0\n",
            10 * 1024**3,
            0,
            f"media capacity: ok (free={10 * 1024**3}B, reserve={10 * 1024**3}B, warning_margin=0B, headroom=0B)",
            [],
        ),
    ],
)
def test_doctor_media_exact_capacity_thresholds_and_privacy(
    extra_env,
    free_bytes,
    expected_rc,
    expected_line,
    expected_failed,
    monkeypatch,
    tmp_path,
    capsys,
):
    from nm_svc_media.jellyfin import JellyfinProbeResult
    from nm_svc_media.mount import BootVolumeFacts, MountGuard

    mount_point, media_root = _setup_media_doctor_repo(
        monkeypatch,
        tmp_path,
        media_env_lines=(
            f"NM_MEDIA_VOLUME_UUID={MEDIA_CANARY_UUID}\n"
            f"NM_JELLYFIN_WEB_URL={MEDIA_CANARY_WEB_URL}\n"
            f"JELLYFIN_API_KEY={MEDIA_CANARY_API_KEY}\n" + extra_env
        ),
    )
    mount_dev = os.lstat(mount_point).st_dev
    captured_envs: list[dict[str, str]] = []

    def check_mount(cfg):
        return MountGuard(
            cfg,
            disk_info_reader=lambda _t: {
                "MountPoint": str(mount_point),
                "VolumeUUID": MEDIA_CANARY_UUID,
                "VolumeName": MEDIA_CANARY_VOL_NAME,
                "DeviceNode": MEDIA_CANARY_DEVICE,
                "Mounted": True,
                "WritableVolume": True,
            },
            boot_facts_reader=lambda: BootVolumeFacts(
                boot_devs=frozenset({mount_dev + 999})
            ),
            free_bytes_reader=lambda _fd: free_bytes,
            platform_name="darwin",
        ).check()

    _patch_doctor_media_helper(
        monkeypatch,
        mount_checker=check_mount,
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        captured_envs=captured_envs,
    )

    monkeypatch.setattr(sys, "argv", ["nm", "doctor"])
    assert cli.main() == expected_rc
    text_out = capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == expected_rc
    json_out = capsys.readouterr()

    assert "media config: ok" in text_out.out
    assert "media root: mounted and verified" in text_out.out
    assert expected_line in text_out.out
    assert "media jellyfin: reachable" in text_out.out
    assert "does not prove login restart" in text_out.out
    assert "media secret JELLYFIN_API_KEY: present" in text_out.out
    assert json.loads(json_out.out) == {"failed": expected_failed}
    assert captured_envs and all("LINQ_API_KEY" not in e for e in captured_envs)

    combined = text_out.out + text_out.err + json_out.out + json_out.err
    for canary in (
        str(mount_point),
        str(media_root),
        "canary-external-volume",
        "canary-media-root",
        MEDIA_CANARY_UUID,
        MEDIA_CANARY_API_KEY,
        MEDIA_CANARY_WEB_URL,
        "canary-media-box.example.ts.net",
        MEDIA_CANARY_VOL_NAME,
        MEDIA_CANARY_DEVICE,
        MEDIA_CANARY_FILENAME,
        "unrelated-linq-secret-canary-5511",
    ):
        assert canary not in combined


@pytest.mark.parametrize(
    ("scenario", "expected_lines", "expected_failed"),
    [
        (
            "unmounted",
            (
                "media root: volume_unmounted",
                "media capacity: failed (capacity_unknown)",
            ),
            ["media root", "media capacity"],
        ),
        (
            "wrong_uuid",
            (
                "media root: volume_uuid_mismatch",
                "media capacity: failed (capacity_unknown)",
            ),
            ["media root", "media capacity"],
        ),
        (
            "boot_volume",
            (
                "media root: boot_volume",
                "media capacity: failed (capacity_unknown)",
            ),
            ["media root", "media capacity"],
        ),
        (
            "root_missing",
            (
                "media root: root_missing",
                "media capacity: failed (capacity_unknown)",
            ),
            ["media root", "media capacity"],
        ),
        (
            "layout_missing",
            (
                "media root: layout_missing",
                "media capacity: failed (capacity_unknown)",
            ),
            ["media root", "media capacity"],
        ),
        (
            "bad_config",
            (
                "media config: invalid (reserve_bytes_invalid, warning_bytes_invalid)",
                "media capacity: failed (capacity_unknown)",
            ),
            ["media config", "media capacity"],
        ),
        (
            "jellyfin_unreachable",
            ("media jellyfin: unreachable (jellyfin_unreachable)",),
            ["media jellyfin"],
        ),
        (
            "jellyfin_auth_failed",
            ("media jellyfin: auth_failed (jellyfin_auth_failed)",),
            ["media jellyfin"],
        ),
    ],
)
def test_doctor_media_mount_config_and_jellyfin_failures(
    scenario, expected_lines, expected_failed, monkeypatch, tmp_path, capsys
):
    from nm_svc_media.jellyfin import JellyfinProbeResult
    from nm_svc_media.mount import BootVolumeFacts, MountGuard

    extra = ""
    if scenario == "bad_config":
        extra = "NM_MEDIA_RESERVE_BYTES=0\nNM_MEDIA_WARNING_BYTES=-9\n"

    mount_point, media_root = _setup_media_doctor_repo(
        monkeypatch,
        tmp_path,
        media_env_lines=(
            f"NM_MEDIA_VOLUME_UUID={MEDIA_CANARY_UUID}\n"
            f"NM_JELLYFIN_WEB_URL={MEDIA_CANARY_WEB_URL}\n"
            f"JELLYFIN_API_KEY={MEDIA_CANARY_API_KEY}\n" + extra
        ),
    )
    mount_dev = os.lstat(mount_point).st_dev
    disk_info: dict[str, object] = {
        "MountPoint": str(mount_point),
        "VolumeUUID": MEDIA_CANARY_UUID,
        "Mounted": True,
        "WritableVolume": True,
    }
    boot_devs = frozenset({mount_dev + 999})
    jf_result = JellyfinProbeResult(state="reachable", reason=None)

    missing_root = mount_point / "never-created-by-doctor"
    if scenario == "unmounted":
        disk_info["Mounted"] = False
    elif scenario == "wrong_uuid":
        disk_info["VolumeUUID"] = MEDIA_OTHER_UUID
    elif scenario == "boot_volume":
        boot_devs = frozenset({mount_dev})
    elif scenario == "root_missing":
        monkeypatch.setenv("NM_MEDIA_ROOT", str(missing_root))
    elif scenario == "layout_missing":
        (media_root / "Movies" / MEDIA_CANARY_FILENAME).unlink()
        (media_root / "Movies").rmdir()
    elif scenario == "jellyfin_unreachable":
        jf_result = JellyfinProbeResult(
            state="unreachable", reason="jellyfin_unreachable"
        )
    elif scenario == "jellyfin_auth_failed":
        jf_result = JellyfinProbeResult(
            state="auth_failed", reason="jellyfin_auth_failed"
        )

    def check_mount(cfg):
        return MountGuard(
            cfg,
            disk_info_reader=lambda _t: disk_info,
            boot_facts_reader=lambda: BootVolumeFacts(boot_devs=boot_devs),
            free_bytes_reader=lambda _fd: 400 * 1024**3,
            platform_name="darwin",
        ).check()

    _patch_doctor_media_helper(
        monkeypatch,
        mount_checker=check_mount,
        jellyfin_prober=lambda _c: jf_result,
    )

    monkeypatch.setattr(sys, "argv", ["nm", "doctor"])
    assert cli.main() == 1
    text_out = capsys.readouterr()

    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == 1
    json_out = capsys.readouterr()

    for line in expected_lines:
        assert line in text_out.out
    assert json.loads(json_out.out) == {"failed": expected_failed}
    assert not missing_root.exists()


def test_doctor_preserves_port_and_serve_checks_with_jellyfin_8096(
    monkeypatch, tmp_path, capsys
):
    from nm_svc_media.jellyfin import JellyfinProbeResult
    from nm_svc_media.mount import MountCheckResult

    _setup_media_doctor_repo(
        monkeypatch,
        tmp_path,
        media_env_lines=(
            f"NM_MEDIA_VOLUME_UUID={MEDIA_CANARY_UUID}\n"
            f"NM_JELLYFIN_WEB_URL={MEDIA_CANARY_WEB_URL}\n"
            f"JELLYFIN_API_KEY={MEDIA_CANARY_API_KEY}\n"
        ),
    )
    _patch_doctor_media_helper(
        monkeypatch,
        mount_checker=lambda _c: MountCheckResult(
            ok=True, reason=None, layout_verified=True, free_bytes=400 * 1024**3
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
    )

    # Jellyfin listening on non-loopback 8096 is allowed (not a neenmachine port),
    # while media on loopback 8109 passes.
    ok_table = NETSTAT_HEADER + "\n".join(
        (
            netstat_row("tcp4", "127.0.0.1.8080", "caddy:1"),
            netstat_row("tcp4", "127.0.0.1.8109", "python3.14:2"),
            netstat_row("tcp4", "*.8096", "jellyfin:3"),
            netstat_row("tcp4", "192.168.1.20.8096", "jellyfin:3"),
        )
    )
    monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: ok_table)
    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == 0
    assert json.loads(capsys.readouterr().out) == {"failed": []}

    # Non-loopback listener on media's neenmachine port 8109 MUST STILL FAIL.
    exposed_media_table = NETSTAT_HEADER + "\n".join(
        (
            netstat_row("tcp4", "127.0.0.1.8080", "caddy:1"),
            netstat_row("tcp4", "*.8109", "python3.14:2"),
            netstat_row("tcp4", "*.8096", "jellyfin:3"),
        )
    )
    monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: exposed_media_table)
    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == 1
    assert json.loads(capsys.readouterr().out) == {"failed": ["TCP listeners"]}

    # Unexpected Tailscale Serve mapping for 8096 MUST STILL FAIL Serve entries.
    monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: ok_table)
    bad_serve = serve_status()
    bad_serve["TCP"]["8096"] = {"HTTPS": True}
    bad_serve["Web"][f"{HOST}:8096"] = {
        "Handlers": {"/": {"Proxy": "http://127.0.0.1:8096"}}
    }
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else bad_serve,
    )
    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == 1
    assert json.loads(capsys.readouterr().out) == {"failed": ["Serve entries"]}


def test_media_doctor_inspect_jellyfin_host_metadata_no_osascript_or_leaks(tmp_path):
    from nm_platform import media_doctor

    fake_home = tmp_path / "private-home-canary"
    agents = fake_home / "Library" / "LaunchAgents"
    agents.mkdir(parents=True)
    app_bundle = tmp_path / "Jellyfin.app"
    app_bundle.mkdir()
    runtime_bin = (
        fake_home
        / "Library"
        / "Application Support"
        / "jellyfin"
        / "runtime-canary"
        / "jellyfin"
    )
    runtime_bin.parent.mkdir(parents=True)
    runtime_bin.write_text("#!/bin/sh\n")
    runtime_bin.chmod(0o755)

    plist_path = agents / "org.jellyfin.server.plist"
    plist_path.write_bytes(
        plistlib.dumps(
            {
                "Label": "org.jellyfin.server",
                "RunAtLoad": True,
                "KeepAlive": True,
                "ProgramArguments": [
                    str(runtime_bin),
                    "--datadir",
                    str(fake_home / "secret-datadir-canary"),
                ],
            }
        )
    )

    meta = media_doctor.inspect_jellyfin_host(
        home=fake_home,
        app_bundle=app_bundle,
        platform_name="darwin",
        launchctl_runner=lambda: subprocess.CompletedProcess(
            ["/bin/launchctl"],
            0,
            stdout="\tstate = running\n\tpath = /private/canary/path\n",
            stderr="",
        ),
    )
    rendered = "\n".join(meta.lines())
    assert "media jellyfin app: present (informational)" in rendered
    assert (
        "media jellyfin launchd: plist=present label_ok=true run_at_load=true "
        "keep_alive=true executable=present job=running "
        "(informational; metadata only, does not prove login restart)"
    ) in rendered
    for canary in (
        "private-home-canary",
        "runtime-canary",
        "secret-datadir-canary",
        "/private/canary/path",
    ):
        assert canary not in rendered

    # Missing plist on non-darwin platform stays safe and informational.
    absent_meta = media_doctor.inspect_jellyfin_host(
        home=tmp_path / "empty-home",
        app_bundle=tmp_path / "missing.app",
        platform_name="linux",
    )
    absent_rendered = "\n".join(absent_meta.lines())
    assert "media jellyfin app: absent (informational)" in absent_rendered
    assert (
        "media jellyfin launchd: plist=absent job=unsupported_platform "
        "(informational; metadata only, does not prove login restart)"
    ) in absent_rendered

    # Symlink plist is rejected as invalid without reading target.
    symlink_home = tmp_path / "symlink-home"
    (symlink_home / "Library" / "LaunchAgents").mkdir(parents=True)
    (
        symlink_home / "Library" / "LaunchAgents" / "org.jellyfin.server.plist"
    ).symlink_to(plist_path)
    sym_meta = media_doctor.inspect_jellyfin_host(
        home=symlink_home,
        app_bundle=app_bundle,
        platform_name="darwin",
        launchctl_runner=lambda: subprocess.CompletedProcess(
            ["/bin/launchctl"], 113, stdout="", stderr="Could not find service"
        ),
    )
    assert "plist=invalid job=not_loaded" in "\n".join(sym_meta.lines())


@pytest.mark.parametrize(
    "script",
    [
        "import time; time.sleep(10)",
        "import sys; sys.stderr.write('MEDIA_STDERR_CANARY_9911\\n'); sys.stderr.flush(); sys.exit(1)",
        "print('not-json')",
        'print(\'{"schema_version":1,"ok":true,"action":"doctor","config":{"ok":false,"issues":["CANARY_REASON"]},"root":{"ok":true,"layout_verified":true,"reason":null},"capacity":{"state":"ready","reason":null,"free_bytes":1,"reserve_bytes":1,"warning_bytes":0,"headroom_bytes":0},"jellyfin":{"state":"reachable","reason":null}}\')',
    ],
    ids=["timeout", "nonzero", "malformed-json", "unlisted-reason"],
)
def test_doctor_media_helper_failures_fail_closed_without_leak(
    monkeypatch, tmp_path, capsys, script
):
    from nm_platform import media_doctor

    real_popen = subprocess.Popen
    spawned: list[subprocess.Popen[bytes]] = []

    def fake_popen(args, **kwargs):
        assert args == [sys.executable, "-I", "-m", "nm_svc_media.doctor_cli"]
        proc = real_popen([sys.executable, "-I", "-c", script], **kwargs)
        spawned.append(proc)
        return proc

    monkeypatch.setattr(media_doctor.subprocess, "Popen", fake_popen)
    monkeypatch.setattr(
        media_doctor,
        "inspect_jellyfin_host",
        lambda **_kwargs: media_doctor.JellyfinHostMetadata(
            app_state="absent",
            plist_summary="plist=absent",
            job_state="unsupported_platform",
        ),
    )

    recorded: list[tuple[str, bool, str, str]] = []
    media_doctor.run_doctor_checks(
        {},
        lambda s, g, ok, fail: recorded.append((s, g, ok, fail)),
        timeout=0.3,
    )
    captured = capsys.readouterr()
    assert recorded == [
        ("media config", False, "", "helper unavailable"),
        ("media root", False, "", "helper unavailable"),
        ("media capacity", False, "", "failed (helper unavailable)"),
        ("media jellyfin", False, "", "helper unavailable"),
    ]
    rendered = f"{recorded!r} {captured.out} {captured.err}"
    assert "MEDIA_STDERR_CANARY_9911" not in rendered
    assert "CANARY_REASON" not in rendered
    assert len(spawned) == 1
    assert spawned[0].returncode is not None


def test_doctor_media_real_isolated_subprocess_and_no_osascript(
    monkeypatch, tmp_path, capsys
):
    from nm_platform import media_doctor

    invoked_commands: list[list[str]] = []

    def spy_run(cmd, *args, **kwargs):
        invoked_commands.append(list(cmd))
        return subprocess.CompletedProcess(
            cmd, 113, stdout="", stderr="Could not find service"
        )

    monkeypatch.setattr(media_doctor.subprocess, "run", spy_run)
    recorded: list[tuple[str, bool, str, str]] = []
    media_doctor.run_doctor_checks(
        {
            "NM_MEDIA_ROOT": str(tmp_path / "canary-uninitialized-root"),
            "NM_MEDIA_RESERVE_BYTES": "0",
            "NM_JELLYFIN_API_ORIGIN": "https://public.example.invalid:8096",
            "NM_JELLYFIN_WEB_URL": "https://public.example.invalid/web",
        },
        lambda s, g, ok, fail: recorded.append((s, g, ok, fail)),
        home=tmp_path,
    )
    out = capsys.readouterr().out
    assert (
        "media root",
        False,
        "mounted and verified",
        "volume_uuid_missing",
    ) in recorded
    assert ("media capacity", False, "", "failed (capacity_unknown)") in recorded
    assert (
        "media jellyfin",
        False,
        "",
        "misconfigured (jellyfin_api_origin_invalid)",
    ) in recorded
    config_check = next(item for item in recorded if item[0] == "media config")
    assert config_check[1] is False
    assert "volume_uuid_missing" in config_check[3]
    assert "reserve_bytes_invalid" in config_check[3]
    assert not (tmp_path / "canary-uninitialized-root").exists()
    assert "does not prove login restart" in out
    assert all("osascript" not in " ".join(cmd) for cmd in invoked_commands)
    assert "canary-uninitialized-root" not in out + repr(recorded)
    assert "public.example.invalid" not in out + repr(recorded)
