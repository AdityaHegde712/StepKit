# syntax=docker/dockerfile:1.7
#
# The pipeline worker. `docker build -f infra/worker.Dockerfile .` from the repository
# root -- same context rule as `infra/api.Dockerfile`, and for the same reason.
#
# Base image pinned to an exact patch tag. The digest this tag resolved to when this
# file was written:
#   python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2

# ----------------------------------------------------------------------- base
# Identical to `infra/api.Dockerfile`'s base, instruction for instruction, so the Docker
# layer cache serves one copy of the stepkit-core closure to both builds. Keep them in
# step: the moment one gains an `ENV` the other has not, the heavy layer is built twice.
FROM python:3.12.13-slim-bookworm AS base
ENV PYTHONDONTWRITEBYTECODE=1 \
    PYTHONUNBUFFERED=1 \
    UV_LINK_MODE=copy \
    UV_PYTHON_DOWNLOADS=never \
    UV_COMPILE_BYTECODE=1 \
    PATH="/app/.venv/bin:${PATH}"
WORKDIR /app

# -------------------------------------------------------------------- builder
FROM base AS builder
COPY --from=ghcr.io/astral-sh/uv:0.11.32 /uv /usr/local/bin/uv

COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY apps/api/pyproject.toml apps/api/pyproject.toml
COPY worker/pyproject.toml worker/pyproject.toml

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package stepkit-worker

COPY packages/core packages/core
COPY apps/api apps/api
COPY worker worker

RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package stepkit-worker

# -------------------------------------------------------------------- runtime
FROM base AS runtime

RUN groupadd --system --gid 1000 stepkit \
 && useradd --system --uid 1000 --gid stepkit --home-dir /app --no-create-home stepkit

COPY --from=builder --chown=stepkit:stepkit /app/.venv /app/.venv

# The workspace anchor. See the long comment in `infra/api.Dockerfile`: without these
# two files `stepkit_core.settings.repository_root()` finds no `[tool.uv.workspace]`
# above the installed package and raises, which is exactly what it is designed to do and
# is a container that will not boot.
COPY --chown=stepkit:stepkit pyproject.toml uv.lock ./

COPY --chown=stepkit:stepkit infra/worker_healthcheck.py /app/infra/worker_healthcheck.py

# Same mount point as the API's, so a page image the worker writes is one the API serves.
RUN mkdir -p /app/data/blobs && chown -R stepkit:stepkit /app/data

USER stepkit

# Exec form, no shell, no entrypoint wrapper. `docker stop` sends SIGTERM to PID 1; a
# `sh -c` wrapper that does not `exec` would be PID 1 instead and would swallow it, and
# the drain in `stepkit_worker.__main__.install_signal_handlers` would never run -- which
# is how a job is left in state `claimed` until the visibility timeout expires.
#
# `--max-jobs` is deliberately omitted: it bounds one invocation, and a deployment's
# worker is unbounded. See `stepkit_worker.__main__.parse_args`.
CMD ["python", "-m", "stepkit_worker"]
