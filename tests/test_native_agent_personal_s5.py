"""NM-267 S5: retention cleanup, backup/restore round trip, and encryption gate.

Table tests through public seams covering:
- deterministic 90-day hard-deletion of completed/canceled commitments while
  preserving active records, people, and durable `personal_create_ids` claims;
- backup/restore round trip preserving current records, durable create-ID
  claims, and foreign keys;
- read-only macOS host/backup volume encryption parsing and fail-closed
  behavior with zero volume-identifier/path/serial/secret leakage;
- prompt provisioning gate, `bin/nm doctor`, and status reporting keeping
  automatic personal capture off whenever encryption is unencrypted or unknown.
"""

from __future__ import annotations

import asyncio
import logging
import os
import plistlib
import shutil
import sqlite3
import stat
import subprocess
import threading
from contextlib import closing
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest
from nm_core import backup
from nm_core.agent import zeta_environment
from nm_core.cron import parse_cron
from nm_core.db import connect
from nm_core.manifest import discover
from nm_platform import agent_status, cli
from nm_platform.render import service_args
from nm_svc_agent import automations, provision, watchers
from nm_svc_agent import personal_manager as pm
from test_doctor import (
    NETSTAT_HEADER,
    adapted_caddy,
    artifacts_fixture,
    funnel_status,
    netstat_row,
    serve_env,
)
from test_native_agent_main_api import mounted

DAILY = parse_cron("0 8 * * *")

CANARY_NAME = "SYNTH-RETENTION-PERSON-8841"
CANARY_ALIAS = "SYNTH-RETENTION-ALIAS-3192"
CANARY_SUMMARY = "SYNTH-RETENTION-SUMMARY-7745"

CANARY_VOL_NAME = "CANARY-VOL-NAME-9911"
CANARY_MOUNT = "/Volumes/CANARY-MOUNT-7722"
CANARY_DISK = "disk99s42"
CANARY_CONTAINER = "disk99"
CANARY_UUID = "11111111-2222-3333-4444-555555555555"
CANARY_SERIAL = "CANARY-SERIAL-8833"
CANARY_STDERR = "CANARY-STDERR-6644"
CANARY_SECRET = "CANARY-SECRET-5500"

PRE_S5_S2_AGENTS_MD = """You are zeta.

People and commitments:
- Structured people and commitments hold operational dates. Explicit operator facts in web and iMessage turns are the ordinary automatic capture source—the same rules apply equally to both channels.
- Explicit capture without an approval prompt: capture only explicit, unambiguous facts.

# Channels
"""


def local(text: str, offset: str = "-05:00") -> datetime:
    return datetime.fromisoformat(f"{text}{offset}")


class _MemoryIngest:
    def __init__(self) -> None:
        self.events: dict[tuple[str, str], dict] = {}

    def __call__(self, event: dict) -> bool:
        key = (event["source"], event["external_id"])
        created = key not in self.events
        self.events.setdefault(key, event)
        return created


@pytest.fixture
def env(monkeypatch):
    monkeypatch.setenv("NM_TZ", "America/Toronto")
    watchers.initialize()
    automations.initialize()
    pm.initialize()


def _create_person(name: str = CANARY_NAME, **fields) -> dict:
    return pm.change(
        {"op": "person.create", "display_name": name, **fields},
        now=local("2026-01-01T09:00"),
    )


def _create_http_commitment(
    person_id: str,
    summary: str,
    *,
    create_id: str | None = None,
    direction: str = "operator_to_person",
    due_at: str | None = None,
    now: datetime,
) -> dict:
    cmd: dict = {
        "op": "commitment.create",
        "person_id": person_id,
        "direction": direction,
        "summary": summary,
    }
    if create_id is not None:
        cmd["create_id"] = create_id
    if due_at is not None:
        cmd["due_at"] = due_at
    prepared = pm.prepare_http_change(cmd, source_channel="operator", now=now)
    return pm.http_apply_change(prepared)


# --- 1. Deterministic 90-day retention cleanup --------------------------------


@pytest.mark.parametrize(
    ("case", "status", "created_offset_days", "terminal_delta", "expect_pruned"),
    [
        (
            "completed-90d-plus-1ms",
            "completed",
            120,
            timedelta(days=90, milliseconds=1),
            True,
        ),
        ("completed-exact-90d", "completed", 120, timedelta(days=90), False),
        ("completed-89d-created-200d", "completed", 200, timedelta(days=89), False),
        (
            "canceled-90d-plus-1ms",
            "canceled",
            120,
            timedelta(days=90, milliseconds=1),
            True,
        ),
        ("canceled-exact-90d", "canceled", 120, timedelta(days=90), False),
        ("canceled-10d-created-200d", "canceled", 200, timedelta(days=10), False),
        ("active-200d-never-pruned", "active", 200, None, False),
    ],
)
def test_prune_commitments_90_day_boundaries_and_durable_create_ids(
    env, case, status, created_offset_days, terminal_delta, expect_pruned
):
    now = datetime(2026, 12, 20, 13, 0, 0, tzinfo=UTC)
    person = _create_person()
    cid = str(uuid4())
    created_at = now - timedelta(days=created_offset_days)
    cmt = _create_http_commitment(
        person["id"], f"Case {case}", create_id=cid, now=created_at
    )
    assert cmt["id"] == cid

    if status == "completed":
        assert terminal_delta is not None
        pm.change(
            {"op": "commitment.complete", "id": cid},
            expected_version=1,
            now=now - terminal_delta,
        )
    elif status == "canceled":
        assert terminal_delta is not None
        pm.change(
            {"op": "commitment.update", "id": cid, "status": "canceled"},
            expected_version=1,
            now=now - terminal_delta,
        )

    pruned = pm.prune_commitments(now)
    assert pruned == (1 if expect_pruned else 0)
    # Second run at the same instant is strictly idempotent.
    assert pm.prune_commitments(now) == 0
    # Person record is never removed by commitment retention cleanup.
    assert pm.query({"op": "person.get", "id": person["id"]})["id"] == person["id"]

    if expect_pruned:
        with pytest.raises(pm.PersonalManagerError) as err:
            pm.query({"op": "commitment.get", "id": cid})
        assert err.value.code == "not_found"
        # Durable create-ID claim survives retention hard-delete -> 410 create_id_consumed.
        with pytest.raises(pm.PersonalManagerError) as get_err:
            pm.http_query({"op": "commitment.get", "id": cid})
        assert get_err.value.code == "create_id_consumed"
        replay = pm.prepare_http_change(
            {
                "op": "commitment.create",
                "create_id": cid,
                "person_id": person["id"],
                "direction": "operator_to_person",
                "summary": "Must not recreate",
            },
            now=now,
        )
        with pytest.raises(pm.PersonalManagerError) as replay_err:
            pm.http_apply_change(replay)
        assert replay_err.value.code == "create_id_consumed"
    else:
        kept = pm.query({"op": "commitment.get", "id": cid})
        assert kept["status"] == status


