"""
English subtitles for videos whose archive_videos.subtitles is "burn_en" (always) or
"auto_en" (only if Claude, looking at the transcript and a few frames, says it's talk
without subtitles in the picture already, i.e. not music).

1. faster-whisper transcribes the downloaded file in its own language.
2. If that isn't English, Claude Code (`claude -p`) translates the lines.
3. The English lines become an .ass file in the Hitness style (yellow, black outline,
   bottom centre), which the transcode step burns into the picture, so the subtitles
   also show in the 24/7 stream and wherever else the file is played.
4. The transcript in the original language is kept as .srt and uploaded to PeerTube
   as a caption track people can switch on.

Everything is written to work/subtitles/<video id>/ and reused on a retry, so a
failed transcode or upload never runs Whisper again.
"""

import json
import os
import re
import shutil
import subprocess
import sys
import threading
import time
from types import SimpleNamespace

from config import Settings
from logger import logger

# whisper makes these up over music and silence
HALLUCINATIONS = re.compile(
    r"untertitel|amara\.org|copyright|vielen dank fürs zuschauen|danke fürs zuschauen|"
    r"thanks for watching|thank you for watching|subscribe|abonniert|swr 20|zdf",
    re.IGNORECASE,
)

# one subtitle on screen: at most 2 lines of ~50 characters
MAX_CUE_CHARS = 100

ASS_HEADER = """[Script Info]
ScriptType: v4.00+
PlayResX: {w}
PlayResY: {h}
WrapStyle: 0
ScaledBorderAndShadow: yes

[V4+ Styles]
Format: Name, Fontname, Fontsize, PrimaryColour, SecondaryColour, OutlineColour, BackColour, Bold, Italic, Underline, StrikeOut, ScaleX, ScaleY, Spacing, Angle, BorderStyle, Outline, Shadow, Alignment, MarginL, MarginR, MarginV, Encoding
Style: Hitness,Arial,{size},&H0000FFFF,&H0000FFFF,&H00000000,&H80000000,-1,0,0,0,100,100,0,0,1,{outline},1,2,{margin_lr},{margin_lr},{margin_v},1

[Events]
Format: Layer, Start, End, Style, Name, MarginL, MarginR, MarginV, Effect, Text
"""

_model = None
_model_lock = threading.Lock()
_process_lock = threading.Lock()


def subtitle_dir(settings: Settings, video):
    return os.path.join(settings.work_dir, "subtitles", str(video["id"]))


def burned_subtitles(settings: Settings, video):
    """The .ass file to burn into this video, or None"""
    path = os.path.join(subtitle_dir(settings, video), "en.ass")
    return path if os.path.isfile(path) else None


def caption_file(settings: Settings, video):
    """(language, .srt path) of the transcript to upload as a PeerTube caption, or None"""
    meta = _read_meta(subtitle_dir(settings, video))
    if not meta or meta.get("language") in (None, "unknown"):
        return None
    path = os.path.join(subtitle_dir(settings, video), f"{meta['language']}.srt")
    return (meta["language"], path) if os.path.isfile(path) else None


def _read_meta(d):
    try:
        with open(os.path.join(d, "meta.json"), encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return None


# ---------- whisper

def _cuda_dlls():
    # pip's nvidia-cublas-cu12 / nvidia-cudnn-cu12 put their DLLs in site-packages,
    # where Windows doesn't look by itself
    if os.name != "nt":
        return
    try:
        import nvidia.cublas
        import nvidia.cudnn
    except ImportError:
        return
    for pkg in (nvidia.cublas, nvidia.cudnn):
        b = os.path.join(list(pkg.__path__)[0], "bin")
        if os.path.isdir(b):
            os.add_dll_directory(b)
            os.environ["PATH"] = b + os.pathsep + os.environ.get("PATH", "")


def _whisper(settings: Settings):
    global _model
    with _model_lock:
        if _model is None:
            _cuda_dlls()
            from faster_whisper import WhisperModel
            logger.info(f"Loading Whisper model {settings.whisper_model} ({settings.whisper_device})")
            _model = WhisperModel(settings.whisper_model, device=settings.whisper_device,
                                  compute_type=settings.whisper_compute_type)
        return _model


# whisper computes its features for the whole file at once (~10 MB per minute of audio),
# which fails on machines with little free RAM, so long files go in pieces
CHUNK_S = 600


def _duration(media_path):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", media_path],
                         capture_output=True, text=True).stdout.strip()
    return float(out) if out else 0.0


