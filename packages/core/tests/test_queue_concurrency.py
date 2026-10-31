"""The Postgres job queue against a real Postgres (P0-05, D-006).

Everything here needs Postgres specifically. `SELECT ... FOR UPDATE SKIP LOCKED` is the
whole mechanism under test, the duplicate-enqueue no-op rides on a *partial* unique index,
and `ON CONFLICT ... WHERE` is dialect syntax. None of it exists under SQLite, so a SQLite
run would answer a different question and answer it green (P0-04 AC5).

**Two things this file is careful about.**

*Concurrency is real, not simulated (AC2).* Four coroutines sharing one `AsyncSession`
share one connection, so their transactions serialise and `SKIP LOCKED` is never
exercised -- the test would pass against a claim query with no locking at all. Each
claimer below builds its own session from the shared engine, so each holds its own
asyncpg connection and its own transaction, and the contention is the database's.

*Time is injected, not slept (AC5).* `PostgresJobQueue` takes a `clock`, so the
visibility timeout is proven by moving a fake clock past it. A `sleep`-based version of
the same test would be slow, flaky, and would still not show that the reclaim predicate
reads `claimed_at` rather than, say, `created_at`.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from sqlalchemy import Row, select, text
from sqlalchemy.exc import InvalidRequestError
from sqlalchemy.ext.asyncio import AsyncConnection, AsyncEngine, AsyncSession

from stepkit_core.domain import Guide, GuideStatus
from stepkit_core.ports import JobRecord, JobState
from stepkit_core.store.models import JobRow
from stepkit_core.store.queue import (
    BACKOFF_BASE,
    MAX_ATTEMPTS,
    VISIBILITY_TIMEOUT,
    PostgresJobQueue,
    _backoff_for,
)
from stepkit_core.store.repositories import GuideRepository
from stepkit_core.store.session import create_session_factory, session_scope

pytestmark = pytest.mark.integration

DIGEST = "c" * 64
EPOCH = datetime(2026, 1, 1, 12, 0, 0, tzinfo=UTC)
WORKERS = 4
JOBS = 20
#: A retry a human waiting on a demo would still sit through. The bound the absent
#: `BACKOFF_CAP` would otherwise have enforced; see `test_the_retry_schedule_is_bounded...`.
LONGEST_TOLERABLE_RETRY_DELAY = timedelta(minutes=1)
#: Seconds a claim may wait while another worker holds an unrelated job. Generous: the
#: failure it catches is an unbounded block, not a slow one.
BLOCKED_CLAIM_TIMEOUT = 5.0


class FakeClock:
    """A clock the test moves by hand.

    Injected rather than monkeypatched onto `stepkit_core.clock`: the queue writes
    `claimed_at` and `next_attempt_at` from the same callable it compares them against,
    so one object controls both halves of every deadline and nothing in the test depends
    on wall-clock time passing.
    """

    def __init__(self, start: datetime = EPOCH) -> None:
        self.now = start

    def __call__(self) -> datetime:
        return self.now

    def advance(self, delta: timedelta) -> None:
        self.now += delta


def _guide(slug: str) -> Guide:
    return Guide(source_filename="manual.pdf", source_blob_key=DIGEST, public_slug=slug)


async def _create_guide(session: AsyncSession, slug: str = "guide001") -> Guide:
    guide = _guide(slug)
    async with session.begin():
        await GuideRepository(session).create(guide)
    return guide


async def _job_row(session: AsyncSession, job_id: uuid.UUID) -> Row[Any]:
    """Read the stored row with Core, not the ORM.

    `select(JobRow)` would go through the identity map, and a test holding an earlier
    snapshot of the same primary key keeps that instance alive -- so the second read
    returns the first read's values and an assertion about a change passes vacuously.
    That is B-009's hazard, live here precisely because these tests *do* hold the rows.
    """
    table = JobRow.__table__
    async with session.begin():
        result = await session.execute(select(table).where(table.c.id == job_id))
        return result.one()


async def _enqueue(
    session: AsyncSession,
    guide_id: uuid.UUID,
    stage: GuideStatus = GuideStatus.RASTERIZED,
    *,
    clock: Callable[[], datetime] | None = None,
) -> JobRecord:
    queue = PostgresJobQueue(session) if clock is None else PostgresJobQueue(session, clock=clock)
    async with session.begin():
        return await queue.enqueue(guide_id, stage)


async def _claim(
    session: AsyncSession, worker_id: str, *, clock: Callable[[], datetime] | None = None
) -> JobRecord | None:
    queue = PostgresJobQueue(session) if clock is None else PostgresJobQueue(session, clock=clock)
    async with session.begin():
        return await queue.claim(worker_id)


# --------------------------------------------------------------------------- AC4


async def test_enqueue_persists_a_pending_job_due_immediately(session: AsyncSession) -> None:
    """A fresh job is claimable now: `next_attempt_at` defaults to the clock's reading."""
    guide = await _create_guide(session)
    clock = FakeClock()

    job = await _enqueue(session, guide.id, clock=clock)

    assert job.state is JobState.PENDING
    assert job.attempts == 0
    assert job.claimed_by is None
    assert job.next_attempt_at == EPOCH
    row = await _job_row(session, job.id)
    assert row.guide_id == guide.id
    assert row.stage is GuideStatus.RASTERIZED


