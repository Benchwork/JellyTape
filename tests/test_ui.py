"""Operator pages served by the FastAPI app."""

from datetime import datetime
from pathlib import Path

from fastapi.testclient import TestClient
from sqlalchemy import select

from jellytape.app import create_app
from jellytape.db import session_scope
from jellytape.models import (
    FileCategory,
    InventoryStatus,
    Job,
    JobStatus,
    JobType,
    MediaInventory,
    MediaType,
    Tape,
)
from tests.test_lifecycle import run_ingest, seed_library, sync


def test_pages_and_settings_roundtrip(env):
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        dashboard = client.get("/")
        assert dashboard.status_code == 200
        assert "text/html" in dashboard.headers["content-type"]
        assert "Job queue" in dashboard.text
        assert "Cache disk" in dashboard.text
        assert "Help" in dashboard.text
        assert "Scan library" in dashboard.text

        tapes = client.get("/tapes")
        assert tapes.status_code == 200
        assert "Vault selected tapes" in tapes.text
        assert "Tape estimate" in tapes.text
        assert tapes.text.find("Vault selected tapes") < tapes.text.find("Tape estimate")
        assert "Maximum space save" in tapes.text
        assert "Balanced" in tapes.text
        assert "Additional tapes needed" in tapes.text
        assert "Rebuild mirrors" in tapes.text
        assert "Friend export" in tapes.text
        assert "Format blank tape" in tapes.text

        settings = client.get("/settings")
        assert settings.status_code == 200
        assert "ntfy webhook" in settings.text.lower()
        assert "changer_mode" in settings.text
        assert "Offload if unwatched" in settings.text
        assert "Restore scope" in settings.text
        assert "Library folders" in settings.text
        assert "Save and restart" in settings.text
        assert "Tape mount" in settings.text
        assert "does not read the disks" in settings.text

        library = client.get("/library")
        assert library.status_code == 200
        assert "Rescan folders" in library.text
        assert "TV Shows" in library.text
        assert "Movies" in library.text

        help_page = client.get("/help")
        assert help_page.status_code == 200
        assert "Troubleshooting" in help_page.text
        assert "Getting started" in help_page.text
        assert "Format new cartridge" in help_page.text
        assert "Offload" in help_page.text

        saved = client.post(
            "/settings",
            data={
                "changer_mode": "dry_run",
                "drive_device": "/dev/nst0",
                "mount_point": "/mnt/ltfs-test",
                "changer_device": "/dev/sg0",
                "drive_count": "1",
                "redundancy_count": "2",
                "high_water_mark": "80",
                "idle_offload_months": "6",
                "restore_scope": "episode",
                "jellyfin_base_url": "http://127.0.0.1:8096",
                "jellyfin_api_key": "",
                "ntfy_webhook_url": "https://ntfy.sh/jellytape-test",
                "library_paths_form": "1",
                "library_paths": [str(env.tv), str(env.movies), str(env.tv)],
            },
            follow_redirects=True,
        )
        assert saved.status_code == 200
        assert env.cfg.cache.high_water_mark == 80
        assert env.cfg.cache.idle_offload_months == 6
        assert env.cfg.cache.restore_scope == "episode"
        assert env.cfg.ntfy_webhook_url == "https://ntfy.sh/jellytape-test"
        assert env.cfg.tape.changer_mode == "dry_run"
        assert env.cfg.tape.drives[0].mount_point == "/mnt/ltfs-test"
        assert env.cfg.jellyfin.library_paths == [str(env.tv.resolve()), str(env.movies.resolve())]
        assert "Settings saved" in saved.text

        refused = client.post("/admin/tapes/confirm-inserted", json={"barcode": "P00001L8"})
        assert refused.status_code == 400

        synced = client.post("/ui/sync", follow_redirects=True)
        assert synced.status_code == 200
        assert "P00001L8" in synced.text
        vaulted = client.post("/ui/vault", data={"barcodes": "M00001L8"}, follow_redirects=True)
        assert vaulted.status_code == 200
        mirror = next(row for row in client.get("/admin/tapes").json() if row["barcode"] == "M00001L8")
        assert mirror["status"] == "vaulted_offsite"
        assert mirror["in_library"] is False


