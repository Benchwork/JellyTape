"""Operator pages served by the FastAPI app."""

from fastapi.testclient import TestClient

from jellytape.app import create_app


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
