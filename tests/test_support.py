"""Parser, manifest, placeholder, and config tests."""

import json
from pathlib import Path

from jellytape.config import load_config
from tests.conftest import make_config
from jellytape.manifest import parse_checksums, render_checksums, render_manifest, ManifestEntry
from jellytape.placeholders import _ffmpeg_command, install_placeholder
from jellytape.webhooks import _same_series, parse_webhook_body
from jellytape.tape_driver import parse_mtx_status
from jellytape.util import library_relative


MTX = """
  Storage Changer /dev/sg0:2 Drives, 4 Slots ( 1 Import/Export )
Data Transfer Element 0:Full (Storage Element 1 Loaded):VolumeTag = P00001L8
Data Transfer Element 1:Empty
      Storage Element 1:Empty
      Storage Element 2:Full :VolumeTag = M00001L8
      Storage Element 3:Empty
      Storage Element 4 IMPORT/EXPORT:Full :VolumeTag = IE0001L8
"""


def test_parse_mtx_status():
    snapshot = parse_mtx_status(MTX)
    drives = {drive.index: drive for drive in snapshot.drives}
    assert drives[0].barcode == "P00001L8"
    assert drives[0].source_slot == 1
    assert drives[1].barcode is None
    slots = {slot.slot: slot for slot in snapshot.slots}
    assert slots[1].barcode is None
    assert slots[2].barcode == "M00001L8"
    assert slots[4].import_export is True
    assert slots[4].barcode == "IE0001L8"
    assert snapshot.barcodes() == {"P00001L8", "M00001L8", "IE0001L8"}


def test_manifest_roundtrip():
    entries = [
        ManifestEntry(
            relative_path="TV Shows/Alpha (2001)/Season 01/Alpha - S01E01.mkv",
            size=10,
            sha256="abc",
            media_type="episode",
            series_name="Alpha (2001)",
            season_number=1,
            episode_number=1,
            file_category="video",
        )
    ]
    text = render_manifest("P00001L8", "primary", entries)
    assert "Barcode: P00001L8" in text
    assert "No file is split across cartridges" in text
    assert "Alpha (2001)" in text
    assert "S01E01" in text
    sums = render_checksums([("abc", entries[0].relative_path)])
    parsed = parse_checksums(sums)
    assert parsed[entries[0].relative_path] == "abc"


def test_series_match_ignores_punctuation():
    assert _same_series("Marvels Agent Carter", "Marvel's Agent Carter")
    assert _same_series("Marvels.Agent.Carter.S01E01.HDTV.x264-KILLERS[ettv]", "Marvel's Agent Carter")
    assert not _same_series("Marvel", "Marvel's Agent Carter")


def test_webhook_body_accepts_the_plugin_json_string():
    body = json.dumps(json.dumps({"NotificationType": "PlaybackProgress", "Path": "/media/episode.mp4"}))
    assert parse_webhook_body(body)["NotificationType"] == "PlaybackProgress"
    assert parse_webhook_body(json.dumps({"NotificationType": "PlaybackStart"}))["NotificationType"] == "PlaybackStart"


def test_placeholder_command_is_a_five_minute_still(tmp_path: Path):
    command = _ffmpeg_command("ffmpeg", tmp_path / "slate.png", tmp_path / "retrieving.mp4", ".mp4", 300)
    assert command[command.index("-t") + 1] == "300"
    assert "-tune" in command and command[command.index("-tune") + 1] == "stillimage"
    assert command[-1].endswith("retrieving.mp4")


def test_placeholder_link_is_replaced_without_changing_the_shared_video(tmp_path: Path):
    from jellytape.util import copy_with_hash

    cfg = make_config(tmp_path)
    library_file = tmp_path / "library" / "Movies" / "Zed (1990)" / "Zed (1990).mkv"
    library_file.parent.mkdir(parents=True)
    library_file.write_bytes(b"original")
    install_placeholder(library_file, "This video is being retrieved from tape.", cfg)
    shared = (Path(cfg.data_dir) / "placeholders" / "retrieving.mkv").resolve()
    shared_bytes = shared.read_bytes()
    assert library_file.samefile(shared)
    restored = tmp_path / "restored.mkv"
    restored.write_bytes(b"real-video")
    copy_with_hash(restored, library_file)
    assert library_file.read_bytes() == b"real-video"
    assert not library_file.samefile(shared)
    assert shared.read_bytes() == shared_bytes


def test_library_relative(tmp_path: Path):
    root = tmp_path / "TV Shows"
    target = root / "Alpha (2001)" / "Season 01" / "Alpha - S01E01.mkv"
    target.parent.mkdir(parents=True)
    target.write_bytes(b"x")
    assert library_relative(str(target), [str(root)]) == "TV Shows/Alpha (2001)/Season 01/Alpha - S01E01.mkv"


def test_config_yaml_knobs():
    cfg = load_config(Path(__file__).resolve().parents[1] / "config.yaml")
    assert cfg.tape.redundancy_count == 2
    assert cfg.tape.drive_count == 1
    assert cfg.cache.high_water_mark == 85
    assert cfg.tape.safety_buffer_bytes == 1073741824
    assert cfg.tape.staging_dir.endswith("staging")
    assert cfg.tape.changer_mode == "dry_run"
    assert cfg.tape.dry_run is True
    assert cfg.tape.drive_device == "/dev/nst0"
    assert cfg.ntfy_webhook_url == ""
