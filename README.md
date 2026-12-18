# MEGA -> PeerTube migration script

vibe coded script to migrate (and transcode) videos from mega cloud to peertube 😎

## requirements
- `python 3.9`
- `ffmpeg` in path, built with CUDA / NVENC support
- NVIDIA GPU (transcoding uses `h264_nvenc`, there is no CPU fallback)
- [`MEGA CMD`](https://mega.io/de/cmd) in path

## usage 

- create virtual environment with python 3.9 as interpreter (optional)
- copy `.env.example` and rename to `.env` -> fill in all required values
- install dependencies `pip install -r requirements.txt`
- run `python ./migration.py`
- can be stopped and restarted at any point as long as the work directory with the `state.db` file persists

## configuration

all settings live in `.env` (see `.env.example`)

| setting | description |
| --- | --- |
| `MEGA_EMAIL`, `MEGA_PASSWORD` | mega login (required) |
| `MEGA_FOLDER_PATH` | mega folder to migrate; only files directly in this folder, no subfolders (required) |
| `PEERTUBE_URL`, `PEERTUBE_USER`, `PEERTUBE_PASS` | peertube instance and login (required) |
| `PEERTUBE_CHANNEL_ID` | channel the videos are uploaded to (required) |
| `TARGET_HEIGHT` | output height in pixels, width follows the aspect ratio |
| `VIDEO_CRF` | quality, passed to NVENC as `-cq` (lower = better quality, bigger file) |
| `FFMPEG_PRESET` | x264 style preset name (`ultrafast` ... `veryslow`), mapped to NVENC presets `p1` ... `p7` |
| `AUDIO_BITRATE` | AAC audio bitrate |
| `DOWNLOAD_ENABLED`, `TRANSCODING_ENABLED`, `UPLOAD_ENABLED` | switch single stages on or off |
| `DOWNLOAD_WORKERS`, `TRANSCODE_WORKERS`, `UPLOAD_WORKERS` | number of parallel workers per stage |
| `TRANSCODE_QUEUE_SIZE`, `UPLOAD_QUEUE_SIZE` | how many finished jobs may wait for the next stage before the previous stage pauses (limits disk usage in the work folder) |
| `WORK_DIR`, `DB_PATH` | location of the work folder and the state DB |
| `LOG_LEVEL` | log level |

## description

- creates a `work` folder with (folder name can be changed in `.env`):
  - `downloads` folder
  - `transcoded` folder
  - `state.db` file

- uses mega client to note all videos from mega folder in DB
- uses bounded queues to then download, transcode and upload in parallel; a stage pauses while the next one is busy (back pressure)
- stores the state in DB (`pending | downloaded | transcoded | uploaded | skipped (in case not a video file; see todo) | transcode_failed | upload_failed (see todo large files)`)
- on restart, `downloaded` and `transcoded` videos continue with their next stage
- when everything is done the stages shut down one after another and the script exits

### transcoding

- H.264 (high profile, 8 bit) via `h264_nvenc`, scaled to `TARGET_HEIGHT`, as `.mp4` with faststart
- audio is loudness normalized (`loudnorm`, -14 LUFS, -1 dB true peak) and encoded as AAC at 48 kHz
- only `.mp4`, `.mkv`, `.mov` and `.avi` files are transcoded, everything else is marked `skipped`

### upload

- videos are uploaded as public, named after the file (without extension)
- to replace the file of a video that already exists on peertube instead of creating a new one, set `peertube_id` of its row in `state.db` to the peertube video id before the upload stage runs
  - needs PeerTube >= 6.0 and file replacement enabled by the instance admin
  - uses the resumable upload, so files larger than 2GB work as well

### failed videos

- a failed transcode or upload doesn't stop the pipeline; the video is marked `transcode_failed` / `upload_failed` and its file stays in the work folder
- failed videos are not retried automatically; to retry, set the status in `state.db` back to `downloaded` (transcode) or `transcoded` (upload) and restart

## TODO

- [ ] check if video is already uploaded (when DB is created) -> note in DB
- [ ] prevent non video files to end up being downloaded in the first place
- [ ] use resumable upload for new videos as well (currently only used when replacing a file) -> large files
- [ ] retry failed videos automatically
