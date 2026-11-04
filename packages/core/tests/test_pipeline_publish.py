"""DRAFTED through the real runner, and what a published `GuideVersion` is worth (P0-09).

Only what genuinely needs a server lives here (B-008). Three claims:

* **AC4** -- the guide reaches `DRAFTED` *because* the document validated, and reaches
  `FAILED` when it did not. Asserted through the real `StageRunner` against real
  Postgres, because the status write and the stage's fate share one transaction and
  nothing short of a database that can roll back shows that.
* **AC5** -- the published payload is in the database, in the row, as bytes a second
  process could read. `frozen=True` on a model that holds no payload guarantees nothing
  (D-014.5), which is this project's recurring shape; so the probe reads the column with
  raw SQL rather than asking the model what it thinks it holds.
* **AC6** -- the one that matters and the easiest to fake. "Byte-identical" proves
  nothing if the re-run produced identical output, or if the second read never went back
  to the database. So the re-run produces *visibly* different steps, and the test asserts
  **both** that the published version is unchanged **and** that a document freshly
  assembled from the live rows now differs. Either assertion alone proves nothing.

Each test names the change that turns it red (B-009).
"""

from __future__ import annotations

import uuid
from pathlib import Path

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.domain import BBox, Guide, GuideStatus, Page, Region, RegionKind, Step
from stepkit_core.pipeline.draft import DraftInvalid, assemble_document, draft_stage, publish_guide
from stepkit_core.pipeline.runner import StageFailed, StageFn, StageRunner
from stepkit_core.pipeline.transitions import IllegalTransition
from stepkit_core.ports import BlobStore
from stepkit_core.store.repositories import (
    GuideRepository,
    GuideVersionRepository,
    StageOutput,
    StageOutputRepository,
)
from stepkit_core.store.session import create_session_factory, session_scope

pytestmark = pytest.mark.integration

DIGEST = "e" * 64
IDS_NAMESPACE = uuid.UUID("99999999-8888-4777-8666-555555555555")
PNG = "image/png"


def _uid(label: str) -> uuid.UUID:
    """Deterministic ids, so a re-run writes the same primary keys (D-014.1)."""
    return uuid.uuid5(IDS_NAMESPACE, label)


def _guide(slug: str = "draft0001") -> Guide:
    return Guide(source_filename="manual.pdf", source_blob_key=DIGEST, public_slug=slug)


async def _create_guide(session: AsyncSession, slug: str = "draft0001") -> Guide:
    guide = _guide(slug)
    async with session.begin():
        await GuideRepository(session).create(guide)
    return guide


