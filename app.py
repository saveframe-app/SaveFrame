"""
SaveFrame - all-in-one social media video & music downloader.

Paste a link (Instagram Reels, TikTok, YouTube Shorts, Facebook, X/Twitter,
Reddit, Pinterest, Vimeo, Spotify tracks, ...) and save the video in up to
16K, extract MP3 audio, or download a song. Powered by yt-dlp + ffmpeg.

Production notes
----------------
Environment variables (all optional):
  HOST / PORT            bind address (default 127.0.0.1:5000)
  TRUST_PROXY=1          honour X-Forwarded-For / X-Forwarded-Proto
  MAX_CONCURRENT_JOBS    global job cap (default 3)
  MAX_JOBS_PER_IP        per-client job cap (default 2)
  MAX_FILESIZE           yt-dlp download cap (default 2G)
  JOB_TIMEOUT            seconds before a stuck job is killed (default 900)
  RATE_INFO_LIMIT        metadata requests per minute per IP (default 40)
  RATE_DOWNLOAD_LIMIT    downloads per 10 minutes per IP (default 10)
  ALLOW_PRIVATE_URLS=1   disable the SSRF guard (local development only)
  COOKIES_B64            base64 of a cookies.txt file, for hosted deploys
"""

import base64
import ipaddress
import json
import os
import re
import shutil
import socket
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
import urllib.request
import uuid
import webbrowser
from collections import deque

from flask import (Flask, Response, abort, jsonify, render_template, request,
                   send_file)
from werkzeug.middleware.proxy_fix import ProxyFix

BASE_DIR = os.path.dirname(os.path.abspath(__file__))
DOWNLOAD_DIR = os.path.join(BASE_DIR, "downloads")
os.makedirs(DOWNLOAD_DIR, exist_ok=True)


def env_int(name, default):
    try:
        return int(os.getenv(name, str(default)))
    except ValueError:
        return default


HOST = os.getenv("HOST", "127.0.0.1")
PORT = env_int("PORT", 5000)
TRUST_PROXY = os.getenv("TRUST_PROXY", "0") == "1"
MAX_CONCURRENT_JOBS = env_int("MAX_CONCURRENT_JOBS", 3)
MAX_JOBS_PER_IP = env_int("MAX_JOBS_PER_IP", 2)
MAX_FILESIZE = os.getenv("MAX_FILESIZE", "2G")
JOB_TIMEOUT = env_int("JOB_TIMEOUT", 900)
RATE_INFO_LIMIT = env_int("RATE_INFO_LIMIT", 40)
RATE_INFO_WINDOW = 60
RATE_DL_LIMIT = env_int("RATE_DOWNLOAD_LIMIT", 10)
RATE_DL_WINDOW = 600
ALLOW_PRIVATE_URLS = os.getenv("ALLOW_PRIVATE_URLS", "0") == "1"
BRAND = "SaveFrame"

UA = ("Mozilla/5.0 (Windows NT 10.0; Win64; x64) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/126.0.0.0 Safari/537.36")

app = Flask(__name__)
app.config["MAX_CONTENT_LENGTH"] = 2 * 1024 * 1024

if TRUST_PROXY:
    app.wsgi_app = ProxyFix(app.wsgi_app, x_for=1, x_proto=1, x_host=1)

# ---------------------------------------------------------------------------
# Cookies (file locally, base64 env on hosted deploys)
# ---------------------------------------------------------------------------


def cookies_path():
    b64 = os.getenv("COOKIES_B64")
    if b64:
        path = os.path.join(tempfile.gettempdir(), "saveframe-cookies.txt")
        if not os.path.exists(path):
            try:
                with open(path, "wb") as fh:
                    fh.write(base64.b64decode(b64))
            except Exception:  # noqa: BLE001
                return None
        return path
    local = os.path.join(BASE_DIR, "cookies.txt")
    return local if os.path.exists(local) else None


# ---------------------------------------------------------------------------
# Client IP + rate limiting
# ---------------------------------------------------------------------------

