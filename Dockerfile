# syntax=docker/dockerfile:1.6
#
# Multi-stage build for the Excel Assistant.
#
# Stages:
#   - frontend-builder: builds the React/Vite SPA into a static `dist/`
#   - app           : FastAPI backend + MCP server (default target)
#   - web           : nginx serving the SPA and proxying /api to `app`
#
# Build either target explicitly:
#     docker build --target app -t excel-app .
#     docker build --target web -t excel-web .

# ---------------------------------------------------------------------------
# Stage 1 - Frontend build
# ---------------------------------------------------------------------------
FROM node:20-bookworm-slim AS frontend-builder

WORKDIR /build

COPY demo/ExcelAssistant/package.json demo/ExcelAssistant/package-lock.json ./
RUN npm ci --no-audit --no-fund

COPY demo/ExcelAssistant/ ./
RUN npm run build


# ---------------------------------------------------------------------------
# Stage 2 - Python backend (default target)
# ---------------------------------------------------------------------------
FROM python:3.12-slim-bookworm AS app

ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    PIP_NO_CACHE_DIR=1 \
    PIP_DISABLE_PIP_VERSION_CHECK=1 \
    EXCEL_ASSISTANT_DATA_DIR=/data \
    PORT=8000

# Minimal system deps for openpyxl/google-auth wheels and healthchecks.
RUN apt-get update \
    && apt-get install -y --no-install-recommends \
        ca-certificates \
        curl \
        tini \
    && rm -rf /var/lib/apt/lists/*

WORKDIR /app

# Install Python deps first to leverage layer cache.
COPY requirements.txt ./
RUN pip install -r requirements.txt

# Copy the project and install the local package.
COPY pyproject.toml README.md ./
COPY excel_agent/ ./excel_agent/
COPY excel_mcp/ ./excel_mcp/
COPY demo/ ./demo/

RUN pip install --no-deps -e .

# Runtime data directory (uploads/outputs). The compose file mounts a
# named volume here so files survive container restarts and can be
# inspected from the host if needed.
RUN mkdir -p /data/uploads /data/outputs \
    && useradd --system --uid 10001 --create-home --home-dir /home/excel excel \
    && chown -R excel:excel /app /data

USER excel

EXPOSE 8000

HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=5 \
    CMD curl -fsS http://127.0.0.1:8000/api/health || exit 1

ENTRYPOINT ["/usr/bin/tini", "--"]
CMD ["python", "-m", "uvicorn", "demo.ExcelAssistant.server:app", \
     "--host", "0.0.0.0", "--port", "8000", "--proxy-headers", \
     "--forwarded-allow-ips", "*"]


# ---------------------------------------------------------------------------
# Stage 3 - Nginx serving the SPA + reverse-proxying /api to `app`
# ---------------------------------------------------------------------------
FROM nginx:1.27-alpine AS web

# Static SPA build.
COPY --from=frontend-builder /build/dist/ /usr/share/nginx/html/

# Reverse-proxy + SPA fallback config.
COPY deploy/nginx.conf /etc/nginx/conf.d/default.conf

EXPOSE 80

HEALTHCHECK --interval=30s --timeout=5s --start-period=10s --retries=5 \
    CMD wget -qO- http://127.0.0.1/healthz >/dev/null 2>&1 || exit 1
