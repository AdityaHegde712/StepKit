"""No code path in `stepkit_core` may reach a hosted model API (D-005, P0-15 AC3).

**What AC3 literally asks for, and why it is not what this module asserts yet.**
P0-15 AC3 says "a test asserts `HostedVlmClient` cannot be constructed when `CI=true`".
That class does not exist. Phase 0 ships no VLM at all -- `no_enrichment_stage` is a real
stage that produces nothing (D-027) -- and `HostedVlmClient` is a Phase 2 artefact named
in PLAN.md 2.2 and D-005. Writing the named test today would mean either creating the
class (Phase 2 feature work, out of scope for a CI task) or wrapping it in
`pytest.importorskip` / `try: ... except ImportError: pass`, which is the "green by
absence" defect this project has logged repeatedly -- `docs/BUGLOG.md` B-016, M2 H1, and
the `CORRELATION_KEYS` finding under P0-11. A test that passes because the thing it
guards is missing is worse than no test, because it reports coverage it does not have.

**What is asserted instead** is the property that is real today and stays true after
Phase 2 lands: no module under any of the three shipped packages imports a
hosted-inference SDK or spells a hosted provider endpoint, and the shipped configuration template selects
the fixture-replay client. That is a static check over the source, so it holds for every
code path rather than for the paths a test happens to execute, and it needs no network,
no credential and no `CI` environment variable to be meaningful.

**The handover to Phase 2 is a tripwire, not a comment.**
`test_hosted_vlm_client_does_not_exist_yet` fails the moment somebody defines that class,
and its failure message names the assertion that must replace it. AC3's named test lands
with the client it names, and this file is where it goes.

Nothing here reads `.env`; `.env.example` is the committed template and the only env file
this project's tooling ever opens.
"""

from __future__ import annotations

import ast
import re
from collections.abc import Iterator
from pathlib import Path

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
CORE_PACKAGE_DIR = REPOSITORY_ROOT / "packages" / "core" / "stepkit_core"
ENV_EXAMPLE = REPOSITORY_ROOT / ".env.example"

#: Source trees that ship. Tests are excluded on purpose: a test may legitimately name a
#: provider in a string to assert it is refused, and this module is itself an example.
SHIPPED_SOURCE_DIRS = (
    CORE_PACKAGE_DIR,
    REPOSITORY_ROOT / "apps" / "api" / "stepkit_api",
    REPOSITORY_ROOT / "worker" / "stepkit_worker",
)

#: Top-level distributions whose entire purpose is to call somebody else's model over the
#: network. Importing one from `stepkit_core` is the import that makes D-005 unenforceable,
#: because from there a call is one line away and no test can see it coming.
HOSTED_INFERENCE_SDK_ROOTS = frozenset(
    {
        "anthropic",
        "openai",
        "cohere",
        "mistralai",
        "google",  # google.generativeai / google.genai
        "vertexai",
        "replicate",
        "together",
        "groq",
        "litellm",
        "boto3",  # bedrock-runtime
        "botocore",
        "huggingface_hub",
    }
)

#: Hostnames that only ever appear in source because something is about to be called.
#: Matched case-insensitively against the raw file text, so a split string literal is the
#: only way past -- and a deliberate evasion is not the failure mode this guards against.
HOSTED_ENDPOINT_HOSTS = (
    "api.anthropic.com",
    "api.openai.com",
    "api.cohere.ai",
    "api.cohere.com",
    "api.mistral.ai",
    "generativelanguage.googleapis.com",
    "aiplatform.googleapis.com",
    "api.replicate.com",
    "api.together.xyz",
    "api.groq.com",
    "openrouter.ai",
    "api-inference.huggingface.co",
    "bedrock-runtime",
)

_HOST_PATTERN = re.compile(
    "|".join(re.escape(host) for host in HOSTED_ENDPOINT_HOSTS), re.IGNORECASE
)

#: The Phase 2 class AC3 names. Searched for as a *definition*, never imported: importing
#: it to prove it is absent is a test that cannot distinguish "absent" from "broken".
PHASE_2_HOSTED_CLIENT = "HostedVlmClient"

REPLACEMENT_TEST_NAME = "test_hosted_vlm_client_cannot_be_constructed_when_ci_is_true"


def _python_files(root: Path) -> Iterator[Path]:
    for path in sorted(root.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        yield path


def _imported_roots(source: str) -> Iterator[str]:
    """Every top-level distribution name this module imports, relative imports excluded."""
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.Import):
            for alias in node.names:
                yield alias.name.split(".")[0]
        elif isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
            yield node.module.split(".")[0]


