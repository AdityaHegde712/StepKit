"""P0-11 AC1, AC2, AC4, AC5, and the layering decision the composition root rests on.

AC3 -- crash resumability -- is in `test_resumability.py`, because it needs two worker
*processes* and nothing here does.

**Every `Worker.run` call in this file is wrapped in `asyncio.wait_for`.** A defect in
the drain or in the failure handling does not make this loop return a wrong answer; it
makes it never return at all. Without the timeout a reverted mechanism would hang the
suite instead of turning a test red, and a hang is not a red test.
"""

from __future__ import annotations

import asyncio
import io
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Mapping
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from stepkit_core.domain import Guide, GuideStatus
from stepkit_core.pipeline.runner import StageFn
from stepkit_core.pipeline.stages import STAGE_TARGETS
from stepkit_core.ports import BlobStore, JobState
from stepkit_core.store.repositories import StageOutput, StageOutputRepository
from stepkit_worker import logs
from stepkit_worker.loop import Worker
from stepkit_worker.settings import POLL_INTERVAL_SECONDS_DEFAULT
from stepkit_worker.stages import build_stages

pytestmark = pytest.mark.integration

#: Every `run()` in this file is bounded by this. Generous enough that a real
#: rasterization is never the reason it fires.
RUN_TIMEOUT_SECONDS = 60.0

#: AC4's four keys, spelled out rather than imported from `logs`. Checking
#: `logs.CORRELATION_KEYS` against the lines `logs.CORRELATION_KEYS` produced is
#: circular: dropping a key shrinks both sides of the comparison at once, which is how
#: this suite stayed green through a plant that removed `duration_ms`.
AC4_KEYS = ("guide_id", "stage", "job_id", "duration_ms")

SessionFactory = async_sessionmaker[AsyncSession]
Seeder = Callable[..., Awaitable[Any]]


def _worker(
    factory: SessionFactory,
    stages: Mapping[GuideStatus, StageFn],
    *,
    worker_id: str = "worker-under-test",
    poll_interval_seconds: float = 0.02,
) -> Worker:
    return Worker(factory, stages, worker_id=worker_id, poll_interval_seconds=poll_interval_seconds)


async def _run(worker: Worker, *, max_jobs: int | None = None) -> int:
    return await asyncio.wait_for(worker.run(max_jobs=max_jobs), timeout=RUN_TIMEOUT_SECONDS)


# --------------------------------------------------------------- composition root


def test_the_stage_map_covers_every_stage_a_job_may_target(blobs: BlobStore) -> None:
    """The worker must implement every status `STAGE_SUCCESSOR` lets a job name.

    A stage missing here is not a type error and not an import error: it is a
    `LookupError` at run time, five minutes into a pipeline, leaving the guide one hop
    short of DRAFTED with the job reclaimed for ever. Phase 0 ships no enricher, so
    ENRICHED is the one that would be forgotten, and it is the one this catches.

    Fails if any entry is dropped from `build_stages` -- including
    `GuideStatus.ENRICHED: no_enrichment_stage()`.
    """
    assert set(build_stages(blobs)) == set(STAGE_TARGETS)


def test_no_module_in_the_core_package_imports_the_worker() -> None:
    """The composition root points inward, and nothing points back out at it (D-027).

    `adapters/` already imports `pipeline/`, so a stage map under `pipeline/` would close
    `pipeline -> adapters -> pipeline` into a cycle. Putting it in the worker is only a
    fix while the arrow stays one-way, and an `import stepkit_worker` anywhere under
    `stepkit_core` is what would quietly reverse it.

    Static, for the reason `test_environment.py` gives: an import-based check is a no-op
    once the module is cached in `sys.modules`.

    Fails if any file under `packages/core/stepkit_core/` names `stepkit_worker`.
    """
    core_root = Path(__file__).resolve().parents[2] / "packages" / "core" / "stepkit_core"
    offenders = [
        str(path.relative_to(core_root))
        for path in sorted(core_root.rglob("*.py"))
        if "stepkit_worker" in path.read_text(encoding="utf-8")
    ]
    assert offenders == [], f"stepkit_core must not reference the worker: {offenders}"


# ------------------------------------------------------------------------- AC1


