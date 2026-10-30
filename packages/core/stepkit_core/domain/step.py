"""One assembly step: the unit the player renders a screen at a time."""

from __future__ import annotations

import uuid
from typing import Final

from pydantic import Field

from ._base import DomainModel

#: Shown in place of instruction text that no enrichment stage has written yet.
#: Phase 0 renders this verbatim (P0-08). It lives here once so that removing the
#: placeholder in Phase 2 is a one-line change rather than a grep across the repo.
NOT_YET_ENRICHED: Final = "[not yet enriched]"


class Step(DomainModel):
    """Output of the SEGMENTED stage, enriched in place by the ENRICHED stage."""

    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    guide_id: uuid.UUID
    # 1-based and contiguous across a guide; the draft assembler (P0-09) rejects
    # gaps and duplicates, which is a whole-collection property this field cannot see.
    ordinal: int = Field(gt=0)
    # `None` means no enricher has run. An empty string means one ran and produced
    # nothing, which is a model-quality bug and must stay visible as one -- collapsing
    # both into "" would make an unenriched guide indistinguishable from a broken one.
    instruction_text: str | None = None
    # Regions this step draws its diagram from, in render order. Ids rather than
    # embedded Regions: a step's regions live on different pages and are owned by an
    # earlier stage that may be re-run independently (D-007).
    region_ids: list[uuid.UUID] = Field(default_factory=list)

    @property
    def is_enriched(self) -> bool:
        """Whether an enrichment stage has written instruction text, empty or not."""
        return self.instruction_text is not None

    @property
    def display_instruction(self) -> str:
        """Instruction text for a reader, substituting the placeholder when absent."""
        return NOT_YET_ENRICHED if self.instruction_text is None else self.instruction_text
