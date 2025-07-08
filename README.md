# MEGA -> PeerTube migration script

vibe coded script to migrate (and transcode) videos from mega cloud to peertube 😎

## requirements
- `python 3.9`
- `ffmpeg` in path
- [`MEGA CMD`](https://mega.io/de/cmd) in path

## usage 

- create virtual environment with python 3.9 as interpreter (optional)
- copy `.env.example` and rename to `.env` -> fill in all required values
- install dependencies `pip install -r requirements.txt`
- run `python ./migration.py`
- can be stopped and restarted at any point as long as the work directory with the `state.db` file persists

## description

- creates a `work` folder with (folder name can be changed in `.env`):
  - `downloads` folder
  - `transcoded` folder
  - `state.db` file

- uses mega client to note all videos from mega folder in DB
- uses queues to then download, transcode and upload in parallel
- stores the state in DB (`pending | downloaded | transcoded | uploaded | skipped (in case not a video file; see todo) | upload_failed (see todo large files)`)

## TODO

- [ ] check if video is already uploaded (when DB is created) -> note in DB
- [ ] prevent non video files to end up being downloaded in the first place
- [ ] maybe use resumable upload endpoint
- [ ] upload in chunks possible for large files?