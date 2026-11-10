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

**One bound covers the whole public read surface, and it is not three per-route patches.**
`POST /guides` -- the one route where a stranger *spends* this service's resources -- is
bounded five ways by D-025, D-026.6 and D-030. The three routes a stranger *extracts*
resources from (`/blobs/{key}`, `/g/{slug}`, `/guides/{id}/qr.png`) were bounded by
nothing: ~90 bytes of request produced 130,724 bytes of response, and 100 concurrent
anonymous reads on one key drove `/healthz` from 4.8 ms to 4.83 s from a single host over
loopback (`docs/BUGLOG.md` B-019). `public_read_slot` is the missing dimension, mounted on
the three routers rather than written into the three handlers, so a fourth public read
route inherits it by being mounted and not by somebody remembering.

**Every public read now takes a connection, which is why the read bound is fifteen
and not sixteen.** `/blobs/{key}` used to need none: it served any key in the store, so
there was nothing to ask the database. Scoping it to keys a document's pages actually
reference makes it a reader like the other two, and the sixteenth slot this module used
to justify by that exemption would now be a request waiting on the pool instead of one
being refused. See `MAX_CONCURRENT_PUBLIC_READS` below.

**`If-None-Match` is not a bound.** `/player/{slug}`'s conditional fast path and
`/blobs/{key}`'s `ETag` are credited in D-026.3 with making a repeat scan cheap, and they
do -- *when the caller sends the header*. A caller who wants the bytes simply does not,
which is the same shape as `MAX_CONCURRENT_UPLOADS` being credited with bounding duration
(B-017): a control that only fires when the client cooperates bounds the cooperative case
and nothing else.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from dataclasses import dataclass
from typing import Final

from fastapi import Request, status
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from stepkit_api.refusals import refuse
from stepkit_api.settings import ApiSettings
from stepkit_core.ports import BlobStore
from stepkit_core.store.session import session_scope

__all__ = [
    "MAX_CONCURRENT_PUBLIC_READS",
    "PUBLIC_READ_BUSY_DETAIL",
    "PUBLIC_READ_SLOT_WAIT_SECONDS",
    "AppResources",
    "public_read_slot",
    "resources",
    "session",
]

#: How many public read requests this service serves at once, across every public read
#: route together.
#:
#: **Sized by the demo, not by the attacker.** The thing this bound must never refuse is
#: one phone opening one guide: `GET /g/{slug}` plus the eight `<img src="/blobs/...">`
#: it carries. A browser opens at most six connections per origin over HTTP/1.1, so the
#: real concurrency of a legitimate scan is 1 + 6 = **7**, and the images are served by
#: `sendfile` in single-digit milliseconds. Fifteen is that worst case with room for one
#: more phone on the same guide at the same instant, and it is the number a reviewer
#: should argue with if the demo ever grows a gallery.
#:
#: **Bounded above by the connection pool, and now every public read needs one.**
#: `create_engine` leaves SQLAlchemy's defaults (`pool_size=5, max_overflow=10`), so
#: fifteen is every database connection this process has. This constant was **sixteen**,
#: one over that, on the stated grounds that `/blobs/{key}` needed no connection at all.
#: That was true of a route which served any key in the store, and it stopped being true
#: the moment that route had to ask `pages.image_blob_key` whether the digest is one a
#: document reaches. The reasoning did not survive the change, so the number does not
#: either: fifteen, one slot per connection, so the semaphore refuses before the pool
#: queues rather than after. That is the direction that matters -- a pool queue is
#: invisible to the caller, and a 503 with `Retry-After` is not.
#:
#: The demo stays comfortably inside it: 1 + 6 = 7, against fifteen. And a slot and a
#: connection are not the same duration even though they are now the same count --
#: `blobs.py` closes its transaction before the `FileResponse` streams, so the
#: connection goes back to the pool while the slot is still held.
MAX_CONCURRENT_PUBLIC_READS: Final = 15

#: How long a reader waits for a slot before being told to come back.
#:
#: One second, against a p99 page render measured in tens of milliseconds -- so a
#: legitimate reader waits only behind work that is already nearly finished, and a flood
#: is answered rather than queued. A long queue is the availability bug with the
#: connections held open as well: the point of a bound is that excess load is *refused*
#: quickly, not that it is served slowly. `UPLOAD_SLOT_WAIT_SECONDS` is 2.0 for the
#: opposite reason -- an upload legitimately takes seconds, so its queue is worth joining.
PUBLIC_READ_SLOT_WAIT_SECONDS: Final = 1.0

#: One sentence for every read route, carrying no fact about which one was busy.
PUBLIC_READ_BUSY_DETAIL: Final = "This service is busy. Try again in a moment."


@dataclass(frozen=True)
class AppResources:
    """Everything the service builds once and shares. Held on `app.state`.

    `blobs` is typed as the port and not as `LocalBlobStore`, so swapping to R2 at
    Phase 4 (D-011) is a change in `main.py` and nowhere else.
    """

    settings: ApiSettings
    upload_slots: asyncio.Semaphore
    #: The bound on the public **read** surface. Separate from `upload_slots` for
    #: D-025.2's reason: they answer different questions (resident bytes versus
    #: concurrent extraction) and unifying them silently deletes whichever was kept.
    public_read_slots: asyncio.Semaphore
    engine: AsyncEngine
    #: `/healthz`'s own engine, and therefore its own pool. The liveness probe drew from
    #: the pool the public read routes draw from, so it was the first casualty of read
    #: load: a health signal that degrades with the thing it reports on tells a container
    #: orchestrator to restart a service that is merely busy. Its own engine is one more
    #: idle connection and it is the only way the signal is independent.
    health_engine: AsyncEngine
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


async def public_read_slot(request: Request) -> AsyncIterator[None]:
    """Hold one of `MAX_CONCURRENT_PUBLIC_READS` for the life of a public read.

    Mounted on the routers (`blobs`, `page`, `qr`) rather than on the handlers, because
    the property is about the surface and not about any one route -- a bound written into
    three handlers is three decisions, and the fourth route is whatever its author
    remembered.

    The slot is released in the `finally`, which FastAPI runs after the response has been
    sent. That is deliberate: what is being bounded is concurrent *work in flight*,
    including the bytes still going out, so a `FileResponse` streaming 128 KiB holds its
    slot until the last chunk leaves. The residual is the same one H1 leaves on the
    upload path -- a client that reads its response slowly occupies a slot for as long as
    it likes -- and closing it needs admission control rather than a wider semaphore.

    Refusal is 503 with `Retry-After` through the one refusal shape (D-026.6), so a
    busy read is counted by a fixed token exactly as a refused upload is.
    """
    slots = resources(request).public_read_slots
    try:
        await asyncio.wait_for(slots.acquire(), PUBLIC_READ_SLOT_WAIT_SECONDS)
    except TimeoutError as exc:
        raise refuse(
            status.HTTP_503_SERVICE_UNAVAILABLE,
            PUBLIC_READ_BUSY_DETAIL,
            "no_public_read_slot",
            **{"Retry-After": "1"},
        ) from exc
    try:
        yield
    finally:
        slots.release()