def test_prune_commitments_compares_true_utc_instants_and_rejects_naive_now(env):
    now = datetime(2026, 12, 20, 13, 0, 0, tzinfo=UTC)
    person = _create_person()
    # Two completed rows near the 90-day boundary stored in different ISO-8601 forms:
    # Cutoff is 2026-09-21T13:00:00Z.
    # - 2026-09-21T07:59:59-05:00 == 12:59:59Z -> older than 90d -> PRUNE
    # - 2026-09-21T08:00:00-05:00 == 13:00:00Z -> exact 90d -> KEEP
    # - 2026-09-21T12:59:59Z (trailing Z vs +00:00) -> older than 90d -> PRUNE
    c_old_offset = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Old offset",
        },
        now=now - timedelta(days=120),
    )
    c_exact_offset = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Exact offset",
        },
        now=now - timedelta(days=120),
    )
    c_old_z = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Old Z",
        },
        now=now - timedelta(days=120),
    )
    with closing(connect("agent")) as db, db:
        db.execute(
            "UPDATE commitments SET status='completed', completed_at=?, updated_at=? WHERE id=?",
            (
                "2026-09-21T07:59:59-05:00",
                "2026-09-21T07:59:59-05:00",
                c_old_offset["id"],
            ),
        )
        db.execute(
            "UPDATE commitments SET status='completed', completed_at=?, updated_at=? WHERE id=?",
            (
                "2026-09-21T08:00:00-05:00",
                "2026-09-21T08:00:00-05:00",
                c_exact_offset["id"],
            ),
        )
        db.execute(
            "UPDATE commitments SET status='canceled', completed_at=NULL, updated_at=? WHERE id=?",
            ("2026-09-21T12:59:59Z", c_old_z["id"]),
        )

    with pytest.raises(pm.PersonalManagerError) as err:
        pm.prune_commitments(datetime(2026, 12, 20, 13, 0, 0))
    assert err.value.code == "invalid_date"

    assert pm.prune_commitments(now) == 2
    remaining = pm.query({"op": "commitment.list", "status": "all"})["commitments"]
    assert [row["id"] for row in remaining] == [c_exact_offset["id"]]


def test_daily_personal_reminders_job_prunes_old_terminal_commitments_safely(
    env, caplog
):
    caplog.set_level(logging.INFO)
    slot = local("2026-12-20T08:00")
    person = _create_person(CANARY_NAME, aliases=[CANARY_ALIAS])

    old_completed = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": f"{CANARY_SUMMARY} completed",
        },
        now=slot - timedelta(days=120),
    )
    pm.change(
        {"op": "commitment.complete", "id": old_completed["id"]},
        expected_version=1,
        now=slot - timedelta(days=91),
    )

    old_canceled = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "person_to_operator",
            "summary": f"{CANARY_SUMMARY} canceled",
        },
        now=slot - timedelta(days=120),
    )
    pm.change(
        {"op": "commitment.update", "id": old_canceled["id"], "status": "canceled"},
        expected_version=1,
        now=slot - timedelta(days=91),
    )

    recent_completed = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Recent completed",
        },
        now=slot - timedelta(days=100),
    )
    pm.change(
        {"op": "commitment.complete", "id": recent_completed["id"]},
        expected_version=1,
        now=slot - timedelta(days=30),
    )

    active = pm.change(
        {
            "op": "commitment.create",
            "person_id": person["id"],
            "direction": "operator_to_person",
            "summary": "Active due today",
            "due_at": "2026-12-20T12:00:00-05:00",
        },
        now=slot - timedelta(days=120),
    )

    # Read-only due() never prunes.
    assert len(pm.due(slot)) == 1
    assert len(pm.query({"op": "commitment.list", "status": "all"})["commitments"]) == 4

    # Daily scheduled run hard-deletes both >90d terminal commitments and keeps active+recent.
    ingest = _MemoryIngest()
    created = automations.emit_personal_reminders(
        local("2026-12-20T08:00:01"), cron=DAILY, ingest=ingest
    )
    assert len(created) == 1
    remaining = pm.query({"op": "commitment.list", "status": "all"})["commitments"]
    assert {row["id"] for row in remaining} == {active["id"], recent_completed["id"]}

    # Same-day catch-up is a safe idempotent no-op for both reminders and pruning.
    assert (
        automations.catch_up_personal_reminders(
            local("2026-12-20T14:30"), cron=DAILY, ingest=ingest
        )
        == []
    )

    # Logs report counts only and zero third-party PII or record IDs.
    assert "personal commitments pruned: count=2" in caplog.text
    for forbidden in (
        CANARY_NAME,
        CANARY_ALIAS,
        CANARY_SUMMARY,
        old_completed["id"],
        old_canceled["id"],
        person["id"],
    ):
        assert forbidden not in caplog.text


# --- 2. Backup/restore round trip ---------------------------------------------


