"""Ingest order, archive, spanning, vault, rebuild, webhook, eviction, export."""

from __future__ import annotations

from datetime import datetime, timedelta
from pathlib import Path

from sqlalchemy import select
from sqlalchemy.orm import selectinload

from jellytape.catalog import apply_sync, plan_mirror_rebuilds, vault_tapes
from jellytape.db import session_scope
from jellytape.eviction import evict_until_safe, offload_unwatched
from jellytape.ingest import ingest_library
from jellytape.models import (
    FileCategory,
    InventoryStatus,
    Job,
    JobStatus,
    JobType,
    MediaInventory,
    MediaTapeLocation,
    Tape,
    TapeStatus,
)
from jellytape.util import sha256_file, utcnow
from jellytape.webhooks import handle_webhook
from tests.conftest import LibraryEnv, write_bytes, write_poster


def sync(env: LibraryEnv) -> dict:
    snapshot = env.driver.refresh_status()
    with session_scope() as session:
        return apply_sync(session, snapshot, env.cfg)


def seed_library(env: LibraryEnv) -> dict[str, object]:
    movie = env.movies / "Zed (1990)" / "Zed (1990).mkv"
    nfo = env.movies / "Zed (1990)" / "Zed (1990).nfo"
    poster = env.movies / "Zed (1990)" / "Zed (1990)-poster.jpg"
    episode = env.tv / "Alpha (2001)" / "Season 01" / "Alpha - S01E01.mkv"
    subtitle = env.tv / "Alpha (2001)" / "Season 01" / "Alpha - S01E01.en.srt"
    episode2 = env.tv / "Alpha (2001)" / "Season 01" / "Alpha - S01E02.mkv"
    write_bytes(movie, b"Z" * 1200)
    write_bytes(nfo, b"<movie>Zed</movie>")
    poster_bytes = write_poster(poster)
    write_bytes(episode, b"E1" * 300)
    write_bytes(subtitle, b"1\n00:00:00,000 --> 00:00:01,000\nHello\n")
    write_bytes(episode2, b"E2" * 300)
    items = [
        {
            "Id": "movie-zed",
            "Type": "Movie",
            "Path": str(movie),
            "DateCreated": "1990-01-01T00:00:00Z",
            "Name": "Zed",
        },
        {
            "Id": "ep1",
            "Type": "Episode",
            "Path": str(episode),
            "DateCreated": "2001-06-01T00:00:00Z",
            "SeriesName": "Alpha (2001)",
            "ParentIndexNumber": 1,
            "IndexNumber": 1,
        },
        {
            "Id": "ep2",
            "Type": "Episode",
            "Path": str(episode2),
            "DateCreated": "2010-06-01T00:00:00Z",
            "SeriesName": "Alpha (2001)",
            "ParentIndexNumber": 1,
            "IndexNumber": 2,
        },
    ]
    return {
        "movie": movie,
        "nfo": nfo,
        "poster": poster,
        "poster_bytes": poster_bytes,
        "episode": episode,
        "subtitle": subtitle,
        "episode2": episode2,
        "items": items,
    }


def run_ingest(env: LibraryEnv, items: list[dict]) -> dict:
    with session_scope() as session:
        return ingest_library(session, env.cfg, jellyfin_items=items)


def jobs() -> list[tuple]:
    with session_scope() as session:
        rows = session.scalars(select(Job).order_by(Job.created_at, Job.id)).all()
        return [
            (row.created_at, row.target_copy_number, row.inventory.local_path, row.job_type.value, row.priority, row.status.value)
            for row in rows
        ]


def inventory() -> list[MediaInventory]:
    with session_scope() as session:
        rows = session.scalars(
            select(MediaInventory).options(
                selectinload(MediaInventory.locations).selectinload(MediaTapeLocation.tape),
                selectinload(MediaInventory.sidecars),
            )
        ).all()
        session.expunge_all()
        return list(rows)


