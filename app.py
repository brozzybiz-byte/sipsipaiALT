"""LinkMP4 v2: paste any social media video link, get a clean direct .mp4 (or .mp3) link.

Runs yt-dlp on the server, saves the video as a universal H.264/AAC MP4,
and serves it at a stable URL (https://your-site/v/<id>.mp4) that people,
browsers and AI tools can open directly. Also saves the video's captions
as plain text (https://your-site/v/<id>.txt) when the site provides them.

New in v2
- Jobs with live progress, so long videos never time out the page
- MP3 (audio only) option
- Plain-text transcript when captions exist, plus the post's caption text
- Friendlier error messages
- Disk guard: oldest files are removed if storage fills up
- yt-dlp updates itself every time the server starts (see Dockerfile)
"""
import asyncio
import hashlib
import ipaddress
import json
import os
import re
import socket
import subprocess
import time
from contextlib import asynccontextmanager
from pathlib import Path
from urllib.parse import quote, urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

# ---------- settings (all optional, set as environment variables) ----------
DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/linkmp4"))
KEEP_HOURS = float(os.getenv("KEEP_HOURS", "24"))          # how long links stay alive
MAX_MB = int(os.getenv("MAX_MB", "1000"))                  # skip videos bigger than this
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "1"))     # downloads running at once (1 fits the free 512 MB plan)
MAX_HEIGHT = int(os.getenv("MAX_HEIGHT", "1280"))          # re-encoded videos are scaled to fit this (saves memory)
DISK_LIMIT_MB = int(os.getenv("DISK_LIMIT_MB", "3000"))    # oldest files are removed above this
RATE_LIMIT_PER_HOUR = int(os.getenv("RATE_LIMIT_PER_HOUR", "0"))  # new videos per visitor IP, 0 = unlimited
COOKIES_FILE = os.getenv("COOKIES_FILE") or None           # cookies.txt for login-only posts
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")       # e.g. https://sipsipalt.onrender.com
PROXY_URL = os.getenv("PROXY_URL") or None               # e.g. http://user:pass@host:port, if sites block your server

DATA_DIR.mkdir(parents=True, exist_ok=True)
STATIC = Path(__file__).parent / "static"
ID_RE = re.compile(r"^[a-f0-9]{16}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")
MEDIA_TYPES = {"mp4": "video/mp4", "mp3": "audio/mpeg", "txt": "text/plain; charset=utf-8"}

_sem = asyncio.Semaphore(MAX_CONCURRENT)
JOBS: dict[str, dict] = {}
_hits: dict[str, list[float]] = {}


class ConvertIn(BaseModel):
    url: str
    format: str = "mp4"


# ---------- helpers ----------
def _key(url: str, fmt: str) -> str:
    return hashlib.sha1(f"{fmt}|{url.strip()}".encode()).hexdigest()[:16]


def _base(request: Request) -> str:
    return PUBLIC_URL or str(request.base_url).rstrip("/")


def _client_ip(request: Request) -> str:
    fwd = request.headers.get("x-forwarded-for")
    return fwd.split(",")[0].strip() if fwd else (request.client.host if request.client else "?")


def _rate_limit(request: Request) -> None:
    if RATE_LIMIT_PER_HOUR <= 0:
        return
    ip, now = _client_ip(request), time.time()
    recent = [t for t in _hits.get(ip, []) if now - t < 3600]
    if len(recent) >= RATE_LIMIT_PER_HOUR:
        raise HTTPException(429, "Too many requests from your connection. Try again later.")
    recent.append(now)
    _hits[ip] = recent


def _check_url(url: str) -> str:
    """Only allow public http(s) links (blocks attempts to reach the server's own network)."""
    url = url.strip()
    if not re.match(r"^https?://", url, re.I):
        url = "https://" + url
    p = urlparse(url)
    if p.scheme not in ("http", "https") or not p.hostname:
        raise HTTPException(400, "That doesn't look like a link. Paste the full video URL.")
    try:
        addrs = {a[4][0] for a in socket.getaddrinfo(p.hostname, None)}
    except socket.gaierror:
        raise HTTPException(400, "Couldn't find that website. Check the link.")
    for a in addrs:
        if not ipaddress.ip_address(a.split("%")[0]).is_global:
            raise HTTPException(400, "That link points to a private address.")
    return url


