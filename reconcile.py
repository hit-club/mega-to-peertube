"""
Restore the mapping between PeerTube videos and their MEGA originals.

1. Rows that already have a peertube_id: check the video still exists, fill in
   uuid and the channel it actually is in.
2. Exact match: PeerTube keeps the name of the file a video was uploaded from
   (GET /videos/{id}/source), also after the video was renamed. That name
   (normalized) is compared with the MEGA file name. mapping = source_filename
3. The rest: fuzzy match of title / source name against MEGA names of the folder
   that belongs to the video's channel; dates in both names have to agree, and
   with the same date the artist parts (before "live" / the date) are compared too.
   mapping = suggested, to be checked by a human in Directus.

Everything that can't be resolved ends up in a CSV report in WORK_DIR/reports.
"""
import csv
import json
import os
import re
import time
import unicodedata
from datetime import datetime
from difflib import SequenceMatcher

from archive_store import VIDEO_EXTENSIONS, ArchiveStore
from config import Settings
from logger import logger
from peertube_client import PeerTubeClient

SUGGEST_MIN_SCORE = 0.85
SUGGEST_MIN_MARGIN = 0.05
REQUEST_PAUSE = 0.35  # ~3 requests/s, PeerTube allows 50 per 10 s per IP

ROW_FIELDS = ["id", "folder", "mega_handle", "mega_filename", "status", "peertube_id",
              "peertube_uuid", "peertube_channel_id", "peertube_channel", "mapping"]

_DATE = re.compile(r"(20\d\d)[-/._ ]?([01]\d)[-/._ ]?([0-3]\d)")


def fix_mojibake(s):
    """PeerTube stores some upload names as UTF-8 bytes read as latin-1 ('dÃ¶rr')."""
    try:
        return s.encode("latin-1").decode("utf-8")
    except (UnicodeEncodeError, UnicodeDecodeError):
        return s


def name_key(name):
    if not name:
        return ""
    s = unicodedata.normalize("NFC", fix_mojibake(name)).strip()
    base, ext = os.path.splitext(s)
    if ext.lower() in VIDEO_EXTENSIONS:
        s = base
    s = re.sub(r"[_ -]720p$", "", s.strip())
    return re.sub(r"\s+", " ", s).strip().casefold()


def name_date(key):
    m = _DATE.search(key)
    return m.groups() if m else None


def artist_part(key):
    """The part before "live", "(" or the date, e.g. "putaria the body as catharsis"."""
    cut = len(key)
    for m in (re.search(r"live|\(", key), _DATE.search(key)):
        if m:
            cut = min(cut, m.start())
    return re.sub(r"[\W_]+", " ", key[:cut]).strip()


def similarity(a, b):
    """
    0..1. Names whose dates differ never match. With the same date, also the parts
    before the date are compared, which catches different date/time spellings.
    """
    if not a or not b:
        return 0.0
    da, db = name_date(a), name_date(b)
    if da and db and da != db:
        return 0.0
    score = 0.0
    if da and da == db:
        pa, pb = artist_part(a), artist_part(b)
        if len(pa) >= 3 and len(pb) >= 3:
            score = SequenceMatcher(None, pa, pb).ratio()
    m = SequenceMatcher(None, a, b)
    if m.real_quick_ratio() >= SUGGEST_MIN_SCORE and m.quick_ratio() >= SUGGEST_MIN_SCORE:
        score = max(score, m.ratio())
    return score


def load_sources(pt: PeerTubeClient, videos, cache_path, refresh):
    cache = {}
    if os.path.isfile(cache_path) and not refresh:
        with open(cache_path, encoding="utf-8") as f:
            cache = json.load(f)
    missing = [v for v in videos if str(v["id"]) not in cache]
    if missing:
        logger.info(f"Loading source file names of {len(missing)} PeerTube videos "
                    f"(~{len(missing) * REQUEST_PAUSE / 60:.0f} min)")
    for i, v in enumerate(missing, 1):
        cache[str(v["id"])] = pt.source_filename(v["id"])
        time.sleep(REQUEST_PAUSE)
        if i % 50 == 0 or i == len(missing):
            logger.info(f"  {i}/{len(missing)}")
            os.makedirs(os.path.dirname(cache_path), exist_ok=True)
            with open(cache_path, "w", encoding="utf-8") as f:
                json.dump(cache, f, ensure_ascii=False)
    return {int(k): v for k, v in cache.items()}