async def test_enqueueing_a_duplicate_pending_job_is_a_no_op(session: AsyncSession) -> None:
    """AC4. Two producers racing on one transition is normal; raising would make every
    caller write the read-before-write check the partial unique index already does."""
    guide = await _create_guide(session)

    first = await _enqueue(session, guide.id)
    second = await _enqueue(session, guide.id)

    assert second.id == first.id
    async with session.begin():
        rows = (await session.execute(select(JobRow.id).where(JobRow.guide_id == guide.id))).all()
    assert len(rows) == 1


async def test_enqueue_after_the_previous_job_finished_creates_a_new_job(
    session: AsyncSession,
) -> None:
    """The unique index is partial on purpose: a guide is legitimately rasterized,
    failed, and rasterized again. Unconditional uniqueness would forbid the second run."""
    guide = await _create_guide(session)
    first = await _enqueue(session, guide.id)
    claimed = await _claim(session, "worker-a")
    assert claimed is not None
    async with session.begin():
        await PostgresJobQueue(session).complete(claimed)

    second = await _enqueue(session, guide.id)

    assert second.id != first.id
    assert second.state is JobState.PENDING


async def test_enqueue_distinguishes_stages_of_the_same_guide(session: AsyncSession) -> None:
    """The idempotency key is `(guide_id, stage)` (D-007), not `guide_id`."""
    guide = await _create_guide(session)

    rasterize = await _enqueue(session, guide.id, GuideStatus.RASTERIZED)
    lay_out = await _enqueue(session, guide.id, GuideStatus.LAID_OUT)

    assert rasterize.id != lay_out.id


# --------------------------------------------------------------------------- AC1


async def test_a_claimed_job_is_invisible_to_the_next_claimer(session: AsyncSession) -> None:
    """AC1. One job, two claims: the second must see nothing, not the same job again."""
    guide = await _create_guide(session)
    await _enqueue(session, guide.id)

    first = await _claim(session, "worker-a")
    second = await _claim(session, "worker-b")

    assert first is not None
    assert first.state is JobState.CLAIMED
    assert first.claimed_by == "worker-a"
    assert second is None


async def test_claim_returns_none_when_nothing_is_due(session: AsyncSession) -> None:
    """An empty queue is a value, not an exception -- a 1s-poll worker hits this most polls."""
    guide = await _create_guide(session)
    clock = FakeClock()
    job = await _enqueue(session, guide.id, clock=clock)
    async with session.begin():
        await PostgresJobQueue(session, clock=clock).fail(job, "boom")

    assert await _claim(session, "worker-a", clock=clock) is None


async def test_claim_returns_a_retryable_job_once_its_backoff_has_elapsed(
    session: AsyncSession,
) -> None:
    """A failed job is retryable (`ports.JobState`), so the claim predicate must admit it."""
    guide = await _create_guide(session)
    clock = FakeClock()
    job = await _enqueue(session, guide.id, clock=clock)
    async with session.begin():
        await PostgresJobQueue(session, clock=clock).fail(job, "boom")

    clock.advance(BACKOFF_BASE)

    retried = await _claim(session, "worker-b", clock=clock)
    assert retried is not None
    assert retried.id == job.id
    assert retried.attempts == 1


# --------------------------------------------------------------------------- AC2


