"""Standalone drive: wait for a cartridge, then confirm or format it."""

from __future__ import annotations

import sqlite3

from fastapi.testclient import TestClient
from sqlalchemy import select

from jellytape.app import create_app
from jellytape.catalog import apply_sync
from jellytape.db import init_db, reset_db, session_scope
from jellytape.ingest import ingest_library
from jellytape.jellyfin_client import JellyfinClient
from jellytape.models import Job, JobStatus
from jellytape.tape_driver import StandaloneTapeDriver, build_driver
from jellytape.worker import Worker
from tests.conftest import make_config, write_bytes


def _movie(tmp_path):
    movie = tmp_path / "library" / "Movies" / "Zed (1990)" / "Zed (1990).mkv"
    write_bytes(movie, b"Z" * 100)
    return movie


def test_standalone_waits_until_the_label_matches(tmp_path, monkeypatch):
    cfg = make_config(tmp_path, redundancy_count=1)
    cfg.tape.changer_mode = "standalone"
    cfg.tape.dry_run = False
    cfg.tape.drive_device = "/dev/nst0"
    cfg.ntfy_webhook_url = "http://ntfy.test/jellytape"
    sent = []

    def fake_post(url, content=None, headers=None, timeout=None):
        sent.append((url, content, headers))

        class Response:
            status_code = 200

        return Response()

    monkeypatch.setattr("jellytape.notify.httpx.post", fake_post)
    init_db(cfg.database.url)
    try:
        driver = build_driver(cfg)
        assert isinstance(driver, StandaloneTapeDriver)
        driver.confirm_inserted("P00001L8")
        with session_scope() as session:
            apply_sync(session, driver.refresh_status(), cfg, forced_role="primary")
        driver.eject()
        movie = _movie(tmp_path)
        with session_scope() as session:
            ingest_library(
                session,
                cfg,
                jellyfin_items=[
                    {
                        "Id": "zed",
                        "Type": "Movie",
                        "Path": str(movie),
                        "DateCreated": "1990-01-01T00:00:00Z",
                        "Name": "Zed",
                    }
                ],
            )
        worker = Worker(cfg, driver, JellyfinClient(cfg.jellyfin))
        assert worker.process_available() >= 1
        with session_scope() as session:
            job = session.scalars(select(Job)).one()
            assert job.status == JobStatus.waiting_for_tape
            assert job.expected_barcode == "P00001L8"
            assert job.detail == "Insert tape P00001L8"
        assert driver.alert == "Insert tape P00001L8"
        assert sent and b"P00001L8" in sent[0][1]
        assert sent[0][2]["Title"] == "JellyTape"
        assert worker.process_one() is False

        driver.confirm_inserted("P00001L8")
        assert worker.process_available() >= 1
        with session_scope() as session:
            job = session.scalars(select(Job)).one()
            assert job.status == JobStatus.completed
        assert (driver.tape_dir("P00001L8") / "Movies" / "Zed (1990)" / "Zed (1990).mkv").is_file()
    finally:
        reset_db()


def test_format_and_confirm_endpoints(tmp_path):
    cfg = make_config(tmp_path, redundancy_count=1)
    cfg.tape.changer_mode = "standalone"
    cfg.tape.dry_run = False
    cfg.ntfy_webhook_url = ""
    init_db(cfg.database.url)
    driver = StandaloneTapeDriver(cfg)
    try:
        app = create_app(cfg, driver=driver)
        with TestClient(app) as client:
            formatted = client.post("/admin/tapes/format", json={"barcode": "B00001L8", "copy_role": "primary"})
            assert formatted.status_code == 200
            tapes = client.get("/admin/tapes").json()
            assert any(tape["barcode"] == "B00001L8" for tape in tapes)
            movie = _movie(tmp_path)
            queued = client.post(
                "/admin/ingest-library",
                json={
                    "jellyfin_items": [
                        {
                            "Id": "zed",
                            "Type": "Movie",
                            "Path": str(movie),
                            "DateCreated": "1990-01-01T00:00:00Z",
                            "Name": "Zed",
                        }
                    ]
                },
            )
            assert queued.status_code == 200
            driver.eject()
            assert app.state.worker.process_available() >= 1
            waiting = client.get("/admin/jobs?status=waiting_for_tape")
            assert waiting.status_code == 200
            assert waiting.json()[0]["expected_barcode"] == "B00001L8"
            confirmed = client.post("/admin/tapes/confirm-inserted", json={"barcode": "B00001L8"})
            assert confirmed.status_code == 200
            assert confirmed.json()["requeued"] == 1
            assert app.state.worker.process_available() >= 1
            done = client.get("/admin/jobs").json()
            assert done[0]["status"] == "completed"
    finally:
        reset_db()


def test_existing_job_queue_gains_columns(tmp_path):
    db_path = tmp_path / "legacy.db"
    connection = sqlite3.connect(db_path)
    connection.execute(
        """
        CREATE TABLE job_queue (
            id INTEGER PRIMARY KEY,
            job_type VARCHAR NOT NULL,
            inventory_id INTEGER NOT NULL,
            source_tape_barcode VARCHAR,
            target_tape_barcode VARCHAR,
            target_copy_number INTEGER,
            priority INTEGER NOT NULL,
            status VARCHAR NOT NULL,
            created_at DATETIME NOT NULL
        )
        """
    )
    connection.execute(
        "INSERT INTO job_queue (id, job_type, inventory_id, priority, status, created_at) "
        "VALUES (7, 'archive_write', 1, 4, 'pending', '2020-01-01 00:00:00')"
    )
    connection.commit()
    connection.close()
    init_db("sqlite:///" + db_path.as_posix())
    try:
        connection = sqlite3.connect(db_path)
        columns = {row[1] for row in connection.execute("PRAGMA table_info(job_queue)")}
        row = connection.execute("SELECT id, status, expected_barcode, detail FROM job_queue").fetchone()
        connection.close()
        assert "expected_barcode" in columns
        assert "detail" in columns
        assert row == (7, "pending", None, None)
    finally:
        reset_db()
