import os
from pathlib import PureWindowsPath
from dotenv import load_dotenv

from mega_wrapper import Mega
from sqlite3 import Connection
from queue import Queue
from logger import logger

# derive DOWNLOAD_DIR from environment
load_dotenv(override=True)
WORK_DIR = os.getenv("WORK_DIR", "./work")
DOWNLOAD_DIR = './' + PureWindowsPath(os.path.normpath(os.path.join(WORK_DIR, "downloads"))).as_posix()

def download_worker(
    download_queue: Queue,
    transcode_queue: Queue,
    transcode_enabled: bool,
    db: Connection, 
    mega: Mega, 
):
    """
    Worker that downloads files from Mega into DOWNLOAD_DIR.
    Blocks on the bounded transcode_queue when transcoding falls behind.
    """
    while True:
        job = download_queue.get()
        if job is None:                      # sentinel to shutdown
            download_queue.task_done()
            break

        file_id, filename, filepath = job
        logger.info(f'Received download job for {filename}')
        # download to local directory
        mega.download(filepath, DOWNLOAD_DIR)
        db.execute(
            "UPDATE videos SET status='downloaded' WHERE file_id=?", (file_id,)
        )
        db.commit()
        if transcode_enabled:
            transcode_queue.put((file_id, filename))  # blocks while queue is full
        download_queue.task_done()
