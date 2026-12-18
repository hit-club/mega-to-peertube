# mega-to-peertube

Moves the Hitness Club recordings from MEGA to the PeerTube archive (`archive.hitness.club`). Each MEGA folder belongs to one PeerTube channel; its videos are downloaded, transcoded to 720p H.264 with normalized audio and uploaded there. It runs on whoever's computer has the time and the GPU, not on the VPS. The state is shared in Directus, so several people can run it, from any computer. This README covers how it's built, set up and operated.

```mermaid
flowchart TD
    M[("MEGA folders")] -- "MEGAcmd: list + download" --> R["migration.py<br/>(your computer)"]
    D[("Directus cms.hitness.club<br/>archive_folders, archive_videos")] <-- "claim videos, status, peertube_id" --> R
    R -- "ffmpeg: 720p H.264, loudnorm" --> R
    R -- "upload / replace file" --> P["PeerTube<br/>archive.hitness.club"]
    A["People in the Directus app"] -- "add folders, retry, fix mappings" --> D
```

## Components

- **migration.py** (this repo): a Python CLI. `run` does, in this order:
  1. **Sync**: lists every enabled folder on MEGA and brings `archive_videos` in line. New files are added as `pending` (non-video files right away as `skipped`), renamed files updated, and files that are gone from MEGA marked `missing`. If MEGA lists no files at all, nothing is marked missing, because that is more likely a MEGA problem than an emptied folder.
  2. **Pipeline**: download → transcode → upload in parallel threads, connected by bounded queues. A stage pauses while the next one is busy (back pressure), so only a few files sit in the work folder at a time.
     - **Download** workers claim one video at a time in Directus and fetch it with `mega-get` into `WORK_DIR/downloads/<id>/`.
     - **Transcode**: H.264 (high profile, 8 bit) scaled to `TARGET_HEIGHT`, as `.mp4` with faststart. Audio is loudness normalized (`loudnorm`, -14 LUFS, -1 dB true peak) and encoded as AAC at 48 kHz. `nvenc` uses the NVIDIA GPU for decoding, scaling and encoding; `x264` runs on the CPU.
     - **Upload** to the channel of the video's folder as a public video, named after the MEGA file without extension. The new PeerTube id, uuid and channel are written back to `archive_videos`. If the video already has a `peertube_id`, the file of that video is replaced instead (resumable upload, see [Common tasks](#common-tasks)).
  3. When nothing is left to claim, the stages shut down one after another and the script exits.

- **`archive_folders` (Directus)**: one row per MEGA folder: `name`, `mega_path`, `peertube_channel_id`, `peertube_channel` (the handle, only for reading), `enabled`, `notes`. This is the folder → channel mapping. It lives in Directus so nobody has to keep folder paths or channel ids in their `.env`.

