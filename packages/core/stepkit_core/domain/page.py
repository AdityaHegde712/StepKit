"""One rasterized page of the source PDF."""

from __future__ import annotations

import uuid

from pydantic import Field

from ._base import DomainModel
from .blob import BLOB_KEY_PATTERN

#: The media type of what `Page.image_blob_key` addresses. It lives in the domain and not
#: beside the adapter that writes it because three layers need the same answer and only
#: one of them may import `adapters/`: `adapters/ingest/pdf.py` stores the blob,
#: `adapters/layout/passthrough.py` fetches it, and `pipeline/draft.py` builds the
#: `BlobRef` whose URL the published document carries -- and `pipeline/` may not import
#: `adapters/` (D-015). The value is inside `BlobRef`'s frozen hash (D-020.3), so a second
#: literal anywhere is a second source of truth that misses the crop cache silently.
PAGE_CONTENT_TYPE = "image/png"


class Page(DomainModel):
    """Output of the RASTERIZED stage: one PDF page rendered to a stored image.

    Pixel dimensions are recorded because `BBox` is normalized: converting a region
    back to a pixel crop needs the size of the raster it was measured against.
    """

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    guide_id: uuid.UUID
    # 1-based, matching how a reader numbers pages. 0 would be a silent off-by-one
    # against every other ordinal in the domain.
    ordinal: int = Field(gt=0)
    width_px: int = Field(gt=0)
    height_px: int = Field(gt=0)
    # Content-addressed key into the BlobStore (D-011). A plain string, not a BlobRef:
    # BlobRef is defined with the ports in P0-03 and the domain depends on nothing.
    # The *pattern* is shared, though (D-015.4) -- it is a `str` constant with no
    # dependency, and the constraint belongs wherever the key is durable, not only on
    # the handle that produced it.
    image_blob_key: str = Field(pattern=BLOB_KEY_PATTERN)
