FROM python:3.12-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PYTHONPATH=/app \
    TDC_DATA_DIR=/data \
    TDC_DOWNLOADS_DIR=/downloads \
    TDC_WEB_HOST=0.0.0.0 \
    TDC_WEB_PORT=8080

WORKDIR /app

RUN apt-get update && apt-get install -y --no-install-recommends \
    libssl3 \
    ca-certificates \
    tzdata \
    && rm -rf /var/lib/apt/lists/*

COPY requirements-docker.txt /tmp/requirements-docker.txt
RUN pip install --no-cache-dir -r /tmp/requirements-docker.txt && rm -f /tmp/requirements-docker.txt

COPY app/telegram_download_chat /app/telegram_download_chat

RUN mkdir -p /data /downloads

EXPOSE 8080

VOLUME ["/data", "/downloads"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=3 \
    CMD python -c "import os, urllib.request; port = os.environ.get('TDC_WEB_PORT', '8080'); urllib.request.urlopen(f'http://127.0.0.1:{port}/api/health', timeout=3)" || exit 1

CMD ["python", "-m", "telegram_download_chat", "web"]
