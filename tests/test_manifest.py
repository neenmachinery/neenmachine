from pathlib import Path

import pytest
from nm_core.manifest import ManifestError, Schedule, discover, load_manifest

_VALID = 'name = "digest"\nroute = "/digest"\nport = 8123\n'


def test_load_manifest(tmp_path: Path):
    path = tmp_path / "service.toml"
    path.write_text(
        _VALID
        + '\n[[schedule]]\nname = "morning"\ncron = "0 8 * * *"\ntarget = "jobs:send"\n'
    )
    result = load_manifest(path)
    assert (result.name, result.route, result.port, result.host, result.public) == (
        "digest",
        "/digest",
        8123,
        "127.0.0.1",
        False,
    )
    assert result.schedule == (Schedule("morning", "0 8 * * *", "jobs:send"),)


@pytest.mark.parametrize(
    ("old", "new", "error"),
    [
        ('"/digest"', '"digest"', "route"),
        ('"/digest"', '"/"', "reserved"),
        ('"/digest"', '"/digest?next=/"', "route"),
        ('"/digest"', '"/digest/../"', "route"),
        ('"digest"', '"../digest"', "name"),
        ("8123", "true", "port"),
        ("8123", "65536", "port"),
        ("8123", '8123\nhost = "0.0.0.0"', r"host must be 127\.0\.0\.1"),
        ("8123", '8123\npublic = "false"', "public"),
        ("8123", "8123\nunknown = true", "unknown manifest keys"),
    ],
)
def test_invalid_manifest(tmp_path: Path, old: str, new: str, error: str):
    path = tmp_path / "service.toml"
    path.write_text(_VALID.replace(old, new))
    with pytest.raises(ManifestError, match=error):
        load_manifest(path)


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
    ("name", "route", "port", "field"),
    [
        ("digest", "/tts", 8124, "name"),
        ("tts", "/digest", 8124, "route"),
        ("tts", "/tts", 8123, "port"),
    ],
)
def test_discover_rejects_duplicates(
    tmp_path: Path, name: str, route: str, port: int, field: str
):
    first = tmp_path / "services" / "digest" / "service.toml"
    second = tmp_path / "services" / "tts" / "service.toml"
    for path in (first, second):
        path.parent.mkdir(parents=True)
    first.write_text(_VALID)
    second.write_text(f'name = "{name}"\nroute = "{route}"\nport = {port}\n')
    with pytest.raises(ManifestError, match=f"duplicate {field}") as error:
        discover(tmp_path)
    assert str(first) in str(error.value)
    assert str(second) in str(error.value)