- **`archive_videos` (Directus)**: one row per MEGA file.

  | field | meaning |
  | --- | --- |
  | `folder` | the `archive_folders` row the file is in |
  | `mega_handle` | MEGA's id of the file (unique). It stays the same when a file is renamed or moved, so the sync can follow it |
  | `mega_path`, `mega_filename`, `mega_size` | where the file is on MEGA |
  | `status` | see below |
  | `stage` | `download` / `transcode` / `upload`: where a `processing` video is, or where a `failed` one failed |
  | `error` | why it failed (for transcoding the last lines of ffmpeg's output) |
  | `claimed_by`, `claimed_at` | which machine (`WORKER_NAME`) works or last worked on it, and since when |
  | `peertube_id`, `peertube_uuid` | the video on PeerTube |
  | `peertube_channel_id`, `peertube_channel` | the channel the video **actually is in** on PeerTube. Usually the folder's channel, but videos can be moved on PeerTube or have been uploaded by hand |
  | `mapping` | how `peertube_id` was found: `upload` (uploaded by this tool), `imported` (from the old local `state.db`), `source_filename` (exact match by `reconcile`), `suggested` (fuzzy match by `reconcile`, to be checked), `confirmed` (checked by a person) |

  Statuses:

  | status | meaning |
  | --- | --- |
  | `pending` | waiting to be processed. With a `peertube_id` set, it means: replace the file of that PeerTube video |
  | `processing` | claimed by `claimed_by`, currently in `stage` |
  | `uploaded` | on PeerTube |
  | `skipped` | not a video file (`.mp4`, `.mkv`, `.mov`, `.avi`), never downloaded |
  | `failed` | see `stage` and `error`; retried only when set back to `pending` |
  | `missing` | the file is gone from MEGA. The row stays so the PeerTube mapping isn't lost; if the file shows up again it goes back to `uploaded` or `pending` |

- **Directus access**: the role *Archive Migration* with the policy *mega-to-peertube* (no app access): `archive_folders` read; `archive_videos` create, read, update, **no delete**. Its service user's static token is the `DIRECTUS_TOKEN` everybody puts in their `.env`. One shared user is enough, because `claimed_by` already records which machine did what.

- **MEGA** through [MEGAcmd](https://mega.io/cmd): `mega-ls` and `mega-get` have to be on the `PATH`. The login is kept by the MEGAcmd server, so `mega-login` only runs when there is no session yet (repeated logins can get the account locked).

- **PeerTube** (`archive.hitness.club`, PeerTube 7.x): logs in with username and password (OAuth password grant) and logs in again when the token expires, so runs longer than a day keep working.

## Several people at once

- A download worker **claims** a video before touching it: `status = processing`, `claimed_by`, `claimed_at`. The claim is a Directus update filtered on "still claimable", followed by reading the row back. Directus has no real atomic compare-and-set, but the window is a few milliseconds. Within one process, only one thread claims at a time.
- Each stage renews `claimed_at`. A video claimed longer ago than `CLAIM_TIMEOUT_HOURS` (default 12) counts as abandoned and may be claimed by another machine. The upload worker checks right before uploading that the claim is still its own, so a taken-over video isn't uploaded twice.
- **Interrupted runs** (Ctrl+C, crash, reboot): the videos stay `processing` with this machine's name. On the next `run` on the same machine (same `WORKER_NAME`), they continue: from the transcoded file if it's there, else from the downloaded file, else with a new download. If the machine never comes back, others take them over after the claim timeout.
- Local files are only a cache: after a failed transcode or upload, the files are deleted, and a retry downloads again, possibly on another machine.

## Config

`.env` in the repo folder (copy `.env.example`), read at start:

- `MEGA_EMAIL`, `MEGA_PASSWORD`: MEGA account with the archive folders
- `PEERTUBE_URL`, `PEERTUBE_USER`, `PEERTUBE_PASS`: PeerTube instance and the account that owns the archive channels
- `DIRECTUS_URL`, `DIRECTUS_TOKEN`: `https://cms.hitness.club` and the token of the migration service user (see above)
- `WORKER_NAME`: name of this machine in `claimed_by`, defaults to the computer name. Two computers with the same name need different values.
- `WORK_DIR`: scratch folder for downloads, transcoded files, `reconcile` reports and its cache (default `./work`)
- `CLAIM_TIMEOUT_HOURS`: after how long another machine may take over a claimed video (default 12). Has to be longer than the slowest single stage of one video.
- `VIDEO_ENCODER`: `nvenc` (default, needs an NVIDIA GPU and an ffmpeg built with CUDA/NVENC) or `x264` (CPU)
- `TARGET_HEIGHT`: output height in pixels, width follows the aspect ratio (default 720)
- `VIDEO_CRF`: quality; NVENC `-cq` or x264 `-crf` (lower = better quality, bigger file; default 28)
- `FFMPEG_PRESET`: x264 preset name (`ultrafast` … `veryslow`), mapped to the NVENC presets `p1` … `p7` for `nvenc`
- `AUDIO_BITRATE`: AAC bitrate (default `256k`)
- `DOWNLOAD_WORKERS`, `TRANSCODE_WORKERS`, `UPLOAD_WORKERS`: threads per stage (default 1)
- `TRANSCODE_QUEUE_SIZE`, `UPLOAD_QUEUE_SIZE`: how many finished jobs may wait for the next stage before the previous stage pauses (default 1)
- `LOG_LEVEL`: default `INFO`

Which folders exist and where they go is configured in Directus (`archive_folders`), not here.

## Running

It runs on your own computer, not on the VPS.

Requirements:
- Python 3.9 or newer
- `ffmpeg` on the `PATH`; for `VIDEO_ENCODER=nvenc` built with CUDA/NVENC, plus an NVIDIA GPU
- [MEGAcmd](https://mega.io/cmd) on the `PATH`
- disk space for a few videos at a time in `WORK_DIR` (single recordings are up to ~12 GB)

```
python -m venv .venv
.venv\Scripts\activate            # Linux/macOS: source .venv/bin/activate
pip install -r requirements.txt
copy .env.example .env            # then fill it in
python migration.py status
python migration.py run
```

Commands:

- `python migration.py run`: sync all enabled folders, then process everything `pending`
  - `--folder "Heavy Rotation"`: only this folder (can be repeated; also works for disabled folders)
  - `--limit 5`: claim at most 5 new videos, e.g. to try it out
  - `--sync-only`: only update `archive_videos` from MEGA
- `python migration.py status`: number of videos per folder and status
- `python migration.py reconcile [--dry-run] [--refresh]`: restore the PeerTube mapping, see below
- `python migration.py import-sqlite <state.db> --folder <name> [--dry-run]`: one-off import of a `state.db` of the old, local-only version. Rows that are already in Directus are left alone, so running it twice is harmless.

## Common tasks

All of these are done in the Directus app (`cms.hitness.club`) with your own Directus login.

- **Retry a failed video**: set `status` back to `pending`. Check `stage` and `error` first.
- **Replace the file of a video that is already on PeerTube** (e.g. a better cut): put the PeerTube video id in `peertube_id` and set `status` to `pending`. Needs file replacement to be enabled by the PeerTube admin. Uses the resumable upload, so files larger than 2 GB work.
- **Add a folder**: add an `archive_folders` row with the MEGA path and the channel. The channel id is shown in PeerTube or via `https://archive.hitness.club/api/v1/video-channels/<handle>`.
  - If videos of that folder are **already on PeerTube**, run `python migration.py run --folder <name> --sync-only`, then `reconcile`, and only then `run`. Otherwise everything in the folder counts as `pending` and gets uploaded a second time.
- **Pause a folder**: set `enabled` to false.
- **Check suggestions** from `reconcile`: filter `mapping = suggested`, compare `mega_filename` with the PeerTube video, then set `mapping` to `confirmed`. If a suggestion is wrong: clear `peertube_id`, `peertube_uuid` and the channel fields, and set `status` to what it should be.

## Restoring the mapping

The first version kept its state in a local SQLite file per folder and didn't store the PeerTube id of new uploads, so after videos were renamed on PeerTube, nothing linked them to their MEGA originals anymore. `reconcile` restores that link:

1. Rows that already have a `peertube_id`: checks that the video still exists, and fills in `peertube_uuid` and the channel it actually is in.
2. **Exact match**: PeerTube keeps the name of the file each video was uploaded from (`GET /api/v1/videos/{id}/source`, needs the owner's login), also after the video was renamed. That name is compared with the MEGA file name: extension, a `_720p` suffix, case and whitespace are ignored. Names that PeerTube stored with broken encoding (`dÃ¶rr` instead of `dörr`) are repaired first. → `mapping = source_filename`
3. **Fuzzy match** for the rest: title and upload name against the MEGA names of the folder that belongs to the video's channel. Names with different dates never match. With the same date, the artist parts (before "live" / "(" / the date) are also compared, which catches spellings like `…-20250607` vs `…-2025-06-07 22-10-45`. A match needs a score of at least 0.85 and a clear lead over the second best. → `mapping = suggested`
4. Every matched row is set to `uploaded`, because the video is evidently on PeerTube. This also makes sure a `pending` row never ends up with a `peertube_id` by accident, which would mean "replace that video's file".
5. Existing `peertube_id`s are never overwritten.

Everything that isn't a clean match ends up in `WORK_DIR/reports/reconcile-<time>.csv` (UTF-8, opens in Excel):

- `no_mega_original`: PeerTube videos with no MEGA file, e.g. uploaded by hand
- `other_channel`: videos that are in a different channel than their folder's
- `uploaded_but_not_found`: rows that are `uploaded` without any matching PeerTube video (deleted on PeerTube, or a second version of a file of which only one was uploaded)
- `ambiguous`, `peertube_video_gone`, `duplicate_peertube_id`

The source names are loaded at about 3 requests per second (PeerTube allows 50 per 10 seconds per IP), so the first run takes about 5 minutes for ~870 videos. They are cached in `WORK_DIR/peertube-sources.json`; `--refresh` loads them again. Always start with `--dry-run` and read the report.

## Notes / limitations

- **Big files fail to upload**: new videos still use the simple `POST /api/v1/videos/upload`, which fails for very large files. The four `failed` uploads of Live@TV STUDIO are 8–12 GB each. Using the resumable upload for new videos too (as file replacement already does) would fix that.
- Only files directly in a folder are processed, not subfolders.
- File and folder names on MEGA can change at any time; the sync follows them through `mega_handle`. A file moved into another configured folder moves with its row.
- A video's PeerTube title is only set on upload. Renaming it on PeerTube afterwards is fine and doesn't affect anything here.
- The two `state.db` files of the old version (`work/state.db` for Live@TV STUDIO and `heavy-rotation/state.db`) were imported into Directus on 2026-12-18 and aren't used anymore.

## TODO

- [ ] resumable upload for new videos (large files, see above)
- [ ] description with the artist's links, genre tags

## Keeping this README up to date (for agents)

Whenever you change how this tool works, is configured, set up or operated, update this README in the same commit. Match the existing style: a short intro, then sections like Components, Config, Running and Notes / limitations. Use a mermaid diagram where there's a flow worth showing. Write it for whoever runs this next: exact Directus collections and fields, env vars, commands, and *why* things are set up the way they are, not just what. Keep this section in place.
