"""`OnePageOneStepSegmenter`: one page becomes one step (P0-08).

Two of the acceptance criteria here are the easy ones to fake, so both are probed
against the shape that can actually be wrong:

* **ordering** is proven by feeding the pages out of order. A fixture already in order,
  handed to code that preserves input order, asserts nothing about ordering at all;
* **"not enriched"** is proven against the domain's own predicates, `Step.is_enriched`
  and `Step.display_instruction`, not against a string spelled in this file. The
  placeholder is a *display* fallback for `None` and is never stored (D-014.4); a
  segmenter that wrote it would make every unenriched step report `is_enriched is True`
  and would disagree with the reset D-018's patch path performs.

Each test names the change that turns it red (B-009).
"""

from __future__ import annotations

import inspect
import uuid
from pathlib import Path
from typing import Any, cast

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.adapters.layout import PassthroughLayoutAnalyzer
from stepkit_core.adapters.segment import OnePageOneStepSegmenter
from stepkit_core.adapters.segment import one_page_one_step as segment_module
from stepkit_core.adapters.segment.one_page_one_step import segment_stage
from stepkit_core.domain import BBox, Guide, Page, Region, RegionKind, Step
from stepkit_core.domain.step import NOT_YET_ENRICHED
from stepkit_core.ports import BlobRef, BlobStore, StepSegmenter
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

LETTER_AT_200_DPI = (1700, 2200)
# Non-square and nothing like a default: a bbox that is accidentally right for a Letter
# page cannot also be right for this one unless it is genuinely a page fraction.
VERY_WIDE = (6000, 200)

PNG = "image/png"
DIGEST = "b" * 64


def guide_for() -> Guide:
    return Guide(source_filename="manual.pdf", source_blob_key=DIGEST, public_slug="slug5678")


async def store_pages(
    store: BlobStore, guide_id: uuid.UUID, sizes: list[tuple[int, int]]
) -> list[Page]:
    pages: list[Page] = []
    for ordinal, (width, height) in enumerate(sizes, start=1):
        ref = await store.put(f"raster for page {ordinal}".encode(), PNG)
        pages.append(
            Page(
                guide_id=guide_id,
                ordinal=ordinal,
                width_px=width,
                height_px=height,
                image_blob_key=ref.key,
            )
        )
    return pages


def pages_for(guide_id: uuid.UUID, count: int) -> list[Page]:
    return [
        Page(
            guide_id=guide_id,
            ordinal=ordinal,
            width_px=LETTER_AT_200_DPI[0],
            height_px=LETTER_AT_200_DPI[1],
            image_blob_key=DIGEST,
        )
        for ordinal in range(1, count + 1)
    ]


def full_page_region(page: Page) -> Region:
    return Region(
        page_id=page.id,
        kind=RegionKind.DIAGRAM,
        bbox=BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0),
    )


class ReadingRepository:
    """Serves what earlier stages wrote; every other attribute is a write (D-018)."""

    def __init__(self, pages: list[Page], regions: list[Region]) -> None:
        self._pages = pages
        self._regions = regions

    async def list_pages(self, guide_id: uuid.UUID) -> list[Page]:
        return [page for page in self._pages if page.guide_id == guide_id]

    async def list_regions(self, guide_id: uuid.UUID) -> list[Region]:
        return list(self._regions)

    def __getattr__(self, name: str) -> Any:
        raise AssertionError(
            f"the SEGMENTED stage called StageOutputRepository.{name}; a stage returns a "
            "StageOutput and the runner is the only committer (D-017, D-018)"
        )


# --------------------------------------------------------------------------- AC1


async def test_one_page_one_step_segmenter_satisfies_the_step_segmenter_port() -> None:
    """AC1, with the same caveat the layout test carries.

    `StepSegmenter` is `@runtime_checkable`, so `isinstance` compares **method names
    only** -- an object with `segment(self)` and no arguments passes it. The signature
    comparison is the half that can fail on a real mistake.

    Red if `segment` is renamed or removed, or if a parameter name, order, kind or
    annotation drifts from the port. Blind to behaviour, which every test below covers.
    """
    segmenter = OnePageOneStepSegmenter()
    assert isinstance(segmenter, StepSegmenter)

    port = inspect.signature(StepSegmenter.segment)
    adapter = inspect.signature(OnePageOneStepSegmenter.segment)
    assert str(adapter) == str(port), (
        f"OnePageOneStepSegmenter.segment{adapter} does not match StepSegmenter.segment{port}; "
        "runtime_checkable only compares method names, so this is the half that can fail"
    )


