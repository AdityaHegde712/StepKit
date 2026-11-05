"""Settings: paths anchored to the repository, and a spend ceiling config cannot raise.

**Why a path in config is not just a path (AC1).** `BLOB_STORE_PATH=./data/blobs` names
one directory only if everybody agrees on what `.` is, and nobody does. The API runs
under uvicorn from wherever its process manager started it, the worker runs from `/app`
inside a container (P0-12), pytest runs from wherever the developer typed `uv run`, and
alembic has already been bitten by exactly this (`tests/conftest.py` sets
`script_location` from the repository root for the same reason). A CWD-relative blob root
means the API writes a page image and the worker reads nothing, with no error anywhere --
the directory it looked in is simply empty. So a relative path here is resolved against
the **repository**, found from where this module sits on disk, and the process working
directory is never consulted.

**The anchor is a marker, not a parent count.** `Path(__file__).parents[3]` would work
today and would be silently wrong the day this module moves one directory, because every
wrong level is also a perfectly creatable directory -- `packages/core/data/blobs` would
be created on first write and the loss would surface as a missing image in the player.
So the walk goes up until it finds the one `pyproject.toml` that declares
`[tool.uv.workspace]`, which the workspace *members'* own `pyproject.toml` files do not,
and raises rather than guessing when there is none.

**The ceiling is a constant and the setting may only lower it (AC3).** D-012 caps hosted
spend at $20 across the whole project and says the cap is enforced by architecture rather
than by remembering. `HOSTED_VLM_SPEND_CAP_USD` therefore cannot raise
`MAX_HOSTED_SPEND_USD`; a larger value is a load failure, not a new budget. The absent,
empty, malformed, negative and non-finite cases are refused for the same reason: each of
them, accepted, yields a guard that no longer guards. `NaN` is the sharp one --
`Decimal("NaN") > Decimal("20.00")` is `False`, so a lone `>` lets it through, and every
later `spent < cap` is `False` too.

**Money is `Decimal`, parsed from the string (AC4).** `Decimal(float("0.1"))` is an
instance of `Decimal` and is already wrong in the eighteenth decimal place, so the type
is not the property that matters -- the parse is. There is no `float` in this module.

**What this module deliberately does not hold.** No `DATABASE_URL`, no API key, no
connection string. Those belong to the one service that needs them (P0-10, Phase 2);
putting a credential on an object every stage, adapter and test fixture can reach is how
one ends up in a log line. Every key read here is a path or a number.
"""

from __future__ import annotations

import os
import tomllib
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal, InvalidOperation
from pathlib import Path
from typing import Final

__all__ = [
    "BLOB_STORE_PATH_DEFAULT",
    "BLOB_STORE_PATH_ENV_VAR",
    "MAX_HOSTED_SPEND_USD",
    "SPEND_CAP_ENV_VAR",
    "VLM_FIXTURE_PATH_DEFAULT",
    "VLM_FIXTURE_PATH_ENV_VAR",
    "Settings",
    "SettingsError",
    "declares_workspace_root",
    "is_repository_root",
    "load_settings",
    "repository_root",
]

#: D-012's ceiling, in dollars. Written as a string literal because `Decimal(20.00)` and
#: `Decimal("20.00")` are different numbers and only one of them is twenty dollars.
MAX_HOSTED_SPEND_USD: Final = Decimal("20.00")

#: Named once so the refusal messages and the tests that match them share one spelling.
SPEND_CAP_ENV_VAR: Final = "HOSTED_VLM_SPEND_CAP_USD"
BLOB_STORE_PATH_ENV_VAR: Final = "BLOB_STORE_PATH"
VLM_FIXTURE_PATH_ENV_VAR: Final = "VLM_FIXTURE_PATH"

#: The same values `.env.example` documents. A default that disagreed with the template
#: would mean the committed example is not what an unconfigured process actually uses.
BLOB_STORE_PATH_DEFAULT: Final = "./data/blobs"
VLM_FIXTURE_PATH_DEFAULT: Final = "./tests/fixtures/vlm"

#: Resolved once, at import, so the anchor is fixed by where the module *is* rather than
#: by anything a later caller might do to the process -- including `os.chdir`.
_MODULE_PATH: Final = Path(__file__).resolve()


