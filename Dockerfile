# Yonderton relay image.
#   docker build -t yonderton .
#   docker run -p 8787:8787 -v yonderton-data:/data yonderton
FROM python:3.13-slim

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    YONDERTON_DB=/data/relay.db \
    YONDERTON_HOST=0.0.0.0 \
    YONDERTON_PORT=8787

WORKDIR /app
COPY pyproject.toml README.md LICENSE NOTICE ./
COPY src ./src

RUN pip install --no-cache-dir . \
    && useradd --system --uid 10001 --home-dir /data town \
    && mkdir -p /data \
    && chown town:town /data

USER town
VOLUME ["/data"]
EXPOSE 8787

HEALTHCHECK --interval=30s --timeout=5s --retries=3 \
    CMD ["python", "-c", "import urllib.request; urllib.request.urlopen('http://127.0.0.1:8787/health', timeout=4)"]

ENTRYPOINT ["yonderton"]
CMD ["relay"]
