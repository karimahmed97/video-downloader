# Video Downloader - small image: Python + yt-dlp + ffmpeg (+ deno for YouTube).
FROM python:3.12-slim

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    HOST=0.0.0.0 \
    PORT=8080 \
    DOWNLOAD_DIR=/data/downloads \
    YTDLP_JS_RUNTIMES=auto

# ffmpeg merges video+audio and makes the MP3s. Deno is optional but lets
# yt-dlp solve YouTube's JavaScript challenges, which keeps more formats
# available. If the download fails, the build still succeeds without it.
RUN apt-get update \
 && apt-get install -y --no-install-recommends ffmpeg ca-certificates curl unzip \
 && case "$(dpkg --print-architecture)" in \
      amd64) DENO_ARCH=x86_64-unknown-linux-gnu ;; \
      arm64) DENO_ARCH=aarch64-unknown-linux-gnu ;; \
      *)     DENO_ARCH="" ;; \
    esac \
 && if [ -n "$DENO_ARCH" ]; then \
      curl -fsSL "https://github.com/denoland/deno/releases/latest/download/deno-${DENO_ARCH}.zip" -o /tmp/deno.zip \
        && unzip -q /tmp/deno.zip -d /usr/local/bin \
        && chmod +x /usr/local/bin/deno \
        && rm -f /tmp/deno.zip \
        || echo "deno not installed - YouTube will use fewer formats"; \
    fi \
 && apt-get purge -y curl unzip \
 && apt-get autoremove -y \
 && rm -rf /var/lib/apt/lists/*

WORKDIR /app

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY app.py ./
COPY templates ./templates

# Run as an unprivileged user; nothing here needs root.
RUN useradd --create-home --uid 10001 appuser \
 && mkdir -p /data/downloads \
 && chown -R appuser:appuser /app /data
USER appuser

EXPOSE 8080

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8080/api/health', timeout=4).status == 200 else 1)"

CMD ["python", "app.py"]