class SettingsError(ValueError):
    """Configuration that cannot be loaded.

    Deliberately **not** `user_facing` (`stepkit_core/errors.py`). The marker means "this
    exception's own message is the whole of what a reader should be told", and these
    messages are the opposite: they are for whoever deployed the service, never for the
    stranger who uploaded a PDF. Setting it would also not have helped, which is the part
    worth writing down -- `summarise_failure` (`pipeline/runner.py`) *describes* the
    exception it stops at before it stops, so the first line written to `Guide.last_error`
    is this message either way, and that column reaches an unauthenticated API response
    (D-017.4).

    So the containment is in the messages themselves: **every refusal below names the
    variable and never the value found in it.** An operator can read their own `.env`;
    a stranger reading a failed guide's error gets the name of a setting and nothing
    about the deployment. `repository_root`'s message is the one exception and is safe by
    a different route -- the absolute module path it interpolates is stripped by
    `summarise_failure`'s path redaction.
    """


def declares_workspace_root(path: Path) -> bool:
    """True when `path` holds the `pyproject.toml` that declares the uv workspace.

    This is the whole of the anchor's discrimination, so it is a function a test can
    point at a wrong level. `packages/core/pyproject.toml` exists and is a workspace
    *member*: it has no `[tool.uv.workspace]` table, which is what separates it from the
    root one directory levels above it.
    """
    pyproject = path / "pyproject.toml"
    try:
        with pyproject.open("rb") as handle:
            parsed = tomllib.load(handle)
    except (OSError, ValueError):
        # `ValueError` covers both ways this file can be unreadable, and naming only
        # `tomllib.TOMLDecodeError` covered one of them: `tomllib.load` does
        # `b.read().decode()`, so a UTF-16, latin-1 or binary `pyproject.toml` raises
        # `UnicodeDecodeError` -- also a `ValueError`, and not a `TOMLDecodeError`.
        # Escaping from here it leaves every `load_settings()` in the process tree dead
        # before it produces a path or a cap, as an exception no caller catching
        # `SettingsError` is watching for.
        #
        # This means an unreadable `pyproject.toml` at the genuine root is skipped and
        # the walk continues past it, and that is deliberate: a file we cannot parse is
        # indistinguishable from one that does not declare the workspace, so stopping
        # here would be guessing from the filename. What bounds the damage is the
        # corroboration in `is_repository_root` -- an ancestor further up is only chosen
        # if it also holds `uv.lock` -- and, failing that, the raise at the end of the
        # walk. Both are louder than a root picked because a file was malformed.
        return False
    tool = parsed.get("tool")
    if not isinstance(tool, dict):
        return False
    uv = tool.get("uv")
    return isinstance(uv, dict) and "workspace" in uv


def is_repository_root(path: Path) -> bool:
    """True when `path` is the workspace root **this package actually lives in**.

    The marker alone is first-match-wins: it makes a wrong *level* detectable and a wrong
    *tree* invisible. A `pyproject.toml` declaring `[tool.uv.workspace]` planted in any
    nearer ancestor silently reroots the blob store and the fixture directory, with
    nothing raised anywhere -- the hazard is the silence, not the write access the
    planting needs. So two further facts have to agree before a directory is believed:

    * `uv.lock` sits beside it. The real root has one, which the anchor probe already
      asserts; a planted marker in `packages/core/` would have to forge it too.
    * this package is somewhere underneath. A furnished workspace root that does not
      contain `settings.py` is some other project's root, not ours.

    Within `repository_root`'s own walk the containment check cannot fail -- the walk
    enumerates `_MODULE_PATH.parents`. It is asserted here rather than left implicit
    because this predicate is public and a caller that does not walk parents (a probe, a
    future resolver given a start directory) gets the same answer as the walk does, and
    `test_a_workspace_root_that_does_not_contain_this_package_is_refused` turns it red.
    """
    return (
        declares_workspace_root(path)
        and (path / "uv.lock").is_file()
        and _MODULE_PATH.is_relative_to(path)
    )


def repository_root() -> Path:
    """The repository root, found from this module's own location on disk.

    `Path.cwd()` is never read. The walk starts at the directory holding this file and
    stops at the first ancestor that `is_repository_root` corroborates -- the marker
    alone would take the first `[tool.uv.workspace]` it met, which is a wrong *tree* that
    nothing reports. If the package was installed somewhere with no workspace above it,
    that is a real and loud failure rather than a path quietly rooted at the filesystem
    root.
    """
    for candidate in _MODULE_PATH.parents:
        if is_repository_root(candidate):
            return candidate
    raise SettingsError(
        f"No repository root above {_MODULE_PATH}: walked every parent and found no "
        "pyproject.toml declaring [tool.uv.workspace]. Relative paths cannot be "
        "resolved from here, so set BLOB_STORE_PATH and VLM_FIXTURE_PATH to absolute "
        "paths, which are used as given."
    )


