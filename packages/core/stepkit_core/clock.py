"""The clock, for every layer outside the domain.

`utc_now` is not assembly-manual vocabulary, so it does not belong in the domain's
public surface beside `Guide` and `Step` -- the same argument D-015.2 makes for
keeping `BlobRef` out of it. `ports/`, the queue (P0-05) and the pipeline (P0-06)
import it from here.

**Why this re-exports rather than owns the implementation.** The domain models use
`utc_now` as a `default_factory`, and the import guard in `tests/test_environment.py`
forbids `stepkit_core.domain` from importing any sibling package -- `stepkit_core.clock`
included. So the implementation has to live inside `domain/`, and this module is the
public door to it for everyone else. One implementation, one call site to patch under
a fixed clock, and the guard stays as strict as P0-02 made it.
"""

from __future__ import annotations

from stepkit_core.domain._time import utc_now

__all__ = ["utc_now"]
