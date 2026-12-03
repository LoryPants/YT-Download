FROM python:3.11-slim

LABEL app="ytfetch"

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    YTFETCH_DOWNLOAD_DIR=/downloads \
    YTFETCH_DATA_DIR=/data \
    YTFETCH_HOST=0.0.0.0 \
    YTFETCH_PORT=5000

RUN apt-get update && \
    apt-get install -y --no-install-recommends ffmpeg nodejs ca-certificates && \
    rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py auth.py config.py downloader.py folder_picker.py player.py ./

RUN mkdir -p /downloads /data

EXPOSE 5000

VOLUME ["/downloads", "/data"]

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD python -c "import urllib.request; urllib.request.urlopen('http://127.0.0.1:5000/', timeout=3)" || exit 1

CMD ["python", "-B", "-u", "app.py"]
