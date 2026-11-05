"""P0-02a: the settings module anchors paths to the repository, and bounds the spend cap.

Two properties are under test and neither of them is visible from inside a single
process started in the repository root, which is why this file goes out of its way:

* **The anchor.** `repository_root()` must be derived from where the *package* is, never
  from where the *process* was started. A test that resolves a path twice from the same
  working directory proves nothing at all, so the central probe here starts a second
  interpreter in a temporary directory outside the repository and compares its answer
  byte for byte against one produced from the repository root.
* **The cap.** D-012 puts a $20 ceiling on hosted spend and says it is enforced by
  architecture. A ceiling that `HOSTED_VLM_SPEND_CAP_USD` could raise is not a ceiling,
  so the refusal is asserted in both directions and on the boundary, and the parse is
  asserted to go through the *string* -- `Decimal(0.1)` is an instance of `Decimal` and
  is also already wrong by 5.5e-18, so `isinstance` is not a test of anything.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from decimal import Decimal
from pathlib import Path

import pytest

from stepkit_core.pipeline.runner import summarise_failure
from stepkit_core.settings import (
    MAX_HOSTED_SPEND_USD,
    Settings,
    SettingsError,
    declares_workspace_root,
    is_repository_root,
    load_settings,
    repository_root,
)

# Derived independently of the implementation, from this file rather than from the
# package: packages/core/tests -> packages/core -> packages -> <repository root>.
# If the resolver's anchor is off by one level in either direction, these disagree.
EXPECTED_ROOT = Path(__file__).resolve().parents[3]

# A reader of the subprocess probe should not have to guess what it prints.
_PROBE = """
import json
from stepkit_core.settings import load_settings

settings = load_settings()
print(
    json.dumps(
        {
            "root": str(settings.repository_root),
            "blob_store_path": str(settings.blob_store_path),
            "vlm_fixture_path": str(settings.vlm_fixture_path),
            "hosted_vlm_spend_cap_usd": str(settings.hosted_vlm_spend_cap_usd),
        }
    )
)
"""

# Values, never secrets. Every key this module reads is a path or a number; nothing
# here touches DATABASE_URL or any API key, and the settings object does not carry one.
PROBE_ENV = {
    "BLOB_STORE_PATH": "./data/blobs",
    "VLM_FIXTURE_PATH": "./tests/fixtures/vlm",
    "HOSTED_VLM_SPEND_CAP_USD": "12.50",
}


def _run_probe(cwd: Path) -> dict[str, str]:
    """Load the settings in a fresh interpreter started in `cwd`.

    `-I` removes a failure mode this layout does not currently have. It drops the
    working directory and `PYTHONPATH` from `sys.path`, so the child can only import
    `stepkit_core` from the installed environment. Today the package sits at
    `packages/core/stepkit_core/`, never beside either probe's working directory, so a
    child started without `-I` would find no shadowing copy: the comparison would still
    be meaningful and would still turn red under a cwd-based resolver. `-I` becomes
    load-bearing the day anything named `stepkit_core` sits in a working directory a
    probe runs from -- a vendored copy, a scratch script, an extracted archive.
    """
    completed = subprocess.run(
        [sys.executable, "-I", "-c", _PROBE],
        cwd=cwd,
        env={**os.environ, **PROBE_ENV},
        capture_output=True,
        text=True,
        check=True,
    )
    parsed: dict[str, str] = json.loads(completed.stdout)
    return parsed


# --------------------------------------------------------------------- AC1: the anchor


def test_the_repository_root_is_the_ancestor_that_declares_the_uv_workspace() -> None:
    """Fails if the anchor is moved one level in either direction.

    `EXPECTED_ROOT` is computed from this test file and the implementation computes its
    own from the package module, so the two only agree when both name the same directory.
    """
    root = repository_root()

    assert root == EXPECTED_ROOT, f"anchored at {root}, expected {EXPECTED_ROOT}"
    assert (root / "uv.lock").is_file()
    assert declares_workspace_root(root)


@pytest.mark.parametrize(
    "wrong_level",
    [
        pytest.param(EXPECTED_ROOT / "packages", id="packages"),
        pytest.param(EXPECTED_ROOT / "packages" / "core", id="packages-core"),
        pytest.param(EXPECTED_ROOT / "packages" / "core" / "stepkit_core", id="the-package"),
        pytest.param(EXPECTED_ROOT.parent, id="above-the-repository"),
    ],
)
def test_no_other_ancestor_of_the_package_can_pass_as_the_repository_root(
    wrong_level: Path,
) -> None:
    """The marker discriminates levels, so a wrong-level anchor is detectable.

    `packages/core/pyproject.toml` exists, so an anchor that merely looked for the
    nearest `pyproject.toml` would stop there -- one level too deep, and silently, since
    `packages/core/data/blobs` is a perfectly creatable directory. This asserts the
    marker the resolver actually keys on is absent at every level but one.
    """
    assert not declares_workspace_root(wrong_level)


def test_a_relative_path_is_resolved_against_the_repository_root() -> None:
    settings = load_settings({"BLOB_STORE_PATH": "./data/blobs"})

    assert settings.blob_store_path == EXPECTED_ROOT / "data" / "blobs"
    assert settings.blob_store_path.is_absolute()


def test_an_absolute_path_is_left_where_the_operator_put_it(tmp_path: Path) -> None:
    """A container sets absolute paths; anchoring one would move it off its volume.

    The resolver has no `is_absolute()` branch, because it does not need one: this test
    asserts the pathlib relationship it leans on, so a refactor that started joining the
    root on unconditionally -- say by building the path as a string -- turns it red.
    """
    elsewhere = tmp_path / "blobs"

    settings = load_settings({"BLOB_STORE_PATH": str(elsewhere)})

    assert settings.blob_store_path == elsewhere.resolve()
    assert not settings.blob_store_path.is_relative_to(EXPECTED_ROOT)


# ------------------------------------------------------- AC2: a different working dir


def test_paths_resolve_identically_from_a_working_directory_outside_the_repository(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if `repository_root()` is reverted to `Path.cwd()` or to a cwd-relative walk.

    `tmp_path` is outside the repository, so a cwd-based resolver answers with a path
    under the temporary directory and this is not a near miss -- it shares no component
    with the expected answer below the drive.
    """
    from_root = load_settings(PROBE_ENV)

    monkeypatch.chdir(tmp_path)
    from_elsewhere = load_settings(PROBE_ENV)

    assert from_elsewhere.repository_root == from_root.repository_root == EXPECTED_ROOT
    assert from_elsewhere.blob_store_path == from_root.blob_store_path
    assert from_elsewhere.vlm_fixture_path == from_root.vlm_fixture_path