# --------------------------------------------------------------------------- AC2


async def test_a_three_page_guide_yields_three_steps_with_ordinals_one_two_three() -> None:
    """AC2's count and numbering.

    **Page 2 deliberately carries two regions.** With one region per page the fixture
    cannot tell "a step per page" from "a step per region" -- both produce three steps --
    and the planted per-region segmenter passed this test before the second region was
    added. The asymmetry is what makes the count assertion mean what its name says.

    Red if the segmenter emits a step per region rather than per page, if it numbers from
    0, or if it copies the page ordinal instead of numbering the steps contiguously.
    """
    guide_id = uuid.uuid4()
    pages = pages_for(guide_id, 3)
    regions = [full_page_region(page) for page in pages]
    second_region_on_page_two = Region(
        page_id=pages[1].id, kind=RegionKind.TEXT, bbox=BBox(x0=0.0, y0=0.0, x1=0.5, y1=0.5)
    )
    regions.insert(2, second_region_on_page_two)

    steps = await OnePageOneStepSegmenter().segment(pages, regions)

    assert len(steps) == 3, f"four regions over three pages produced {len(steps)} steps"
    assert [step.ordinal for step in steps] == [1, 2, 3]
    assert {step.guide_id for step in steps} == {guide_id}
    assert [len(step.region_ids) for step in steps] == [1, 2, 1]


async def test_a_page_with_no_regions_still_yields_a_step_with_no_region_ids() -> None:
    """The P0-08 -> P0-09 seam, asserted here because nothing else asserts it.

    `segment`'s docstring says a barren page keeps its step with an empty `region_ids`
    rather than being dropped, and `pipeline/draft.py` is written against that promise:
    its `NO_REGIONS_MESSAGE` names the page a step came from, and the message is only
    reachable if the step exists. Every other test in this file gives every page a
    region, so a segmenter that skipped barren pages left the whole suite green -- and
    the guide would then be silently short a page, which is the failure the docstring
    says this behaviour exists to prevent.

    Red if `segment` skips pages with no regions: the count drops to 2 and the shape
    becomes [1, 1].
    """
    guide_id = uuid.uuid4()
    pages = pages_for(guide_id, 3)
    regions = [full_page_region(pages[0]), full_page_region(pages[2])]

    steps = await OnePageOneStepSegmenter().segment(pages, regions)

    assert len(steps) == 3, f"three pages with regions on two of them produced {len(steps)} steps"
    assert [step.ordinal for step in steps] == [1, 2, 3]
    assert [len(step.region_ids) for step in steps] == [1, 0, 1], (
        "the page with no regions lost its step; a guide whose step count silently "
        "disagrees with its page count is the harder failure to notice"
    )


async def test_pages_given_out_of_order_still_yield_steps_in_page_order() -> None:
    """AC2's ordering claim, probed the only way it can be.

    The pages are handed over as 3, 1, 2. A segmenter that preserves input order -- which
    is every naive implementation, and which an already-sorted fixture would certify --
    produces steps whose single region belongs to page 3 first. The ordinals alone cannot
    catch that: numbering a shuffled list 1, 2, 3 still reads as "1, 2, 3 in order", so
    each step is checked against the page it actually came from.

    Red if `segment` stops sorting by `Page.ordinal`, or if it sorts the steps' ordinals
    without reordering the pages they describe.
    """
    guide_id = uuid.uuid4()
    first, second, third = pages_for(guide_id, 3)
    regions = {page.id: full_page_region(page) for page in (first, second, third)}

    steps = await OnePageOneStepSegmenter().segment([third, first, second], list(regions.values()))

    assert [step.ordinal for step in steps] == [1, 2, 3]
    assert [step.region_ids for step in steps] == [
        [regions[first.id].id],
        [regions[second.id].id],
        [regions[third.id].id],
    ]


# --------------------------------------------------------------------------- AC3


