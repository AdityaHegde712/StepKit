"""Steps and part tables to text -- the ENRICHED stage seams.

Two Protocols share this module because PLAN.md 2.2 lists `PartExtractor` as a seam
but the P0-03 file list has no `extractor.py`, and both are VLM-backed readers of an
already-segmented page. They are separate Protocols, not one with two methods: an
enricher that cannot read a parts table is a perfectly good enricher, and P0-08 ships
exactly that.

**Async.** Both run VLM inference (D-005), local or hosted. Either way the call must
yield the event loop.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from stepkit_core.domain import Page, Part, Region, Step


@runtime_checkable
class StepEnricher(Protocol):
    """Writes the instruction sentence, tools and ambiguity flags for one step.

    v1 is `VlmStepEnricher` (Phase 2). Phase 0 runs no enricher at all, which is why
    `Step.instruction_text` distinguishes `None` from `""` (D-014.4).
    """

    async def enrich(self, step: Step, images: Sequence[bytes]) -> Step:
        """Return a copy of `step` with instruction text filled in.

        Returns a new `Step` rather than mutating the argument: the caller holds the
        pre-enrichment value until the transaction commits, so a failed enrichment
        leaves the prior stage output intact (P0-06 AC4).
        """
        ...


@runtime_checkable
class PartExtractor(Protocol):
    """Reads the hardware inventory out of a parts-table region.

    Phase 0 produces an empty list; `VlmPartExtractor` arrives in Phase 2.
    """

    async def extract(self, page: Page, regions: Sequence[Region], image: bytes) -> Sequence[Part]:
        """Return the parts listed on `page`, empty if it has no parts table.

        Takes the regions `LayoutAnalyzer` already found, so the `PART_TABLE`
        rectangle is not re-discovered here. PLAN.md 2.2 names a table-structure
        model as the Phase 2 depth and those consume a table crop, not a page;
        without the regions this seam could not hand one over. Mirrors
        `StepSegmenter.segment`, which takes its upstream regions for the same
        reason.
        """
        ...
