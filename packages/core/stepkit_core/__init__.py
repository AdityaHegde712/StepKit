"""StepKit core: domain models, pipeline stages, ports and adapters.

Layering, inner to outer:

    domain/    Pure Pydantic models. No framework imports, ever (enforced by test).
    ports/     typing.Protocol definitions marking the seams between stages.
    adapters/  Concrete implementations of those ports.
    pipeline/  The stage registry and state machine that drives a guide forward.
    store/     SQLAlchemy models, repositories and the Postgres-backed job queue.

Dependencies point inward only. `domain` knows about nothing; `store` and `adapters`
know about `domain` and `ports`; `pipeline` wires them together.
"""

from __future__ import annotations

from importlib.metadata import version

# Read from installed distribution metadata rather than hardcoded, so this cannot
# drift from pyproject.toml at the first release.
__version__ = version("stepkit-core")

__all__ = ["__version__"]