def test_backup_restore_round_trip_preserves_records_create_ids_and_foreign_keys(
    tmp_path, monkeypatch
):
    monkeypatch.setenv("NM_TZ", "America/Toronto")
    source_data = tmp_path / "source-data"
    backup_root = tmp_path / "backup-ssd"
    restored_data = tmp_path / "restored-data"
    source_data.mkdir()
    backup_root.mkdir()
    restored_data.mkdir()
    monkeypatch.setenv("NM_DATA_DIR", str(source_data))
    monkeypatch.setenv("NM_BACKUP_DIR", str(backup_root))

    # Simulate backup SSD on a distinct device, matching tests/test_backup.py.
    real_stat = Path.stat

    def fake_stat(path: Path, *args, **kwargs):
        res = real_stat(path, *args, **kwargs)
        if path == source_data:
            fields = list(res)
            fields[2] = backup_root.stat().st_dev + 1
            return os.stat_result(fields)
        return res

    monkeypatch.setattr(Path, "stat", fake_stat)

    svc_dir = tmp_path / "services" / "agent"
    svc_dir.mkdir(parents=True)
    (svc_dir / "service.toml").write_text(
        'name = "agent"\nroute = "/agent"\nport = 8107\n'
    )
    manifests = discover(tmp_path)

    watchers.initialize()
    automations.initialize()
    pm.initialize()

    base_now = datetime(2026, 12, 20, 13, 0, tzinfo=UTC)
    live_person_id = str(uuid4())
    deleted_person_id = str(uuid4())
    live_cmt_id = str(uuid4())
    deleted_cmt_id = str(uuid4())
    pruned_cmt_id = str(uuid4())

    person = pm.http_apply_change(
        pm.prepare_http_change(
            {
                "op": "person.create",
                "create_id": live_person_id,
                "display_name": CANARY_NAME,
                "aliases": [CANARY_ALIAS],
                "birthday_month": 2,
                "birthday_day": 29,
                "last_contact_at": "2026-11-20T12:00:00Z",
                "contact_interval_days": 30,
            },
            now=base_now - timedelta(days=120),
        )
    )
    temp_person = pm.http_apply_change(
        pm.prepare_http_change(
            {
                "op": "person.create",
                "create_id": deleted_person_id,
                "display_name": "Temporary Person",
            },
            now=base_now - timedelta(days=10),
        )
    )
    pm.change(
        {"op": "person.delete", "id": temp_person["id"]},
        expected_version=1,
        now=base_now - timedelta(days=9),
    )

    active_cmt = _create_http_commitment(
        person["id"],
        CANARY_SUMMARY,
        create_id=live_cmt_id,
        due_at="2026-12-21T12:00:00Z",
        now=base_now - timedelta(days=10),
    )
    del_cmt = _create_http_commitment(
        person["id"],
        "Explicitly deleted commitment",
        create_id=deleted_cmt_id,
        now=base_now - timedelta(days=10),
    )
    pm.change(
        {"op": "commitment.delete", "id": del_cmt["id"]},
        expected_version=1,
        now=base_now - timedelta(days=9),
    )
    pruned_cmt = _create_http_commitment(
        person["id"],
        "Retention pruned commitment",
        create_id=pruned_cmt_id,
        now=base_now - timedelta(days=120),
    )
    pm.change(
        {"op": "commitment.complete", "id": pruned_cmt["id"]},
        expected_version=1,
        now=base_now - timedelta(days=95),
    )
    assert pm.prune_commitments(base_now) == 1

    # Take a real online backup set and validate snapshot properties.
    snapshot_dir = backup.create_backup(manifests)
    snapshot_db = snapshot_dir / "agent.db"
    assert snapshot_db.is_file()
    assert stat.S_IMODE(snapshot_db.stat().st_mode) == 0o600
    with closing(sqlite3.connect(snapshot_db)) as snap:
        assert snap.execute("PRAGMA integrity_check").fetchall() == [("ok",)]
        assert snap.execute("PRAGMA foreign_key_check").fetchall() == []
        assert snap.execute("PRAGMA journal_mode").fetchone() == ("delete",)

    # Restore snapshot to a clean data directory (no leftover -wal/-shm files).
    target_agent_dir = restored_data / "agent"
    target_agent_dir.mkdir(parents=True)
    shutil.copy2(snapshot_db, target_agent_dir / "agent.db")
    monkeypatch.setenv("NM_DATA_DIR", str(restored_data))
    pm.initialize()

    # 1. Current records preserved with exact fields and versions.
    got_person = pm.http_query({"op": "person.get", "id": live_person_id}, now=base_now)
    assert got_person["display_name"] == CANARY_NAME
    assert got_person["aliases"] == [CANARY_ALIAS]
    assert (got_person["birthday_month"], got_person["birthday_day"]) == (2, 29)
    assert got_person["contact_interval_days"] == 30
    assert [c["id"] for c in got_person["commitments"]] == [active_cmt["id"]]

    # 2. Durable create-ID claims preserved across backup/restore:
    # live UUID replay is idempotent; deleted & retention-pruned UUIDs return 410.
    replayed = pm.http_apply_change(
        pm.prepare_http_change(
            {
                "op": "person.create",
                "create_id": live_person_id,
                "display_name": "Should Not Overwrite",
            },
            now=base_now,
        )
    )
    assert replayed["id"] == live_person_id
    assert replayed["display_name"] == CANARY_NAME

    for family, op, consumed_id in (
        ("people", "person.get", deleted_person_id),
        ("commitments", "commitment.get", deleted_cmt_id),
        ("commitments", "commitment.get", pruned_cmt_id),
    ):
        with pytest.raises(pm.PersonalManagerError) as err:
            pm.http_query({"op": op, "id": consumed_id}, now=base_now)
        assert err.value.code == "create_id_consumed", (family, consumed_id)

    # 3. Foreign keys enforced after restore: invalid parent rejected, delete cascades.
    with closing(connect("agent")) as db:
        assert db.execute("PRAGMA foreign_keys").fetchone()[0] == 1
        assert db.execute("PRAGMA foreign_key_check").fetchall() == []
        with pytest.raises(sqlite3.IntegrityError):
            db.execute(
                """INSERT INTO commitments (
                    id, person_id, direction, summary, due_at, review_on, status,
                    source_channel, source_event_id, completed_at, created_at,
                    updated_at, version
                ) VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?)""",
                (
                    "cmt_orphan",
                    "per_missing",
                    "operator_to_person",
                    "Orphan",
                    None,
                    "2026-12-30",
                    "active",
                    "operator",
                    None,
                    None,
                    "2026-12-20T13:00:00.000+00:00",
                    "2026-12-20T13:00:00.000+00:00",
                    1,
                ),
            )

    deleted = pm.change(
        {"op": "person.delete", "id": live_person_id},
        expected_version=1,
        now=base_now,
    )
    assert deleted["deleted_commitments"] == 1
    assert pm.query({"op": "commitment.list", "status": "all"})["commitments"] == []


# --- 3. Volume encryption parsing & read-only verifier ------------------------


def _plist_bytes(payload: dict) -> bytes:
    return plistlib.dumps(payload)


def _apfs_plist(
    disk_id: str,
    *,
    filevault: object = True,
    encryption: object = True,
    locked: object = False,
    extra: dict | None = None,
) -> dict:
    vol: dict = {
        "DeviceIdentifier": disk_id,
        "Name": CANARY_VOL_NAME,
        "APFSVolumeUUID": CANARY_UUID,
        "MountPoint": CANARY_MOUNT,
        "Locked": locked,
    }
    if filevault is not None:
        vol["FileVault"] = filevault
    if encryption is not None:
        vol["Encryption"] = encryption
    if extra:
        vol.update(extra)
    return {
        "Containers": [
            {
                "ContainerReference": CANARY_CONTAINER,
                "APFSContainerUUID": CANARY_UUID,
                "Volumes": [vol],
            }
        ]
    }


def _info_plist(
    disk_id: str,
    *,
    internal: object = True,
    fs_type: str = "apfs",
    container: str | None = CANARY_CONTAINER,
    extra: dict | None = None,
) -> dict:
    info: dict = {
        "DeviceIdentifier": disk_id,
        "DeviceNode": f"/dev/{disk_id}",
        "VolumeName": CANARY_VOL_NAME,
        "MountPoint": CANARY_MOUNT,
        "VolumeUUID": CANARY_UUID,
        "MediaName": f"SSD {CANARY_SERIAL}",
        "FilesystemType": fs_type,
        "Internal": internal,
    }
    if container is not None:
        info["APFSContainerReference"] = container
    if extra:
        info.update(extra)
    return info


