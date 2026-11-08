"""The `.env` exclusion must bind everywhere in the context, not only at its root (M3 L1).

`.dockerignore` claims a hard stop: a real `.env` must not enter an image layer, where it
survives every later deletion and is readable by anyone who can pull the image. The
patterns that claimed it were `.env` and `.env.*`, and a `.dockerignore` pattern is
matched against the whole context-relative path -- so they bound at the repository root
and nowhere else. The build context *is* the repository root, so an `apps/api/.env`
dropped beside that service's `pyproject.toml` shipped.

**Why this builds rather than greps.** A test that reads the file and asserts the string
`**/.env` is in it proves that somebody typed a pattern, not that Docker binds it. The
matcher is Docker's, the semantics of `**` are Docker's, and the only way to assert
against them is to hand Docker a context and look at what came out. `--output
type=local` writes the resulting filesystem to a directory, so `FROM scratch` plus one
`COPY` is the whole image and no base layer is pulled.

The `.env` files this creates are two placeholder lines in pytest's `tmp_path`. Nothing
here reads, writes or goes near the repository's own `.env`.
"""

from __future__ import annotations

import shutil
import subprocess
from pathlib import Path

import pytest

pytestmark = pytest.mark.integration

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
DOCKERIGNORE_PATH = REPOSITORY_ROOT / ".dockerignore"

#: Not a secret, and never one: this is the shape of a key assignment, so the file is
#: recognisably an env file to a reader of the test and to nothing else.
PLACEHOLDER = "PLACEHOLDER=not-a-secret\n"

#: Where a developer's `.env` plausibly lands: beside the service it configures. This is
#: the path that was demonstrated to reach the layer.
NESTED = Path("apps") / "api"

BUILD_TIMEOUT_SECONDS = 180


def _docker() -> str:
    executable = shutil.which("docker")
    assert executable, (
        "docker is not on PATH. This assertion is about Docker's own matcher, so there "
        "is nothing to fall back to: a grep over the pattern text is what it replaces."
    )
    return executable


def test_a_nested_env_file_cannot_enter_a_build_layer(tmp_path: Path) -> None:
    """A `.env` anywhere in the context is excluded; both `.env.example` templates stay.

    The context is built from the repository's **real** `.dockerignore`, so this fails
    the moment that file's rules stop binding below the root.

    This test fails if the `**/.env` and `**/.env.*` rules are removed and only the
    root-anchored `.env` / `.env.*` are left: `apps/api/.env` is then copied into the
    layer, which is what was observed before the fix.
    """
    context = tmp_path / "context"
    (context / NESTED).mkdir(parents=True)
    output = tmp_path / "layer"

    (context / ".dockerignore").write_text(
        DOCKERIGNORE_PATH.read_text(encoding="utf-8"), encoding="utf-8", newline="\n"
    )
    (context / "Dockerfile").write_text("FROM scratch\nCOPY . /\n", encoding="utf-8", newline="\n")
    (context / ".env").write_text(PLACEHOLDER, encoding="utf-8", newline="\n")
    (context / ".env.example").write_text(PLACEHOLDER, encoding="utf-8", newline="\n")
    (context / NESTED / ".env").write_text(PLACEHOLDER, encoding="utf-8", newline="\n")
    (context / NESTED / ".env.example").write_text(PLACEHOLDER, encoding="utf-8", newline="\n")
    # The arrangement has to be able to fail: if the writes above landed somewhere else,
    # every assertion below would be green over an empty layer.
    assert (context / NESTED / ".env").is_file()

    # Fixed argv, no shell, and every path is pytest's own `tmp_path`.
    built = subprocess.run(
        [
            _docker(),
            "build",
            "--file",
            "Dockerfile",
            "--output",
            f"type=local,dest={output}",
            ".",
        ],
        cwd=context,
        capture_output=True,
        text=True,
        timeout=BUILD_TIMEOUT_SECONDS,
        check=False,
    )
    assert built.returncode == 0, f"the probe build failed:\n{built.stderr}"

    shipped = sorted(path.relative_to(output).as_posix() for path in output.rglob(".env*"))

    assert shipped == [".env.example", f"{NESTED.as_posix()}/.env.example"], (
        f"the layer carries {shipped}. A `.env` that reaches a layer survives every "
        "later deletion and ships with the image."
    )
