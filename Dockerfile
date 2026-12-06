FROM python:3.12-slim

RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
# yt-dlp is left unpinned on purpose: every rebuild pulls the newest version,
# which is what keeps TikTok/Instagram downloads working when those sites change.
RUN pip install --no-cache-dir -U -r requirements.txt

COPY . .
ENV PORT=8000
EXPOSE 8000
CMD uvicorn app:app --host 0.0.0.0 --port ${PORT} --proxy-headers --forwarded-allow-ips="*"
