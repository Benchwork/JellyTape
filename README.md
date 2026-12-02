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
- For a robotic library: Linux with `mtx` and LTFS (`ltfs`, `umount`). `drive_count` is 1 or 2.
- For one external drive and no robot: `changer_mode: standalone`. The daemon talks to `drive_device` and asks you to insert each cartridge.
- For development, or any machine without a drive: `changer_mode: dry_run`. Cartridges are directories under `data/sim-library`.

## Install and run

Windows:

```powershell
.\scripts\start.ps1
```

Linux:

```sh
sh scripts/start.sh
```

Either script creates `.venv`, installs `requirements.txt`, and runs `python -m jellytape`. The operator console and API listen on `127.0.0.1:8787`. Open `http://127.0.0.1:8787/` for the dashboard. Interactive API docs are at `http://127.0.0.1:8787/docs`.

On Debian or Ubuntu, install the release package instead of copying the tree by hand. Each package matches one Python minor version:

```sh
# Debian 13, Python 3.13. The 0.4.0 package is not built yet; 0.3.0 is the current one.
sudo apt install ./jellytape_0.3.0-1_amd64.deb

# Debian 12, Python 3.11
sudo apt install ./jellytape_0.4.0-1_debian12_amd64.deb
```

The package is built for one Python minor version and one CPU architecture (the machine that ran `packaging/build-deb.sh`). It unpacks to `/opt/jellytape`, creates a virtualenv from the bundled wheels, and installs `jellytape.service`. Configuration is `/etc/jellytape/config.yaml`. The catalog and staging files live in `/var/lib/jellytape`. The service runs as the `jellytape` user. `apt purge jellytape` removes that catalog directory. Rebuild the package with `sh packaging/build-deb.sh` on a Debian or Ubuntu host that has `python3-pip` and `dpkg-deb`.

Debian does not ship `ltfs` or `mkltfs`. The release includes a separate package built from Linear Tape File System 2.4.9.0 (format specification 2.4.0). It installs the compiled `ltfs`, `mkltfs`, and `ltfsck` binaries under `/usr/local` and does not format a cartridge:

```sh
# Debian 12
sudo apt install ./ltfs_2.4.9.0-1_debian12_amd64.deb

# Debian 13
sudo apt install ./ltfs_2.4.9.0-1_debian13_amd64.deb

sudo usermod -aG tape jellytape
```

The Debian 12 package is linked against `libfuse2`, `libicu72`, `libperl5.36`, and `libsnmp40`.

`apt` installs these dependencies for `ltfs_2.4.9.0-1_debian13_amd64.deb`. The package itself ships `libltfs.so.0`.

| Package | Version | What it supplies |
| --- | --- | --- |
| `libc6` | `>= 2.38` | `libc.so.6` |
| `libfuse2t64` | `>= 2.8` | `libfuse.so.2` |
| `libicu76` | `>= 76.1-1~` | `libicuuc.so.76`. Also pulls `libgcc-s1` and `libstdc++6` |
| `libsnmp40t64` | `>= 5.9.4+dfsg` | `libnetsnmp.so.40` and `libnetsnmpagent.so.40`. Also pulls `libperl5.40`, `libssl3t64`, `libwrap0`, `libpci3`, `libsensors5`, and `libsnmp-base` |
| `libuuid1` | `>= 2.16` | `libuuid.so.1` |
| `libxml2` | `>= 2.7.4` | `libxml2.so.2`. Also pulls `zlib1g` and `liblzma5` |
| `fuse` | | Transitional package. Depends on `fuse3`, which provides `fusermount` |

Add `jellytape` to the `tape` group so it can open `/dev/sg*` and `/dev/nst*`, then restart the service. LTFS mounts through the SCSI generic device (`/dev/sgN`). Leave `/dev/st` and `/dev/nst` unused while the volume is mounted. Rebuild a Debian 13 package with `sh packaging/build-ltfs-from-source.sh` inside Debian 13. On a machine that already has LTFS installed, `sh packaging/build-ltfs-deb.sh` packs that install for Debian 12.

On Windows the same venv process can be registered with NSSM; the start script has the command.

Set `server.admin_token` in `config.yaml` before exposing the port beyond localhost. Admin routes then require the header `X-Admin-Token`. Leave it empty on a trusted local socket.

## Configuration

`config.yaml` is the whole configuration. Paths inside it are resolved relative to the file.