@pytest.mark.parametrize(
    ("stdout", "expected"),
    [
        (
            "Filesystem 512-blocks Used Available Capacity Mounted on\n"
            + "/dev/disk3s5 478724992 200000000 250000000 45% /System/Volumes/Data\n",
            "/dev/disk3s5",
        ),
        (
            "Filesystem 512-blocks Used Available Capacity Mounted on\n"
            + "/dev/disk4s1 1953525168 10000 1953515168 1% /Volumes/External Drive Name\n",
            "/dev/disk4s1",
        ),
        (
            "Filesystem 512-blocks Used Available Capacity Mounted on\n"
            + "//user@server/share 100 10 90 10% /Volumes/share\n",
            None,
        ),
        (
            "Filesystem 512-blocks Used Available Capacity Mounted on\n"
            + "devfs 100 100 0 100% /dev\n",
            None,
        ),
        (
            "Filesystem 512-blocks Used Available Capacity Mounted on\n"
            + "/dev/disk3s5;bad 100 10 90 10% /\n",
            None,
        ),
        ("Filesystem 512-blocks Used Available Capacity Mounted on\n", None),
        ("", None),
        (
            "Filesystem 512-blocks Used Available Capacity Mounted on\n"
            + "/dev/disk3s5 100 10 90 10% /\n"
            + "/dev/disk4s1 100 10 90 10% /Volumes/other\n",
            None,
        ),
    ],
)
def test_parse_df_device_table(stdout, expected):
    from nm_core import storage_encryption as se

    assert se.parse_df_device(stdout) == expected


@pytest.mark.parametrize(
    ("stdout", "expected_state", "expected_reason"),
    [
        ("FileVault is On.\n", "encrypted", "encrypted"),
        (
            "fdesetup: device path = /\nFileVault is On.\n",
            "encrypted",
            "encrypted",
        ),
        (
            "FileVault is On.\nFileVault Master Keychain appears to be installed.\n",
            "encrypted",
            "encrypted",
        ),
        ("FileVault is Off.\n", "unencrypted", "unencrypted"),
        (
            "FileVault is Off.\nDeferred enablement appears to be active for user 'op'.\n",
            "unencrypted",
            "unencrypted",
        ),
        (
            "FileVault is Off. Deferred enablement appears to be active for user 'op'.\n",
            "unencrypted",
            "unencrypted",
        ),
        (
            "FileVault is On.\nEncryption in progress: Percent completed = 42\n",
            "unencrypted",
            "encryption_in_progress",
        ),
        (
            "FileVault is On.\nDecryption in progress: Percent completed = 15\n",
            "unencrypted",
            "decryption_in_progress",
        ),
        (
            "FileVault is On.\nFileVault is Off.\n",
            "unknown",
            "unavailable",
        ),
        ("FileVault is On.\nUnexpected trailing line.\n", "unknown", "unavailable"),
        ("", "unknown", "unavailable"),
        ("Error: Unable to get FileVault status.\n", "unknown", "unavailable"),
    ],
)
def test_parse_fdesetup_status_table(stdout, expected_state, expected_reason):
    from nm_core import storage_encryption as se

    res = se.parse_fdesetup_status(stdout)
    assert (res.state, res.reason) == (expected_state, expected_reason)


@pytest.mark.parametrize(
    ("case", "info", "apfs", "fdesetup", "expected_state", "expected_reason"),
    [
        (
            "internal-apfs-filevault-on",
            _info_plist(CANARY_DISK, internal=True),
            _apfs_plist(CANARY_DISK, filevault=True, encryption=True),
            ("encrypted", "encrypted"),
            "encrypted",
            "encrypted",
        ),
        (
            "apple-silicon-internal-hw-encryption-without-filevault",
            _info_plist(CANARY_DISK, internal=True),
            _apfs_plist(CANARY_DISK, filevault=False, encryption=True),
            ("unencrypted", "unencrypted"),
            "unencrypted",
            "unencrypted",
        ),
        (
            "internal-apfs-filevault-true-but-fdesetup-off",
            _info_plist(CANARY_DISK, internal=True),
            _apfs_plist(CANARY_DISK, filevault=True, encryption=True),
            ("unencrypted", "unencrypted"),
            "unencrypted",
            "unencrypted",
        ),
        (
            "internal-apfs-fdesetup-encrypting",
            _info_plist(CANARY_DISK, internal=True),
            _apfs_plist(CANARY_DISK, filevault=True, encryption=True),
            ("unencrypted", "encryption_in_progress"),
            "unencrypted",
            "encryption_in_progress",
        ),
        (
            "internal-apfs-fdesetup-missing-fails-closed",
            _info_plist(CANARY_DISK, internal=True),
            _apfs_plist(CANARY_DISK, filevault=True, encryption=True),
            None,
            "unknown",
            "unavailable",
        ),
        (
            "external-apfs-encrypted",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(CANARY_DISK, filevault=True, encryption=True),
            None,
            "encrypted",
            "encrypted",
        ),
        (
            "external-apfs-unencrypted",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(CANARY_DISK, filevault=False, encryption=False),
            None,
            "unencrypted",
            "unencrypted",
        ),
        (
            "external-apfs-crypto-migration-in-progress",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(
                CANARY_DISK,
                filevault=True,
                encryption=True,
                extra={"CryptoMigrationOn": True},
            ),
            None,
            "unencrypted",
            "encryption_in_progress",
        ),
        (
            "external-apfs-encryption-in-progress",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(
                CANARY_DISK,
                filevault=True,
                encryption=True,
                extra={"EncryptionInProgress": True},
            ),
            None,
            "unencrypted",
            "encryption_in_progress",
        ),
        (
            "external-apfs-conversion-flags-explicitly-false-and-complete",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(
                CANARY_DISK,
                filevault=True,
                encryption=True,
                locked=False,
                extra={
                    "DecryptionInProgress": False,
                    "EncryptionInProgress": False,
                    "CryptoMigrationOn": False,
                    "ConversionProgress": 100,
                },
            ),
            None,
            "encrypted",
            "encrypted",
        ),
        (
            "external-apfs-decryption-in-progress",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(
                CANARY_DISK,
                filevault=True,
                encryption=True,
                extra={"DecryptionInProgress": True},
            ),
            None,
            "unencrypted",
            "decryption_in_progress",
        ),
        (
            "external-apfs-conversion-progress-partial",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(
                CANARY_DISK,
                filevault=True,
                encryption=True,
                extra={"ConversionProgress": 75},
            ),
            None,
            "unencrypted",
            "encryption_in_progress",
        ),
        (
            "external-apfs-locked-fails-closed",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(CANARY_DISK, filevault=True, encryption=True, locked=True),
            None,
            "unknown",
            "unavailable",
        ),
        (
            "external-apfs-non-bool-filevault-fails-closed",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist(CANARY_DISK, filevault="Yes", encryption=True),
            None,
            "unknown",
            "unavailable",
        ),
        (
            "external-apfs-volume-missing-from-list",
            _info_plist(CANARY_DISK, internal=False),
            _apfs_plist("disk99s99", filevault=True, encryption=True),
            None,
            "unknown",
            "unavailable",
        ),
        (
            "external-apfs-volume-device-fallback-skips-non-dict-siblings",
            _info_plist(CANARY_DISK, internal=False),
            {
                "Containers": [
                    "not-a-dict",
                    {"ContainerReference": "disk98", "Volumes": "not-a-list"},
                    {
                        "ContainerReference": CANARY_CONTAINER,
                        "Volumes": [
                            "bad-volume",
                            {
                                "VolumeDevice": CANARY_DISK,
                                "FileVault": True,
                                "Encryption": True,
                                "Locked": False,
                            },
                        ],
                    },
                ]
            },
            None,
            "encrypted",
            "encrypted",
        ),
        (
            "external-apfs-duplicate-volume-fails-closed",
            _info_plist(CANARY_DISK, internal=False),
            {
                "Containers": [
                    {
                        "ContainerReference": CANARY_CONTAINER,
                        "Volumes": [
                            {
                                "DeviceIdentifier": CANARY_DISK,
                                "FileVault": True,
                                "Encryption": True,
                            },
                            {
                                "DeviceIdentifier": CANARY_DISK,
                                "FileVault": True,
                                "Encryption": True,
                            },
                        ],
                    }
                ]
            },
            None,
            "unknown",
            "unavailable",
        ),
        (
            "external-exfat-unencrypted",
            _info_plist(CANARY_DISK, internal=False, fs_type="exfat", container=None),
            None,
            None,
            "unencrypted",
            "unencrypted",
        ),
        (
            "external-corestorage-encrypted",
            _info_plist(
                CANARY_DISK,
                internal=False,
                fs_type="hfs",
                container=None,
                extra={"CoreStorageEncrypted": True},
            ),
            None,
            None,
            "encrypted",
            "encrypted",
        ),
        (
            "device-identifier-mismatch-fails-closed",
            _info_plist("disk1s1", internal=False),
            _apfs_plist(CANARY_DISK, filevault=True, encryption=True),
            None,
            "unknown",
            "unavailable",
        ),
    ],
)
def test_evaluate_diskutil_encryption_table(
    case, info, apfs, fdesetup, expected_state, expected_reason
):
    from nm_core import storage_encryption as se

    fde = se.VolumeEncryption(*fdesetup) if fdesetup is not None else None
    res = se.evaluate_diskutil_encryption(info, apfs, disk_id=CANARY_DISK, fdesetup=fde)
    assert (res.state, res.reason) == (expected_state, expected_reason), case
    rendered = f"{res!r} {se.format_volume_encryption(res)}"
    for forbidden in (
        CANARY_VOL_NAME,
        CANARY_MOUNT,
        CANARY_DISK,
        CANARY_CONTAINER,
        CANARY_UUID,
        CANARY_SERIAL,
    ):
        assert forbidden not in rendered


