"""Focused HTTP API tests for media candidates list/detail, bounds, privacy, CAS, and RequestGuard."""

from __future__ import annotations

import logging
import os
from pathlib import Path

import pytest
from fastapi.testclient import TestClient
from nm_svc_media import storage
from nm_svc_media.app import create_app
from nm_svc_media.config import (
    DEFAULT_RESERVE_BYTES,
    DEFAULT_WARNING_BYTES,
    ENV_JELLYFIN_API_KEY,
    ENV_JELLYFIN_API_ORIGIN,
    ENV_JELLYFIN_WEB_URL,
    ENV_MEDIA_ROOT,
    ENV_MEDIA_VOLUME_UUID,
    load_config,
)
from nm_svc_media.jellyfin import JellyfinProbeResult
from nm_svc_media.model import (
    MAX_CANDIDATE_LIST_LIMIT,
    MAX_CANDIDATE_LIST_OFFSET,
    MAX_DETAIL_FILES,
    CandidateFileInput,
    CandidateRecord,
)
from nm_svc_media.mount import MountCheckResult

CANARY_ROOT = "/Volumes/canary-disk-99/private-media-root"
CANARY_UUID = "99999999-8888-4777-8666-555555555555"
CANARY_ORIGIN = "http://127.0.0.1:18996"
CANARY_WEB_URL = "https://canary-jellyfin.example.ts.net:8920"
CANARY_API_KEY = "canary-secret-key-never-leak-7777"
CANARY_SHA = "c" * 64


def _make_app(db_path: Path):
    cfg = load_config(
        {
            ENV_MEDIA_ROOT: CANARY_ROOT,
            ENV_MEDIA_VOLUME_UUID: CANARY_UUID,
            ENV_JELLYFIN_API_ORIGIN: CANARY_ORIGIN,
            ENV_JELLYFIN_WEB_URL: CANARY_WEB_URL,
            ENV_JELLYFIN_API_KEY: CANARY_API_KEY,
        }
    )
    return create_app(
        config_loader=lambda: cfg,
        mount_checker=lambda _c: MountCheckResult(
            ok=True,
            reason=None,
            layout_verified=True,
            free_bytes=DEFAULT_RESERVE_BYTES + DEFAULT_WARNING_BYTES,
        ),
        jellyfin_prober=lambda _c: JellyfinProbeResult(state="reachable", reason=None),
        database=db_path,
        enable_scheduler=False,
    )


def _seed_review_candidate(
    db_path: Path,
    *,
    video_name: str,
    subtitle_names: tuple[str, ...] = (),
    ino_base: int,
    parsed_title: str | None = "Harbor Lights",
    parsed_year: int | None = None,
    review_reason: str = "year_missing",
    ts: str = "2026-06-01T12:00:00.000000Z",
) -> CandidateRecord:
    files = [
        CandidateFileInput(
            kind="video",
            current_relpath=f"incoming/{video_name}",
            source_dev=42,
            source_ino=ino_base,
            size=4_200_000,
            mtime_ns=1_700_000_000_000_000_000,
            sha256=CANARY_SHA,
            capture_phase="source",
            source_relpath=f"incoming/{video_name}",
            dest_basename=video_name,
        )
    ]
    for idx, sub_name in enumerate(subtitle_names, start=1):
        files.append(
            CandidateFileInput(
                kind="subtitle",
                current_relpath=f"incoming/{sub_name}",
                source_dev=42,
                source_ino=ino_base + idx,
                size=1024 * idx,
                mtime_ns=1_700_000_000_000_000_000,
                sha256=f"{idx:064x}",
                capture_phase="source",
                source_relpath=f"incoming/{sub_name}",
                dest_basename=sub_name,
            )
        )
    cand = storage.create_observed_candidate(
        source_relpath=f"incoming/{video_name}",
        files=files,
        state="observing",
        location="incoming",
        now=ts,
        database=db_path,
    )
    cand = storage.commit_review_placement_plan(
        cand.id,
        expected_version=cand.version,
        files=files,
        review_reason=review_reason,
        parsed_title=parsed_title,
        parsed_year=parsed_year,
        proposed_title=parsed_title,
        proposed_year=parsed_year,
        now=ts,
        database=db_path,
    )
    return storage.commit_review_placed(
        cand.id,
        expected_version=cand.version,
        review_dir_relpath=f"review/{cand.id}",
        now=ts,
        database=db_path,
    )


