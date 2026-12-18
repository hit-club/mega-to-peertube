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
TRANSCODE_QUEUE_SIZE = 1
UPLOAD_QUEUE_SIZE = 1

# Queues
download_queue = queue.Queue()
transcode_queue = None
upload_queue = None


def init_env_and_clients():
    global DOWNLOAD_ENABLED, TRANSCODING_ENABLED, UPLOAD_ENABLED
    global DOWNLOAD_WORKERS, TRANSCODE_WORKERS, UPLOAD_WORKERS
    global DOWNLOAD_DIR, TRANSCODE_DIR
    global TRANSCODE_QUEUE_SIZE, UPLOAD_QUEUE_SIZE
    global mega, pt

    load_dotenv(override=True)
    DOWNLOAD_ENABLED    = os.getenv("DOWNLOAD_ENABLED", "true").lower() == "true"
    TRANSCODING_ENABLED = os.getenv("TRANSCODING_ENABLED", "true").lower() == "true"
    UPLOAD_ENABLED      = os.getenv("UPLOAD_ENABLED", "true").lower() == "true"

    DOWNLOAD_WORKERS    = int(os.getenv("DOWNLOAD_WORKERS", "2"))
    TRANSCODE_WORKERS   = int(os.getenv("TRANSCODE_WORKERS", "2"))
    UPLOAD_WORKERS      = int(os.getenv("UPLOAD_WORKERS", "2"))

    # max finished jobs waiting for the next stage before the previous stage blocks
    TRANSCODE_QUEUE_SIZE = int(os.getenv("TRANSCODE_QUEUE_SIZE", "1"))
    UPLOAD_QUEUE_SIZE    = int(os.getenv("UPLOAD_QUEUE_SIZE", "1"))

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
    global db
    db_path = os.getenv("DB_PATH", os.path.join(os.getenv("WORK_DIR", "./work"), "state.db"))
    os.makedirs(os.path.dirname(db_path), exist_ok=True)
    db = sqlite3.connect(db_path, check_same_thread=False)
    db.execute("""
        CREATE TABLE IF NOT EXISTS videos (
            file_id TEXT PRIMARY KEY,
            filename TEXT,
            filepath TEXT,
            status TEXT
        )
    """)
    # PeerTube video whose file gets replaced on upload (instead of creating a new video)
    columns = [row[1] for row in db.execute("PRAGMA table_info(videos)")]
    if 'peertube_id' not in columns:
        db.execute("ALTER TABLE videos ADD COLUMN peertube_id INTEGER")
    db.commit()


def seed_db_from_mega(mega: Mega):
    path = os.getenv("MEGA_FOLDER_PATH")
    nodes = mega.get_nodes(path)
    for n in nodes.values():
        if n['t'] == 0:
            db.execute(
                "INSERT OR IGNORE INTO videos (file_id, filename, filepath, status) VALUES (?, ?, ?, ?)",
                (n['h'], n['name'], n['path'], 'pending')
            )
    db.commit()


def init_queues():
    global download_queue, transcode_queue, upload_queue

    # bounded queues give back pressure: a stage blocks on put() while the next one is busy
    download_queue  = queue.Queue()
    transcode_queue = queue.Queue(maxsize=TRANSCODE_QUEUE_SIZE)
    upload_queue    = queue.Queue(maxsize=UPLOAD_QUEUE_SIZE)

    # seed download_queue with all videos still pending
    for file_id, filename, filepath in db.execute(
        "SELECT file_id, filename, filepath FROM videos WHERE status = 'pending'"
    ).fetchall():
        download_queue.put((file_id, filename, filepath))
    logger.info(f'Download queue size: {download_queue.qsize()}')


def load_unfinished_jobs():
    """
    Read items left over from a previous run. Has to happen before the workers
    start so jobs that change status in the meantime aren't queued twice.
    """
    to_upload = db.execute(
        "SELECT file_id, filename FROM videos WHERE status = 'transcoded'"
    ).fetchall() if UPLOAD_ENABLED else []
    to_transcode = db.execute(
        "SELECT file_id, filename FROM videos WHERE status = 'downloaded'"
    ).fetchall() if TRANSCODING_ENABLED else []
    logger.info(f'Unfinished jobs: {len(to_transcode)} to transcode, {len(to_upload)} to upload')
    return to_transcode, to_upload


def start_workers(mega, pt):
    threads = {'download': [], 'transcode': [], 'upload': []}

    if DOWNLOAD_ENABLED:
        for _ in range(DOWNLOAD_WORKERS):
            t = threading.Thread(
                target=download_worker,
                args=(download_queue, transcode_queue, 
                      TRANSCODING_ENABLED, db, mega),
                daemon=True
            )
            t.start()
            threads['download'].append(t)

    if TRANSCODING_ENABLED:
        for _ in range(TRANSCODE_WORKERS):
            t = threading.Thread(
                target=transcode_worker,
                args=(
                    transcode_queue,
                    upload_queue,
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
            threads['transcode'].append(t)

    if UPLOAD_ENABLED:
        for _ in range(UPLOAD_WORKERS):
            t = threading.Thread(
                target=upload_worker,
                args=(upload_queue, db, pt, TRANSCODE_DIR),
                daemon=True
            )
            t.start()
            threads['upload'].append(t)

    return threads


def stop_stage(q, workers):
    # one sentinel per worker, then wait until the stage is fully drained
    for _ in workers:
        q.put(None)
    for t in workers:
        t.join()


def main():
    mega_client, peertube_client = init_env_and_clients()
    init_db()
    seed_db_from_mega(mega_client)
    init_queues()
    to_transcode, to_upload = load_unfinished_jobs()

    threads = start_workers(mega_client, peertube_client)
    # bounded queues block until there is room, so this only works with running workers
    for job in to_upload:
        upload_queue.put(job)
    for job in to_transcode:
        transcode_queue.put(job)

    # shut down stage by stage so downstream workers only stop once upstream is done
    stop_stage(download_queue, threads['download'])
    stop_stage(transcode_queue, threads['transcode'])
    stop_stage(upload_queue, threads['upload'])
    logger.info("All tasks completed.")


if __name__ == '__main__':
    main()
