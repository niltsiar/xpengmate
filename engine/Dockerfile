# The XPENG engine: the telemetry of the Home Assistant integration in, the
# Tesla-compatible provider API out. It shares no code with xpengmate's Elixir
# image; the two talk over HTTP on the compose network.
FROM python:3.12-slim AS base

ENV PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    PIP_NO_CACHE_DIR=1

WORKDIR /app

RUN apt-get update \
    && apt-get install -y --no-install-recommends ca-certificates \
    && rm -rf /var/lib/apt/lists/*

COPY requirements.txt ./
RUN pip install --no-cache-dir -r requirements.txt

COPY xpeng_engine ./xpeng_engine

# /data is the single mount point: config/ and state/ below it.
VOLUME ["/data"]

EXPOSE 8201

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
    CMD python -c "import urllib.request,sys;sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8201/healthz',timeout=4).status==200 else 1)"

CMD ["python", "-m", "xpeng_engine"]