def test_ingest_is_oldest_first_and_links_sidecars(env: LibraryEnv):
    media = seed_library(env)
    result = run_ingest(env, media["items"])
    assert result["created"] == 6
    rows = inventory()
    by_name = {PathName(row.local_path): row for row in rows}
    video = by_name["Alpha - S01E01.mkv"]
    subtitle = by_name["Alpha - S01E01.en.srt"]
    poster = by_name["Zed (1990)-poster.jpg"]
    assert video.never_evict is False
    assert video.file_category == FileCategory.video
    assert video.media_type.value == "episode"
    assert video.series_name == "Alpha (2001)"
    assert video.season_number == 1
    assert video.episode_number == 1
    assert subtitle.never_evict is True
    assert subtitle.file_category == FileCategory.sidecar
    assert subtitle.parent_media_id == video.id
    assert poster.never_evict is True
    assert poster.parent_media_id == by_name["Zed (1990).mkv"].id
    queued = jobs()
    assert queued[0][2].endswith("Zed (1990).mkv")
    assert queued[0][1] == 1
    assert queued[0][0] < queued[-1][0]
    zed_jobs = [job for job in queued if "Zed (1990)" in job[2]]
    alpha_jobs = [job for job in queued if "Alpha" in job[2]]
    assert zed_jobs[-1][0] <= alpha_jobs[0][0]
    # Both copies are queued, video and its sidecars together, copy 1 before copy 2.
    first_group = [job for job in queued if job[0] == queued[0][0]]
    assert [job[1] for job in first_group].count(1) == [job[1] for job in first_group].count(2)


def test_archive_writes_hierarchy_checksums_and_refuses_to_span(tmp_path):
    from jellytape.config import SimulatedTapeConfig
    from tests.conftest import LibraryEnv

    env = LibraryEnv(
        tmp_path,
        capacity_bytes=2_000,
        safety_buffer_bytes=200,
        tapes=[
            SimulatedTapeConfig("P00001L8", 1, "primary"),
            SimulatedTapeConfig("P00002L8", 2, "primary"),
            SimulatedTapeConfig("M00001L8", 3, "mirror"),
            SimulatedTapeConfig("M00002L8", 4, "mirror"),
        ],
    )
    try:
        older = env.movies / "Older" / "Older.mkv"
        newer = env.movies / "Newer" / "Newer.mkv"
        older_bytes = b"O" * 1500
        newer_bytes = b"N" * 400
        write_bytes(older, older_bytes)
        write_bytes(newer, newer_bytes)
        items = [
            {"Id": "old", "Type": "Movie", "Path": str(older), "DateCreated": "1980-01-01T00:00:00Z"},
            {"Id": "new", "Type": "Movie", "Path": str(newer), "DateCreated": "2020-01-01T00:00:00Z"},
        ]
        sync(env)
        run_ingest(env, items)
        assert env.worker.process_available() > 0
        with session_scope() as session:
            tapes = {tape.barcode: tape.status for tape in session.scalars(select(Tape)).all()}
            locations = session.scalars(select(MediaTapeLocation)).all()
            by_path = {}
            for location in locations:
                by_path.setdefault(location.ltfs_path, []).append(location.tape_barcode)
        assert tapes["P00001L8"] == TapeStatus.full
        older_rel = next(path for path in by_path if path.endswith("Older.mkv"))
        newer_rel = next(path for path in by_path if path.endswith("Newer.mkv"))
        assert "P00001L8" in by_path[older_rel]
        assert "P00002L8" in by_path[newer_rel]
        assert "P00001L8" not in by_path[newer_rel]
        assert (env.driver.tape_dir("P00001L8") / older_rel).read_bytes() == older_bytes
        assert not (env.driver.tape_dir("P00001L8") / newer_rel).exists()
        assert (env.driver.tape_dir("P00002L8") / newer_rel).read_bytes() == newer_bytes
        manifest = (env.driver.tape_dir("P00001L8") / "TAPE_MANIFEST.txt").read_text(encoding="utf-8")
        assert "Older.mkv" in manifest
        assert "Newer.mkv" not in manifest
        sums = (env.driver.tape_dir("P00001L8") / "SHA256SUMS.txt").read_text(encoding="utf-8")
        assert sha256_file(env.driver.tape_dir("P00001L8") / older_rel) in sums
        rows = inventory()
        assert all(row.status == InventoryStatus.online_backed_up for row in rows)
    finally:
        env.close()


def test_file_larger_than_a_cartridge_is_not_spanned(tmp_path):
    from tests.conftest import LibraryEnv

    env = LibraryEnv(tmp_path, capacity_bytes=2_000, safety_buffer_bytes=200, redundancy_count=1)
    try:
        huge = env.movies / "Huge" / "Huge.mkv"
        write_bytes(huge, b"H" * 5_000)
        sync(env)
        run_ingest(env, [{"Id": "huge", "Type": "Movie", "Path": str(huge), "DateCreated": "1999-01-01T00:00:00Z"}])
        env.worker.process_available()
        with session_scope() as session:
            job = session.scalars(select(Job)).one()
            tape = session.get(Tape, "P00001L8")
            assert job.status == JobStatus.failed
            assert tape.status == TapeStatus.active
            assert session.scalars(select(MediaTapeLocation)).all() == []
        assert list(env.driver.tape_dir("P00001L8").rglob("*.mkv")) == []
    finally:
        env.close()


