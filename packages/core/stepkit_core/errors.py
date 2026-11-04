"""The one thing an adapter and the pipeline both need to agree on about an exception.

**Why this module exists at all.** `summarise_failure` (`pipeline/runner.py`) walks
`__cause__` and prints frames, which is right for an internal fault -- the real reason a
stage failed is usually one `raise ... from` down -- and wrong for a failure whose message
was written for the person who uploaded the file. For those, the chain is the PDF engine's
identity and its version-specific line numbers, and `Guide.last_error` reaches an
unauthenticated viewer (D-017.4), so publishing it hands an attacker a free fingerprint of
the parser to choose a CVE against.

The runner cannot ask `isinstance(exc, UnprocessablePdf)`: `pipeline/` must not import
`adapters/` (D-015 layering, and `pipeline/stages.py` must stay importable without a
database). A name check would be worse -- invisible to the type checker and silently wrong
the day the class is renamed. So the marker lives here, in a leaf module with no imports
of its own, which both layers may depend on without either depending on the other.

The marker says nothing about how the exception is raised: `raise ... from exc` still
sets `__cause__`, so a local log handler keeps the full, unredacted chain. It governs
only what is *persisted*.
"""

from __future__ import annotations

from typing import Protocol, runtime_checkable

__all__ = ["UserFacing", "is_user_facing"]


@runtime_checkable
class UserFacing(Protocol):
    """An exception whose own `str()` is the whole of what a reader should be told.

    Structural, never by subclassing (D-008): an adapter declares `user_facing = True`
    on its exception class and needs no base class from here.
    """

    user_facing: bool


def is_user_facing(exc: BaseException) -> bool:
    """True when `exc` carries the marker and it is set.

    The value is read rather than merely the attribute's presence, so a subclass can turn
    the marker off -- and so a class that happens to own an unrelated `user_facing` field
    set to `False` is not quietly treated as one of these.
    """
    return isinstance(exc, UserFacing) and bool(exc.user_facing)
