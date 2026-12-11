#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""End-to-end self test for Tekka. Run:  python3 selftest.py

Starts the app on a spare port, then walks the real HTTP API: page, static
files, info, download, progress, file serving, range requests, audio
extraction, and the error paths. Prints PASS/FAIL per check.
"""

import json
import os
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import app as tekka  # noqa: E402

PORT = 8199
BASE = "http://127.0.0.1:%d" % PORT

IG_REEL = "https://www.instagram.com/reel/Chunk8-jurw/"
FB_REEL = "https://www.facebook.com/100033620354545/videos/106560053808006/"
X_POST = "https://x.com/SpaceX/status/2077785645645209727"
THREADS_POST = "https://www.threads.com/@nasa/post/DeMqtuYgkaL"
TIKTOK_POST = "https://www.tiktok.com/@hankgreen1/video/7047596209028074758"

results = []


def check(name, ok, detail=""):
    results.append((name, ok, detail))
    print("%s  %s%s" % ("PASS" if ok else "FAIL", name, ("  — " + detail) if detail else ""))


def http(path, body=None, headers=None, raw=False):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(BASE + path, data=data, headers=dict(
        {"Content-Type": "application/json"} if data else {}, **(headers or {})))
    try:
        with urllib.request.urlopen(req, timeout=180) as resp:
            payload = resp.read()
            if raw:
                return resp.status, payload, dict(resp.headers)
            return resp.status, json.loads(payload.decode())
    except urllib.error.HTTPError as exc:
        payload = exc.read()
        if raw:
            return exc.code, payload, dict(exc.headers)
        try:
            return exc.code, json.loads(payload.decode())
        except ValueError:
            return exc.code, {}


def wait_job(job_id, timeout=240):
    deadline = time.time() + timeout
    last = 0
    while time.time() < deadline:
        _, body = http("/api/job/" + job_id)
        job = body["job"]
        if job["progress"] and int(job["progress"]) // 25 != last:
            last = int(job["progress"]) // 25
            print("      progress %s%%  %s" % (int(job["progress"]), job["status"]))
        if job["status"] in ("done", "error"):
            return job
        time.sleep(1)
    return {"status": "timeout"}


def ffprobe(path):
    out = subprocess.run(
        ["ffprobe", "-v", "error", "-show_entries",
         "stream=codec_type,codec_name,height,width:format=duration,size",
         "-of", "json", path],
        stdout=subprocess.PIPE, stderr=subprocess.DEVNULL).stdout.decode()
    return json.loads(out or "{}")


def main():
    tekka.PORT = PORT
    httpd = ThreadingHTTPServer(("127.0.0.1", PORT), tekka.Handler)
    httpd.daemon_threads = True
    threading.Thread(target=httpd.serve_forever, daemon=True).start()
    threading.Thread(target=tekka.janitor, daemon=True).start()
    time.sleep(0.5)

    # 1. the page and its assets
    status, body, headers = http("/", raw=True)
    html = body.decode()
    check("الصفحة الرئيسية", status == 200 and "تكة" in html, "%d bytes" % len(body))
    status, css, _ = http("/static/style.css", raw=True)
    check("ملف الستايل", status == 200 and b"--violet" in css, "%d bytes" % len(css))
    status, js, _ = http("/static/app.js", raw=True)
    check("ملف الجافاسكريبت", status == 200 and b"/api/info" in js, "%d bytes" % len(js))
    status, health = http("/health")
    check("فحص الصحة", health.get("ok") is True)

    # 2. info for each platform
    for name, url in [("إنستجرام", IG_REEL), ("إكس", X_POST), ("ثريدس", THREADS_POST)]:
        t0 = time.time()
        status, body = http("/api/info", {"url": url})
        info = body.get("info") or {}
        ok = status == 200 and body.get("ok") and info.get("title")
        detail = "%s | %s | %ss" % (info.get("platform"), (info.get("title") or "")[:40],
                                    round(time.time() - t0, 1))
        if info.get("heights"):
            detail += " | حتى %sp" % info["heights"][0]
        check("بيانات الفيديو من %s" % name, ok, detail)

    # 3. full download: Instagram reel
    status, body = http("/api/download", {"url": IG_REEL, "quality": "720"})
    job = wait_job(body.get("job_id", ""))
    ok = job.get("status") == "done" and job.get("size", 0) > 100000
    check("تنزيل ريلز إنستجرام (720p)", ok,
          "%s | %s | %s" % (job.get("status"), job.get("filename"),
                            tekka.human_size(job.get("size", 0))))

    if ok:
        status, payload, headers = http(job["url"], raw=True)
        probe = ffprobe(tekka.jobs[job["id"]]["path"])
        v = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
        a = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
        check("الملف ينزل من السيرفر صح",
              status == 200 and len(payload) == job["size"],
              "%d bytes, %s" % (len(payload), headers.get("Content-Disposition", "")[:60]))
        check("الملف فيديو MP4 سليم (فيديو + صوت)",
              bool(v) and (bool(a) or job.get("no_audio")),
              "video=%s %spx, audio=%s" % (v[0]["codec_name"] if v else "-",
                                           v[0]["height"] if v else "-",
                                           a[0]["codec_name"] if a else "none (flagged)"))
        status, part, headers = http(job["url"], raw=True,
                                     headers={"Range": "bytes=0-1023"})
        check("دعم Range (السحب والاستكمال)",
              status == 206 and len(part) == 1024 and
              headers.get("Content-Range", "").startswith("bytes 0-1023/"),
              headers.get("Content-Range", ""))

    # 4. full download: Threads (needs the headless browser path)
    status, body = http("/api/download", {"url": THREADS_POST, "quality": "best"})
    job = wait_job(body.get("job_id", ""), timeout=300)
    ok = job.get("status") == "done" and job.get("size", 0) > 100000
    detail = "%s | %s" % (job.get("status"), tekka.human_size(job.get("size", 0)))
    if ok:
        probe = ffprobe(tekka.jobs[job["id"]]["path"])
        v = [s for s in probe.get("streams", []) if s.get("codec_type") == "video"]
        detail += " | %spx" % (v[0]["height"] if v else "?")
    check("تنزيل فيديو من ثريدس", ok, detail)

    # 5. audio only: Facebook reel -> mp3
    status, body = http("/api/download", {"url": FB_REEL, "quality": "audio"})
    job = wait_job(body.get("job_id", ""), timeout=300)
    ok = job.get("status") == "done" and str(job.get("filename", "")).endswith(".mp3")
    detail = "%s | %s" % (job.get("status"), job.get("filename"))
    if ok:
        probe = ffprobe(tekka.jobs[job["id"]]["path"])
        a = [s for s in probe.get("streams", []) if s.get("codec_type") == "audio"]
        detail += " | %s" % (a[0]["codec_name"] if a else "?")
    check("صوت MP3 من فيسبوك", ok, detail)

    # 6. error paths
    status, body = http("/api/info", {"url": "not a link"})
    check("رفض لينك مش صح", status == 400 and bool(body.get("error")),
          body.get("error", "")[:50])

    status, body = http("/api/info", {"url": TIKTOK_POST})
    ok = status == 200 or (status == 422 and bool(body.get("error")))
    detail = (body.get("info", {}).get("title") or body.get("error") or "")[:60]
    check("تيك توك يشتغل أو يرجّع رسالة واضحة", ok, detail)

    status, body = http("/api/job/deadbeef")
    check("طلب مش موجود يرجّع 404", status == 404)

    # 7. summary
    httpd.shutdown()
    passed = sum(1 for _, ok, _ in results if ok)
    print("\n%d/%d نجحوا" % (passed, len(results)))
    return 0 if passed == len(results) else 1


if __name__ == "__main__":
    sys.exit(main())