| Key | Default | Role |
| --- | --- | --- |
| `redundancy_count` | `2` | Copies written per file. `1` is Primary, `2` is Mirror. |
| `drive_count` | `1` | `1` stages Mirror rebuilds on disk and swaps cartridges. `2` copies between two mounted LTFS drives. |
| `high_water_mark` | `85` | Evict videos when `cache.disk_path` usage reaches this percent. |
| `staging_dir` | `./data/staging` | SSD scratch space for single-drive rebuilds and exports of archived files. |
| `safety_buffer_bytes` | `1073741824` (1 GiB) | Free space that must remain after a file. If the file does not fit, the cartridge is marked full and the file starts on the next one. |
| `jellyfin.library_paths` | | One entry per Jellyfin library root, such as `D:/Media/TV Shows`. The folder name is kept on tape. |
| `jellyfin.api_key` | | Used for `DateCreated`, `LastPlayedDate`, and `POST /Items/{id}/Refresh`. |
| `jellyfin.path_rewrites` | `[]` | Map a path prefix Jellyfin reports onto the local path. |
| `jellyfin.webhook_token` | | If set, webhooks must send `X-Webhook-Token` or `Authorization: Bearer`. |
| `changer_mode` | `dry_run` | `dry_run` simulates the library. `standalone` is one external drive and skips `mtx`. `library` uses `mtx` and `ltfs`. This overrides `tape.dry_run`. |
| `tape.dry_run` | follows `changer_mode` | Kept so older configs still load. `true` means `dry_run` when `changer_mode` is omitted. |
| `tape.drive_device` | `/dev/nst0` | Standalone drive. LTFS wants the SCSI generic node, for example `/dev/sg5`. |
| `tape.changer_device` | `/dev/sg0` | Changer device passed to `mtx -f` in `library` mode. |
| `ntfy_webhook_url` | empty | If set, a standalone insert request is POSTed here (ntfy). |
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

1. On Settings, set the Jellyfin URL, API key, and library folders, then use Save and restart. `cache.disk_path` stays in `config.yaml`.
2. On a robot, set `changer_mode: library`, `changer_device`, `capacity_bytes`, and the drive devices. For a single external drive set `changer_mode: standalone` and `tape.drive_device`. Leave `changer_mode: dry_run` when there is no drive.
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
| `PlaybackProgress` | An archived item is restored the same way as `PlaybackStart`, so a missed start event still copies the file back. At or above `progress_threshold` (50%) on an episode, look at `episode_number + 1`. If that episode is online, extend `pin_until` by 24 hours. If it is archived or already queued, queue or promote a restore at priority 2 and pin it for 48 hours. |

Both events update `last_accessed`. Unknown items return HTTP 200 so Jellyfin does not retry forever. An in-progress prefetch is promoted rather than duplicated when playback crosses 50%.

The Jellyfin webhook plugin sends the JSON object as a JSON string. JellyTape decodes that body twice. An item is matched by Jellyfin item id, then by exact path, then by series, season, and episode. Series names are compared with punctuation removed, and a stored release-folder name that starts with the Jellyfin title also matches. Item ids are stored in the form the webhook sends.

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

The oldest `last_accessed` (then `created_at`) goes first. The video path is replaced with a symlink to a shared 5-minute still-image video stored outside the Jellyfin library in `data/placeholders/` (`retrieving.mp4`, `retrieving.mkv`, `retrieving.avi`, and `retrieving.ts`). The picture says the title is being retrieved from tape. Many library paths share that one file. A restore replaces the directory entry and does not overwrite the shared video. The poster gets a red `[TAPE]` badge, `status` becomes `archived`, and Jellyfin is asked to refresh the item. The original poster is kept under `data/poster_backups` and put back when the file is restored. `.srt` and `.nfo` files are not touched. The catalog remembers the original byte size; the placeholder is not written to tape.

The Library page can do the same replacement without waiting for the high-water mark. **Offload** runs only when the video is `online_backed_up` and a verified in-library tape copy already exists. It does not write the tape again. **Restore** queues a copy back from that tape. **Offload all** and **Restore all** act on the catalog. **Offload show** acts on one series name.

## Standalone export

Dub a self-contained tape for someone else without changing the HSM catalog:

```bash
curl -X POST http://127.0.0.1:8787/admin/export-to-tapes \
  -H "Content-Type: application/json" \
  -d "{\"series_name\": \"Series Name (Year)\", \"target_barcodes\": [\"E00001L8\"]}"
```