def test_no_shipped_module_imports_a_hosted_inference_sdk() -> None:
    """No shipping package may import a hosted-model SDK anywhere (D-005).

    **This walked every tree but the one that matters** (M4 sweep, finding 3). It read
    `CORE_PACKAGE_DIR` alone while both of its siblings read `SHIPPED_SOURCE_DIRS`, and
    the composition root is `worker/stepkit_worker/stages.py` (D-027, HANDOFF section 3)
    -- the exact file a hosted client gets wired into. So `import openai` there kept this
    green, because the file was never read, *and* kept
    `test_no_shipped_module_spells_a_hosted_model_endpoint` green, because an SDK knows
    its own base URL and never spells it in the caller's source. The guard sat where it
    could not see the place it governs.

    Fails if any module under `packages/core/stepkit_core/`, `apps/api/stepkit_api/` or
    `worker/stepkit_worker/` grows `import anthropic`, `from openai import ...`,
    `import boto3` or any sibling of those. Proven by planting exactly that import in
    `worker/stepkit_worker/stages.py` and watching this go red.
    """
    offences = [
        f"{path.relative_to(REPOSITORY_ROOT).as_posix()} imports {root!r}"
        for source_dir in SHIPPED_SOURCE_DIRS
        for path in _python_files(source_dir)
        for root in _imported_roots(path.read_text(encoding="utf-8"))
        if root in HOSTED_INFERENCE_SDK_ROOTS
    ]
    assert offences == [], (
        "D-005 forbids a hosted model call from shipping source. A hosted client belongs "
        "behind the VlmClient port in Phase 2, selected by VLM_CLIENT, constructed at the "
        "composition root and never imported by the packages themselves: "
        f"{offences}"
    )


def test_no_shipped_module_spells_a_hosted_model_endpoint() -> None:
    """No hosted provider hostname appears in any shipping source file (D-005).

    The SDK check above misses a hand-rolled call through `httpx`, which the API already
    depends on. This one catches the URL such a call would have to name. Fails if any
    file under the three shipped packages gains `api.anthropic.com` or a sibling.
    """
    offences = [
        f"{path.relative_to(REPOSITORY_ROOT).as_posix()}: {match.group(0)}"
        for source_dir in SHIPPED_SOURCE_DIRS
        for path in _python_files(source_dir)
        for match in [_HOST_PATTERN.search(path.read_text(encoding="utf-8"))]
        if match is not None
    ]
    assert offences == [], (
        "A hosted model endpoint is spelled in shipping source. D-005 routes every model "
        f"call through the VlmClient port and D-012 caps hosted spend at $20: {offences}"
    )


def test_the_shipped_configuration_template_selects_the_fixture_client() -> None:
    """`.env.example` must default `VLM_CLIENT` to `fixture` (D-005).

    The template is what a contributor copies and what CI's documented configuration is
    read from. Defaulting it to `hosted` would make the first run of a fresh checkout
    reach the network, which is the thing AC3 exists to prevent. Fails if the key is
    removed, renamed, or set to anything but `fixture`.
    """
    template = ENV_EXAMPLE.read_text(encoding="utf-8")
    selected = re.search(r"^VLM_CLIENT=(\S*)\s*$", template, re.MULTILINE)
    assert selected is not None, ".env.example no longer declares VLM_CLIENT"
    assert selected.group(1) == "fixture", (
        "D-005 makes the fixture-replay client the only one the test suite may construct, "
        f"and the committed template must say so. Found VLM_CLIENT={selected.group(1)!r}"
    )


def test_hosted_vlm_client_does_not_exist_yet() -> None:
    """A tripwire that hands P0-15 AC3's named assertion to Phase 2.

    AC3 wants `HostedVlmClient` to be unconstructable when `CI=true`. The class is a
    Phase 2 artefact (PLAN.md 2.2, D-005) and nothing in Phase 0 defines it, so the named
    test would pass vacuously today. Rather than write one, this fails the moment the
    class appears -- which is exactly when the real assertion becomes writable, and this
    module is where it goes.

    Fails if any shipped module defines a class by that name.
    """
    definitions = [
        path.relative_to(REPOSITORY_ROOT).as_posix()
        for source_dir in SHIPPED_SOURCE_DIRS
        for path in _python_files(source_dir)
        for node in ast.walk(ast.parse(path.read_text(encoding="utf-8")))
        if isinstance(node, ast.ClassDef) and node.name == PHASE_2_HOSTED_CLIENT
    ]
    assert definitions == [], (
        f"{PHASE_2_HOSTED_CLIENT} now exists in {definitions}. P0-15 AC3 is no longer "
        "satisfiable by a static guard: delete this test and replace it with "
        f"`{REPLACEMENT_TEST_NAME}`, which must construct the client with CI=true in the "
        "environment and assert the constructor refuses -- and must be proven to go red "
        "when that refusal is reverted."
    )
