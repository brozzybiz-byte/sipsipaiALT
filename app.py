"""LinkMP4 — paste any social media video link, get a clean direct .mp4 link.

Runs yt-dlp on the server, saves the video as a universal H.264/AAC MP4,
and serves it at a stable URL (https://your-site/v/<id>.mp4) that people,
browsers and AI tools can open directly.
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
from pathlib import Path
from urllib.parse import quote, urlparse

import yt_dlp
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse, PlainTextResponse, RedirectResponse
from pydantic import BaseModel

# ---------- settings (all optional, set as environment variables) ----------
DATA_DIR = Path(os.getenv("DATA_DIR", "/tmp/linkmp4"))
KEEP_HOURS = float(os.getenv("KEEP_HOURS", "24"))          # how long MP4 links stay alive
MAX_MB = int(os.getenv("MAX_MB", "1000"))                  # skip videos bigger than this
MAX_CONCURRENT = int(os.getenv("MAX_CONCURRENT", "1"))     # downloads running at once (1 fits the free 512 MB plan)
MAX_HEIGHT = int(os.getenv("MAX_HEIGHT", "1280"))          # re-encoded videos are scaled to fit this (saves memory)
RATE_LIMIT_PER_HOUR = int(os.getenv("RATE_LIMIT_PER_HOUR", "0"))  # per visitor IP, 0 = unlimited
COOKIES_FILE = os.getenv("COOKIES_FILE") or None           # cookies.txt for login-only posts
PUBLIC_URL = os.getenv("PUBLIC_URL", "").rstrip("/")       # e.g. https://linkmp4.onrender.com

DATA_DIR.mkdir(parents=True, exist_ok=True)
STATIC = Path(__file__).parent / "static"
ID_RE = re.compile(r"^[a-f0-9]{16}$")
ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

app = FastAPI(title="LinkMP4", docs_url="/api/docs", redoc_url=None)
_sem = asyncio.Semaphore(MAX_CONCURRENT)
_locks: dict[str, asyncio.Lock] = {}
_hits: dict[str, list[float]] = {}


class ConvertIn(BaseModel):
    url: str


# ---------- helpers ----------
def _video_id(url: str) -> str:
    return hashlib.sha1(url.strip().encode()).hexdigest()[:16]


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


def _probe_codecs(path: Path) -> tuple[str, str]:
    def one(sel: str) -> str:
        r = subprocess.run(
            ["ffprobe", "-v", "error", "-select_streams", sel, "-show_entries",
             "stream=codec_name", "-of", "csv=p=0", str(path)],
            capture_output=True, text=True)
        return r.stdout.strip().splitlines()[0] if r.stdout.strip() else ""
    return one("v:0"), one("a:0")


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
    tmp = dest.with_suffix(".part.mp4")
    r = subprocess.run(["ffmpeg", "-y", "-v", "error", "-i", str(src), "-map", "0:v:0", "-map", "0:a:0?",
                        *vargs, *aargs, "-movflags", "+faststart", str(tmp)], capture_output=True, text=True)
    if r.returncode != 0:
        tmp.unlink(missing_ok=True)
        raise RuntimeError("Couldn't convert the video to MP4.")
    tmp.replace(dest)
    if src != dest:
        src.unlink(missing_ok=True)


def _download(url: str, vid: str) -> dict:
    opts = {
        "outtmpl": str(DATA_DIR / f"{vid}.src.%(ext)s"),
        # Prefer files that are already H.264 so nothing has to be re-encoded (TikTok labels them h264).
        "format": "b[vcodec^=h264]/b[vcodec^=avc1]/bv*[vcodec^=avc1]+ba[acodec^=mp4a]/bv*[vcodec^=h264]+ba/b[ext=mp4]/bv*+ba/b",
        "merge_output_format": "mp4",
        "noplaylist": True,
        "quiet": True,
        "no_warnings": True,
        "noprogress": True,
        "socket_timeout": 30,
        "retries": 3,
        "max_filesize": MAX_MB * 1024 * 1024,
    }
    if COOKIES_FILE and Path(COOKIES_FILE).exists():
        opts["cookiefile"] = COOKIES_FILE
    with yt_dlp.YoutubeDL(opts) as ydl:
        info = ydl.extract_info(url, download=True)
    if info.get("_type") == "playlist" and info.get("entries"):
        info = next(e for e in info["entries"] if e)
    src = next(iter(sorted(DATA_DIR.glob(f"{vid}.src.*"))), None)
    if not src:
        raise RuntimeError(f"Video is bigger than this site's {MAX_MB} MB limit, or has no downloadable file.")
    _make_universal_mp4(src, DATA_DIR / f"{vid}.mp4")
    meta = {
        "title": info.get("title") or info.get("description", "")[:80] or "video",
        "uploader": info.get("uploader") or info.get("channel"),
        "duration": info.get("duration"),
        "thumbnail": info.get("thumbnail"),
        "source": info.get("extractor_key"),
        "original_url": url,
        "created": time.time(),
    }
    (DATA_DIR / f"{vid}.json").write_text(json.dumps(meta))
    return meta


async def _convert(url: str, request: Request) -> dict:
    url = _check_url(url)
    vid = _video_id(url)
    mp4, meta_f = DATA_DIR / f"{vid}.mp4", DATA_DIR / f"{vid}.json"
    lock = _locks.setdefault(vid, asyncio.Lock())
    async with lock:
        if not (mp4.exists() and meta_f.exists()):
            _rate_limit(request)
            async with _sem:
                try:
                    await asyncio.to_thread(_download, url, vid)
                except yt_dlp.utils.DownloadError as e:
                    msg = ANSI_RE.sub("", str(e)).replace("ERROR: ", "")
                    raise HTTPException(422, f"Couldn't get that video: {msg[:300]}")
                except RuntimeError as e:
                    raise HTTPException(422, str(e))
                finally:
                    for f in DATA_DIR.glob(f"{vid}.src.*"):
                        f.unlink(missing_ok=True)
    _locks.pop(vid, None)
    meta = json.loads(meta_f.read_text())
    mp4_url = f"{_base(request)}/v/{vid}.mp4"
    return {
        "id": vid,
        "mp4_url": mp4_url,
        "download_url": mp4_url + "?download=1",
        "title": meta["title"],
        "uploader": meta.get("uploader"),
        "duration_seconds": meta.get("duration"),
        "thumbnail": meta.get("thumbnail"),
        "source": meta.get("source"),
        "size_mb": round(mp4.stat().st_size / 1048576, 2),
        "expires_in_hours": KEEP_HOURS,
    }


async def _cleanup_loop() -> None:
    while True:
        cutoff = time.time() - KEEP_HOURS * 3600
        for f in DATA_DIR.iterdir():
            try:
                if f.stat().st_mtime < cutoff:
                    f.unlink()
            except OSError:
                pass
        await asyncio.sleep(1800)


@app.on_event("startup")
async def _startup() -> None:
    asyncio.create_task(_cleanup_loop())


# ---------- routes ----------
@app.get("/", include_in_schema=False)
async def home():
    return FileResponse(STATIC / "index.html")


@app.post("/api/convert")
async def convert_post(body: ConvertIn, request: Request):
    """Turn a video link into a direct MP4 link (JSON)."""
    return await _convert(body.url, request)


@app.get("/api/convert")
async def convert_get(url: str, request: Request):
    """Same as POST, for tools that can only do GET: /api/convert?url=<link>"""
    return await _convert(url, request)


@app.get("/api/mp4")
async def mp4_redirect(url: str, request: Request):
    """Simplest form for AI tools: /api/mp4?url=<link> answers with the MP4 itself (via redirect)."""
    res = await _convert(url, request)
    return RedirectResponse(res["mp4_url"], status_code=302)


@app.get("/v/{name}")
async def serve_video(name: str, download: int = 0):
    vid = name.removesuffix(".mp4")
    path = DATA_DIR / f"{vid}.mp4"
    if not ID_RE.match(vid) or not path.exists():
        raise HTTPException(404, "This MP4 link has expired. Paste the original link again to get a fresh one.")
    headers = {"Cache-Control": "public, max-age=3600", "Access-Control-Allow-Origin": "*"}
    if download:
        title = "video"
        meta_f = DATA_DIR / f"{vid}.json"
        if meta_f.exists():
            title = re.sub(r'[^\w\- ]+', "", json.loads(meta_f.read_text())["title"])[:60].strip() or "video"
        headers["Content-Disposition"] = f"attachment; filename=\"video.mp4\"; filename*=UTF-8''{quote(title)}.mp4"
    return FileResponse(path, media_type="video/mp4", headers=headers)


@app.get("/llms.txt", response_class=PlainTextResponse, include_in_schema=False)
async def llms_txt(request: Request):
    b = _base(request)
    return f"""# LinkMP4
> Turns a TikTok, Instagram, YouTube, X/Twitter, Facebook, Reddit (and 1000+ other sites) video link into a direct MP4 file URL.

## How to use (for AI agents)
- GET {b}/api/mp4?url=<URL-encoded video link>  -> redirects to the MP4 file
- GET {b}/api/convert?url=<URL-encoded video link> -> JSON with mp4_url, title, duration_seconds, thumbnail
- POST {b}/api/convert with JSON {{"url": "<video link>"}} -> same JSON
MP4 links look like {b}/v/<id>.mp4 and stay valid for about {KEEP_HOURS:g} hours.
"""


@app.get("/health", include_in_schema=False)
async def health():
    return {"ok": True, "yt_dlp": yt_dlp.version.__version__}


@app.exception_handler(HTTPException)
async def http_error(_req: Request, exc: HTTPException):
    return JSONResponse({"error": exc.detail}, status_code=exc.status_code)
