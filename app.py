#!/usr/bin/env python3
"""Video Downloader - paste a link, pick a quality, get a file.

A single-file Flask app around yt-dlp. No accounts, no database, no paid
services. Downloads run in background threads so the page can show progress.

Run it with:  python app.py     (then open http://127.0.0.1:8080)
"""

from __future__ import annotations

import ipaddress
import os
import re
import shutil
import socket
import threading
import time
import uuid
from pathlib import Path
from urllib.parse import urlparse

import yt_dlp
from flask import Flask, abort, jsonify, render_template, request, send_file

APP_DIR = Path(__file__).resolve().parent


def _env_int(name: str, default: int) -> int:
    try:
        return int(str(os.environ.get(name, default)).strip())
    except ValueError:
        return default


# --- settings (all overridable with environment variables) -------------------
DOWNLOAD_DIR = Path(os.environ.get("DOWNLOAD_DIR") or APP_DIR / "downloads")
MAX_FILESIZE_MB = _env_int("MAX_FILESIZE_MB", 2048)
MAX_BYTES = MAX_FILESIZE_MB * 1024 * 1024
MAX_CONCURRENT = max(1, _env_int("MAX_CONCURRENT_DOWNLOADS", 2))
FILE_TTL_MINUTES = max(1, _env_int("FILE_TTL_MINUTES", 60))
KEEP_JOBS = 200
COOKIES_FILE = os.environ.get("COOKIES_FILE", "").strip()
PROXY_URL = os.environ.get("PROXY_URL", "").strip()
JS_RUNTIMES = os.environ.get("YTDLP_JS_RUNTIMES", "auto").strip().lower()
REMOTE_COMPONENTS = os.environ.get("YTDLP_REMOTE_COMPONENTS", "").strip()
HOST = os.environ.get("HOST", "0.0.0.0")
PORT = _env_int("PORT", 8080)

# yt-dlp format strings. "bv*+ba" = best video + best audio, merged into one
# file. The height<=N variants fall back to a single pre-muxed stream when the
# site has nothing better.
QUALITIES = {
    "best": {"label": "Best available", "format": "bv*+ba/b"},
    "1080": {"label": "1080p", "format": "bv*[height<=1080]+ba/b[height<=1080]"},
    "720": {"label": "720p", "format": "bv*[height<=720]+ba/b[height<=720]"},
    "480": {"label": "480p", "format": "bv*[height<=480]+ba/b[height<=480]"},
    "audio": {"label": "Audio only (MP3)", "format": "ba/b"},
}

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 16 * 1024  # requests are tiny JSON bodies

# --- job bookkeeping --------------------------------------------------------
JOBS: dict[str, "Job"] = {}
JOBS_LOCK = threading.Lock()
ACTIVE = {"count": 0}


class Job:
    """One download: its state, its progress and its output file."""

    def __init__(self, url: str, quality: str) -> None:
        self.id = uuid.uuid4().hex[:12]
        self.url = url
        self.quality = quality
        self.status = "queued"  # queued | running | done | error
        self.stage = "Queued"
        self.percent = 0.0
        self.speed = ""
        self.eta = ""
        self.title = ""
        self.uploader = ""
        self.thumbnail = ""
        self.duration: int | None = None
        self.filename = ""
        self.filesize = 0
        self.error = ""
        self.detail = ""
        self.dir = DOWNLOAD_DIR / self.id
        self.file_path: Path | None = None
        self.created_at = time.time()
        self.updated_at = self.created_at
        self.log: list[str] = []

    def update(self, **fields) -> None:
        for key, value in fields.items():
            setattr(self, key, value)
        self.updated_at = time.time()

    def as_dict(self) -> dict:
        return {
            "id": self.id,
            "url": self.url,
            "quality": self.quality,
            "quality_label": QUALITIES.get(self.quality, {}).get("label", self.quality),
            "status": self.status,
            "stage": self.stage,
            "percent": round(self.percent, 1),
            "speed": self.speed,
            "eta": self.eta,
            "title": self.title,
            "uploader": self.uploader,
            "thumbnail": self.thumbnail,
            "duration": self.duration,
            "filename": self.filename,
            "filesize": self.filesize,
            "error": self.error,
            "detail": self.detail,
        }


