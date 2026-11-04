"""`OnePageOneStepSegmenter`: the SEGMENTED stage's Phase 0 stand-in (P0-08).

**This is a stand-in, not a segmenter.** One page becomes one step, in page order. It
reads no regions to decide anything -- it only attaches the regions a page already owns
to that page's step. Real manuals put three or four numbered steps on a page and
occasionally run one across a page break, neither of which this can express. PLAN.md 2.2
names the replacements: `HeuristicStepSegmenter` in Phase 1, then a learned sequence
model, which is also why `ports/segmenter.py` is a coroutine for an implementation that
is pure CPU today.

**Ordering comes from `Page.ordinal`, not from the order the caller passed.** The
repository happens to return pages sorted, so a segmenter that preserved input order
would be indistinguishable from this one in every test that uses the real stage -- and
would then be wrong the first time any caller builds its list another way. The sort is
asserted by feeding the pages in deliberately as 3, 1, 2.

**It never invents prose.** `Step.instruction_text` is left `None`, which is the domain's
"no enricher has run" (D-014.4). The placeholder `"[not yet enriched]"` is what
`Step.display_instruction` renders *for* `None`; storing it would make `Step.is_enriched`
report `True` for every step Phase 0 produced, and D-018's patch reset writes `None`, so
the segmenter and the enricher would hold two different spellings of "nothing has run"
in one table. Phase 0 is allowed to be dumb and is not allowed to look smart.

The stage writes nothing: it returns a frozen `StageOutput` and the runner owns the
transaction that replaces this stage's prior output (D-017, D-018).
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Sequence

from stepkit_core.domain import Guide, Page, Region, Step
from stepkit_core.pipeline.runner import StageFn
from stepkit_core.ports import StepSegmenter
from stepkit_core.store.repositories import StageOutput, StageOutputRepository

__all__ = ["OnePageOneStepSegmenter", "segment_stage"]


class OnePageOneStepSegmenter:
    """Satisfies `ports.StepSegmenter` structurally, never by subclassing (D-008)."""

    async def segment(self, pages: Sequence[Page], regions: Sequence[Region]) -> Sequence[Step]:
        """One `Step` per page, ordinals 1..n in page order.

        A page with no regions still yields a step with an empty `region_ids`, rather
        than being dropped. A guide whose step count silently disagrees with its page
        count is the harder failure to notice of the two, and P0-09 is where an empty
        step becomes a validation error with a page number attached.
        """
        by_page: defaultdict[object, list[Region]] = defaultdict(list)
        for region in regions:
            by_page[region.page_id].append(region)

        return tuple(
            Step(
                guide_id=page.guide_id,
                ordinal=ordinal,
                # Left absent on purpose. See the module docstring: `None` is the
                # domain's "no enricher has run", and the placeholder is a display
                # fallback that is never stored (D-014.4).
                instruction_text=None,
                region_ids=[region.id for region in by_page[page.id]],
            )
            for ordinal, page in enumerate(sorted(pages, key=lambda page: page.ordinal), start=1)
        )


def segment_stage(segmenter: StepSegmenter) -> StageFn:
    """Adapt a `StepSegmenter` to the stage signature the runner calls (D-018, D-020.4).

    SEGMENTED creates rows in a table it owns and patches nothing, so `patches` stays
    empty and the shape alone says what kind of stage this is. ENRICHED is the stage that
    patches these rows' `instruction_text`; this one must leave that column alone.

    The repository is read, never written: the pages and regions the two earlier stages
    produced are this stage's input, and the runner is the only committer (D-017).
    """

    async def segment(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        pages = await outputs.list_pages(guide.id)
        regions = await outputs.list_regions(guide.id)
        return StageOutput(rows=await segmenter.segment(pages, regions))

    return segment