def test_vault_keeps_manifest_and_rebuild_rewrites_mirror(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    with session_scope() as session:
        vault_tapes(session, ["M00001L8"])
    env.driver.remove_tape("M00001L8")
    sync(env)
    with session_scope() as session:
        mirror = session.get(Tape, "M00001L8")
        assert mirror.status == TapeStatus.vaulted_offsite
        assert mirror.in_library is False
        kept = session.scalars(
            select(MediaTapeLocation).where(MediaTapeLocation.tape_barcode == "M00001L8")
        ).all()
        assert kept
        assert all(row.verified for row in kept)
        planned = plan_mirror_rebuilds(session, env.cfg)
    assert planned["queued"] == 6
    env.worker.process_available()
    movie_bytes = (env.movies / "Zed (1990)" / "Zed (1990).mkv").read_bytes()
    with session_scope() as session:
        fresh = session.scalars(
            select(MediaTapeLocation).where(
                MediaTapeLocation.tape_barcode == "M00002L8",
                MediaTapeLocation.copy_number == 2,
            )
        ).all()
        old = session.scalars(
            select(MediaTapeLocation).where(MediaTapeLocation.tape_barcode == "M00001L8")
        ).all()
    assert len(fresh) == 6
    assert len(old) == 6
    movie_copy = next(row for row in fresh if row.ltfs_path.endswith("Zed (1990).mkv"))
    assert (env.driver.tape_dir("M00002L8") / movie_copy.ltfs_path).read_bytes() == movie_bytes
    assert env.worker.stats["staged_files"] == 0

    with session_scope() as session:
        vault_tapes(session, ["M00002L8"])
    env.driver.remove_tape("M00002L8")
    sync(env)
    env.driver.insert_tape("M00003L8")
    created = sync(env)
    assert any(row["barcode"] == "M00003L8" and row["copy_role"] == "mirror" for row in created["created"])


def test_archived_rebuild_stages_on_one_drive_and_copies_direct_on_two(tmp_path):
    from tests.conftest import LibraryEnv

    single = LibraryEnv(tmp_path / "one", drive_count=1)
    try:
        _rebuild_archived(single, expect_staged=True)
        assert single.driver.peak_concurrent_mounts == 1
        assert single.worker.stats["staged_files"] > 0
        staging = Path(single.cfg.tape.staging_dir)
        assert not staging.exists() or not any(path.is_file() for path in staging.rglob("*"))
    finally:
        single.close()

    dual = LibraryEnv(tmp_path / "two", drive_count=2)
    try:
        dual.driver.peak_concurrent_mounts = 0
        _rebuild_archived(dual, expect_staged=False)
        assert dual.driver.peak_concurrent_mounts == 2
        assert dual.worker.stats["direct_copies"] > 0
        assert dual.worker.stats["staged_files"] == 0
    finally:
        dual.close()


def _rebuild_archived(env: LibraryEnv, expect_staged: bool) -> None:
    movie = env.movies / "Zed (1990)" / "Zed (1990).mkv"
    original = b"ARCHIVE-ME"
    write_bytes(movie, original)
    sync(env)
    run_ingest(
        env,
        [{"Id": "movie-zed", "Type": "Movie", "Path": str(movie), "DateCreated": "1991-01-01T00:00:00Z"}],
    )
    env.worker.process_available()
    with session_scope() as session:
        evict_until_safe(session, env.cfg, usage_fn=lambda: 95)
    assert movie.read_bytes() != original
    with session_scope() as session:
        vault_tapes(session, ["M00001L8", "M00002L8"])
    env.driver.remove_tape("M00001L8")
    env.driver.remove_tape("M00002L8")
    sync(env)
    env.driver.insert_tape("M00009L8")
    sync(env)
    env.driver.peak_concurrent_mounts = 0
    env.worker.stats["staged_files"] = 0
    env.worker.stats["direct_copies"] = 0
    with session_scope() as session:
        planned = plan_mirror_rebuilds(session, env.cfg)
    assert planned["queued"] == 1
    env.worker.process_available()
    with session_scope() as session:
        copy = session.scalars(
            select(MediaTapeLocation).where(MediaTapeLocation.tape_barcode == "M00009L8")
        ).one()
        item = session.get(MediaInventory, copy.inventory_id)
        assert item.status == InventoryStatus.archived
        relative = copy.ltfs_path
    assert (env.driver.tape_dir("M00009L8") / relative).read_bytes() == original
    assert movie.read_bytes() != original
    if expect_staged:
        assert env.worker.stats["staged_files"] > 0
    else:
        assert env.worker.stats["direct_copies"] > 0


def test_eviction_skips_sidecars_and_pins_and_restores(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    subtitle = media["subtitle"]
    subtitle_bytes = subtitle.read_bytes()
    poster_bytes = media["poster_bytes"]
    with session_scope() as session:
        pinned = evict_until_safe(session, env.cfg, usage_fn=lambda: 96)
    assert pinned
    assert subtitle.read_bytes() == subtitle_bytes
    assert media["poster"].read_bytes() != poster_bytes
    movie = media["movie"]
    shared = Path(env.cfg.data_dir) / "placeholders" / "retrieving.mkv"
    assert shared.is_file()
    assert movie.samefile(shared)
    rows = {PathName(row.local_path): row for row in inventory()}
    assert rows["Zed (1990).mkv"].status == InventoryStatus.archived
    assert rows["Zed (1990).nfo"].status == InventoryStatus.online_backed_up
    assert rows["Alpha - S01E01.en.srt"].status == InventoryStatus.online_backed_up

    with session_scope() as session:
        handle_webhook(
            session,
            env.cfg,
            {"NotificationType": "PlaybackStart", "ItemId": "movie-zed"},
        )
    env.worker.process_available()
    assert movie.read_bytes() == b"Z" * 1200
    assert shared.is_file()
    assert not movie.samefile(shared)
    assert media["poster"].read_bytes() == poster_bytes
    assert rows_status("Zed (1990).mkv") == InventoryStatus.online_backed_up


def test_pin_blocks_eviction(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    with session_scope() as session:
        for row in session.scalars(select(MediaInventory)).all():
            if row.file_category == FileCategory.video:
                row.pin_until = utcnow() + timedelta(hours=5)
        evicted = evict_until_safe(session, env.cfg, usage_fn=lambda: 99)
    assert evicted == []
    assert media["movie"].read_bytes() == b"Z" * 1200


def test_eviction_order_is_least_recently_accessed(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    with session_scope() as session:
        for row in session.scalars(select(MediaInventory)).all():
            if row.local_path.endswith("S01E01.mkv"):
                row.last_accessed = datetime(2001, 1, 1)
            elif row.file_category == FileCategory.video:
                row.last_accessed = datetime(2020, 1, 1)
        calls = {"n": 0}

        def usage() -> float:
            calls["n"] += 1
            return 90 if calls["n"] == 1 else 10

        evicted = evict_until_safe(session, env.cfg, usage_fn=usage)
        victim = session.get(MediaInventory, evicted[0])
        assert victim.local_path.endswith("S01E01.mkv")


def test_webhook_prefetch_lookahead_and_failover(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    with session_scope() as session:
        result = handle_webhook(
            session,
            env.cfg,
            {
                "NotificationType": "PlaybackProgress",
                "ItemId": "ep1",
                "PlaybackPositionTicks": 50,
                "RunTimeTicks": 100,
            },
        )
        nxt = session.scalars(
            select(MediaInventory).where(MediaInventory.jellyfin_item_id == "ep2")
        ).one()
        assert nxt.pin_until is not None
        assert any(action.startswith("extend-pin") for action in result["actions"])

    with session_scope() as session:
        for row in session.scalars(select(MediaInventory)).all():
            row.pin_until = None
        evict_until_safe(session, env.cfg, usage_fn=lambda: 99)
    with session_scope() as session:
        start = handle_webhook(
            session,
            env.cfg,
            {"NotificationType": "PlaybackStart", "ItemId": "ep1"},
        )
        progress = handle_webhook(
            session,
            env.cfg,
            {
                "NotificationType": "PlaybackProgress",
                "ItemId": "ep1",
                "PlaybackPositionTicks": 80,
                "RunTimeTicks": 100,
            },
        )
        session.flush()
        queued = session.scalars(select(Job).where(Job.job_type == JobType.restore)).all()
        by_item = {}
        for job in queued:
            by_item.setdefault(job.inventory.jellyfin_item_id, []).append(job)
    assert "restore:1" in start["actions"]
    assert any(action.startswith("prefetch:") for action in start["actions"])
    assert any(action.startswith("lookahead:") for action in progress["actions"])
    assert by_item["ep1"][0].priority == 1
    # Lookahead upgrades the season-prefetch job instead of inserting a second one.
    assert len(by_item["ep2"]) == 1
    assert by_item["ep2"][0].priority == 2

    with session_scope() as session:
        for job in session.scalars(select(Job)).all():
            session.delete(job)
        vault_tapes(session, ["P00001L8"])
    env.driver.remove_tape("P00001L8")
    sync(env)
    with session_scope() as session:
        handle_webhook(session, env.cfg, {"NotificationType": "PlaybackStart", "ItemId": "movie-zed"})
    env.worker.process_available()
    assert media["movie"].read_bytes() == b"Z" * 1200
    with session_scope() as session:
        job = session.scalars(select(Job).where(Job.job_type == JobType.restore)).one()
        assert job.status == JobStatus.completed
        assert job.source_tape_barcode.startswith("M")


def test_export_does_not_change_hsm_inventory(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    with session_scope() as session:
        before = len(session.scalars(select(MediaTapeLocation)).all())
        statuses = {row.id: row.status for row in session.scalars(select(MediaInventory)).all()}
    env.driver.insert_tape("E00001L8")
    env.worker.export(series_name="Alpha (2001)", inventory_ids=None, target_barcodes=["E00001L8"])
    with session_scope() as session:
        after = len(session.scalars(select(MediaTapeLocation)).all())
        now = {row.id: row.status for row in session.scalars(select(MediaInventory)).all()}
    assert after == before
    assert now == statuses
    manifest = (env.driver.tape_dir("E00001L8") / "TAPE_MANIFEST.txt").read_text(encoding="utf-8")
    assert "Alpha (2001)" in manifest
    assert "standalone export dub" in manifest
    assert "Zed" not in manifest
    sums = (env.driver.tape_dir("E00001L8") / "SHA256SUMS.txt").read_text(encoding="utf-8")
    assert "Alpha - S01E01.mkv" in sums
    mkv = next(env.driver.tape_dir("E00001L8").rglob("Alpha - S01E01.mkv"))
    assert mkv.read_bytes() == media["episode"].read_bytes()


def test_export_of_archived_title_reads_tape_and_leaves_placeholder(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    original = media["movie"].read_bytes()
    with session_scope() as session:
        evict_until_safe(session, env.cfg, usage_fn=lambda: 99)
    assert media["movie"].read_bytes() != original
    env.driver.insert_tape("E00002L8")
    env.worker.export(series_name=None, inventory_ids=_ids_for(media["movie"]), target_barcodes=["E00002L8"])
    exported = next(env.driver.tape_dir("E00002L8").rglob("Zed (1990).mkv"))
    assert exported.read_bytes() == original
    assert media["movie"].read_bytes() != original
    assert rows_status("Zed (1990).mkv") == InventoryStatus.archived


def test_unwatched_videos_offload_after_the_configured_months(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    old = utcnow() - timedelta(days=200)
    with session_scope() as session:
        rows = list(session.scalars(select(MediaInventory).where(MediaInventory.file_category == FileCategory.video)))
        rows[0].last_accessed = old
        rows[1].last_accessed = utcnow()
        rows[1].pin_until = None
        held = rows[2]
        held.last_accessed = old
        held.pin_until = utcnow() + timedelta(days=2)
        held_id = held.id
        stale_id = rows[0].id
        fresh_id = rows[1].id
        env.cfg.cache.idle_offload_months = 0
        assert offload_unwatched(session, env.cfg) == []
        env.cfg.cache.idle_offload_months = 6
        offloaded = offload_unwatched(session, env.cfg)
    assert offloaded == [stale_id]
    with session_scope() as session:
        assert session.get(MediaInventory, stale_id).status == InventoryStatus.archived
        assert session.get(MediaInventory, fresh_id).status == InventoryStatus.online_backed_up
        assert session.get(MediaInventory, held_id).status == InventoryStatus.online_backed_up


def test_restore_scope_episode_does_not_queue_the_season(env: LibraryEnv):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    with session_scope() as session:
        evict_until_safe(session, env.cfg, usage_fn=lambda: 99)
        env.cfg.cache.restore_scope = "episode"
        start = handle_webhook(session, env.cfg, {"NotificationType": "PlaybackStart", "ItemId": "ep1"})
        jobs = session.scalars(select(Job).where(Job.job_type == JobType.restore)).all()
    assert start["actions"] == ["restore:1"]
    assert len(jobs) == 1


def _ids_for(path) -> list[int]:
    with session_scope() as session:
        row = session.scalars(select(MediaInventory).where(MediaInventory.local_path == str(path))).one()
        return [row.id]


def rows_status(name: str) -> InventoryStatus:
    with session_scope() as session:
        for row in session.scalars(select(MediaInventory)).all():
            if row.local_path.endswith(name):
                return row.status
    raise AssertionError(name)


class PathName(str):
    """Dict key that is only the filename."""

    def __new__(cls, value: str):
        return str.__new__(cls, value.replace("\\", "/").rsplit("/", 1)[-1])
