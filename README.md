# JellyTape

JellyTape is a Hierarchical Storage Management (HSM) and disaster-recovery daemon for a Jellyfin server attached to an automated LTO tape library. It copies the library onto LTFS cartridges, keeps a second Mirror copy that can leave the building, and brings videos back to disk when someone presses play.

The process is a normal Python virtualenv and `uvicorn`. There is no container.

## What it does

1. **Oldest-first ingest.** Scan the Jellyfin libraries and write files to tape from oldest `DateCreated` to newest.
2. **Dual-tier files.** Every file is backed up, including subtitles, NFO, and artwork. Only large videos are allowed to leave the disk. Sidecars stay permanently (`never_evict`).
3. **Two copies and offsite rotation.** Each file is written to a Primary cartridge and a Mirror cartridge. Mirror tapes can be marked `vaulted_offsite`, physically removed, and replaced with blanks. A rebuild job recreates the missing Mirror copies from disk or from the Primary tapes still in the library.
4. **Predictive restore.** Jellyfin playback webhooks restore an archived video immediately, prefetch the rest of that season when it lives on the same cartridge, and start the next episode at the halfway point of the one being watched.
5. **Portable cartridges.** Tape directories match the Jellyfin folder tree. Nothing is packed into a tar or zip, and a file is never split across two cartridges. Each volume carries `TAPE_MANIFEST.txt` and `SHA256SUMS.txt`, so it can be read on Windows, macOS, or Linux without this daemon.

## Requirements

- Python 3.11 or newer.
- A Jellyfin server and, for dates and library refresh, an API key.
- For a real library: Linux with `mtx` and LTFS (`ltfs`, `umount`). `drive_count` is 1 or 2.
- For development, or any machine without a changer: leave `tape.dry_run: true`. Cartridges are directories under `data/sim-library`.

## Install and run

Windows:

```powershell
.\scripts\start.ps1
```

Linux:

```sh
sh scripts/start.sh
```

Either script creates `.venv`, installs `requirements.txt`, and runs `python -m jellytape`. The API listens on `127.0.0.1:8787`. Interactive docs are at `http://127.0.0.1:8787/docs`.

To install it as a service on the tape host, copy the tree to `/opt/jellytape`, create the venv, and install `deploy/jellytape.service`. On Windows the same venv process can be registered with NSSM; the start script has the command.

Set `server.admin_token` in `config.yaml` before exposing the port beyond localhost. Admin routes then require the header `X-Admin-Token`. Leave it empty on a trusted local socket.

## Configuration

`config.yaml` is the whole configuration. Paths inside it are resolved relative to the file.

| Key | Default | Role |
| --- | --- | --- |
| `redundancy_count` | `2` | Copies written per file. `1` is Primary, `2` is Mirror. |
| `drive_count` | `1` | `1` stages Mirror rebuilds on disk and swaps cartridges. `2` copies between two mounted LTFS drives. |
| `high_water_mark` | `85` | Evict videos when `cache.disk_path` usage reaches this percent. |
| `staging_dir` | `./data/staging` | SSD scratch space for single-drive rebuilds and exports of archived files. |
| `safety_buffer_bytes` | `524288000` | Free space that must remain after a file. If the file does not fit, the cartridge is marked full and the file starts on the next one. |
| `jellyfin.library_paths` | | One entry per Jellyfin library root, such as `D:/Media/TV Shows`. The folder name is kept on tape. |
| `jellyfin.api_key` | | Used for `DateCreated`, `LastPlayedDate`, and `POST /Items/{id}/Refresh`. |
| `jellyfin.path_rewrites` | `[]` | Map a path prefix Jellyfin reports onto the local path. |
| `jellyfin.webhook_token` | | If set, webhooks must send `X-Webhook-Token` or `Authorization: Bearer`. |
| `tape.dry_run` | `true` | Use the on-disk simulator instead of `mtx` and `ltfs`. |
| `tape.changer_device` | `/dev/sg0` | Changer device passed to `mtx -f`. |
| `tape.capacity_bytes` | 12 TB | Logical capacity recorded for each new barcode. |
| `tape.staging_batch_bytes` | 8 GiB | How much Primary-tape data to stage before swapping to the Mirror in a one-drive rebuild. |
| `tape.drives` | two drives | `device` (for example `/dev/nst0`) and `mount_point` for each LTFS drive. `drive_count` cannot exceed this list. |
| `cache.disk_path` | | Volume whose fullness triggers eviction. |
| `cache.progress_threshold` | `50` | Playback percent that triggers next-episode lookahead. |
| `cache.*_pin_hours` | 48 / 24 | How long a restored or prefetched video is protected from eviction. |

