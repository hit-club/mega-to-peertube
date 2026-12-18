import os
import shutil
from queue import Queue

from archive_store import ArchiveStore
from config import Settings
from logger import logger
from peertube_client import PeerTubeClient
from workers.transcode_worker import transcoded_path


def upload_worker(
    store: ArchiveStore,
    settings: Settings,
    peertube: PeerTubeClient,
    upload_queue: Queue,
):
    """
    Uploads transcoded videos to the PeerTube channel of their folder and stores the
    new PeerTube id in Directus. If the video already has a peertube_id, the file of
    that video is replaced instead.
    """
    while True:
        video = upload_queue.get()
        if video is None:  # sentinel to shut down
            upload_queue.task_done()
            break

        fpath = transcoded_path(settings, video)
        try:
            # read again: the claim may have been taken over, or someone set a
            # peertube_id in Directus in the meantime
            current = store.still_mine(video["id"])
            if not current:
                logger.warning(f"No longer claimed by {settings.worker_name}, not uploading {fpath}")
                continue

            name = os.path.splitext(video["mega_filename"])[0]
            folder = video["folder"]
            if current["peertube_id"]:
                peertube.replace_file(current["peertube_id"], fpath, timeout=900)
                store.update_video(video["id"], {"status": "uploaded", "stage": None, "error": None})
            else:
                created = peertube.upload_file(fpath, folder["peertube_channel_id"], name=name, timeout=900)
                store.mark_uploaded(video["id"], created["id"], created["uuid"],
                                    folder["peertube_channel_id"], folder["peertube_channel"],
                                    mapping="upload")
        except Exception as e:
            # move on; a crashed worker would stall the whole pipeline
            logger.error(f"Upload failed for {fpath}: {e}")
            try:
                store.mark_failed(video["id"], "upload", e)
            except Exception as e2:
                logger.error(f"Could not mark {video['id']} as failed: {e2}")
        finally:
            shutil.rmtree(os.path.dirname(fpath), ignore_errors=True)
            upload_queue.task_done()
