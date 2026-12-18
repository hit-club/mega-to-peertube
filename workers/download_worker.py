import os
import queue
import shutil
import threading

from archive_store import ArchiveStore, is_video_file
from logger import logger
from mega_wrapper import Mega


class ClaimBudget:
    """How many more videos this run may claim (--limit); None means no limit."""

    def __init__(self, limit=None):
        self.left = limit
        self._lock = threading.Lock()

    def take(self):
        with self._lock:
            if self.left is None:
                return True
            if self.left <= 0:
                return False
            self.left -= 1
            return True


def download_worker(
    store: ArchiveStore,
    mega: Mega,
    download_dir: str,
    folder_ids: list,
    redownload: queue.Queue,
    transcode_queue: queue.Queue,
    budget: ClaimBudget,
):
    """
    Claims videos in Directus and downloads them from MEGA into download_dir/<id>/.
    First works off videos of an interrupted run that have to be downloaded again.
    Ends when nothing is left to claim. Blocks on the bounded transcode_queue when
    transcoding falls behind.
    """
    while True:
        try:
            video = redownload.get_nowait()
        except queue.Empty:
            video = store.claim_next(folder_ids) if budget.take() else None
        if video is None:
            break

        name = video["mega_filename"]
        if not is_video_file(name):
            logger.info(f"Skipping non video file {name}")
            store.mark_skipped(video["id"], "not a video file")
            continue

        target = os.path.join(download_dir, str(video["id"]))
        shutil.rmtree(target, ignore_errors=True)  # leftovers of an interrupted download
        os.makedirs(target)
        logger.info(f"Downloading {video['mega_path']}")
        try:
            mega.download(video["mega_path"], target)
        except Exception as e:
            logger.error(f"Download failed for {video['mega_path']}: {e}")
            store.mark_failed(video["id"], "download", e)
            shutil.rmtree(target, ignore_errors=True)
            continue

        store.heartbeat(video["id"], "transcode")
        transcode_queue.put(video)  # blocks while queue is full
