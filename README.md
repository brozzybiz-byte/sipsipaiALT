# LinkMP4

Paste a TikTok, Instagram, YouTube, X/Twitter, Facebook or Reddit link and get a direct file link,
like `https://your-site.onrender.com/v/3f9a1c22b8e04d71.mp4`, that anyone, or any AI tool, can open.

Under the hood it uses **yt-dlp** (downloads from 1000+ sites) and **ffmpeg** (makes every file a
standard H.264/AAC MP4 that plays everywhere). It doesn't use vidIQ or any paid service.

## What's new in v2
- **Live progress bar.** Long videos run as a background job, so the page never times out.
- **MP3 option** for audio only (handy for transcribing or music).
- **Transcript** as plain text when the video has captions, plus the post's caption, both one tap to copy.
- **Paste button** and a **Recent** list (last 8 links, kept in your browser).
- **Self-updating downloader.** yt-dlp updates itself each time the server starts, so TikTok/Instagram
  fixes arrive without redeploying.
- **Faster.** It prefers files that are already MP4/H.264 (no re-encoding), caps at 1080p, and downloads
  chunked videos 4 pieces at a time.
- **Safer on the free plan.** Memory-light encoding, a queue (1 download at a time by default), and
  automatic clean-up when storage gets full.
- **Clearer errors** ("This video is private", "needs a login", and so on).

---

## Updating your live site (after changing files)

1. Go to your repo on GitHub and click **Add file → Upload files**.
2. Drag in the changed files: `app.py`, `Dockerfile`, `README.md`, and the `static` folder.
3. Click **Commit changes**. Render notices and redeploys by itself in a few minutes.

## Keep it awake (optional, free)

Free Render sites sleep after 15 minutes with no visitors. To keep yours awake, make a free account at
**uptimerobot.com**, add an **HTTP monitor** for `https://YOUR-SITE.onrender.com/health`, every 5 minutes.
One always-on free service fits inside Render's free monthly hours.

## First-time setup (Render, free)

1. Upload everything in this folder to a GitHub repository.
2. On **render.com**: **New + → Blueprint**, pick the repo, **Deploy Blueprint**.
3. When it says **Live**, open the `onrender.com` link.

It's a normal Docker app, so it also runs on Railway, Fly.io, Koyeb or any VPS
(`docker build -t linkmp4 . && docker run -p 8000:8000 linkmp4`).

---

## How AI tools use it

| Call | What you get |
|---|---|
| `GET /api/mp4?url=<video link>` | Redirects straight to the MP4 file |
| `GET /api/mp3?url=<video link>` | Redirects straight to an MP3 of the audio |
| `GET /api/convert?url=<video link>&format=mp4` | JSON: `file_url`, `transcript_url`, `title`, `description`, `duration_seconds`, `thumbnail` |
| `POST /api/jobs` with `{"url": "...", "format": "mp4"}` | Starts a job right away; poll `GET /api/jobs/<job_id>` for progress |
| `/llms.txt` | Plain-text instructions written for AI agents |
| `/api/docs` | Interactive API docs |

You can also share `https://your-site/?url=<video link>` (add `&format=mp3` for audio) and the page
starts converting as soon as it opens.

## Settings (Render → Environment)

| Variable | Default | What it does |
|---|---|---|
| `KEEP_HOURS` | `24` | How long links stay alive before files are deleted |
| `MAX_MB` | `1000` | Videos larger than this are refused |
| `MAX_CONCURRENT` | `1` | Downloads at the same time (raise to 2–3 on a paid plan) |
| `MAX_HEIGHT` | `1280` | Size cap for videos that must be re-encoded |
| `DISK_LIMIT_MB` | `3000` | Oldest files are removed above this |
| `RATE_LIMIT_PER_HOUR` | `0` | New videos per visitor per hour. `0` = unlimited |
| `PUBLIC_URL` | (auto) | Your site's address, if links come out wrong behind a custom domain |
| `COOKIES_FILE` | (none) | Path to a `cookies.txt` for posts that need a login (some Instagram) |
| `PROXY_URL` | (none) | Send downloads through a proxy (`http://user:pass@host:port`) when sites block your server |

## Things worth knowing
- **Private posts, photo slideshows and some login-only Instagram posts** won't work.
- **Transcripts** only appear when the platform has captions for that video (most YouTube videos, some TikToks).
- **"Unlimited" has real limits:** your host's bandwidth and disk, and platforms may slow down server IPs
  that download a lot. If it gets popular, turn on `RATE_LIMIT_PER_HOUR` and move to a paid plan.
- **Legal:** only download content you own or have permission to use, and follow each platform's terms.