def transcribe(settings: Settings, media_path, wav_path):
    model = _whisper(settings)
    duration = _duration(media_path)
    language, lines = None, []
    with _model_lock:  # one transcription at a time on the GPU
        for offset in range(0, max(int(duration), 1), CHUNK_S):
            # 16 kHz mono is what whisper works with anyway
            subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", str(offset), "-t", str(CHUNK_S), "-i", media_path,
                            "-vn", "-ac", "1", "-ar", "16000", wav_path], check=True)
            segments, info = model.transcribe(
                wav_path, vad_filter=True, beam_size=5, language=language,
                # stops whisper from repeating itself for minutes after a mishearing
                condition_on_previous_text=False,
            )
            for seg in segments:
                text = seg.text.strip()
                if not text or HALLUCINATIONS.search(text):
                    continue
                if seg.no_speech_prob > 0.6 and seg.avg_logprob < -1.0:
                    continue
                if seg.compression_ratio > 2.4:  # "la la la la la ..."
                    continue
                lines.append({"start": round(offset + seg.start, 2), "end": round(offset + seg.end, 2), "text": text})
            # the first piece that clearly is one language decides it for the rest, so a
            # piece of music in between doesn't switch the subtitles to another language
            if language is None and info.language_probability >= 0.7 and lines:
                language = info.language
    return language or "unknown", lines



def transcribe_isolated(settings: Settings, media_path, wav_path, attempts=3):
    """
    transcribe() in a process of its own. When RAM runs out, the native libraries abort the
    whole process without a Python exception, which would take running downloads and uploads
    down with it. This way it's one failed attempt, and the model's memory is free again
    before ffmpeg starts.
    """
    job = {"media": os.path.abspath(media_path), "wav": os.path.abspath(wav_path),
           "out": os.path.abspath(wav_path) + ".json",
           "whisper_model": settings.whisper_model, "whisper_device": settings.whisper_device,
           "whisper_compute_type": settings.whisper_compute_type}
    error = ""
    with _process_lock:  # one transcription at a time on the GPU
        for attempt in range(attempts):
            if attempt:
                logger.warning(f"Transcription of {os.path.basename(media_path)} failed ({error}), retrying")
                time.sleep(30)
            if os.path.exists(job["out"]):
                os.remove(job["out"])
            result = subprocess.run([sys.executable, os.path.abspath(__file__), json.dumps(job)],
                                    cwd=os.path.dirname(os.path.abspath(__file__)),
                                    stdout=subprocess.DEVNULL, stderr=subprocess.PIPE,
                                    text=True, encoding="utf-8", errors="replace")
            if result.returncode == 0 and os.path.exists(job["out"]):
                with open(job["out"], encoding="utf-8") as f:
                    data = json.load(f)
                os.remove(job["out"])
                return data["language"], data["lines"]
            error = f"exit {result.returncode & 0xFFFFFFFF:#x}: {result.stderr.strip()[-300:]}"
    raise RuntimeError(f"Transcription failed {attempts} times, last: {error}")


# ---------- translation

TRANSLATE_PROMPT = """You translate subtitles for Hitness Club TV, a DIY TV station and community \
TV studio in Leipzig (Volkmarsdorf). The shows are self-made, funny, punk, sometimes rude. \
Translate each line from {language} into natural, spoken English subtitles. Keep the tone, \
jokes and swearing; keep names, places and song titles as they are; keep each line short. \
If a line is nonsense or a mishearing, translate it as well as you can, don't comment.

Return ONLY a JSON array with exactly {n} strings, the translations in the same order, \
nothing else.

Lines (JSON):
{lines}
"""


def _claude(prompt, settings: Settings, cwd=None, extra_args=()):
    exe = shutil.which(settings.claude_cli)
    if not exe:
        raise RuntimeError(f"{settings.claude_cli!r} not found: Claude Code is needed to translate subtitles")
    # the prompt goes in on stdin: a long multi-line argument doesn't survive .cmd wrappers on Windows
    result = subprocess.run([exe, "-p", "--output-format", "text", *extra_args], input=prompt, cwd=cwd,
                            capture_output=True, text=True, encoding="utf-8", timeout=900)
    if result.returncode != 0:
        raise RuntimeError(f"claude -p failed (exit {result.returncode}): "
                           f"{(result.stderr.strip() or result.stdout.strip())[-500:]}")
    return result.stdout


