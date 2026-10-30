"""The one place the domain reads the clock.

Separate module rather than a corner of `_base.py`: the pipeline (P0-06) and the job
queue (P0-05) both need a timezone-aware now, and importing it from a module named for
a base class would be a misleading dependency.
"""

from __future__ import annotations

from datetime import UTC, datetime


def utc_now() -> datetime:
    """Timezone-aware current time.

    Ruff's `DTZ` rules reject a bare `datetime.now()`, and every timestamp in the domain
    is a `pydantic.AwareDatetime`, so a naive value could not be stored anyway. This
    exists so there is exactly one call site to patch when a test needs a fixed clock.
    """
    return datetime.now(UTC)