_buckets = {}
_buckets_lock = threading.Lock()


def client_ip():
    addr = request.remote_addr or "0.0.0.0"
    if TRUST_PROXY:
        xff = request.headers.get("X-Forwarded-For", "")
        if xff:
            addr = xff.split(",")[0].strip()
    return addr


def rate_limited(kind):
    """Return (limited, retry_after)."""
    limit, window = (RATE_INFO_LIMIT, RATE_INFO_WINDOW) if kind == "info" \
        else (RATE_DL_LIMIT, RATE_DL_WINDOW)
    key = (client_ip(), kind)
    now = time.time()
    with _buckets_lock:
        dq = _buckets.setdefault(key, deque())
        while dq and now - dq[0] > window:
            dq.popleft()
        if len(dq) >= limit:
            return True, max(1, int(window - (now - dq[0])))
        dq.append(now)
    return False, 0


@app.before_request
def prune_buckets():
    if len(_buckets) > 5000:
        cutoff = time.time() - RATE_DL_WINDOW
        with _buckets_lock:
            for key in [k for k, dq in _buckets.items() if not dq or dq[-1] < cutoff]:
                _buckets.pop(key, None)


# ---------------------------------------------------------------------------
# URL validation (http/https + SSRF guard)
# ---------------------------------------------------------------------------


def parse_url(url):
    try:
        return urllib.parse.urlparse(url)
    except ValueError:
        return None


def is_safe_url(url):
    p = parse_url(url)
    return bool(p and p.scheme in ("http", "https") and p.netloc)


def host_is_public(host):
    if ALLOW_PRIVATE_URLS:
        return True
    if not host:
        return False
    try:
        infos = socket.getaddrinfo(host, None)
    except socket.gaierror:
        return False
    if not infos:
        return False
    for info in infos:
        try:
            ip = ipaddress.ip_address(info[4][0])
        except ValueError:
            return False
        if not ip.is_global:
            return False
    return True


def url_allowed(url):
    if not is_safe_url(url):
        return False
    return host_is_public(parse_url(url).hostname)


# ---------------------------------------------------------------------------
# yt-dlp helpers
# ---------------------------------------------------------------------------


def ytdlp_base():
    if getattr(sys, "frozen", False):
        return [sys.executable]
    try:
        import yt_dlp  # noqa: F401
        return [sys.executable, "-m", "yt_dlp"]
    except ImportError:
        return ["yt-dlp"]


def ytdlp_args():
    args = [
        "--no-playlist",
        "--no-warnings",
        "--no-color",
        "--socket-timeout", "20",
        "--retries", "3",
        "--concurrent-fragments", "4",
        "--max-filesize", MAX_FILESIZE,
    ]
    ck = cookies_path()
    if ck:
        args += ["--cookies", ck]
    return args


def run_ytdlp(args, timeout=120):
    cmd = ytdlp_base() + ytdlp_args() + args
    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    proc = subprocess.run(
        cmd,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        creationflags=creationflags,
    )
    return proc.returncode, proc.stdout, proc.stderr


def clean_error(text):
    lines = [l.strip() for l in (text or "").splitlines() if l.strip()]
    errors = [l for l in lines if l.startswith("ERROR")]
    msg = errors[-1] if errors else (lines[-1] if lines else "Unknown error")
    msg = re.sub(r"^ERROR:\s*", "", msg)
    msg = re.sub(r"\x1b\[[0-9;]*m", "", msg)
    return msg[:400]


def safe_filename(name, limit=120):
    name = re.sub(r'[\\/:*?"<>|\r\n\t]+', " ", name)
    name = re.sub(r"\s+", " ", name).strip(" .")
    return name[:limit] or "audio"


# ---------------------------------------------------------------------------
# Spotify (metadata via the public embed, audio via a matching source)
# ---------------------------------------------------------------------------


def is_spotify(url):
    host = (parse_url(url).hostname or "").lower() if parse_url(url) else ""
    return host == "spotify.com" or host.endswith(".spotify.com")


