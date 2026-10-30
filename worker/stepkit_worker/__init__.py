"""StepKit pipeline worker.

Claims jobs from the Postgres queue (D-006) and runs pipeline stages until a guide
reaches DRAFTED or FAILED. Stateless and horizontally scalable: correctness comes from
`SELECT ... FOR UPDATE SKIP LOCKED` and per-stage idempotency (D-007), not from there
being exactly one worker.

Populated by task P0-11.
"""

from __future__ import annotations

from importlib.metadata import version

__version__ = version("stepkit-worker")

__all__ = ["__version__"]