def _friendly(msg: str) -> str:
    msg = ANSI_RE.sub("", msg).replace("ERROR: ", "").strip()
    m = msg.lower()
    if "private" in m:
        return "This video is private, so it can't be downloaded."
    if "unsupported url" in m:
        return "That site isn't supported, or the link isn't a video page."
    if "log in" in m or "login" in m or "sign in" in m or "cookies" in m:
        return "This post needs a login to view. Public posts work best."
    if "429" in m or "too many requests" in m or "rate-limit" in m:
        return "That site is limiting downloads right now. Try again in a few minutes."
    if "not available" in m or "removed" in m or "404" in m or "does not exist" in m:
        return "That video isn't available anymore (deleted, private or region-locked)."
    if "no video formats" in m:
        return "No video found at that link (it may be a photo post)."
    return "Couldn't get that video: " + msg[:250]


def _probe_codecs(path: Path) -> tuple[str, str]:
    def one(sel: str) -> str:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", sel, "-show_entries",
             "stream=codec_name", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True)
        return r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
    return one("v:0"), one("a:0")


def _ffmpeg(args: list[str], dest: Path, fail_msg: str) -> None:
    tmp = dest.with_name(dest.stem + ".part" + dest.suffix)
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", *args, str(tmp)], capture_output=True, text=True)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError(fail_msg)
    tmp.replace(dest)


def _make_universal_mp4(src: Path, dest: Path) -> None:
    """Make sure the file is H.264 + AAC in an MP4 that plays (and streams) everywhere."""
    v, a = _probe_codecs(src)
    if not v:
        raise RuntimeError("No video stream found (it may be a photo post or audio only).")
    # Re-encoding is the memory-hungry part: one thread, small lookahead, capped size keeps it under 512 MB.
    vargs = ["-c:v", "copy"] if v == "h264" else [
        "-c:v", "libx264", "-preset", "superfast", "-crf", "23", "-pix_fmt", "yuv420p",
        "-threads", "1", "-x264-params", "rc-lookahead=10:ref=1",
        "-vf", f"scale='if(gt(iw,ih),-2,min(iw,{MAX_HEIGHT}*9/16))':'if(gt(iw,ih),min(ih,{MAX_HEIGHT}*9/16),-2)'"]
    aargs = [] if not a else (["-c:a", "copy"] if a == "aac" else ["-c:a", "aac", "-b:a", "160k"])
    _ffmpeg(["-i", str(src), "-map", "0:v:0", "-map", "0:a:0?", *vargs, *aargs, "-movflags", "+faststart"],
            dest, "Couldn't convert the video to MP4.")


def _make_mp3(src: Path, dest: Path) -> None:
    _ffmpeg(["-i", str(src), "-vn", "-c:a", "libmp3lame", "-q:a", "2", "-threads", "1"],
            dest, "Couldn't make an MP3 from that video (it may have no sound).")


def _pick_caption_url(info: dict) -> str | None:
    """Real subtitles in any language first, then English auto-captions."""
    for field, any_lang in (("subtitles", True), ("automatic_captions", False)):
        tracks = info.get(field) or {}
        langs = [l for l in tracks if l.split("-")[0].lower() == "en"]
        if any_lang:
            langs += [l for l in tracks if l not in langs and l != "live_chat"]
        for lang in langs:
            for t in tracks.get(lang) or []:
                if t.get("ext") in ("vtt", "srt") and t.get("url"):
                    return t["url"]
    return None


def _captions_to_text(raw: str) -> str:
    out, last = [], None
    for line in raw.splitlines():
        line = line.strip()
        if (not line or line.startswith(("WEBVTT", "NOTE", "Kind:", "Language:", "STYLE"))
                or "-->" in line or line.isdigit()):
            continue
        line = re.sub(r"<[^>]+>", "", line).replace("&nbsp;", " ").replace("&amp;", "&").strip()
        if line and line != last:
            out.append(line)
            last = line
    return " ".join(out)


