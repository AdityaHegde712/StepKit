"""Fixtures for the HTTP surface: a real app, a real database, a real blob directory.

**Nothing here fakes the thing under test.** The app is built by `create_app`, its
lifespan is entered so the engine and the blob store are the ones the service builds for
itself, and the database is a migrated Postgres of this suite's own. The only thing the
tests supply is configuration -- which is exactly what `ApiSettings` is for, and is why
it takes an explicit mapping rather than reading the process environment (D-024.6).

**Its own database, not the store suite's.** These tests truncate between cases; so does
`packages/core/tests`. Sharing one schema would make either suite's failures depend on
the other's ordering, which is the kind of green nobody can explain. The container is
still shared -- one `postgres:16.4-alpine` per session -- through the root `conftest.py`.

**The lifespan is entered by hand** (`app.router.lifespan_context`) because the tests are
async and `TestClient` is not: calling the sync client from inside a running event loop
deadlocks. `httpx.ASGITransport` alone would skip startup entirely, so the resources the
handlers depend on would never exist and every test would fail for the wrong reason.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from decimal import Decimal
from pathlib import Path

import pymupdf
import pytest
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from pydantic import SecretStr
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stepkit_api.main import create_app
from stepkit_api.settings import ApiSettings
from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.domain import (
    PAGE_CONTENT_TYPE,
    BBox,
    Guide,
    GuideStatus,
    Page,
    Region,
    RegionKind,
    Step,
    generate_public_slug,
)
from stepkit_core.settings import Settings as CoreSettings
from stepkit_core.settings import repository_root
from stepkit_core.store.repositories import (
    GuideRepository,
    StageOutput,
    StageOutputRepository,
)
from stepkit_core.store.session import create_engine, create_session_factory, session_scope

API_DATABASE = "stepkit_api"

#: A region covering the whole page, which is what Phase 0's passthrough analyzer emits.
FULL_PAGE = BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0)

#: Namespace for deterministic step ids. See `_steps`.
_STEP_IDS = uuid.UUID("11111111-2222-4333-8444-555555555555")

#: US Letter at 72 points per inch, the size `build_pdf` draws unless told otherwise.
LETTER = (612.0, 792.0)


def build_pdf(pages: int = 2) -> bytes:
    """A real, self-authored PDF with `pages` pages (D-010: nothing copyrighted).

    Authored in-process rather than committed, for the same reason the ingest tests do
    it: a fixture file is a thing to keep in step with the code that reads it, and these
    documents are four lines to produce.
    """
    document = pymupdf.open()
    for ordinal in range(1, pages + 1):
        page = document.new_page(width=LETTER[0], height=LETTER[1])
        page.insert_text((72, 144), f"Step {ordinal}", fontsize=24)
        page.draw_rect(pymupdf.Rect(60, 200, LETTER[0] - 60, LETTER[1] - 60))
    data: bytes = document.tobytes()
    document.close()
    return data


@pytest.fixture
def make_pdf() -> Callable[..., bytes]:
    """`build_pdf`, as a fixture.

    A fixture and not a shared import: with `--import-mode=importlib` the test modules
    are not a package, so `from .conftest import build_pdf` does not resolve and a
    collection-time ImportError is not a red test (B-004).
    """
    return build_pdf


@pytest.fixture(scope="session")
def api_database_url(migrated_database_factory: Callable[[str], str]) -> str:
    return migrated_database_factory(API_DATABASE)


@pytest.fixture
async def api_engine(api_database_url: str) -> AsyncIterator[AsyncEngine]:
    engine = create_engine(api_database_url)
    try:
        async with engine.begin() as connection:
            # Before, not after: a failed test leaves its rows there to be read.
            await connection.execute(text("TRUNCATE TABLE guides CASCADE"))
            await connection.execute(text("TRUNCATE TABLE jobs"))
        yield engine
    finally:
        await engine.dispose()


@pytest.fixture
async def db(api_engine: AsyncEngine) -> AsyncIterator[AsyncSession]:
    """A session for arranging and inspecting rows, independent of the app's own."""
    async with session_scope(create_session_factory(api_engine)) as open_session:
        yield open_session


@pytest.fixture
def blob_root(tmp_path: Path) -> Path:
    return tmp_path / "blobs"


@pytest.fixture
def api_settings(api_database_url: str, blob_root: Path) -> ApiSettings:
    """The whole configuration, stated. No `.env`, no process environment, no surprises."""
    return ApiSettings(
        database_url=SecretStr(api_database_url),
        core=CoreSettings(
            repository_root=repository_root(),
            blob_store_path=blob_root,
            vlm_fixture_path=blob_root / "vlm",
            hosted_vlm_spend_cap_usd=Decimal("0.00"),
        ),
    )


@pytest.fixture
def app(api_settings: ApiSettings) -> FastAPI:
    return create_app(api_settings)


@pytest.fixture
async def client(app: FastAPI) -> AsyncIterator[AsyncClient]:
    async with (
        app.router.lifespan_context(app),
        AsyncClient(
            # `raise_app_exceptions=False` so a handler that blows up is observed as the
            # 500 a real client would see. Re-raising into the test would make the
            # transactionality probes assert on an exception instead of on the rows,
            # which is the half that actually matters.
            transport=ASGITransport(app=app, raise_app_exceptions=False),
            base_url="http://testserver",
        ) as http,
    ):
        yield http


