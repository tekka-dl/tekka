#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
تكة (Tekka) — a small self-hosted video downloader.

Backend: Python standard library + yt-dlp + ffmpeg (+ headless Chrome for Threads).
No framework, no build step.

Run locally:
    python3 app.py
    open http://localhost:8000

Environment:
    PORT            port to listen on (default 8000)
    MAX_CONCURRENT  how many downloads at the same time (default 3)
    JOB_TTL         minutes a finished file is kept (default 120)
    COOKIES_FILE    optional path to a Netscape cookies.txt for login-only videos
"""

import json
import mimetypes
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import uuid
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, quote, urlparse
from urllib.request import Request, urlopen

try:
    import yt_dlp
except ImportError:  # pragma: no cover
    raise SystemExit("yt-dlp مش متسطّب. شغّل: pip install -r requirements.txt")

BASE = os.path.dirname(os.path.abspath(__file__))
STATIC = os.path.join(BASE, "static")
DL = os.path.join(BASE, "downloads")
os.makedirs(DL, exist_ok=True)

PORT = int(os.environ.get("PORT", "8000"))
MAX_CONCURRENT = int(os.environ.get("MAX_CONCURRENT", "3"))
JOB_TTL = int(os.environ.get("JOB_TTL", "120")) * 60
MAX_FILE_BYTES = 2 * 1024 * 1024 * 1024  # refuse to serve anything above 2 GB

_cookie_env = os.environ.get("COOKIES_FILE")
_cookie_local = os.path.join(BASE, "cookies.txt")
COOKIES = _cookie_env or (_cookie_local if os.path.exists(_cookie_local) else None)

UA = ("Mozilla/5.0 (Macintosh; Intel Mac OS X 10_15_7) AppleWebKit/537.36 "
      "(KHTML, like Gecko) Chrome/131.0.0.0 Safari/537.36")
# link-preview crawlers get server-rendered og: tags from Threads / IG / FB
CRAWLER_UA = "facebookexternalhit/1.1 (+http://www.facebook.com/externalhit_uatext.php)"

PLATFORMS = [
    ("tiktok.com", "تيك توك"),
    ("tiktokv.com", "تيك توك"),
    ("facebook.com", "فيسبوك"),
    ("fb.watch", "فيسبوك"),
    ("fb.com", "فيسبوك"),
    ("instagram.com", "إنستجرام"),
    ("youtube.com", "يوتيوب"),
    ("youtu.be", "يوتيوب"),
    ("x.com", "إكس"),
    ("twitter.com", "إكس"),
    ("threads.net", "ثريدس"),
    ("threads.com", "ثريدس"),
]

THUMB_HOSTS = (
    "ytimg.com", "ggpht.com", "googleusercontent.com",
    "tiktokcdn.com", "tiktokcdn-us.com", "tiktokcdn-eu.com", "tiktokv.us",
    "ibyteimg.com", "byteoversea.com",
    "cdninstagram.com", "fbcdn.net", "twimg.com",
)

FILE_PREFIX = "تكة - "

QUALITY_CHOICES = ["best", "2160", "1440", "1080", "720", "480", "audio"]
CHROME_NAMES = ("google-chrome", "google-chrome-stable", "chromium", "chromium-browser")

jobs = {}
jobs_lock = threading.Lock()
sem = threading.BoundedSemaphore(MAX_CONCURRENT)
hits = {}
hits_lock = threading.Lock()


# --------------------------------------------------------------------------- #
# small helpers
# --------------------------------------------------------------------------- #

def platform_of(url: str) -> str:
    host = (urlparse(url).hostname or "").lower()
    for suffix, name in PLATFORMS:
        if host == suffix or host.endswith("." + suffix):
            return name
    return "فيديو"


def has_audio(path: str) -> bool:
    """True when the file carries an audio track (some sites send video only)."""
    if not shutil.which("ffprobe"):
        return True
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "a", "-show_entries",
             "stream=index", "-of", "csv=p=0", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=25).stdout
        return bool(out.strip())
    except (subprocess.SubprocessError, OSError):
        return True


def probe_video(path: str):
    """(video codec, duration, height) for the file we just produced."""
    if not shutil.which("ffprobe"):
        return "", 0.0, 0
    try:
        out = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", "v:0", "-show_entries",
             "stream=codec_name,height:format=duration", "-of", "json", path],
            stdout=subprocess.PIPE, stderr=subprocess.DEVNULL, timeout=30).stdout
        data = json.loads(out.decode() or "{}")
        streams = data.get("streams") or []
        codec = streams[0].get("codec_name", "") if streams else ""
        height = int(streams[0].get("height") or 0) if streams else 0
        dur = float((data.get("format") or {}).get("duration") or 0)
        return codec, dur, height
    except (subprocess.SubprocessError, OSError, ValueError):
        return "", 0.0, 0


def make_iphone_friendly(job_id: str, path: str) -> str:
    """Re-encode to H.264 when a site only offers a codec Photos may refuse.

    Kept short on purpose: a long clip would take too long on a small host, so
    past three minutes we serve the original instead.
    """
    codec, duration, height = probe_video(path)
    if not codec or codec in ("h264", "hevc") or not duration or duration > 180:
        return path
    if height and height > 1440:
        return path  # too heavy to re-encode on a small host
    if not shutil.which("ffmpeg"):
        return path
    fixed = os.path.join(DL, job_id + "-ios.mp4")
    try:
        subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", path,
                        "-c:v", "libx264", "-preset", "veryfast", "-crf", "23",
                        "-c:a", "aac", "-movflags", "+faststart", fixed],
                       check=True, timeout=300)
        if os.path.exists(fixed) and os.path.getsize(fixed) > 1000:
            os.remove(path)
            print("[job %s] re-encoded %s to h264 for Photos" % (job_id, codec))
            return fixed
    except (subprocess.SubprocessError, OSError) as exc:
        print("[job %s] re-encode skipped: %s" % (job_id, exc))
    return path


def clean_name(title: str, ext: str) -> str:
    name = re.sub(r"[\\/:*?\"<>|\r\n\t]+", " ", title or "video").strip()
    name = re.sub(r"\s+", " ", name)[:90].strip() or "video"
    return "%s%s.%s" % (FILE_PREFIX, name, ext)


def human_size(n):
    if not n:
        return ""
    n = float(n)
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return ("%d %s" % (n, unit)) if unit == "B" else ("%.1f %s" % (n, unit))
        n /= 1024.0
    return ""


def find_url(text: str) -> str:
    """Pull the first http(s) link out of whatever the user pasted.

    Share sheets add words around the link ("Check this out https://..."), so we
    never require a bare URL.
    """
    if not text:
        return ""
    m = re.search(r"https?://[^\s<>\"']+", text.strip())
    if not m:
        return ""
    return m.group(0).rstrip(").,،؛;\"'")


def ydl_opts(extra=None):
    opts = {
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "noplaylist": True,
        "geo_bypass": True,
        "nocheckcertificate": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,
        "restrictfilenames": False,
        "windowsfilenames": False,
        "http_headers": {"User-Agent": UA, "Accept-Language": "en-US,en;q=0.9"},
    }
    if COOKIES:
        opts["cookiefile"] = COOKIES
    if extra:
        opts.update(extra)
    return opts


def format_selector(quality: str) -> str:
    """Pick the best quality an iPhone can actually play.

    H.264 wins ties because Photos refuses some codecs, so we ask for it first
    and fall back to whatever the site has.
    """
    if quality == "audio":
        return "bestaudio/best"
    if quality == "best":
        return "bv*[vcodec^=avc1]+ba/b[vcodec^=avc1]/bv*+ba/b"
    h = int(quality)
    return ("bv*[height<=%d][vcodec^=avc1]+ba/b[height<=%d][vcodec^=avc1]"
            "/bv*[height<=%d]+ba/b[height<=%d]/bv*+ba/b" % (h, h, h, h))


def friendly_error(exc) -> str:
    s = str(exc).lower()
    if "no video in this threads post" in s:
        return "البوست ده مفيهوش فيديو، أو محتاج تسجيل دخول."
    if "unsupported url" in s:
        return "اللينك ده مش مدعوم. جرب لينك فيديو من المنصات اللي فوق."
    if "private" in s or "login" in s or "sign in" in s or "cookies" in s or "members-only" in s:
        return "الفيديو ده خاص أو محتاج تسجيل دخول، فمش هينفع يتنزّل."
    if "not available in your country" in s or "geo" in s:
        return "الفيديو مش متاح من السيرفر بتاع الموقع."
    if "404" in s or "not found" in s or "does not exist" in s or "removed" in s:
        return "الفيديو مش موجود. يمكن اتمسح أو اللينك غلط."
    if "timed out" in s or "timeout" in s or "connection" in s or "unable to download webpage" in s:
        return "الموقع بطيء أو رافض الطلب. جرب تاني بعد شوية."
    return "مش عارف أوصل للفيديو ده دلوقتي. جرب لينك تاني."


# --------------------------------------------------------------------------- #
# Threads / page-meta helpers
# --------------------------------------------------------------------------- #

def is_threads(url: str) -> bool:
    host = (urlparse(url).hostname or "").lower()
    return host.endswith("threads.net") or host.endswith("threads.com")


def page_meta(html: str) -> dict:
    """og: title / image / video out of a post page."""
    html = html.replace("&amp;", "&")

    def grab(prop):
        for pat in (
            r'<meta[^>]+property=["\']%s["\'][^>]+content=["\']([^"\']*)' % prop,
            r'<meta[^>]+content=["\']([^"\']*)["\'][^>]+property=["\']%s["\']' % prop,
        ):
            m = re.search(pat, html, re.I)
            if m:
                return m.group(1).strip()
        return ""

    title = grab("og:description") or grab("og:title")
    title = re.sub(r"\s+on\s+Threads\s*$", "", title, flags=re.I).strip()
    image = grab("og:image")
    video = grab("og:video:secure_url") or grab("og:video") or grab("twitter:player:stream")
    if not video:
        m = re.search(r'"video_versions"\s*:\s*\[\s*\{[^}]*?"url"\s*:\s*"([^"]+)"', html)
        if m:
            video = m.group(1).replace("\\u0026", "&").replace("\\/", "/")
    return {"title": title[:140], "image": image, "video": video}


def fetch_page(url: str, crawler: bool = True) -> str:
    req = Request(url, headers={
        "User-Agent": CRAWLER_UA if crawler else UA,
        "Accept-Language": "en-US,en;q=0.9",
    })
    with urlopen(req, timeout=20) as resp:
        return resp.read(4 * 1024 * 1024).decode("utf-8", "ignore")


def chrome_binary() -> str:
    for name in CHROME_NAMES:
        found = shutil.which(name)
        if found:
            return found
    for path in ("/usr/bin/chromium", "/usr/bin/google-chrome"):
        if os.path.exists(path):
            return path
    return ""


def browser_meta(url: str) -> dict:
    """Threads only hands out its video after the page's JS runs.

    Headless Chrome renders the post and we read the <video> src plus og: tags
    out of the resulting DOM. Returns {} when Chrome is not installed.
    """
    chrome = chrome_binary()
    if not chrome:
        return {}
    profile = tempfile.mkdtemp(prefix="tekka-chrome-")
    cmd = [chrome, "--headless=new", "--no-sandbox", "--disable-gpu",
           "--disable-dev-shm-usage", "--virtual-time-budget=20000",
           "--user-data-dir=" + profile, "--dump-dom", url]
    try:
        out = subprocess.run(cmd, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL,
                             timeout=120).stdout.decode("utf-8", "ignore")
    except (subprocess.TimeoutExpired, OSError) as exc:
        print("[browser] %s" % exc)
        return {}
    finally:
        shutil.rmtree(profile, ignore_errors=True)

    meta = page_meta(out)
    if not meta["video"]:
        for m in re.finditer(r'<video[^>]+src=["\']([^"\']+)["\']', out):
            if m.group(1).startswith("http"):
                meta["video"] = m.group(1).replace("&amp;", "&")
                break
    return meta


def threads_hint(url: str) -> dict:
    try:
        hint = page_meta(fetch_page(url))
    except Exception as exc:  # noqa: BLE001
        print("[threads] meta: %s" % exc)
        hint = {}
    if not hint.get("video"):
        hint = dict(hint, **{k: v for k, v in browser_meta(url).items() if v})
    return hint


# --------------------------------------------------------------------------- #
# extraction
# --------------------------------------------------------------------------- #

def extract(url: str, download: bool, extra=None):
    """Run yt-dlp, falling back to the page's own video URL when it can't."""
    def go(target, headers=None):
        opts = ydl_opts(dict(extra or {}))
        if headers:
            opts["http_headers"] = dict(opts.get("http_headers") or {}, **headers)
        with yt_dlp.YoutubeDL(opts) as ydl:
            return ydl.extract_info(target, download=download)

    if is_threads(url):
        hint = threads_hint(url)
        if not hint.get("video"):
            raise RuntimeError("no video in this Threads post")
        info = go(hint["video"], {"Referer": url})
        if isinstance(info, dict):
            if hint.get("title"):
                info["title"] = hint["title"]
            if hint.get("image"):
                info["thumbnail"] = hint["image"]
            info["webpage_url"] = url
        return info

    try:
        return go(url)
    except Exception:
        if platform_of(url) in ("إنستجرام", "فيسبوك"):
            direct = ""
            try:
                direct = page_meta(fetch_page(url)).get("video") or ""
            except Exception:  # noqa: BLE001
                direct = ""
            if not direct:
                direct = browser_meta(url).get("video") or ""
            if direct:
                return go(direct, {"Referer": url})
        raise


def probe(url: str) -> dict:
    info = extract(url, download=False, extra={"skip_download": True})
    if info.get("_type") == "playlist":
        entries = [e for e in (info.get("entries") or []) if e]
        if not entries:
            raise RuntimeError("no video found in this link")
        info = entries[0]

    heights = sorted({int(f["height"]) for f in (info.get("formats") or [])
                      if f.get("height")}, reverse=True)
    thumb = info.get("thumbnail") or ""
    host = (urlparse(thumb).hostname or "").lower()
    if not (thumb.startswith("https://") and any(host.endswith(h) for h in THUMB_HOSTS)):
        thumb = ""

    return {
        "title": info.get("title") or "فيديو",
        "uploader": info.get("uploader") or info.get("channel") or "",
        "duration": int(info.get("duration") or 0),
        "thumbnail": ("/api/thumb?u=" + quote(thumb, safe="")) if thumb else "",
        "platform": platform_of(info.get("webpage_url") or url),
        "heights": heights,
        "best_height": heights[0] if heights else 0,
        "is_live": bool(info.get("is_live")),
        "source": info.get("extractor_key") or "",
        "webpage_url": info.get("webpage_url") or url,
    }


# --------------------------------------------------------------------------- #
# download jobs
# --------------------------------------------------------------------------- #

def run_job(job_id: str):
    with jobs_lock:
        job = jobs.get(job_id)
    if not job:
        return

    with sem:
        with jobs_lock:
            job["status"] = "downloading"
            job["started"] = time.time()
        url, quality = job["url"], job["quality"]

        def hook(d):
            with jobs_lock:
                j = jobs.get(job_id)
                if not j:
                    return
                if d.get("status") == "downloading":
                    total = d.get("total_bytes") or d.get("total_bytes_estimate") or 0
                    got = d.get("downloaded_bytes") or 0
                    j["status"] = "downloading"
                    j["progress"] = round(got * 100.0 / total, 1) if total else 0.0
                    j["speed"] = d.get("speed") or 0
                    j["eta"] = d.get("eta") or 0
                    j["downloaded"] = got
                    j["total"] = total
                elif d.get("status") == "finished":
                    j["status"] = "processing"
                    j["progress"] = 99.0

        extra = {
            "format": format_selector(quality),
            "format_sort": ["res", "vcodec:h264", "ext:mp4:m4a"],
            "outtmpl": os.path.join(DL, job_id + ".%(ext)s"),
            "merge_output_format": "mp4",
            "progress_hooks": [hook],
        }
        if quality == "audio":
            extra["postprocessors"] = [{
                "key": "FFmpegExtractAudio",
                "preferredcodec": "mp3",
                "preferredquality": "192",
            }]

        try:
            info = extract(url, download=True, extra=extra)
            if info.get("_type") == "playlist":
                info = ([e for e in (info.get("entries") or []) if e] or [info])[0]

            path = ""
            for rd in info.get("requested_downloads") or []:
                if rd.get("filepath") and os.path.exists(rd["filepath"]):
                    path = rd["filepath"]
            if not path:
                found = [os.path.join(DL, f) for f in os.listdir(DL) if f.startswith(job_id + ".")]
                found = [f for f in found if not f.endswith(".part")]
                if found:
                    path = max(found, key=os.path.getsize)
            if not path or not os.path.exists(path):
                raise RuntimeError("download finished but no file was produced")

            ext = os.path.splitext(path)[1].lstrip(".").lower() or "mp4"
            if quality != "audio":
                path = make_iphone_friendly(job_id, path)
                ext = os.path.splitext(path)[1].lstrip(".").lower() or "mp4"
            title = info.get("title") or "video"
            size = os.path.getsize(path)
            silent = (quality != "audio") and not has_audio(path)
            if silent:
                print("[job %s] no audio track in the result" % job_id)

            with jobs_lock:
                job = jobs.get(job_id)
                if job is None:  # cleaned up meanwhile
                    try:
                        os.remove(path)
                    except OSError:
                        pass
                    return
                job.update({
                    "status": "done",
                    "progress": 100.0,
                    "path": path,
                    "size": size,
                    "ext": ext,
                    "filename": clean_name(title, ext),
                    "no_audio": silent,
                    "title": title,
                    "platform": platform_of(info.get("webpage_url") or url),
                    "finished": time.time(),
                })
        except Exception as exc:  # noqa: BLE001 - surfaced to the user as text
            with jobs_lock:
                job = jobs.get(job_id)
                if job is not None:
                    job.update({
                        "status": "error",
                        "error": friendly_error(exc),
                        "detail": str(exc)[:400],
                        "finished": time.time(),
                    })
            print("[job %s] error: %s" % (job_id, exc))


def public_job(job: dict) -> dict:
    out = {
        "id": job["id"],
        "status": job["status"],
        "progress": job.get("progress", 0.0),
        "speed": job.get("speed", 0),
        "eta": job.get("eta", 0),
        "downloaded": job.get("downloaded", 0),
        "total": job.get("total", 0),
        "title": job.get("title", ""),
        "platform": job.get("platform", ""),
        "size": job.get("size", 0),
        "filename": job.get("filename", ""),
        "error": job.get("error", ""),
        "no_audio": job.get("no_audio", False),
    }
    if job["status"] == "done":
        out["url"] = "/api/file/" + job["id"]
    return out


def janitor():
    while True:
        time.sleep(600)
        now = time.time()
        with jobs_lock:
            dead = [jid for jid, j in jobs.items()
                    if now - j.get("created", now) > JOB_TTL]
            for jid in dead:
                jobs.pop(jid, None)
        for fname in os.listdir(DL):
            path = os.path.join(DL, fname)
            try:
                if now - os.path.getmtime(path) > JOB_TTL:
                    os.remove(path)
            except OSError:
                pass


# --------------------------------------------------------------------------- #
# HTTP layer
# --------------------------------------------------------------------------- #

class Handler(BaseHTTPRequestHandler):
    server_version = "Tekka/1.0"
    protocol_version = "HTTP/1.1"

    def log_message(self, fmt, *args):
        print("%s %s" % (self.address_string(), fmt % args))

    def client_ip(self):
        xff = self.headers.get("X-Forwarded-For", "")
        return (xff.split(",")[0].strip() or self.client_address[0]) if xff else self.client_address[0]

    def rate_ok(self, limit=40, window=60):
        ip = self.client_ip()
        now = time.time()
        with hits_lock:
            bucket = [t for t in hits.get(ip, []) if now - t < window]
            if len(bucket) >= limit:
                hits[ip] = bucket
                return False
            bucket.append(now)
            hits[ip] = bucket
        return True

    def send_json(self, code, obj):
        body = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json; charset=utf-8")
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def read_json(self):
        length = int(self.headers.get("Content-Length") or 0)
        if length <= 0 or length > 8192:
            return {}
        try:
            return json.loads(self.rfile.read(length).decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            return {}

    # -- routes ------------------------------------------------------------ #

    def do_GET(self):
        parsed = urlparse(self.path)
        route = parsed.path
        query = parse_qs(parsed.query)

        if route in ("/", "/index.html"):
            return self.serve_static("index.html")
        if route.startswith("/static/"):
            return self.serve_static(route[len("/static/"):])
        if route == "/health":
            return self.send_json(200, {"ok": True})
        if route == "/shortcuts":
            return self.serve_static("shortcuts.html")
        if route == "/api/quick":
            q = lambda k, d="": (query.get(k) or [d])[0]
            return self.quick_download(q("url"), q("quality", "best"),
                                       q("mode") == "json", q("timeout"))
        if route == "/api/thumb":
            return self.serve_thumb((query.get("u") or [""])[0])
        if route.startswith("/api/job/"):
            jid = route.rsplit("/", 1)[-1]
            with jobs_lock:
                job = jobs.get(jid)
                payload = public_job(job) if job else None
            if not payload:
                return self.send_json(404, {"ok": False, "error": "الطلب ده مش موجود."})
            return self.send_json(200, {"ok": True, "job": payload})
        if route.startswith("/api/file/"):
            return self.serve_download(route.rsplit("/", 1)[-1])

        return self.send_json(404, {"ok": False, "error": "مش موجود."})

    def do_POST(self):
        route = urlparse(self.path).path
        if not self.rate_ok():
            return self.send_json(429, {"ok": False, "error": "بتبعت طلبات كتير. استنى دقيقة وجرب تاني."})

        if route == "/api/info":
            data = self.read_json()
            url = find_url(data.get("url") or "")
            if not url:
                return self.send_json(400, {"ok": False, "error": "الصق لينك الفيديو الأول."})
            try:
                return self.send_json(200, {"ok": True, "info": probe(url)})
            except Exception as exc:  # noqa: BLE001
                print("[info] error: %s" % exc)
                return self.send_json(422, {"ok": False, "error": friendly_error(exc),
                                            "detail": str(exc)[:300]})

        if route == "/api/quick":
            data = self.read_json()
            return self.quick_download(data.get("url"), str(data.get("quality") or "best"),
                                       bool(data.get("mode") == "json"), data.get("timeout"))

        if route == "/api/download":
            data = self.read_json()
            url = find_url(data.get("url") or "")
            quality = str(data.get("quality") or "best")
            if not url:
                return self.send_json(400, {"ok": False, "error": "الصق لينك الفيديو الأول."})
            if quality not in QUALITY_CHOICES:
                return self.send_json(400, {"ok": False, "error": "الجودة المطلوبة مش متاحة."})

            ip = self.client_ip()
            with jobs_lock:
                running = sum(1 for j in jobs.values()
                              if j.get("ip") == ip and j["status"] in ("queued", "downloading", "processing"))
            if running >= MAX_CONCURRENT:
                return self.send_json(429, {"ok": False, "error": "فيه تنزيلات شغالة عندك. استنى تخلص الأول."})

            jid = uuid.uuid4().hex[:16]
            with jobs_lock:
                jobs[jid] = {
                    "id": jid, "url": url, "quality": quality, "ip": ip,
                    "status": "queued", "progress": 0.0, "created": time.time(),
                }
            threading.Thread(target=run_job, args=(jid,), daemon=True).start()
            return self.send_json(200, {"ok": True, "job_id": jid})

        return self.send_json(404, {"ok": False, "error": "مش موجود."})

    # -- one-shot endpoint for iOS Shortcuts ------------------------------- #

    def base_url(self):
        host = self.headers.get("X-Forwarded-Host") or self.headers.get("Host") or "localhost"
        proto = self.headers.get("X-Forwarded-Proto") or "https"
        return "%s://%s" % (proto, host)

    def quick_download(self, url, quality="best", want_json=False, wait=""):
        """Download now and answer with the file itself.

        Built for iOS Shortcuts: one request in, one video out. With mode=json
        it answers {ok, url, title, size} instead, for anyone who wants the link.
        """
        if not self.rate_ok(limit=30, window=60):
            return self.send_json(429, {"ok": False, "error": "بتبعت طلبات كتير. استنى دقيقة."})

        url = find_url(url or "")
        if not url:
            return self.send_json(400, {"ok": False, "error": "ابعت لينك الفيديو في خانة url."})
        if quality not in QUALITY_CHOICES:
            quality = "best"
        try:
            wait_s = max(10, min(int(wait or 120), 300))
        except (TypeError, ValueError):
            wait_s = 120

        ip = self.client_ip()
        with jobs_lock:
            running = sum(1 for j in jobs.values()
                          if j.get("ip") == ip and j["status"] in ("queued", "downloading", "processing"))
        if running >= MAX_CONCURRENT:
            return self.send_json(429, {"ok": False, "error": "فيه تنزيلات شغالة عندك. جرب بعد شوية."})

        jid = uuid.uuid4().hex[:16]
        with jobs_lock:
            jobs[jid] = {"id": jid, "url": url, "quality": quality, "ip": ip,
                         "status": "queued", "progress": 0.0, "created": time.time()}

        worker = threading.Thread(target=run_job, args=(jid,), daemon=True)
        worker.start()
        worker.join(timeout=wait_s)

        with jobs_lock:
            job = dict(jobs.get(jid) or {})

        if worker.is_alive():
            return self.send_json(202, {
                "ok": False, "status": "working", "job_id": jid,
                "poll": self.base_url() + "/api/job/" + jid,
                "error": "الفيديو كبير والتنزيل لسه شغال. جرب تاني بعد شوية.",
            })

        if job.get("status") != "done":
            return self.send_json(422, {"ok": False, "error": job.get("error") or "مش عارف أنزّل الفيديو ده."})

        if want_json:
            return self.send_json(200, {
                "ok": True,
                "title": job.get("title"),
                "filename": job.get("filename"),
                "size": job.get("size"),
                "no_audio": job.get("no_audio", False),
                "url": self.base_url() + "/api/file/" + jid,
            })
        return self.serve_download(jid)

    # -- file serving ------------------------------------------------------ #

    def serve_static(self, rel):
        rel = rel.replace("\\", "/").lstrip("/")
        path = os.path.normpath(os.path.join(STATIC, rel))
        if not path.startswith(STATIC + os.sep) or not os.path.isfile(path):
            return self.send_json(404, {"ok": False, "error": "مش موجود."})
        ctype = mimetypes.guess_type(path)[0] or "application/octet-stream"
        if ctype.startswith("text/") or ctype in ("application/javascript", "application/json"):
            ctype += "; charset=utf-8"
        with open(path, "rb") as fh:
            body = fh.read()
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "no-cache")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_thumb(self, url):
        host = (urlparse(url).hostname or "").lower()
        if not (url.startswith("https://") and any(host.endswith(h) for h in THUMB_HOSTS)):
            return self.send_json(403, {"ok": False, "error": "مش مسموح."})
        try:
            req = Request(url, headers={"User-Agent": UA, "Referer": "https://www.google.com/"})
            with urlopen(req, timeout=10) as resp:
                body = resp.read(6 * 1024 * 1024)
                ctype = resp.headers.get("Content-Type", "image/jpeg")
        except Exception:  # noqa: BLE001
            return self.send_json(502, {"ok": False, "error": "الصورة مش متاحة."})
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", "public, max-age=3600")
        self.end_headers()
        try:
            self.wfile.write(body)
        except (BrokenPipeError, ConnectionResetError):
            pass

    def serve_download(self, jid):
        with jobs_lock:
            job = jobs.get(jid)
        if not job or job["status"] != "done":
            return self.send_json(404, {"ok": False, "error": "الملف مش جاهز."})

        path = job["path"]
        if not os.path.exists(path):
            return self.send_json(410, {"ok": False, "error": "الملف اتمسح. اعمل التنزيل تاني."})

        size = os.path.getsize(path)
        if size > MAX_FILE_BYTES:
            return self.send_json(413, {"ok": False, "error": "الملف أكبر من المسموح."})

        ext = job.get("ext") or "mp4"
        ctype = {"mp4": "video/mp4", "m4a": "audio/mp4", "mp3": "audio/mpeg",
                 "webm": "video/webm", "mkv": "video/x-matroska"}.get(ext, "application/octet-stream")
        name = job.get("filename") or ("video." + ext)

        start, end = 0, size - 1
        rng = self.headers.get("Range")
        partial = False
        if rng and rng.startswith("bytes="):
            part = rng[6:].split(",")[0].strip()
            a, _, b = part.partition("-")
            try:
                if a:
                    start = int(a)
                if b:
                    end = min(int(b), size - 1)
            except ValueError:
                start, end = 0, size - 1
            if start >= size or start > end:
                self.send_response(416)
                self.send_header("Content-Range", "bytes */%d" % size)
                self.send_header("Content-Length", "0")
                self.end_headers()
                return
            partial = True

        length = end - start + 1
        self.send_response(206 if partial else 200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(length))
        self.send_header("Accept-Ranges", "bytes")
        if partial:
            self.send_header("Content-Range", "bytes %d-%d/%d" % (start, end, size))
        self.send_header("Content-Disposition",
                         "attachment; filename=\"video.%s\"; filename*=UTF-8''%s"
                         % (ext, quote(name, safe="")))
        self.send_header("Cache-Control", "no-store")
        self.end_headers()

        try:
            with open(path, "rb") as fh:
                fh.seek(start)
                remaining = length
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        break
                    self.wfile.write(chunk)
                    remaining -= len(chunk)
        except (BrokenPipeError, ConnectionResetError):
            pass


def main():
    threading.Thread(target=janitor, daemon=True).start()
    httpd = ThreadingHTTPServer(("0.0.0.0", PORT), Handler)
    httpd.daemon_threads = True
    print("تكة شغّال على http://localhost:%d  (yt-dlp %s)"
          % (PORT, getattr(yt_dlp.version, "__version__", "?")))
    if not shutil.which("ffmpeg"):
        print("تحذير: ffmpeg مش موجود، الدمج والصوت مش هيشتغلوا.")
    if not chrome_binary():
        print("ملاحظة: مفيش كروم على السيرفر، فثريدس ممكن ما يشتغلش.")
    try:
        httpd.serve_forever()
    except KeyboardInterrupt:
        print("\nقفل.")


if __name__ == "__main__":
    main()
