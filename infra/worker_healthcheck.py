"""Docker healthcheck for the worker container: can this process reach Postgres?

**What this proves, and what it does not.** It opens a real connection with the
worker's own `DATABASE_URL`, from the worker's own network namespace, and runs
`SELECT 1`. That is the worker's single dependency, and a worker that cannot reach the
queue will never run a stage. It does **not** prove the poll loop is alive -- a hung
`asyncio` task would still answer this check, because the check runs in its own process.

A constant-true check was rejected outright. `stepkit_api.main`'s docstring names a
health check that returns a constant as the most expensive bug this project could ship,
for the reason that applies here verbatim: compose gates nothing useful on a probe that
cannot fail, and `docker compose up` reporting `healthy` for a worker that is wedged
converts a loud failure into a pipeline that silently never runs.

A true liveness probe needs the loop to publish a heartbeat -- a row, a file mtime --
and that is feature code in `stepkit_worker`, with its own tests, not a line in an
infrastructure task. Carried forward in TASKS.md.

`asyncpg` is used directly rather than SQLAlchemy because it is already in the worker's
dependency closure and needs no engine, no pool and no event-loop policy. It does not
understand SQLAlchemy's `+asyncpg` driver suffix, so the scheme is reduced first.
"""

from __future__ import annotations

import asyncio
import os
import sys

import asyncpg

DRIVER_SUFFIX = "+asyncpg"


def libpq_dsn(url: str) -> str:
    """`postgresql+asyncpg://...` -> `postgresql://...`, leaving everything else alone."""
    scheme, separator, rest = url.partition("://")
    if not separator:
        return url
    return f"{scheme.replace(DRIVER_SUFFIX, '')}{separator}{rest}"


async def _probe(dsn: str) -> None:
    connection = await asyncpg.connect(dsn, timeout=5)
    try:
        await connection.fetchval("SELECT 1")
    finally:
        await connection.close()


def main() -> int:
    url = os.environ.get("DATABASE_URL")
    if not url:
        sys.stderr.write("DATABASE_URL is unset\n")
        return 1
    try:
        asyncio.run(_probe(libpq_dsn(url)))
    except Exception as exc:
        # The type only. The message carries the DSN, the user and the host, and a
        # `docker inspect` of the health log is not a place to publish them (D-026.1).
        sys.stderr.write(f"{type(exc).__name__}\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