@pytest.fixture
def client_at(
    api_database_url: str, blob_root: Path
) -> Callable[[str], AbstractAsyncContextManager[AsyncClient]]:
    """A client against a service configured with a *different* public origin.

    The `client` fixture above runs on `ApiSettings`' default base URL, which is a
    localhost address -- so a route that hardcoded localhost and a route that read the
    setting are indistinguishable through it. This builds a second app whose origin is
    stated by the caller, which is the only arrangement in which "the value comes from
    settings" is an observation rather than an inference (P0-14 AC4).
    """

    @asynccontextmanager
    async def at(base_url: str) -> AsyncIterator[AsyncClient]:
        settings = ApiSettings(
            database_url=SecretStr(api_database_url),
            player_base_url=base_url,
            core=CoreSettings(
                repository_root=repository_root(),
                blob_store_path=blob_root,
                vlm_fixture_path=blob_root / "vlm",
                hosted_vlm_spend_cap_usd=Decimal("0.00"),
            ),
        )
        app = create_app(settings)
        async with (
            app.router.lifespan_context(app),
            AsyncClient(
                transport=ASGITransport(app=app, raise_app_exceptions=False),
                base_url="http://testserver",
            ) as http,
        ):
            yield http

    return at


#: `Callable[..., Awaitable[Guide]]` rather than a Protocol, because the test modules
#: cannot import a name from this file: `--import-mode=importlib` leaves them outside a
#: package, so a shared alias would have to live in a third module for no benefit.
GuideFactory = Callable[..., Awaitable[Guide]]


@pytest.fixture
def make_guide(db: AsyncSession) -> GuideFactory:
    """Arrange a guide row directly, for the read endpoints that do not upload one."""

    async def make(
        *,
        status: GuideStatus = GuideStatus.RECEIVED,
        slug: str | None = None,
        last_error: str | None = None,
    ) -> Guide:
        guide = Guide(
            id=uuid.uuid4(),
            source_filename="manual.pdf",
            source_blob_key="a" * 64,
            public_slug=slug or generate_public_slug(),
            status=status,
            last_error=last_error,
        )
        async with db.begin():
            await GuideRepository(db).create(guide)
        return guide

    return make


@pytest.fixture
def blob_files(blob_root: Path) -> Callable[[], list[Path]]:
    """Every blob actually on disk. The staging files `LocalBlobStore` writes end in
    `.part` and are gone by the time a `put` returns, so a listing is the stored set."""

    def listing() -> list[Path]:
        if not blob_root.exists():
            return []
        return sorted(path for path in blob_root.glob("*") if path.is_file())

    return listing


@pytest.fixture
def make_drafted_guide(db: AsyncSession, blob_root: Path) -> Callable[..., Awaitable[Guide]]:
    """A guide with real pages, regions and steps, left at `DRAFTED`.

    Written through `StageOutputRepository` rather than with raw inserts, so the rows the
    player reads are the rows the pipeline produces -- including the blob keys, which are
    real digests of real stored bytes because `assemble_document` turns them into image
    URLs and a fabricated key would not survive `LocalBlobStore._path`.
    """

    async def make(
        *, slug: str | None = None, instruction: str = "Attach part A", pages: int = 2
    ) -> Guide:
        blobs = LocalBlobStore(blob_root)
        guide = Guide(
            source_filename="manual.pdf",
            source_blob_key="b" * 64,
            public_slug=slug or generate_public_slug(),
        )
        outputs = StageOutputRepository(db)
        async with db.begin():
            await GuideRepository(db).create(guide)
            page_rows = []
            for ordinal in range(1, pages + 1):
                ref = await blobs.put(f"page {ordinal} of {guide.id}".encode(), PAGE_CONTENT_TYPE)
                page_rows.append(
                    Page(
                        guide_id=guide.id,
                        ordinal=ordinal,
                        width_px=1700,
                        height_px=2200,
                        image_blob_key=ref.key,
                    )
                )
            await outputs.replace(guide.id, GuideStatus.RASTERIZED, StageOutput(rows=page_rows))
            regions = [
                Region(page_id=page.id, kind=RegionKind.DIAGRAM, bbox=FULL_PAGE)
                for page in page_rows
            ]
            await outputs.replace(guide.id, GuideStatus.LAID_OUT, StageOutput(rows=regions))
            await outputs.replace(
                guide.id,
                GuideStatus.SEGMENTED,
                StageOutput(rows=_steps(guide.id, regions, instruction)),
            )
            await GuideRepository(db).set_status(guide.id, GuideStatus.DRAFTED)
        return guide

    return make


def _steps(guide_id: uuid.UUID, regions: Sequence[Region], instruction: str) -> list[Step]:
    """One step per region, numbered from one. Deterministic ids, so a SEGMENTED re-run
    writes the same primary keys the first run did (D-014.1)."""
    return [
        Step(
            id=uuid.uuid5(_STEP_IDS, f"{guide_id}-{ordinal}"),
            guide_id=guide_id,
            ordinal=ordinal,
            instruction_text=f"{instruction} {ordinal}",
            region_ids=[region.id],
        )
        for ordinal, region in enumerate(regions, start=1)
    ]
