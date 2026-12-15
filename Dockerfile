FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -U -r requirements.txt

COPY . .
ENV PORT=8000 PYTHONUNBUFFERED=1
EXPOSE 8000
# Every time the server starts (deploys, and each wake-up on the free plan) it grabs the newest
# yt-dlp first, so TikTok/Instagram fixes arrive without you redeploying. If that fails, it starts anyway.
CMD pip install --no-cache-dir -q -U "yt-dlp[default]" || true; \
    exec uvicorn app:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips="*"
