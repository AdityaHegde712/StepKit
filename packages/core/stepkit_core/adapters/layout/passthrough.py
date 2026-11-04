"""`PassthroughLayoutAnalyzer`: the LAID_OUT stage's Phase 0 stand-in (P0-08).

**This is a stand-in, not a layout analyzer.** It looks at nothing. Every page yields
exactly one `diagram` region covering the whole page, which is the dumbest answer that
is still structurally correct: the stage downstream gets regions to group, the player
gets something to render, and nothing in the walking skeleton has to pretend the
pipeline is smarter than it is. PLAN.md 2.2 names the replacements -- `DoclingLayoutAnalyzer`
in Phase 1, then a fine-tuned DocLayout-YOLO -- and `ports/layout.py` is the signature
both of them keep. Improving the *detection* here is wasted work; the file exists to be
deleted.

**The box is a page fraction, and that is the one property worth keeping.** `BBox` is
normalized `[0, 1]` (domain/bbox.py), so `FULL_PAGE` is the same answer for a 1700x2200
Letter raster and for a 6000x200 one, and a crop derived from it stays correct if the
page is re-rasterized at another DPI (D-007 permits that re-run). A Phase 1 analyzer
measures pixels and must divide by `Page.width_px`/`height_px` -- and clamp, because the
bound is exact and `x_px / width_px` can land on `1.0000000000000002`. The two
extreme-aspect probes in `test_adapters_layout_passthrough.py` are what make that a red
test rather than a comment.

**The stage fetches the rasters and analyses the pages concurrently (D-020.4).**
`ports/layout.py` requires the calls to be in flight at once rather than in a `for` loop,
because a DocLayout-YOLO adapter micro-batches pages onto the GPU and a sequential loop
forecloses that silently while satisfying the signature perfectly. `asyncio.gather`
preserves input order, so the regions come back in page order with no second sort.

The cost of the gather is that every page's *stored* raster is resident at once, which is
the one place this stage departs from P0-07's "peak memory is one page". It is bounded by
`MAX_PAGES` in `adapters/ingest/pdf.py` times the size of a stored PNG -- tens of
kilobytes for line art -- not by the decoded pixmap, which this adapter never materialises.
A Phase 1 analyzer that decodes is where that stops being free, and it is the analyzer's
own bound to set when it has one.

The stage writes nothing: it returns a frozen `StageOutput` and the runner owns the
transaction that replaces this stage's prior output (D-017, D-018).
"""

from __future__ import annotations

import asyncio
from collections.abc import Sequence
from typing import Final

# PAGE_CONTENT_TYPE comes from the domain rather than from the adapter that writes the
# blob: it is one literal shared by three layers (D-023.5), and a second spelling here
# would be a second source of truth -- `BlobRef` is frozen and hashable with
# `content_type` inside its hash (D-020.3). Taking it from `adapters/ingest/pdf.py`
# instead, as this module first did, made `pymupdf` and the whole D-022 ML closure a
# hard import dependency of a pure-CPU stage that never parses a PDF.
from stepkit_core.domain import PAGE_CONTENT_TYPE, BBox, Guide, Page, Region, RegionKind
from stepkit_core.pipeline.runner import StageFn
from stepkit_core.ports import BlobRef, BlobStore, LayoutAnalyzer
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

__all__ = ["FULL_PAGE", "PASSTHROUGH_KIND", "PassthroughLayoutAnalyzer", "layout_stage"]

#: The whole page, in normalized coordinates. A module constant and not an inline
#: literal so the one claim this adapter makes is stated once and can be imported by a
#: test that wants to assert against it.
FULL_PAGE: Final = BBox(x0=0.0, y0=0.0, x1=1.0, y1=1.0)

#: `diagram` and not `unknown`. `UNKNOWN` is a real verdict from an analyzer that ran and
#: could not decide (domain/enums.py); this one did not look, but the thing a manual page
#: mostly *is* is a diagram, and P0-09 assembles a guide from diagram regions. Claiming
#: `unknown` would be equally dishonest and additionally useless.
PASSTHROUGH_KIND: Final = RegionKind.DIAGRAM


class PassthroughLayoutAnalyzer:
    """Satisfies `ports.LayoutAnalyzer` structurally, never by subclassing (D-008)."""

    async def analyze(self, page: Page, image: bytes) -> Sequence[Region]:
        """One full-page `diagram` region. `image` is accepted and deliberately unread.

        The parameter stays because the port declares it and Phase 1 needs it; reading it
        here would be work in service of an answer that does not depend on it.
        """
        return (Region(page_id=page.id, kind=PASSTHROUGH_KIND, bbox=FULL_PAGE),)


def layout_stage(analyzer: LayoutAnalyzer, blobs: BlobStore) -> StageFn:
    """Adapt a `LayoutAnalyzer` to the stage signature the runner calls (D-018, D-020.4).

    LAID_OUT creates rows in a table it owns and patches nothing, so `patches` stays
    empty and the shape alone says what kind of stage this is.

    The repository is read, never written: the pages RASTERIZED produced are this stage's
    input, and the runner is the only committer (D-017). It lives here beside the adapter
    rather than in `pipeline/`, which stays free of concrete implementations; P0-11's
    worker is the composition root that pairs this with a `GuideStatus` key.
    """

    async def analyse_page(page: Page) -> Sequence[Region]:
        image = await blobs.get(BlobRef(key=page.image_blob_key, content_type=PAGE_CONTENT_TYPE))
        return await analyzer.analyze(page, image)

    async def lay_out(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        pages = await outputs.list_pages(guide.id)
        # Concurrent by requirement, not by taste -- see the module docstring and
        # `ports/layout.py`. `gather` returns results in the order of its arguments, so
        # the regions stay in page order without a second sort.
        per_page = await asyncio.gather(*(analyse_page(page) for page in pages))
        return StageOutput(rows=tuple(region for regions in per_page for region in regions))

    return lay_out
