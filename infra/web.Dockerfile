# syntax=docker/dockerfile:1.7
#
# The Next.js player. **`apps/web/` does not exist yet** -- P0-13 creates it. This file
# is written now so that task inherits it rather than inventing a second convention, and
# the `web` service in `infra/docker-compose.yml` is behind the `web` profile precisely
# so that a build context with no source in it cannot break `docker compose up` today.
#
# Once `apps/web/` exists:  docker compose --profile web up
#
# Two things P0-13 has to supply for this file to work, both standard for Next.js 15:
#   1. `output: "standalone"` in `apps/web/next.config.ts`. Without it `.next/standalone`
#      is never emitted and the runtime stage copies nothing.
#   2. `package-lock.json` committed, so `npm ci` has a lockfile to be reproducible from
#      -- the Node equivalent of `uv sync --frozen`, and required for the same reason.
#
# Base image pinned to an exact patch tag, matching the policy in `api.Dockerfile`.
# Node 22 is the active LTS line that Next.js 15 supports.
#
# **22.23.4 and not 22.11.0, and the patch is load-bearing.** Tailwind v4's
# `@tailwindcss/node` `require()`s an ES module, which Node refuses before 22.12 with
# `ERR_REQUIRE_ESM`. 22.11.0 built nothing: the host builds fine on Node 24, so this
# failed only inside the container -- which is the whole reason the image gets built and
# not just reasoned about.

# ------------------------------------------------------------------------ deps
FROM node:22.23.4-bookworm-slim AS deps
WORKDIR /app/apps/web
# Manifests first: the dependency install layer survives every source-only change.
COPY apps/web/package.json apps/web/package-lock.json ./
RUN --mount=type=cache,target=/root/.npm npm ci

# ----------------------------------------------------------------------- build
FROM node:22.23.4-bookworm-slim AS builder
WORKDIR /app/apps/web
COPY --from=deps /app/apps/web/node_modules ./node_modules
COPY apps/web ./
# Telemetry is a network call made by a build. A build that phones home is not
# reproducible and is not something this repository asks anyone to opt out of.
ENV NEXT_TELEMETRY_DISABLED=1
RUN npm run build

# --------------------------------------------------------------------- runtime
FROM node:22.23.4-bookworm-slim AS runtime
WORKDIR /app
ENV NODE_ENV=production \
    NEXT_TELEMETRY_DISABLED=1 \
    PORT=3000 \
    HOSTNAME=0.0.0.0

# Node's images ship a `node` user at uid 1000. Reused rather than created: the player
# serves public, read-only pages and writes nothing.
USER node

# The standalone output is a self-contained server plus the minimal node_modules it
# actually imports -- a few tens of MB against the ~400 MB of a full `node_modules`.
# `static/` and `public/` are not inside it and have to be copied beside it.
COPY --from=builder --chown=node:node /app/apps/web/.next/standalone ./
COPY --from=builder --chown=node:node /app/apps/web/.next/static ./apps/web/.next/static
COPY --from=builder --chown=node:node /app/apps/web/public ./apps/web/public

EXPOSE 3000

# Exec form, so `docker stop`'s SIGTERM reaches node as PID 1 and Next's own shutdown
# runs instead of a 10-second kill.
CMD ["node", "apps/web/server.js"]
