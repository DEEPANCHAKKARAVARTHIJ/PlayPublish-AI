# Base image pinned by digest (python:3.12-slim). Update the digest deliberately, after
# rebuilding and re-running the test and container-scan jobs.
FROM python:3.12-slim@sha256:5b5fe805d367f8f5a359ded6ab2652b7f9a206453ee6ee789c0045ba6ec15016
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app
WORKDIR /app
# Apply published Debian security updates on top of the pinned base (the CI container scan
# fails on any fixable HIGH/CRITICAL package). Bump the base digest when a newer image ships.
RUN apt-get update     && apt-get upgrade -y --no-install-recommends     && rm -rf /var/lib/apt/lists/*
# Every dependency is pinned with SHA-256 hashes; nothing unpinned is resolved at build time.
COPY requirements/runtime.lock requirements/runtime.lock
RUN pip install --require-hashes --no-deps -r requirements/runtime.lock
COPY alembic.ini ./
COPY backend ./backend
COPY alembic ./alembic
# Run as an unprivileged user that owns only the data volume.
RUN useradd --uid 10001 --no-create-home --shell /usr/sbin/nologin playpublish \
    && mkdir -p /data \
    && chown 10001:10001 /data
USER 10001:10001
EXPOSE 8000
# Forwarded headers are evaluated by the application (TRUSTED_PROXIES), never by uvicorn.
CMD ["uvicorn", "backend.main:app", "--host", "0.0.0.0", "--port", "8000", "--no-proxy-headers"]
