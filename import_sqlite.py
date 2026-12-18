"""
One-off import of a state.db of the old, local-only version into archive_videos.
"""
import os
import sqlite3
from collections import Counter

from archive_store import ArchiveStore
from logger import logger

# old status -> (status, stage)
STATUS_MAP = {
    "uploaded": ("uploaded", None),
    "skipped": ("skipped", None),
    "transcode_failed": ("failed", "transcode"),
    "upload_failed": ("failed", "upload"),
    # downloaded/transcoded files only exist on the machine that had them
    "pending": ("pending", None),
    "downloaded": ("pending", None),
    "transcoded": ("pending", None),
}


def import_sqlite(store: ArchiveStore, db_path, folder_name, dry_run=False):
    if not os.path.isfile(db_path):
        raise FileNotFoundError(db_path)
    (folder,) = store.folders([folder_name])
    db = sqlite3.connect(db_path)
    columns = [r[1] for r in db.execute("PRAGMA table_info(videos)")]
    has_pt = "peertube_id" in columns
    rows = db.execute(
        f"SELECT file_id, filepath, status, {'peertube_id' if has_pt else 'NULL'} FROM videos"
    ).fetchall()

    existing = {v["mega_handle"]: v for v in store.videos(
        fields=["id", "mega_handle", "folder", "peertube_id"])}
    prefix = folder["mega_path"].rstrip("/") + "/"

    to_create, to_update, stats = [], [], Counter()
    for handle, filepath, status, peertube_id in rows:
        if not filepath.startswith(prefix):
            logger.warning(f"{filepath} is not in {folder['mega_path']}, imported anyway")
        new_status, stage = STATUS_MAP.get(status, ("pending", None))
        stats[f"{status} -> {new_status}"] += 1
        if handle in existing:
            v = existing[handle]
            if peertube_id and not v["peertube_id"]:
                to_update.append((v["id"], {"peertube_id": peertube_id, "mapping": "imported"}))
            stats["already in Directus"] += 1
            continue
        row = {
            "folder": folder["id"],
            "mega_handle": handle,
            "mega_path": filepath,
            # the old version overwrote filename with the transcoded name, the path has the original
            "mega_filename": filepath.rsplit("/", 1)[-1],
            "status": new_status,
            "stage": stage,
        }
        if new_status == "failed":
            row["error"] = f"imported from state.db with status {status}"
        if peertube_id:
            row["peertube_id"] = peertube_id
            row["mapping"] = "imported"
            stats["with peertube_id"] += 1
        to_create.append(row)

    for k, v in sorted(stats.items()):
        logger.info(f"  {k}: {v}")
    logger.info(f"{db_path} -> {folder['name']}: {len(to_create)} to create, {len(to_update)} to update"
                + (" (dry run, nothing written)" if dry_run else ""))
    if dry_run:
        return
    store.create_videos(to_create)
    for video_id, data in to_update:
        store.update_video(video_id, data)
    logger.info("Import done")
