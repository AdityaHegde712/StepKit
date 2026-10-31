"""Regions to ordered steps -- the SEGMENTED stage seam.

**Async.** Phase 0's implementation is pure CPU, so this one is the judgement call.
It is a coroutine anyway, because PLAN.md 2.2 names "learned sequence model" as the
later depth and PLAN.md section 4 says later phases swap implementations and never
signatures. A sync port today would have to become async the moment segmentation runs
on the GPU, and that change would reach every caller -- the exact cost the seam exists
to avoid. Paying one `await` now is cheaper than a signature migration later.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from stepkit_core.domain import Page, Region, Step


@runtime_checkable
class StepSegmenter(Protocol):
    """Groups page regions into the ordered steps a reader works through.

    v1 is `OnePageOneStepSegmenter` (P0-08): one page, one step, deliberately naive.
    """

    async def segment(self, pages: Sequence[Page], regions: Sequence[Region]) -> Sequence[Step]:
        """Return steps with contiguous 1-based ordinals, in assembly order.

        Takes every page of the guide at once because a step can span a page boundary,
        which a per-page signature could not express.
        """
        ...
