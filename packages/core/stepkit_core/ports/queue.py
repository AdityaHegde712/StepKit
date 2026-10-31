"""The pipeline's durable job queue (D-006).

**No Postgres here, on purpose.** D-006 backs this with a `jobs` table claimed via
`SELECT ... FOR UPDATE SKIP LOCKED`, but none of that appears below: no session, no
connection, no row type. A port that mentioned `AsyncSession` would be unusable
without a database, which would defeat the only reason to have the port. The
implementation lands in `store/queue.py` (P0-05), and `test_ports.py` fails the build
if a driver is ever imported into this package.

**Why `JobRecord` lives here and not in `domain/`.** A job is not part of the
assembly-manual vocabulary; it is how the pipeline schedules work on one. Keeping it
out of `domain/` also keeps the domain-import guard meaningful. Dependencies point
inward, so this module imports `domain` and never the reverse.

**Async.** All four methods are coroutines: every one of them is a database round trip
under an async SQLAlchemy engine, and a synchronous claim would block the worker loop.
"""

from __future__ import annotations

import uuid
from enum import StrEnum
from typing import Protocol, runtime_checkable

from pydantic import AwareDatetime, BaseModel, ConfigDict, Field

from stepkit_core.clock import utc_now
from stepkit_core.domain import GuideStatus


class JobState(StrEnum):
    """Lifecycle of one queued job.

    `FAILED` is retryable and `DEAD` is terminal: P0-05 moves a job to `DEAD` once
    `max_attempts` is exhausted, so an unprocessable guide stops consuming workers
    instead of looping forever. `max_attempts` itself is implementation policy and
    is deliberately absent from the record.
    """

    PENDING = "pending"
    CLAIMED = "claimed"
    DONE = "done"
    FAILED = "failed"
    DEAD = "dead"


class JobRecord(BaseModel):
    """A snapshot of one queued job, as handed to the worker that claimed it.

    Frozen (D-014.5): the queue owns job state, and a worker that could mutate its
    copy would be writing to a value the database has already moved on from. State
    changes go back through `complete` and `fail`, never through assignment.
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    # Client-generated (D-014.1), so a stage that commits and then dies before its
    # ack is retried onto the same primary key -- a detectable duplicate rather than
    # a second job for the same work.
    id: uuid.UUID = Field(default_factory=uuid.uuid4)
    guide_id: uuid.UUID
    # The status this job drives the guide *into*, which is also the `stage` half of
    # D-007's `(guide_id, stage)` idempotency key. Reusing `GuideStatus` rather than
    # minting a parallel `Stage` enum keeps one vocabulary: a second one would have
    # to be mapped onto this one in P0-06, and mapping tables drift. The wart is that
    # `RECEIVED` and `FAILED` are not legal job targets; P0-06's transition table is
    # where that is enforced, because legality depends on the current status too.
    stage: GuideStatus
    state: JobState = JobState.PENDING
    attempts: int = Field(default=0, ge=0)
    created_at: AwareDatetime = Field(default_factory=utc_now)
    # When this job next becomes claimable. P0-05 AC3 pushes it forward on each
    # failure for exponential backoff. On the record rather than hidden in the
    # `jobs` table, so backoff is observable through the port: a test that could
    # only see it by reading Postgres directly would be testing the detail D-006
    # keeps out of this seam. Defaults to now, so a fresh job is due immediately
    # and "due" stays one comparison rather than a None branch.
    next_attempt_at: AwareDatetime = Field(default_factory=utc_now)
    # `None` until claimed (D-014.4), never a sentinel such as "unclaimed".
    claimed_by: str | None = None
    claimed_at: AwareDatetime | None = None


@runtime_checkable
class JobQueue(Protocol):
    """Durable work scheduling for the pipeline state machine.

    **How a caller joins its transaction (D-015.5).** `complete` and `enqueue` are
    documented below as happening inside the transaction that wrote the stage output,
    and nothing in these signatures can make that true, so the mechanism is named
    here rather than left to be invented under deadline. The implementation is
    constructed with the same `AsyncSession` the repositories hold, and every method
    emits its statements on that session's already-open transaction and **never
    commits or rolls back**. The caller -- the P0-06 stage runner -- owns the
    `async with session.begin()` block and is the only thing that commits.

    Two alternatives were rejected. Passing a session parameter would put an
    SQLAlchemy type in the signature, which defeats the port (D-006) and the import
    guard in `test_ports.py` forbids. An ambient contextvar-scoped session would make
    the binding invisible, and the failure mode is the quiet one: the queue writes on
    a different connection than the repository, the status write commits, the job
    insert does not, and the guide stalls with no error anywhere -- the lost wakeup
    P0-06 AC5 exists to prevent.

    **Not yet on this port:** there is no visibility-timeout extension. A worker
    rasterizing a 40-page manual cannot heartbeat, so a job slower than the timeout
    is double-claimed. P0-05 AC5 sets the timeout above the slowest Phase 0 stage,
    which holds only while stages stay fast. An `extend(job)` method is purely
    additive and is deferred until a stage actually needs it, rather than guessed at
    now (D-008).
    """

    async def enqueue(self, guide_id: uuid.UUID, stage: GuideStatus) -> JobRecord:
        """Queue `stage` for `guide_id`, returning the pending job.

        Enqueueing a duplicate of an already-pending `(guide_id, stage)` is a no-op
        that returns the existing job, not an error (P0-05 AC4): two producers racing
        on the same transition is normal, and raising would make callers write
        read-before-write checks that the unique index already does correctly.
        """
        ...

    async def claim(self, worker_id: str) -> JobRecord | None:
        """Take exclusive ownership of at most one due job, or return `None`.

        `None` is the common case for a 1s-poll worker, so an empty queue is a value
        and not an exception. The claim must be invisible to other workers until it
        completes, fails, or its visibility timeout expires (P0-05 AC1/AC5).
        """
        ...

    async def complete(self, job: JobRecord) -> None:
        """Mark `job` done. Called in the transaction that wrote the stage output.

        D-007 and P0-06 AC5 both depend on that: a separate transaction opens a window
        where the stage output is committed and the job is still claimable.
        """
        ...

    async def fail(self, job: JobRecord, error: str) -> None:
        """Record a failed attempt and schedule a retry, or give up.

        `error` is a sanitised summary bound for `Guide.last_error`, not `repr(exc)`
        (D-014.3). **The sink caps at 2000 characters and this parameter does not**,
        so the port will accept a value its destination rejects; the caller truncates
        before calling. Constraining it here would need either a validator -- which
        this package forbids, AC4 -- or an annotated type alias duplicating a bound
        that D-014.3 already owns on `Guide.last_error`, where the field actually
        lives. Written down instead, because an unwritten mismatch is how P0-06 turns
        a stage failure into a validation failure that hides it.

        The implementation increments `attempts`, pushes `next_attempt_at` forward
        for backoff, and moves the job to `DEAD` past `max_attempts`.
        """
        ...