def _seed_imported_candidate(
    db_path: Path,
    *,
    video_name: str,
    title: str,
    year: int,
    ino_base: int,
    ts: str,
) -> tuple[CandidateRecord, str]:
    cand = _seed_review_candidate(
        db_path,
        video_name=video_name,
        ino_base=ino_base,
        parsed_title=title,
        parsed_year=year,
        ts=ts,
    )
    queued, plan = storage.queue_review_import(
        cand.id,
        expected_version=cand.version,
        title=title,
        year=year,
        now=ts,
        database=db_path,
    )
    imported, imp_record = storage.commit_import_published(
        queued.id,
        expected_version=queued.version,
        target_dir_relpath=plan.target_dir_relpath,
        now=ts,
        database=db_path,
    )
    return imported, imp_record.id


def test_candidates_list_default_actionable_ordering_filters_and_bounds(tmp_path: Path):
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    # Seed across actionable + non-actionable states with explicit timestamps.
    c_obs = storage.create_observed_candidate(
        source_relpath="incoming/observing_clip.mkv",
        files=[
            CandidateFileInput(
                kind="video",
                current_relpath="incoming/observing_clip.mkv",
                source_dev=42,
                source_ino=100,
                size=1000,
                mtime_ns=1_700_000_000_000_000_000,
            )
        ],
        state="observing",
        location="incoming",
        now="2026-06-01T15:00:00.000000Z",
        database=db_path,
    )
    c_review_old = _seed_review_candidate(
        db_path,
        video_name="older_review.mkv",
        subtitle_names=("older_review.en.srt",),
        ino_base=200,
        ts="2026-06-01T12:00:00.000000Z",
    )
    c_queued_base = _seed_review_candidate(
        db_path,
        video_name="queued_film.mkv",
        ino_base=300,
        ts="2026-06-01T12:30:00.000000Z",
    )
    c_queued, _ = storage.queue_review_import(
        c_queued_base.id,
        expected_version=c_queued_base.version,
        title="Queued Film",
        year=2021,
        now="2026-06-01T13:00:00.000000Z",
        database=db_path,
    )
    c_blocked = _seed_review_candidate(
        db_path,
        video_name="blocked_film.mkv",
        ino_base=400,
        ts="2026-06-01T13:30:00.000000Z",
    )
    c_blocked = storage.mark_candidate_blocked_space(
        c_blocked.id,
        expected_version=c_blocked.version,
        location="review",
        has_import_plan=False,
        now="2026-06-01T13:45:00.000000Z",
        database=db_path,
    )
    c_conflict = _seed_review_candidate(
        db_path,
        video_name="conflict_film.mkv",
        ino_base=500,
        ts="2026-06-01T14:00:00.000000Z",
    )
    c_conflict = storage.mark_c2_conflict(
        c_conflict.id,
        expected_version=c_conflict.version,
        location="staging",
        review_reason="source_changed",
        now="2026-06-01T14:15:00.000000Z",
        database=db_path,
    )
    c_imported, _imp_id = _seed_imported_candidate(
        db_path,
        video_name="done_film.mkv",
        title="Done Film",
        year=2020,
        ino_base=600,
        ts="2026-06-01T16:00:00.000000Z",
    )

    with TestClient(_make_app(db_path)) as client:
        # Default list returns only actionable states, newest updated_at first.
        res = client.get("/media/api/candidates")
        assert res.status_code == 200
        assert res.headers["cache-control"] == "no-store"
        body = res.json()
        assert body["total"] == 4
        assert body["has_more"] is False
        assert body["states"] == ["review", "queued", "blocked_space", "conflict"]
        assert [item["id"] for item in body["items"]] == [
            c_conflict.id,
            c_blocked.id,
            c_queued.id,
            c_review_old.id,
        ]
        # Observing and imported are excluded from default actionable list.
        ids = {item["id"] for item in body["items"]}
        assert c_obs.id not in ids
        assert c_imported.id not in ids

        # Verify summary metadata fields and can_manual_import.
        by_id = {item["id"]: item for item in body["items"]}
        assert by_id[c_review_old.id]["display_name"] == "older_review.mkv"
        assert by_id[c_review_old.id]["can_manual_import"] is True
        assert by_id[c_review_old.id]["file_count"] == 2
        assert by_id[c_review_old.id]["subtitle_count"] == 1
        assert by_id[c_queued.id]["can_manual_import"] is False
        assert (
            by_id[c_queued.id]["proposed_target"]
            == "Movies/Queued Film (2021)/Queued Film (2021).mkv"
        )
        assert by_id[c_conflict.id]["review_reason"] == "source_changed"

        # Pagination bounds.
        page1 = client.get("/media/api/candidates?limit=2&offset=0").json()
        assert len(page1["items"]) == 2
        assert page1["total"] == 4
        assert page1["has_more"] is True
        page2 = client.get("/media/api/candidates?limit=2&offset=2").json()
        assert len(page2["items"]) == 2
        assert page2["has_more"] is False
        assert [i["id"] for i in page1["items"] + page2["items"]] == [
            c_conflict.id,
            c_blocked.id,
            c_queued.id,
            c_review_old.id,
        ]

        # Explicit comma-separated and repeated state filters.
        imported_only = client.get("/media/api/candidates?state=imported").json()
        assert [i["id"] for i in imported_only["items"]] == [c_imported.id]
        assert imported_only["items"][0]["delivery_state"] == "pending"

        multi = client.get(
            "/media/api/candidates?state=review,imported&state=queued"
        ).json()
        assert multi["states"] == ["review", "imported", "queued"]
        assert len(multi["items"]) == 3

        # Bounds and state validation rejections (never echo bad input).
        for bad_url, expected_code in [
            ("/media/api/candidates?limit=0", "invalid_limit"),
            (
                f"/media/api/candidates?limit={MAX_CANDIDATE_LIST_LIMIT + 1}",
                "invalid_limit",
            ),
            ("/media/api/candidates?offset=-1", "invalid_offset"),
            (
                f"/media/api/candidates?offset={MAX_CANDIDATE_LIST_OFFSET + 1}",
                "invalid_offset",
            ),
            (
                "/media/api/candidates?state=not_a_real_state_xyz",
                "invalid_state_filter",
            ),
            ("/media/api/candidates?state=", "invalid_state_filter"),
            ("/media/api/candidates?state=review,", "invalid_state_filter"),
        ]:
            bad = client.get(bad_url)
            assert bad.status_code == 422, bad_url
            assert bad.headers["cache-control"] == "no-store"
            assert bad.json()["code"] == expected_code
            assert "not_a_real_state_xyz" not in bad.text


