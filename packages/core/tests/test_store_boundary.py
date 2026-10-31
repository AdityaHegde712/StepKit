"""The repository boundary: domain models out, SQLAlchemy nowhere.

The claim this file tests is the one in P0-04 AC3 and in `store/repositories.py`'s own
docstring: *a SQLAlchemy `Row`, `Result`, `Select`, `AsyncSession` or declarative
instance crossing a repository's public boundary is a defect.* Following B-007, the
probes are derived from that sentence rather than from how the repositories happen to
be written, so a shape the implementation did not anticipate still fails here.

Two independent signals, because either alone is weak:

1. **Static** (this file). Every public method's resolved annotations, walked through
   containers and unions. Catches `-> list[GuideRow]` and `-> tuple[Guide, Result]`.
2. **Runtime** (`test_store_repositories.py::test_no_repository_call_returns_a_sqlalchemy_object`).
   Catches the annotation that lies -- `-> Guide` on a method that actually returns the
   ORM row, which the static check cannot see at all.

`__init__` is deliberately exempt from signal 1 and gets its own, opposite assertion
below: D-015.5 *requires* the session to arrive through the constructor, because that is
the only mechanism by which `JobQueue` (P0-05) and these repositories can emit onto one
transaction the P0-06 runner owns. Exempting it silently would have left the one
intentional SQLAlchemy type in the module indistinguishable from an accidental one.
"""

from __future__ import annotations

import inspect
import typing
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy.ext.asyncio import AsyncSession

from stepkit_core.store import queue as queue_module
from stepkit_core.store import repositories as repositories_module
from stepkit_core.store.models import Base

REPOSITORY_CLASSES = sorted(
    (
        obj
        for name, obj in vars(repositories_module).items()
        if inspect.isclass(obj)
        and name.endswith("Repository")
        and obj.__module__ == repositories_module.__name__
    ),
    key=lambda cls: cls.__name__,
)


def _exported_classes(module: Any) -> list[type]:
    """Classes a module puts in `__all__` and defines itself.

    `store/queue.py` holds the caller's `AsyncSession` for exactly the same reason the
    repositories do (D-015.5), so the same boundary claim applies to it. Discovered
    through `__all__` rather than a second name suffix: the module's own statement of
    what it exports is harder to get accidentally wrong than a naming convention.
    """
    return sorted(
        (
            obj
            for name in module.__all__
            if inspect.isclass(obj := getattr(module, name)) and obj.__module__ == module.__name__
        ),
        key=lambda cls: cls.__name__,
    )


QUEUE_CLASSES = _exported_classes(queue_module)

#: Every `store/` class built with the caller's session. P0-05 joined this census.
BOUNDARY_CLASSES = REPOSITORY_CLASSES + QUEUE_CLASSES

SESSION_HOLDING_MODULES = [repositories_module, queue_module]

PUBLIC_METHODS = [
    (cls, name, func)
    for cls in BOUNDARY_CLASSES
    for name, func in sorted(vars(cls).items())
    if inspect.isfunction(func) and not name.startswith("_")
]


def _walk(annotation: Any) -> Iterator[Any]:
    """Yield the annotation and every type nested inside it.

    `list[GuideRow]` and `Guide | None` both hide their payload behind `get_args`, so an
    identity check on the top-level annotation would pass either one.
    """
    yield annotation
    for argument in typing.get_args(annotation):
        yield from _walk(argument)


def _offence(annotation: Any) -> str | None:
    if not isinstance(annotation, type):
        return None
    if annotation.__module__.split(".")[0] == "sqlalchemy":
        return f"{annotation.__module__}.{annotation.__qualname__} is a SQLAlchemy type"
    if issubclass(annotation, Base):
        return f"{annotation.__qualname__} is a declarative ORM row"
    return None


def test_at_least_one_repository_was_discovered() -> None:
    """B-006: a guard whose subject list is empty passes by vacuum, not by evidence."""
    assert REPOSITORY_CLASSES, "No *Repository classes found in stepkit_core.store.repositories"
    assert QUEUE_CLASSES, "No class exported from stepkit_core.store.queue"
    assert PUBLIC_METHODS, "Classes were found but expose no public methods"


@pytest.mark.parametrize(
    ("cls", "method_name", "func"),
    PUBLIC_METHODS,
    ids=[f"{cls.__name__}.{name}" for cls, name, _ in PUBLIC_METHODS],
)
def test_public_method_signature_mentions_no_sqlalchemy_type(
    cls: type, method_name: str, func: Any
) -> None:
    """AC3. Parameters as well as returns: a caller forced to build a `Select` is as leaky."""
    hints = typing.get_type_hints(func, include_extras=True)
    offences = [
        f"{cls.__name__}.{method_name}({parameter}): {reason}"
        for parameter, annotation in hints.items()
        for nested in _walk(annotation)
        if (reason := _offence(nested)) is not None
    ]
    assert not offences, offences


@pytest.mark.parametrize("cls", BOUNDARY_CLASSES, ids=[cls.__name__ for cls in BOUNDARY_CLASSES])
def test_repository_is_constructed_with_the_caller_session(cls: type) -> None:
    """D-015.5, the positive half.

    The session must arrive by construction. A method that opened its own session, or
    took one per call, would break the single-transaction guarantee P0-06 AC5 depends on
    -- the status write would commit on one connection and the job insert on another.
    """
    initialiser = vars(cls).get("__init__")
    assert initialiser is not None, f"{cls.__name__} defines no __init__ of its own"
    hints = typing.get_type_hints(initialiser, include_extras=True)
    session_parameters = [name for name, annotation in hints.items() if annotation is AsyncSession]
    assert session_parameters == ["session"], (
        f"{cls.__name__}.__init__ must take exactly one `session: AsyncSession`; got {hints}"
    )


@pytest.mark.parametrize("cls", BOUNDARY_CLASSES, ids=[cls.__name__ for cls in BOUNDARY_CLASSES])
def test_repository_exposes_no_public_session_or_engine_attribute(cls: type) -> None:
    """The session held for D-015.5 is an implementation detail, not a public accessor.

    A public `.session` re-opens the boundary the method signatures close: a caller could
    reach through the repository and emit arbitrary SQL, which is the leak AC3 forbids
    wearing an attribute instead of a return type.
    """
    public_attributes = [name for name in vars(cls) if not name.startswith("_")]
    leaky = [name for name in public_attributes if "session" in name or "engine" in name]
    assert not leaky, f"{cls.__name__} exposes {leaky}"


@pytest.mark.parametrize(
    "module", SESSION_HOLDING_MODULES, ids=[m.__name__ for m in SESSION_HOLDING_MODULES]
)
def test_repositories_module_exports_no_orm_rows(module: Any) -> None:
    """`from stepkit_core.store.repositories import GuideRow` must not be possible.

    `__all__` is the module's public surface; re-exporting a row class there puts the ORM
    across the boundary without any method signature mentioning it.
    """
    exported = [getattr(module, name) for name in module.__all__]
    offences = [reason for obj in exported for reason in [_offence(obj)] if reason is not None]
    assert not offences, offences
