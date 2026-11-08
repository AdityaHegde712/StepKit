"""Fixtures for the worker suite: its own database, its own blob root, a seeded guide.

**Its own database, not the store suite's.** `migrated_database_factory` exists for
exactly this (root `conftest.py`): the worker's tests truncate between cases, and sharing
one schema with `packages/core/tests` would make both suites order-dependent on each
other. One container, several databases.

**A real PDF, built in process.** D-010 forbids a committed manual, so the fixture draws
its own pages with the same helper shape `test_adapters_ingest_pdf.py` uses. Nothing in
this directory reads a file the repository does not generate.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path

import pymupdf
import pytest
from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.adapters.ingest.pdf import SOURCE_CONTENT_TYPE
from stepkit_core.domain import Guide, GuideStatus
from stepkit_core.domain.slug import generate_public_slug
from stepkit_core.pipeline.runner import enqueue_stage
from stepkit_core.pipeline.stages import FIRST_STAGE
from stepkit_core.ports import BlobStore, JobState
from stepkit_core.store.models import JobRow
from stepkit_core.store.repositories import GuideRepository, StageOutputRepository
from stepkit_core.store.session import create_engine, create_session_factory, session_scope

WORKER_DATABASE = "stepkit_worker"

#: Letter at 72 pt/inch. Small on purpose: these tests rasterize for real, and three
#: pages at 200 DPI is already the honest cost of an end-to-end run.
LETTER = (612.0, 792.0)

SessionFactory = async_sessionmaker[AsyncSession]


def build_pdf(labels: Sequence[str]) -> bytes:
    """A self-authored PDF, one page per label (D-010)."""
    document = pymupdf.open()
    for label in labels:
        page = document.new_page(width=LETTER[0], height=LETTER[1])
        page.insert_text((72, 144), label, fontsize=24)
        page.draw_rect(pymupdf.Rect(60, 60, LETTER[0] - 60, LETTER[1] - 60))
    data: bytes = document.tobytes()
    document.close()
    return data


@dataclass(frozen=True)
class SeededGuide:
    """A guide whose source PDF is in the blob store and whose first job is queued."""

    id: uuid.UUID
    page_count: int


@dataclass(frozen=True)
class JobSnapshot:
    """One `jobs` row, read straight out of the table.

    AC3 asks for assertions on *persisted* records rather than on timing, so these tests
    read the columns rather than the port's `JobRecord`: `claimed_by` on a `done` row is
    the database's own statement of which worker process completed that stage, because
    `complete` is fenced on `(claimed_by, claimed_at)` and cannot be executed by anyone
    else (`store/queue.py:_owned_by`).
    """

    id: uuid.UUID
    stage: GuideStatus
    state: JobState
    attempts: int
    claimed_by: str | None
    claimed_at: datetime | None


@pytest.fixture(scope="session")
def worker_database_url(migrated_database_factory: Callable[[str], str]) -> str:
    return migrated_database_factory(WORKER_DATABASE)


@pytest.fixture
async def worker_engine(worker_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(worker_database_url)
    try:
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def worker_session_factory(worker_engine: AsyncEngine) -> SessionFactory:
    """Truncates first, not after, so a failed test leaves its rows there to be read."""
    async with worker_engine.begin() as connection:
        await connection.execute(text("TRUNCATE TABLE guides CASCADE"))
    return create_session_factory(worker_engine)


@pytest.fixture
def blob_root(tmp_path: Path) -> Path:
    return tmp_path / "blobs"


@pytest.fixture
def blobs(blob_root: Path) -> BlobStore:
    return LocalBlobStore(blob_root)


@pytest.fixture
def seed_guide(
    worker_session_factory: SessionFactory, blobs: BlobStore
) -> Callable[..., Awaitable[SeededGuide]]:
    """An async callable that stores a real PDF, creates a guide and queues its first stage."""

    async def seed(page_count: int = 2, *, stage: GuideStatus = FIRST_STAGE) -> SeededGuide:
        source = await blobs.put(
            build_pdf([f"step {index + 1}" for index in range(page_count)]), SOURCE_CONTENT_TYPE
        )
        async with session_scope(worker_session_factory) as session, session.begin():
            guide = await GuideRepository(session).create(
                Guide(
                    source_filename="fixture.pdf",
                    source_blob_key=source.key,
                    public_slug=generate_public_slug(),
                )
            )
            await enqueue_stage(session, guide.id, stage)
        return SeededGuide(id=guide.id, page_count=page_count)

    return seed


@dataclass(frozen=True)
class DatabaseReader:
    """Reads what the worker persisted. A fixture rather than a module-level helper.

    `--import-mode=importlib` leaves `sys.path` alone and this directory has no
    `__init__.py`, so a test module cannot import a sibling; everything shared reaches a
    test as a fixture.
    """

    factory: SessionFactory

    async def jobs(self, guide_id: uuid.UUID) -> list[JobSnapshot]:
        """Every job row for one guide, oldest first."""
        async with session_scope(self.factory) as session, session.begin():
            result = await session.execute(
                select(
                    JobRow.id,
                    JobRow.stage,
                    JobRow.state,
                    JobRow.attempts,
                    JobRow.claimed_by,
                    JobRow.claimed_at,
                )
                .where(JobRow.guide_id == guide_id)
                .order_by(JobRow.created_at, JobRow.id)
            )
            return [JobSnapshot(*row) for row in result.all()]

    async def guide(self, guide_id: uuid.UUID) -> Guide:
        async with session_scope(self.factory) as session, session.begin():
            found = await GuideRepository(session).get(guide_id)
        assert found is not None, f"guide {guide_id} vanished"
        return found

    async def stage_row_counts(self, guide_id: uuid.UUID) -> dict[str, int]:
        """How many rows each stage left behind. AC3's "no data loss", counted."""
        async with session_scope(self.factory) as session, session.begin():
            outputs = StageOutputRepository(session)
            return {
                "pages": len(await outputs.list_pages(guide_id)),
                "regions": len(await outputs.list_regions(guide_id)),
                "steps": len(await outputs.list_steps(guide_id)),
                "parts": len(await outputs.list_parts(guide_id)),
            }


@pytest.fixture
def db(worker_session_factory: SessionFactory) -> DatabaseReader:
    return DatabaseReader(worker_session_factory)