def test_offload_replaces_an_online_file_when_the_tape_copy_exists(env):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    env.worker.process_available()
    with session_scope() as session:
        movie = session.scalars(select(MediaInventory).where(MediaInventory.local_path == str(media["movie"]))).one()
        movie_id = movie.id
        assert movie.status.value == "online_backed_up"
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        page = client.get("/library")
        assert page.status_code == 200
        assert "Restore all" in page.text
        assert "Offload all" in page.text
        assert "Offload show" in page.text
        assert "Movies" in page.text
        movie_node = client.get("/ui/library/node", params={"root": str(env.movies)})
        assert "Zed (1990).mkv" in movie_node.text
        done = client.post(f"/ui/library/{movie_id}/offload", follow_redirects=True)
        assert done.status_code == 200
        assert "shared placeholder" in done.text
        restored_row = client.get("/ui/library/node", params={"root": str(env.movies)})
        assert ">Restore</button>" in restored_row.text
        again = client.post(f"/ui/library/{movie_id}/offload", follow_redirects=True)
        assert "Already offloaded" in again.text
        missing = client.post("/ui/library/999999/offload", follow_redirects=True)
        assert "not in the catalog" in missing.text
        restored = client.post(f"/ui/library/{movie_id}/restore", follow_redirects=True)
        assert "copied back from tape" in restored.text
        assert "queued" in restored.text
        queued_again = client.post(f"/ui/library/{movie_id}/restore", follow_redirects=True)
        assert "already queued" in queued_again.text
        restore_all = client.post("/ui/library/restore-all", follow_redirects=True)
        assert "Queued 0 restore(s). 1 already queued." in restore_all.text
        offload_all = client.post("/ui/library/offload-all", follow_redirects=True)
        assert "Offloaded 2 file(s)." in offload_all.text
    with session_scope() as session:
        movie = session.get(MediaInventory, movie_id)
        assert movie.status.value == "queued_restore"
        job = session.scalars(
            select(Job).where(Job.inventory_id == movie_id, Job.job_type == JobType.restore)
        ).one()
        assert job.status == JobStatus.pending
    shared = Path(env.cfg.data_dir) / "placeholders" / "retrieving.mkv"
    assert media["movie"].samefile(shared)
    assert media["nfo"].read_bytes() == b"<movie>Zed</movie>"


def test_job_queue_lists_the_newest_time_first(env):
    older = datetime(2020, 1, 1, 8, 0)
    newer = datetime(2026, 11, 30, 21, 45)
    with session_scope() as session:
        old_item = MediaInventory(
            file_category=FileCategory.video,
            media_type=MediaType.movie,
            local_path=str(env.movies / "old.mkv"),
            file_size_bytes=10,
            created_at=older,
            last_accessed=older,
            status=InventoryStatus.unbacked,
        )
        new_item = MediaInventory(
            file_category=FileCategory.video,
            media_type=MediaType.movie,
            local_path=str(env.movies / "new.mkv"),
            file_size_bytes=10,
            created_at=newer,
            last_accessed=newer,
            status=InventoryStatus.unbacked,
        )
        session.add_all([old_item, new_item])
        session.flush()
        session.add(
            Job(
                job_type=JobType.archive_write,
                inventory_id=old_item.id,
                priority=1,
                status=JobStatus.completed,
                created_at=older,
                updated_at=older,
            )
        )
        session.add(
            Job(
                job_type=JobType.restore,
                inventory_id=new_item.id,
                priority=4,
                status=JobStatus.pending,
                created_at=newer,
                updated_at=newer,
            )
        )
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        page = client.get("/partials/jobs")
        assert page.status_code == 200
        assert "2026-11-30 21:45 UTC" in page.text
        assert "2020-01-01 08:00 UTC" in page.text
        assert page.text.index("2026-11-30 21:45 UTC") < page.text.index("2020-01-01 08:00 UTC")
        assert "1 pending" in page.text