@pytest.mark.parametrize(
    ("target", "field", "bad_value"),
    [
        *(
            ("apfs_volume", field, bad)
            for field in (
                "Locked",
                "DecryptionInProgress",
                "EncryptionInProgress",
                "CryptoMigrationOn",
            )
            for bad in ("true", "false", 1, 0, None, [])
        ),
        *(
            ("apfs_info", field, bad)
            for field in (
                "Locked",
                "DecryptionInProgress",
                "EncryptionInProgress",
                "CryptoMigrationOn",
            )
            for bad in ("true", 1, None)
        ),
        *(
            ("non_apfs_info", field, bad)
            for field in (
                "Locked",
                "DecryptionInProgress",
                "EncryptionInProgress",
                "CryptoMigrationOn",
            )
            for bad in ("true", 1, None)
        ),
        *(
            ("apfs_volume", "ConversionProgress", bad)
            for bad in (True, False, "100", "75", None, float("nan"), float("inf"))
        ),
        ("non_apfs_info", "ConversionProgress", True),
        ("apfs_volume", "FileVault", None),
        ("apfs_volume", "Encryption", None),
        ("apfs_volume", "Encryption", 1),
        ("apfs_volume", "Encrypted", "true"),
        ("apfs_info", "Internal", None),
        ("apfs_info", "Internal", "false"),
        ("non_apfs_info", "CoreStorageEncrypted", 1),
    ],
)
def test_evaluate_diskutil_encryption_malformed_types_never_encrypted(
    target, field, bad_value
):
    from nm_core import storage_encryption as se

    fdesetup = se.VolumeEncryption("encrypted", "encrypted")
    if target == "apfs_volume":
        info = _info_plist(CANARY_DISK, internal=False)
        apfs = _apfs_plist(
            CANARY_DISK,
            filevault=True,
            encryption=True,
            extra={field: bad_value},
        )
    elif target == "apfs_info":
        info = _info_plist(CANARY_DISK, internal=False, extra={field: bad_value})
        apfs = _apfs_plist(CANARY_DISK, filevault=True, encryption=True)
    else:
        info = _info_plist(
            CANARY_DISK,
            internal=False,
            fs_type="hfs",
            container=None,
            extra={"CoreStorageEncrypted": True, field: bad_value},
        )
        apfs = None

    res = se.evaluate_diskutil_encryption(
        info, apfs, disk_id=CANARY_DISK, fdesetup=fdesetup
    )
    assert res.state != "encrypted"
    assert (res.state, res.reason) == ("unknown", "unavailable")
    rendered = f"{res!r} {se.format_volume_encryption(res)}"
    for forbidden in (
        CANARY_VOL_NAME,
        CANARY_MOUNT,
        CANARY_DISK,
        CANARY_CONTAINER,
        CANARY_UUID,
        CANARY_SERIAL,
    ):
        assert forbidden not in rendered


