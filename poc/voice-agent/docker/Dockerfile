# ==============================================================================
# Nexus Agent Platform — Hardened Control Plane & Worker Container Image
# Phase 3B.2 P0.5 (DEC-001, DEC-005, DEC-006, DEC-007)
# Target runtime: Python 3.12 slim-bookworm
# ==============================================================================

FROM python:3.12-slim-bookworm

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    PYTHONPATH=/app \
    NEXUS_BIND_HOST=0.0.0.0 \
    PORT=8080 \
    NEXUS_METRICS_HOST=0.0.0.0 \
    NEXUS_METRICS_PORT=9090

WORKDIR /app

# Install minimal runtime OS libraries + curl for readiness probe (no build toolchains retained)
RUN apt-get update && apt-get install -y --no-install-recommends \
    ca-certificates \
    curl \
    libpq5 \
    && rm -rf /var/lib/apt/lists/*

# Create unprivileged service account with dedicated UID/GID
RUN groupadd --system --gid 10001 nexus && \
    useradd --system --uid 10001 --gid 10001 --create-home --home-dir /home/nexus --shell /sbin/nologin nexus

# Install strictly pinned Python dependencies with mandatory hash verification (zero bypass fallback)
COPY requirements.lock /app/requirements.lock
RUN pip install --no-cache-dir --require-hashes --no-deps -r /app/requirements.lock

# Copy runtime application modules
COPY src/ /app/src/

# Drop root privileges completely
RUN chown -R nexus:nexus /app
USER nexus

# 8080 = FastAPI Control-Plane ASGI API (edge proxied); 9090 = Internal-only Prometheus /metrics
EXPOSE 8080 9090

HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["curl", "-fsS", "http://127.0.0.1:8080/api/readiness"]

CMD ["python", "-m", "src.web.server"]
