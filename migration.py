import os
import threading
import queue
import sqlite3
from pathlib import PureWindowsPath
from dotenv import load_dotenv

from mega_wrapper import Mega
from peertube_client import PeerTubeClient
from workers.download_worker import download_worker
from workers.transcode_worker import transcode_worker
from workers.upload_worker import upload_worker
from util import to_relative_posix_path
from logger import logger


# Globals set in init()
db = None
c = None
mega = None
pt = None

# Configuration variables
DOWNLOAD_ENABLED = False
TRANSCODING_ENABLED = False
UPLOAD_ENABLED = False
DOWNLOAD_WORKERS = 1
TRANSCODE_WORKERS = 1
UPLOAD_WORKERS = 1
DOWNLOAD_DIR = ''
TRANSCODE_DIR = ''

# Queues
download_queue = queue.Queue()
transcode_queue = None
upload_queue = None


def init_env_and_clients():
    global DOWNLOAD_ENABLED, TRANSCODING_ENABLED, UPLOAD_ENABLED
    global DOWNLOAD_WORKERS, TRANSCODE_WORKERS, UPLOAD_WORKERS
    global DOWNLOAD_DIR, TRANSCODE_DIR
    global mega, pt

    load_dotenv(override=True)
    DOWNLOAD_ENABLED    = os.getenv("DOWNLOAD_ENABLED", "true").lower() == "true"
    TRANSCODING_ENABLED = os.getenv("TRANSCODING_ENABLED", "true").lower() == "true"
    UPLOAD_ENABLED      = os.getenv("UPLOAD_ENABLED", "true").lower() == "true"

    DOWNLOAD_WORKERS    = int(os.getenv("DOWNLOAD_WORKERS", "2"))
    TRANSCODE_WORKERS   = int(os.getenv("TRANSCODE_WORKERS", "2"))
    UPLOAD_WORKERS      = int(os.getenv("UPLOAD_WORKERS", "2"))

    work_dir = os.getenv("WORK_DIR", "./work")
    DOWNLOAD_DIR  = to_relative_posix_path(os.path.join(work_dir, "downloads"))
    TRANSCODE_DIR = to_relative_posix_path(os.path.join(work_dir, "transcoded"))
    os.makedirs(DOWNLOAD_DIR, exist_ok=True)
    os.makedirs(TRANSCODE_DIR, exist_ok=True)

    mega = Mega()
    mega.login(os.getenv("MEGA_EMAIL"), os.getenv("MEGA_PASSWORD"))
    pt = PeerTubeClient()
    return mega, pt


def init_db():
    global db, c
    db_path = os.getenv("DB_PATH", os.path.join(os.getenv("WORK_DIR", "./work"), "state.db"))
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    db = sqlite3.connect(db_path, check_same_thread=False)
    c = db.cursor()
    c.execute("""
        CREATE TABLE IF NOT EXISTS videos (
            file_id TEXT PRIMARY KEY,
            filename TEXT,
            filepath TEXT,
            status TEXT
        )
    """)
    db.commit()


def seed_db_from_mega(mega: Mega):
    path = os.getenv("MEGA_FOLDER_PATH")
    nodes = mega.get_nodes(path)
    for n in nodes.values():
        if n['t'] == 0:
            c.execute(
                "INSERT OR IGNORE INTO videos VALUES (?, ?, ?, ?)",
                (n['h'], n['name'], n['path'], 'pending')
            )
    db.commit()


def init_queues():
    global download_queue, transcode_queue, upload_queue

    # initialize queues with their parallelism limits
    download_queue  = queue.Queue()
    transcode_queue = queue.Queue()
    upload_queue    = queue.Queue()

    # seed download_queue with all videos still pending
    for file_id, filename, filepath, status in c.execute(
        "SELECT file_id, filename, filepath, status FROM videos"
    ):
        if status == 'pending':
            download_queue.put((file_id, filename, filepath))
    download_queue.put(None) # for sentinel in download worker to exit after everything is done
    logger.info(f'Download queue size: {download_queue.qsize()}')
    # if you’re doing transcoding, seed transcode_queue with already-downloaded items
    if TRANSCODING_ENABLED:
        for file_id, filename, status in c.execute(
            "SELECT file_id, filename, status FROM videos WHERE status = 'downloaded'"
        ):
            transcode_queue.put((file_id, filename))
    logger.info(f'Transcode queue size: {transcode_queue.qsize()}')
    # if you’re doing uploads, seed upload_queue with already-transcoded items
    if UPLOAD_ENABLED:
        for file_id, filename, status in c.execute(
            "SELECT file_id, filename, status FROM videos WHERE status = 'transcoded'"
        ):
            upload_queue.put((file_id, filename))
    logger.info(f'Upload queue size: {upload_queue.qsize()}')


def start_workers(mega, pt):
    threads = []

    if DOWNLOAD_ENABLED:
        for _ in range(DOWNLOAD_WORKERS):
            t = threading.Thread(
                target=download_worker,
                args=(download_queue, transcode_queue, 
                      TRANSCODING_ENABLED, c, db, mega),
                daemon=True
            )
            t.start()
            threads.append(t)

    if TRANSCODING_ENABLED:
        for _ in range(TRANSCODE_WORKERS):
            t = threading.Thread(
                target=transcode_worker,
                args=(
                    transcode_queue,
                    upload_queue,
                    c,
                    db,
                    DOWNLOAD_DIR,
                    TRANSCODE_DIR,
                    int(os.getenv("TARGET_HEIGHT")),
                    os.getenv("FFMPEG_PRESET"),
                    os.getenv("VIDEO_CRF"),
                    os.getenv("AUDIO_BITRATE"),
                    UPLOAD_ENABLED
                ),
                daemon=True
            )
            t.start()
            threads.append(t)

    if UPLOAD_ENABLED:
        for _ in range(UPLOAD_WORKERS):
            t = threading.Thread(
                target=upload_worker,
                args=(upload_queue, c, db, pt, TRANSCODE_DIR),
                daemon=True
            )
            t.start()
            threads.append(t)

    return threads


def main():
    mega_client, peertube_client = init_env_and_clients()
    init_db()
    seed_db_from_mega(mega_client)
    init_queues()

    threads = start_workers(mega_client, peertube_client)

    # join on download only; transcode/upload can keep chaining
    for t in threads:
        t.join()
    logger.info("All tasks completed.")


if __name__ == '__main__':
    main()
