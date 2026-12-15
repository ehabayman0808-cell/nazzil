FROM python:3.11-slim

# ffmpeg is required to merge separate video and audio streams (1080p and up).
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app
COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py index.html ./
COPY start.sh .
RUN chmod +x start.sh

ENV PORT=8000 \
    MAX_FILESIZE_MB=500 \
    JOB_TTL_MIN=60

EXPOSE 8000
CMD ["./start.sh"]
