#!/usr/bin/env python3
"""
نزّل - a small, honest video downloader.

Flask front door + yt-dlp as the extraction engine.
One process, in-memory job state, temp files on disk, cleaned up after delivery.
"""

import ipaddress
import logging
import os
import re
import shutil
import socket
import tempfile
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import quote, urlparse

import yt_dlp
from flask import Flask, Response, jsonify, request, send_file, stream_with_context

BASE_DIR = Path(__file__).resolve().parent

# ---------------------------------------------------------------- config
PORT = int(os.environ.get("PORT", "8000"))
MAX_FILESIZE_MB = int(os.environ.get("MAX_FILESIZE_MB", "500"))
MAX_FILESIZE = MAX_FILESIZE_MB * 1024 * 1024
MAX_HEIGHTS = int(os.environ.get("MAX_HEIGHTS", "6"))
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip()
PROXY = os.environ.get("PROXY", "").strip()
JOB_TTL_MIN = int(os.environ.get("JOB_TTL_MIN", "60"))
JOB_TTL_SEC = JOB_TTL_MIN * 60
HAS_FFMPEG = shutil.which("ffmpeg") is not None

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s %(levelname)s %(message)s",
)
log = logging.getLogger("nazzil")

app = Flask(__name__, static_folder=None)

# ---------------------------------------------------------------- messages
MESSAGES = {
    "bad_url": "الرابط غير صحيح. الصق رابط فيديو كامل يبدأ بـ http.",
    "too_large": f"الملف أكبر من الحد المسموح ({MAX_FILESIZE_MB} ميجابايت).",
    "bot_check": "الموقع طلب تحقّقًا بشريًا من الخادم، فلم نتمكّن من جلب الفيديو. جرّب رابطًا آخر.",
    "login_required": "هذا الفيديو خاص أو يحتاج تسجيل دخول.",
    "region": "الفيديو محجوب في هذه المنطقة.",
    "unsupported": "هذا الموقع غير مدعوم.",
    "unavailable": "الفيديو غير موجود أو تم حذفه.",
    "age": "الفيديو مقيّد بالعمر.",
    "network": "تعذّر الاتصال بالموقع. حاول مرة أخرى بعد قليل.",
    "no_option": "الجودة المطلوبة غير متاحة لهذا الفيديو.",
    "unknown": "تعذّر تحميل الفيديو. تأكد أن الرابط صحيح وأن الفيديو متاح للعامة.",
}

# Ordered: the first pattern that matches wins, so the specific cases come first.
ERROR_PATTERNS = [
    (("not a bot", "confirm you", "sign in to confirm"),
     "bot_check"),
    (("private video", "login required", "requires authentication",
      "only works when logged-in", "members-only", "join this channel",
      "please sign in", "account credentials"), "login_required"),
    (("not available in your country", "not available from your location",
      "geo restricted", "geo-restricted", "blocked it in your country",
      "in your country"), "region"),
    (("unsupported url", "no suitable extractor", "is not a valid url"), "unsupported"),
    (("larger than max", "max-filesize", "file is larger than"), "too_large"),
    (("age-restricted", "age restricted", "inappropriate for some users",
      "confirm your age"), "age"),
    (("video unavailable", "has been removed", "does not exist",
      "not found", "404", "been deleted", "no video formats found"), "unavailable"),
    (("timed out", "timeout", "connection refused", "temporary failure",
      "network is unreachable", "getaddrinfo", "ssl"), "network"),
]


class AppError(Exception):
    def __init__(self, code, detail=None):
        super().__init__(code)
        self.code = code
        self.detail = detail


def classify(err_text):
    low = (err_text or "").lower()
    for needles, code in ERROR_PATTERNS:
        if any(n in low for n in needles):
            return code
    return "unknown"


# ---------------------------------------------------------------- yt-dlp glue
def base_opts(**extra):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noplaylist": True,
        "noprogress": True,
        "socket_timeout": 20,
        "retries": 3,
        "fragment_retries": 3,
        "extractor_retries": 2,
        "nocheckcertificate": False,
        "ignoreerrors": False,
        "no_color": True,
    }
    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        opts["cookiefile"] = COOKIES_FILE
    if PROXY:
        opts["proxy"] = PROXY
    opts.update(extra)
    return opts