def test_candidate_detail_privacy_bounded_files_and_delivery_states(
    tmp_path: Path, caplog
):
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)

    # Candidate with more than MAX_DETAIL_FILES companion subtitles to prove detail file cap.
    many_subs = tuple(f"long_movie.en{i:02d}.srt" for i in range(MAX_DETAIL_FILES + 4))
    c_many = _seed_review_candidate(
        db_path,
        video_name="long_movie.mkv",
        subtitle_names=many_subs,
        ino_base=1000,
    )

    # Imported candidate with one delivered and one pending-with-error outbox.
    c_imp, imp_id = _seed_imported_candidate(
        db_path,
        video_name="harbor_story.mkv",
        title="Harbor Story",
        year=2023,
        ino_base=2000,
        ts="2026-06-01T12:00:00.000000Z",
    )
    storage.mark_outbox_delivered(
        imp_id,
        "timeline_post",
        now="2026-06-01T12:01:00.000000Z",
        database=db_path,
    )
    storage.record_outbox_retry(
        imp_id,
        "jellyfin_refresh",
        next_attempt_at="2026-06-01T12:05:00.000000Z",
        error_code="jellyfin_unreachable",
        database=db_path,
    )

    with (
        caplog.at_level(logging.DEBUG, logger="nm_core.media"),
        TestClient(_make_app(db_path)) as client,
    ):
        res_many = client.get(f"/media/api/candidates/{c_many.id}")
        assert res_many.status_code == 200
        assert res_many.headers["cache-control"] == "no-store"
        dmany = res_many.json()
        assert dmany["file_count"] == MAX_DETAIL_FILES + 5
        assert dmany["files_truncated"] is True
        assert len(dmany["files"]) == MAX_DETAIL_FILES
        assert dmany["can_manual_import"] is True
        # File rows expose only bounded basename, kind, size, capture_phase.
        assert set(dmany["files"][0].keys()) == {
            "kind",
            "name",
            "size",
            "capture_phase",
        }
        assert "/" not in dmany["files"][0]["name"]

        res_imp = client.get(f"/media/api/candidates/{c_imp.id}")
        assert res_imp.status_code == 200
        assert res_imp.headers["cache-control"] == "no-store"
        dimp = res_imp.json()
        assert dimp["can_manual_import"] is False
        assert dimp["delivery_state"] == "pending"
        assert dimp["import_record"]["title"] == "Harbor Story"
        assert dimp["import_record"]["year"] == 2023
        assert len(dimp["deliveries"]) == 2
        outbox_by_kind = {d["kind"]: d for d in dimp["deliveries"]}
        assert outbox_by_kind["timeline_post"]["state"] == "delivered"
        assert outbox_by_kind["jellyfin_refresh"]["state"] == "pending"
        assert (
            outbox_by_kind["jellyfin_refresh"]["last_error_code"]
            == "jellyfin_unreachable"
        )

        # Invalid & missing IDs.
        bad_id = client.get("/media/api/candidates/not-a-valid-id")
        assert bad_id.status_code == 422
        assert bad_id.headers["cache-control"] == "no-store"
        assert bad_id.json()["code"] == "invalid_id"

        missing = client.get(f"/media/api/candidates/{'f' * 32}")
        assert missing.status_code == 404
        assert missing.headers["cache-control"] == "no-store"
        assert missing.json()["code"] == "candidate_not_found"

        # Disallowed surface checks: no delete, no search, no raw path endpoints.
        for method, path in [
            ("DELETE", f"/media/api/candidates/{c_many.id}"),
            ("GET", "/media/api/search"),
            ("POST", "/media/api/candidates"),
        ]:
            resp = client.request(method, path)
            assert resp.status_code in (404, 405), (method, path)
            assert resp.headers["cache-control"] == "no-store"

        combined = res_many.text + res_imp.text + caplog.text

    # Privacy canaries and filesystem internals must never leak.
    for secret in (
        CANARY_ROOT,
        CANARY_UUID,
        CANARY_ORIGIN,
        CANARY_WEB_URL,
        CANARY_API_KEY,
        CANARY_SHA,
        ".staging/",
        "source_ino",
        "source_dev",
        "provider_id",
    ):
        assert secret not in combined
        assert secret.lower() not in combined.lower()