def _download(url: str, key: str, fmt: str, job: dict) -> None:
    """Runs in a worker thread. Updates job["progress"] / job["stage"] as it goes."""

    def hook(d: dict) -> None:
        if d.get("status") == "downloading":
            total = d.get("total_bytes") or d.get("total_bytes_estimate")
            if total:
                job["progress"] = max(job.get("progress", 0), min(95, int(d.get("downloaded_bytes", 0) * 95 / total)))
        elif d.get("status") == "finished":
            job["stage"] = "processing"

    opts = {
        "outtmpl": str(DATA_DIR / f"{key}.src.%(ext)s"),
        # Prefer files that are already H.264 so nothing has to be re-encoded (TikTok labels them h264).
        "format": "ba/b" if fmt == "mp3" else
                  "b[vcodec^=h264]/b[vcodec^=avc1]/bv*[vcodec^=avc1]+ba[acodec^=mp4a]/bv*[vcodec^=h264]+ba/b[ext=mp4]/bv*+ba/b",
        "format_sort": ["res:1080"],          # no need for 4K: faster and smaller
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
        "fragment_retries": 3,
        "concurrent_fragment_downloads": 4,   # speeds up YouTube/X style chunked videos
        "max_filesize": MAX_MB * 1024 * 1024,
        "progress_hooks": [hook],
        "cachedir": False,
    }
    if COOKIES_FILE and Path(COOKIES_FILE).exists():
        opts["cookiefile"] = COOKIES_FILE
    if PROXY_URL:
        opts["proxy"] = PROXY_URL

    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
        if info.get("_type") == "playlist" and info.get("entries"):
            info = next(e for e in info["entries"] if e)
        transcript = ""
        cap_url = _pick_caption_url(info)
        if cap_url:
            try:
                transcript = _captions_to_text(ydl.urlopen(cap_url).read().decode("utf-8", "ignore"))
            except Exception:
                transcript = ""  # captions are a bonus; never fail the download over them

    src = next(iter(sorted(DATA_DIR.glob(f"{key}.src.*"))), None)
    if not src:
        raise RuntimeError(f"Video is bigger than this site's {MAX_MB} MB limit, or has no downloadable file.")
    job["stage"] = "processing"
    dest = DATA_DIR / f"{key}.{fmt}"
    (_make_mp3 if fmt == "mp3" else _make_universal_mp4)(src, dest)
    if transcript:
        (DATA_DIR / f"{key}.txt").write_text(transcript, encoding="utf-8")
    meta = {
        "format": fmt,
        "title": info.get("title") or (info.get("description") or "")[:80] or "video",
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "description": (info.get("description") or "")[:3000],
        "source": info.get("extractor_key"),
        "original_url": url,
        "has_transcript": bool(transcript),
        "created": time.time(),
    }
    (DATA_DIR / f"{key}.json").write_text(json.dumps(meta), encoding="utf-8")


def _meta(key: str) -> dict | None:
    f = DATA_DIR / f"{key}.json"
    if not f.exists():
        return None
    meta = json.loads(f.read_text(encoding="utf-8"))
    return meta if (DATA_DIR / f"{key}.{meta['format']}").exists() else None


def _result(key: str, request: Request) -> dict:
    meta = _meta(key)
    if not meta:
        raise HTTPException(404, "That file has expired. Paste the original link again.")
    fmt, base = meta["format"], _base(request)
    file_url = f"{base}/v/{key}.{fmt}"
    res = {
        "id": key,
        "format": fmt,
        "file_url": file_url,
        "download_url": file_url + "?download=1",
        "transcript_url": f"{base}/v/{key}.txt" if meta.get("has_transcript") else None,
        "title": meta["title"],
        "uploader": meta.get("uploader"),
        "description": meta.get("description"),
        "duration_seconds": meta.get("duration"),
        "thumbnail": meta.get("thumbnail"),
        "source": meta.get("source"),
        "size_mb": round((DATA_DIR / f"{key}.{fmt}").stat().st_size / 1048576, 2),
        "expires_in_hours": KEEP_HOURS,
    }
    res["mp4_url" if fmt == "mp4" else "mp3_url"] = file_url
    return res


