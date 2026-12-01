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
        assert "Scan library" in dashboard.text

        tapes = client.get("/tapes")
        assert tapes.status_code == 200
        assert "Vault selected tapes" in tapes.text
        assert "Rebuild mirrors" in tapes.text
        assert "Friend export" in tapes.text
        assert "Format blank tape" in tapes.text

        settings = client.get("/settings")
        assert settings.status_code == 200
        assert "ntfy webhook" in settings.text.lower()
        assert "changer_mode" in settings.text

        saved = client.post(
            "/settings",
            data={
                "changer_mode": "dry_run",
                "drive_device": "/dev/nst0",
                "changer_device": "/dev/sg0",
                "drive_count": "1",
                "redundancy_count": "2",
                "high_water_mark": "80",
                "jellyfin_base_url": "http://127.0.0.1:8096",
                "jellyfin_api_key": "",
                "ntfy_webhook_url": "https://ntfy.sh/jellytape-test",
            },
            follow_redirects=True,
        )
        assert saved.status_code == 200
        assert env.cfg.cache.high_water_mark == 80
        assert env.cfg.ntfy_webhook_url == "https://ntfy.sh/jellytape-test"
        assert env.cfg.tape.changer_mode == "dry_run"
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
        assert "Zed (1990).mkv" in page.text
        done = client.post(f"/ui/library/{movie_id}/offload", follow_redirects=True)
        assert done.status_code == 200
        assert "shared placeholder" in done.text
        assert ">Restore</button>" in done.text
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
            )
        )
        session.add(
            Job(
                job_type=JobType.restore,
                inventory_id=new_item.id,
                priority=4,
                status=JobStatus.pending,
                created_at=newer,
            )
        )
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        page = client.get("/partials/jobs")
        assert page.status_code == 200
        assert "2026-11-30 21:45 UTC" in page.text
        assert "2020-01-01 08:00 UTC" in page.text
        assert page.text.index("2026-11-30 21:45 UTC") < page.text.index("2020-01-01 08:00 UTC")
