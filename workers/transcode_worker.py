import os
import subprocess

from sqlite3 import Connection
from queue import Queue

from logger import logger
from util import to_relative_posix_path


def transcode_worker(
    transcode_queue: Queue,
    upload_queue: Queue,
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
    Blocks on the bounded upload_queue when uploading falls behind.
    """
    while True:
        job = transcode_queue.get()  # blocks until item
        if job is None:  # sentinel to shutdown
            transcode_queue.task_done()
            break

        file_id, filename = job
        in_path = to_relative_posix_path(os.path.join(download_dir, filename))
        logger.info(f"Received transcode job for {in_path}")
        base, extension = os.path.splitext(filename)

        # skip and delete non video files
        if not extension or extension.lower() not in [".mp4", ".mkv", ".mov", ".avi"]:
            db.execute(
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

        # Map CPU preset names to NVENC preset names
        _nvenc_preset_map = {
            "ultrafast": "p1",
            "superfast": "p1",
            "veryfast": "p2",
            "faster": "p3",
            "fast": "p4",
            "medium": "p5",
            "slow": "p6",
            "slower": "p6",
            "veryslow": "p7",
        }
        nvenc_preset = _nvenc_preset_map.get(ffmpeg_preset, "p6")

        # NVENC CQ is roughly comparable to x264 CRF
        nvenc_cq = str(video_crf)

        try:
            subprocess.run(
                [
                    "ffmpeg",
                    "-y",
                    "-hide_banner",
                    "-loglevel",
                    "info",
                    "-nostats",
                    "-hwaccel",
                    "cuda",
                    "-hwaccel_output_format",
                    "cuda",
                    "-i",
                    in_path,
                    "-vf",
                    # nv12 = 8-bit 4:2:0, also forces 10-bit sources down to 8-bit
                    f"scale_cuda=-2:{target_height}:format=nv12",
                    "-af",
                    "loudnorm=I=-14.0:TP=-1.0:LRA=18.0",
                    "-c:v",
                    # H.264 instead of HEVC so phones can play it
                    "h264_nvenc",
                    "-profile:v",
                    "high",
                    "-preset",
                    nvenc_preset,
                    "-rc",
                    "vbr",
                    "-cq",
                    nvenc_cq,
                    "-b:v",
                    "0",
                    "-c:a",
                    "aac",
                    "-b:a",
                    audio_bitrate,
                    # loudnorm upsamples to 192kHz internally
                    "-ar",
                    "48000",
                    "-movflags",
                    "+faststart",
                    out_path,
                ],
                check=True,
            )
        except subprocess.CalledProcessError as e:
            # keep the input for inspection; a crashed worker would stall the whole pipeline
            logger.error(f"Transcode failed for {in_path}: {e}")
            if os.path.exists(out_path):
                os.remove(out_path)
            db.execute(
                "UPDATE videos SET status='transcode_failed' WHERE file_id=?", (file_id,)
            )
            db.commit()
            transcode_queue.task_done()
            continue

        os.remove(in_path)
        db.execute(
            "UPDATE videos SET status='transcoded', filename=? WHERE file_id=?",
            (
                out_name,
                file_id,
            ),
        )
        db.commit()

        if upload_enabled:
            upload_queue.put((file_id, out_name))  # blocks while queue is full

        transcode_queue.task_done()
