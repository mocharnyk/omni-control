# syntax=docker/dockerfile:1
# Omni dashboard + delta-farmer engine. Build from the repository root:
#   docker compose -f deploy/docker-compose.yml build
# Linux verification of the whole test suite (incl. POSIX signal tests):
#   docker build -f deploy/Dockerfile --target test .

# --- Frontend -----------------------------------------------------------------
FROM node:24-slim AS web
WORKDIR /web
COPY dashboard/web/package.json dashboard/web/package-lock.json ./
RUN npm ci --no-audit --no-fund
COPY dashboard/web/ ./
RUN npm run lint && npm run build

# --- Python runtime -----------------------------------------------------------
FROM python:3.14-slim AS app
COPY --from=ghcr.io/astral-sh/uv:0.12 /uv /usr/local/bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PROJECT_ENVIRONMENT=/opt/venv \
    PATH=/opt/venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    DF_TELEMETRY=0 \
    DF_NO_UPDATE_NOTIFIER=1 \
    DASH_STATIC_DIR=/app/dashboard/web/dist \
    DASH_DATA_DIR=/app/data \
    DASH_RUNTIME_DIR=/app/runtime \
    HOME=/home/app

WORKDIR /app
COPY pyproject.toml uv.lock readme.md ./
RUN uv sync --locked --no-install-project --no-default-groups --group dashboard

COPY apps ./apps
COPY clients ./clients
COPY lib ./lib
COPY strategy ./strategy
COPY scripts ./scripts
COPY config.example.toml ./
COPY dashboard ./dashboard
COPY --from=web /web/dist ./dashboard/web/dist

# Non-root; secrets never enter the image (DF_CONFIG_PASSWORD comes from .env at runtime).
RUN useradd --uid 10001 --create-home --home-dir /home/app app \
 && mkdir -p /app/data /app/runtime /app/.cache /app/configs /home/app/.local/share/delta-farmer \
 && chown -R app:app /app/data /app/runtime /app/.cache /app/configs /home/app \
 && rm -rf /app/dashboard/web/node_modules /app/dashboard/tests

USER app
EXPOSE 8000
HEALTHCHECK --interval=30s --timeout=5s --start-period=20s --retries=3 \
  CMD python -c "import urllib.request,sys; sys.exit(0 if urllib.request.urlopen('http://127.0.0.1:8000/api/health', timeout=4).status == 200 else 1)"
CMD ["python", "-m", "dashboard", "serve", "--host", "0.0.0.0", "--port", "8000"]

# --- Tests (Linux) ------------------------------------------------------------
FROM app AS test
USER root
RUN uv sync --locked --no-install-project --group dashboard --group test --group lint
COPY tests ./tests
COPY dashboard/tests ./dashboard/tests
RUN chown -R app:app /app
USER app
RUN ruff check . && ty check && pytest -q
