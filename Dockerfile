# Build stage: dependencies into a venv (psycopg-binary brings its own libpq: no compiler, no client headers)
FROM python:3.14-slim AS build

COPY --from=ghcr.io/astral-sh/uv:0.12.1 /uv /bin/uv

ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never

WORKDIR /app
COPY pyproject.toml uv.lock ./
RUN uv sync --locked --no-dev --no-install-project


# Runtime stage: the venv and the code
FROM python:3.14-slim

ENV PYTHONUNBUFFERED=1 \
    PATH="/app/.venv/bin:$PATH"

WORKDIR /app
COPY --from=build /app/.venv /app/.venv
COPY . .

RUN useradd --system --create-home --uid 1000 app \
    && mkdir -p staticfiles media \
    && chown -R app:app staticfiles media
USER app

ARG APP_VERSION=dev
ENV APP_VERSION=${APP_VERSION}

EXPOSE 8000
HEALTHCHECK --interval=10s --timeout=5s --start-period=30s --retries=5 \
    CMD python -c "import urllib.request,sys; sys.exit(urllib.request.urlopen('http://127.0.0.1:8000/api/health/', timeout=4).status != 200)"
ENTRYPOINT ["sh", "./docker/entrypoint.sh"]
# granian (HTTP and WebSocket in Rust; uvloop): less CPU per request than uvicorn, which matters when the app's CPU
# is the limit. asginl: Django has no lifespan handler. Keep-alive connections stay open until Caddy closes them, so no
# 502 "connection reset" when Caddy reuses an idle one (uvicorn closed them after 5 s). HTTP requests are capped in
# config/asgi.py (not by the server: an open WebSocket, one per tab, must not take a slot).
# Worker processes: WEB_CONCURRENCY. Python runs on one core per process, so one per core: the server has 4 cores
# (4 processes: ~0.4 GB idle, ~0.6 GB under 300 visitors in the prod-like load test)
ENV WEB_CONCURRENCY=4
CMD ["sh", "-c", "exec granian config.asgi:application --interface asginl --host 0.0.0.0 --port 8000 --loop uvloop --workers \"$WEB_CONCURRENCY\""]
