"""Shared configuration for every domain model.

This is a ConfigDict holder, not an abstraction layer (D-008). It has no methods
and no hooks. It exists because `extra="forbid"` must hold for all seven models,
and seven copies of the same config is how one of them quietly loses it.
"""

from __future__ import annotations

from pydantic import BaseModel, ConfigDict


class DomainModel(BaseModel):
    # extra="forbid": a typo'd field name from a VLM response or a stale DB column
    # must fail loudly here rather than vanish into an ignored key.
    #
    # validate_assignment: `Guide` is mutable and is driven through a state machine, so
    # an illegal value assigned after construction is as bad as one passed to it. Cost
    # was measured, not assumed: ~0.7 us per assignment, ~1.4 ms for a 40-page manual at
    # 50 regions per page. It is dead config on the frozen models (`BBox`, `GuideVersion`)
    # because `frozen` short-circuits assignment before validation runs; it is declared
    # here anyway so the two mutable models cannot lose it by inheriting a different base.
    model_config = ConfigDict(extra="forbid", validate_assignment=True)
