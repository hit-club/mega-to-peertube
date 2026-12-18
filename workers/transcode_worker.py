import os
import shutil
import subprocess
from queue import Queue

from archive_store import ArchiveStore
from config import Settings
from logger import logger

# x264 preset names, mapped to the NVENC presets p1 (fastest) ... p7 (best)
NVENC_PRESETS = {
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


def download_path(settings: Settings, video):
    return os.path.join(settings.download_dir, str(video["id"]), video["mega_filename"])


def transcoded_path(settings: Settings, video):
    base = os.path.splitext(video["mega_filename"])[0]
    return os.path.join(settings.transcode_dir, str(video["id"]), f"{base}.mp4")


def ffmpeg_command(settings: Settings, in_path, out_path):
    if settings.video_encoder == "nvenc":
        decode = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        # nv12 = 8-bit 4:2:0, also forces 10-bit sources down to 8-bit
        scale = f"scale_cuda=-2:{settings.target_height}:format=nv12"
        encode = [
            # H.264 instead of HEVC so phones can play it
            "-c:v", "h264_nvenc", "-profile:v", "high",
            "-preset", NVENC_PRESETS.get(settings.ffmpeg_preset, "p6"),
            # NVENC CQ is roughly comparable to x264 CRF
            "-rc", "vbr", "-cq", str(settings.video_crf), "-b:v", "0",
        ]
    else:
        decode = []
        scale = f"scale=-2:{settings.target_height},format=yuv420p"
        encode = [
            "-c:v", "libx264", "-profile:v", "high",
            "-preset", settings.ffmpeg_preset, "-crf", str(settings.video_crf),
        ]
    return [
        "ffmpeg", "-y", "-hide_banner", "-loglevel", "info", "-nostats",
        *decode,
        "-i", in_path,
        "-vf", scale,
        "-af", "loudnorm=I=-14.0:TP=-1.0:LRA=18.0",
        *encode,
        "-c:a", "aac", "-b:a", settings.audio_bitrate,
        # loudnorm upsamples to 192kHz internally
        "-ar", "48000",
        "-movflags", "+faststart",
        out_path,
    ]


def transcode_worker(
    store: ArchiveStore,
    settings: Settings,
    transcode_queue: Queue,
    upload_queue: Queue,
):
    """
    Transcodes downloaded videos to H.264 MP4 at TARGET_HEIGHT with normalized audio.
    Blocks on the bounded upload_queue when uploading falls behind.
    """
    while True:
        video = transcode_queue.get()
        if video is None:  # sentinel to shut down
            transcode_queue.task_done()
            break

        try:
            in_path = download_path(settings, video)
            out_path = transcoded_path(settings, video)
            shutil.rmtree(os.path.dirname(out_path), ignore_errors=True)
            os.makedirs(os.path.dirname(out_path))
            logger.info(f"Transcoding {in_path} ({settings.video_encoder})")

            result = subprocess.run(
                ffmpeg_command(settings, in_path, out_path),
                stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                text=True, encoding="utf-8", errors="replace",
            )
            # the input isn't needed anymore either way: a retry downloads it again,
            # possibly on another machine
            shutil.rmtree(os.path.dirname(in_path), ignore_errors=True)

            if result.returncode != 0:
                tail = "\n".join(result.stderr.strip().splitlines()[-20:])
                logger.error(f"Transcode failed for {video['mega_filename']}:\n{tail}")
                store.mark_failed(video["id"], "transcode", f"ffmpeg exit code {result.returncode}\n{tail}")
                shutil.rmtree(os.path.dirname(out_path), ignore_errors=True)
            else:
                store.heartbeat(video["id"], "upload")
                upload_queue.put(video)  # blocks while queue is full
        except Exception as e:
            # e.g. Directus unreachable; a crashed worker would stall the whole pipeline
            logger.error(f"Transcode step failed for {video['mega_filename']}: {e}")
            try:
                store.mark_failed(video["id"], "transcode", e)
            except Exception as e2:
                logger.error(f"Could not mark {video['id']} as failed: {e2}")
        transcode_queue.task_done()
