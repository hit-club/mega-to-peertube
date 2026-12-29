import os
import shutil
import subprocess
from queue import Queue

from archive_store import ArchiveStore
from config import Settings
from logger import logger
import subtitles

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


def ffmpeg_command(settings: Settings, in_path, out_path, ass_file=None):
    """ass_file: subtitles to burn in, a file name relative to ffmpeg's working directory"""
    nvenc = settings.video_encoder == "nvenc"
    if ass_file:
        # burning in needs the frames in normal memory: decode on the GPU, filter on
        # the CPU, encode on the GPU again (or all on the CPU with x264)
        decode = ["-hwaccel", "cuda"] if nvenc else []
        scale = f"scale=-2:{settings.target_height},subtitles={ass_file},format=yuv420p"
    elif nvenc:
        decode = ["-hwaccel", "cuda", "-hwaccel_output_format", "cuda"]
        # nv12 = 8-bit 4:2:0, also forces 10-bit sources down to 8-bit
        scale = f"scale_cuda=-2:{settings.target_height}:format=nv12"
    else:
        decode = []
        scale = f"scale=-2:{settings.target_height},format=yuv420p"
    if nvenc:
        encode = [
            # H.264 instead of HEVC so phones can play it
            "-c:v", "h264_nvenc", "-profile:v", "high",
            "-preset", NVENC_PRESETS.get(settings.ffmpeg_preset, "p6"),
            # NVENC CQ is roughly comparable to x264 CRF
            "-rc", "vbr", "-cq", str(settings.video_crf), "-b:v", "0",
        ]
    else:
        encode = [
            "-c:v", "libx264", "-profile:v", "high",
            "-preset", settings.ffmpeg_preset, "-crf", str(settings.video_crf),
        ]
    if nvenc:
        # NVDEC allows 32 surfaces and ffmpeg takes one per thread on top of the stream's own,
        # which fails for streams with many reference frames ("Using more than 32 decode surfaces")
        decode = ["-threads", "8", *decode]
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
            in_path = os.path.abspath(download_path(settings, video))
            out_path = os.path.abspath(transcoded_path(settings, video))
            shutil.rmtree(os.path.dirname(out_path), ignore_errors=True)
            os.makedirs(os.path.dirname(out_path))

            ass = None
            if video.get("subtitles") in ("burn_en", "auto_en"):
                try:
                    ass = subtitles.prepare(settings, video, in_path)
                    found = subtitles.decision(settings, video)
                    if video.get("subtitles") == "auto_en" and found is not None:
                        # keep the decision, so a retry or a later replace doesn't ask again
                        store.update_video(video["id"], {"subtitles": "burn_en" if found["burn"] else "none"})
                except Exception as e:
                    # like a failed transcode: the retry downloads again (possibly elsewhere);
                    # a finished transcript in work/subtitles is reused on this machine
                    logger.error(f"Subtitles failed for {video['mega_filename']}: {e}")
                    shutil.rmtree(os.path.dirname(in_path), ignore_errors=True)
                    store.mark_failed(video["id"], "transcode", f"subtitles: {e}")
                    transcode_queue.task_done()
                    continue
            logger.info(f"Transcoding {in_path} ({settings.video_encoder}"
                        f"{', English subtitles burned in' if ass else ''})")

            result = subprocess.run(
                # run in the subtitle folder, so the subtitles filter gets a plain file
                # name: Windows paths would need escaping inside the filter string
                ffmpeg_command(settings, in_path, out_path, os.path.basename(ass) if ass else None),
                cwd=os.path.dirname(ass) if ass else None,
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
