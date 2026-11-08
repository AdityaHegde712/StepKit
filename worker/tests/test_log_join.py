"""The one line carrying the stack must be joinable to the failure it describes (M3 L3).

P0-11 AC4 says every log line carries `guide_id`, `stage`, `job_id` and `duration_ms`,
and `JsonFormatter` satisfies that in shape by filling each key from
`getattr(record, key, None)`. The consequence nobody asserted: a call site that passes
none of them emits four `null`s and is perfectly AC4-shaped. That was the state of
`pipeline/runner.py`'s failure line -- the only line in the project carrying the
exception chain and the `error_id` the API publishes -- so `stage.failed` events could be
counted and none of them could be followed back to a stack.

**This asserts on the emitted JSON, not on `CORRELATION_KEYS`.** A probe that reads the
constant and finds the constant's own keys shrinks both sides of its comparison together;
that is the circular assertion the P0-11 gate caught the day before this was written, and
it is why the handler here is pointed at a buffer and the written line is parsed back.
"""

from __future__ import annotations

import io
import json
import logging
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession, async_sessionmaker

from stepkit_core.domain import Guide, GuideStatus
from stepkit_core.pipeline.runner import (
    StageFailed,
    StageRunner,
    error_id_of,
    publishable_summary,
)
from stepkit_core.store.queue import PostgresJobQueue
from stepkit_core.store.repositories import StageOutput, StageOutputRepository
from stepkit_core.store.session import session_scope
from stepkit_worker.logs import CORRELATION_KEYS, configure_logging

pytestmark = pytest.mark.integration

RUNNER_LOGGER = "stepkit_core.pipeline.runner"

#: What the planted stage raises. A plain `RuntimeError`, deliberately: a user-facing
#: exception publishes its author's sentence and mints no `error_id`, so it is the wrong
#: shape for the property under test.
BOOM = "the rasterizer fell over"


async def _explode(guide: Guide, outputs: StageOutputRepository) -> StageOutput:
    raise RuntimeError(BOOM)


@pytest.fixture
def json_log() -> Iterator[io.StringIO]:
    """Capture what a deployment would actually write, then put logging back.

    `configure_logging` replaces the root handlers -- that is its job, and it is what
    makes this the real formatter rather than a stand-in -- so the previous handlers and
    level are restored afterwards or every later test in the process logs into this
    buffer.
    """
    root = logging.getLogger()
    previous, level = list(root.handlers), root.level
    buffer = io.StringIO()
    handler = configure_logging("INFO", stream=buffer)
    try:
        yield buffer
    finally:
        handler.flush()
        root.removeHandler(handler)
        for existing in previous:
            root.addHandler(existing)
        root.setLevel(level)


def _lines(buffer: io.StringIO) -> list[dict[str, Any]]:
    parsed = [json.loads(line) for line in buffer.getvalue().splitlines() if line.strip()]
    assert parsed, "nothing was logged at all; the probe is green by absence"
    return [dict(line) for line in parsed]


async def test_the_line_that_carries_the_stack_names_the_guide_the_stage_and_the_error_id(
    seed_guide: Callable[..., Awaitable[Any]],
    worker_session_factory: async_sessionmaker[AsyncSession],
    json_log: io.StringIO,
) -> None:
    """A reporter quoting an `error_id` must be able to reach the stack behind it.

    The runner's failure line is the one that carries `exc_info`, so it is the one an
    incident needs, and it is asserted here on three counts: it names the guide, it names
    the stage, and it carries the same `error_id` the API publishes out of
    `guides.last_error`. Without the third, the id in a bug report leads nowhere.

    `duration_ms` stays `null` on this line and that is correct: the runner does not time
    a stage. `stepkit_worker.loop`'s companion `stage.failed` line does, and that is
    where the number belongs.

    This test fails if the `extra={...}` is removed from the `logger.error` call in
    `pipeline/runner.py`: `JsonFormatter` then fills all four correlation keys from
    nothing and the line is emitted with `guide_id`, `stage`, `job_id` and `error_id`
    all `null` -- AC4-shaped, and joinable to nothing.
    """
    seeded = await seed_guide(page_count=1)
    async with session_scope(worker_session_factory) as session:
        async with session.begin():
            job = await PostgresJobQueue(session).claim("log-join-probe")
        assert job is not None, "the seeded first-stage job was not claimable"
        runner = StageRunner(session, {GuideStatus.RASTERIZED: _explode})
        with pytest.raises(StageFailed):
            await runner.run(seeded.id, GuideStatus.RASTERIZED, job=job)

    stored = publishable_summary(await _read_last_error(worker_session_factory, seeded.id))
    assert stored is not None, "the failure was not persisted, so there is nothing to join to"
    published = error_id_of(stored)
    assert published is not None, f"no error_id was published for {stored!r}"

    with_stack = [line for line in _lines(json_log) if "exception" in line]

    assert len(with_stack) == 1, (
        f"expected exactly one line carrying a stack, got {[line['logger'] for line in with_stack]}"
    )
    line = with_stack[0]
    assert line["logger"] == RUNNER_LOGGER
    assert line["guide_id"] == str(seeded.id)
    assert line["stage"] == GuideStatus.RASTERIZED.value
    assert line["job_id"] == str(job.id)
    assert line["error_id"] == published, (
        f"the line carrying the stack quotes {line['error_id']!r} and the API publishes "
        f"{published!r}; an id that does not match leads a reporter nowhere"
    )
    # The four AC4 keys are still emitted, and three of them are now populated. Asserted
    # against the written payload rather than against the constant that drives it.
    assert set(CORRELATION_KEYS) <= line.keys()


async def _read_last_error(
    factory: async_sessionmaker[AsyncSession], guide_id: uuid.UUID
) -> str | None:
    from stepkit_core.store.repositories import GuideRepository

    async with session_scope(factory) as session, session.begin():
        guide = await GuideRepository(session).get(guide_id)
    assert guide is not None
    return guide.last_error