# ---------- jobs ----------
async def _run(job: dict, url: str, fmt: str) -> None:
    async with _sem:
        job.update(status="running", stage="downloading")
        try:
            await asyncio.to_thread(_download, url, job["id"], fmt, job)
            job.update(status="done", stage="done", progress=100)
        except yt_dlp.utils.DownloadError as e:
            job.update(status="error", error=_friendly(str(e)))
        except RuntimeError as e:
            job.update(status="error", error=str(e))
        except Exception:
            job.update(status="error", error="Something went wrong on the server. Please try again.")
        finally:
            for f in DATA_DIR.glob(f"{job['id']}.src.*"):
                f.unlink(missing_ok=True)


async def _start(url: str, fmt: str, request: Request) -> dict:
    fmt = (fmt or "mp4").lower()
    if fmt not in ("mp4", "mp3"):
        raise HTTPException(400, "format must be mp4 or mp3")
    url = await asyncio.to_thread(_check_url, url)
    key = _key(url, fmt)
    job = JOBS.get(key)
    if job and job["status"] in ("queued", "running"):
        return job
    if _meta(key):
        return {"id": key, "status": "done", "stage": "done", "progress": 100}
    _rate_limit(request)
    job = {"id": key, "status": "queued", "stage": "queued", "progress": 0, "created": time.time()}
    JOBS[key] = job
    job["task"] = asyncio.create_task(_run(job, url, fmt))
    return job


def _job_view(job: dict, request: Request) -> dict:
    out = {k: job.get(k) for k in ("status", "stage", "progress")}
    out["job_id"] = job["id"]
    if job["status"] == "queued":
        out["queue_position"] = sum(1 for j in JOBS.values()
                                    if j["status"] == "queued" and j["created"] <= job["created"])
    if job["status"] == "done":
        out["result"] = _result(job["id"], request)
    if job["status"] == "error":
        out["error"] = job.get("error")
    return out


async def _convert(url: str, fmt: str, request: Request) -> dict:
    job = await _start(url, fmt, request)
    if job.get("task"):
        await asyncio.shield(job["task"])
    if job["status"] == "error":
        raise HTTPException(422, job["error"])
    return _result(job["id"], request)


# ---------- housekeeping ----------
def _cleanup() -> None:
    now = time.time()
    busy = {j["id"] for j in JOBS.values() if j["status"] in ("queued", "running")}
    files = []
    for f in DATA_DIR.iterdir():
        try:
            st = f.stat()
        except OSError:
            continue
        if f.name[:16] in busy:
            continue
        if st.st_mtime < now - KEEP_HOURS * 3600:
            f.unlink(missing_ok=True)
        else:
            files.append((st.st_mtime, st.st_size, f))
    total = sum(s for _, s, _ in files)
    for _, size, f in sorted(files, key=lambda x: x[0]):   # oldest first
        if total <= DISK_LIMIT_MB * 1048576:
            break
        f.unlink(missing_ok=True)
        total -= size
    for k in [k for k, j in JOBS.items() if j["status"] in ("done", "error") and now - j["created"] > 3600]:
        JOBS.pop(k, None)
    for ip in [ip for ip, ts in _hits.items() if not ts or now - ts[-1] > 3600]:
        _hits.pop(ip, None)


async def _cleanup_loop() -> None:
    while True:
        await asyncio.to_thread(_cleanup)
        await asyncio.sleep(600)


@asynccontextmanager
async def lifespan(_app: FastAPI):
    task = asyncio.create_task(_cleanup_loop())
    yield
    task.cancel()


app = FastAPI(title="LinkMP4", docs_url="/api/docs", redoc_url=None, lifespan=lifespan)


