# syntax=docker/dockerfile:1
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    STORAGE_DIR=/app/data \
    LOG_FILE=/app/data/logs/bot.log

# Full FFmpeg (all encoders the bot advertises: mp3, aac, opus, x264, vp9, flac).
RUN apt-get update \
    && apt-get install -y --no-install-recommends ffmpeg ca-certificates \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY main.py start.sh ./
COPY src ./src
COPY bin ./bin

RUN useradd --create-home --uid 10001 mediabot \
    && mkdir -p /app/data \
    && chown -R mediabot:mediabot /app/data \
    && chmod +x /app/start.sh /app/bin/mediabot-warden-linux-x64

USER mediabot

# Polling mode needs no ports. For very small containers use: command: ["sh", "start.sh"]
CMD ["python", "main.py"]
