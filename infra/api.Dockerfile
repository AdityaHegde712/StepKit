# syntax=docker/dockerfile:1.7
#
# The HTTP service. `docker build -f infra/api.Dockerfile .` from the repository root --
# the context is the workspace root, never `apps/api`, because `uv sync --frozen` needs
# the root `pyproject.toml`, `uv.lock` and every member's `pyproject.toml` in one tree.
#
# Base image pinned to an exact patch tag, not `:latest` and not `:3.12` (D-004 fixes
# 3.12 and `.python-version` fixes 3.12.13). The digest this tag resolved to when this
# file was written:
#   python:3.12.13-slim-bookworm@sha256:4766d8b510c428e595d74b9cc5bbb2fae8e26316fffb4adc89908d79aacd58a2
# A digest pin is deliberately NOT used in the FROM line: it would freeze the image past
# every Debian security update with nothing in the repository reporting that, which on a
# service that parses untrusted PDFs (D-021) is the worse of the two risks. The tag is
# exact, so the Python version cannot move; only the distro layer beneath it does.

# ----------------------------------------------------------------------- base
# `base` exists so the builder and the runtime share one parent layer and one set of
# interpreter settings. It is byte-identical to `infra/worker.Dockerfile`'s base up to
# the `--package` argument, which is what lets the Docker layer cache serve the heavy
# stepkit-core closure (PyMuPDF, onnxruntime, numpy, networkx -- D-022) to both builds
# from one copy on disk. A separate shared base *image* was rejected: it needs a third
# Dockerfile and a build ordering compose cannot express, to buy what the cache already
# gives.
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

# Manifests first, source second. The dependency closure changes when `uv.lock` does;
# the source changes on every commit. Splitting them is the difference between a rebuild
# that re-resolves PyMuPDF's wheel set and one that does not.
COPY pyproject.toml uv.lock ./
COPY packages/core/pyproject.toml packages/core/pyproject.toml
COPY apps/api/pyproject.toml apps/api/pyproject.toml
COPY worker/pyproject.toml worker/pyproject.toml

# `--frozen` is the reproducibility guarantee: it fails rather than re-resolving when
# `uv.lock` disagrees with the manifests, so an image can never be built from a
# dependency set nobody locked. `--no-dev` leaves pytest, ruff, mypy and testcontainers
# out of a runtime image. `--no-install-workspace` installs the dependencies and not the
# workspace members, so this layer survives a source-only change.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-install-workspace --package stepkit-api

COPY packages/core packages/core
COPY apps/api apps/api
COPY worker worker

# `--no-editable` builds and installs real wheels. An editable install would point
# site-packages at `/app/apps/api`, which makes the runtime stage carry the source tree
# for no benefit and makes "what is installed" depend on what happens to be on disk.
RUN --mount=type=cache,target=/root/.cache/uv \
    uv sync --frozen --no-dev --no-editable --package stepkit-api

# -------------------------------------------------------------------- runtime
FROM base AS runtime

# Non-root. The service writes exactly one place -- the blob volume -- and reads
# untrusted PDF bytes through a C parser (D-021), so root in the container buys nothing
# and costs the whole filesystem if that parser is ever wrong.
RUN groupadd --system --gid 1000 stepkit \
 && useradd --system --uid 1000 --gid stepkit --home-dir /app --no-create-home stepkit

COPY --from=builder --chown=stepkit:stepkit /app/.venv /app/.venv

# `pyproject.toml` and `uv.lock` are NOT leftovers. `stepkit_core.settings` anchors every
# relative path by walking up from its own file for the `pyproject.toml` that declares
# `[tool.uv.workspace]`, corroborated by `uv.lock` beside it (D-024.1). The venv lives at
# `/app/.venv`, so `/app` is that ancestor; without these two files `load_settings()`
# raises `SettingsError` at import of the settings object -- and it is called
# unconditionally, for absolute paths as well as relative ones. Deleting them to save
# 400 KB stops the container booting.
COPY --chown=stepkit:stepkit pyproject.toml uv.lock ./

# Alembic lives in this image so migrations can run as their own short-lived container
# (see `infra/docker-compose.yml`, service `migrate`) rather than inside the API process.
# `alembic.ini` resolves `script_location` against the process working directory, which
# is why both files are at the paths `WORKDIR /app` expects.
COPY --chown=stepkit:stepkit alembic.ini ./
COPY --chown=stepkit:stepkit packages/core/migrations packages/core/migrations

# The mount point for the blob volume, created with the right owner *before* the volume
# exists: Docker seeds a new named volume from the image content at that path, ownership
# included. Created in the image rather than by the app, because a non-root process
# cannot `mkdir` under a root-owned mount point.
RUN mkdir -p /app/data/blobs && chown -R stepkit:stepkit /app/data

USER stepkit
EXPOSE 8000

# `--factory` is not optional. `stepkit_api.main` deliberately exposes no module-level
# `app`: building one at import time would read `DATABASE_URL` during `import
# stepkit_api.main`, so the module could not be imported anywhere that variable is
# absent. uvicorn is PID 1 in exec form, so `docker stop`'s SIGTERM reaches it directly
# and no shell swallows it.
CMD ["uvicorn", "stepkit_api.main:create_app", "--factory", "--host", "0.0.0.0", "--port", "8000"]
