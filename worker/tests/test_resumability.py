"""AC3 -- crash resumability -- and AC2's signal plumbing, both against real processes.

**This is PLAN.md's Phase 0 exit criterion**, so it is written to be hard to fake. A test
that runs the pipeline, restarts a worker and sees `DRAFTED` proves nothing: the second
worker may simply have run all five stages. What is asserted instead is the *persisted
record of who did what* --

* `jobs.claimed_by` on a `done` row names the process that completed that stage, and it
  cannot lie: `complete` is fenced on `(claimed_by, claimed_at)`, so the only process
  that can mark a job `done` is the one holding that exact claim (`store/queue.py`);
* one `stage.completed` line per stage across both workers' logs, so "no stage ran twice"
  is counted rather than inferred -- a reclaimed and re-run stage leaves `attempts` at 0
  and the job row unchanged, so the table alone cannot see it;
* the per-stage row counts, so "no data loss" is a number.

**Why the first worker stops with `--max-jobs 2` before it is killed.** The kill has to
land at a point the test knows, and the only alternatives are a race against the poll
loop or a test-only hook in production code. With the limit in place the worker will
never claim a third job, so the `kill()` below cannot interrupt a stage -- and that is
not assumed: the test asserts the third job is still `pending` with no `claimed_by` at
the moment the process is gone. That assertion is what makes everything the second worker
does attributable to the second worker.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import subprocess
import sys
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from stepkit_core.domain import GuideStatus
from stepkit_core.ports import JobState
from stepkit_worker.__main__ import DRAIN_SIGNALS, install_signal_handlers
from stepkit_worker.loop import Worker

pytestmark = pytest.mark.integration

SessionFactory = async_sessionmaker[AsyncSession]
Seeder = Callable[..., Awaitable[Any]]

#: How long a worker subprocess may take to do its share before the test gives up. The
#: whole five-stage pipeline over a three-page PDF is a second or two.
PROCESS_TIMEOUT_SECONDS = 180.0

#: Every stage a Phase 0 guide passes through, in order.
PIPELINE = (
    GuideStatus.RASTERIZED,
    GuideStatus.LAID_OUT,
    GuideStatus.SEGMENTED,
    GuideStatus.ENRICHED,
    GuideStatus.DRAFTED,
)

WINDOWS_SIGTERM_REASON = (
    "Windows has no external SIGTERM delivery: os.kill(pid, SIGTERM) is mapped to "
    "TerminateProcess, which ends the process with no handler run and no drain. The "
    "handler itself is exercised cross-platform by "
    "test_a_raised_sigterm_asks_the_running_loop_to_drain; this test covers the "
    "delivery half, which only POSIX has. P0-12 runs the worker on Linux, where "
    "`docker stop` sends a real SIGTERM into the same handler."
)


def _spawn(
    *,
    database_url: str,
    blob_root: Path,
    worker_id: str,
    log_path: Path,
    max_jobs: int | None,
) -> subprocess.Popen[bytes]:
    """Start a real `python -m stepkit_worker`, with its JSON log going to `log_path`.

    The environment is built from this process's, so the subprocess inherits the virtual
    environment it has to import from. `.env` is never read by anything here: every value
    below is set explicitly, and `BLOB_STORE_PATH` is absolute so D-024's repository-root
    anchoring has nothing to do.
    """
    environment = os.environ | {
        "DATABASE_URL": database_url,
        "BLOB_STORE_PATH": str(blob_root),
        "WORKER_ID": worker_id,
        "WORKER_POLL_INTERVAL_SECONDS": "0.05",
        "LOG_LEVEL": "INFO",
        "PYTHONUNBUFFERED": "1",
    }
    command = [sys.executable, "-m", "stepkit_worker"]
    if max_jobs is not None:
        command += ["--max-jobs", str(max_jobs)]
    with log_path.open("wb") as log:
        return subprocess.Popen(command, stdout=log, stderr=subprocess.STDOUT, env=environment)


def _completed_stages(log_path: Path) -> list[str]:
    """Every stage one worker process logged as completed, in the order it logged them.

    Reads the structured line AC4 requires, which is the only per-process record of a
    stage *execution* there is: `jobs` records the job's outcome, not how many times a
    worker ran it.
    """
    stages: list[str] = []
    for line in log_path.read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        payload = json.loads(line)
        if payload.get("event") == "stage.completed":
            stages.append(str(payload["stage"]))
    return stages


async def _wait_until(
    predicate: Callable[[], Awaitable[bool]], *, what: str, limit_s: float = 30.0
) -> None:
    """Poll `predicate` until it holds. Raises with `what` named, never silently passes.

    Polling, because the thing being waited on is another *process* writing to Postgres;
    there is no event in this one to wait on (which is what ASYNC110 would otherwise
    suggest).
    """
    deadline = asyncio.get_running_loop().time() + limit_s
    while asyncio.get_running_loop().time() < deadline:
        if await predicate():
            return
        await asyncio.sleep(0.05)
    raise AssertionError(f"timed out after {limit_s}s waiting for {what}")


def _reap(process: subprocess.Popen[bytes]) -> None:
    process.kill()
    process.wait(timeout=30)


# ------------------------------------------------------------------------- AC3


async def test_a_killed_worker_is_resumed_by_a_second_one_with_no_stage_run_twice(
    worker_database_url: str,
    blob_root: Path,
    tmp_path: Path,
    seed_guide: Seeder,
    db: Any,
) -> None:
    """AC3, the Phase 0 exit criterion, asserted on persisted records and not on timing.

    Fails if resumption is fake. If the second worker re-ran the pipeline from the start,
    `claimed_by` on the RASTERIZED job would read `worker-2` and `worker-1`'s log would
    show no completed stage; the split assertion below is red in both directions.

    Fails if `_handle_one_job` stops passing `job=job` to `StageRunner.run`: nothing
    completes a job, the second worker reclaims RASTERIZED after the visibility timeout,
    and the merged completion log carries RASTERIZED twice.
    """
    seeded = await seed_guide(3)
    first_log = tmp_path / "worker-1.jsonl"
    second_log = tmp_path / "worker-2.jsonl"

    first = _spawn(
        database_url=worker_database_url,
        blob_root=blob_root,
        worker_id="worker-1",
        log_path=first_log,
        max_jobs=2,
    )
    try:
        await _wait_until(
            lambda: _done_count(db, seeded.id, 2),
            what="worker-1 to complete two stages",
            limit_s=PROCESS_TIMEOUT_SECONDS,
        )
    finally:
        _reap(first)

    # ---- before: what the crash left behind -------------------------------
    before = await db.jobs(seeded.id)
    before_by_stage = {job.stage: job for job in before}
    assert [job.state for job in before if job.state is JobState.DONE] == [
        JobState.DONE,
        JobState.DONE,
    ]
    assert before_by_stage[GuideStatus.RASTERIZED].state is JobState.DONE
    assert before_by_stage[GuideStatus.LAID_OUT].state is JobState.DONE
    # The third job exists, is untouched, and was never claimed -- which is what makes
    # everything below attributable to the second process.
    segmented = before_by_stage[GuideStatus.SEGMENTED]
    assert (segmented.state, segmented.claimed_by, segmented.claimed_at) == (
        JobState.PENDING,
        None,
        None,
    )
    assert (await db.guide(seeded.id)).status is GuideStatus.LAID_OUT
    assert _completed_stages(first_log) == [
        GuideStatus.RASTERIZED.value,
        GuideStatus.LAID_OUT.value,
    ]

    # ---- restart ----------------------------------------------------------
    second = _spawn(
        database_url=worker_database_url,
        blob_root=blob_root,
        worker_id="worker-2",
        log_path=second_log,
        max_jobs=3,
    )
    try:
        second.wait(timeout=PROCESS_TIMEOUT_SECONDS)
    finally:
        _reap(second)
    assert second.returncode == 0

    # ---- after: the guide is drafted, and the work is split, not repeated --
    guide = await db.guide(seeded.id)
    assert guide.status is GuideStatus.DRAFTED
    assert guide.last_error is None

    after = await db.jobs(seeded.id)
    assert [job.stage for job in after] == list(PIPELINE)
    assert {job.state for job in after} == {JobState.DONE}
    assert [job.attempts for job in after] == [0] * len(PIPELINE)

    completed_by = {job.stage: job.claimed_by for job in after}
    assert completed_by == {
        GuideStatus.RASTERIZED: "worker-1",
        GuideStatus.LAID_OUT: "worker-1",
        GuideStatus.SEGMENTED: "worker-2",
        GuideStatus.ENRICHED: "worker-2",
        GuideStatus.DRAFTED: "worker-2",
    }

    # No stage ran twice, counted across both processes' logs.
    ran = _completed_stages(first_log) + _completed_stages(second_log)
    assert sorted(ran) == sorted(stage.value for stage in PIPELINE)

    # No data loss: a three-page manual still has three of everything.
    assert await db.stage_row_counts(seeded.id) == {
        "pages": 3,
        "regions": 3,
        "steps": 3,
        "parts": 0,
    }


async def _done_count(db: Any, guide_id: uuid.UUID, wanted: int) -> bool:
    jobs = await db.jobs(guide_id)
    return sum(1 for job in jobs if job.state is JobState.DONE) >= wanted


# ------------------------------------------------------------------------- AC2


async def test_a_raised_sigterm_asks_the_running_loop_to_drain(
    worker_session_factory: SessionFactory,
) -> None:
    """AC2's handler, exercised on every platform including this one.

    `signal.raise_signal` dispatches through the C runtime to the handler Python has
    installed, which is the same entry point an external `SIGTERM` uses on POSIX. What it
    does not cover is *delivery*, which Windows does not have; the subprocess test below
    owns that half and says so.

    Fails if `install_signal_handlers` stops registering a handler for a drain signal --
    the default `SIGTERM` disposition terminates the process, so this test would not fail
    so much as take the suite with it, which is itself unmistakable.
    """
    worker = Worker(worker_session_factory, {}, worker_id="signal-probe")
    previous = {sig: signal.getsignal(sig) for sig in DRAIN_SIGNALS}
    install_signal_handlers(worker, asyncio.get_running_loop())
    try:
        installed = [signal.getsignal(sig) for sig in DRAIN_SIGNALS]
        assert all(handler not in (signal.SIG_DFL, signal.SIG_IGN) for handler in installed)
        assert installed[0] is installed[1], "both drain signals route to the one handler"
        assert worker.stopping is False
        signal.raise_signal(signal.SIGTERM)
        # One turn of the loop, so the `call_soon_threadsafe` the handler scheduled runs.
        await asyncio.sleep(0)
        assert worker.stopping is True
    finally:
        for sig, handler in previous.items():
            signal.signal(sig, handler)


@pytest.mark.skipif(sys.platform == "win32", reason=WINDOWS_SIGTERM_REASON)
async def test_an_external_sigterm_drains_without_leaving_a_job_claimed(
    worker_database_url: str,
    blob_root: Path,
    tmp_path: Path,
    seed_guide: Seeder,
    db: Any,
) -> None:
    """AC2's delivery half, POSIX only. The probe is the job row, not the guide's status.

    A `SIGTERM` is sent while the pipeline is running, so it lands either inside a stage
    or inside a poll wait. The invariant has to hold for both: when the process is gone,
    **no job is in `claimed`**. A test that only checked the guide eventually reaching
    `DRAFTED` could not see a leaked claim, because the reclaim path hides it behind a
    five-minute timeout.

    Fails if the stop flag is read between the claim and the completion in
    `_handle_one_job`: the signal then abandons a live claim and a row is left `claimed`
    with `claimed_by` set.
    """
    seeded = await seed_guide(3)
    log_path = tmp_path / "drained.jsonl"
    process = _spawn(
        database_url=worker_database_url,
        blob_root=blob_root,
        worker_id="drained-worker",
        log_path=log_path,
        max_jobs=None,
    )
    try:
        await _wait_until(
            lambda: _done_count(db, seeded.id, 1),
            what="the worker to complete its first stage",
            limit_s=PROCESS_TIMEOUT_SECONDS,
        )
        os.kill(process.pid, signal.SIGTERM)
        process.wait(timeout=PROCESS_TIMEOUT_SECONDS)
    finally:
        _reap(process)

    assert process.returncode == 0, "a drained worker exits cleanly; it is not killed"

    jobs = await db.jobs(seeded.id)
    claimed = [job for job in jobs if job.state is JobState.CLAIMED]
    assert claimed == [], f"SIGTERM left a claim behind: {claimed}"
    assert any(job.state is JobState.DONE for job in jobs)
    for job in jobs:
        if job.state is JobState.DONE:
            assert job.claimed_by == "drained-worker"
            assert job.attempts == 0


def test_the_drain_signals_are_the_two_a_container_actually_sends() -> None:
    """`docker stop` sends SIGTERM; a developer sends SIGINT. Both must drain.

    Fails if `SIGINT` is dropped from `DRAIN_SIGNALS`: Ctrl-C would then raise
    `KeyboardInterrupt` out of the middle of a claimed job, which is the leak AC2
    forbids, arriving through the one signal a developer sends every day.
    """
    assert tuple(DRAIN_SIGNALS) == (signal.SIGTERM, signal.SIGINT)


def test_the_worker_module_is_runnable_as_a_process() -> None:
    """`python -m stepkit_worker --help` is the entry point P0-12's container will use.

    Fails if `__main__.py` acquires an import-time side effect that needs a database --
    the shape `stepkit_api.main` avoids by having no module-level `app`.
    """
    completed = subprocess.run(
        [sys.executable, "-m", "stepkit_worker", "--help"],
        capture_output=True,
        timeout=120,
        check=False,
    )
    assert completed.returncode == 0, completed.stderr.decode(errors="replace")
    assert b"--max-jobs" in completed.stdout