def test_a_process_started_outside_the_repository_resolves_the_same_paths(
    tmp_path: Path,
) -> None:
    """AC2 proper: two interpreters, two working directories, one answer.

    Fails if `repository_root()` is reverted to `Path.cwd()`. It is the stronger half of
    the pair above because `monkeypatch.chdir` leaves an already-imported module's state
    in place -- this one pays for a real process so that nothing about the resolver can
    have been decided before the working directory was.
    """
    from_root = _run_probe(EXPECTED_ROOT)
    from_elsewhere = _run_probe(tmp_path)

    assert from_elsewhere == from_root, (
        f"settings differ by working directory:\n  {EXPECTED_ROOT}: {from_root}\n"
        f"  {tmp_path}: {from_elsewhere}"
    )
    assert from_elsewhere["root"] == str(EXPECTED_ROOT)
    assert from_elsewhere["blob_store_path"] == str(EXPECTED_ROOT / "data" / "blobs")


# ------------------------------------------------------------------- AC3: the ceiling


def test_the_ceiling_is_the_twenty_dollars_d012_names() -> None:
    assert Decimal("20.00") == MAX_HOSTED_SPEND_USD
    assert str(MAX_HOSTED_SPEND_USD) == "20.00"


def test_an_absent_cap_falls_back_to_the_ceiling() -> None:
    settings = load_settings({})

    assert settings.hosted_vlm_spend_cap_usd == MAX_HOSTED_SPEND_USD


def test_a_lower_cap_is_accepted() -> None:
    settings = load_settings({"HOSTED_VLM_SPEND_CAP_USD": "5.00"})

    assert settings.hosted_vlm_spend_cap_usd == Decimal("5.00")


def test_a_cap_equal_to_the_ceiling_is_accepted() -> None:
    """The boundary. A `>=` slip here turns the documented default into a load failure."""
    settings = load_settings({"HOSTED_VLM_SPEND_CAP_USD": "20.00"})

    assert settings.hosted_vlm_spend_cap_usd == MAX_HOSTED_SPEND_USD


