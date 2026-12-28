FROM python:3.11-slim

# libgl/libglib needed for trimesh's optional rendering backends; gosu drops
# from root (needed at startup to chown /config and create the PUID/PGID user)
# down to an unprivileged user before the app itself ever runs.
RUN apt-get update && apt-get install -y --no-install-recommends \
    libgl1 libglib2.0-0 libgomp1 curl gosu \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /srv

COPY requirements.txt .
RUN pip install --no-cache-dir -r requirements.txt

COPY app ./app
COPY browser-extension ./browser-extension
COPY entrypoint.sh /entrypoint.sh
COPY model-hub.sh /usr/local/bin/model-hub
RUN chmod +x /entrypoint.sh /usr/local/bin/model-hub \
    && python -c "import app.aon_signin as s, app.aon_signin.seal, cryptography; print('aon_signin', s.SPEC_VERSION)"

ARG VERSION=dev
ENV MODELHUB_VERSION=$VERSION

ENV LIBRARY_PATH=/data \
    CONFIG_PATH=/config \
    MPLCONFIGDIR=/config/matplotlib \
    PYTHONUNBUFFERED=1 \
    PUID=99 \
    PGID=100

VOLUME ["/data", "/config"]
EXPOSE 8420

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD curl -f http://localhost:8420/api/health || exit 1

ENTRYPOINT ["/entrypoint.sh"]
# --no-proxy-headers: uvicorn would otherwise take the client address from X-Forwarded-For sent by 127.0.0.1, and a
# Cloudflare tunnel on the same host would make internet traffic look local. TRUSTED_PROXIES decides instead (S-NET-*).
# --timeout-graceful-shutdown: a request that runs for long (a scan started on the page) must not hold up `docker stop`.
CMD ["uvicorn", "app.main:app", "--host", "0.0.0.0", "--port", "8420", "--no-proxy-headers", "--timeout-graceful-shutdown", "3"]