def test_save_and_restart_schedules_a_restart(env, monkeypatch):
    calls = []
    monkeypatch.setattr("jellytape.ui._schedule_restart", lambda: calls.append("restart"))
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        saved = client.post(
            "/settings",
            data={
                "changer_mode": "dry_run",
                "drive_device": "/dev/nst0",
                "changer_device": "/dev/sg0",
                "drive_count": "1",
                "redundancy_count": "2",
                "high_water_mark": "85",
                "idle_offload_months": "0",
                "restore_scope": "season",
                "jellyfin_base_url": "http://127.0.0.1:8096",
                "library_paths_form": "1",
                "library_paths": str(env.movies),
                "action": "restart",
            },
            follow_redirects=True,
        )
    assert saved.status_code == 200
    assert calls == ["restart"]
    assert "JellyTape is restarting" in saved.text
    assert env.cfg.jellyfin.library_paths == [str(env.movies.resolve())]


def test_rescan_keeps_running_after_the_page_returns(env, monkeypatch):
    import threading
    from pathlib import Path as ScanPath

    release = threading.Event()
    entered = threading.Event()

    def fake_scan(roots, problems=None):
        del roots, problems
        entered.set()
        assert release.wait(5)
        return [ScanPath("sentinel.mkv")]

    def fake_ingest(session, config, jellyfin_items=None, client=None, paths=None, problems=None):
        del session, config, jellyfin_items, client
        assert paths == [ScanPath("sentinel.mkv")]
        return {"scanned": 3, "created": 2, "jobs_queued": 2, "problems": list(problems or [])}

    monkeypatch.setattr("jellytape.ui.scan_files", fake_scan)
    monkeypatch.setattr("jellytape.ui.ingest_library", fake_ingest)
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        started = client.post("/ui/ingest", data={"return_to": "/library"}, follow_redirects=True)
        assert started.status_code == 200
        assert "Rescan started" in started.text
        assert entered.wait(2)
        assert app.state.library_scan["running"] is True
        again = client.post("/ui/ingest", data={"return_to": "/library"}, follow_redirects=True)
        assert "already running" in again.text
        release.set()
        app.state.library_scan["thread"].join(5)
        page = client.get("/library")
        assert "added 2" in page.text
        assert "queued 2 backups" in page.text


def test_scan_reports_a_missing_folder(tmp_path):
    from jellytape.ingest import scan_files

    problems: list[str] = []
    found = scan_files([str(tmp_path / "missing")], problems)
    assert found == []
    assert "does not exist" in problems[0]


def test_reingest_keeps_a_video_marked_never_offload(env):
    media = seed_library(env)
    run_ingest(env, media["items"])
    with session_scope() as session:
        movie = session.scalars(select(MediaInventory).where(MediaInventory.local_path == str(media["movie"]))).one()
        movie.never_evict = True
    run_ingest(env, media["items"])
    with session_scope() as session:
        movie = session.scalars(select(MediaInventory).where(MediaInventory.local_path == str(media["movie"]))).one()
        sidecar = session.scalars(select(MediaInventory).where(MediaInventory.local_path == str(media["nfo"]))).one()
        assert movie.never_evict is True
        assert sidecar.never_evict is True