@pytest.mark.parametrize(
    ("scenario", "host_expected", "backup_expected", "verified"),
    [
        (
            "both-encrypted",
            ("encrypted", "encrypted"),
            ("encrypted", "encrypted"),
            True,
        ),
        (
            "backup-unencrypted",
            ("encrypted", "encrypted"),
            ("unencrypted", "unencrypted"),
            False,
        ),
        (
            "host-unencrypted",
            ("unencrypted", "unencrypted"),
            ("encrypted", "encrypted"),
            False,
        ),
        (
            "host-fdesetup-nonzero-off",
            ("unencrypted", "unencrypted"),
            ("encrypted", "encrypted"),
            False,
        ),
        (
            "host-fdesetup-nonzero-on-fails-closed",
            ("unknown", "unavailable"),
            ("encrypted", "encrypted"),
            False,
        ),
        (
            "backup-unconfigured",
            ("encrypted", "encrypted"),
            ("unknown", "unconfigured"),
            False,
        ),
        (
            "backup-relative",
            ("encrypted", "encrypted"),
            ("unknown", "unconfigured"),
            False,
        ),
        (
            "backup-missing-read-only",
            ("encrypted", "encrypted"),
            ("unknown", "inaccessible"),
            False,
        ),
        (
            "backup-same-device",
            ("encrypted", "encrypted"),
            ("unknown", "same_device"),
            False,
        ),
        (
            "non-darwin",
            ("unknown", "unsupported_platform"),
            ("unknown", "unsupported_platform"),
            False,
        ),
        (
            "diskutil-timeout",
            ("unknown", "unavailable"),
            ("unknown", "unavailable"),
            False,
        ),
        (
            "malformed-plist",
            ("unknown", "unavailable"),
            ("unknown", "unavailable"),
            False,
        ),
    ],
)
def test_check_storage_encryption_end_to_end_and_zero_leak(
    tmp_path, monkeypatch, scenario, host_expected, backup_expected, verified
):
    from nm_core import storage_encryption as se

    host_dir = tmp_path / "host-data"
    backup_dir = tmp_path / "backup-ssd"
    host_dir.mkdir()
    if scenario != "backup-missing-read-only":
        backup_dir.mkdir()

    monkeypatch.setattr(
        se.sys, "platform", "linux" if scenario == "non-darwin" else "darwin"
    )

    real_stat = os.stat

    def fake_stat(target, *args, **kwargs):
        res = real_stat(target, *args, **kwargs)
        if scenario != "backup-same-device" and Path(target) == backup_dir:
            fields = list(res)
            fields[2] = real_stat(host_dir).st_dev + 1
            return os.stat_result(fields)
        return res

    real_fstat = os.fstat

    def fake_fstat(fd):
        res = real_fstat(fd)
        if (
            scenario != "backup-same-device"
            and backup_dir.exists()
            and res.st_ino == real_stat(backup_dir).st_ino
        ):
            fields = list(res)
            fields[2] = real_stat(host_dir).st_dev + 1
            return os.stat_result(fields)
        return res

    monkeypatch.setattr(se.os, "stat", fake_stat)
    monkeypatch.setattr(se.os, "fstat", fake_fstat)

    host_disk = "disk3s5"
    backup_disk = CANARY_DISK
    host_container = "disk3"

    def fake_run(cmd, **kwargs):
        assert kwargs.get("stdin") is subprocess.DEVNULL
        assert kwargs.get("shell") is not True
        if scenario == "diskutil-timeout" and cmd[0] == "/usr/sbin/diskutil":
            raise subprocess.TimeoutExpired(cmd, 10)
        if cmd[0] == "/bin/df":
            target = Path(cmd[-1])
            dev = (
                f"/dev/{host_disk}"
                if target == host_dir.resolve()
                else f"/dev/{backup_disk}"
            )
            out = (
                "Filesystem 512-blocks Used Available Capacity Mounted on\n"
                f"{dev} 100 10 90 10% {CANARY_MOUNT}\n"
            )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=out.encode(), stderr=CANARY_STDERR.encode()
            )
        if cmd[:3] == ["/usr/sbin/diskutil", "info", "-plist"]:
            if scenario == "malformed-plist":
                return subprocess.CompletedProcess(
                    cmd, 0, stdout=b"<not-a-plist>", stderr=CANARY_STDERR.encode()
                )
            is_host = cmd[3] == f"/dev/{host_disk}"
            payload = _info_plist(
                host_disk if is_host else backup_disk,
                internal=is_host,
                container=host_container if is_host else CANARY_CONTAINER,
            )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_plist_bytes(payload), stderr=CANARY_STDERR.encode()
            )
        if cmd[:4] == ["/usr/sbin/diskutil", "apfs", "list", "-plist"]:
            is_host = cmd[4] == host_container
            disk = host_disk if is_host else backup_disk
            if is_host:
                fv = scenario != "host-unencrypted"
            else:
                fv = scenario != "backup-unencrypted"
            payload = _apfs_plist(
                disk, filevault=fv, encryption=True if is_host else fv
            )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=_plist_bytes(payload), stderr=CANARY_STDERR.encode()
            )
        if cmd == ["/usr/bin/fdesetup", "status"]:
            if scenario == "host-fdesetup-nonzero-off":
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=b"FileVault is Off.\n", stderr=CANARY_STDERR.encode()
                )
            if scenario == "host-fdesetup-nonzero-on-fails-closed":
                return subprocess.CompletedProcess(
                    cmd, 1, stdout=b"FileVault is On.\n", stderr=CANARY_STDERR.encode()
                )
            text = (
                "FileVault is Off.\n"
                if scenario == "host-unencrypted"
                else "FileVault is On.\n"
            )
            return subprocess.CompletedProcess(
                cmd, 0, stdout=text.encode(), stderr=CANARY_STDERR.encode()
            )
        raise AssertionError(f"unexpected command: {cmd}")

    monkeypatch.setattr(se.subprocess, "run", fake_run)

    configured_backup: str | None
    if scenario == "backup-unconfigured":
        configured_backup = None
    elif scenario == "backup-relative":
        configured_backup = "relative/backup"
    else:
        configured_backup = str(backup_dir)

    result = se.check_storage_encryption(host_dir, configured_backup)
    assert (result.host.state, result.host.reason) == host_expected
    assert (result.backup.state, result.backup.reason) == backup_expected
    assert result.verified is verified
    # Read-only: missing backup dir must never be created.
    if scenario == "backup-missing-read-only":
        assert not backup_dir.exists()

    rendered = (
        f"{result!r} {se.format_volume_encryption(result.host)} "
        f"{se.format_volume_encryption(result.backup)}"
    )
    for forbidden in (
        CANARY_VOL_NAME,
        CANARY_MOUNT,
        CANARY_DISK,
        CANARY_CONTAINER,
        CANARY_UUID,
        CANARY_SERIAL,
        CANARY_STDERR,
        str(host_dir),
        str(backup_dir),
        host_disk,
    ):
        assert forbidden not in rendered


# --- 4. Prompt gate, doctor deploy check, and agent status --------------------