def test_manual_import_cas_202_stale_409_request_guard_and_zero_fs_ops(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
):
    db_path = tmp_path / "media.db"
    storage.initialize(db_path)
    cand = _seed_review_candidate(
        db_path,
        video_name="sunset_drive.mkv",
        subtitle_names=("sunset_drive.en.srt",),
        ino_base=3000,
    )

    def _forbid(name: str):
        def _blocked(*_args, **_kwargs):
            raise AssertionError(f"HTTP handler performed filesystem op: {name}")

        return _blocked

    monkeypatch.setattr(os, "rename", _forbid("os.rename"))
    monkeypatch.setattr(os, "replace", _forbid("os.replace"))
    monkeypatch.setattr(os, "unlink", _forbid("os.unlink"))
    monkeypatch.setattr(os, "scandir", _forbid("os.scandir"))

    with TestClient(_make_app(db_path)) as client:
        # Cross-origin mutation rejected by RequestGuard with 403 and no-store.
        blocked = client.post(
            f"/media/api/candidates/{cand.id}/import",
            headers={"Origin": "https://evil.example.invalid"},
            json={
                "expected_version": cand.version,
                "title": "Sunset Drive",
                "year": 2024,
            },
        )
        assert blocked.status_code == 403
        assert blocked.headers["cache-control"] == "no-store"

        # Stale version returns 409 without mutating the candidate.
        stale = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": cand.version + 1,
                "title": "Sunset Drive",
                "year": 2024,
            },
        )
        assert stale.status_code == 409
        assert stale.headers["cache-control"] == "no-store"
        assert stale.json()["code"] == "version_conflict"

        # Exact version queues cleanly with HTTP 202 (no move performed).
        queued = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": cand.version,
                "title": "Sunset Drive",
                "year": 2024,
            },
        )
        assert queued.status_code == 202
        assert queued.headers["cache-control"] == "no-store"
        qbody = queued.json()
        assert qbody["status"] == "queued"
        assert qbody["state"] == "queued"
        assert qbody["location"] == "review"
        assert qbody["version"] == cand.version + 1
        assert (
            qbody["target_relpath"]
            == "Movies/Sunset Drive (2024)/Sunset Drive (2024).mkv"
        )

        # Detail endpoint reflects queued state and plan immediately.
        detail = client.get(f"/media/api/candidates/{cand.id}").json()
        assert detail["state"] == "queued"
        assert detail["can_manual_import"] is False
        assert detail["plan"]["phase"] == "planned"
        assert detail["plan"]["normalized_title"] == "Sunset Drive"

        # Repeated submit with updated version returns 409 already_queued.
        repeat = client.post(
            f"/media/api/candidates/{cand.id}/import",
            json={
                "expected_version": qbody["version"],
                "title": "Sunset Drive",
                "year": 2024,
            },
        )
        assert repeat.status_code == 409
        assert repeat.headers["cache-control"] == "no-store"
        assert repeat.json()["code"] == "already_queued"