async def test_the_worker_claims_a_job_runs_its_stage_and_enqueues_the_next(
    worker_session_factory: SessionFactory, blobs: BlobStore, seed_guide: Seeder, db: Any
) -> None:
    """AC1, end to end against the real adapters: claim, run, complete, enqueue.

    Fails if `_handle_one_job` stops passing `job=job` to `StageRunner.run`: the stage
    output and the status still commit, but nothing completes the job, so the RASTERIZED
    row stays `claimed` instead of `done` and this asserts `done`.
    """
    seeded = await seed_guide(2)
    worker = _worker(worker_session_factory, build_stages(blobs))

    completed = await _run(worker, max_jobs=1)

    assert completed == 1
    guide = await db.guide(seeded.id)
    assert guide.status is GuideStatus.RASTERIZED
    assert (await db.stage_row_counts(seeded.id))["pages"] == 2

    jobs = await db.jobs(seeded.id)
    assert [(job.stage, job.state) for job in jobs] == [
        (GuideStatus.RASTERIZED, JobState.DONE),
        (GuideStatus.LAID_OUT, JobState.PENDING),
    ]
    assert jobs[0].claimed_by == worker.worker_id
    assert jobs[0].attempts == 0


async def test_an_empty_queue_is_polled_again_after_the_configured_interval(
    worker_session_factory: SessionFactory,
    blobs: BlobStore,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """AC1's "polls at 1s intervals", asserted on the interval the loop actually waits.

    The real `asyncio.wait_for` is kept and wrapped, so this records the timeout the
    worker asked for rather than replacing the waiting with a counter.

    Fails if `_wait_to_poll_again` stops passing `self._poll_interval_seconds` -- a
    hard-coded `1.0` records 1.0 and a busy spin records 0, and neither equals 0.02.
    """
    recorded: list[float | None] = []
    real_wait_for = asyncio.wait_for

    # The parameter is named `timeout` because that is what `asyncio.wait_for`'s own
    # signature calls it, and `_wait_to_poll_again` passes it by keyword. A stand-in
    # that renamed it would reject the production call it exists to observe.
    async def recording_wait_for(
        awaitable: Any,
        timeout: float | None = None,  # noqa: ASYNC109 -- this *is* `asyncio.wait_for`
    ) -> Any:
        # Only the loop's own wait. The driver underneath uses `wait_for` for its own
        # deadlines, and recording those would make this assert on asyncpg's timeouts.
        if "Event.wait" in getattr(awaitable, "__qualname__", ""):
            recorded.append(timeout)
        return await real_wait_for(awaitable, timeout)

    monkeypatch.setattr(asyncio, "wait_for", recording_wait_for)

    worker = _worker(worker_session_factory, build_stages(blobs), poll_interval_seconds=0.02)

    async def stop_after_several_polls() -> None:
        # Long enough for ten polls at this interval. The assertion is on the *values*
        # the loop asked to wait for, not on how many it managed, so a slow machine
        # makes this list shorter and never makes it wrong.
        await asyncio.sleep(0.25)
        worker.request_stop()

    await real_wait_for(
        asyncio.gather(worker.run(), stop_after_several_polls()), timeout=RUN_TIMEOUT_SECONDS
    )

    assert len(recorded) >= 3, recorded
    assert set(recorded) == {0.02}, recorded


def test_the_poll_interval_default_is_the_value_the_committed_template_documents() -> None:
    """D-006 chose a 1s poll; `.env.example` says so; the code must agree with both.

    A default disagreeing with the template means the template describes a worker that
    does not exist -- the same pin `stepkit_api.settings` carries for `MAX_UPLOAD_BYTES`.

    Fails if either `POLL_INTERVAL_SECONDS_DEFAULT` or the template's
    `WORKER_POLL_INTERVAL_SECONDS` moves without the other.
    """
    template = (Path(__file__).resolve().parents[2] / ".env.example").read_text(encoding="utf-8")
    documented = [
        line.split("=", 1)[1].strip()
        for line in template.splitlines()
        if line.startswith("WORKER_POLL_INTERVAL_SECONDS=")
    ]
    assert documented == ["1"]
    assert POLL_INTERVAL_SECONDS_DEFAULT == float(documented[0]) == 1.0


# ------------------------------------------------------------------------- AC2


async def test_a_stop_requested_while_a_stage_is_running_still_completes_that_job(
    worker_session_factory: SessionFactory, blobs: BlobStore, seed_guide: Seeder, db: Any
) -> None:
    """AC2's drain, at the one moment that can leak a claim: mid-stage.

    The stop is requested from *inside* the stage, so the flag is already set while the
    job is claimed and its transaction is open. The probe is the job row afterwards --
    `state`, `claimed_by`, `attempts` -- because a test that only checked the guide's
    status could not see a leaked claim: the reclaim path hides it five minutes later.

    Fails if the stop flag is read anywhere between the claim and the completion. Moving
    the `self._stop.is_set()` check from the top of `run` into `_run_one_job` after
    `_claim` leaves this row `claimed`, with `claimed_by` set and `attempts` 0, which is
    exactly the shape nothing else in the suite would notice.
    """
    seeded = await seed_guide(1)
    real = build_stages(blobs)
    running: list[Worker] = []

    async def stop_then_rasterize(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        running[0].request_stop()
        return await real[GuideStatus.RASTERIZED](guide, outputs)

    worker = _worker(worker_session_factory, {**real, GuideStatus.RASTERIZED: stop_then_rasterize})
    running.append(worker)

    completed = await _run(worker)

    assert completed == 1
    jobs = await db.jobs(seeded.id)
    rasterized = next(job for job in jobs if job.stage is GuideStatus.RASTERIZED)
    assert rasterized.state is JobState.DONE
    assert rasterized.claimed_by == worker.worker_id
    assert rasterized.attempts == 0
    assert (await db.guide(seeded.id)).status is GuideStatus.RASTERIZED
    # And it stopped: the successor it queued on the way out was not also claimed.
    laid_out = next(job for job in jobs if job.stage is GuideStatus.LAID_OUT)
    assert (laid_out.state, laid_out.claimed_by) == (JobState.PENDING, None)


async def test_a_stop_requested_while_idle_claims_nothing_at_all(
    worker_session_factory: SessionFactory, blobs: BlobStore, seed_guide: Seeder, db: Any
) -> None:
    """AC2 from the other side: a drained worker leaves the queue exactly as it found it.

    Fails if `run` stops testing the flag before claiming -- a loop that claims first and
    checks after would take this job and abandon it, and the row would be `claimed`.
    """
    seeded = await seed_guide(1)
    worker = _worker(worker_session_factory, build_stages(blobs))
    worker.request_stop()

    completed = await _run(worker)

    assert completed == 0
    jobs = await db.jobs(seeded.id)
    assert [(job.state, job.claimed_by, job.claimed_at) for job in jobs] == [
        (JobState.PENDING, None, None)
    ]


async def test_no_job_is_left_claimed_after_a_drain_whatever_the_stage_did(
    worker_session_factory: SessionFactory, blobs: BlobStore, seed_guide: Seeder, db: Any
) -> None:
    """AC2's invariant, stated once: a drained worker holds nothing.

    Stated separately from the two cases above because it is the property, and the two
    above are the two moments it could be violated. A stage that *raises* and then drains
    is the third: the job must be `failed`, which is released, not `claimed`.

    Fails if `_handle_one_job` is allowed to return while a job is still claimed -- by a
    stop check after the claim, or by `except StageFailed` being widened to swallow a
    failure the runner never recorded.
    """
    seeded = await seed_guide(1)
    running: list[Worker] = []

    async def explode_then_stop(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        del guide, outputs
        running[0].request_stop()
        raise RuntimeError("the stage blew up on the way out")

    worker = _worker(
        worker_session_factory, {**build_stages(blobs), GuideStatus.RASTERIZED: explode_then_stop}
    )
    running.append(worker)

    await _run(worker)

    jobs = await db.jobs(seeded.id)
    assert [job.state for job in jobs] == [JobState.FAILED]
    assert jobs[0].claimed_by is None
    assert jobs[0].attempts == 1
    assert (await db.guide(seeded.id)).status is GuideStatus.FAILED


# ------------------------------------------------------------------------- AC4


async def test_every_line_the_worker_logs_is_json_carrying_the_four_keys(
    worker_session_factory: SessionFactory, blobs: BlobStore, seed_guide: Seeder
) -> None:
    """AC4, asserted on lines that were actually written.

    Three halves now, and the third was added because the first two could not see
    `CORRELATION_KEYS` at all.

    The first checks that no line fails to parse or to carry the four keys -- which is
    vacuously true of a worker that logs nothing. The second asserts a `stage.completed`
    line *exists*, with a non-null guide id, stage, job id and a measured `duration_ms`.
    A probe that only said "no bad line appeared" would have been green through the whole
    of B-016's outage.

    **The third is the one the plant found.** `_job_fields` puts all four keys on the
    record itself and `JsonFormatter` copies any `extra` straight through, so a line that
    *has* a job is shaped correctly whether or not `CORRELATION_KEYS` lists the key. The
    only line that can see the constant do its job is one with **no** job context, where
    the formatter's `getattr(record, key, None)` is the sole reason the key appears at
    all -- and that is exactly what AC4's "every log line" means. The expected keys are
    also spelled out here rather than read from `logs`: asserting the constant against
    the lines the constant produced shrinks both sides of the comparison at once.

    Fails if `configure_logging` stops installing `JsonFormatter` (every line then fails
    `json.loads`), if a key is dropped from `CORRELATION_KEYS` (the contextless line
    loses it, and the pin below disagrees), or if the completion line stops passing
    `extra=_job_fields(job, started)` (`duration_ms` goes null).
    """
    stream = io.StringIO()
    handler = logs.configure_logging("INFO", stream=stream)
    try:
        seeded = await seed_guide(1)
        worker = _worker(worker_session_factory, build_stages(blobs))
        await _run(worker, max_jobs=1)
        # A line with no job context, of the shape `__main__` writes at startup and
        # `_run_one_job` writes when a claim itself fails. See the docstring.
        logging.getLogger("stepkit_worker.loop").info(
            "a line with no job behind it", extra={"event": "worker.contextless_probe"}
        )
        handler.flush()
    finally:
        logging.getLogger().removeHandler(handler)

    lines = [line for line in stream.getvalue().splitlines() if line.strip()]
    assert lines, "the worker wrote no log lines at all"
    payloads = [json.loads(line) for line in lines]
    for payload in payloads:
        assert set(AC4_KEYS) <= payload.keys(), payload
    assert tuple(logs.CORRELATION_KEYS) == AC4_KEYS

    contextless = [
        payload for payload in payloads if payload["event"] == "worker.contextless_probe"
    ]
    assert len(contextless) == 1, [payload["event"] for payload in payloads]
    assert [contextless[0].get(key, "MISSING") for key in AC4_KEYS] == [None] * len(AC4_KEYS)

    completed = [payload for payload in payloads if payload["event"] == "stage.completed"]
    assert len(completed) == 1, [payload["event"] for payload in payloads]
    assert completed[0]["guide_id"] == str(seeded.id)
    assert completed[0]["stage"] == GuideStatus.RASTERIZED.value
    assert uuid.UUID(completed[0]["job_id"])
    assert isinstance(completed[0]["duration_ms"], float)
    assert completed[0]["duration_ms"] > 0


def test_configure_logging_re_enables_loggers_an_earlier_config_disabled() -> None:
    """B-016's switch, which made two logging probes green by absence.

    `logging.config.fileConfig` defaults to `disable_existing_loggers=True`, and one
    in-process `alembic upgrade` therefore silenced every already-imported project logger
    for the rest of the run. AC4 is an assertion about lines that are written, so the one
    global flag that can make it vacuously true is reset where a probe can see it.

    Fails if the re-enabling loop is removed from `configure_logging`.
    """
    victim = logging.getLogger("stepkit_worker.loop")
    victim.disabled = True
    stream = io.StringIO()
    handler = logs.configure_logging("INFO", stream=stream)
    try:
        assert victim.disabled is False
        victim.info("audible", extra={"event": "probe"})
        handler.flush()
    finally:
        logging.getLogger().removeHandler(handler)
        victim.disabled = False

    assert json.loads(stream.getvalue().strip())["message"] == "audible"


# ------------------------------------------------------------------------- AC5


async def test_a_stage_that_raises_fails_its_job_and_the_loop_claims_the_next_one(
    worker_session_factory: SessionFactory, blobs: BlobStore, seed_guide: Seeder, db: Any
) -> None:
    """AC5: the job dies, the worker does not, and the proof is what it does next.

    "It did not crash" is observable only through a subsequent claim, so this seeds two
    guides and asserts the second one was taken to a terminal outcome *after* the first
    one blew up.

    Fails if `except StageFailed` is removed from `_handle_one_job`: the exception then
    escapes into `_run_one_job`'s outer guard, which returns `False`, so
    `jobs_completed` never reaches 2 and `asyncio.wait_for` fires instead of this
    assertion -- a red test either way, and never a hang.
    """
    first = await seed_guide(1)
    second = await seed_guide(1)

    async def explode(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
        del guide, outputs
        raise RuntimeError("deliberate stage failure")

    worker = _worker(
        worker_session_factory, {**build_stages(blobs), GuideStatus.RASTERIZED: explode}
    )

    completed = await _run(worker, max_jobs=2)

    assert completed == 2
    for seeded in (first, second):
        guide = await db.guide(seeded.id)
        assert guide.status is GuideStatus.FAILED
        assert guide.last_error is not None
        jobs = await db.jobs(seeded.id)
        assert [(job.state, job.attempts) for job in jobs] == [(JobState.FAILED, 1)]


async def test_an_exception_outside_the_stage_does_not_stop_the_loop(
    worker_session_factory: SessionFactory, blobs: BlobStore, seed_guide: Seeder, db: Any
) -> None:
    """AC5 for the failures `StageRunner` does not convert into `StageFailed`.

    A job naming a stage this worker has no implementation for raises `LookupError` out
    of `StageRunner.run` before any transaction opens -- the shape a half-deployed worker
    produces. The runner cannot fail the job, because it never got far enough to know
    one was supplied, so the only thing standing between that and a stopped pipeline is
    the outer guard in `_run_one_job`.

    **The stranded job and the healthy job must name different stages.** `seed_guide`
    enqueues `FIRST_STAGE` for every guide it makes, so a map with RASTERIZED removed
    strands *every* guide and there is no healthy path left to observe. LAID_OUT is
    removed instead: the first guide is driven through RASTERIZED normally and then
    strands on the LAID_OUT job the runner enqueued for it, and the second guide is
    seeded only *after* that strand is visible in the table -- so the claim that
    completes it is unambiguously one the worker made after the `LookupError`.

    An illegal transition is not a substitute for the missing implementation.
    `IllegalTransition` is caught by its own branch in `_handle_one_job` (D-017.5) and
    never reaches the outer guard this test is about.

    Fails if `except Exception` is removed from `_run_one_job`: the `LookupError` escapes
    `run`, `gather` re-raises it here before the second guide is ever seeded, and the
    test is red at that line rather than at an assertion.
    """
    stranded = await seed_guide(1)
    stages: dict[GuideStatus, StageFn] = {
        stage: implementation
        for stage, implementation in build_stages(blobs).items()
        if stage is not GuideStatus.LAID_OUT
    }
    worker = _worker(worker_session_factory, stages)
    healthy: list[Any] = []

    async def _wait_for_job(guide_id: uuid.UUID, stage: GuideStatus, state: JobState) -> None:
        # Polling, not an `asyncio.Event`: what is being waited on is the worker writing
        # to Postgres, and there is no event in this test to wait on (ASYNC110's
        # suggestion does not apply to another coroutine's database writes).
        while True:
            found = next((job for job in await db.jobs(guide_id) if job.stage is stage), None)
            if found is not None and found.state is state:
                return
            await asyncio.sleep(0.02)

    async def seed_a_healthy_guide_once_the_first_one_is_stranded() -> None:
        await _wait_for_job(stranded.id, GuideStatus.LAID_OUT, JobState.CLAIMED)
        healthy.append(await seed_guide(1))
        await _wait_for_job(healthy[0].id, GuideStatus.RASTERIZED, JobState.DONE)
        worker.request_stop()

    control = asyncio.ensure_future(seed_a_healthy_guide_once_the_first_one_is_stranded())
    try:
        await asyncio.wait_for(asyncio.gather(worker.run(), control), timeout=RUN_TIMEOUT_SECONDS)
    finally:
        control.cancel()

    # The loop survived the `LookupError` and went on claiming: this job was claimed and
    # completed after the strand, by this worker.
    healthy_jobs = await db.jobs(healthy[0].id)
    rasterized = next(job for job in healthy_jobs if job.stage is GuideStatus.RASTERIZED)
    assert rasterized.state is JobState.DONE
    assert rasterized.claimed_by == worker.worker_id

    # The stranded job is still held, which is the honest cost of a `LookupError` before
    # any transaction: nothing but `VISIBILITY_TIMEOUT` can release it (`store/queue.py`).
    stranded_jobs = {job.stage: job for job in await db.jobs(stranded.id)}
    assert stranded_jobs[GuideStatus.RASTERIZED].state is JobState.DONE
    assert stranded_jobs[GuideStatus.LAID_OUT].state is JobState.CLAIMED
    assert stranded_jobs[GuideStatus.LAID_OUT].claimed_by == worker.worker_id