def test_provision_gate_keeps_automatic_personal_capture_off_unless_both_volumes_verified(
    tmp_path, monkeypatch
):
    # Fail closed by default when backup/encryption is unverified or unknown.
    monkeypatch.delenv("NM_BACKUP_DIR", raising=False)
    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "missing-data"))
    gated = provision.settings(8107)["AGENTS.md"]
    assert "Automatic personal capture is OFF" in gated
    assert "are the ordinary automatic capture source" not in gated
    assert "## Personal reminders (`agent` event, kind `personal_reminder`)" in gated

    from nm_core import storage_encryption as se

    for state_name, status in (
        (
            "host-unencrypted",
            se.StorageEncryptionStatus(
                se.VolumeEncryption("unencrypted", "unencrypted"),
                se.VolumeEncryption("encrypted", "encrypted"),
            ),
        ),
        (
            "backup-unknown",
            se.StorageEncryptionStatus(
                se.VolumeEncryption("encrypted", "encrypted"),
                se.VolumeEncryption("unknown", "unconfigured"),
            ),
        ),
        (
            "both-encrypted",
            se.StorageEncryptionStatus(
                se.VolumeEncryption("encrypted", "encrypted"),
                se.VolumeEncryption("encrypted", "encrypted"),
            ),
        ),
    ):
        monkeypatch.setattr(
            provision, "check_storage_encryption", lambda *_, current=status: current
        )
        rendered = provision.settings(8107)["AGENTS.md"]
        agents_file = tmp_path / f"{state_name}-AGENTS.md"
        agents_file.write_text(rendered, encoding="utf-8")
        if status.verified:
            assert se.provisioned_personal_capture_state(agents_file) == "enabled"
            assert "Automatic personal capture is ON" in rendered
            assert "are the ordinary automatic capture source" in rendered
            assert "Automatic personal capture is OFF" not in rendered
        else:
            assert se.provisioned_personal_capture_state(agents_file) == "disabled"
            assert "Automatic personal capture is OFF" in rendered
            assert "are the ordinary automatic capture source" not in rendered


@pytest.mark.parametrize(
    ("content", "symlink", "expected"),
    [
        (None, False, "absent"),
        (PRE_S5_S2_AGENTS_MD, False, "enabled"),
        ("People and commitments:\n- Conflicting\n# Channels\n", False, "unknown"),
        (
            "People and commitments:\n"
            + "- Automatic personal capture is OFF (test).\n"
            + "- Automatic personal capture is ON (test).\n"
            + "# Channels\n",
            False,
            "unknown",
        ),
        ("valid-target", True, "unknown"),
    ],
)
def test_provisioned_personal_capture_state_fails_closed(
    tmp_path, content, symlink, expected
):
    from nm_core import storage_encryption as se

    path = tmp_path / "AGENTS.md"
    if symlink:
        target = tmp_path / "outside.md"
        target.write_text(
            "People and commitments:\n- Automatic personal capture is OFF (test).\n# Channels\n",
            encoding="utf-8",
        )
        path.symlink_to(target)
    elif content is not None:
        path.write_text(content, encoding="utf-8")
    assert se.provisioned_personal_capture_state(path) == expected


@pytest.fixture
def loopback_listeners(monkeypatch):
    table = NETSTAT_HEADER + netstat_row("tcp4", "127.0.0.1.8080", "caddy:1")
    monkeypatch.setattr("nm_platform.doctor._listen_table", lambda: table)


@pytest.mark.usefixtures("loopback_listeners")
@pytest.mark.parametrize(
    ("host_state", "backup_state", "agents_md", "expected_rc", "expected_failed"),
    [
        ("encrypted", "encrypted", "enabled", 0, []),
        ("encrypted", "encrypted", "disabled", 0, []),
        ("encrypted", "unencrypted", "disabled", 0, []),
        ("encrypted", "unknown", "absent", 0, []),
        (
            "encrypted",
            "unencrypted",
            "enabled",
            1,
            ["agent personal automatic capture"],
        ),
        (
            "unknown",
            "encrypted",
            "pre-s5-s2",
            1,
            ["agent personal automatic capture"],
        ),
        (
            "encrypted",
            "encrypted",
            "corrupted",
            1,
            ["agent personal automatic capture"],
        ),
    ],
)
def test_doctor_verifies_volume_encryption_and_enforces_capture_gate_without_leaks(
    tmp_path,
    monkeypatch,
    capsys,
    host_state,
    backup_state,
    agents_md,
    expected_rc,
    expected_failed,
):
    from nm_core import storage_encryption as se

    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    monkeypatch.delenv("NM_AGENT_WEBHOOK_PORT", raising=False)
    monkeypatch.delenv("LINQ_WEBHOOK_SECRET", raising=False)
    data_dir = tmp_path / f"data-{CANARY_VOL_NAME}"
    data_dir.mkdir()
    monkeypatch.setenv("NM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NM_BACKUP_DIR", CANARY_MOUNT)

    env_file = tmp_path / ".env"
    env_file.write_text(
        serve_env(monkeypatch) + f"LINQ_WEBHOOK_SECRET={CANARY_SECRET}\n"
    )
    env_file.chmod(0o600)

    artifacts = artifacts_fixture(tmp_path)
    agent_dir = tmp_path / "services" / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "service.toml").write_text(
        'name = "agent"\nroute = "/agent"\nport = 8107\n'
    )
    agent = next(m for m in cli.discover(tmp_path) if m.name == "agent")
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
    for manifest in (artifacts, agent):
        (tmp_path / f"{manifest.name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": service_args(tmp_path, manifest)})
        )

    zeta_home = Path(zeta_environment(data_dir)["ZETA_HOME"])
    if agents_md != "absent":
        zeta_home.mkdir(parents=True)
        if agents_md == "enabled":
            verified_status = se.StorageEncryptionStatus(
                se.VolumeEncryption("encrypted", "encrypted"),
                se.VolumeEncryption("encrypted", "encrypted"),
            )
            text = provision.settings(8107, storage_encryption=verified_status)[
                "AGENTS.md"
            ]
        elif agents_md == "disabled":
            unverified_status = se.StorageEncryptionStatus(
                se.VolumeEncryption("unencrypted", "unencrypted"),
                se.VolumeEncryption("unknown", "unconfigured"),
            )
            text = provision.settings(8107, storage_encryption=unverified_status)[
                "AGENTS.md"
            ]
        elif agents_md == "pre-s5-s2":
            text = PRE_S5_S2_AGENTS_MD
        else:
            text = "corrupted rules"
        (zeta_home / "AGENTS.md").write_text(text, encoding="utf-8")

    mock_enc = se.StorageEncryptionStatus(
        se.VolumeEncryption(
            host_state, "unavailable" if host_state == "unknown" else host_state
        ),
        se.VolumeEncryption(
            backup_state, "unavailable" if backup_state == "unknown" else backup_state
        ),
    )
    monkeypatch.setattr(
        "nm_platform.doctor.check_storage_encryption", lambda *_: mock_enc
    )
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else funnel_status(),
    )
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )

    failed: list[str] = []
    rc = cli.doctor(
        tmp_path,
        tmp_path,
        {"artifacts": artifacts, "agent": agent},
        config,
        lambda: lambda name: (tmp_path / f"{name}.plist", "running"),
        failed,
    )
    captured = capsys.readouterr()
    combined = captured.out + captured.err
    assert rc == expected_rc, combined
    assert failed == expected_failed
    assert "agent host volume encryption:" in captured.out
    assert "agent backup volume encryption:" in captured.out
    assert "agent personal automatic capture:" in captured.out
    for forbidden in (
        CANARY_VOL_NAME,
        CANARY_MOUNT,
        CANARY_DISK,
        CANARY_UUID,
        CANARY_SERIAL,
        CANARY_SECRET,
        str(data_dir),
    ):
        assert forbidden not in combined


