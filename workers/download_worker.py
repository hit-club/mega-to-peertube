import os
import queue
import time
from pathlib import PureWindowsPath
from dotenv import load_dotenv

from mega_wrapper import Mega
from sqlite3 import Cursor, Connection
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
    cursor: Cursor, 
    db: Connection, 
    mega: Mega, 
):
    """
    Worker that downloads files from Mega into DOWNLOAD_DIR.
    """
    while True:
        # stall if more than one file already in download_dir
        while len(os.listdir(DOWNLOAD_DIR)) > 1:
            logger.debug('Download worker stalling')
            time.sleep(1)

        job = download_queue.get()
        if job is None:                      # sentinel to shutdown
            transcode_queue.put(None) # for transcode worker sentinel
            download_queue.task_done()
            break

        file_id, filename, filepath = job
        logger.info(f'Received download job for {filename}')
        # download to local directory
        mega.download(filepath, DOWNLOAD_DIR)
        cursor.execute(
            "UPDATE videos SET status='downloaded' WHERE file_id=?", (file_id,)
        )
        db.commit()
        if transcode_enabled:
            transcode_queue.put((file_id, filename))
        download_queue.task_done()