"""Source document to rasterized pages -- the RASTERIZED stage seam.

**Async.** `ingest` reads a PDF and writes one blob per page; both are I/O, and the
worker is an asyncio loop. Every stage port in this package is a coroutine for the
same reason, so no caller has to remember which stages block.
"""

from __future__ import annotations

import uuid
from collections.abc import Sequence
from typing import Protocol, runtime_checkable

from stepkit_core.domain import Page

from .blobstore import BlobRef


@runtime_checkable
class Ingestor(Protocol):
    """Turns an uploaded source document into stored page rasters.

    v1 is `PdfIngestor` (PyMuPDF at 200 DPI, P0-07). PLAN.md 2.2 lists photo bundles
    and video as the later depth -- which is why the parameter is a `BlobRef` and not
    a PDF-shaped type.
    """

    async def ingest(self, guide_id: uuid.UUID, source: BlobRef) -> Sequence[Page]:
        """Rasterize `source` and return one `Page` per page, in reading order.

        Takes the id rather than the `Guide`: an ingestor has no business reading
        `status` or `last_error`, and an adapter holding the aggregate is an adapter
        that can drive the state machine P0-06 owns.

        Returns the pages rather than persisting them: under D-007 the stage runner
        owns the transaction that replaces this stage's prior output, and an adapter
        that wrote its own rows could not participate in it.
        """
        ...