async def _drain(engine: AsyncEngine, worker_id: str, barrier: asyncio.Barrier) -> list[uuid.UUID]:
    """One worker, one connection, one transaction per claim. See the module docstring.

    Deliberately no retry after an empty claim. A retry loop would let a claim query with
    plain `FOR UPDATE` -- which blocks and then returns nothing once the lock is released
    and the row no longer matches -- eventually collect every job anyway, and the negative
    control that proves this test is real would stop failing.
    """
    claimed: list[uuid.UUID] = []
    factory = create_session_factory(engine)
    async with session_scope(factory) as session:
        queue = PostgresJobQueue(session)
        await barrier.wait()
        while True:
            async with session.begin():
                job = await queue.claim(worker_id)
            if job is None:
                return claimed
            claimed.append(job.id)


async def test_four_concurrent_claimers_split_twenty_jobs_with_no_duplicates(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """AC2, and the M1 integration proof.

    Each claimer runs on its own connection, so the four transactions are genuinely
    concurrent rather than serialised behind one session.

    Proven real by a negative control: deleting `.with_for_update(...)` from the claim
    query makes this fail with `34 claims, 20 distinct`. It does **not** fail if only
    `skip_locked` is dropped -- a bare `FOR UPDATE` is still correct here, just not live.
    That half is proven by the test below instead (B-007, B-010).
    """
    enqueued: set[uuid.UUID] = set()
    for index in range(JOBS):
        guide = await _create_guide(session, f"guide{index:03d}")
        job = await _enqueue(session, guide.id)
        enqueued.add(job.id)
    assert len(enqueued) == JOBS

    barrier = asyncio.Barrier(WORKERS)
    results = await asyncio.gather(
        *(_drain(engine, f"worker-{index}", barrier) for index in range(WORKERS))
    )

    claimed = [job_id for result in results for job_id in result]
    assert len(claimed) == len(set(claimed)), (
        f"a job was claimed twice: {len(claimed)} claims, {len(set(claimed))} distinct"
    )
    assert set(claimed) == enqueued, (
        f"{len(enqueued - set(claimed))} jobs were never claimed by any worker"
    )
    assert sorted(len(result) for result in results) != [0, 0, 0, JOBS], (
        "one worker took everything; the others never contended"
    )


async def test_a_claimer_is_not_blocked_by_another_workers_open_claim(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """What `SKIP LOCKED` buys over a bare `FOR UPDATE`, measured rather than assumed.

    The 20-job test above stays green with `skip_locked` dropped: a blocked claimer gets
    the lock once the other transaction commits, re-evaluates the row, finds it no longer
    pending and scans on. So that test proves the row lock, not the skip.

    What a bare `FOR UPDATE` actually loses is liveness, and it loses it exactly where this
    system lives. A worker holds its claim transaction open for the whole stage (D-015.5),
    so every other worker's poll would block on the oldest claimed job until that stage
    finished -- one slow rasterize would stall the entire pool. Here the holder keeps its
    transaction open and the poller must still get the other job promptly.
    """
    first = await _create_guide(session, "blocker1a")
    second = await _create_guide(session, "blocker1b")
    await _enqueue(session, first.id)
    await _enqueue(session, second.id)

    factory = create_session_factory(engine)
    # The holder's transaction stays open for the whole block: that is the point.
    async with (
        session_scope(factory) as holder,
        session_scope(factory) as poller,
        holder.begin(),
    ):
        held = await PostgresJobQueue(holder).claim("worker-slow")
        assert held is not None
        async with poller.begin():
            # Fails as a timeout, not a hang, if the claim query ever blocks.
            other = await asyncio.wait_for(
                PostgresJobQueue(poller).claim("worker-fast"), timeout=BLOCKED_CLAIM_TIMEOUT
            )

    assert other is not None, "the poller found nothing while one of two jobs was free"
    assert other.id != held.id


# --------------------------------------------------------------------------- AC3


async def test_fail_increments_attempts_and_backs_off_exponentially(
    session: AsyncSession,
) -> None:
    """AC3. The delay doubles per attempt; a flat retry would hammer a failing stage."""
    guide = await _create_guide(session)
    clock = FakeClock()
    job = await _enqueue(session, guide.id, clock=clock)

    async with session.begin():
        await PostgresJobQueue(session, clock=clock).fail(job, "first")
    after_one = await _job_row(session, job.id)
    assert after_one.attempts == 1
    assert after_one.state is JobState.FAILED
    assert after_one.next_attempt_at == EPOCH + BACKOFF_BASE
    assert after_one.claimed_by is None, "a retryable job is not claimed by anyone"

    clock.advance(BACKOFF_BASE)
    retried = await _claim(session, "worker-a", clock=clock)
    assert retried is not None
    async with session.begin():
        await PostgresJobQueue(session, clock=clock).fail(retried, "second")
    after_two = await _job_row(session, job.id)
    assert after_two.attempts == 2
    assert after_two.next_attempt_at == clock.now + BACKOFF_BASE * 2


def test_the_retry_schedule_is_bounded_without_a_cap() -> None:
    """Why `BACKOFF_CAP` is not in the implementation (B-009, B-010).

    A cap was written first and no probe could make it fire: `MAX_ATTEMPTS` sends a job to
    `DEAD` long before the doubling gets anywhere, so the capped branch was unreachable
    code claiming to defend against something. This asserts the bound that makes it
    unreachable instead, so raising `MAX_ATTEMPTS` far enough to need a cap fails here
    rather than quietly scheduling a retry nobody waits for.
    """
    longest = _backoff_for(MAX_ATTEMPTS - 1)

    assert longest <= LONGEST_TOLERABLE_RETRY_DELAY, (
        f"MAX_ATTEMPTS={MAX_ATTEMPTS} now schedules a last retry {longest} out; "
        f"reinstate a cap in store/queue.py"
    )


async def test_a_job_past_max_attempts_moves_to_dead_and_is_never_claimed_again(
    session: AsyncSession,
) -> None:
    """AC3. `DEAD` is terminal: an unprocessable guide must stop consuming workers."""
    guide = await _create_guide(session)
    clock = FakeClock()
    job = await _enqueue(session, guide.id, clock=clock)

    current: JobRecord | None = job
    for _ in range(MAX_ATTEMPTS):
        assert current is not None
        async with session.begin():
            await PostgresJobQueue(session, clock=clock).fail(current, "boom")
        clock.advance(timedelta(hours=1))
        current = await _claim(session, "worker-a", clock=clock)

    row = await _job_row(session, job.id)
    assert row.state is JobState.DEAD
    assert row.attempts == MAX_ATTEMPTS
    assert current is None, "a dead job was handed to a worker"


# --------------------------------------------------------------------------- AC5


async def test_a_claim_is_not_reclaimable_before_the_visibility_timeout(
    session: AsyncSession,
) -> None:
    """The negative half of AC5. Without it, "reclaimable after the timeout" is satisfied
    by a queue with no timeout at all, which reclaims at every poll."""
    guide = await _create_guide(session)
    clock = FakeClock()
    await _enqueue(session, guide.id, clock=clock)
    assert await _claim(session, "worker-a", clock=clock) is not None

    clock.advance(VISIBILITY_TIMEOUT - timedelta(seconds=1))

    assert await _claim(session, "worker-b", clock=clock) is None


async def test_a_job_claimed_by_a_dead_worker_is_reclaimed_after_the_visibility_timeout(
    session: AsyncSession,
) -> None:
    """AC5. The worker never calls `complete` or `fail` -- it died -- so only the elapsed
    visibility timeout can make the job claimable again."""
    guide = await _create_guide(session)
    clock = FakeClock()
    job = await _enqueue(session, guide.id, clock=clock)
    first = await _claim(session, "worker-a", clock=clock)
    assert first is not None

    clock.advance(VISIBILITY_TIMEOUT + timedelta(seconds=1))

    reclaimed = await _claim(session, "worker-b", clock=clock)
    assert reclaimed is not None, "the job stayed invisible after the visibility timeout"
    assert reclaimed.id == job.id
    assert reclaimed.claimed_by == "worker-b"
    assert reclaimed.claimed_at == clock.now


async def test_the_timeout_is_measured_from_the_claim_not_from_the_enqueue(
    session: AsyncSession,
) -> None:
    """B-007: derived from the claim in the docstring -- "a job *claimed* by a worker that
    dies becomes reclaimable after a visibility timeout". A predicate reading `created_at`
    would pass the test above and reclaim a job the instant it was claimed."""
    guide = await _create_guide(session)
    clock = FakeClock()
    await _enqueue(session, guide.id, clock=clock)

    clock.advance(VISIBILITY_TIMEOUT * 2)
    assert await _claim(session, "worker-a", clock=clock) is not None

    assert await _claim(session, "worker-b", clock=clock) is None


# --------------------------------------------------------------------------- fencing


async def test_a_stale_worker_cannot_complete_a_job_another_worker_reclaimed(
    session: AsyncSession,
) -> None:
    """The race D-015's "no visibility-timeout extension" note leaves open.

    Worker A overruns the timeout, B reclaims, then A finishes and calls `complete` with
    the record it claimed. An unfenced `UPDATE ... WHERE id = :id` would mark the job done
    while B is still running it, and B's later `fail` would then resurrect a done job.
    """
    guide = await _create_guide(session)
    clock = FakeClock()
    await _enqueue(session, guide.id, clock=clock)
    stale = await _claim(session, "worker-a", clock=clock)
    assert stale is not None
    clock.advance(VISIBILITY_TIMEOUT + timedelta(seconds=1))
    reclaimed = await _claim(session, "worker-b", clock=clock)
    assert reclaimed is not None

    async with session.begin():
        await PostgresJobQueue(session, clock=clock).complete(stale)

    row = await _job_row(session, stale.id)
    assert row.state is JobState.CLAIMED, "a stale worker completed a job it no longer owned"
    assert row.claimed_by == "worker-b"


async def test_a_stale_worker_cannot_fail_a_job_another_worker_reclaimed(
    session: AsyncSession,
) -> None:
    """The same fence on the other method: a late `fail` must not push a live claim back
    to the queue, which would run the stage a third time."""
    guide = await _create_guide(session)
    clock = FakeClock()
    await _enqueue(session, guide.id, clock=clock)
    stale = await _claim(session, "worker-a", clock=clock)
    assert stale is not None
    clock.advance(VISIBILITY_TIMEOUT + timedelta(seconds=1))
    assert await _claim(session, "worker-b", clock=clock) is not None

    async with session.begin():
        await PostgresJobQueue(session, clock=clock).fail(stale, "late failure")

    row = await _job_row(session, stale.id)
    assert row.state is JobState.CLAIMED, "a stale worker failed a job it no longer owned"
    assert row.attempts == 0


async def test_complete_marks_the_job_done_and_it_is_not_claimed_again(
    session: AsyncSession,
) -> None:
    guide = await _create_guide(session)
    clock = FakeClock()
    await _enqueue(session, guide.id, clock=clock)
    job = await _claim(session, "worker-a", clock=clock)
    assert job is not None

    async with session.begin():
        await PostgresJobQueue(session, clock=clock).complete(job)

    row = await _job_row(session, job.id)
    assert row.state is JobState.DONE
    clock.advance(VISIBILITY_TIMEOUT * 2)
    assert await _claim(session, "worker-b", clock=clock) is None


# --------------------------------------------------------------------------- D-015.5


async def test_a_queue_statement_outside_an_explicit_transaction_raises(
    session: AsyncSession,
) -> None:
    """D-015.5 / D-016.1, from the queue's side rather than the repositories'.

    The queue never commits, so a method emitting outside the runner's
    `async with session.begin()` would write into a transaction nobody commits and the
    guide would stall with no error anywhere. `autobegin=False` makes it raise instead.
    """
    with pytest.raises(InvalidRequestError, match=r"(?i)autobegin"):
        await PostgresJobQueue(session).claim("worker-a")


async def test_enqueue_rolls_back_with_the_callers_transaction(
    session: AsyncSession, engine: AsyncEngine
) -> None:
    """P0-06 AC5's precondition: the job insert and the status write share one fate.

    Checked on a separate connection, because asserting through the same session could be
    satisfied by the identity map rather than by what the database holds.
    """
    guide = _guide("rollback01")
    job_id: uuid.UUID | None = None
    with pytest.raises(RuntimeError, match="stage blew up"):
        async with session.begin():
            await GuideRepository(session).create(guide)
            job_id = (await PostgresJobQueue(session).enqueue(guide.id, GuideStatus.LAID_OUT)).id
            raise RuntimeError("stage blew up")

    assert job_id is not None

    async def _counts(connection: AsyncConnection) -> tuple[int, int]:
        guides = await connection.execute(
            text("SELECT count(*) FROM guides WHERE id = :id"), {"id": guide.id}
        )
        jobs = await connection.execute(
            text("SELECT count(*) FROM jobs WHERE id = :id"), {"id": job_id}
        )
        return guides.scalar_one(), jobs.scalar_one()

    async with engine.connect() as connection:
        assert await _counts(connection) == (0, 0)
