import os
from pathlib import Path

from peertube_client import PeerTubeClient
from sqlite3 import Connection
from queue import Queue

from logger import logger
from util import to_relative_posix_path

def upload_worker(
    upload_queue: Queue,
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

        # set when an already published video should get a new file instead of a new upload
        (peertube_id,) = db.execute(
            "SELECT peertube_id FROM videos WHERE file_id=?", (file_id,)
        ).fetchone()

        try:
            if peertube_id:
                peertube_client.replace_file(peertube_id, fpath, timeout=900)
            else:
                peertube_client.upload_file(filepath=fpath, name=name, timeout=900)
        except Exception as e:
            # keep the file and move on; a crashed worker would stall the whole pipeline
            logger.error(f'Upload failed for {fpath}: {e}')
            db.execute(
                "UPDATE videos SET status='upload_failed' WHERE file_id=?", (file_id,)
            )
            db.commit()
        else:
            os.remove(fpath)
            db.execute(
                "UPDATE videos SET status='uploaded' WHERE file_id=?", (file_id,)
            )
            db.commit()

        upload_queue.task_done()
