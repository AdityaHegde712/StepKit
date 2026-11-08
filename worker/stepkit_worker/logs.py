"""Structured JSON logging for the worker (AC4).

**Four keys on every line, present even when they are empty.** `guide_id`, `stage`,
`job_id` and `duration_ms` are what make a log line joinable to a row in `guides` and a
row in `jobs`, which is the whole point of structuring it. They are emitted as `null`
rather than omitted when a line has no job context -- a key that appears only sometimes
cannot be queried for, and a missing key and a null one are the same thing to `jq` only
if the shape is stable.

**Named `logs.py` and not `logging.py`** so nothing inside this package shadows the
standard library module it is built on (ruff `A005`).

**Why `configure_logging` re-enables every existing logger.** `migrations/env.py` once
called `fileConfig` with the default `disable_existing_loggers=True`, so one in-process
`alembic upgrade` silenced every already-imported project logger for the rest of the
process -- and two logging probes written after that point were green *by absence*
(`docs/BUGLOG.md` B-016). The worker's AC4 is an assertion about lines that are actually
written, so the one global switch that can make it vacuously true is reset here, where a
probe can see it.

No dependency: `json` and `logging` are both standard library, and the worker's
`pyproject.toml` declares nothing for this.
"""

from __future__ import annotations

import json
import logging
import sys
from datetime import UTC, datetime
from typing import Any, Final, TextIO

__all__ = ["CORRELATION_KEYS", "JsonFormatter", "configure_logging"]

#: The four keys AC4 requires on every line. Order is the emitted order.
CORRELATION_KEYS: Final = ("guide_id", "stage", "job_id", "duration_ms")

#: Attributes `logging` puts on every record itself. Anything on a record that is not
#: one of these was passed as `extra=` by a caller and is carried into the payload, so a
#: new structured field needs no change here. Spelled out rather than derived from a
#: throwaway `LogRecord`, because the derived version silently gains whatever a future
#: logging release adds and would then drop a caller's field of the same name.
_RECORD_OWN_ATTRIBUTES: Final = frozenset(
    {
        "args",
        "asctime",
        "created",
        "exc_info",
        "exc_text",
        "filename",
        "funcName",
        "levelname",
        "levelno",
        "lineno",
        "message",
        "module",
        "msecs",
        "msg",
        "name",
        "pathname",
        "process",
        "processName",
        "relativeCreated",
        "stack_info",
        "taskName",
        "thread",
        "threadName",
    }
)

_PAYLOAD_OWN_KEYS: Final = frozenset({"ts", "level", "logger", "event", "message", "exception"})


class JsonFormatter(logging.Formatter):
    """One log record as one line of JSON.

    `default=str` rather than a custom encoder: a `UUID`, a `GuideStatus` and a
    `datetime` all have to survive this, and the alternative is every call site
    remembering to stringify. The cost is that an unexpected object is rendered by its
    `repr` instead of raising, which for a log line is the correct trade.
    """

    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.fromtimestamp(record.created, UTC).isoformat(),
            "level": record.levelname,
            "logger": record.name,
            # `event` is the machine-readable name of what happened; the human sentence
            # stays in `message`. A caller that passes neither still gets a stable shape.
            "event": getattr(record, "event", record.name),
            "message": record.getMessage(),
        }
        for key in CORRELATION_KEYS:
            payload[key] = getattr(record, key, None)
        for key, value in record.__dict__.items():
            if key not in _RECORD_OWN_ATTRIBUTES and key not in payload:
                payload[key] = value
        if record.exc_info is not None:
            payload["exception"] = self.formatException(record.exc_info)
        return json.dumps(payload, default=str)


def configure_logging(level: str = "INFO", *, stream: TextIO | None = None) -> logging.Handler:
    """Send every log line on this process to one JSON handler. Returns that handler.

    Replaces the root handlers rather than appending to them, so a library that called
    `basicConfig` during import cannot leave a second, unstructured copy of every line on
    stdout. Returning the handler is what lets a test point it at a buffer and read back
    exactly what a deployment would write.
    """
    handler = logging.StreamHandler(sys.stdout if stream is None else stream)
    handler.setFormatter(JsonFormatter())
    root = logging.getLogger()
    for existing in list(root.handlers):
        root.removeHandler(existing)
    root.addHandler(handler)
    root.setLevel(level.upper())
    # B-016's switch, reset where a probe can see it. See the module docstring.
    for logger in logging.root.manager.loggerDict.values():
        if isinstance(logger, logging.Logger):
            logger.disabled = False
    return handler
