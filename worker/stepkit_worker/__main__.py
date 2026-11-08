"""The worker process: `python -m stepkit_worker`.

**Composed here, not at import time.** `build_worker` takes its settings and its engine
rather than reading the environment, for the reason `stepkit_api.main.create_app` gives:
a module-level instance built from `os.environ` cannot be pointed anywhere else, which
makes every test a subprocess and makes the configuration a process is running with
invisible. There is deliberately no module-level `Worker`.

**Signals.** `SIGTERM` and `SIGINT` both ask the loop to drain (`Worker.request_stop`);
neither kills it. The handler does nothing but `loop.call_soon_threadsafe`, because a
Python signal handler runs between bytecodes in the main thread and may interrupt the
event loop mid-callback -- `call_soon_threadsafe` is the one scheduling call documented
as safe from there, and it also writes to the loop's self-pipe, which is what wakes a
loop parked in `select()` so the drain starts immediately rather than at the next timer.

`loop.add_signal_handler` was rejected: it is POSIX-only and raises
`NotImplementedError` on Windows, which is the development machine (D-013's lesson,
applied to signals).

**Windows, stated plainly.** `signal.SIGTERM` exists on Windows and a handler installed
for it is invoked by `raise()` from inside the process -- but Windows has no mechanism
for *delivering* a termination signal from outside: `os.kill(pid, SIGTERM)` is mapped to
`TerminateProcess`, which ends the process immediately with no handler run and no drain.
So on this machine the drain is exercised by an in-process stop request and by a
self-raised `SIGTERM`, both of which enter through the same handler; on Linux, where
P0-12 runs this, `docker stop` sends a real `SIGTERM` and enters that same handler from
the outside. The difference is in delivery, not in what the handler does.
"""

from __future__ import annotations

import argparse
import asyncio
import logging
import signal
import sys
from collections.abc import Sequence
from types import FrameType

from sqlalchemy.ext.asyncio import AsyncEngine

from stepkit_core.adapters.blob import LocalBlobStore
from stepkit_core.store.session import create_engine, create_session_factory
from stepkit_worker.logs import configure_logging
from stepkit_worker.loop import Worker
from stepkit_worker.settings import WorkerSettings
from stepkit_worker.stages import build_stages

__all__ = [
    "DRAIN_SIGNALS",
    "build_worker",
    "install_signal_handlers",
    "main",
    "parse_args",
    "run_worker",
]

logger = logging.getLogger(__name__)

#: What asks the loop to drain. `SIGINT` is here as well as `SIGTERM` so a developer's
#: Ctrl-C leaves the queue in the same state a container stop does, rather than raising
#: `KeyboardInterrupt` out of the middle of a claimed job.
DRAIN_SIGNALS: Sequence[signal.Signals] = (signal.SIGTERM, signal.SIGINT)


def build_worker(settings: WorkerSettings, engine: AsyncEngine) -> Worker:
    """Assemble the worker from loaded settings and an engine. No I/O."""
    return Worker(
        create_session_factory(engine),
        build_stages(LocalBlobStore(settings.core.blob_store_path)),
        worker_id=settings.worker_id,
        poll_interval_seconds=settings.worker_poll_interval_seconds,
    )


def install_signal_handlers(worker: Worker, loop: asyncio.AbstractEventLoop) -> None:
    """Route every drain signal to `worker.request_stop`. See the module docstring."""

    def handle(signum: int, frame: FrameType | None) -> None:
        del frame
        loop.call_soon_threadsafe(worker.request_stop)
        logger.info(
            "received signal %s; draining",
            signal.Signals(signum).name,
            extra={"event": "worker.signalled", "signal": signal.Signals(signum).name},
        )

    for drain_signal in DRAIN_SIGNALS:
        signal.signal(drain_signal, handle)


async def run_worker(settings: WorkerSettings, *, max_jobs: int | None = None) -> int:
    """Open the engine, install the handlers, poll until drained, dispose the pool."""
    engine = create_engine(settings.database_url.get_secret_value())
    worker = build_worker(settings, engine)
    install_signal_handlers(worker, asyncio.get_running_loop())
    logger.info(
        "worker %s started",
        worker.worker_id,
        extra={"event": "worker.started", "worker_id": worker.worker_id},
    )
    try:
        return await worker.run(max_jobs=max_jobs)
    finally:
        logger.info(
            "worker %s stopped after %d jobs",
            worker.worker_id,
            worker.jobs_completed,
            extra={"event": "worker.stopped", "worker_id": worker.worker_id},
        )
        await engine.dispose()


def parse_args(argv: Sequence[str] | None = None) -> argparse.Namespace:
    """`--max-jobs N`, and nothing else.

    A deployment knob, not a test hook: bounding a long-lived process by units of work
    is how a slow leak is kept from becoming an outage -- the same lever gunicorn spells
    `max_requests` and Celery spells `--max-tasks-per-child`. It is also what makes the
    resumability test's stopping point deterministic, which is why it is here rather than
    in an environment variable: it belongs to one invocation, not to the deployment.
    """
    parser = argparse.ArgumentParser(prog="stepkit-worker", description=__doc__)
    parser.add_argument(
        "--max-jobs",
        type=int,
        default=None,
        metavar="N",
        help="stop after taking N jobs to an outcome; unbounded by default",
    )
    return parser.parse_args(argv)


def main(argv: Sequence[str] | None = None) -> int:
    """Load, log, run. Returns a process exit code."""
    args = parse_args(argv)
    settings = WorkerSettings()  # type: ignore[call-arg]
    configure_logging(settings.log_level)
    asyncio.run(run_worker(settings, max_jobs=args.max_jobs))
    return 0


if __name__ == "__main__":
    sys.exit(main())