`inventory_ids` can be used instead of, or in addition to, `series_name`. Passing a video id includes its sidecars. Files that are still the original bytes are read from disk. Archived videos, and posters whose on-disk bytes no longer match the catalog (the `[TAPE]` badge), are read from an in-library cartridge via the staging directory. The export writes the same folder layout plus a manifest that says the cartridge is a standalone dub. It does not insert `media_tape_locations` rows and does not change `media_inventory`. Tapes you export onto are marked `full` so later HSM writes do not mix into the dub. Use spare blanks, not the active Mirror set.

## Standalone drive

`changer_mode: standalone` never calls `mtx`. Jobs use `tape.drive_device`. Point that at the SCSI generic device LTFS opens, for example `/dev/sg5`. When the mounted LTFS volume is not the barcode the job needs, the job stays `waiting_for_tape`, the dashboard shows **Insert tape BARCODE**, and JellyTape POSTs that same line to `ntfy_webhook_url` if it is set. The worker reads a `TAPE_MANIFEST.txt` line `Barcode:` from the mount. You can also press **Confirm tape inserted** or `POST /admin/tapes/confirm-inserted`.

**Unmount** releases the filesystem and leaves the cartridge in the drive. **Eject** unmounts, then ejects the cartridge (`sg_start --eject` for an `sg` device, otherwise `mt -f <device> eject`). **Format new cartridge** erases the cartridge that is in the drive. The form requires the erase checkbox. `mkltfs -s` is the first 6 alphanumeric characters of the barcode (`000162` for `000162L6`) and `-n` is the full barcode. After the format, JellyTape mounts the volume, writes `Barcode:` into `TAPE_MANIFEST.txt`, and registers the tape. A new barcode becomes a Mirror when a Primary is already in the catalog. On a machine with no device node, including the tests, the same wait/confirm/format flow uses directories under `data/sim-library/standalone`.

A restart returns any job left in `processing` to `pending`, then the worker continues. The job queue on the dashboard shows each job's date and time, newest first. The worker still runs the highest-priority pending job.

## Web UI

The pages are Jinja2, HTMX, and the Tailwind CDN. There is no frontend build.

- `/` shows drive status, the insert-tape banner in standalone mode, **Unmount** and **Eject**, cache disk usage against `high_water_mark`, and the job queue. The queue shows date and time with the newest job at the top. Pending and waiting jobs can be cancelled. Failed jobs can be retried.
- `/library` lists catalog videos. **Offload** swaps in the shared placeholder when a tape copy already exists. **Restore** queues the copy back. **Offload all**, **Restore all**, and **Offload show** apply those actions in bulk.
- `/tapes` lists cartridges, free space, and each manifest. From here you can vault selected mirror tapes, rebuild missing in-library mirrors, unmount, eject, format a new cartridge, and export a series onto spare tapes.
- `/settings` edits `changer_mode`, `drive_device`, `changer_device`, `drive_count`, `redundancy_count`, `high_water_mark`, the Jellyfin URL and API key, and `ntfy_webhook_url`. Saving rewrites `config.yaml` (comments are dropped). A mode or drive-device change swaps the driver without a restart. Leave the API key blank to keep the current one.
- `/help` is the operator guide: everyday use and troubleshooting. The API reference stays at `/docs`.

## HTTP API

| Method | Path | Body |
| --- | --- | --- |
| `GET` | `/` | Operator dashboard, job queue, unmount, and eject |
| `GET` | `/library` | Offload a file that is already on tape, or queue a restore |
| `GET` | `/tapes` | Cartridges, vault, rebuild, export, unmount, eject, and format |
| `GET` | `/settings` | Edit `config.yaml` |
| `GET` | `/health` | Database counts, changer mode, and drive settings |
| `POST` | `/admin/ingest-library` | Optional `{"jellyfin_items": [...]}` to supply metadata instead of calling Jellyfin |
| `POST` | `/admin/tapes/sync-inventory` | Optional `{"copy_role": "primary"\|"mirror"}` for new barcodes |
| `POST` | `/admin/tapes/vault` | `{"barcodes": ["M00001L8"]}` |
| `POST` | `/admin/tapes/confirm-inserted` | Optional `{"barcode": "P00001L8"}`. Standalone only. Requeues jobs waiting for that label. |
| `POST` | `/admin/tapes/format` | `{"barcode": "000163L6"}`. Standalone only. Runs `mkltfs` with a 6-character serial and registers the barcode. |
| `POST` | `/admin/tapes/mark` | `{"barcode": "M00001L8", "status": "active"}` |
| `GET` | `/admin/tapes` | All tape rows |
| `POST` | `/admin/rebuild-mirrors` | none |
| `POST` | `/admin/export-to-tapes` | `series_name` and/or `inventory_ids`, plus `target_barcodes` |
| `GET` | `/admin/jobs?status=pending` | Queue, highest priority first |
| `POST` | `/admin/jobs/retry-failed` | Requeue every `failed` job |
| `POST` | `/admin/jobs/{id}/cancel` | Cancel a `pending` or `waiting_for_tape` job |
| `POST` | `/admin/jobs/{id}/retry` | Requeue one `failed` job |
| `GET` | `/admin/inventory` | Media rows and their tape locations |
| `POST` | `/webhook/jellyfin` | Jellyfin webhook payload |