def extract_info(url):
    try:
        with yt_dlp.YoutubeDL(base_opts(skip_download=True)) as ydl:
            info = ydl.extract_info(url, download=False)
    except yt_dlp.utils.DownloadError as exc:
        raise AppError(classify(str(exc)), str(exc)) from exc
    except Exception as exc:  # noqa: BLE001 - network/extractor surprises
        raise AppError(classify(str(exc)), str(exc)) from exc
    if not info:
        raise AppError("unavailable")
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise AppError("unavailable")
        info = entries[0]
    return info


def _size(fmt):
    return fmt.get("filesize") or fmt.get("filesize_approx")


def build_options(info):
    """Collapse the raw format soup into a short, human list of choices."""
    formats = info.get("formats") or []
    by_height = {}

    for f in formats:
        if f.get("vcodec") == "none":
            continue
        height = f.get("height")
        if not height:
            continue
        # Portrait videos report height as the long side; the short side is the
        # number people recognise as the quality (720p, 1080p...).
        width = f.get("width")
        if width:
            height = min(height, width)
        has_audio = f.get("acodec") != "none"
        score = (1 if has_audio else 0, f.get("tbr") or 0)
        cur = by_height.get(height)
        if cur is None or score > cur[0]:
            by_height[height] = (score, f)

    options = []
    for height in sorted(by_height, reverse=True)[:MAX_HEIGHTS]:
        _score, fmt = by_height[height]
        if fmt.get("acodec") != "none":
            options.append({
                "id": "f%s" % fmt["format_id"],
                "label": "%dp" % height,
                "height": height,
                "kind": "video",
                "ext": fmt.get("ext") or "mp4",
                "filesize": _size(fmt),
                "merge": False,
                "_selector": fmt["format_id"],
            })
        elif HAS_FFMPEG:
            audio = best_audio(info)
            size = (_size(fmt) or 0) + ((_size(audio) or 0) if audio else 0)
            options.append({
                "id": "v%d" % height,
                "label": "%dp" % height,
                "height": height,
                "kind": "video",
                "ext": "mp4",
                "filesize": size or None,
                "merge": True,
                "_selector": "bestvideo[height<=%d]+bestaudio/best[height<=%d]" % (height, height),
            })

    audio = best_audio(info)
    if audio:
        options.append({
            "id": "a",
            "label": "صوت فقط",
            "height": None,
            "kind": "audio",
            "ext": audio.get("ext") or "m4a",
            "filesize": _size(audio),
            "merge": False,
            "_selector": "bestaudio/best",
        })

    if not options:
        # Single-format pages (direct mp4 links, some hosts) expose no heights.
        if any(f.get("vcodec") != "none" for f in formats) or info.get("url"):
            options.append({
                "id": "best",
                "label": "أفضل جودة متاحة",
                "height": None,
                "kind": "video",
                "ext": info.get("ext") or "mp4",
                "filesize": _size(info),
                "merge": False,
                "_selector": "best",
            })
    return options


def best_audio(info):
    best = None
    for f in info.get("formats") or []:
        if f.get("acodec") in (None, "none"):
            continue
        if f.get("vcodec") not in (None, "none"):
            continue
        if best is None or (f.get("abr") or 0) > (best.get("abr") or 0):
            best = f
    return best


def public_options(options):
    return [{k: v for k, v in o.items() if not k.startswith("_")} for o in options]


# ---------------------------------------------------------------- jobs
JOBS = {}
JOBS_LOCK = threading.Lock()


def job_public(job):
    return {
        "id": job["id"],
        "status": job["status"],
        "progress": job["progress"],
        "speed": job["speed"],
        "eta": job["eta"],
        "filename": job["filename"],
        "size": job["size"],
        "error": ({"code": job["error"], "message": MESSAGES.get(job["error"], MESSAGES["unknown"])}
                  if job["error"] else None),
    }