def reconcile(store: ArchiveStore, pt: PeerTubeClient, settings: Settings, dry_run=False, refresh=False):
    folders = {f["id"]: f for f in store.folders(only_enabled=False)}
    folder_of_channel = {f["peertube_channel_id"]: f for f in folders.values()}
    rows = store.videos(fields=ROW_FIELDS)
    logger.info(f"{len(rows)} videos in Directus, loading PeerTube videos")
    pt_videos = pt.my_videos()
    by_pt_id = {v["id"]: v for v in pt_videos}
    sources = load_sources(pt, pt_videos, os.path.join(settings.work_dir, "peertube-sources.json"), refresh)
    logger.info(f"{len(pt_videos)} PeerTube videos")

    report = []
    updates = {}  # row id -> data

    def add_report(kind, row=None, video=None, score=None, note=""):
        report.append({
            "type": kind,
            "folder": folders[row["folder"]]["name"] if row else "",
            "directus_id": row["id"] if row else "",
            "mega_filename": row["mega_filename"] if row else "",
            "status": row["status"] if row else "",
            "peertube_id": video["id"] if video else (row or {}).get("peertube_id") or "",
            "peertube_name": video["name"] if video else "",
            "source_filename": fix_mojibake(sources.get(video["id"]) or "") if video else "",
            "channel": video["channel"]["name"] if video else "",
            "score": f"{score:.2f}" if score is not None else "",
            "note": note,
        })

    def channel_data(video):
        return {"peertube_uuid": video["uuid"],
                "peertube_channel_id": video["channel"]["id"],
                "peertube_channel": video["channel"]["name"]}

    def check_channel(row, video):
        if video["channel"]["id"] != folders[row["folder"]]["peertube_channel_id"]:
            add_report("other_channel", row, video,
                       note=f"folder's channel is {folders[row['folder']]['peertube_channel']}")

    # 1. existing mappings
    taken = set()
    for row in rows:
        if not row["peertube_id"]:
            continue
        video = by_pt_id.get(row["peertube_id"])
        if not video:
            add_report("peertube_video_gone", row, note="peertube_id doesn't exist (anymore) on PeerTube")
            continue
        if row["peertube_id"] in taken:
            add_report("duplicate_peertube_id", row, video, note="another row has the same peertube_id")
        taken.add(row["peertube_id"])
        data = {k: v for k, v in channel_data(video).items() if row[k] != v}
        if data:
            updates[row["id"]] = data
        check_channel(row, video)

    def assign(row, video, mapping, score=None):
        data = {"peertube_id": video["id"], "mapping": mapping, **channel_data(video)}
        if row["status"] in ("pending", "failed"):
            # it is on PeerTube already; also: pending + peertube_id would mean "replace its file"
            data["status"] = "uploaded"
            data["error"] = None
        updates[row["id"]] = data
        row["peertube_id"] = video["id"]
        taken.add(video["id"])
        add_report("matched" if mapping == "source_filename" else "suggested", row, video, score)
        check_channel(row, video)

    # 2. exact match by upload file name
    free_rows = {}
    for row in rows:
        if not row["peertube_id"] and row["status"] != "skipped":
            free_rows.setdefault(name_key(row["mega_filename"]), []).append(row)
    open_videos = [v for v in pt_videos if v["id"] not in taken]
    for video in open_videos:
        candidates = [r for r in free_rows.get(name_key(sources.get(video["id"])), []) if not r["peertube_id"]]
        if len(candidates) > 1:
            same_channel = [r for r in candidates
                            if folders[r["folder"]]["peertube_channel_id"] == video["channel"]["id"]]
            candidates = same_channel or candidates
        if len(candidates) == 1:
            assign(candidates[0], video, "source_filename")
        elif len(candidates) > 1:
            add_report("ambiguous", video=video,
                       note="same file name in: " + ", ".join(folders[r["folder"]]["name"] for r in candidates))

    # 3. fuzzy suggestions, best pairs first, only within the folder of the video's channel
    open_videos = [v for v in pt_videos if v["id"] not in taken]
    open_rows = [r for rs in free_rows.values() for r in rs if not r["peertube_id"]]
    pairs = []
    for video in open_videos:
        folder = folder_of_channel.get(video["channel"]["id"])
        if not folder:
            continue
        texts = {name_key(sources.get(video["id"])), name_key(video["name"])}
        scored = sorted(
            ((max(similarity(t, name_key(r["mega_filename"])) for t in texts), r)
             for r in open_rows if r["folder"] == folder["id"]),
            key=lambda x: x[0], reverse=True)
        if not scored or scored[0][0] < SUGGEST_MIN_SCORE:
            continue
        if len(scored) > 1 and scored[0][0] - scored[1][0] < SUGGEST_MIN_MARGIN:
            add_report("ambiguous", scored[0][1], video, scored[0][0],
                       note=f"also {scored[1][1]['mega_filename']} ({scored[1][0]:.2f})")
            continue
        pairs.append((scored[0][0], video, scored[0][1]))
    for score, video, row in sorted(pairs, key=lambda x: x[0], reverse=True):
        if not row["peertube_id"] and video["id"] not in taken:
            assign(row, video, "suggested", score)

    # what is left
    for video in pt_videos:
        if video["id"] not in taken:
            add_report("no_mega_original", video=video)
    for row in rows:
        if not row["peertube_id"] and row["status"] == "uploaded":
            add_report("uploaded_but_not_found", row, note="status uploaded, but no PeerTube video matched")

    os.makedirs(settings.reports_dir, exist_ok=True)
    path = os.path.join(settings.reports_dir, f"reconcile-{datetime.now():%Y-%m-%d_%H-%M-%S}.csv")
    with open(path, "w", encoding="utf-8-sig", newline="") as f:
        writer = csv.DictWriter(f, fieldnames=list(report[0].keys()) if report else ["type"])
        writer.writeheader()
        writer.writerows(sorted(report, key=lambda r: (r["type"], r["folder"], r["mega_filename"])))

    counts = {}
    for r in report:
        counts[r["type"]] = counts.get(r["type"], 0) + 1
    for k, v in sorted(counts.items()):
        logger.info(f"  {k}: {v}")
    logger.info(f"{len(updates)} rows to update in Directus. Report: {path}"
                + (" (dry run, nothing written)" if dry_run else ""))
    if dry_run:
        return
    for i, (row_id, data) in enumerate(updates.items(), 1):
        store.update_video(row_id, data)
        if i % 100 == 0:
            logger.info(f"  updated {i}/{len(updates)}")
    logger.info("Reconcile done")
