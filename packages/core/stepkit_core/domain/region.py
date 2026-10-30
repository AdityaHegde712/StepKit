"""A classified rectangle on a page."""

from __future__ import annotations

import uuid

from pydantic import Field

from ._base import DomainModel
from .bbox import BBox
from .enums import RegionKind


class Region(DomainModel):
    """Output of the LAID_OUT stage: one region of one page, with a kind.

    Regions belong to a page rather than to a step. Segmentation (SEGMENTED) then
    groups them into steps, and under D-007 it may be re-run and regroup them
    differently without the layout stage being redone.
    """

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    page_id: uuid.UUID
    kind: RegionKind
    bbox: BBox
