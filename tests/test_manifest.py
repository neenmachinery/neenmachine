from pathlib import Path

import pytest
from nm_core.manifest import ManifestError, Schedule, discover, load_manifest

_VALID = 'name = "digest"\nroute = "/digest"\nport = 8123\n'


def test_load_manifest(tmp_path: Path):
    path = tmp_path / "service.toml"
    path.write_text(
        _VALID
        + 'secrets = ["DIGEST_KEY"]\n\n[[schedule]]\nname = "morning"\ncron = "0 8 * * *"\ntarget = "jobs:send"\n'
    )
    result = load_manifest(path)
    assert (result.name, result.route, result.port, result.host, result.public) == (
        "digest",
        "/digest",
        8123,
        "127.0.0.1",
        False,
    )
    assert result.run_retention == 100
    assert result.secrets == ("DIGEST_KEY",)
    assert result.schedule == (Schedule("morning", "0 8 * * *", "jobs:send"),)


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ('"/digest"', '"digest"', "route"),
        ('"/digest"', '"/digest?next=/"', "route"),
        ('"/digest"', '"/digest/../"', "route"),
        ('"digest"', '"../digest"', "name"),
        ("8123", "true", "port"),
        ("8123", "65536", "port"),
        ("8123", '8123\nhost = "0.0.0.0"', r"host must be 127\.0\.0\.1"),
        ("8123", '8123\npublic = "false"', "public"),
        ("8123", "8123\nrun_retention = true", "run_retention"),
        ("8123", "8123\nrun_retention = 0", "run_retention"),
        ("8123", '8123\nsecrets = "NAME"', "secrets"),
        ("8123", '8123\nsecrets = ["NAME", "NAME"]', "secrets"),
        ("8123", '8123\nsecrets = ["NAME=value"]', "secrets"),
        ("8123", "8123\nunknown = true", "unknown manifest keys"),
    ],
)
def test_invalid_manifest(tmp_path: Path, old: str, new: str, error: str):
    path = tmp_path / "service.toml"
    path.write_text(_VALID.replace(old, new))
    with pytest.raises(ManifestError, match=error):
        load_manifest(path)


@pytest.mark.parametrize("name", ["dashboard", "digest"])
def test_root_route(tmp_path: Path, name: str):
    directory = tmp_path / "services" / name
    directory.mkdir(parents=True)
    (directory / "service.toml").write_text(
        f'name = "{name}"\nroute = "/"\nport = 8123\n'
    )
    if name == "dashboard":
        [manifest] = discover(tmp_path)
        assert manifest.route == "/"
        assert manifest.directory == directory
    else:
        with pytest.raises(ManifestError, match="reserved for the dashboard"):
            discover(tmp_path)


@pytest.mark.parametrize(
    ("cron", "target", "error"),
    [("* * * *", "jobs:send", "cron"), ("0 8 * * *", "jobs.send", "target")],
)
def test_invalid_schedule(tmp_path: Path, cron: str, target: str, error: str):
    path = tmp_path / "service.toml"
    path.write_text(
        _VALID
        + f'\n[[schedule]]\nname = "morning"\ncron = "{cron}"\ntarget = "{target}"\n'
    )
    with pytest.raises(ManifestError, match=error):
        load_manifest(path)


@pytest.mark.parametrize(
    ("name", "route", "port", "message", "duplicate"),
    [
        ("other-name", "/hello", 8124, "does not match directory", False),
        ("hello", "/digest", 8124, "duplicate route", True),
        ("hello", "/hello", 8123, "duplicate port", True),
    ],
)
def test_discover_rejects_conflicts(
    tmp_path: Path, name: str, route: str, port: int, message: str, duplicate: bool
):
    first = tmp_path / "services" / "digest" / "service.toml"
    second = tmp_path / "services" / "hello" / "service.toml"
    for path in (first, second):
        path.parent.mkdir(parents=True)
    first.write_text(_VALID)
    second.write_text(f'name = "{name}"\nroute = "{route}"\nport = {port}\n')
    with pytest.raises(ManifestError, match=message) as error:
        discover(tmp_path)
    assert str(second) in str(error.value)
    if duplicate:
        assert str(first) in str(error.value)