## Catalog

SQLite, via SQLAlchemy. The file defaults to `data/jellytape.db`.

**`tapes`** — `barcode` (primary key), `copy_role` (`primary`, `mirror`), `status` (`active`, `full`, `vaulted_offsite`, `degraded`, `retired`), `in_library`, `free_space_bytes`, `last_mounted`.

**`media_inventory`** — one row per file. `jellyfin_item_id`, `parent_media_id` (sidecar to video), `file_category` (`video`, `sidecar`), `never_evict`, `media_type` (`movie`, `episode`, `other`), series/season/episode, `local_path` (unique), `file_size_bytes`, `checksum_sha256`, `created_at`, `last_accessed`, `pin_until`, `status` (`unbacked`, `online_backed_up`, `queued_restore`, `restoring`, `archived`).

**`media_tape_locations`** — `inventory_id`, `tape_barcode`, `copy_number` (`1` Primary, `2` Mirror), `ltfs_path`, `verified`. A vaulted Mirror row is kept. A rebuild adds a new `copy_number=2` row on the replacement cartridge rather than deleting the offline one.

**`job_queue`** — `job_type` (`restore`, `archive_write`, `mirror_rebuild`), `inventory_id`, `source_tape_barcode`, `target_tape_barcode`, `target_copy_number`, `priority`, `status` (`pending`, `processing`, `waiting_for_tape`, `completed`, `failed`), `created_at`, `expected_barcode`, `detail`. Startup adds `expected_barcode` and `detail` to an existing database; it does not drop rows.

A file moves `unbacked` to `online_backed_up` once every required copy is verified. Eviction sets `archived`. Playback sets `queued_restore`, the worker sets `restoring`, and a verified copy-back sets `online_backed_up` again.

## Tape layout

Every write checks `free_space_bytes` against the file size plus `safety_buffer_bytes`. A file larger than `capacity_bytes` minus the buffer fails the job. It is not spanned. When the current cartridge cannot hold the next whole file, that cartridge becomes `full` and the file starts on the next active cartridge of the same role. Folders from several cartridges merge with a normal file copy.

At the root of each LTFS volume:

- `TAPE_MANIFEST.txt` lists the series, seasons, episodes, and movies on that cartridge, with sizes and checksums.
- `SHA256SUMS.txt` is a standard `sha256sum` list of the media files.

The worker serializes changer access. Database transactions are short, so a webhook can enqueue a restore while a large copy is in progress. The restore runs after the current file.

## Project layout

```text
jellytape/          daemon package (API, catalog, worker, tape drivers, Jinja templates)
config.yaml         runtime configuration
scripts/start.ps1   Windows venv launcher
scripts/start.sh    Linux venv launcher
deploy/jellytape.service
packaging/          Debian package builds (JellyTape wheels, and the LTFS binaries)
tests/              dry-run lifecycle tests
```

`tape_driver.py` parses `mtx status`, loads and unloads slots, and mounts LTFS. `SimulatedTapeDriver` implements the same operations against directories so the tests and a Windows workstation can run the full lifecycle. `StandaloneTapeDriver` skips `mtx` and waits until the volume label in the external drive matches the barcode the job needs.

## Tests

```powershell
.\.venv\Scripts\python -m pip install -r requirements-dev.txt
.\.venv\Scripts\python -m pytest
```

The tests use temporary SQLite databases and the simulator. They cover oldest-first ingest and sidecar linking, refusal to span a file, vault plus Mirror rebuild from disk and from a Primary tape (one drive and two drives), webhook prefetch, lookahead, and Mirror failover, video-only eviction onto the shared placeholder, library offload and restore, standalone confirm/format/eject, and a job left `processing` by a restart.

## Logs

The daemon writes `data/jellytape.log` plus stdout. A failed job records the reason there. `GET /admin/jobs?status=failed` lists the rows to retry.
