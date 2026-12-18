import argparse
import os
import queue
import sys
import threading

from archive_store import ArchiveStore
from config import load_settings
from directus_client import DirectusClient
from logger import logger


def make_store(settings):
    return ArchiveStore(DirectusClient(settings.directus_url, settings.directus_token),
                        settings.worker_name, settings.claim_timeout_hours)


def make_mega(settings):
    from mega_wrapper import Mega
    mega = Mega()
    mega.login(settings.mega_email, settings.mega_password)
    return mega


def make_peertube(settings):
    from peertube_client import PeerTubeClient
    return PeerTubeClient(settings.peertube_url, settings.peertube_user, settings.peertube_pass)


def sync(store, mega, folders):
    for folder in folders:
        entries = mega.list_folder(folder["mega_path"])
        s = store.sync_folder(folder, entries)
        logger.info(f"Synced {folder['name']}: {len(entries)} entries on MEGA, {s['added']} added, "
                    f"{s['updated']} updated, {s['moved_here']} moved here, {s['missing']} missing")


def stop_stage(q, workers):
    # one sentinel per worker, then wait until the stage is fully drained
    for _ in workers:
        q.put(None)
    for t in workers:
        t.join()


def cmd_run(args):
    from workers.download_worker import ClaimBudget, download_worker
    from workers.transcode_worker import download_path, transcode_worker, transcoded_path
    from workers.upload_worker import upload_worker

    settings = load_settings()
    store = make_store(settings)
    folders = store.folders(args.folder)
    if not folders:
        logger.info("No enabled folders in Directus (archive_folders), nothing to do")
        return
    mega = make_mega(settings)
    peertube = make_peertube(settings)
    os.makedirs(settings.download_dir, exist_ok=True)
    os.makedirs(settings.transcode_dir, exist_ok=True)

    sync(store, mega, folders)
    if args.sync_only:
        return
    folder_ids = [f["id"] for f in folders]
    logger.info(f"Running as {settings.worker_name!r} for: {', '.join(f['name'] for f in folders)}")

    # videos this machine was working on when it stopped: continue where possible
    redownload = queue.Queue()
    to_transcode, to_upload = [], []
    for v in store.my_unfinished(folder_ids):
        if v["stage"] == "upload" and os.path.isfile(transcoded_path(settings, v)):
            to_upload.append(v)
            store.heartbeat(v["id"], "upload")
        elif v["stage"] in ("transcode", "upload") and os.path.isfile(download_path(settings, v)):
            to_transcode.append(v)
            store.heartbeat(v["id"], "transcode")
        else:
            redownload.put(v)
            store.heartbeat(v["id"], "download")
    logger.info(f"Unfinished from last run: {redownload.qsize()} to download, "
                f"{len(to_transcode)} to transcode, {len(to_upload)} to upload")

    # bounded queues give back pressure: a stage blocks on put() while the next one is busy
    transcode_queue = queue.Queue(maxsize=settings.transcode_queue_size)
    upload_queue = queue.Queue(maxsize=settings.upload_queue_size)
    budget = ClaimBudget(args.limit)

    def start(n, target, *a):
        threads = [threading.Thread(target=target, args=a, daemon=True) for _ in range(n)]
        for t in threads:
            t.start()
        return threads

    uploaders = start(settings.upload_workers, upload_worker, store, settings, peertube, upload_queue)
    transcoders = start(settings.transcode_workers, transcode_worker, store, settings,
                        transcode_queue, upload_queue)
    # bounded queues block until there is room, so this only works with running workers
    for v in to_upload:
        upload_queue.put(v)
    for v in to_transcode:
        transcode_queue.put(v)
    downloaders = start(settings.download_workers, download_worker, store, mega, settings.download_dir,
                        folder_ids, redownload, transcode_queue, budget)

    # downloaders end when nothing is left to claim; then shut down stage by stage
    for t in downloaders:
        t.join()
    stop_stage(transcode_queue, transcoders)
    stop_stage(upload_queue, uploaders)
    logger.info("All tasks completed.")


def cmd_status(args):
    settings = load_settings()
    store = make_store(settings)
    names = {f["id"]: f["name"] for f in store.folders(only_enabled=False)}
    rows = store.dx.aggregate_count("archive_videos", ["folder", "status"])
    by_folder = {}
    for r in rows:
        by_folder.setdefault(names.get(r["folder"], r["folder"]), {})[r["status"]] = int(r["count"])
    for folder, counts in sorted(by_folder.items(), key=lambda x: str(x[0])):
        total = sum(counts.values())
        detail = ", ".join(f"{k} {v}" for k, v in sorted(counts.items()))
        print(f"{folder}: {total} videos ({detail})")
    if not by_folder:
        print("No videos in Directus yet")


def cmd_import_sqlite(args):
    from import_sqlite import import_sqlite
    settings = load_settings()
    import_sqlite(make_store(settings), args.db, args.folder, dry_run=args.dry_run)


def cmd_reconcile(args):
    from reconcile import reconcile
    settings = load_settings()
    reconcile(make_store(settings), make_peertube(settings), settings,
              dry_run=args.dry_run, refresh=args.refresh)


def main():
    parser = argparse.ArgumentParser(description="Migrate videos from MEGA folders to PeerTube channels")
    sub = parser.add_subparsers(dest="command")

    p = sub.add_parser("run", help="sync the MEGA folders, then download, transcode and upload")
    p.add_argument("--folder", action="append",
                   help="only this folder (name from archive_folders), can be repeated; default: all enabled")
    p.add_argument("--limit", type=int, help="claim at most this many new videos")
    p.add_argument("--sync-only", action="store_true", help="only update archive_videos from MEGA")
    p.set_defaults(func=cmd_run)

    p = sub.add_parser("status", help="count videos per folder and status")
    p.set_defaults(func=cmd_status)

    p = sub.add_parser("import-sqlite", help="one-off: copy a local state.db of the old version into Directus")
    p.add_argument("db", help="path to the state.db")
    p.add_argument("--folder", required=True, help="archive_folders name the state.db belongs to")
    p.add_argument("--dry-run", action="store_true", help="only show what would be imported")
    p.set_defaults(func=cmd_import_sqlite)

    p = sub.add_parser("reconcile", help="match PeerTube videos to their MEGA originals")
    p.add_argument("--dry-run", action="store_true", help="only write the report, change nothing in Directus")
    p.add_argument("--refresh", action="store_true", help="ignore the cached PeerTube source filenames")
    p.set_defaults(func=cmd_reconcile)

    args = parser.parse_args()
    if not args.command:
        parser.print_help()
        sys.exit(1)
    try:
        args.func(args)
    except KeyboardInterrupt:
        logger.warning("Interrupted. Videos claimed by this machine continue on its next run "
                       "(or can be taken over by others once the claim is stale).")
        sys.exit(130)


if __name__ == "__main__":
    main()
