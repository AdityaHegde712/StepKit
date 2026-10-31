"""Page image to classified regions -- the LAID_OUT stage seam.

**Async.** v1 shells out to Docling and Phase 1 swaps in a fine-tuned DocLayout-YOLO;
both are out-of-process or GPU inference that must yield the event loop.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from stepkit_core.domain import Page, Region


@runtime_checkable
class LayoutAnalyzer(Protocol):
    """Finds the diagram, text, part-table and callout regions on one page.

    v1 is `PassthroughLayoutAnalyzer` (P0-08), which emits a single full-page diagram
    region. Phase 1 replaces it without changing this signature.
    """

    async def analyze(self, page: Page, image: bytes) -> Sequence[Region]:
        """Classify the regions of `image`, the raster `page` describes.

        Takes the decoded bytes rather than a `BlobRef` so an analyzer never needs a
        `BlobStore`: the stage runner has already fetched the raster, and a port that
        pulled its own input would be two seams wearing one name.

        Per page, deliberately -- but **the P0-06 runner must call it concurrently**
        (`asyncio.gather` over the guide's pages), not in a `for` loop. A Phase 1
        DocLayout-YOLO adapter wants to micro-batch pages onto the GPU, and it can
        only do that if several calls are in flight at once. A sequential loop
        satisfies this signature perfectly and forecloses that silently, which is why
        it is written down here rather than left to be noticed later.
        """
        ...
