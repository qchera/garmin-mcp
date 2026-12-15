# garmin-mcp HTTP server image (stage B on the Hetzner VPS, D9). Runbook: docs/deploy/hetzner.md.
# No secrets in the image: GARMIN_MCP_TOKEN comes from an env_file at run time, the Garmin token
# file from a bind mount at /data/garminconnect; the widget's reports (D11) go to the bind mount
# /data/reports.
#
# Pattern: uv's multi-stage Docker guide (https://docs.astral.sh/uv/guides/integration/docker/),
# non-editable install, only the venv is copied into the runtime stage, no uv at run time.

ARG PYTHON_IMAGE=python:3.12.16-slim-trixie

FROM ${PYTHON_IMAGE} AS builder
# uv 0.13.x, matching the uv_build>=0.13.10,<0.14 build backend in pyproject.toml.
COPY --from=ghcr.io/astral-sh/uv:0.13.14 /uv /bin/uv
ENV UV_COMPILE_BYTECODE=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=0 \
    UV_PROJECT_ENVIRONMENT=/app/.venv
WORKDIR /src

# Dependencies first (cached layer while only the code changes).
RUN --mount=type=cache,target=/root/.cache/uv \
    --mount=type=bind,source=uv.lock,target=uv.lock \
    --mount=type=bind,source=pyproject.toml,target=pyproject.toml \
    uv sync --frozen --no-dev --no-editable --no-install-project

COPY pyproject.toml uv.lock README.md LICENSE ./
COPY src ./src
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable


FROM ${PYTHON_IMAGE}
RUN groupadd --system --gid 10001 garmin \
    && useradd --system --uid 10001 --gid 10001 --no-create-home --home-dir /nonexistent \
       --shell /usr/sbin/nologin garmin \
    && install -d -o 10001 -g 10001 -m 700 /data/garminconnect /data/reports

COPY --from=builder /app/.venv /app/.venv

ENV PATH=/app/.venv/bin:$PATH \
    PYTHONUNBUFFERED=1 \
    PYTHONDONTWRITEBYTECODE=1 \
    GARMINTOKENS=/data/garminconnect \
    GARMIN_MCP_HOST=127.0.0.1 \
    GARMIN_MCP_PORT=8000

USER 10001:10001

# /health needs no token and returns no data. Python, because the slim image has no curl.
HEALTHCHECK --interval=30s --timeout=5s --start-period=15s --retries=3 \
    CMD ["python", "-c", "import os, urllib.request; urllib.request.urlopen(f\"http://127.0.0.1:{os.environ.get('GARMIN_MCP_PORT', '8000')}/health\", timeout=4)"]

ENTRYPOINT ["garmin-mcp", "--http"]