def translate(settings: Settings, language, lines, chunk=120):
    out = []
    for i in range(0, len(lines), chunk):
        part = [l["text"] for l in lines[i:i + chunk]]
        prompt = TRANSLATE_PROMPT.format(language=language, n=len(part),
                                         lines=json.dumps(part, ensure_ascii=False, indent=0))
        for attempt in range(3):
            try:
                text = _claude(prompt, settings)
                m = re.search(r"\[.*\]", text, re.DOTALL)
                result = json.loads(m.group(0)) if m else None
                if isinstance(result, list) and len(result) == len(part):
                    out.extend(str(t).strip() for t in result)
                    break
                logger.warning(f"Translation of lines {i}-{i + len(part)} came back with "
                               f"{len(result) if isinstance(result, list) else 'no'} lines, retrying")
            except (RuntimeError, ValueError, subprocess.TimeoutExpired) as e:
                logger.warning(f"Translation of lines {i}-{i + len(part)} failed ({e}), retrying")
        else:
            raise RuntimeError(f"Could not translate lines {i}-{i + len(part)}")
    return out


# ---------- auto_en: music or talk?

DECIDE_PROMPT = """You help with the video archive of Hitness Club, a DIY TV station in Leipzig. \
Decide whether this video should get English subtitles burned in.

Video file: {name}
Length: {minutes:.0f} min. Whisper found {n} lines of speech ({words_per_min:.0f} words per minute), language {language}.

Look at the frames frame1.jpg ... frame{frames}.jpg in the current folder (use the Read tool) and at the transcript excerpt below.

Answer burn = false if ANY of these is true:
- it's mostly music: a concert, live set, DJ set, band rehearsal, singing (the transcript then is mostly song lyrics, \
  repetitive, or nonsense Whisper heard in music)
- the frames already show subtitles or a text track burned into the picture
- there's hardly any speech
Answer burn = true if people mainly talk: interviews, talk show, sketches, presentations, reportage, film dialogue.

Reply ONLY with JSON: {{"burn": true|false, "reason": "<max 12 words>"}}

Transcript excerpt:
{excerpt}
"""


def _frames(media_path, d, count=6):
    out = subprocess.run(["ffprobe", "-v", "error", "-show_entries", "format=duration", "-of", "csv=p=0", media_path],
                         capture_output=True, text=True).stdout.strip()
    duration = float(out) if out else 0
    paths = []
    for i in range(count):
        p = os.path.join(d, f"frame{i + 1}.jpg")
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-ss", f"{duration * (i + 1) / (count + 1):.1f}", "-i", media_path,
                        "-frames:v", "1", "-vf", "scale=640:-2", p])
        if os.path.isfile(p):
            paths.append(p)
    return duration, paths


