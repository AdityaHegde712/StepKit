"""Closed vocabularies shared across the pipeline.

`StrEnum` rather than `Enum` so the member's value is also its wire format: the
string in a JSON payload, the string in a Postgres column and the string a log line
carries are all the same token, with no mapping table to drift.
"""

from __future__ import annotations

from enum import StrEnum


class GuideStatus(StrEnum):
    """Pipeline state, exactly as drawn in PLAN.md section 2.1.

    Declaration order is the happy path and is asserted by a test, because the
    transition table in P0-06 is read against this diagram.
    """

    RECEIVED = "RECEIVED"
    RASTERIZED = "RASTERIZED"
    LAID_OUT = "LAID_OUT"
    SEGMENTED = "SEGMENTED"
    ENRICHED = "ENRICHED"
    DRAFTED = "DRAFTED"
    PUBLISHED = "PUBLISHED"
    FAILED = "FAILED"


class RegionKind(StrEnum):
    """What a layout analyzer decided a page region is.

    `UNKNOWN` is not a placeholder for "not yet classified" -- it is a real verdict
    from an analyzer that ran and could not decide. A region that has not been
    classified does not exist yet.
    """

    DIAGRAM = "diagram"
    TEXT = "text"
    PART_TABLE = "part_table"
    STEP_NUMBER = "step_number"
    CALLOUT = "callout"
    UNKNOWN = "unknown"