def test_a_cap_of_zero_is_accepted() -> None:
    """Zero is "spend nothing", which is the safe direction and a useful CI setting."""
    settings = load_settings({"HOSTED_VLM_SPEND_CAP_USD": "0"})

    assert settings.hosted_vlm_spend_cap_usd == Decimal("0")


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("20.01", id="a-cent-over"),
        pytest.param("25", id="comfortably-over"),
        pytest.param("1000000", id="absurd"),
    ],
)
def test_a_cap_above_the_ceiling_is_refused_at_load(raw: str) -> None:
    """Fails if the comparison against `MAX_HOSTED_SPEND_USD` is removed.

    This is the whole of AC3: config may lower the ceiling and may not raise it.
    """
    with pytest.raises(SettingsError, match="HOSTED_VLM_SPEND_CAP_USD"):
        load_settings({"HOSTED_VLM_SPEND_CAP_USD": raw})


@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("", id="empty"),
        pytest.param("   ", id="whitespace"),
        pytest.param("twenty", id="words"),
        pytest.param("20 USD", id="with-a-unit"),
        pytest.param("$20", id="with-a-symbol"),
        pytest.param("-0.01", id="negative"),
        pytest.param("NaN", id="not-a-number"),
        pytest.param("sNaN", id="signalling-nan"),
        pytest.param("Infinity", id="infinity"),
    ],
)
def test_a_cap_that_is_not_a_finite_non_negative_amount_is_refused(raw: str) -> None:
    """`NaN` is the one that matters and the one a bare comparison misses.

    `Decimal("NaN") > Decimal("20.00")` is `False`, so a ceiling check written as a
    single `>` accepts it, and every later `spent < cap` comparison is then `False` too:
    the budget guard silently stops guarding. Fails if `is_finite()` is dropped.

    `NaN` and `sNaN` are the two params that turn *this* test red on their own, and they
    revert differently: `NaN` is accepted because every comparison against it is `False`,
    while `Decimal("sNaN") < 0` raises `InvalidOperation` instead of `SettingsError`, so
    the operator gets a traceback rather than the sentence telling them what to fix.

    `Infinity` is here because `is_finite()` is the check that actually refuses it --
    it is rejected at that line and never reaches the ceiling comparison -- but it is
    **green under either single revert**, which is the thing to know before deleting it.
    Drop `is_finite()` and `Infinity > Decimal("20.00")` refuses it at the ceiling; drop
    the ceiling and `is_finite()` refuses it here. Only removing both admits it. It
    therefore proves the composition and not either check, and it used to sit in
    `test_a_cap_above_the_ceiling_is_refused_at_load`, whose docstring claims each param
    fails if the ceiling comparison is removed -- which was untrue of this one. The three
    params left there do hold that claim, verified by deleting the comparison and reading
    which ids went red.
    """
    with pytest.raises(SettingsError, match="HOSTED_VLM_SPEND_CAP_USD"):
        load_settings({"HOSTED_VLM_SPEND_CAP_USD": raw})


# --------------------------------------------------------------------- AC4: Decimal


def test_the_cap_is_parsed_from_the_string_and_never_through_a_float() -> None:
    """Fails if the parse is reverted to `Decimal(float(raw))`.

    `isinstance(x, Decimal)` is green for `Decimal(0.1)`, which is
    0.1000000000000000055511151231257827021181583404541015625. The exact-value and
    `str()` assertions are the ones that can tell the two apart.
    """
    settings = load_settings({"HOSTED_VLM_SPEND_CAP_USD": "0.1"})

    assert settings.hosted_vlm_spend_cap_usd == Decimal("0.1")
    assert str(settings.hosted_vlm_spend_cap_usd) == "0.1"
    # The float literal is the whole point of this line: RUF032 forbids it everywhere
    # else precisely because it is the mistake being asserted against here.
    assert settings.hosted_vlm_spend_cap_usd != Decimal(0.1)  # noqa: RUF032


def test_the_cap_keeps_the_scale_the_operator_wrote() -> None:
    """A float round trip would render `19.99` as `19.989999999999998`."""
    settings = load_settings({"HOSTED_VLM_SPEND_CAP_USD": "19.99"})

    assert str(settings.hosted_vlm_spend_cap_usd) == "19.99"


def test_every_money_field_is_a_decimal() -> None:
    settings = load_settings({})

    assert isinstance(settings.hosted_vlm_spend_cap_usd, Decimal)
    assert isinstance(MAX_HOSTED_SPEND_USD, Decimal)


# ------------------------------------------------------------------ shape of the object


def test_settings_are_frozen() -> None:
    """A loaded setting is a decision, not a mutable scratchpad (D-023.2's shape)."""
    settings = load_settings({})

    with pytest.raises(AttributeError):
        settings.blob_store_path = Path("/tmp")  # type: ignore[misc]