class TooLarge(Exception):
    """Raised when a finished file is bigger than MAX_FILESIZE_MB."""


class JobLogger:
    """Keeps yt-dlp's warnings and errors so a failure can be explained."""

    def __init__(self, job: Job) -> None:
        self.job = job

    def _add(self, msg: str) -> None:
        text = str(msg).strip()
        if not text:
            return
        self.job.log.append(text)
        del self.job.log[:-20]

    def debug(self, msg: str) -> None:
        # yt-dlp sends ordinary progress/status lines through debug().
        if not str(msg).startswith("[debug]"):
            self._add(msg)

    def info(self, msg: str) -> None:
        self._add(msg)

    def warning(self, msg: str) -> None:
        self._add(msg)

    def error(self, msg: str) -> None:
        self._add(msg)


# --- small helpers ----------------------------------------------------------
def human_bytes(num: float | None) -> str:
    if not num:
        return ""
    value = float(num)
    for unit in ("B", "KB", "MB", "GB"):
        if value < 1024 or unit == "GB":
            return f"{value:.0f} {unit}" if unit == "B" else f"{value:.1f} {unit}"
        value /= 1024
    return ""


def human_eta(seconds: float | None) -> str:
    if seconds is None:
        return ""
    seconds = int(seconds)
    if seconds < 60:
        return f"{seconds}s left"
    if seconds < 3600:
        return f"{seconds // 60}m {seconds % 60:02d}s left"
    return f"{seconds // 3600}h {(seconds % 3600) // 60:02d}m left"


def js_runtimes() -> dict:
    """Which JavaScript runtime yt-dlp may use (helps YouTube's format list).

    "auto" means: use deno and/or node when they are installed, otherwise none.
    Set YTDLP_JS_RUNTIMES=none to disable, or a comma list to pin one.
    """
    if JS_RUNTIMES in ("", "none", "off", "0"):
        return {}
    wanted = ["deno", "node"] if JS_RUNTIMES == "auto" else [p.strip() for p in JS_RUNTIMES.split(",")]
    return {name: {} for name in wanted if name and shutil.which(name)}


def validate_url(raw: str) -> str:
    """Accept only http(s) links that do not point at this machine or the LAN."""
    url = (raw or "").strip()
    if not url:
        raise ValueError("Paste a video link first.")
    if len(url) > 2000:
        raise ValueError("That link is too long.")
    if not re.match(r"^https?://", url, re.I):
        raise ValueError("The link needs to start with http:// or https://")
    host = urlparse(url).hostname
    if not host:
        raise ValueError("That link does not have a host name.")
    try:
        addresses = {info[4][0] for info in socket.getaddrinfo(host, None)}
    except OSError:
        return url  # DNS trouble: let yt-dlp report it with a clear message
    for address in addresses:
        try:
            ip = ipaddress.ip_address(address)
        except ValueError:
            continue
        if ip.is_private or ip.is_loopback or ip.is_link_local or ip.is_reserved or ip.is_unspecified:
            raise ValueError("That link points to a private or local address, which this app will not fetch.")
    return url