`tape.simulated_tapes` seeds the dry-run library. A real library ignores that list and learns barcodes from `mtx status`.

Library paths should be the Jellyfin library roots. A file at `D:/Media/TV Shows/Series Name (Year)/Season 01/Episode.mkv` is stored on tape as:

```text
TV Shows/Series Name (Year)/Season 01/Episode.mkv
```

alongside its `.srt`, `.nfo`, and artwork. Filenames are not rewritten.

## First-run sequence

1. Edit `jellyfin.library_paths`, `jellyfin.api_key`, and `cache.disk_path`.
2. On hardware, set `tape.dry_run: false`, `changer_device`, `capacity_bytes`, and the drive devices.
3. Start the daemon.
4. Register the cartridges that are physically in the library:

```bash
curl -X POST http://127.0.0.1:8787/admin/tapes/sync-inventory \
  -H "Content-Type: application/json" -d "{}"
```

New barcodes are assigned to whichever pool has fewer in-library tapes. After Mirror tapes are vaulted, the next blanks join the Mirror pool. Pass `{"copy_role": "mirror"}` to force the role. Re-running sync only refreshes `in_library`. A tape already marked `vaulted_offsite` stays vaulted until you mark it active again.

5. Scan the libraries and queue the backup. Jobs are ordered by `created_at` ascending. Within a title, the video is queued with its sidecars, Primary copy first, then Mirror:

```bash
curl -X POST http://127.0.0.1:8787/admin/ingest-library
```

6. The background worker mounts a tape, copies each file in full, verifies SHA-256, and rewrites the two index files at the cartridge root. When both copies are verified and the real file is still on disk, the item becomes `online_backed_up`.

Videos (`.mkv`, `.mp4`, `.avi`, `.ts`) are `file_category=video` and may be evicted. Subtitles and artwork (`.srt`, `.ass`, `.vtt`, `.nfo`, `.jpg`, `.jpeg`, `.png`) are `file_category=sidecar`, linked through `parent_media_id`, and never evicted. Episode-specific sidecars match the video stem (`Episode.en.srt`, `Episode-thumb.jpg`). Folder art such as `poster.jpg` or `folder.jpg` is attached to the oldest video in that directory so it lands on the same cartridge.

## Offsite rotation

Vault the Mirror barcodes you are about to remove. Their `media_tape_locations` rows stay in SQLite as the offline manifest. The worker will not load a vaulted, degraded, or retired tape.

```bash
curl -X POST http://127.0.0.1:8787/admin/tapes/vault \
  -H "Content-Type: application/json" \
  -d "{\"barcodes\": [\"M00001L8\"]}"
```

Pull those cartridges, insert blanks, then:

```bash
curl -X POST http://127.0.0.1:8787/admin/tapes/sync-inventory -H "Content-Type: application/json" -d "{}"
curl -X POST http://127.0.0.1:8787/admin/rebuild-mirrors
```

Rebuild scans for items that do not have a verified `copy_number=2` on an in-library tape whose status is `active` or `full`.

- If the file is still on disk (`online_backed_up` or `unbacked`), the job reads the disk and leaves `source_tape_barcode` empty.
- If the file was evicted (`archived`), the job reads the in-library Primary tape. Items whose Primary is also out of the library are skipped until a readable source exists.

