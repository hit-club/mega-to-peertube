import os
from pathlib import Path

from peertube_client import PeerTubeClient
from sqlite3 import Cursor, Connection
from queue import Queue

from logger import logger
from util import to_relative_posix_path

def upload_worker(
    upload_queue: Queue,
    cursor: Cursor,
    db: Connection,
    peertube_client: PeerTubeClient,
    transcode_dir
):
    while True:
        job = upload_queue.get()
        if job is None:
            upload_queue.task_done()
            break

        file_id, file_name = job
        fpath = to_relative_posix_path(os.path.join(transcode_dir, file_name))
        logger.info(f'Received upload job for file {fpath}')
        name = Path(file_name).stem

        try:
            peertube_client.upload_file(filepath=fpath, name=name, timeout=900)
        except OverflowError as e:
            logger.error(f'Upload skipped for {fpath}: {e}')
            cursor.execute(
                "UPDATE videos SET status='upload_failed' WHERE file_id=?", (file_id,)
            )
            db.commit()
        else:
            os.remove(fpath)
            cursor.execute(
                "UPDATE videos SET status='uploaded' WHERE file_id=?", (file_id,)
            )
            db.commit()

        upload_queue.task_done()