def friendly_error(exc: Exception) -> str:
    """Turn yt-dlp's error text into one sentence a person can act on."""
    text = str(exc).lower()
    rules = [
        ("max-filesize", f"This video is larger than the {MAX_FILESIZE_MB} MB limit set on this server."),
        ("empty media response", "Instagram returned nothing for that post. It is private, deleted, or needs a signed-in session (see COOKIES_FILE)."),
        ("unexpected response from webpage request", "That site returned an unexpected response. It often blocks server IPs; a newer yt-dlp, cookies or a proxy usually helps."),
        ("no video could be found", "That post does not contain a video."),
        ("this post is not available", "That post is not available. It may be private or deleted."),
        ("private video", "This video is private, so it cannot be downloaded."),
        ("this video is private", "This video is private, so it cannot be downloaded."),
        ("confirm your age", "This video is age-restricted. It needs cookies from a signed-in account (see COOKIES_FILE in the README)."),
        ("inappropriate for some users", "This video is age-restricted. It needs cookies from a signed-in account (see COOKIES_FILE in the README)."),
        ("sign in to confirm", "The site wants a signed-in session. Add cookies from your browser (see COOKIES_FILE in the README)."),
        ("not a bot", "The site is asking for a human check. That usually means it is blocking this server's IP; cookies from a signed-in browser help (COOKIES_FILE)."),
        ("only works when logged-in", "This site needs a logged-in session for that video. Add cookies from your browser (see COOKIES_FILE in the README)."),
        ("login required", "This site needs a logged-in session for that video. Add cookies from your browser (see COOKIES_FILE in the README)."),
        ("registered users", "This video is only available to signed-in users. Add cookies from your browser (see COOKIES_FILE in the README)."),
        ("not available in your country", "This video is region-locked and not available from this server's location."),
        ("geo restricted", "This video is region-locked and not available from this server's location."),
        ("requested format is not available", "That quality is not available for this video. Try \"Best available\"."),
        ("unsupported url", "That link is not supported by yt-dlp."),
        ("is not a valid url", "That does not look like a valid link."),
        ("http error 429", "The site is rate-limiting this server. Wait a few minutes and try again."),
        ("http error 403", "The site refused the request (403). It is probably blocking this server's IP, or the link needs a fresh session."),
        ("http error 404", "The site says that video does not exist (404)."),
        ("timed out", "The connection to the site timed out. Try again."),
        ("unable to download webpage", "Could not reach that page. Check the link and this server's internet connection."),
        ("video unavailable", "The video is unavailable: it may have been removed, made private, or blocked here."),
        ("this video is unavailable", "The video is unavailable: it may have been removed, made private, or blocked here."),
        ("no video formats found", "No downloadable video was found on that page."),
        ("ffmpeg", "ffmpeg is missing or failed. Install ffmpeg to merge video and audio (see the README)."),
    ]
    for needle, message in rules:
        if needle in text:
            return message
    # Unknown failure: keep yt-dlp's own words, minus links and bug-report noise.
    lines = [line.strip() for line in str(exc).replace("ERROR: ", "").splitlines() if line.strip()]
    tail = lines[-1] if lines else "The download failed."
    tail = re.sub(r"https?://\S+", "", tail)
    tail = re.sub(r"\s*(Please report this issue|Confirm you are on the latest version).*$", "", tail, flags=re.I)
    tail = re.sub(r"\s+", " ", tail).strip(" :")
    return (tail[:280] or "The download failed.")


def short_detail(exc: Exception, job: Job) -> str:
    parts = [str(exc).strip()]
    if job.log:
        parts.append(job.log[-1])
    return "\n".join(p for p in parts if p)[:1200]


# --- progress reporting -----------------------------------------------------
def progress_hook(job: Job):
    state = {"stream": 0}

    def hook(data: dict) -> None:
        info = data.get("info_dict") or {}
        if not job.title:
            job.update(
                title=info.get("title") or "",
                uploader=info.get("uploader") or info.get("channel") or "",
                thumbnail=info.get("thumbnail") or "",
                duration=info.get("duration"),
            )
        if data.get("status") == "downloading":
            # One stream (pre-muxed file) or two (video then audio, merged later).
            parts = info.get("requested_formats") or [info]
            count = max(1, len(parts))
            index = min(state["stream"], count - 1)
            total = data.get("total_bytes") or data.get("total_bytes_estimate") or 0
            done = data.get("downloaded_bytes") or 0
            # Some streams (HLS) only reveal their size as they go, so stop here
            # as well as in the pre-flight size check.
            if max(total, done) > MAX_BYTES:
                raise TooLarge(f"File is larger than max-filesize ({human_bytes(max(total, done))} > {MAX_FILESIZE_MB} MB)")
            fraction = (done / total) if total else 0.0
            percent = ((index + fraction) / count) * 100
            stage = "Downloading video" if count == 2 and index == 0 else "Downloading audio" if count == 2 else "Downloading"
            job.update(
                status="running",
                stage=stage,
                percent=max(job.percent, min(percent, 99.0)),
                speed=f"{human_bytes(data.get('speed'))}/s" if data.get("speed") else "",
                eta=human_eta(data.get("eta")),
            )
        elif data.get("status") == "finished":
            state["stream"] += 1
            job.update(stage="Finishing", speed="", eta="", percent=min(99.0, job.percent))

    return hook