def _fetch_json(url):
    req = urllib.request.Request(url, headers={"User-Agent": UA})
    with urllib.request.urlopen(req, timeout=20) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def _spotify_entity(track_id):
    page = f"https://open.spotify.com/embed/track/{track_id}"
    req = urllib.request.Request(page, headers={
        "User-Agent": UA,
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urllib.request.urlopen(req, timeout=20) as r:
        html = r.read().decode("utf-8", "replace")
    m = re.search(r'<script id="__NEXT_DATA__" type="application/json">(.*?)</script>',
                  html, re.S)
    if not m:
        return None
    data = json.loads(m.group(1))
    return (data.get("props", {}).get("pageProps", {})
            .get("state", {}).get("data", {}).get("entity"))


def spotify_track(url):
    if url.startswith("spotify:"):
        parts = url.split(":")
        if len(parts) >= 3 and parts[1] == "track":
            url = f"https://open.spotify.com/track/{parts[2]}"
    path = parse_url(url).path.strip("/")
    if not path.startswith("track/"):
        raise ValueError(
            "Spotify links must point to a single track (open.spotify.com/track/...)."
        )
    track_id = path.split("/")[1].split("?")[0]

    title, artist, thumb, duration = "", "", None, None
    try:
        entity = _spotify_entity(track_id)
    except Exception:  # noqa: BLE001
        entity = None

    if entity:
        title = (entity.get("title") or entity.get("name") or "").strip()
        artists = entity.get("artists") or []
        artist = ", ".join(a.get("name", "") for a in artists if a.get("name")).strip()
        images = ((entity.get("visualIdentity") or {}).get("image") or [])
        if images:
            thumb = max(images, key=lambda i: (i.get("maxWidth") or 0)).get("url")
        if entity.get("duration"):
            duration = int(entity["duration"] / 1000)

    if not title:
        api = "https://open.spotify.com/oembed?url=" + urllib.parse.quote(url, safe="")
        data = _fetch_json(api)
        title = (data.get("title") or "").strip()
        artist = (data.get("author_name") or "").strip()
        thumb = thumb or data.get("thumbnail_url")
        if not artist and " · " in title:
            title, artist = [p.strip() for p in title.split(" · ", 1)][::-1]

    if not title:
        raise ValueError("Could not read that Spotify track.")

    return {
        "title": title,
        "artist": artist or "Unknown artist",
        "thumbnail": thumb,
        "duration": duration,
        "url": url,
    }


# ---------------------------------------------------------------------------
# Pages
# ---------------------------------------------------------------------------

LOGO_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 64 64">
<defs><linearGradient id="g" x1="0" y1="0" x2="1" y2="1">
<stop offset="0" stop-color="#0fae6e"/><stop offset="1" stop-color="#45e08a"/>
</linearGradient></defs>
<rect width="64" height="64" rx="17" fill="url(#g)"/>
<path d="M20 24v-5h9M44 24v-5h-9M20 40v5h9M44 40v5h-9"
 stroke="#fff" stroke-width="4" stroke-linecap="round" fill="none"/>
<path d="M28 25.5l13 6.5-13 6.5z" fill="#fff"/></svg>"""

LEGAL = {
    "terms": {
        "slug": "terms",
        "title": "Terms of use",
        "intro": "By using SaveFrame you agree to these terms. If you do not agree, please stop using the service.",
        "sections": [
            ("What SaveFrame does",
             ["SaveFrame is a thin interface over yt-dlp and ffmpeg. It retrieves a media stream from a "
              "public link you provide and hands the file back to you. It does not host or index any third-party media."]),
            ("Your responsibility",
             ["Only download content you own or have permission to save. Respect the terms of service of the "
              "site you are downloading from and the rights of the people who made the content.",
              "You are responsible for how you use any file you obtain."]),
            ("Fair use of the server",
             ["Requests are rate limited and downloads are capped to keep the service usable for everyone. "
              "Automated scraping, bulk downloading or attempts to bypass these limits are not allowed."]),
            ("No warranty",
             ["The service is provided as is, without warranty of any kind. Downloads may fail when a platform "
              "changes, blocks the server or requires a login."]),
        ],
    },
    "privacy": {
        "slug": "privacy",
        "title": "Privacy policy",
        "intro": "SaveFrame is designed to need as little of your data as possible.",
        "sections": [
            ("What is collected",
             ["No accounts, email addresses or names are collected. Your IP address is held in memory for a short "
              "time only, to enforce rate limits, and is never written to disk."]),
            ("Files",
             ["Downloaded files are stored temporarily in a working folder and deleted as soon as they are served, "
              "or within one hour otherwise. They are never shared with third parties."]),
            ("Logs",
             ["The server keeps no analytics and no request history. Standard web-server error output may contain "
              "technical details but is not used for tracking."]),
            ("Third parties",
             ["When you submit a link, the server contacts that platform on your behalf. Their own privacy policies apply "
              "to that request."]),
        ],
    },
    "dmca": {
        "slug": "dmca",
        "title": "Copyright & takedown",
        "intro": "SaveFrame does not host media. It only fetches streams from links that visitors supply.",
        "sections": [
            ("If you believe content is being accessed unlawfully",
             ["Because no media is stored on this server, the content itself is hosted by the original platform. "
              "Takedown requests should normally go to that platform first.",
              "If you believe this service is being used to infringe your rights, submit a notice to the operator "
              "of this deployment with the link involved, proof of ownership and your own contact details. Reported "
              "links are blocked while a claim is reviewed."]),
            ("Response",
             ["Valid notices are actioned within seven days."]),
        ],
    },
}


@app.get("/")
def index():
    return render_template("index.html")


@app.get("/favicon.ico")
def favicon():
    return Response(LOGO_SVG, mimetype="image/svg+xml")


@app.get("/healthz")
def healthz():
    return jsonify(status="ok", service=BRAND)


@app.get("/robots.txt")
def robots():
    return Response("User-agent: *\nDisallow: /\n", mimetype="text/plain")


def legal_page(slug):
    page = LEGAL[slug]
    return render_template("legal.html", page=page, brand=BRAND)


@app.get("/terms")
def terms():
    return legal_page("terms")


@app.get("/privacy")
def privacy():
    return legal_page("privacy")


@app.get("/dmca")
def dmca():
    return legal_page("dmca")


# ---------------------------------------------------------------------------
# API: metadata
# ---------------------------------------------------------------------------


@app.post("/api/info")
def api_info():
    limited, retry = rate_limited("info")
    if limited:
        resp = jsonify(error="Too many requests. Give it a minute and try again.")
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry)
        return resp

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()[:2048]
    if not url:
        return jsonify(error="Paste a link first."), 400
    if url.startswith("spotify:"):
        pass
    elif not url_allowed(url):
        return jsonify(error="That link is not allowed or cannot be reached."), 400

    if is_spotify(url) or url.startswith("spotify:"):
        try:
            track = spotify_track(url)
        except Exception as exc:  # noqa: BLE001
            return jsonify(error=str(exc)), 422
        return jsonify({
            "kind": "audio",
            "platform": "Spotify",
            "title": track["title"],
            "uploader": track["artist"],
            "duration": track["duration"],
            "thumbnail": track["thumbnail"],
            "extractor": "Spotify",
            "webpage_url": track["url"],
            "heights": [],
            "search_query": f'{track["artist"]} {track["title"]}',
        })

    try:
        code, out, err = run_ytdlp(["-J", "--no-download", url], timeout=90)
    except subprocess.TimeoutExpired:
        return jsonify(error="The site took too long to respond. Try again."), 504
    except FileNotFoundError:
        return jsonify(error="yt-dlp is not installed on the server."), 500

    if code != 0 or not out.strip():
        return jsonify(error=clean_error(err) or "Could not read that link."), 422

    try:
        info = json.loads(out)
    except json.JSONDecodeError:
        return jsonify(error="Could not parse the site response."), 502

    if info.get("_type") == "playlist" and info.get("entries"):
        info = next((e for e in info["entries"] if e), info)

    heights = set()
    for f in info.get("formats") or []:
        h = f.get("height")
        if h and f.get("vcodec") not in (None, "none"):
            heights.add(int(h))

    durations = info.get("duration") or 0
    thumbs = info.get("thumbnails") or []
    thumb = info.get("thumbnail")
    if not thumb and thumbs:
        thumb = sorted(thumbs, key=lambda t: (t.get("preference") or 0,
                                              t.get("width") or 0))[-1].get("url")

    return jsonify({
        "kind": "video",
        "platform": (info.get("extractor_key") or info.get("extractor") or "").replace("Generic", "Web"),
        "title": info.get("title") or info.get("description") or "Untitled",
        "uploader": info.get("uploader") or info.get("channel") or info.get("uploader_id") or "",
        "duration": int(durations) if durations else None,
        "thumbnail": thumb,
        "extractor": info.get("extractor_key") or info.get("extractor") or "",
        "webpage_url": info.get("webpage_url") or url,
        "heights": sorted(heights, reverse=True),
    })


@app.get("/api/thumb")
def api_thumb():
    target = request.args.get("u", "")
    if not url_allowed(target):
        abort(400)
    try:
        req = urllib.request.Request(target, headers={
            "User-Agent": UA,
            "Referer": "https://open.spotify.com/",
            "Accept": "image/avif,image/webp,image/apng,image/*,*/*;q=0.8",
        })
        with urllib.request.urlopen(req, timeout=20) as r:
            body = r.read(6 * 1024 * 1024)
            ctype = r.headers.get("Content-Type", "image/jpeg")
    except Exception:  # noqa: BLE001
        abort(502)
    return Response(body, mimetype=ctype,
                    headers={"Cache-Control": "public, max-age=3600"})


# ---------------------------------------------------------------------------
# Jobs
# ---------------------------------------------------------------------------

JOBS = {}
JOBS_LOCK = threading.Lock()

MP4 = ["--merge-output-format", "mp4"]

MODES = {
    "best": ("bv*+ba/b", MP4),
    "16k": ("bv*[height<=8640]+ba/b[height<=8640]/b", MP4),
    "8k": ("bv*[height<=4320]+ba/b[height<=4320]/b", MP4),
    "4k": ("bv*[height<=2160]+ba/b[height<=2160]/b", MP4),
    "2k": ("bv*[height<=1440]+ba/b[height<=1440]/b", MP4),
    "1080": ("bv*[height<=1080]+ba/b[height<=1080]/b", MP4),
    "720": ("bv*[height<=720]+ba/b[height<=720]/b", MP4),
    "480": ("bv*[height<=480]+ba/b[height<=480]/b", MP4),
    "360": ("bv*[height<=360]+ba/b[height<=360]/b", MP4),
    "mp3": ("ba/b", ["-x", "--audio-format", "mp3", "--audio-quality", "0"]),
    "m4a": ("ba/b", ["-x", "--audio-format", "m4a", "--audio-quality", "0"]),
}

PROGRESS_RE = re.compile(r"\[download\]\s+(\d+(?:\.\d+)?)%")


def job_public(job):
    return {
        "id": job["id"],
        "status": job["status"],
        "percent": round(job["percent"], 1),
        "speed": job["speed"],
        "eta": job["eta"],
        "title": job["title"],
        "filename": job["filename"],
        "size": job["size"],
        "error": job["error"],
        "mode": job["mode"],
    }


def run_job(job_id):
    job = JOBS[job_id]
    outdir = job["dir"]
    fmt, extra = MODES[job["mode"]]

    if job["query"]:
        target = "ytsearch1:" + job["query"]
        name_stem = safe_filename(job["outname"] or job["title"] or "audio")
        tmpl = os.path.join(outdir, name_stem + ".%(ext)s")
        extra = extra + ["--no-playlist"]
    else:
        target = job["url"]
        tmpl = os.path.join(outdir, "%(title).90B [%(id)s].%(ext)s")

    cmd = ytdlp_base() + ytdlp_args() + [
        "-f", fmt, *extra,
        "-o", tmpl,
        "--newline",
        target,
    ]

    creationflags = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0
    err_tail = []
    timed_out = {"value": False}
    proc = None
    try:
        proc = subprocess.Popen(
            cmd,
            stdout=subprocess.PIPE,
            stderr=subprocess.STDOUT,
            text=True,
            encoding="utf-8",
            errors="replace",
            creationflags=creationflags,
        )

        def kill():
            if proc and proc.poll() is None:
                timed_out["value"] = True
                try:
                    proc.kill()
                except Exception:  # noqa: BLE001
                    pass

        watchdog = threading.Timer(JOB_TIMEOUT, kill)
        watchdog.daemon = True
        watchdog.start()

        try:
            for line in proc.stdout:
                line = line.strip()
                if not line:
                    continue
                m = PROGRESS_RE.search(line)
                if m:
                    job["percent"] = min(float(m.group(1)), 100.0)
                    sp = re.search(r"at\s+(\S+/s)", line)
                    eta = re.search(r"ETA\s+(\S+)", line)
                    if sp:
                        job["speed"] = sp.group(1)
                    if eta:
                        job["eta"] = eta.group(1)
                elif line.startswith(("[Merger]", "[ExtractAudio]")):
                    job["percent"] = 99.0
                    job["speed"] = ""
                if line.startswith("ERROR"):
                    err_tail = (err_tail + [line])[-5:]
            proc.wait()
        finally:
            watchdog.cancel()

        if timed_out["value"]:
            raise RuntimeError(
                f"Download timed out after {JOB_TIMEOUT // 60} minutes."
            )
        if proc.returncode != 0:
            raise RuntimeError(clean_error("\n".join(err_tail)) or "Download failed.")

        files = [
            f for f in os.listdir(outdir)
            if os.path.isfile(os.path.join(outdir, f)) and not f.endswith((".part", ".ytdl"))
        ]
        if not files:
            raise RuntimeError("The site did not return a downloadable file.")
        files.sort(key=lambda f: os.path.getsize(os.path.join(outdir, f)), reverse=True)
        path = os.path.join(outdir, files[0])
        job["filename"] = files[0]
        job["path"] = path
        job["size"] = os.path.getsize(path)
        job["percent"] = 100.0
        job["status"] = "done"
    except Exception as exc:  # noqa: BLE001
        job["status"] = "error"
        job["error"] = str(exc)[:400]
        try:
            if proc and proc.poll() is None:
                proc.kill()
        except Exception:  # noqa: BLE001
            pass


def sweeper():
    while True:
        time.sleep(600)
        now = time.time()
        for jid, job in list(JOBS.items()):
            if now - job["created"] > 3600:
                with JOBS_LOCK:
                    JOBS.pop(jid, None)
                shutil.rmtree(job["dir"], ignore_errors=True)
        for name in os.listdir(DOWNLOAD_DIR):
            path = os.path.join(DOWNLOAD_DIR, name)
            try:
                if os.path.isdir(path) and now - os.path.getmtime(path) > 3600:
                    shutil.rmtree(path, ignore_errors=True)
            except OSError:
                pass


@app.post("/api/download")
def api_download():
    limited, retry = rate_limited("download")
    if limited:
        resp = jsonify(error="Download limit reached. Try again in a few minutes.")
        resp.status_code = 429
        resp.headers["Retry-After"] = str(retry)
        return resp

    data = request.get_json(silent=True) or {}
    url = (data.get("url") or "").strip()[:2048]
    mode = (data.get("mode") or "best").lower()
    if not url_allowed(url):
        return jsonify(error="Invalid link."), 400
    if mode not in MODES:
        return jsonify(error="Unknown format."), 400

    query = (data.get("search_query") or "").strip()[:200]

    with JOBS_LOCK:
        active = sum(1 for j in JOBS.values() if j["status"] == "running")
        if active >= MAX_CONCURRENT_JOBS:
            return jsonify(error="The server is busy. Try again in a moment."), 429
        mine = sum(1 for j in JOBS.values()
                   if j["status"] == "running" and j["ip"] == client_ip())
        if mine >= MAX_JOBS_PER_IP:
            return jsonify(error="You already have downloads in progress."), 429

        jid = uuid.uuid4().hex[:12]
        outdir = os.path.join(DOWNLOAD_DIR, jid)
        os.makedirs(outdir, exist_ok=True)
        JOBS[jid] = {
            "id": jid,
            "url": url,
            "mode": mode,
            "dir": outdir,
            "status": "running",
            "percent": 0.0,
            "speed": "",
            "eta": "",
            "title": (data.get("title") or "")[:200],
            "outname": (data.get("outname") or "")[:160],
            "query": query,
            "ip": client_ip(),
            "filename": "",
            "path": "",
            "size": 0,
            "error": "",
            "created": time.time(),
        }
        job = JOBS[jid]

    threading.Thread(target=run_job, args=(jid,), daemon=True).start()
    return jsonify(job_public(job))


@app.get("/api/progress/<job_id>")
def api_progress(job_id):
    job = JOBS.get(job_id)
    if not job:
        return jsonify(error="Job not found."), 404
    return jsonify(job_public(job))


@app.get("/api/file/<job_id>")
def api_file(job_id):
    job = JOBS.get(job_id)
    if not job:
        abort(404)
    if job["status"] != "done" or not job.get("path"):
        abort(409)
    path = job["path"]
    if not os.path.exists(path):
        abort(410)
    resp = send_file(path, as_attachment=True, download_name=job["filename"])
    resp.call_on_close(lambda: shutil.rmtree(job["dir"], ignore_errors=True))
    return resp


# ---------------------------------------------------------------------------
# Security headers
# ---------------------------------------------------------------------------


@app.after_request
def security_headers(resp):
    resp.headers.setdefault("X-Content-Type-Options", "nosniff")
    resp.headers.setdefault("X-Frame-Options", "DENY")
    resp.headers.setdefault("Referrer-Policy", "no-referrer")
    resp.headers.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=()")
    resp.headers.setdefault(
        "Content-Security-Policy",
        "default-src 'self'; img-src 'self' data:; style-src 'self'; "
        "script-src 'self'; connect-src 'self'; base-uri 'none'; "
        "form-action 'self'; frame-ancestors 'none'",
    )
    if request.is_secure or TRUST_PROXY:
        resp.headers.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    return resp


# ---------------------------------------------------------------------------
# Entry point
# ---------------------------------------------------------------------------


def free_port(start=PORT, attempts=20):
    for port in range(start, start + attempts):
        with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as s:
            try:
                s.bind(("127.0.0.1", port))
                return port
            except OSError:
                continue
    return 0


def main():
    port = PORT if HOST != "127.0.0.1" else free_port()
    threading.Thread(target=sweeper, daemon=True).start()
    if HOST == "127.0.0.1":
        threading.Timer(1.2, lambda: webbrowser.open(f"http://127.0.0.1:{port}")).start()

    print(f"\n  {BRAND} is running:  http://{HOST}:{port}")
    print(f"  Jobs: {MAX_CONCURRENT_JOBS} global / {MAX_JOBS_PER_IP} per IP · "
          f"max {MAX_FILESIZE} per file\n")

    try:
        from waitress import serve
        serve(app, host=HOST, port=port, threads=8, channel_timeout=180,
              max_request_body_size=2 * 1024 * 1024)
    except ImportError:
        app.run(host=HOST, port=port, threaded=True, debug=False)


if __name__ == "__main__":
    main()
