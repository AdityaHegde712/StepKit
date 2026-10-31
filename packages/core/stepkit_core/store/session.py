"""Engine and session construction. Nothing here starts a transaction.

**This module is where the D-015.5 contract becomes enforceable rather than merely
documented.** `ports/queue.py` says the `JobQueue` implementation is built with the same
`AsyncSession` the repositories hold, emits onto that session's already-open transaction,
and never commits -- and that the P0-06 stage runner owns the single
`async with session.begin()`. Two settings below make that true in practice:

`autobegin=False`. With SQLAlchemy's default, the *first* statement opens a transaction
implicitly. A repository read before the runner's `begin()` would therefore start one,
and the runner's `session.begin()` would then raise "a transaction is already begun" --
at best. At worst, in a path that never calls `begin()` at all, the status write and the
job insert both land in an implicit transaction nobody commits, and the guide stalls with
no error anywhere. That is precisely the lost wakeup P0-06 AC5 exists to prevent, and it
is silent. Disabled, the same mistake raises on the statement that made it.

`expire_on_commit=False`. After a commit the repositories have already converted their
rows to domain models, and an expired attribute would be re-read lazily -- which, with
autobegin off, raises. Keeping the instances loaded means a caller holding a returned
`Guide` is holding plain data, which is the whole point of the AC3 boundary.

No connection is opened by importing this module, and `create_engine` does not connect
either: the pool is lazy, so a unit test that never touches the database never needs one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    AsyncSession,
    async_sessionmaker,
    create_async_engine,
)


def create_engine(url: str, *, echo: bool = False) -> AsyncEngine:
    """An async engine for `url`, which must name an async driver (`postgresql+asyncpg`).

    `pool_pre_ping` is on because the worker holds idle connections between polls and a
    free-tier Postgres will close them server-side; without it the first statement after
    an idle period fails with a connection error the caller cannot do anything about.
    """
    return create_async_engine(url, echo=echo, pool_pre_ping=True)


def create_session_factory(engine: AsyncEngine) -> async_sessionmaker[AsyncSession]:
    """Sessions that will not begin a transaction on their own. See the module docstring."""
    return async_sessionmaker(
        engine,
        class_=AsyncSession,
        autobegin=False,
        expire_on_commit=False,
    )


@asynccontextmanager
async def session_scope(
    session_factory: async_sessionmaker[AsyncSession],
) -> AsyncIterator[AsyncSession]:
    """One session for one unit of work -- one job, one request.

    Deliberately not a transaction scope. Closing is cleanup, not a commit, because the
    caller decides where the transaction boundary is (D-015.5). `close()` releases the
    connection and discards any transaction still open, so an abandoned unit of work
    cannot leave one holding locks.
    """
    session = session_factory()
    try:
        yield session
    finally:
        await session.close()