def test_folder_backup_keep_offload_and_restore(env):
    from datetime import datetime

    from jellytape.eviction import offload_unwatched

    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    with session_scope() as session:
        for job in session.scalars(select(Job)).all():
            session.delete(job)
        movie = session.scalars(select(MediaInventory).where(MediaInventory.local_path == str(media["movie"]))).one()
        movie_id = movie.id
    app = create_app(env.cfg, driver=env.driver)
    root = str(env.tv)
    season = {"root": root, "series": "Alpha (2001)", "season": "1"}
    with TestClient(app) as client:
        page = client.get("/library")
        assert 'bg-red-600' in page.text
        assert "Never offload" in page.text
        node = client.get("/ui/library/node", params={"root": root})
        assert "Season 1" in node.text
        assert "Backup" in node.text
        queued = client.post("/ui/library/group/backup", params={"root": root}, follow_redirects=True)
        assert "Queued 4 backup(s)" in queued.text
        movie_backup = client.post(f"/ui/library/{movie_id}/backup", follow_redirects=True)
        assert "Backup queued" in movie_backup.text
        with session_scope() as session:
            archive_jobs = session.scalars(select(Job).where(Job.job_type == JobType.archive_write)).all()
            assert len(archive_jobs) == 6
        env.worker.process_available()
        node = client.get("/ui/library/node", params={"root": root})
        assert "Backup" not in node.text
        assert ">Offload</button>" in node.text
        kept = client.post("/ui/library/group/keep", params={**season, "keep": "1"}, follow_redirects=True)
        assert "will not be auto-offloaded" in kept.text
        env.cfg.cache.idle_offload_months = 1
        with session_scope() as session:
            episodes = session.scalars(
                select(MediaInventory).where(
                    MediaInventory.series_name == "Alpha (2001)",
                    MediaInventory.file_category == FileCategory.video,
                )
            ).all()
            assert episodes
            for item in episodes:
                item.last_accessed = datetime(2010, 1, 1)
            assert offload_unwatched(session, env.cfg, None) == []
            assert all(item.never_evict for item in episodes)
            assert all(item.status == InventoryStatus.online_backed_up for item in episodes)
        done = client.post("/ui/library/group/offload", params=season, follow_redirects=True)
        assert "Offloaded 2 file(s)" in done.text
        restored = client.post("/ui/library/group/restore", params=season, follow_redirects=True)
        assert "Queued 2 restore(s)" in restored.text
        assert "already on disk" in restored.text
    with session_scope() as session:
        episodes = session.scalars(
            select(MediaInventory).where(
                MediaInventory.series_name == "Alpha (2001)",
                MediaInventory.file_category == FileCategory.video,
            )
        ).all()
        assert {item.status for item in episodes} == {InventoryStatus.queued_restore}
        movie = session.get(MediaInventory, movie_id)
        assert movie.status == InventoryStatus.online_backed_up


