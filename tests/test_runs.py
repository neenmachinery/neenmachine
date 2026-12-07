from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from nm_core.db import connect
from nm_core.manifest import Manifest, load_manifest
from nm_core.runs import Runs

_TRANSITIONS = {
    "queued": {"running", "canceled"},
    "running": {"succeeded", "failed", "canceled"},
    "succeeded": set(),
    "failed": set(),
    "canceled": set(),
}


@pytest.fixture
def manifest(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Manifest:
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    path = tmp_path / "service.toml"
    path.write_text(
        'name = "digest"\nroute = "/digest"\nport = 8123\nrun_retention = 1\n'
    )
    return load_manifest(path)


@pytest.mark.parametrize(
    ("source", "target", "valid"),
    [
        (source, target, target in allowed)
        for source, allowed in _TRANSITIONS.items()
        for target in (*_TRANSITIONS, "unknown")
    ],
)
def test_transitions(manifest: Manifest, source: str, target: str, valid: bool):
    now = datetime(2026, 1, 1, tzinfo=UTC)
    store = Runs(manifest, clock=lambda: now)
    run = store.queue("manual")
    if source in {"running", "succeeded", "failed"}:
        now += timedelta(seconds=1)
        store.transition(run, "running")
    if source in {"succeeded", "failed", "canceled"}:
        now += timedelta(seconds=1)
        store.transition(run, source)
    [before] = store.recent()
    now += timedelta(seconds=1)
    if not valid:
        with pytest.raises(ValueError, match="invalid run transition"):
            store.transition(run, target, summary="must not be written")
        assert store.recent() == [before]
    else:
        store.transition(run, target, summary="transitioned")
        [after] = store.recent()
        assert (after.status, after.summary) == (target, "transitioned")
        assert after.queued_at == before.queued_at
        assert after.started_at == (
            now.isoformat() if target == "running" else before.started_at
        )
        assert after.finished_at == (None if target == "running" else now.isoformat())


@pytest.mark.parametrize("layout", ["nested-link", "run-link", "root-link"])
def test_retention_only_removes_owned_artifacts(manifest: Manifest, layout: str):
    store = Runs(manifest)
    old = store.queue("schedule", schedule="morning", log_pointer="digest.err.log")
    expired = store.artifact_dir(old)
    outside = manifest.directory / "outside"
    other = outside / expired.name
    other.mkdir(parents=True)
    unrelated = other / "keep.txt"
    unrelated.write_text("must survive retention")
    if layout != "root-link":
        expired.parent.mkdir(parents=True)
    if layout == "nested-link":
        expired.mkdir()
        (expired / "delete.txt").touch()
        (expired / "link").symlink_to(other, target_is_directory=True)
    elif layout == "run-link":
        expired.symlink_to(other, target_is_directory=True)
    else:
        expired.parent.symlink_to(outside, target_is_directory=True)

    store.transition(old, "running")
    store.transition(old, "succeeded")
    active = store.queue("webhook")
    store.transition(active, "running")
    queued = store.queue("manual")
    latest = store.queue("manual")
    if layout != "root-link":
        for run in (active, latest):
            artifact = store.artifact_dir(run)
            artifact.mkdir()
            (artifact / "keep.txt").touch()
    store.transition(latest, "canceled")

    assert [receipt.id for receipt in store.recent()] == [latest, queued, active]
    assert [receipt.id for receipt in store.recent(1)] == [latest]
    assert unrelated.read_text() == "must survive retention"
    if layout != "root-link":
        assert not expired.exists() and not expired.is_symlink()
        for run in (active, latest):
            assert (store.artifact_dir(run) / "keep.txt").is_file()
    with closing(connect(manifest.name)) as db:
        assert list(
            map(tuple, db.execute("SELECT name, status FROM schedule_runs"))
        ) == [("morning", "ok")]


def test_receipt_accepts_only_metadata_and_truncates_summary(manifest: Manifest):
    store = Runs(manifest)
    assert store.recent() == []
    assert not store.artifact_dir(1).parents[1].exists()
    with pytest.raises(TypeError, match="unexpected keyword argument 'payload'"):
        store.queue("webhook", payload={"body": "synthetic payload"})
    summary = "x" * 240
    run = store.queue(
        "webhook", summary=summary + "synthetic tail", log_pointer="job.log"
    )
    [receipt] = store.recent()
    assert receipt.summary == summary
    assert (receipt.trigger, receipt.schedule, receipt.log_pointer) == (
        "webhook",
        None,
        "job.log",
    )
    store.transition(run, "running", summary=summary + "another tail")
    with closing(connect(manifest.name)) as db:
        assert list(map(tuple, db.execute("SELECT summary FROM run_receipts"))) == [
            (summary,)
        ]
        assert {
            column[1] for column in db.execute("PRAGMA table_info(run_receipts)")
        } == {
            "id",
            "trigger",
            "schedule",
            "status",
            "queued_at",
            "started_at",
            "finished_at",
            "summary",
            "log_pointer",
        }