def test_agent_status_reports_safe_personal_capture_state_without_leaks(
    tmp_path, monkeypatch
):
    from nm_core import storage_encryption as se
    from nm_svc_agent import main_service

    monkeypatch.setenv("NM_DATA_DIR", str(tmp_path / "data"))
    zeta_home = Path(zeta_environment(tmp_path / "data")["ZETA_HOME"])
    zeta_home.mkdir(parents=True)

    reader_threads: list[int] = []
    real_reader = main_service.provisioned_personal_capture_state

    def spy_reader(path: Path):
        reader_threads.append(threading.get_ident())
        return real_reader(path)

    monkeypatch.setattr(main_service, "provisioned_personal_capture_state", spy_reader)

    async def check():
        loop_thread = threading.get_ident()
        _, _, client, _ = await mounted()
        try:
            # Absent AGENTS.md -> disabled.
            r0 = (await client.get("/agent/api/status")).json()
            assert r0["personal_capture"] == {"automatic": False, "state": "disabled"}

            # Provisioned OFF -> disabled.
            off_status = se.StorageEncryptionStatus(
                se.VolumeEncryption("unencrypted", "unencrypted"),
                se.VolumeEncryption("encrypted", "encrypted"),
            )
            (zeta_home / "AGENTS.md").write_text(
                provision.settings(8107, storage_encryption=off_status)["AGENTS.md"],
                encoding="utf-8",
            )
            r1 = (await client.get("/agent/api/status")).json()
            assert r1["personal_capture"] == {"automatic": False, "state": "disabled"}

            # Provisioned ON -> enabled.
            on_status = se.StorageEncryptionStatus(
                se.VolumeEncryption("encrypted", "encrypted"),
                se.VolumeEncryption("encrypted", "encrypted"),
            )
            (zeta_home / "AGENTS.md").write_text(
                provision.settings(8107, storage_encryption=on_status)["AGENTS.md"],
                encoding="utf-8",
            )
            r2 = (await client.get("/agent/api/status")).json()
            assert r2["personal_capture"] == {"automatic": True, "state": "enabled"}

            # Unrecognized AGENTS.md -> unknown.
            (zeta_home / "AGENTS.md").write_text("corrupted rules", encoding="utf-8")
            r3 = (await client.get("/agent/api/status")).json()
            assert r3["personal_capture"] == {"automatic": None, "state": "unknown"}

            assert len(reader_threads) == 4
            assert all(tid != loop_thread for tid in reader_threads)
        finally:
            await client.aclose()

    asyncio.run(check())

    # agent_status allowlist rejects arbitrary injected strings.
    described = agent_status.describe(
        {
            "engine": "connecting",
            "personal_capture": {"state": CANARY_VOL_NAME},
        }
    )
    assert "personal capture: unknown" in described
    assert CANARY_VOL_NAME not in described


@pytest.mark.usefixtures("loopback_listeners")
def test_doctor_json_reports_only_safe_check_name_without_volume_or_secret_leaks(
    tmp_path, monkeypatch, capsys
):
    import json
    import sys

    from nm_core import storage_encryption as se

    repo = tmp_path.resolve()
    monkeypatch.setattr(cli, "REPO", repo)
    monkeypatch.setattr(Path, "home", lambda: repo)
    monkeypatch.setattr(cli.os, "getuid", lambda: 501)
    data_dir = repo / f"data-{CANARY_VOL_NAME}"
    data_dir.mkdir()
    monkeypatch.setenv("NM_HOME", str(repo))
    monkeypatch.setenv("NM_DATA_DIR", str(data_dir))
    monkeypatch.setenv("NM_BACKUP_DIR", CANARY_MOUNT)
    monkeypatch.setenv("NM_GITHUB_REPOS", "")
    monkeypatch.delenv("NM_AGENT_WEBHOOK_PORT", raising=False)
    monkeypatch.delenv("LINQ_WEBHOOK_SECRET", raising=False)
    env_file = repo / ".env"
    env_file.write_text(
        serve_env(monkeypatch) + f"LINQ_WEBHOOK_SECRET={CANARY_SECRET}\n"
    )
    env_file.chmod(0o600)

    artifacts = artifacts_fixture(repo)
    agent_dir = repo / "services" / "agent"
    agent_dir.mkdir(parents=True)
    (agent_dir / "service.toml").write_text(
        'name = "agent"\nroute = "/agent"\nport = 8107\n'
    )
    agent = next(m for m in cli.discover(repo) if m.name == "agent")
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
    for manifest in (artifacts, agent):
        (repo / f"{manifest.name}.plist").write_bytes(
            plistlib.dumps({"ProgramArguments": service_args(repo, manifest)})
        )

    zeta_home = Path(zeta_environment(data_dir)["ZETA_HOME"])
    zeta_home.mkdir(parents=True)
    (zeta_home / "AGENTS.md").write_text(PRE_S5_S2_AGENTS_MD, encoding="utf-8")

    class Jobs:
        def __init__(self, _agents):
            pass

        def inspect(self, name):
            return repo / f"{name}.plist", "running"

    monkeypatch.setattr(cli, "Jobs", Jobs)
    monkeypatch.setattr(
        "nm_platform.doctor.check_storage_encryption",
        lambda *_: se.StorageEncryptionStatus(
            se.VolumeEncryption("encrypted", "encrypted"),
            se.VolumeEncryption("unencrypted", "unencrypted"),
        ),
    )
    monkeypatch.setattr(
        "nm_platform.doctor._read_json",
        lambda *args: adapted_caddy() if args[0] == "caddy" else funnel_status(),
    )
    monkeypatch.setattr(
        "nm_platform.doctor.latest_backup",
        lambda *_: datetime.now(UTC) - timedelta(hours=1),
    )
    monkeypatch.setattr(sys, "argv", ["nm", "doctor", "--json"])
    assert cli.main() == 1
    captured = capsys.readouterr()
    assert json.loads(captured.out) == {"failed": ["agent personal automatic capture"]}
    combined = captured.out + captured.err
    for forbidden in (
        CANARY_VOL_NAME,
        CANARY_MOUNT,
        CANARY_DISK,
        CANARY_UUID,
        CANARY_SERIAL,
        CANARY_SECRET,
        str(data_dir),
    ):
        assert forbidden not in combined
