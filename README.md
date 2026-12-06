# LinkMP4

Paste a TikTok, Instagram, YouTube, X/Twitter, Facebook or Reddit link and get a direct MP4 link,
like `https://your-site.onrender.com/v/3f9a1c22b8e04d71.mp4`, that anyone, or any AI tool, can open.

Under the hood it uses **yt-dlp** (downloads from 1000+ sites) and **ffmpeg** (makes every file a
standard H.264/AAC MP4 that plays everywhere).

---

## Put it online for free (Render, about 10 minutes, no coding)

1. **Make a GitHub account** at github.com if you don't have one.
2. **Create a new repository** (the green "New" button). Name it `linkmp4` and make it Public.
3. On the new repo page click **"uploading an existing file"**, drag in **everything in this folder**
   (including the `static` folder), then click **Commit changes**.
4. Go to **render.com** and sign up with your GitHub account.
5. Click **New + → Blueprint**, pick your `linkmp4` repo and click **Apply**.
   Render reads `render.yaml` and builds it automatically (first build takes ~5 minutes).
6. When it says **Live**, open the `https://linkmp4-xxxx.onrender.com` link. That's your public site.

Optional: in Render → your service → **Settings → Custom Domains** you can attach your own domain.

> Free Render sites go to sleep after ~15 minutes of no visitors; the next visit takes about a minute
> to wake up. The $7/month plan stays awake and is faster.

### Other hosts
It's a normal Docker app, so it also runs on **Railway**, **Fly.io**, **Koyeb**, or any VPS
(`docker build -t linkmp4 . && docker run -p 8000:8000 linkmp4`).

### Run on your own computer
```
pip install -r requirements.txt     # also install ffmpeg
uvicorn app:app --reload
```
Then open http://localhost:8000

---

## How AI tools use it

Every MP4 link is a plain public file. On top of that, agents can call:

| Call | What you get |
|---|---|
| `GET /api/mp4?url=<video link>` | Redirects straight to the MP4 file |
| `GET /api/convert?url=<video link>` | JSON: `mp4_url`, `title`, `duration_seconds`, `thumbnail`, `size_mb` |
| `POST /api/convert` with `{"url": "<video link>"}` | Same JSON |
| `/llms.txt` | Plain-text instructions written for AI agents |
| `/api/docs` | Interactive API docs |

You can also share `https://your-site/?url=<video link>` and the page converts it on open.

---

## Settings (Render → Environment)

| Variable | Default | What it does |
|---|---|---|
| `KEEP_HOURS` | `24` | How long MP4 links stay alive before files are deleted |
| `MAX_MB` | `1000` | Videos larger than this are refused |
| `MAX_CONCURRENT` | `3` | Downloads that run at the same time |
| `RATE_LIMIT_PER_HOUR` | `0` | Max new videos per visitor per hour. `0` = unlimited |
| `PUBLIC_URL` | (auto) | Your site's address, if links come out wrong behind a custom domain |
| `COOKIES_FILE` | (none) | Path to a `cookies.txt` for posts that need a login (some Instagram) |

---

## Things worth knowing

- **Keep yt-dlp fresh.** TikTok and Instagram change their sites often. When downloads start failing,
  click **Manual Deploy → Clear build cache & deploy** on Render; that installs the newest yt-dlp.
- **"Unlimited" has real limits.** Your host's bandwidth and disk are the cap, and platforms
  sometimes block or slow down server IPs that download a lot. If the site gets popular, turn on
  `RATE_LIMIT_PER_HOUR` and move to a paid plan.
- **Private posts, photo slideshows and some login-only Instagram posts won't work** without cookies.
- **Legal:** downloading other people's videos can break the platforms' terms and copyright.
  The page tells visitors to only download content they own or have permission to use. If you run
  it publicly, add a contact email so people can ask for removals.
