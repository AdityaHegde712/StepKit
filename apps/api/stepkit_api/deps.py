"""What a request handler is given: the loaded configuration, an engine, and a session.

**One place builds the engine and the blob store, and it is not a handler.** They are
assembled once in the lifespan (`main.py`) and reached from here, so a handler cannot
open a second connection pool per request -- which is the shape that exhausts a
free-tier Postgres's connection limit under the first burst of traffic.

**The session dependency opens no transaction.** `create_session_factory` disables
autobegin (D-016.1), and the handler owns its boundary exactly as the stage runner does
(D-015.5): the upload handler needs the guide insert and the job insert inside one
`async with session.begin()`, and a dependency that had already begun one would take that
choice away. The cost is that a read handler must say `async with db.begin()` too, and
that is the intended trade -- with autobegin off, forgetting it raises on the statement
that forgot rather than stalling silently.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass

from fastapi import Request
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from stepkit_api.settings import ApiSettings
from stepkit_core.ports import BlobStore
from stepkit_core.store.session import session_scope

__all__ = ["AppResources", "resources", "session"]


@dataclass(frozen=True)
class AppResources:
    """Everything the service builds once and shares. Held on `app.state`.

    `blobs` is typed as the port and not as `LocalBlobStore`, so swapping to R2 at
    Phase 4 (D-011) is a change in `main.py` and nowhere else.
    """

    settings: ApiSettings
    upload_slots: asyncio.Semaphore
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    blobs: BlobStore


def resources(request: Request) -> AppResources:
    """The shared resources, or a loud failure if the lifespan never ran.

    The cast is checked rather than assumed: `app.state` is an untyped namespace, and a
    handler reached before startup would otherwise fail with `AttributeError` deep inside
    a repository instead of here.
    """
    state = getattr(request.app.state, "resources", None)
    if not isinstance(state, AppResources):
        raise RuntimeError("application resources are missing; the lifespan did not run")
    return state


async def session(request: Request) -> AsyncIterator[AsyncSession]:
    """One session per request, closed when it ends. Never committed here.

    `session_scope` closes without committing, so a handler that raises mid-transaction
    releases its connection and discards the transaction rather than leaving one holding
    locks.
    """
    async with session_scope(resources(request).session_factory) as open_session:
        yield open_session
