"""One rasterized page of the source PDF."""

from __future__ import annotations

import uuid

from pydantic import Field

from ._base import DomainModel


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
    image_blob_key: str = Field(min_length=1)
