"""The pipeline's shape, as data: which stage follows which, and which are queueable.

**Deliberately dependency-free beyond the domain.** This module is the one place that
states PLAN.md 2.1's ordering, and `transitions.py` reads it to decide what a job may
target. Importing the store here would drag SQLAlchemy into the transition table, which
is a pure-data module a unit test must be able to import without a database. The stage
*callable* type therefore lives in `runner.py`, next to the repository it is handed.

**Not a registry (D-008).** There is no registration call, no entry point and no plugin
lookup: two frozen constants and a successor mapping a reader can check against the
diagram in PLAN.md 2.1 in ten seconds. `StageRunner` is handed its implementations by
whoever constructs it -- the worker in P0-11, a test here -- so adding a stage in Phase 1
is an entry in `STAGE_SUCCESSOR` plus a function, not a subscription to machinery.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from stepkit_core.domain import GuideStatus

__all__ = ["FIRST_STAGE", "STAGE_SUCCESSOR", "STAGE_TARGETS"]

#: The status each stage drives the guide into, mapped to the stage that runs next.
#:
#: The keys are therefore exactly the statuses a worker job may target (`STAGE_TARGETS`),
#: which is what makes AC1a expressible: `RECEIVED` is not here because no stage produces
#: it -- it is what an upload creates -- and `FAILED` is not here because it is an outcome
#: rather than a destination anything schedules.
#:
#: `DRAFTED` maps to `None` rather than to `PUBLISHED` on purpose. Publishing is a human
#: approval action (PLAN.md 2.4 step 8, `ports/__init__.py`), so no job may ever drive a
#: guide into `PUBLISHED`; `LEGAL_TRANSITIONS` still permits the transition itself,
#: because P0-09's publish path performs it outside the queue.
#:
#: Wrapped in `MappingProxyType` for the same reason as `LEGAL_TRANSITIONS`: a module
#: constant that any importer can mutate is shared state, and the mutation is invisible
#: at the point it matters. A test for immutability that mutates is how this was found
#: (B-012).
STAGE_SUCCESSOR: Final[Mapping[GuideStatus, GuideStatus | None]] = MappingProxyType(
    {
        GuideStatus.RASTERIZED: GuideStatus.LAID_OUT,
        GuideStatus.LAID_OUT: GuideStatus.SEGMENTED,
        GuideStatus.SEGMENTED: GuideStatus.ENRICHED,
        GuideStatus.ENRICHED: GuideStatus.DRAFTED,
        GuideStatus.DRAFTED: None,
    }
)

#: Every status a `JobRecord.stage` may legally name. Derived, not re-spelled: a second
#: literal list would be a second source of truth, and D-015.3 refuses those by name.
STAGE_TARGETS: Final[frozenset[GuideStatus]] = frozenset(STAGE_SUCCESSOR)

#: What an upload enqueues. A guide is created `RECEIVED`; the first stage rasterizes it.
FIRST_STAGE: Final = GuideStatus.RASTERIZED
