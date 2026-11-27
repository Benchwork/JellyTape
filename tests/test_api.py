"""HTTP surface of the daemon."""

from fastapi.testclient import TestClient

from jellytape.app import create_app


def test_health_sync_and_vault(env):
    app = create_app(env.cfg, driver=env.driver)
    with TestClient(app) as client:
        health = client.get("/health")
        assert health.status_code == 200
        body = health.json()
        assert body["status"] == "ok"
        assert body["dry_run"] is True
        assert body["drive_count"] == 1
        assert body["redundancy_count"] == 2

        synced = client.post("/admin/tapes/sync-inventory", json={})
        assert synced.status_code == 200
        barcodes = {row["barcode"] for row in synced.json()["created"]}
        assert "P00001L8" in barcodes
        assert "M00001L8" in barcodes

        vaulted = client.post("/admin/tapes/vault", json={"barcodes": ["M00001L8"]})
        assert vaulted.status_code == 200
        tapes = client.get("/admin/tapes").json()
        mirror = next(tape for tape in tapes if tape["barcode"] == "M00001L8")
        assert mirror["status"] == "vaulted_offsite"
        assert mirror["in_library"] is False
        # The location manifest is independent of the HTTP vault call; the row stays.
        assert mirror["barcode"] == "M00001L8"