# ---------- routes ----------
@app.get("/", include_in_schema=False)
async def home():
    return FileResponse(STATIC / "index.html")


@app.post("/api/jobs")
async def create_job(body: ConvertIn, request: Request):
    """Start a conversion and return right away. Poll GET /api/jobs/{job_id} for progress."""
    return _job_view(await _start(body.url, body.format, request), request)


@app.get("/api/jobs/{job_id}")
async def job_status(job_id: str, request: Request):
    job = JOBS.get(job_id)
    if job:
        return _job_view(job, request)
    if ID_RE.match(job_id) and _meta(job_id):
        return _job_view({"id": job_id, "status": "done", "stage": "done", "progress": 100}, request)
    raise HTTPException(404, "Unknown or expired job.")


@app.post("/api/convert")
async def convert_post(body: ConvertIn, request: Request):
    """Turn a video link into a direct file link and wait for it (JSON)."""
    return await _convert(body.url, body.format, request)


@app.get("/api/convert")
async def convert_get(url: str, request: Request, format: str = "mp4"):
    """Same as POST, for tools that can only do GET: /api/convert?url=<link>&format=mp4|mp3"""
    return await _convert(url, format, request)


@app.get("/api/mp4")
async def mp4_redirect(url: str, request: Request):
    """Simplest form for AI tools: /api/mp4?url=<link> answers with the MP4 itself (via redirect)."""
    return RedirectResponse((await _convert(url, "mp4", request))["file_url"], status_code=302)


@app.get("/api/mp3")
async def mp3_redirect(url: str, request: Request):
    """/api/mp3?url=<link> answers with the audio as MP3 (via redirect)."""
    return RedirectResponse((await _convert(url, "mp3", request))["file_url"], status_code=302)


@app.api_route("/v/{name}", methods=["GET", "HEAD"])
async def serve_file(name: str, download: int = 0):
    key, _, ext = name.partition(".")
    path = DATA_DIR / f"{key}.{ext}"
    if not ID_RE.match(key) or ext not in MEDIA_TYPES or not path.exists():
        raise HTTPException(404, "This link has expired. Paste the original link again to get a fresh one.")
    headers = {"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"}
    if download:
        meta = _meta(key) or {}
        title = re.sub(r"[^\w\- ]+", "", meta.get("title") or "")[:60].strip() or "video"
        headers["Content-Disposition"] = f"attachment; filename=\"video.{ext}\"; filename*=UTF-8''{quote(title)}.{ext}"
    return FileResponse(path, media_type=MEDIA_TYPES[ext], headers=headers)


@app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
async def llms_txt(request: Request):
    b = _base(request)
    return f"""# LinkMP4
> Turns a TikTok, Instagram, YouTube, X/Twitter, Facebook, Reddit (and 1000+ other sites) video link into a direct MP4 (or MP3) file URL, plus a plain-text transcript when the video has captions.

## How to use (for AI agents)
- GET {b}/api/mp4?url=<URL-encoded video link>  -> redirects to the MP4 file
- GET {b}/api/mp3?url=<URL-encoded video link>  -> redirects to an MP3 of the audio
- GET {b}/api/convert?url=<URL-encoded video link>&format=mp4 -> JSON with file_url, transcript_url (or null), title, description, duration_seconds, thumbnail
- POST {b}/api/convert with JSON {{"url": "<video link>", "format": "mp4"}} -> same JSON
Files look like {b}/v/<id>.mp4, transcripts like {b}/v/<id>.txt. They stay valid for about {KEEP_HOURS:g} hours.
The first request for a long video can take a minute while it downloads.
"""


@app.get("/health", include_in_schema=False)
async def health():
    return {"ok": True, "yt_dlp": yt_dlp.version.__version__,
            "running": sum(1 for j in JOBS.values() if j["status"] == "running"),
            "queued": sum(1 for j in JOBS.values() if j["status"] == "queued")}


@app.exception_handler(HTTPException)
async def http_error(_req: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