def _page_stage(blobs: BlobStore, count: int = 3) -> StageFn:
    """A RASTERIZED stand-in that stores real bytes, so the blob keys are real digests."""

    async def rasterize(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        pages = []
        for ordinal in range(1, count + 1):
            ref = await blobs.put(f"raster for page {ordinal}".encode(), PNG)
            pages.append(
                Page(
                    id=_uid(f"page-{ordinal}"),
                    guide_id=guide.id,
                    ordinal=ordinal,
                    width_px=1700,
                    height_px=2200,
                    image_blob_key=ref.key,
                )
            )
        return StageOutput(rows=pages)

    return rasterize


async def _region_stage(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    pages = await outputs.list_pages(guide.id)
    return StageOutput(
        rows=[
            Region(
                id=_uid(f"region-{page.ordinal}"),
                page_id=page.id,
                kind=RegionKind.DIAGRAM,
                bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0),
            )
            for page in pages
        ]
    )


def _step_stage(label: str, *, instruction: str | None = None) -> StageFn:
    """A SEGMENTED stand-in. `label` is what makes two runs visibly different."""

    async def segment(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        pages = await outputs.list_pages(guide.id)
        regions = await outputs.list_regions(guide.id)
        by_page = {region.page_id: region for region in regions}
        return StageOutput(
            rows=[
                Step(
                    id=_uid(f"{label}-step-{page.ordinal}"),
                    guide_id=guide.id,
                    ordinal=page.ordinal,
                    instruction_text=instruction,
                    region_ids=[by_page[page.id].id] if page.id in by_page else [],
                )
                for page in pages
            ]
        )

    return segment


async def _no_parts(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    return StageOutput(rows=())


def _runner(
    session: AsyncSession, blobs: BlobStore, *, segmenter: StageFn | None = None
) -> StageRunner:
    return StageRunner(
        session,
        {
            GuideStatus.RASTERIZED: _page_stage(blobs),
            GuideStatus.LAID_OUT: _region_stage,
            GuideStatus.SEGMENTED: segmenter or _step_stage("run1"),
            GuideStatus.ENRICHED: _no_parts,
            GuideStatus.DRAFTED: draft_stage(blobs),
        },
    )


async def _drive_to_drafted(session: AsyncSession, guide: Guide, blobs: BlobStore) -> Guide:
    runner = _runner(session, blobs)
    advanced = guide
    for stage in (
        GuideStatus.RASTERIZED,
        GuideStatus.LAID_OUT,
        GuideStatus.SEGMENTED,
        GuideStatus.ENRICHED,
        GuideStatus.DRAFTED,
    ):
        advanced = await runner.run(guide.id, stage)
    return advanced


@pytest.fixture
def blobs(tmp_path: Path) -> BlobStore:
    return LocalBlobStore(tmp_path / "blobs")


# --------------------------------------------------------------------------- AC4


async def test_the_guide_reaches_drafted_when_the_document_validates(
    session: AsyncSession, blobs: BlobStore
) -> None:
    """AC4, the positive half.

    Red if `draft_stage` is removed from the runner's stage map, or if DRAFTED stops
    being a legal successor of ENRICHED.
    """
    guide = await _create_guide(session)
    advanced = await _drive_to_drafted(session, guide, blobs)
    assert advanced.status is GuideStatus.DRAFTED
    assert advanced.last_error is None


async def test_a_guide_whose_steps_do_not_assemble_fails_instead_of_reaching_drafted(
    session: AsyncSession, blobs: BlobStore
) -> None:
    """AC4, the half that is the actual criterion: `DRAFTED` *only after* validation.

    The SEGMENTED stand-in here leaves page 2 without a region, which P0-08 deliberately
    renders as a step with empty `region_ids`. The guide must land on `FAILED` carrying a
    message that names the page.

    Red if the empty-image check is removed from `assemble_document`: the guide then
    reaches `DRAFTED` with a step the player cannot render.
    """
    guide = await _create_guide(session, "draft0002")

    async def one_region_short(guide_: Guide, outputs: StageOutputRepository) -> StageOutput:
        pages = await outputs.list_pages(guide_.id)
        return StageOutput(
            rows=[
                Region(
                    id=_uid(f"short-region-{page.ordinal}"),
                    page_id=page.id,
                    kind=RegionKind.DIAGRAM,
                    bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0),
                )
                for page in pages
                if page.ordinal != 2
            ]
        )

    runner = StageRunner(
        session,
        {
            GuideStatus.RASTERIZED: _page_stage(blobs),
            GuideStatus.LAID_OUT: one_region_short,
            GuideStatus.SEGMENTED: _step_stage("short"),
            GuideStatus.ENRICHED: _no_parts,
            GuideStatus.DRAFTED: draft_stage(blobs),
        },
    )
    for stage in (
        GuideStatus.RASTERIZED,
        GuideStatus.LAID_OUT,
        GuideStatus.SEGMENTED,
        GuideStatus.ENRICHED,
    ):
        await runner.run(guide.id, stage)

    with pytest.raises(StageFailed):
        await runner.run(guide.id, GuideStatus.DRAFTED)

    async with session.begin():
        failed = await GuideRepository(session).get(guide.id)
    assert failed is not None
    assert failed.status is GuideStatus.FAILED
    assert failed.last_error is not None
    assert "page 2" in failed.last_error


async def test_a_draft_failure_says_only_what_a_reviewer_may_hear(
    session: AsyncSession, blobs: BlobStore
) -> None:
    """D-021.3. `DraftInvalid` marks itself user-facing, so the chain walk stops at it.

    Red if `user_facing` is removed from `DraftInvalid`: `summarise_failure` then walks
    into the `__cause__` and publishes pydantic's type and its documentation URL into a
    column that reaches an unauthenticated viewer.
    """
    guide = await _create_guide(session, "draft0003")

    async def gapped(guide_: Guide, outputs: StageOutputRepository) -> StageOutput:
        pages = await outputs.list_pages(guide_.id)
        regions = await outputs.list_regions(guide_.id)
        by_page = {region.page_id: region for region in regions}
        return StageOutput(
            rows=[
                Step(
                    id=_uid(f"gapped-step-{page.ordinal}"),
                    guide_id=guide_.id,
                    # 1, 2, 4 -- the gap AC2 names.
                    ordinal=page.ordinal if page.ordinal < 3 else 4,
                    region_ids=[by_page[page.id].id],
                )
                for page in pages
            ]
        )

    runner = _runner(session, blobs, segmenter=gapped)
    for stage in (
        GuideStatus.RASTERIZED,
        GuideStatus.LAID_OUT,
        GuideStatus.SEGMENTED,
        GuideStatus.ENRICHED,
    ):
        await runner.run(guide.id, stage)
    with pytest.raises(StageFailed):
        await runner.run(guide.id, GuideStatus.DRAFTED)

    async with session.begin():
        failed = await GuideRepository(session).get(guide.id)
    assert failed is not None and failed.last_error is not None
    assert "ordinal 3 is missing" in failed.last_error
    assert "ValidationError" not in failed.last_error
    assert "pydantic" not in failed.last_error


# --------------------------------------------------------------------------- AC5


async def test_a_published_version_stores_the_document_in_its_own_row(
    session: AsyncSession, blobs: BlobStore
) -> None:
    """AC5, read out of the column with raw SQL rather than off the model.

    The claim is that the payload is *stored*, so the probe must not go through the code
    that would be wrong if it were not. A `GuideVersion` that merely declares a
    `GuideDocument` field would pass any assertion made against the object it just
    returned.

    Red if `guide_versions.document` is dropped, or if `publish` stops writing it.
    """
    guide = await _create_guide(session, "draft0004")
    await _drive_to_drafted(session, guide, blobs)
    async with session.begin():
        version = await publish_guide(session, guide.id, blobs)

    async with session.begin():
        stored = (
            await session.execute(
                text("SELECT document FROM guide_versions WHERE id = :id"), {"id": version.id}
            )
        ).scalar_one()
    assert isinstance(stored, dict)
    assert stored["public_slug"] == guide.public_slug
    assert [step["ordinal"] for step in stored["steps"]] == [1, 2, 3]
    assert stored["steps"][0]["image_urls"]


async def test_a_guide_that_is_not_drafted_cannot_be_published(
    session: AsyncSession, blobs: BlobStore
) -> None:
    """The write side of the gate P0-10 AC4 only covers on the read side.

    Publishing mints what a printed QR code resolves to (D-017.2), and nothing here
    looked at the guide's status: a guide at `SEGMENTED`, `ENRICHED` or `FAILED` could be
    published outright whenever its rows happened to assemble. `FAILED` is the one that
    matters -- the pipeline has just declared those rows unrenderable, and a version
    minted from them is permanent.

    The rule is read off `LEGAL_TRANSITIONS` rather than spelled again here:
    `DRAFTED -> PUBLISHED` is the one entry in the table, so `check_transition` already
    says exactly "only a drafted guide may be published" and cannot drift from it.

    Red if `publish_guide` stops checking the status: a version is minted from the rows
    of a guide the pipeline failed on.
    """
    guide = await _create_guide(session, "draft0008")
    await _drive_to_drafted(session, guide, blobs)

    async def always_fails(guide_: Guide, outputs: StageOutputRepository) -> StageOutput:
        raise DraftInvalid("the operator's draft attempt failed")

    broken = StageRunner(session, {GuideStatus.DRAFTED: always_fails})
    with pytest.raises(StageFailed):
        await broken.run(guide.id, GuideStatus.DRAFTED)

    async with session.begin():
        failed = await GuideRepository(session).get(guide.id)
    assert failed is not None and failed.status is GuideStatus.FAILED

    with pytest.raises(IllegalTransition, match=r"FAILED -> PUBLISHED"):
        async with session.begin():
            await publish_guide(session, guide.id, blobs)

    async with session.begin():
        versions = (
            await session.execute(
                text("SELECT count(*) FROM guide_versions WHERE guide_id = :id"),
                {"id": guide.id},
            )
        ).scalar_one()
    assert versions == 0, "a failed guide was published anyway"


async def test_publishing_does_not_move_the_guides_status(
    session: AsyncSession, blobs: BlobStore
) -> None:
    """D-017.1. Minting a version is not a transition; `PUBLISHED` is terminal.

    Red if `publish_guide` sets the status: the guide could then never be re-drafted, and
    the AC6 probe below -- which needs the guide to stay workable after a publish -- would
    be unreachable, which is to say untested.
    """
    guide = await _create_guide(session, "draft0005")
    await _drive_to_drafted(session, guide, blobs)
    async with session.begin():
        await publish_guide(session, guide.id, blobs)
    async with session.begin():
        after = await GuideRepository(session).get(guide.id)
    assert after is not None
    assert after.status is GuideStatus.DRAFTED


async def test_version_numbers_increment_per_guide(session: AsyncSession, blobs: BlobStore) -> None:
    """Two publishes of one guide are version 1 and version 2.

    Red if `publish` hard-codes 1, which the unique constraint would then report as an
    integrity error at the second publish rather than as a wrong number.
    """
    guide = await _create_guide(session, "draft0006")
    await _drive_to_drafted(session, guide, blobs)
    async with session.begin():
        first = await publish_guide(session, guide.id, blobs)
    async with session.begin():
        second = await publish_guide(session, guide.id, blobs)
    assert (first.version_number, second.version_number) == (1, 2)


# --------------------------------------------------------------------------- AC6


async def test_a_published_version_is_unchanged_by_a_later_segmented_re_run(
    session: AsyncSession, engine: AsyncEngine, blobs: BlobStore
) -> None:
    """AC6. The failure versioning exists to prevent, made reachable and then refused.

    The sequence is a legal walk of the transition table, not a poke at the rows:

    1. drive the guide to `DRAFTED` and publish version 1;
    2. re-run `DRAFTED` with an assembler that raises, which is how a guide legally
       reaches `FAILED` from `DRAFTED` (`PUBLISHED` is terminal and publishing does not
       move the status, so this is the real operator path);
    3. re-run `SEGMENTED` from `FAILED` with a *different* segmenter -- different step
       ids and real instruction text, so the live rows visibly change.

    Then **both** halves, because either alone proves nothing:

    * the published version still renders byte for byte as it did, read back through a
      **second session** so no identity map can serve the answer;
    * a document assembled from the live rows *now differs* -- which is what makes the
      first assertion evidence rather than a tautology about a re-run that changed
      nothing.

    Red if `GuideVersion.document` is dropped and the version is rendered by assembling
    from live `Step` rows at read time: the first assertion then fails, because the
    second one proves those rows changed.
    """
    guide = await _create_guide(session, "draft0007")
    await _drive_to_drafted(session, guide, blobs)
    async with session.begin():
        await publish_guide(session, guide.id, blobs)

    factory = create_session_factory(engine)
    async with session_scope(factory) as reader, reader.begin():
        published = await GuideVersionRepository(reader).latest(guide.id)
    assert published is not None
    before = published.document.model_dump_json()

    async def always_fails(guide_: Guide, outputs: StageOutputRepository) -> StageOutput:
        raise DraftInvalid("the operator's draft attempt failed")

    broken = StageRunner(session, {GuideStatus.DRAFTED: always_fails})
    with pytest.raises(StageFailed):
        await broken.run(guide.id, GuideStatus.DRAFTED)

    rerun = _runner(
        session, blobs, segmenter=_step_stage("run2", instruction="Attach the cam lock.")
    )
    await rerun.run(guide.id, GuideStatus.SEGMENTED)

    async with session_scope(factory) as reader, reader.begin():
        after = await GuideVersionRepository(reader).latest(guide.id)
        live = await assemble_document(guide, StageOutputRepository(reader), blobs)
    assert after is not None
    assert after.document.model_dump_json() == before, (
        "the published version changed when SEGMENTED was re-run; an already-printed QR "
        "code now resolves to something else"
    )
    assert live.model_dump_json() != before, (
        "the SEGMENTED re-run produced the same document as the first run, so the "
        "assertion above compared a version against itself and proves nothing"
    )
    assert [step.instruction for step in live.steps] == ["Attach the cam lock."] * 3
