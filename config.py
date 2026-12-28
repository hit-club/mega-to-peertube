import os
import socket
from dataclasses import dataclass

from dotenv import load_dotenv

load_dotenv(override=True)


def _bool(name, default):
    return os.getenv(name, str(default)).strip().lower() == "true"


def _required(name):
    value = os.getenv(name, "").strip()
    if not value:
        raise RuntimeError(f"{name} is not set, see .env.example")
    return value


@dataclass(frozen=True)
class Settings:
    # access
    mega_email: str
    mega_password: str
    peertube_url: str
    peertube_user: str
    peertube_pass: str
    directus_url: str
    directus_token: str

    # this machine
    worker_name: str
    work_dir: str
    claim_timeout_hours: float

    # transcoding
    video_encoder: str
    target_height: int
    video_crf: str
    ffmpeg_preset: str
    audio_bitrate: str

    # subtitles (only for videos with archive_videos.subtitles = burn_en)
    whisper_model: str
    whisper_device: str
    whisper_compute_type: str
    claude_cli: str

    # pipeline
    download_workers: int
    transcode_workers: int
    upload_workers: int
    transcode_queue_size: int
    upload_queue_size: int

    @property
    def download_dir(self):
        return os.path.join(self.work_dir, "downloads")

    @property
    def transcode_dir(self):
        return os.path.join(self.work_dir, "transcoded")

    @property
    def reports_dir(self):
        return os.path.join(self.work_dir, "reports")


def load_settings() -> Settings:
    encoder = os.getenv("VIDEO_ENCODER", "nvenc").strip().lower()
    if encoder not in ("nvenc", "x264"):
        raise RuntimeError(f"VIDEO_ENCODER must be nvenc or x264, not {encoder!r}")
    return Settings(
        mega_email=_required("MEGA_EMAIL"),
        mega_password=_required("MEGA_PASSWORD"),
        peertube_url=_required("PEERTUBE_URL").rstrip("/"),
        peertube_user=_required("PEERTUBE_USER"),
        peertube_pass=_required("PEERTUBE_PASS"),
        directus_url=_required("DIRECTUS_URL").rstrip("/"),
        directus_token=_required("DIRECTUS_TOKEN"),
        worker_name=os.getenv("WORKER_NAME", "").strip() or socket.gethostname(),
        work_dir=os.getenv("WORK_DIR", "./work"),
        claim_timeout_hours=float(os.getenv("CLAIM_TIMEOUT_HOURS", "12")),
        video_encoder=encoder,
        target_height=int(os.getenv("TARGET_HEIGHT", "720")),
        video_crf=os.getenv("VIDEO_CRF", "28"),
        ffmpeg_preset=os.getenv("FFMPEG_PRESET", "veryfast"),
        audio_bitrate=os.getenv("AUDIO_BITRATE", "256k"),
        whisper_model=os.getenv("WHISPER_MODEL", "large-v3"),
        whisper_device=os.getenv("WHISPER_DEVICE", "cuda"),
        whisper_compute_type=os.getenv("WHISPER_COMPUTE_TYPE", "float16"),
        claude_cli=os.getenv("CLAUDE_CLI", "claude"),
        download_workers=int(os.getenv("DOWNLOAD_WORKERS", "1")),
        transcode_workers=int(os.getenv("TRANSCODE_WORKERS", "1")),
        upload_workers=int(os.getenv("UPLOAD_WORKERS", "1")),
        transcode_queue_size=int(os.getenv("TRANSCODE_QUEUE_SIZE", "1")),
        upload_queue_size=int(os.getenv("UPLOAD_QUEUE_SIZE", "1")),
    )