def postprocessor_hook(job: Job):
    labels = {
        "Merger": "Merging video and audio",
        "ExtractAudio": "Converting to MP3",
        "MoveFiles": "Saving file",
        "FFmpegVideoRemuxer": "Repackaging file",
    }

    def hook(data: dict) -> None:
        name = (data.get("postprocessor") or "").split("+")[0]
        label = labels.get(name, name.replace("FFmpeg", "") or "Processing")
        if data.get("status") == "started":
            job.update(stage=label)
        elif data.get("status") == "finished":
            job.update(stage="Saving file")

    return hook


# --- the actual download ----------------------------------------------------
def size_guard(info: dict, *, incomplete: bool = False):
    """Reject a download before it starts if the chosen file is over the limit.

    Returning a string makes yt-dlp stop with that reason. This runs after
    format selection, so it never quietly downgrades to a smaller or
    audio-only format.
    """
    if incomplete:
        return None
    size = info.get("filesize") or info.get("filesize_approx") or 0
    if not size:
        parts = info.get("requested_formats") or []
        size = sum((p.get("filesize") or p.get("filesize_approx") or 0) for p in parts)
    if size and size > MAX_BYTES:
        return f"File is larger than max-filesize ({human_bytes(size)} > {MAX_FILESIZE_MB} MB)"
    return None


def build_options(job: Job) -> dict:
    options = {
        "format": QUALITIES[job.quality]["format"],
        "outtmpl": {"default": str(job.dir / "%(title).120B [%(id)s].%(ext)s")},
        "noplaylist": True,
        "windowsfilenames": True,
        "merge_output_format": "mp4/mkv",
        "match_filter": size_guard,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "socket_timeout": 30,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "cachedir": False,
        "logger": JobLogger(job),
        "progress_hooks": [progress_hook(job)],
        "postprocessor_hooks": [postprocessor_hook(job)],
        "js_runtimes": js_runtimes(),
    }
    if REMOTE_COMPONENTS:
        options["remote_components"] = {part.strip() for part in REMOTE_COMPONENTS.split(",") if part.strip()}
    if job.quality == "audio":
        options["postprocessors"] = [
            {"key": "FFmpegExtractAudio", "preferredcodec": "mp3", "preferredquality": "192"}
        ]
    if COOKIES_FILE and Path(COOKIES_FILE).is_file():
        options["cookiefile"] = COOKIES_FILE
    if PROXY_URL:
        options["proxy"] = PROXY_URL
    return options


def pick_output(folder: Path) -> Path | None:
    """The finished file is the newest real file in the job folder."""
    if not folder.is_dir():
        return None
    files = [p for p in folder.iterdir() if p.is_file() and p.suffix not in (".part", ".ytdl", ".temp")]
    if not files:
        return None
    return max(files, key=lambda p: p.stat().st_mtime)


def run_job(job: Job) -> None:
    try:
        job.update(status="running", stage="Looking up the video")
        with yt_dlp.YoutubeDL(build_options(job)) as ydl:
            info = ydl.extract_info(job.url, download=True)
            if info is None:
                raise RuntimeError("yt-dlp returned nothing for that link.")
            job.update(
                title=info.get("title") or job.title,
                uploader=info.get("uploader") or info.get("channel") or job.uploader,
                thumbnail=info.get("thumbnail") or job.thumbnail,
                duration=info.get("duration") or job.duration,
            )
        path = pick_output(job.dir)
        if path is None:
            # yt-dlp can skip a download without raising (e.g. the size guard).
            reason = job.log[-1] if job.log else ""
            raise RuntimeError(reason or "The download finished but no file was written.")
        size = path.stat().st_size
        if size > MAX_BYTES:
            path.unlink(missing_ok=True)
            raise TooLarge(f"File is larger than max-filesize ({MAX_FILESIZE_MB} MB)")
        job.update(
            status="done",
            stage="Ready",
            percent=100.0,
            speed="",
            eta="",
            filename=path.name,
            filesize=size,
            file_path=path,
        )
    except Exception as exc:  # every failure becomes a readable message
        job.update(status="error", stage="Failed", error=friendly_error(exc), detail=short_detail(exc, job))
        shutil.rmtree(job.dir, ignore_errors=True)  # leave no half-finished files behind
    finally:
        with JOBS_LOCK:
            ACTIVE["count"] = max(0, ACTIVE["count"] - 1)