`drive_count: 1` loads the Primary, copies a batch (bounded by `staging_batch_bytes`) into `staging_dir`, unloads it, loads the new Mirror, writes the batch, checks the checksums, and deletes the stage. `drive_count: 2` mounts the source on drive 0 and the destination on drive 1 and copies directly. A user restore (priority 1–3) is picked up between files.

A playback restore that finds the Primary vaulted, degraded, or unreadable automatically uses the in-library Mirror.

If a write fails because no cartridge has room, the job is marked `failed`. Insert media, sync, then:

```bash
curl -X POST http://127.0.0.1:8787/admin/jobs/retry-failed
```

`POST /admin/tapes/mark` with `{"barcode": "M00001L8", "status": "active"}` clears a `degraded` or returned `vaulted_offsite` tape. Status values are `active`, `full`, `vaulted_offsite`, `degraded`, and `retired`.

## Jellyfin webhook

In the Jellyfin webhook plugin, send playback notifications to:

```text
POST http://<tape-host>:8787/webhook/jellyfin
```

| Event | Behavior |
| --- | --- |
| `PlaybackStart` | If the item is `archived`, queue a restore at priority 1 and pin it for 48 hours. For an episode, also queue later episodes of that season that reside on the same in-library cartridge, at priority 3, pinned for 24 hours. |
| `PlaybackProgress` | At or above `progress_threshold` (50%) on an episode, look at `episode_number + 1`. If that episode is online, extend `pin_until` by 24 hours. If it is archived or already queued, queue or promote a restore at priority 2 and pin it for 48 hours. |

Both events update `last_accessed`. Unknown items return HTTP 200 so Jellyfin does not retry forever. An in-progress prefetch is promoted rather than duplicated when playback crosses 50%.

Job priority, lowest number first:

| Priority | Work |
| --- | --- |
| 1 | User pressed play |
| 2 | Next episode, playback passed 50% |
| 3 | Later episodes on the same cartridge |
| 4 | Archive writes and Mirror rebuilds |

## Eviction

When `cache.disk_path` is at or above `high_water_mark`, the worker selects videos where:

- `never_evict` is false
- `status` is `online_backed_up`
- `pin_until` is empty or in the past
- every required copy number is verified
- at least one verified copy is on an in-library tape that is not vaulted, degraded, or retired

The oldest `last_accessed` (then `created_at`) goes first. The video path is replaced with a tiny Matroska placeholder, the poster gets a red `[TAPE]` badge, `status` becomes `archived`, and Jellyfin is asked to refresh the item. The original poster is kept under `data/poster_backups` and put back when the file is restored. `.srt` and `.nfo` files are not touched. The catalog remembers the original byte size; the placeholder is not written to tape.

## Standalone export

Dub a self-contained tape for someone else without changing the HSM catalog:

```bash
curl -X POST http://127.0.0.1:8787/admin/export-to-tapes \
  -H "Content-Type: application/json" \
  -d "{\"series_name\": \"Series Name (Year)\", \"target_barcodes\": [\"E00001L8\"]}"
```

`inventory_ids` can be used instead of, or in addition to, `series_name`. Passing a video id includes its sidecars. Files that are still the original bytes are read from disk. Archived videos, and posters whose on-disk bytes no longer match the catalog (the `[TAPE]` badge), are read from an in-library cartridge via the staging directory. The export writes the same folder layout plus a manifest that says the cartridge is a standalone dub. It does not insert `media_tape_locations` rows and does not change `media_inventory`. Tapes you export onto are marked `full` so later HSM writes do not mix into the dub. Use spare blanks, not the active Mirror set.

## HTTP API

