"""The state machine, declared as one frozen table (AC1).

PLAN.md 2.1 draws the pipeline; this module is that drawing in a form the code reads, so
nothing downstream has to re-derive it from scattered `if` statements. Three things in
the table are not in the drawing, and each is load-bearing.

**Every stage target transitions to itself.** This is not a convenience. `complete` and
`fail` on the job queue are fenced on `(claimed_by, claimed_at)` (P0-05): a worker that
overruns `VISIBILITY_TIMEOUT` updates zero rows and is *not told*, so the job is reclaimed
and the stage runs a second time -- against a guide that already holds that stage's target
status. Without the self-loop the state machine would mark a perfectly healthy guide
`FAILED` for doing exactly what D-007 says stages must tolerate. It is also what AC3's
"running twice produces byte-identical rows" requires: the second run is a self-transition.

**`FAILED` leads back to every stage target.** PLAN.md 2.1 calls failure resumable, and
the guide's pre-failure status is not preserved -- `set_status` overwrites it -- so the
table cannot be narrower than "any stage may be retried" without inventing a second column
to remember where the guide was. `PUBLISHED` is deliberately *not* in that set: publishing
a guide whose last stage failed is the one resumption that must stay a human decision.

**`PUBLISHED` is terminal.** Re-publishing mints a new `GuideVersion` (PLAN.md 2.4 step 8);
it does not move the guide's status, and no stage may run against a published guide.

**Why job targets need the table and not a field constraint (AC1a).** `JobRecord.stage` is
a `GuideStatus` (D-015.3), so `RECEIVED` and `FAILED` are representable as job targets and
nothing at the `JobQueue` seam rejects them. They cannot be rejected by a validator either,
because legality depends on the guide's *current* status as well as the target -- which no
field constraint can see. `check_job_target` is the only door, and `pipeline/runner.py`
routes every `enqueue` through it.
"""

from __future__ import annotations

from collections.abc import Mapping
from types import MappingProxyType
from typing import Final

from stepkit_core.domain import GuideStatus
from stepkit_core.pipeline.stages import STAGE_TARGETS

__all__ = ["LEGAL_TRANSITIONS", "IllegalTransition", "check_job_target", "check_transition"]


# N818 wants an `Error` suffix. P0-06 AC2 names this exception `IllegalTransition`
# verbatim and it is already referenced by that name in TASKS.md and DECISIONS.md;
# renaming it to satisfy a convention would make the spec and the code disagree.
class IllegalTransition(Exception):  # noqa: N818
    """A guide was asked to move into a status it cannot reach from where it is.

    Raised *before* anything is written, and never converted into a `FAILED` guide: it
    means the queue and the guide disagree, not that the guide is broken. Marking a
    healthy guide `FAILED` because a stale job named the wrong stage is the failure this
    exception exists to make loud.
    """

    def __init__(
        self, current: GuideStatus, target: GuideStatus, reason: str | None = None
    ) -> None:
        self.current = current
        self.target = target
        reachable = sorted(status.value for status in LEGAL_TRANSITIONS[current])
        super().__init__(
            f"{current.value} -> {target.value}: "
            + (reason or f"from {current.value} a guide may reach {reachable or 'nothing'}")
        )


#: Current status -> every status it may legally become. See the module docstring for the
#: three entries that are not drawn in PLAN.md 2.1. `MappingProxyType` because a module
#: constant any importer can rewrite is shared mutable state across the whole process.
LEGAL_TRANSITIONS: Final[Mapping[GuideStatus, frozenset[GuideStatus]]] = MappingProxyType(
    {
        GuideStatus.RECEIVED: frozenset({GuideStatus.RASTERIZED, GuideStatus.FAILED}),
        GuideStatus.RASTERIZED: frozenset(
            {GuideStatus.RASTERIZED, GuideStatus.LAID_OUT, GuideStatus.FAILED}
        ),
        GuideStatus.LAID_OUT: frozenset(
            {GuideStatus.LAID_OUT, GuideStatus.SEGMENTED, GuideStatus.FAILED}
        ),
        GuideStatus.SEGMENTED: frozenset(
            {GuideStatus.SEGMENTED, GuideStatus.ENRICHED, GuideStatus.FAILED}
        ),
        GuideStatus.ENRICHED: frozenset(
            {GuideStatus.ENRICHED, GuideStatus.DRAFTED, GuideStatus.FAILED}
        ),
        GuideStatus.DRAFTED: frozenset(
            {GuideStatus.DRAFTED, GuideStatus.PUBLISHED, GuideStatus.FAILED}
        ),
        GuideStatus.PUBLISHED: frozenset(),
        GuideStatus.FAILED: frozenset(
            {
                GuideStatus.RASTERIZED,
                GuideStatus.LAID_OUT,
                GuideStatus.SEGMENTED,
                GuideStatus.ENRICHED,
                GuideStatus.DRAFTED,
                # A retry that fails again. Without this, the second failure of a job on
                # its way to DEAD raises instead of being recorded.
                GuideStatus.FAILED,
            }
        ),
    }
)


def check_transition(current: GuideStatus, target: GuideStatus) -> None:
    """Raise `IllegalTransition` unless a guide at `current` may become `target` (AC2)."""
    if target not in LEGAL_TRANSITIONS[current]:
        raise IllegalTransition(current, target)


def check_job_target(current: GuideStatus, target: GuideStatus) -> None:
    """Raise unless `target` is a status a *queued stage* may drive `current` into (AC1a).

    Strictly narrower than `check_transition`, and the narrowing is the point. Every
    legal transition a human performs is not a legal job: `DRAFTED -> PUBLISHED` is a
    legal transition and an illegal job target, because publishing is an approval and not
    a stage. The membership test runs first so the message names the real objection --
    "nothing produces this status" rather than "you cannot get there from here".
    """
    if target not in STAGE_TARGETS:
        raise IllegalTransition(
            current,
            target,
            f"no stage produces {target.value}; a job may only target "
            f"{sorted(status.value for status in STAGE_TARGETS)}",
        )
    check_transition(current, target)
