"""The poll loop: claim one job, run its stage, repeat, and stop without dropping a claim.

**The stop flag is read in exactly one place, and it is not between the claim and the
completion.** `run` tests it at the top of each iteration; `_handle_one_job` never does.
That ordering *is* AC2: once a job is claimed, the only ways out of `_handle_one_job` are
`complete` (inside the stage's own transaction, D-017.6) and `fail`, so a drain can leave
a job `done` or `failed` but never `claimed`. A worker that checked the flag after
claiming would abandon a live claim, and nothing would notice for `VISIBILITY_TIMEOUT` --
five minutes of a guide sitting still with no error anywhere, which is the exact failure
shape this project treats as its worst.

**Why the drain finishes the job rather than releasing it.** `ports.JobQueue` has
`enqueue`, `claim`, `complete` and `fail` and no `release`; adding one is a change to a
locked port (D-015) and would be an escalation, not a decision. `fail` is the only
existing way to put a claimed job back, and it burns an attempt and schedules a five
second backoff for a job that did not fail -- three graceful restarts would move a
healthy job to `DEAD` (`MAX_ATTEMPTS` is 3). AC2 permits either, so the worker finishes
what it started. The bound on how long a drain takes is therefore the slowest stage, and
`INGEST_TIMEOUT_SECONDS` (120 s, D-021.1) bounds the slowest one this pipeline has.

**The claim commits before the stage runs, and it has to.** `StageRunner.run` opens its
own `async with session.begin()` (D-017), so the claim cannot already be inside one. The
seam between the two transactions is the window `complete`'s `(claimed_by, claimed_at)`
fence exists to cover: if this process dies in it, the job stays claimed and is reclaimed
after the visibility timeout, and D-017.1's self-loop in the transition table is what
makes the re-run legal.

**Every failure a job can produce is handled here, and the loop survives all of them
(AC5).** `StageRunner.run` already converts a stage exception into `StageFailed` after
marking the guide `FAILED` and failing the job; `IllegalTransition` and
`GuideNotFoundError` leave the guide alone and fail the job (D-017.5). The bare
`except Exception` below catches the rest -- a dropped connection, a `LookupError` for an
unregistered stage -- because a worker whose loop dies on an infrastructure blip is a
pipeline that silently stops, and that is strictly worse than a job left to its
visibility timeout.
"""

from __future__ import annotations

import asyncio
import logging
from collections.abc import Mapping
from time import perf_counter
from typing import Any, Final

from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from stepkit_core.domain import GuideStatus
from stepkit_core.pipeline.runner import StageFailed, StageFn, StageRunner
from stepkit_core.pipeline.transitions import IllegalTransition
from stepkit_core.ports import JobRecord
from stepkit_core.store.queue import PostgresJobQueue
from stepkit_core.store.repositories import GuideNotFoundError
from stepkit_core.store.session import session_scope

__all__ = ["Worker"]

logger = logging.getLogger(__name__)

#: Seconds an iteration waits before polling an empty queue again (D-006, AC1). The
#: default lives in `settings.py` so it can be pinned against `.env.example`; this is the
#: fallback for a `Worker` built without one.
POLL_INTERVAL_SECONDS: Final = 1.0


def _job_fields(job: JobRecord, started: float | None = None) -> dict[str, Any]:
    """The four AC4 correlation keys for one job, as a `logging` `extra`."""
    return {
        "guide_id": str(job.guide_id),
        "stage": job.stage.value,
        "job_id": str(job.id),
        "duration_ms": None if started is None else round((perf_counter() - started) * 1000, 3),
    }


