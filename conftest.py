"""Fixtures for every suite that needs a real, disposable Postgres (P0-04 AC5).

**Why this file sits at the repository root.** pytest loads a `conftest.py` for a test
only if it is an *ancestor* of that test's directory. These fixtures were written for
`packages/core/tests/`, and P0-10 added `apps/api/tests/`, which is not underneath it.
Copying them would start a second `postgres:16.4-alpine` container per session and
double the slowest part of the suite; importing one test package from another is worse.
The root is the one directory that is an ancestor of every entry in `testpaths`.

**Not SQLite, and not skipped.** D-006 claims `SELECT ... FOR UPDATE SKIP LOCKED`, the
schema uses partial indexes, `CHECK ... ~ '<regex>'` and `ARRAY`, and none of that means
the same thing -- or anything -- under SQLite. A SQLite run would be green and wrong,
which is worse than red.

If Docker is unavailable the container fixture **raises**; it does not skip. A suite that
no-ops its way to green without a database is the B-005 failure mode, and `uv run poe
check` is the signal that would have reported it. The escape hatch for a developer with
no daemon is explicit and visible at the command line: `uv run poe test-unit`, which
deselects the `integration` marker and names what it is giving up.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator, Callable, Iterator
from pathlib import Path

import asyncpg
import pytest
from alembic import command
from alembic.config import Config
from sqlalchemy import text
from sqlalchemy.engine import make_url
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession
from testcontainers.community.postgres import PostgresContainer

from stepkit_core.store.session import create_engine, create_session_factory, session_scope

# Pinned, never `latest`. `SKIP LOCKED` semantics and partial-index planning are version
# behaviour, and a CI image that drifts a major version from this one reintroduces the
# dialect-mismatch problem AC5 exists to prevent, one layer up.
POSTGRES_IMAGE = "postgres:16.4-alpine"

REPOSITORY_ROOT = Path(__file__).resolve().parent
ALEMBIC_INI = REPOSITORY_ROOT / "alembic.ini"
MIGRATIONS_DIR = REPOSITORY_ROOT / "packages" / "core" / "migrations"

# Two databases on one container: the repository tests need a migrated schema, and AC2
# needs one no migration has ever touched. Sharing a single database would make the
# downgrade test order-dependent on everything else in the suite.
REPOSITORY_DATABASE = "stepkit_repositories"
MIGRATION_DATABASE = "stepkit_migration"

NO_DOCKER_MESSAGE = (
    f"Could not start {POSTGRES_IMAGE}. These tests require a running Docker daemon: "
    "P0-04 AC5 forbids SQLite, because SKIP LOCKED, partial indexes and regex CHECK "
    "constraints do not exist there and a SQLite run would be green and wrong. "
    "This is an error and not a skip on purpose. To run only the tests that need no "
    "container, use `uv run poe test-unit`."
)

AlembicRunner = Callable[[str, str, str], None]


def _admin_dsn(container: PostgresContainer) -> str:
    """A libpq DSN for asyncpg, which does not understand SQLAlchemy's `+driver` suffix."""
    return make_url(container.get_connection_url(driver=None)).render_as_string(hide_password=False)


def _url_for(container: PostgresContainer, database: str) -> str:
    url = make_url(container.get_connection_url()).set(database=database)
    return url.render_as_string(hide_password=False)


async def _recreate_database(admin_dsn: str, name: str) -> None:
    connection = await asyncpg.connect(admin_dsn)
    try:
        # FORCE because a previous run's pool may still hold sessions open.
        await connection.execute(f'DROP DATABASE IF EXISTS "{name}" WITH (FORCE)')
        await connection.execute(f'CREATE DATABASE "{name}"')
    finally:
        await connection.close()


async def _table_names(url: str) -> set[str]:
    """Read the live table list with asyncpg, which speaks libpq DSNs and not SQLAlchemy URLs.

    `postgresql+asyncpg://` is a SQLAlchemy dialect name; asyncpg rejects it outright.
    Stripping the driver here keeps one URL in the fixtures rather than two that must be
    kept in step.
    """
    connection = await asyncpg.connect(
        make_url(url).set(drivername="postgresql").render_as_string(hide_password=False)
    )
    try:
        rows = await connection.fetch("SELECT tablename FROM pg_tables WHERE schemaname = 'public'")
    finally:
        await connection.close()
    return {row["tablename"] for row in rows}


def _run_alembic(url: str, direction: str, revision: str) -> None:
    """Drive alembic in-process so the test owns the database it points at.

    `script_location` is set from the repository root rather than taken from
    `alembic.ini`, because alembic resolves a relative location against the process CWD
    and pytest's CWD is not guaranteed -- the same anchoring problem P0-02a owns for
    settings.
    """
    config = Config(str(ALEMBIC_INI))
    config.set_main_option("script_location", str(MIGRATIONS_DIR))
    config.set_main_option("sqlalchemy.url", url)
    getattr(command, direction)(config, revision)


@pytest.fixture(scope="session")
def postgres_container() -> Iterator[PostgresContainer]:
    container = PostgresContainer(POSTGRES_IMAGE, driver="asyncpg")
    try:
        container.start()
    except Exception as exc:
        raise RuntimeError(NO_DOCKER_MESSAGE) from exc
    try:
        yield container
    finally:
        container.stop()


@pytest.fixture(scope="session")
def alembic_runner() -> AlembicRunner:
    return _run_alembic


@pytest.fixture(scope="session")
def table_names_reader() -> Callable[[str], set[str]]:
    """Reads the live table list, so AC2 is proven against the database and not metadata."""
    return lambda dsn: asyncio.run(_table_names(dsn))


@pytest.fixture(scope="session")
def empty_database_dsn(postgres_container: PostgresContainer) -> str:
    """A database no migration has touched. AC2 applies `0001_initial` to exactly this."""
    asyncio.run(_recreate_database(_admin_dsn(postgres_container), MIGRATION_DATABASE))
    return _url_for(postgres_container, MIGRATION_DATABASE)


@pytest.fixture(scope="session")
def migrated_database_factory(postgres_container: PostgresContainer) -> Callable[[str], str]:
    """Make a named, freshly migrated database on the shared container, and return its URL.

    A factory rather than one more fixture per suite: `apps/api/tests` needs a database
    of its own -- its truncations and the store suite's would otherwise interleave across
    one schema -- and every suite after it will want the same thing. Each caller names
    its database, so two suites cannot silently share one.
    """

    def make(name: str) -> str:
        asyncio.run(_recreate_database(_admin_dsn(postgres_container), name))
        url = _url_for(postgres_container, name)
        _run_alembic(url, "upgrade", "head")
        return url

    return make


@pytest.fixture(scope="session")
def migrated_database_url(migrated_database_factory: Callable[[str], str]) -> str:
    """The repository tests run against the schema the migration produces, not `create_all`.

    Using `metadata.create_all` here would test the models against themselves and leave
    the migration -- the artefact that actually reaches a database -- unexercised.
    """
    return migrated_database_factory(REPOSITORY_DATABASE)


@pytest.fixture
async def engine(migrated_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(migrated_database_url)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def clean_database(engine: AsyncEngine) -> None:
    """Truncate before, not after, so a failed test leaves its rows there to be read."""
    async with engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE guides CASCADE"))


@pytest.fixture
async def session(engine: AsyncEngine, clean_database: None) -> AsyncIterator[AsyncSession]:
    async with session_scope(create_session_factory(engine)) as session:
        yield session