def trim_jobs() -> None:
    """Keep the in-memory job list bounded (oldest finished jobs go first)."""
    if len(JOBS) <= KEEP_JOBS:
        return
    finished = sorted(
        (j for j in JOBS.values() if j.status in ("done", "error")),
        key=lambda j: j.updated_at,
    )
    for job in finished[: len(JOBS) - KEEP_JOBS]:
        JOBS.pop(job.id, None)


def cleanup_loop() -> None:
    """Delete finished downloads (and their folders) after FILE_TTL_MINUTES."""
    while True:
        time.sleep(60)
        cutoff = time.time() - FILE_TTL_MINUTES * 60
        with JOBS_LOCK:
            stale = [j for j in JOBS.values() if j.updated_at < cutoff and j.status in ("done", "error")]
            for job in stale:
                JOBS.pop(job.id, None)
        for job in stale:
            shutil.rmtree(job.dir, ignore_errors=True)


# --- routes -----------------------------------------------------------------
@app.get("/")
def index():
    return render_template(
        "index.html",
        qualities=QUALITIES,
        max_size=MAX_FILESIZE_MB,
        max_concurrent=MAX_CONCURRENT,
        ttl=FILE_TTL_MINUTES,
    )


@app.get("/api/health")
def health():
    return jsonify({"ok": True, "yt_dlp": yt_dlp.version.__version__, "active": ACTIVE["count"]})


@app.post("/api/download")
def api_download():
    payload = request.get_json(silent=True) or request.form
    try:
        url = validate_url(payload.get("url", ""))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    quality = str(payload.get("quality") or "best").strip()
    if quality not in QUALITIES:
        return jsonify({"error": "Unknown quality option."}), 400

    with JOBS_LOCK:
        if ACTIVE["count"] >= MAX_CONCURRENT:
            return jsonify({
                "error": f"This server is already downloading {MAX_CONCURRENT} video{'s' if MAX_CONCURRENT != 1 else ''}. "
                         "Try again when one finishes."
            }), 429
        job = Job(url, quality)
        JOBS[job.id] = job
        ACTIVE["count"] += 1
        trim_jobs()

    job.dir.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=run_job, args=(job,), daemon=True).start()
    return jsonify({"job": job.as_dict()}), 202


@app.get("/api/jobs/<job_id>")
def api_job(job_id: str):
    job = JOBS.get(job_id)
    if job is None:
        return jsonify({"error": "That download is no longer on this server."}), 404
    return jsonify({"job": job.as_dict()})


@app.get("/api/jobs/<job_id>/file")
def api_file(job_id: str):
    job = JOBS.get(job_id)
    if job is None:
        abort(404)
    if job.status != "done" or job.file_path is None or not Path(job.file_path).is_file():
        return jsonify({"error": "That file is not ready."}), 409
    return send_file(job.file_path, as_attachment=True, download_name=job.filename, max_age=0)


def main() -> None:
    DOWNLOAD_DIR.mkdir(parents=True, exist_ok=True)
    threading.Thread(target=cleanup_loop, daemon=True).start()
    print(f"Video Downloader on http://{HOST}:{PORT}  (files: {DOWNLOAD_DIR}, max {MAX_FILESIZE_MB} MB)")
    try:
        from waitress import serve

        serve(app, host=HOST, port=PORT, threads=8, channel_timeout=120)
    except ImportError:
        app.run(host=HOST, port=PORT, threaded=True)


if __name__ == "__main__":
    main()