class Worker:
    """Polls the queue and runs one stage per claimed job until it is told to stop.

    Constructed with its session factory and its stage map rather than building them, for
    `StageRunner`'s reason (D-008): the composition root is `stages.build_stages` and
    `__main__`, so a test builds this with the stages it wants to observe and nothing is
    discovered at import time.
    """

    def __init__(
        self,
        session_factory: async_sessionmaker[AsyncSession],
        stages: Mapping[GuideStatus, StageFn],
        *,
        worker_id: str,
        poll_interval_seconds: float = POLL_INTERVAL_SECONDS,
    ) -> None:
        self._session_factory = session_factory
        self._stages = stages
        self._worker_id = worker_id
        self._poll_interval_seconds = poll_interval_seconds
        self._stop = asyncio.Event()
        #: Jobs this process has taken to a terminal outcome, successful or not. Public
        #: because it is what `max_jobs` counts and what a test reads to know the loop
        #: survived a failure rather than merely not having crashed yet.
        self.jobs_completed = 0

    @property
    def worker_id(self) -> str:
        return self._worker_id

    @property
    def stopping(self) -> bool:
        return self._stop.is_set()

    def request_stop(self) -> None:
        """Ask the loop to finish its current job and exit. Safe to call more than once.

        Called from the signal handler installed in `__main__`, by way of
        `loop.call_soon_threadsafe`, so this never runs re-entrantly inside the event
        loop's own machinery.
        """
        self._stop.set()

    async def run(self, *, max_jobs: int | None = None) -> int:
        """Poll until stopped, returning the number of jobs taken to an outcome.

        `max_jobs` bounds the process's lifetime in jobs rather than in time. It is a
        deployment feature first -- the same recycle-after-N-units knob gunicorn spells
        `max_requests`, bounding the blast radius of a slow leak in a long-lived process
        -- and it is what makes the resumability test's crash point *deterministic*
        rather than a race against a poll interval.
        """
        while not self._stop.is_set():
            handled = await self._run_one_job()
            if handled:
                self.jobs_completed += 1
                if max_jobs is not None and self.jobs_completed >= max_jobs:
                    break
                # Straight back to the queue: a pipeline hands the next stage to itself,
                # and waiting a poll interval between stages would add five seconds to
                # every guide for nothing.
                continue
            await self._wait_to_poll_again()
        return self.jobs_completed

    async def _wait_to_poll_again(self) -> None:
        """Sleep the poll interval, cut short by a stop request (AC1, AC2).

        Waiting on the stop event rather than sleeping blind is what makes a `SIGTERM` to
        an idle worker exit now instead of up to a poll interval later -- which matters
        because P0-12's `docker stop` gives the process ten seconds before `SIGKILL`.
        """
        try:
            await asyncio.wait_for(self._stop.wait(), timeout=self._poll_interval_seconds)
        except TimeoutError:
            return

    async def _run_one_job(self) -> bool:
        """Claim and run at most one job. `True` if one was claimed, whatever its outcome.

        The whole body is guarded, because the only thing worse than a job that fails is
        a worker that stops claiming (AC5).
        """
        try:
            async with session_scope(self._session_factory) as session:
                job = await self._claim(session)
                if job is None:
                    return False
                await self._handle_one_job(session, job)
                return True
        except Exception:
            # Nothing here is attributable to a guide: a claim that could not commit has
            # no job to name. Logged with the four keys null, which is the shape AC4
            # promises for a line with no job context.
            logger.exception("worker iteration failed", extra={"event": "worker.iteration_failed"})
            return False

    async def _claim(self, session: AsyncSession) -> JobRecord | None:
        """Take one job, in a transaction of its own. See the module docstring."""
        async with session.begin():
            job = await PostgresJobQueue(session).claim(self._worker_id)
        if job is not None:
            logger.info(
                "claimed %s for guide %s",
                job.stage.value,
                job.guide_id,
                extra={"event": "job.claimed", **_job_fields(job)},
            )
        return job

    async def _handle_one_job(self, session: AsyncSession, job: JobRecord) -> None:
        """Run the claimed job's stage to a terminal outcome. Never leaves it claimed.

        Reads no stop flag, by design -- see the module docstring.
        """
        started = perf_counter()
        runner = StageRunner(session, self._stages)
        try:
            await runner.run(job.guide_id, job.stage, job=job)
        except StageFailed as exc:
            # The runner has already marked the guide FAILED and failed the job; the
            # summary it persisted is the publishable part, so this line adds the
            # correlation keys and nothing the column does not already carry.
            logger.warning(
                "stage %s failed for guide %s: %s",
                job.stage.value,
                job.guide_id,
                exc.summary,
                extra={"event": "stage.failed", **_job_fields(job, started)},
            )
        except (IllegalTransition, GuideNotFoundError):
            # D-017.5: the guide is not at fault and is left alone; the job is, and the
            # runner has failed it so it backs off to DEAD instead of being reclaimed
            # every five minutes for ever.
            logger.warning(
                "job %s is stale and was failed, not retried",
                job.id,
                extra={"event": "job.stale", **_job_fields(job, started)},
            )
        else:
            logger.info(
                "completed %s for guide %s",
                job.stage.value,
                job.guide_id,
                extra={"event": "stage.completed", **_job_fields(job, started)},
            )

    def __repr__(self) -> str:
        return f"Worker(worker_id={self._worker_id!r}, jobs_completed={self.jobs_completed})"