| Method | Path | Body |
| --- | --- | --- |
| `GET` | `/` | Service name, version, dry-run flag |
| `GET` | `/health` | Database counts and drive settings |
| `POST` | `/admin/ingest-library` | Optional `{"jellyfin_items": [...]}` to supply metadata instead of calling Jellyfin |
| `POST` | `/admin/tapes/sync-inventory` | Optional `{"copy_role": "primary"\|"mirror"}` for new barcodes |
| `POST` | `/admin/tapes/vault` | `{"barcodes": ["M00001L8"]}` |
| `POST` | `/admin/tapes/mark` | `{"barcode": "M00001L8", "status": "active"}` |
| `GET` | `/admin/tapes` | All tape rows |
| `POST` | `/admin/rebuild-mirrors` | none |
| `POST` | `/admin/export-to-tapes` | `series_name` and/or `inventory_ids`, plus `target_barcodes` |
| `GET` | `/admin/jobs?status=pending` | Queue, highest priority first |
| `POST` | `/admin/jobs/retry-failed` | Requeue every `failed` job |
| `GET` | `/admin/inventory` | Media rows and their tape locations |
| `POST` | `/webhook/jellyfin` | Jellyfin webhook payload |

## Catalog

SQLite, via SQLAlchemy. The file defaults to `data/jellytape.db`.

**`tapes`** — `barcode` (primary key), `copy_role` (`primary`, `mirror`), `status` (`active`, `full`, `vaulted_offsite`, `degraded`, `retired`), `in_library`, `free_space_bytes`, `last_mounted`.

**`media_inventory`** — one row per file. `jellyfin_item_id`, `parent_media_id` (sidecar to video), `file_category` (`video`, `sidecar`), `never_evict`, `media_type` (`movie`, `episode`, `other`), series/season/episode, `local_path` (unique), `file_size_bytes`, `checksum_sha256`, `created_at`, `last_accessed`, `pin_until`, `status` (`unbacked`, `online_backed_up`, `queued_restore`, `restoring`, `archived`).

**`media_tape_locations`** — `inventory_id`, `tape_barcode`, `copy_number` (`1` Primary, `2` Mirror), `ltfs_path`, `verified`. A vaulted Mirror row is kept. A rebuild adds a new `copy_number=2` row on the replacement cartridge rather than deleting the offline one.

**`job_queue`** — `job_type` (`restore`, `archive_write`, `mirror_rebuild`), `inventory_id`, `source_tape_barcode`, `target_tape_barcode`, `target_copy_number`, `priority`, `status` (`pending`, `processing`, `completed`, `failed`), `created_at`.

A file moves `unbacked` to `online_backed_up` once every required copy is verified. Eviction sets `archived`. Playback sets `queued_restore`, the worker sets `restoring`, and a verified copy-back sets `online_backed_up` again.

## Tape layout

Every write checks `free_space_bytes` against the file size plus `safety_buffer_bytes`. A file larger than `capacity_bytes` minus the buffer fails the job. It is not spanned. When the current cartridge cannot hold the next whole file, that cartridge becomes `full` and the file starts on the next active cartridge of the same role. Folders from several cartridges merge with a normal file copy.

At the root of each LTFS volume:

- `TAPE_MANIFEST.txt` lists the series, seasons, episodes, and movies on that cartridge, with sizes and checksums.
- `SHA256SUMS.txt` is a standard `sha256sum` list of the media files.

The worker serializes changer access. Database transactions are short, so a webhook can enqueue a restore while a large copy is in progress. The restore runs after the current file.

## Project layout

```text
jellytape/          daemon package (API, catalog, worker, mtx/ltfs driver)
config.yaml         runtime configuration
scripts/start.ps1   Windows venv launcher
scripts/start.sh    Linux venv launcher
deploy/jellytape.service
tests/              dry-run lifecycle tests
```

`tape_driver.py` parses `mtx status`, loads and unloads slots, and mounts LTFS. `SimulatedTapeDriver` implements the same operations against directories so the tests and a Windows workstation can run the full lifecycle.

## Tests

```powershell
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest
```

The tests use temporary SQLite databases and the simulator. They cover oldest-first ingest and sidecar linking, refusal to span a file, vault plus Mirror rebuild from disk and from a Primary tape (one drive and two drives), webhook prefetch, lookahead, and Mirror failover, video-only eviction, and standalone export.

## Logs

The daemon writes `data/jellytape.log` plus stdout. A failed job records the reason there. `GET /admin/jobs?status=failed` lists the rows to retry.
