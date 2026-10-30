"""Environment guarantees the rest of the project is allowed to assume.

These are not ceremony. Each assertion corresponds to a trap documented in
`.agent-tasks/DECISIONS.md` that is cheap to catch now and expensive to debug later.
"""

from __future__ import annotations

import ast
import sys
from importlib.metadata import version
from pathlib import Path

import pytest

WORKSPACE_PACKAGES = [
    ("stepkit_core", "stepkit-core"),
    ("stepkit_api", "stepkit-api"),
    ("stepkit_worker", "stepkit-worker"),
]

# Importing any of these from the domain layer means a domain model can no longer be
# constructed in a test without infrastructure. Checked statically, not by import.
FRAMEWORKS_FORBIDDEN_IN_DOMAIN = frozenset(
    {"sqlalchemy", "fastapi", "alembic", "asyncpg", "starlette", "fitz", "pymupdf", "PIL"}
)

# The domain is also the innermost layer of `stepkit_core` itself: dependencies point
# inward only, so it may import from `stepkit_core.domain` and nothing else under
# `stepkit_core`. Checking only third-party roots would miss
# `from stepkit_core.store import GuideRow`, which has `level == 0` and root
# `"stepkit_core"` -- an absolute sibling import that smuggles SQLAlchemy in one hop.
DOMAIN_PACKAGE = "stepkit_core.domain"
CORE_PACKAGE = "stepkit_core"


def _resolve_import(module_path: Path, domain_root: Path, node: ast.ImportFrom) -> str:
    """Absolute module name for a `from ... import ...`, resolving relative levels.

    A relative import is the other way past the guard: `from ..store import GuideRow`
    inside `domain/` has `node.level == 2` and a module name of just `"store"`, so a
    check that skipped relative imports would never see it.
    """
    if node.level == 0:
        return node.module or ""
    # Package containing this file, as dotted parts, e.g. ["stepkit_core", "domain"].
    relative_parts = module_path.relative_to(domain_root).parts[:-1]
    package_parts = [*DOMAIN_PACKAGE.split("."), *relative_parts]
    # level 1 is the current package; each extra level walks one parent up.
    base = package_parts[: len(package_parts) - (node.level - 1)]
    return ".".join([*base, node.module] if node.module else base)


def _offence(imported_name: str) -> str | None:
    """Why this import is illegal in the domain layer, or None if it is fine."""
    root = imported_name.split(".")[0]
    if root in FRAMEWORKS_FORBIDDEN_IN_DOMAIN:
        return "framework import"
    if root != CORE_PACKAGE:
        return None
    parts = imported_name.split(".")
    if len(parts) >= 2 and parts[1] != "domain":
        return f"sibling-package import (dependencies point inward; {DOMAIN_PACKAGE} is innermost)"
    return None


def test_runs_on_python_312() -> None:
    """D-004: pinned to 3.12 because 3.13/3.14 still have ragged ML wheel coverage."""
    assert sys.version_info[:2] == (3, 12), (
        f"Expected Python 3.12, got {sys.version_info.major}.{sys.version_info.minor}. "
        "See DECISIONS.md D-004."
    )


@pytest.mark.parametrize(("module_name", "dist_name"), WORKSPACE_PACKAGES)
def test_workspace_package_is_installed_with_source(module_name: str, dist_name: str) -> None:
    """Every workspace member imports and reports the version its distribution declares.

    Hatchling does not error when `packages = [...]` names a directory that does not
    exist: it installs metadata with an empty RECORD and `uv sync` reports success. The
    member then looks wired up until the first `import` fails, several tasks later. An
    equality check against the installed distribution is what makes this test meaningful;
    a truthiness check on `__version__` would pass on the string "nonsense".
    """
    module = __import__(module_name)
    assert module.__version__ == version(dist_name)


def test_domain_layer_has_no_framework_imports() -> None:
    """D-008: the domain stays dependency-free so it can be tested without infrastructure.

    Done by parsing the source rather than manipulating `sys.modules`. The import-based
    version of this test is a no-op: once `stepkit_core.domain` is cached, re-importing it
    executes no module code, so nothing can be re-triggered and the test passes whatever
    the domain actually imports. Worse, popping a live `sqlalchemy` out of `sys.modules`
    makes the next import build a second declarative registry, producing
    "Table is already defined for this MetaData instance" errors far from their cause.

    Static analysis has no ordering dependency, mutates no global state, and catches
    submodule imports that popping a top-level key would miss.

    Covers both halves of P0-02 AC6: no framework imports, and no imports from sibling
    packages such as `store/` or `adapters/`, whether written absolutely or relatively.
    """
    import stepkit_core.domain

    domain_root = Path(stepkit_core.domain.__file__ or "").parent
    offenders: list[str] = []

    for path in sorted(domain_root.rglob("*.py")):
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                imported = [alias.name for alias in node.names]
            elif isinstance(node, ast.ImportFrom):
                imported = [_resolve_import(path, domain_root, node)]
            else:
                continue
            offenders += [
                f"{path.relative_to(domain_root)}: {name} ({reason})"
                for name in imported
                if (reason := _offence(name)) is not None
            ]

    assert not offenders, (
        "Domain layer must import neither frameworks nor sibling packages "
        f"(DECISIONS.md D-008, P0-02 AC6). Found: {offenders}"
    )