def run_job(job_id):
    job = JOBS[job_id]
    outdir = tempfile.mkdtemp(prefix="vdl-")
    job["dir"] = outdir
    job["status"] = "working"
    try:
        info = extract_info(job["url"])
        options = build_options(info)
        chosen = next((o for o in options if o["id"] == job["option"]), None)
        if chosen is None:
            raise AppError("no_option")
        if chosen.get("filesize") and chosen["filesize"] > MAX_FILESIZE:
            raise AppError("too_large")

        def hook(d):
            if d.get("status") == "downloading":
                total = d.get("total_bytes") or d.get("total_bytes_estimate")
                got = d.get("downloaded_bytes") or 0
                job["progress"] = round(min(99.0, got / total * 100), 1) if total else job["progress"]
                job["speed"] = d.get("speed")
                job["eta"] = d.get("eta")
            elif d.get("status") == "finished":
                job["progress"] = 99.0
                job["speed"] = None
                job["eta"] = None

        opts = base_opts(
            outtmpl=os.path.join(outdir, "%(title).120B.%(ext)s"),
            format=chosen["_selector"],
            max_filesize=MAX_FILESIZE,
            progress_hooks=[hook],
            concurrent_fragment_downloads=4,
        )
        if chosen["kind"] == "video":
            opts["merge_output_format"] = "mp4"

        with yt_dlp.YoutubeDL(opts) as ydl:
            try:
                ydl.process_ie_result(info, download=True)
            except AttributeError:
                ydl.download([job["url"]])

        files = [p for p in Path(outdir).iterdir()
                 if p.is_file() and p.suffix not in (".part", ".ytdl", ".temp")]
        if not files:
            raise AppError("unknown", "no output file")
        out = max(files, key=lambda p: p.stat().st_size)
        wanted = out.with_name(clean_filename(info.get("title"), out.suffix.lstrip(".")))
        if wanted.name != out.name:
            try:
                out.rename(wanted)
                out = wanted
            except OSError:
                pass
        job["path"] = str(out)
        job["filename"] = out.name
        job["size"] = out.stat().st_size
        job["progress"] = 100.0
        job["status"] = "ready"
        log.info("job %s ready: %s (%d bytes)", job_id, out.name, job["size"])
    except AppError as exc:
        job["status"] = "error"
        job["error"] = exc.code
        log.warning("job %s failed [%s]: %s", job_id, exc.code, (exc.detail or "")[:400])
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = classify(str(exc))
        log.warning("job %s failed [%s]: %s", job_id, job["error"], str(exc)[:400])


def janitor():
    while True:
        time.sleep(300)
        cutoff = time.time() - JOB_TTL_SEC
        with JOBS_LOCK:
            stale = [jid for jid, j in JOBS.items() if j["created"] < cutoff]
            for jid in stale:
                j = JOBS.pop(jid)
                if j.get("dir"):
                    shutil.rmtree(j["dir"], ignore_errors=True)
        # Anything left in the temp root past the TTL is an orphan (crashed
        # worker, aborted request); nothing legitimately lives that long.
        for path in Path(tempfile.gettempdir()).glob("vdl-*"):
            try:
                if path.is_dir() and path.stat().st_mtime < cutoff:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass


threading.Thread(target=janitor, daemon=True).start()


# ---------------------------------------------------------------- http
def valid_url(raw):
    if not isinstance(raw, str) or not raw.strip():
        return None
    url = raw.strip()
    if len(url) > 2048:
        return None
    try:
        parsed = urlparse(url)
    except ValueError:
        return None
    if parsed.scheme not in ("http", "https") or not parsed.hostname:
        return None
    try:
        infos = socket.getaddrinfo(parsed.hostname, None)
    except socket.gaierror:
        return url  # let yt-dlp surface the real network error
    for _fam, _type, _proto, _canon, sockaddr in infos:
        try:
            ip = ipaddress.ip_address(sockaddr[0])
        except ValueError:
            continue
        if (ip.is_private or ip.is_loopback or ip.is_link_local
                or ip.is_reserved or ip.is_multicast or ip.is_unspecified):
            return None
    return url


@app.get("/")
def index():
    return send_file(BASE_DIR / "index.html")


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "ffmpeg": HAS_FFMPEG,
                    "max_filesize_mb": MAX_FILESIZE_MB})