async def test_each_step_references_exactly_one_full_page_region(tmp_path: Path) -> None:
    """AC3, through the real layout adapter rather than a hand-built region.

    The pages are a Letter raster and a 6000x200 one. `BBox` is normalized, so both must
    come back as exactly `(0, 0, 1, 1)`: a hard-coded box measured off a default page, or
    one derived from pixel extents, cannot satisfy both.

    Red if a step gains or loses a region, if the region stops covering the full page, or
    if the bbox ever becomes a function of the raster's shape.
    """
    store = LocalBlobStore(tmp_path / "blobs")
    guide_id = uuid.uuid4()
    pages = await store_pages(store, guide_id, [LETTER_AT_200_DPI, VERY_WIDE])
    analyzer = PassthroughLayoutAnalyzer()
    regions = [
        region
        for page in pages
        for region in await analyzer.analyze(
            page, await store.get(BlobRef(key=page.image_blob_key, content_type=PNG))
        )
    ]

    steps = await OnePageOneStepSegmenter().segment(pages, regions)

    by_id = {region.id: region for region in regions}
    assert len(steps) == 2
    for step, page in zip(steps, pages, strict=True):
        assert len(step.region_ids) == 1, f"step {step.ordinal} references {step.region_ids}"
        region = by_id[step.region_ids[0]]
        assert region.page_id == page.id
        assert (region.bbox.x0, region.bbox.y0, region.bbox.x1, region.bbox.y1) == (
            0.0,
            0.0,
            1.0,
            1.0,
        )


# --------------------------------------------------------------------------- AC4


async def test_a_freshly_segmented_step_is_not_enriched() -> None:
    """AC4 as corrected: `instruction_text` stays `None`, and the domain says so.

    Asserted through `Step.is_enriched` and `Step.display_instruction` rather than
    through a literal written here, because the hazard is precisely that the two can
    disagree: storing `"[not yet enriched]"` makes `display_instruction` *look* right
    while `is_enriched` reports `True` for every step the enricher has never touched, and
    D-018's patch reset writes `None`, so a re-run would then leave two spellings of
    "nothing has run" in one table.

    Red if the segmenter invents prose of any kind, including the placeholder itself.
    """
    pages = pages_for(uuid.uuid4(), 2)
    regions = [full_page_region(page) for page in pages]

    steps = await OnePageOneStepSegmenter().segment(pages, regions)

    assert [step.instruction_text for step in steps] == [None, None]
    assert not any(step.is_enriched for step in steps)
    assert {step.display_instruction for step in steps} == {NOT_YET_ENRICHED}


# --------------------------------------------------------------------------- D-018


async def test_the_segment_stage_returns_step_rows_and_no_patches() -> None:
    """D-018/D-020.4: SEGMENTED creates rows in a table it owns and patches nothing.

    Red if the stage returns a bare sequence, if it patches rows an earlier stage made,
    if it writes to the database itself -- the repository it is handed raises on every
    attribute except the two reads a stage is entitled to -- or if `StageOutput` stops
    being frozen.
    """
    guide = guide_for()
    pages = pages_for(guide.id, 3)
    regions = [full_page_region(page) for page in pages]

    stage = segment_stage(OnePageOneStepSegmenter())
    output = await stage(guide, cast(StageOutputRepository, ReadingRepository(pages, regions)))

    assert isinstance(output, StageOutput)
    assert tuple(output.patches) == ()
    assert [type(row) for row in output.rows] == [Step, Step, Step]
    assert [cast(Step, row).ordinal for row in output.rows] == [1, 2, 3]
    assert {cast(Step, row).guide_id for row in output.rows} == {guide.id}


# --------------------------------------------------------------------------- AC5


def test_the_module_docstring_declares_the_phase_0_standin_and_its_replacement() -> None:
    """AC5. Red if the module stops saying it is a stand-in, or stops naming what
    replaces it -- which is what keeps a reader from improving this file in place."""
    # Whitespace-normalised: the claim is the sentence, not where it happens to wrap.
    docstring = " ".join((segment_module.__doc__ or "").split())
    assert "Phase 0" in docstring
    assert "stand-in" in docstring
    assert "HeuristicStepSegmenter" in docstring
    assert "sequence model" in docstring
