"""The Postgres job queue (D-006): `ports.JobQueue`, backed by `SELECT ... FOR UPDATE SKIP LOCKED`.

**This class never commits.** It is constructed with the same `AsyncSession` the
repositories hold and emits every statement onto that session's already-open transaction,
which is the whole of D-015.5: the job insert and the status write that wakes the next
stage share one fate. The P0-06 stage runner owns the single `async with session.begin()`.
`session.py` disables autobegin, so a method called outside that block raises on the
statement that made the mistake rather than writing into a transaction nobody commits.

**Why the claim is one statement.** `UPDATE ... WHERE id IN (SELECT ... FOR UPDATE SKIP
LOCKED LIMIT 1)` takes the row lock and marks the row claimed atomically. A read-then-write
pair would hand the same job to two workers in the window between them, and the row lock is
the *only* thing preventing that -- note deliberately that the outer `UPDATE` does not
re-state the state predicate, so removing `SKIP LOCKED` or `FOR UPDATE` makes the
concurrency test fail instead of being silently covered by a second guard
(`test_queue_concurrency.py`, and B-009's rule).

**What makes a job claimable.** Three cases, one predicate:

* `pending` and due -- the normal case.
* `failed` and due -- `JobState.FAILED` is retryable (`ports/queue.py`), so backoff is
  expressed as `next_attempt_at` and the state is left as the forensic record of why the
  job is waiting. A retry scheduled in `pending` would be indistinguishable from a fresh
  enqueue.
* `claimed` longer than `VISIBILITY_TIMEOUT` -- the worker died without calling
  `complete` or `fail`, so nothing but elapsed time can release the job (AC5). Measured
  from `claimed_at`, never from `created_at` or `next_attempt_at`: those are already in the
  past the moment the job is claimed, so a predicate reading either would reclaim instantly.

**Time comes from `clock`, never from the database.** `now()` on the server would differ
from the value a retried transaction already carried (D-016.4), and a visibility timeout
proven by `sleep` is slow, flaky and still does not show which column the predicate reads.
The default is `stepkit_core.clock.utc_now`; tests pass a clock they move by hand.

**Known gaps, written down rather than guessed at.**

* There is no heartbeat (`extend`, deferred in D-015.5), so a stage slower than
  `VISIBILITY_TIMEOUT` is double-claimed. The timeout below is set far above the slowest
  Phase 0 stage. `complete` and `fail` are fenced on `(claimed_by, claimed_at)` so the
  overrunning worker cannot finish a job somebody else now owns -- but it *can* have
  already written that stage's output, which is safe only because D-007 makes stage output
  idempotent.
* `claim` does not touch `attempts`; AC3 gives that to `fail`. A worker that dies *during*
  every attempt therefore has its job reclaimed forever without ever reaching `DEAD`. The
  alternative -- counting a reclaim as an attempt -- kills a merely slow job that was never
  failing, which is the more likely fault here. Recorded for P0-11, which owns worker
  lifecycle and can release a job on `SIGTERM` instead of letting it time out.
* `fail`'s `error` has nowhere to go: the `jobs` table has no error column, and the sink is
  `Guide.last_error` (D-014.3), which the P0-06 runner writes through `GuideRepository`.
  The parameter is part of the locked port signature and is accepted and ignored here.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any, Final, cast

from sqlalchemy import Row, Table, and_, or_, select, text, update
from sqlalchemy.dialects.postgresql import insert as pg_insert
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.clock import utc_now
from stepkit_core.domain import GuideStatus
from stepkit_core.ports import JobRecord, JobState
from stepkit_core.store.models import JobRow

__all__ = [
    "BACKOFF_BASE",
    "MAX_ATTEMPTS",
    "VISIBILITY_TIMEOUT",
    "PostgresJobQueue",
]

#: How long a claim stays exclusive without a heartbeat. Far above the slowest Phase 0
#: stage (rasterizing a 40-page PDF, seconds), because the cost of being too high is a
#: delayed retry after a worker crash and the cost of being too low is two workers running
#: the same stage at once. D-015.5 accepts that trade in exchange for having no heartbeat.
VISIBILITY_TIMEOUT: Final = timedelta(minutes=5)

#: Attempts before a job is given up on. `DEAD` is terminal: an unprocessable guide must
#: stop consuming workers rather than loop forever (`ports/queue.py`).
MAX_ATTEMPTS: Final = 3

#: First retry delay, doubling per attempt. A flat retry hammers a stage that is failing
#: because something downstream is down, which is the usual reason it is failing.
#:
#: **There is no cap, and that is a measurement rather than an omission** (B-009, B-010).
#: `MAX_ATTEMPTS` bounds the exponent, so the longest delay this queue can ever schedule is
#: `BACKOFF_BASE * 2 ** (MAX_ATTEMPTS - 2)` -- ten seconds. A cap was written first and no
#: probe could make it fire: every job that would have reached it is already `DEAD`.
#: `test_the_retry_schedule_is_bounded_without_a_cap` fails if `MAX_ATTEMPTS` is raised far
#: enough to need one back.
BACKOFF_BASE: Final = timedelta(seconds=5)

# `DeclarativeBase.__table__` is typed as the wider `FromClause`; for a mapped class with a
# `__tablename__` it is always a `Table` (same cast as `models.STAGE_OUTPUT_TABLES`).
_JOBS: Final[Table] = cast("Table", JobRow.__table__)

# Spelled exactly as `models.JobRow.__table_args__` spells the partial unique index.
# Postgres infers the arbiter index by matching this predicate against the index's own, and
# a bind parameter (`_JOBS.c.state == JobState.PENDING`) is not guaranteed to match a
# literal one. If this ever diverges from the index, Postgres cannot infer an arbiter and
# `test_enqueueing_a_duplicate_pending_job_is_a_no_op` fails on the ON CONFLICT itself.
_PENDING_INDEX_PREDICATE: Final = text("state = 'pending'")


def _backoff_for(attempts: int) -> timedelta:
    """Delay before attempt `attempts + 1`, doubling per attempt. Bounded by `MAX_ATTEMPTS`.

    `attempts` is at least 1 -- `fail` always passes `job.attempts + 1` and `JobRecord`
    bounds `attempts` at `ge=0` -- so the shift is never negative. Written as a shift
    rather than `2 ** n` because mypy types `int.__pow__` as `Any`, which would let a
    future edit return something that is not a `timedelta` at all.
    """
    return BACKOFF_BASE * (1 << (attempts - 1))


def _to_record(row: Row[Any]) -> JobRecord:
    """One returned row to the port's value object.

    Built by keyword from the row mapping rather than positionally: `JobRecord` forbids
    extra fields, so a column added to `jobs` without a field here fails loudly at the
    first claim instead of being silently dropped.
    """
    return JobRecord(**row._mapping)


class PostgresJobQueue:
    """`ports.JobQueue` over the `jobs` table. See the module docstring for the contract."""

    def __init__(self, session: AsyncSession, *, clock: Callable[[], datetime] = utc_now) -> None:
        self._session = session
        self._clock = clock

    async def enqueue(self, guide_id: uuid.UUID, stage: GuideStatus) -> JobRecord:
        """Queue `stage` for `guide_id`; a duplicate pending job is a no-op (AC4).

        `ON CONFLICT ... DO UPDATE SET id = jobs.id` rather than `DO NOTHING`: the port
        promises the *existing* job back, and `DO NOTHING` returns no row at all, which
        would force a second SELECT and an unreachable "conflicted but then vanished"
        branch. Setting the primary key to itself changes nothing and makes RETURNING
        produce the row that was already there.

        The arbiter is the partial index, so uniqueness applies only while the job is
        pending -- a guide is legitimately rasterized, failed, and rasterized again
        (`models.JobRow`). A job already retrying in `failed` is therefore *not* a conflict,
        and a second enqueue for that `(guide_id, stage)` inserts a second job. Harmless by
        D-007 -- the stage is idempotent, so the loser does the same work twice -- and the
        alternative, widening the index, would forbid the legitimate re-run above.
        """
        now = self._clock()
        record = JobRecord(guide_id=guide_id, stage=stage, created_at=now, next_attempt_at=now)
        statement = (
            pg_insert(_JOBS)
            .values(**record.model_dump())
            .on_conflict_do_update(
                index_elements=[_JOBS.c.guide_id, _JOBS.c.stage],
                index_where=_PENDING_INDEX_PREDICATE,
                set_={"id": _JOBS.c.id},
            )
            .returning(*_JOBS.c)
        )
        return _to_record((await self._session.execute(statement)).one())

    async def claim(self, worker_id: str) -> JobRecord | None:
        """Take exclusive ownership of at most one due job, or return `None` (AC1, AC2, AC5)."""
        now = self._clock()
        due = (
            select(_JOBS.c.id)
            .where(
                or_(
                    and_(
                        _JOBS.c.state.in_([JobState.PENDING, JobState.FAILED]),
                        _JOBS.c.next_attempt_at <= now,
                    ),
                    and_(
                        _JOBS.c.state == JobState.CLAIMED,
                        _JOBS.c.claimed_at <= now - VISIBILITY_TIMEOUT,
                    ),
                )
            )
            # Oldest deadline first, so a retry does not starve behind a flood of new work.
            # `id` only breaks ties, to keep the order total and the plan stable.
            .order_by(_JOBS.c.next_attempt_at, _JOBS.c.id)
            .limit(1)
            .with_for_update(skip_locked=True)
        )
        statement = (
            update(_JOBS)
            .where(_JOBS.c.id.in_(due.scalar_subquery()))
            .values(state=JobState.CLAIMED, claimed_by=worker_id, claimed_at=now)
            .returning(*_JOBS.c)
        )
        row = (await self._session.execute(statement)).one_or_none()
        return None if row is None else _to_record(row)

    async def complete(self, job: JobRecord) -> None:
        """Mark `job` done, in the transaction that wrote the stage output (D-007).

        Fenced: see `_owned_by`. A worker whose claim expired updates nothing here, which
        is deliberate silence -- the stage output it wrote is still correct by D-007, and
        the worker that now owns the job will redo and complete it.
        """
        await self._session.execute(update(_JOBS).where(_owned_by(job)).values(state=JobState.DONE))

    async def fail(self, job: JobRecord, error: str) -> None:
        """Record a failed attempt and schedule a retry, or give up (AC3).

        `error` is accepted and not stored: the `jobs` table has no column for it and its
        sink is `Guide.last_error`, which the P0-06 runner writes. See the module docstring.
        """
        del error
        now = self._clock()
        attempts = job.attempts + 1
        exhausted = attempts >= MAX_ATTEMPTS
        values: dict[str, Any] = {
            "state": JobState.DEAD if exhausted else JobState.FAILED,
            "attempts": attempts,
        }
        if exhausted:
            # `claimed_by`/`claimed_at` are left in place: a dead job is never claimed
            # again, and the last worker to hold it is the only forensic trace it carries.
            values["next_attempt_at"] = now
        else:
            values["next_attempt_at"] = now + _backoff_for(attempts)
            values["claimed_by"] = None
            values["claimed_at"] = None
        await self._session.execute(update(_JOBS).where(_owned_by(job)).values(**values))


def _owned_by(job: JobRecord) -> Any:
    """Match the row only while it still carries the claim `job` was handed.

    `(claimed_by, claimed_at)` is the fence. `claimed_by` alone is not enough: a restarted
    worker reuses its id, so it would pass its own stale fence. `claimed_at` is rewritten by
    every claim, which makes the pair a generation token. Without it, a worker that overran
    the visibility timeout could mark a job done while the worker that reclaimed it is still
    running, and that worker's later `fail` would then resurrect a job already reported done.
    """
    return and_(
        _JOBS.c.id == job.id,
        _JOBS.c.claimed_by == job.claimed_by,
        _JOBS.c.claimed_at == job.claimed_at,
    )