def test_load_settings_reads_the_process_environment_by_default(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("HOSTED_VLM_SPEND_CAP_USD", "3.25")

    settings = load_settings()

    assert settings.hosted_vlm_spend_cap_usd == Decimal("3.25")


def test_the_settings_object_carries_no_credential_field() -> None:
    """Nothing in this module reads a secret, and nothing should start to by accident.

    `DATABASE_URL` and `ANTHROPIC_API_KEY` are in `.env.example` and are read by the
    service that needs them (P0-10, Phase 2), not by this shared module -- a connection
    string on this object would be reachable from every stage and every test fixture.

    A name list is half the rule and the weaker half: `vlm_credential`,
    `anthropic_auth`, `bearer` and `client_cert` all pass a list of six words, so the
    second assertion is the one a new field cannot dodge by being spelled differently.
    Every key this module reads is a path or an amount, so every field is a `Path` or a
    `Decimal`; a field typed `str` is where a connection string would arrive.
    """
    suspicious = [
        name
        for name in Settings.__dataclass_fields__
        if any(
            word in name
            for word in (
                "key",
                "token",
                "secret",
                "password",
                "url",
                "dsn",
                "credential",
                "auth",
                "pass",
                "bearer",
                "cert",
                "conn",
                "pwd",
            )
        )
    ]

    assert not suspicious, f"credential-shaped settings fields: {suspicious}"

    wrongly_typed = {
        name: field.type
        for name, field in Settings.__dataclass_fields__.items()
        if field.type not in ("Path", "Decimal")
    }

    assert not wrongly_typed, (
        f"settings fields that hold neither a path nor an amount: {wrongly_typed}"
    )


# ------------------------------------------ the anchor refuses what it cannot corroborate


@pytest.mark.parametrize(
    "content",
    [
        pytest.param(b"\xff\xfe", id="utf-16-bom"),
        pytest.param(b"\x00\x01\x02\x03", id="binary"),
        pytest.param(b"[tool.uv.workspace\n", id="malformed-toml"),
        pytest.param("caf\xe9 = 1\n".encode("latin-1"), id="latin-1"),
    ],
)
def test_an_unreadable_pyproject_is_not_taken_for_a_workspace_declaration(
    tmp_path: Path, content: bytes
) -> None:
    """Fails if the `except` narrows back to `(OSError, tomllib.TOMLDecodeError)`.

    `tomllib.load` reads the bytes and decodes them as UTF-8, so a UTF-16, latin-1 or
    binary `pyproject.toml` raises `UnicodeDecodeError`, which is a `ValueError` and not
    a `TOMLDecodeError`. Escaping here it propagates out of every `load_settings()` in
    the process tree as something no caller catching `SettingsError` is looking for: one
    unreadable file in one ancestor, and the service dies before producing a path or a
    cap, without the operator-readable refusal this module exists to print.
    """
    (tmp_path / "pyproject.toml").write_bytes(content)

    assert declares_workspace_root(tmp_path) is False


def _plant_workspace(directory: Path, *, lock: bool) -> None:
    """A directory declaring the uv workspace, with or without the lock beside it."""
    directory.mkdir(parents=True, exist_ok=True)
    (directory / "pyproject.toml").write_text(
        "[tool.uv.workspace]\nmembers = []\n", encoding="utf-8"
    )
    if lock:
        (directory / "uv.lock").write_text("version = 1\n", encoding="utf-8")


def _plant_module(directory: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """Point the resolver's anchor at a file inside a planted tree."""
    module = directory / "stepkit_core" / "settings.py"
    module.parent.mkdir(parents=True, exist_ok=True)
    module.touch()
    monkeypatch.setattr("stepkit_core.settings._MODULE_PATH", module)
    return module


def test_a_nearer_ancestor_declaring_a_workspace_is_not_chosen_without_the_lock(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if `repository_root()` reverts to returning the first marker it meets.

    First-match-wins makes a *wrong level* detectable and a *wrong tree* invisible: a
    `pyproject.toml` planted nearer than the genuine root silently reroots the blob store
    and the fixture directory, with no error anywhere. The real root is the one that also
    carries `uv.lock` -- the same fact the anchor probe at the top of this file asserts.
    """
    outer = tmp_path / "outer"
    nearer = outer / "packages" / "core"
    _plant_workspace(outer, lock=True)
    _plant_workspace(nearer, lock=False)
    _plant_module(nearer, monkeypatch)

    assert repository_root() == outer


def test_a_workspace_root_that_does_not_contain_this_package_is_refused(
    tmp_path: Path,
) -> None:
    """Fails if the containment half of the corroboration is dropped.

    `_MODULE_PATH` is this module's real location and `tmp_path` is nowhere above it, so
    a fully furnished workspace root there is still not *this* package's root. The probe
    points at the predicate rather than at `repository_root()` deliberately: the walk
    enumerates `_MODULE_PATH.parents`, so inside that loop containment holds by
    construction and nothing reachable through `repository_root()` can falsify it. The
    check earns its place by keeping the public predicate honest for a caller that does
    not walk parents, and this is the probe that turns it red.
    """
    _plant_workspace(tmp_path, lock=True)

    assert declares_workspace_root(tmp_path) is True
    assert is_repository_root(tmp_path) is False


def test_a_marker_without_a_lock_beside_it_is_not_a_repository_root(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if the `uv.lock` half of the corroboration is dropped."""
    _plant_module(tmp_path, monkeypatch)
    _plant_workspace(tmp_path, lock=False)

    assert is_repository_root(tmp_path) is False

    (tmp_path / "uv.lock").write_text("version = 1\n", encoding="utf-8")

    assert is_repository_root(tmp_path) is True


def test_a_package_with_no_workspace_above_it_raises_rather_than_guessing(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Fails if the raise at the end of the walk is reverted to a fallback path.

    An installed copy with no workspace above it has no anchor, and every alternative is
    silent: `parents[3]`, the filesystem root, the working directory. Each names a
    perfectly creatable directory, so the blobs are written and then not found.
    """
    _plant_module(tmp_path, monkeypatch)

    with pytest.raises(SettingsError, match="BLOB_STORE_PATH"):
        repository_root()


# ----------------------------------------------------- a path value that is not a path


@pytest.mark.parametrize("variable", ["BLOB_STORE_PATH", "VLM_FIXTURE_PATH"])
@pytest.mark.parametrize(
    "raw",
    [pytest.param("", id="empty"), pytest.param("   ", id="whitespace")],
)
def test_an_empty_path_value_is_refused_rather_than_resolving_to_the_root(
    variable: str, raw: str
) -> None:
    """Fails if the empty-value guard in `_resolve` is deleted.

    `(root / Path("")).resolve()` is `root` itself, so an empty value does not fail --
    it silently makes the repository root the blob store, and page images land beside
    `uv.lock`. This probe exists because the guard had none: the whole suite stayed green
    with those two lines removed.
    """
    with pytest.raises(SettingsError, match=variable):
        load_settings({variable: raw})


@pytest.mark.parametrize("variable", ["BLOB_STORE_PATH", "VLM_FIXTURE_PATH"])
@pytest.mark.parametrize(
    "raw",
    [
        pytest.param("./data\x00/blobs", id="embedded"),
        pytest.param("./data/blobs\x00", id="trailing"),
    ],
)
def test_a_path_value_containing_a_null_byte_is_refused_at_load(variable: str, raw: str) -> None:
    """Fails if the null-byte guard in `_resolve` is deleted.

    `(Path("C:/x") / Path("a\x00b")).resolve()` returns a path still holding the NUL
    rather than raising, so the failure is deferred to the first `open()` and arrives as
    a bare `ValueError: embedded null byte` from inside an adapter, naming neither the
    variable nor the deployment that set it.
    """
    with pytest.raises(SettingsError, match=variable):
        load_settings({variable: raw})


# ------------------------------------------ the refusal is for the operator, not the web


def test_a_settings_failure_does_not_republish_the_configured_value() -> None:
    """Fails if a refusal message starts interpolating the value it refused.

    `SettingsError` is deliberately not `user_facing`, and that marker would not help
    here anyway: `summarise_failure` *describes* the exception it stops at, so the first
    line written to `Guide.last_error` is this exception's own message either way -- and
    that column reaches an unauthenticated API response (D-017.4). The module docstring
    already says these messages are for whoever deployed the service; naming the variable
    and not its value is what encodes it.
    """
    configured = "31.41592653589793"

    with pytest.raises(SettingsError) as caught:
        load_settings({"HOSTED_VLM_SPEND_CAP_USD": configured})

    summary = summarise_failure(caught.value)

    assert "HOSTED_VLM_SPEND_CAP_USD" in summary
    assert configured not in summary

    with pytest.raises(SettingsError) as path_failure:
        load_settings({"BLOB_STORE_PATH": "./tenant-7f3a/blobs\x00"})

    path_summary = summarise_failure(path_failure.value)

    assert "BLOB_STORE_PATH" in path_summary
    assert "tenant-7f3a" not in path_summary