def test_tape_estimate_counts_cartridges_after_free_space(env):
    from jellytape.catalog import estimate_tapes
    from jellytape.models import Tape

    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    with session_scope() as session:
        for tape in session.scalars(select(Tape)).all():
            tape.free_space_bytes = env.cfg.tape.safety_buffer_bytes
        raw = estimate_tapes(session, env.cfg)
        usable = env.cfg.tape.capacity_bytes - env.cfg.tape.safety_buffer_bytes
        assert raw["free_bytes"] == 0
        assert raw["remaining_bytes"] == raw["library_bytes"] * raw["redundancy"]
        assert raw["extra_tapes"] >= 1
        assert raw["extra_tapes"] == -(-raw["remaining_bytes"] // usable)
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        page = client.get("/tapes")
        assert page.status_code == 200
        assert "Tape estimate" in page.text
        assert f"Additional tapes needed" in page.text
        assert str(raw["extra_tapes"]) in page.text


def test_pack_keeps_shows_together_and_uses_movies_as_filler():
    from jellytape.catalog import pack_tape_layout

    plan = pack_tape_layout(
        [
            {"name": "Alpha", "pieces": [("S01E01", 400), ("S01E02", 400)]},
            {"name": "Big", "pieces": [("S01E01", 600), ("S01E02", 600), ("S01E03", 600)]},
        ],
        [("Filler", 200), ("Too Big", 5000)],
        usable=1000,
    )

    def tapes_for(name: str) -> list[int]:
        return [
            tape["number"]
            for tape in plan["tapes"]
            if any(entry["name"] == name and entry["kind"] == "show" for entry in tape["entries"])
        ]

    assert tapes_for("Big") == [1, 2, 3]
    assert tapes_for("Alpha") == [4]
    alpha = next(entry for entry in plan["tapes"][3]["entries"] if entry["name"] == "Alpha")
    assert alpha["count"] == 2
    assert alpha["start"] == "S01E01"
    assert alpha["end"] == "S01E02"
    big_starts = []
    for tape in plan["tapes"][:3]:
        entry = next(item for item in tape["entries"] if item["name"] == "Big")
        big_starts.append(entry["start"])
    assert big_starts == ["S01E01", "S01E02", "S01E03"]
    filler = [tape["number"] for tape in plan["tapes"] if any(entry["name"] == "Filler" for entry in tape["entries"])]
    assert filler == [4]
    assert plan["too_big"] == [{"name": "Too Big", "size": 5000}]

    oversized = pack_tape_layout(
        [{"name": "Alpha", "pieces": [("S01E01", 2000), ("S01E02", 400)]}],
        [],
        usable=1000,
    )
    assert oversized["too_big"] == [{"name": "Alpha S01E01", "size": 2000}]
    assert oversized["tape_count"] == 1
    assert oversized["tapes"][0]["entries"][0]["name"] == "Alpha"


def test_balanced_plan_leaves_room_on_every_tape():
    from jellytape.catalog import pack_tape_layout

    shows = [{"name": "Alpha", "pieces": [("S01E01", 400), ("S01E02", 400)]}]
    movies = [("One", 200), ("Two", 200)]
    tight = pack_tape_layout(shows, movies, usable=1000)
    balanced = pack_tape_layout(shows, movies, usable=1000, balanced=True)

    assert tight["tapes"][0]["used"] == 1000
    assert balanced["balanced"] is True
    assert len(balanced["tapes"]) >= 2
    reserve = 1000 // 20
    for tape in balanced["tapes"]:
        assert 1000 - tape["used"] >= reserve
    alpha_tapes = [
        tape["number"]
        for tape in balanced["tapes"]
        if any(entry["name"] == "Alpha" for entry in tape["entries"])
    ]
    assert alpha_tapes == [1]

    crowded = [(f"Movie {index}", 100) for index in range(10)]
    tight_crowd = pack_tape_layout([], crowded, usable=1000)
    spread = pack_tape_layout([], crowded, usable=1000, balanced=True)
    assert tight_crowd["tape_count"] == 1
    assert tight_crowd["tapes"][0]["used"] == 1000
    assert spread["tape_count"] == 2
    assert [tape["used"] for tape in spread["tapes"]] == [500, 500]

    leftover = pack_tape_layout([], crowded + [("Tiny", 10)], usable=1000, balanced=True)
    assert leftover["tape_count"] == 2
    assert all(1000 - tape["used"] >= 1000 // 20 for tape in leftover["tapes"])


def test_plan_button_maps_the_catalog(env):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        before = client.get("/tapes")
        assert "Packing plan" not in before.text
        planned = client.post("/ui/tapes/plan", follow_redirects=True)
        assert planned.status_code == 200
        assert "Packing plan" in planned.text
        assert "Alpha (2001)" in planned.text
        assert "S01E01–S01E02" in planned.text
        assert "2 episodes" in planned.text
        assert "Zed (1990)" in planned.text
        assert "Building the plan does not write a tape" in planned.text
        assert f"/tapes/plan/1/backup" in planned.text
        assert "Maximum space save" in planned.text
        balanced = client.post("/ui/tapes/plan", data={"mode": "balanced"}, follow_redirects=True)
        assert "Balanced plan uses" in balanced.text
        assert "held back for the tape system" in balanced.text


def test_pending_backup_shows_when_it_was_queued_not_the_file_date(env):
    file_time = datetime(2026, 12, 1, 10, 42)
    with session_scope() as session:
        item = MediaInventory(
            file_category=FileCategory.video,
            media_type=MediaType.movie,
            local_path=str(env.movies / "queued.mkv"),
            file_size_bytes=10,
            created_at=file_time,
            last_accessed=file_time,
            status=InventoryStatus.unbacked,
        )
        session.add(item)
        session.flush()
        session.add(
            Job(
                job_type=JobType.archive_write,
                inventory_id=item.id,
                priority=2,
                status=JobStatus.pending,
                target_tape_barcode="000178L6",
                created_at=file_time,
                updated_at=file_time,
            )
        )
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        page = client.get("/partials/jobs")
        assert "2026-12-01 10:42 UTC" not in page.text
        assert "1 pending" in page.text


def test_confirmed_tape_hides_the_insert_banner(env):
    env.driver.current_label = lambda: "000178L6"
    env.driver.alert = "Insert tape 000178L6"
    when = datetime(2026, 12, 2, 15, 0)
    with session_scope() as session:
        item = MediaInventory(
            file_category=FileCategory.video,
            media_type=MediaType.movie,
            local_path=str(env.movies / "loaded.mkv"),
            file_size_bytes=10,
            created_at=when,
            last_accessed=when,
            status=InventoryStatus.unbacked,
        )
        session.add(item)
        session.flush()
        session.add(
            Job(
                job_type=JobType.archive_write,
                inventory_id=item.id,
                priority=2,
                status=JobStatus.waiting_for_tape,
                expected_barcode="000178L6",
                detail="Insert tape 000178L6",
                created_at=when,
                updated_at=when,
            )
        )
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        page = client.get("/partials/banner")
        assert "Insert tape" not in page.text


def test_dashboard_clock_follows_the_job_that_changed(env):
    media = seed_library(env)
    run_ingest(env, media["items"])
    with session_scope() as session:
        newest = session.scalars(select(Job).order_by(Job.created_at.desc(), Job.id.desc())).first()
        oldest = session.scalars(select(Job).order_by(Job.created_at, Job.id)).first()
        newest_id = newest.id
        oldest_id = oldest.id
        stamped = oldest.updated_at
        oldest.status = JobStatus.waiting_for_tape
        moved = oldest.updated_at
        assert moved > stamped
    with session_scope() as session:
        reloaded = session.get(Job, oldest_id)
        assert reloaded.updated_at == moved
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        page = client.get("/")
        assert "Updated" in page.text
        assert page.text.find(f"#{oldest_id}") < page.text.find(f"#{newest_id}")
        assert "waiting_for_tape" in page.text


def test_plan_backup_prompts_for_the_used_tape_or_a_new_one(env):
    media = seed_library(env)
    sync(env)
    run_ingest(env, media["items"])
    with session_scope() as session:
        cartridge = session.scalars(select(Tape).order_by(Tape.barcode)).first()
        cartridge.free_space_bytes = env.cfg.tape.capacity_bytes - 5000
        barcode = cartridge.barcode
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        missing = client.get("/tapes/plan/1/backup", follow_redirects=True)
        assert "Generate a packing plan" in missing.text
        client.post("/ui/tapes/plan", follow_redirects=True)
        prompt = client.get("/tapes/plan/1/backup")
        assert prompt.status_code == 200
        assert "already has files" in prompt.text
        assert barcode in prompt.text
        assert "New tape" in prompt.text
        refused = client.post(
            "/ui/tapes/plan/1/backup",
            data={"destination": "new", "new_barcode": "12"},
            follow_redirects=True,
        )
        assert "at least 6 letters or digits" in refused.text
        started = client.post(
            "/ui/tapes/plan/1/backup",
            data={"destination": f"existing:{barcode}"},
            follow_redirects=True,
        )
        assert f"onto {barcode}" in started.text
        again = client.post(
            "/ui/tapes/plan/1/backup",
            data={"destination": "new", "new_barcode": "000200L6"},
            follow_redirects=True,
        )
        assert "already queued" in again.text
    with session_scope() as session:
        pinned = session.scalars(select(Job).where(Job.target_tape_barcode == barcode)).all()
        assert pinned
        assert all(job.priority == 2 and job.expected_barcode == barcode for job in pinned)
        assert session.scalars(select(Job).where(Job.target_tape_barcode == "000200L6")).first() is None

