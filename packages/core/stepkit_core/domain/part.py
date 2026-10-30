"""A hardware item from a manual's parts table."""

from __future__ import annotations

import uuid

from pydantic import Field

from ._base import DomainModel


class Part(DomainModel):
    """One row of the parts table, e.g. "8x 15mm cam lock".

    Phase 0 produces an empty list; a real part table reader arrives in Phase 2.
    Deliberately minimal: no image, no per-step allocation, no dimensions. Those are
    Phase 2 and Phase 6 concerns and guessing their shape now is the D-008 failure mode.
    """

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    guide_id: uuid.UUID
    name: str = Field(min_length=1)
    quantity: int = Field(gt=0)
    # Manufacturer part number where the table prints one. Not an id: it is not
    # unique across manufacturers and is frequently absent.
    identifier: str | None = None
