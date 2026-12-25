# Yonderton relay image.
#   docker build -t yonderton .
#   docker run -p 8787:8787 -v yonderton-data:/data yonderton
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    YONDERTON_DB=/data/relay.db \
    YONDERTON_HOST=0.0.0.0 \
    YONDERTON_RUN_AS=10001

WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --home-dir /data town \
    && mkdir -p /data \
    && chown town:town /data

# Keep /data on a volume. There is no VOLUME line, because some hosts (Railway) refuse it.
# Started as root, for example because the host mounts volumes as root, the relay takes over
# /data and continues as YONDERTON_RUN_AS.
USER town
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request as r; r.urlopen('http://127.0.0.1:' + (os.environ.get('YONDERTON_PORT') or os.environ.get('PORT') or '8787') + '/health', timeout=4)"]

ENTRYPOINT ["yonderton"]
CMD ["relay"]