@dataclass(frozen=True)
class Settings:
    """One loaded configuration. Frozen: a setting is a decision, not a scratchpad.

    `repository_root` is carried rather than recomputed by callers so that the value a
    path was resolved against is visible in the object -- and printable in a working run.
    """

    repository_root: Path
    blob_store_path: Path
    vlm_fixture_path: Path
    hosted_vlm_spend_cap_usd: Decimal


def load_settings(env: Mapping[str, str] | None = None) -> Settings:
    """Build `Settings` from `env`, defaulting to the process environment.

    The mapping is a parameter so a test can state the whole configuration it means,
    rather than mutating a global and hoping nothing else in the suite read it first.
    """
    values = os.environ if env is None else env
    root = repository_root()
    return Settings(
        repository_root=root,
        blob_store_path=_resolve(
            values.get(BLOB_STORE_PATH_ENV_VAR, BLOB_STORE_PATH_DEFAULT),
            root,
            BLOB_STORE_PATH_ENV_VAR,
        ),
        vlm_fixture_path=_resolve(
            values.get(VLM_FIXTURE_PATH_ENV_VAR, VLM_FIXTURE_PATH_DEFAULT),
            root,
            VLM_FIXTURE_PATH_ENV_VAR,
        ),
        hosted_vlm_spend_cap_usd=_spend_cap(values.get(SPEND_CAP_ENV_VAR)),
    )


def _resolve(raw: str, root: Path, variable: str) -> Path:
    """Anchor a relative path to `root`; an absolute one is used exactly as written.

    A container mounts a volume and names it absolutely (`/app/data/blobs`), and
    re-anchoring that would move the blobs off the volume. There is deliberately **no**
    `is_absolute()` branch here: `root / Path(absolute)` *is* `Path(absolute)` -- pathlib
    discards the left operand when the right one is anchored -- so a branch would be a
    guard no test could ever turn red, which is the shape B-009 asks us not to add. The
    property it would have protected is asserted instead, in
    `test_an_absolute_path_is_left_where_the_operator_put_it`.

    `resolve()` is what makes the result comparable: AC2 checks two processes for
    equality, and `a/./b` and `a/b` are one directory with two spellings.

    Both guards below have a probe, and both needed one written for them: the empty-value
    refusal had none, and the whole suite stayed green with it deleted -- while
    `(root / Path("")).resolve()` is `root` itself, so an empty value quietly makes the
    repository root the blob store and page images land beside `uv.lock`.
    """
    text = raw.strip()
    if not text:
        raise SettingsError(f"{variable} is set to an empty value; give it a path or unset it.")
    if "\x00" in text:
        # A NUL in a path is never what the operator meant, and left to `resolve()` it
        # surfaces as a bare `ValueError` from inside whichever adapter opened the file
        # first -- naming neither this variable nor the file that set it, and on some
        # platforms not until that first `open()`. Caught here it is a load failure with
        # a name on it.
        raise SettingsError(
            f"{variable} contains a NUL byte. A path cannot hold one; check the file or "
            "the environment that set this variable for a truncated or binary value."
        )
    return (root / Path(text)).resolve()


def _spend_cap(raw: str | None) -> Decimal:
    """Parse the cap and refuse anything that would weaken D-012's ceiling.

    Order matters: parse, then finiteness, then sign, then the ceiling. Checking the
    ceiling first would pass `NaN` -- every comparison against it is `False` -- and a
    `NaN` budget never trips any later `spent < cap`.
    """
    if raw is None:
        return MAX_HOSTED_SPEND_USD
    text = raw.strip()
    if not text:
        raise SettingsError(
            f"{SPEND_CAP_ENV_VAR} is set to an empty value. Unset it to use the "
            f"${MAX_HOSTED_SPEND_USD} ceiling, or give it a smaller amount."
        )
    try:
        cap = Decimal(text)
    except InvalidOperation as exc:
        raise SettingsError(
            f"{SPEND_CAP_ENV_VAR} is not a decimal amount. Write it in plain dollars, "
            'with no symbol and no unit, e.g. "5.00".'
        ) from exc
    if not cap.is_finite():
        raise SettingsError(
            f"{SPEND_CAP_ENV_VAR} is not a finite amount. A non-finite cap compares "
            "false against every spend and so caps nothing."
        )
    if cap < 0:
        raise SettingsError(f"{SPEND_CAP_ENV_VAR} is negative. Use 0 to forbid spending.")
    if cap > MAX_HOSTED_SPEND_USD:
        raise SettingsError(
            f"{SPEND_CAP_ENV_VAR} is above the ${MAX_HOSTED_SPEND_USD} ceiling that "
            "D-012 fixes for the whole project. This setting may only lower it; a limit "
            "configuration can raise is not a limit."
        )
    return cap
