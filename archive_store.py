import os
import threading
from datetime import datetime, timedelta, timezone

from directus_client import DirectusClient
from logger import logger

FOLDERS = "archive_folders"
VIDEOS = "archive_videos"

VIDEO_EXTENSIONS = {".mp4", ".mkv", ".mov", ".avi"}

# what a pipeline job needs to know about a video
JOB_FIELDS = [
    "id", "mega_handle", "mega_path", "mega_filename", "status", "stage",
    "claimed_by", "claimed_at", "peertube_id", "subtitles",
    "folder.id", "folder.name", "folder.peertube_channel_id", "folder.peertube_channel",
]


def now_iso(delta=timedelta()):
    return (datetime.now(timezone.utc) + delta).strftime("%Y-%m-%dT%H:%M:%S.%f")[:-3] + "Z"


def is_video_file(filename):
    return os.path.splitext(filename)[1].lower() in VIDEO_EXTENSIONS


class ArchiveStore:
    """
    The shared migration state in Directus: archive_folders (MEGA folder -> PeerTube
    channel) and archive_videos (one row per MEGA file).
    """

    def __init__(self, directus: DirectusClient, worker_name, claim_timeout_hours=12):
        self.dx = directus
        self.worker_name = worker_name
        self.claim_timeout = timedelta(hours=claim_timeout_hours)
        # only one thread of this process claims at a time, so claimed_by (which is the
        # same for all threads of a machine) is enough to tell whether a claim was won
        self._claim_lock = threading.Lock()

    # ---------- folders

    def folders(self, names=None, only_enabled=True):
        folders = self.dx.items(FOLDERS, sort=["id"])
        if names:
            wanted = {n.casefold() for n in names}
            unknown = wanted - {f["name"].casefold() for f in folders}
            if unknown:
                raise RuntimeError(f"Unknown folder(s): {', '.join(sorted(unknown))}. "
                                   f"Known: {', '.join(f['name'] for f in folders)}")
            folders = [f for f in folders if f["name"].casefold() in wanted]
        elif only_enabled:
            folders = [f for f in folders if f["enabled"]]
        return folders

    # ---------- videos

    def videos(self, filter=None, fields=None):
        return self.dx.items(VIDEOS, filter=filter, fields=fields)

    def create_videos(self, rows):
        return self.dx.create(VIDEOS, rows)

    def update_video(self, video_id, data):
        return self.dx.update(VIDEOS, video_id, data)

    def sync_folder(self, folder, entries):
        """
        Bring archive_videos in line with a MEGA folder listing: new files are added
        (non-video files right away as skipped), renamed/moved files updated, files
        that are gone marked missing. Returns a summary dict.
        """
        files = [e for e in entries if not e["is_folder"]]
        existing = {v["mega_handle"]: v for v in self.videos(
            {"folder": {"_eq": folder["id"]}},
            ["id", "mega_handle", "mega_path", "mega_filename", "mega_size", "status", "peertube_id"],
        )}
        summary = {"added": 0, "updated": 0, "missing": 0, "moved_here": 0}

        new = [f for f in files if f["handle"] not in existing]
        # a file moved from another folder keeps its handle, so it is already known
        elsewhere = {}
        handles = [f["handle"] for f in new]
        for i in range(0, len(handles), 100):
            for v in self.videos({"mega_handle": {"_in": handles[i:i + 100]}},
                                 ["id", "mega_handle", "status", "peertube_id"]):
                elsewhere[v["mega_handle"]] = v

        to_create = []
        for f in new:
            if f["handle"] in elsewhere:
                v = elsewhere[f["handle"]]
                data = {"folder": folder["id"], "mega_path": f["path"],
                        "mega_filename": f["name"], "mega_size": f["size"]}
                if v["status"] == "missing":
                    data["status"] = "uploaded" if v["peertube_id"] else "pending"
                self.update_video(v["id"], data)
                summary["moved_here"] += 1
                continue
            to_create.append({
                "folder": folder["id"],
                "mega_handle": f["handle"],
                "mega_path": f["path"],
                "mega_filename": f["name"],
                "mega_size": f["size"],
                "status": "pending" if is_video_file(f["name"]) else "skipped",
            })
        if to_create:
            self.create_videos(to_create)
        summary["added"] = len(to_create)

        for f in files:
            v = existing.get(f["handle"])
            if not v:
                continue
            data = {}
            if v["mega_path"] != f["path"]:
                data["mega_path"] = f["path"]
            if v["mega_filename"] != f["name"]:
                data["mega_filename"] = f["name"]
            # Directus returns Big Integer fields as strings
            if f["size"] is not None and (v["mega_size"] is None or int(v["mega_size"]) != f["size"]):
                data["mega_size"] = f["size"]
            if v["status"] == "missing":
                data["status"] = "uploaded" if v["peertube_id"] else "pending"
            if data:
                self.update_video(v["id"], data)
                summary["updated"] += 1

        listed = {f["handle"] for f in files}
        gone = [v["id"] for h, v in existing.items() if h not in listed and v["status"] != "missing"]
        if gone and not files:
            # an empty listing is far more likely a MEGA problem than an emptied folder
            logger.warning(f"MEGA listed no files in {folder['mega_path']}, not marking "
                           f"{len(gone)} videos as missing")
        elif gone:
            self.dx.update_many(VIDEOS, gone, {"status": "missing"})
            summary["missing"] = len(gone)
        return summary

    # ---------- claiming jobs

    def _claimable(self, folder_ids):
        stale = now_iso(-self.claim_timeout)
        return {"_and": [
            {"folder": {"_in": folder_ids}},
            {"_or": [
                {"status": {"_eq": "pending"}},
                {"_and": [{"status": {"_eq": "processing"}}, {"claimed_at": {"_lt": stale}}]},
            ]},
        ]}

    def claim_next(self, folder_ids):
        """
        Claim the next pending video (or one whose claim has gone stale) for this
        machine. Returns the claimed video or None when there is nothing left.
        """
        with self._claim_lock:
            while True:
                candidates = self.dx.items(VIDEOS, filter=self._claimable(folder_ids),
                                           fields=["id", "status", "claimed_by"], sort=["id"], limit=10)
                if not candidates:
                    return None
                for c in candidates:
                    updated = self.dx.update_where(
                        VIDEOS,
                        {"_and": [{"id": {"_eq": c["id"]}}, self._claimable(folder_ids)]},
                        {"status": "processing", "stage": "download", "error": None,
                         "claimed_by": self.worker_name, "claimed_at": now_iso()},
                        fields=["id"],
                    )
                    if not updated:
                        continue  # someone else was faster
                    video = self.dx.item(VIDEOS, c["id"], JOB_FIELDS)
                    if video["claimed_by"] != self.worker_name:
                        continue  # lost a race that happened at the same moment
                    if c["status"] == "processing":
                        logger.warning(f"Took over stale claim of {c['claimed_by']} on {video['mega_filename']}")
                    return video

    def my_unfinished(self, folder_ids):
        """Videos this machine was processing when it stopped last time."""
        return self.dx.items(VIDEOS, fields=JOB_FIELDS, filter={"_and": [
            {"folder": {"_in": folder_ids}},
            {"status": {"_eq": "processing"}},
            {"claimed_by": {"_eq": self.worker_name}},
        ]})

    def heartbeat(self, video_id, stage):
        """Next stage started; also renews the claim so it doesn't go stale."""
        self.update_video(video_id, {"stage": stage, "claimed_at": now_iso()})

    def still_mine(self, video_id):
        v = self.dx.item(VIDEOS, video_id, ["status", "claimed_by", "peertube_id"])
        return v if v["status"] == "processing" and v["claimed_by"] == self.worker_name else None

    def mark_failed(self, video_id, stage, error):
        self.update_video(video_id, {"status": "failed", "stage": stage, "error": str(error)[-5000:]})

    def mark_skipped(self, video_id, reason):
        self.update_video(video_id, {"status": "skipped", "stage": None, "error": reason})

    def mark_uploaded(self, video_id, peertube_id, peertube_uuid, channel_id, channel, mapping=None):
        data = {
            "status": "uploaded", "stage": None, "error": None,
            "peertube_id": peertube_id, "peertube_uuid": peertube_uuid,
            "peertube_channel_id": channel_id, "peertube_channel": channel,
        }
        if mapping:
            data["mapping"] = mapping
        self.update_video(video_id, data)