@app.post("/api/info")
def api_info():
    payload = request.get_json(silent=True) or {}
    url = valid_url(payload.get("url"))
    if not url:
        return jsonify({"error": {"code": "bad_url", "message": MESSAGES["bad_url"]}}), 400
    try:
        info = extract_info(url)
    except AppError as exc:
        return jsonify({"error": {"code": exc.code,
                                  "message": MESSAGES.get(exc.code, MESSAGES["unknown"])}}), 422
    options = build_options(info)
    if not options:
        return jsonify({"error": {"code": "unavailable",
                                  "message": MESSAGES["unavailable"]}}), 422
    duration = info.get("duration")
    return jsonify({
        "title": info.get("title") or "فيديو",
        "thumbnail": info.get("thumbnail"),
        "duration": duration,
        "duration_label": fmt_duration(duration),
        "uploader": info.get("uploader") or info.get("channel"),
        "extractor": info.get("extractor_key") or info.get("extractor"),
        "webpage_url": info.get("webpage_url") or url,
        "options": public_options(options),
    })


@app.post("/api/jobs")
def api_new_job():
    payload = request.get_json(silent=True) or {}
    url = valid_url(payload.get("url"))
    option = payload.get("option")
    if not url:
        return jsonify({"error": {"code": "bad_url", "message": MESSAGES["bad_url"]}}), 400
    if not isinstance(option, str) or not option:
        return jsonify({"error": {"code": "no_option",
                                  "message": MESSAGES["no_option"]}}), 400
    jid = uuid.uuid4().hex[:16]
    job = {"id": jid, "url": url, "option": option, "status": "queued",
           "progress": 0.0, "speed": None, "eta": None, "filename": None,
           "size": None, "error": None, "path": None, "dir": None,
           "created": time.time()}
    with JOBS_LOCK:
        JOBS[jid] = job
    threading.Thread(target=run_job, args=(jid,), daemon=True).start()
    return jsonify(job_public(job)), 202


@app.get("/api/jobs/<job_id>")
def api_job(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify({"error": {"code": "not_found", "message": "انتهت صلاحية الطلب."}}), 404
    return jsonify(job_public(job))


@app.get("/api/jobs/<job_id>/file")
def api_job_file(job_id):
    job = JOBS.get(job_id)
    if not job or job["status"] != "ready" or not job.get("path"):
        return jsonify({"error": {"code": "not_ready",
                                  "message": "الملف غير جاهز بعد."}}), 409
    path = job["path"]
    if not Path(path).is_file():
        return jsonify({"error": {"code": "gone",
                                  "message": "انتهت صلاحية الملف، أعد المحاولة."}}), 410

    filename = job["filename"] or Path(path).name
    size = Path(path).stat().st_size

    def generate():
        # Stream from disk in small chunks, then drop the file and the job.
        try:
            with open(path, "rb") as fh:
                while True:
                    chunk = fh.read(256 * 1024)
                    if not chunk:
                        break
                    yield chunk
        finally:
            shutil.rmtree(job.get("dir") or "", ignore_errors=True)
            with JOBS_LOCK:
                JOBS.pop(job_id, None)

    ascii_name = filename.encode("ascii", "ignore").decode().strip() or "video"
    response = Response(stream_with_context(generate()),
                        mimetype="application/octet-stream")
    response.headers["Content-Length"] = str(size)
    response.headers["Content-Disposition"] = (
        'attachment; filename="%s"; filename*=UTF-8\'\'%s' % (ascii_name, quote(filename))
    )
    response.headers["Cache-Control"] = "no-store"
    return response


EMOJI_RE = re.compile(
    "[\U0001F000-\U0001FAFF\U00002600-\U000027BF\U0001F1E6-\U0001F1FF\uFE0F\u200D]+"
)
BAD_CHARS_RE = re.compile(r'[\\/:*?"<>|#]+')


def clean_filename(title, ext, fallback="video"):
    name = EMOJI_RE.sub("", title or "")
    name = BAD_CHARS_RE.sub(" ", name)
    name = re.sub(r"\s+", " ", name).strip(" ._-")
    if len(name) > 80:
        name = name[:80].rsplit(" ", 1)[0].rstrip(" ._-")
    return "%s.%s" % (name or fallback, ext)


def fmt_duration(seconds):
    if not seconds:
        return None
    seconds = int(seconds)
    h, rem = divmod(seconds, 3600)
    m, s = divmod(rem, 60)
    return "%d:%02d:%02d" % (h, m, s) if h else "%d:%02d" % (m, s)


if __name__ == "__main__":
    log.info("starting on port %s (ffmpeg=%s, max %s MB)", PORT, HAS_FFMPEG, MAX_FILESIZE_MB)
    app.run(host="0.0.0.0", port=PORT, threaded=True)
