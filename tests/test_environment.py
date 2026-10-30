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
                # A relative import (level > 0) has no external root to check.
                imported = [node.module or ""] if node.level == 0 else []
            else:
                continue
            offenders += [
                f"{path.relative_to(domain_root)}: {name}"
                for name in imported
                if name.split(".")[0] in FRAMEWORKS_FORBIDDEN_IN_DOMAIN
            ]

    assert not offenders, (
        f"Domain layer must not import frameworks (DECISIONS.md D-008). Found: {offenders}"
    )
