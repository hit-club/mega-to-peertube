import os
import subprocess

from sqlite3 import Cursor, Connection
from queue import Queue

from logger import logger
from util import to_relative_posix_path


def transcode_worker(
    transcode_queue: Queue,
    upload_queue: Queue,
    cursor: Cursor,
    db: Connection,
    download_dir,
    transcode_dir,
    target_height,
    ffmpeg_preset,
    video_crf,
    audio_bitrate,
    upload_enabled,
):
    """
    Worker that transcodes downloaded files into 720p MP4s.
    """
    while True:
        job = transcode_queue.get()  # blocks until item
        if job is None:  # sentinel to shutdown
            upload_queue.put(None)  # for upload worker sentinel
            transcode_queue.task_done()
            break

        file_id, filename = job
        in_path = to_relative_posix_path(os.path.join(download_dir, filename))
        logger.info(f"Received transcode job for {in_path}")
        base, extension = os.path.splitext(filename)

        # skip and delete non video files
        if not extension or extension.lower() not in [".mp4", ".mkv", ".mov", ".avi"]:
            cursor.execute(
                "UPDATE videos SET status='skipped', filename=? WHERE file_id=?",
                (
                    filename,
                    file_id,
                ),
            )
            os.remove(in_path)
            transcode_queue.task_done()
            continue

        out_name = f"{base}.mp4"
        out_path = os.path.join(transcode_dir, out_name)

        subprocess.run(
            [
                "ffmpeg",
                "-y",
                "-hide_banner",
                "-loglevel",
                "info",
                "-nostats",
                "-i",
                in_path,
                "-vf",
                f"scale=-2:{target_height}",
                "-af",
                "loudnorm=I=-14.0:TP=-1.0:LRA=18.0",
                "-c:v",
                "libx264",
                "-preset",
                ffmpeg_preset,
                "-crf",
                video_crf,
                "-c:a",
                "aac",
                "-b:a",
                audio_bitrate,
                out_path,
            ],
            check=True,
        )

        os.remove(in_path)
        cursor.execute(
            "UPDATE videos SET status='transcoded', filename=? WHERE file_id=?",
            (
                out_name,
                file_id,
            ),
        )
        db.commit()

        if upload_enabled:
            upload_queue.put((file_id, out_name))

        transcode_queue.task_done()