def decide(settings: Settings, video, media_path, d, language, lines):
    """auto_en: True if the video should get burned-in subtitles"""
    if not lines:
        return False, "no speech found"
    duration, frames = _frames(media_path, d)
    words = sum(len(l["text"].split()) for l in lines)
    step = max(1, len(lines) // 60)
    excerpt = "\n".join(f"[{l['start']:.0f}s] {l['text']}" for l in lines[::step][:80])
    prompt = DECIDE_PROMPT.format(name=video["mega_filename"], minutes=duration / 60, n=len(lines),
                                  words_per_min=words / max(duration / 60, 1), language=language,
                                  frames=len(frames), excerpt=excerpt)
    try:
        text = ""
        for attempt in range(3):
            try:
                text = _claude(prompt, settings, cwd=d, extra_args=("--allowedTools", "Read"))
            except (RuntimeError, subprocess.TimeoutExpired) as e:
                logger.warning(f"Subtitle decision for {video['mega_filename']} failed ({e}), retrying")
                time.sleep(30)
                continue
            m = re.search(r"\{.*\}", text, re.DOTALL)
            try:
                result = json.loads(m.group(0)) if m else None
            except ValueError:
                result = None
            if isinstance(result, dict) and isinstance(result.get("burn"), bool):
                return result["burn"], str(result.get("reason", ""))
        raise RuntimeError(f"no decision from Claude: {text[-300:]}")
    finally:
        for f in frames:
            os.remove(f)


# ---------- writing

def _cues(start, end, text):
    """Split a long line into pieces that fit on screen, timed by their length"""
    words, pieces, cur = text.split(), [], ""
    for w in words:
        if cur and len(cur) + 1 + len(w) > MAX_CUE_CHARS:
            pieces.append(cur)
            cur = w
        else:
            cur = f"{cur} {w}".strip()
    if cur:
        pieces.append(cur)
    total = sum(len(p) for p in pieces) or 1
    t = start
    for p in pieces:
        d = (end - start) * len(p) / total
        yield t, t + d, p
        t += d


def _ts_srt(t):
    ms = int(round(t * 1000))
    return f"{ms // 3600000:02}:{ms // 60000 % 60:02}:{ms // 1000 % 60:02},{ms % 1000:03}"


def _ts_ass(t):
    cs = int(round(t * 100))
    return f"{cs // 360000}:{cs // 6000 % 60:02}:{cs // 100 % 60:02}.{cs % 100:02}"


def write_srt(path, lines):
    with open(path, "w", encoding="utf-8") as f:
        n = 0
        for l in lines:
            for a, b, text in _cues(l["start"], l["end"], l["text"]):
                n += 1
                f.write(f"{n}\n{_ts_srt(a)} --> {_ts_srt(b)}\n{text}\n\n")


def write_ass(path, lines, width, height):
    s = height / 720
    with open(path, "w", encoding="utf-8") as f:
        f.write(ASS_HEADER.format(w=width, h=height, size=round(40 * s), outline=round(3 * s, 1),
                                  margin_lr=round(60 * s), margin_v=round(36 * s)))
        for l in lines:
            for a, b, text in _cues(l["start"], l["end"], l["text"]):
                text = text.replace("\\", "").replace("{", "(").replace("}", ")")
                f.write(f"Dialogue: 0,{_ts_ass(a)},{_ts_ass(b)},Hitness,,0,0,0,,{text}\n")


def output_size(media_path, target_height):
    """Width/height the transcode produces (scale=-2:target_height), for the .ass canvas"""
    out = subprocess.run(["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
                          "stream=width,height:stream_side_data=rotation", "-of", "json", media_path],
                         capture_output=True, text=True, check=True).stdout
    st = json.loads(out)["streams"][0]
    w, h = st["width"], st["height"]
    rot = next((abs(int(d.get("rotation", 0))) for d in st.get("side_data_list", []) if "rotation" in d), 0)
    if rot in (90, 270):
        w, h = h, w
    return int(round(w * target_height / h / 2)) * 2, target_height


def prepare(settings: Settings, video, media_path):
    """
    Make the subtitles for a video that wants them (archive_videos.subtitles = burn_en or auto_en).
    Returns the .ass path to burn in, or None if there's nothing to show (no speech, or
    auto_en decided against it). The decision is kept in meta.json ("decision").
    """
    d = subtitle_dir(settings, video)
    meta = _read_meta(d)
    if meta and meta.get("done"):
        return burned_subtitles(settings, video)

    os.makedirs(d, exist_ok=True)
    wav = os.path.join(d, "audio.wav")
    logger.info(f"Transcribing {video['mega_filename']}")
    language, lines = transcribe_isolated(settings, media_path, wav)
    if os.path.exists(wav):
        os.remove(wav)
    logger.info(f"{video['mega_filename']}: language {language}, {len(lines)} lines")

    meta = {"language": language if lines else None, "lines": len(lines)}
    if lines and video.get("subtitles") == "auto_en":
        burn, reason = decide(settings, video, media_path, d, language, lines)
        logger.info(f"{video['mega_filename']}: {'subtitles' if burn else 'no subtitles'} ({reason})")
        meta["decision"] = {"burn": burn, "reason": reason}
        if not burn:
            # music lyrics or already subtitled: no caption track either
            meta["language"] = None
            lines = []
    if lines:
        write_srt(os.path.join(d, f"{language}.srt"), lines)
        if language == "en":
            english = lines
        else:
            texts = translate(settings, language, lines)
            english = [dict(l, text=t) for l, t in zip(lines, texts)]
            write_srt(os.path.join(d, "en.srt"), english)
        w, h = output_size(media_path, settings.target_height)
        write_ass(os.path.join(d, "en.ass"), english, w, h)
    meta["done"] = True
    with open(os.path.join(d, "meta.json"), "w", encoding="utf-8") as f:
        json.dump(meta, f)
    return burned_subtitles(settings, video)


def decision(settings: Settings, video):
    """auto_en result from meta.json: {"burn", "reason"} or None"""
    return (_read_meta(subtitle_dir(settings, video)) or {}).get("decision")


def cleanup(settings: Settings, video):
    shutil.rmtree(subtitle_dir(settings, video), ignore_errors=True)


if __name__ == "__main__":  # started by transcribe_isolated()
    _job = json.loads(sys.argv[1])
    _language, _lines = transcribe(SimpleNamespace(**_job), _job["media"], _job["wav"])
    with open(_job["out"], "w", encoding="utf-8") as _f:
        json.dump({"language": _language, "lines": _lines}, _f, ensure_ascii=False)
