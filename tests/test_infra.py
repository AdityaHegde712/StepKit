"""Properties of the local stack that a YAML file cannot state about itself (P0-12).

TASKS.md marks P0-12 `TDD n/a (config)`, and that is right about the red-green cycle:
there is no failing test to write first for a compose file. It is not a licence to ship
config nobody checked. Four of these assertions exist because the corresponding mistake
is silent -- a stack that comes up and is wrong is worse than one that does not come up:

* a `${VARIABLE}` compose interpolates and `.env.example` never documents becomes an
  empty string, so `DATABASE_URL` is `postgresql+asyncpg://:@postgres:5432/` and the
  failure surfaces as an authentication error nobody connects to a missing key;
* `uvicorn stepkit_api.main:create_app` without `--factory` fails at startup, because
  the module deliberately has no importable `app` (and that is the mechanism half here:
  the test asserts the absence, not just the flag);
* a relative `BLOB_STORE_PATH` is re-anchored by `stepkit_core.settings`, so the blobs
  land somewhere that is not the volume and the player shows no pictures;
* a compose file on a different Postgres major than the suite is a dialect mismatch
  (`SKIP LOCKED`, partial indexes, regex CHECK) that no test run would ever see.

**No YAML parser.** `pyyaml` is not a declared dependency of this workspace -- it is
present only transitively, through poethepoet and PyMuPDF -- and adding a dependency to
a configuration task is not a trade worth making. These read the file as text. Every
helper below therefore asserts that it *found* something before asserting anything about
it, because a hand-rolled extractor that quietly matches nothing is the green-by-absence
shape this project keeps finding (HANDOFF.md section 5).
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest

import stepkit_api.main
import stepkit_worker.__main__
from stepkit_api.routers.guides import MAX_CONCURRENT_UPLOADS
from stepkit_api.settings import MAX_UPLOAD_BYTES_DEFAULT
from stepkit_core.adapters.ingest.pdf import (
    INGEST_TIMEOUT_SECONDS,
    MAX_PDF_BYTES,
    MAX_PIXELS,
)
from stepkit_core.settings import BLOB_STORE_PATH_ENV_VAR, load_settings

REPOSITORY_ROOT = Path(__file__).resolve().parents[1]
INFRA = REPOSITORY_ROOT / "infra"
COMPOSE_PATH = INFRA / "docker-compose.yml"
API_DOCKERFILE = INFRA / "api.Dockerfile"
WORKER_DOCKERFILE = INFRA / "worker.Dockerfile"
ENV_EXAMPLE_PATH = REPOSITORY_ROOT / ".env.example"
DOCKERIGNORE_PATH = REPOSITORY_ROOT / ".dockerignore"
CONFTEST_PATH = REPOSITORY_ROOT / "conftest.py"

#: `${NAME}`, but never `$${NAME}` -- the doubled form is how compose passes a literal
#: `${NAME}` through to a shell inside the container, which is a different thing and is
#: not read from `.env` at all. The lookbehind is the whole of that distinction.
COMPOSE_INTERPOLATION = re.compile(r"(?<!\$)\$\{([A-Za-z_][A-Za-z0-9_]*)([^}]*)\}")

#: `KEY=value` at the start of a line. A commented-out key is documentation of something
#: that is not set, which is not what "documented in `.env.example`" has to mean here.
ENV_ASSIGNMENT = re.compile(r"^([A-Za-z_][A-Za-z0-9_]*)=", re.MULTILINE)

#: The paths compose hands a container. Both must be absolute; see the module docstring.
CONTAINER_PATH_KEYS = ("BLOB_STORE_PATH", "VLM_FIXTURE_PATH")


def read(path: Path) -> str:
    text = path.read_text(encoding="utf-8")
    assert text.strip(), f"{path} is empty"
    return text


def compose_text() -> str:
    return read(COMPOSE_PATH)


def compose_interpolations() -> list[tuple[str, str]]:
    """Every `${NAME<suffix>}` compose will actually substitute, as `(name, suffix)`.

    Full-line comments are dropped first. The file's own prose explains the convention
    by writing `${NAME}` out, and compose does not interpolate a comment -- counting one
    would make this extractor report a variable that is not a variable. Nothing here
    strips a *trailing* comment, deliberately: that is the conservative direction, and
    no value in the file contains a `#`.
    """
    body = "\n".join(
        line for line in compose_text().splitlines() if not line.lstrip().startswith("#")
    )
    found = COMPOSE_INTERPOLATION.findall(body)
    # `POSTGRES_PASSWORD` is interpolated twice in this file and has been since it was
    # written. If it is missing, the extractor found nothing and every assertion built
    # on it is green by absence.
    assert any(name == "POSTGRES_PASSWORD" for name, _ in found), (
        "the compose interpolation extractor matched nothing it should"
    )
    return [(str(name), str(suffix)) for name, suffix in found]


def documented_env_keys() -> frozenset[str]:
    keys = frozenset(ENV_ASSIGNMENT.findall(read(ENV_EXAMPLE_PATH)))
    # The template has carried `DATABASE_URL` since P0-01. If this extractor ever stops
    # finding it, it has stopped finding anything, and every test built on it would pass
    # for the wrong reason.
    assert "DATABASE_URL" in keys, "the .env.example extractor matched nothing it should"
    return keys


def dockerfile_instruction(text: str, keyword: str) -> str:
    """The last `KEYWORD ...` line in a Dockerfile, which is the one that takes effect."""
    found = [
        line.strip()
        for line in text.splitlines()
        if line.strip().startswith(f"{keyword} ") and not line.strip().startswith("#")
    ]
    assert found, f"no {keyword} instruction found"
    return found[-1]


def compose_value(key: str) -> str:
    """The single value compose assigns to `key`, asserting it is assigned exactly once.

    Uniqueness is the point. `BLOB_STORE_PATH` is set once, in the `x-paths` anchor that
    every service merges; a second assignment somewhere further down the file would
    override it for one service only, and a test that checked the first match would not
    notice.
    """
    pattern = re.compile(rf"^\s*{re.escape(key)}:\s*(\S+)\s*$", re.MULTILINE)
    matches = pattern.findall(compose_text())
    assert len(matches) == 1, f"{key} is assigned {len(matches)} times in the compose file"
    return str(matches[0])


# --------------------------------------------------------------------------- AC5


def test_every_variable_the_compose_file_interpolates_is_documented_in_env_example() -> None:
    """AC5: the stack's configuration surface and the committed template are one set.

    An undocumented key is not a missing comment. Compose substitutes the empty string
    for an unset variable and carries on, so the first symptom is a service that cannot
    authenticate, with nothing anywhere naming the variable that was never set.

    Fails if a `${NEW_KEY}` is added to `infra/docker-compose.yml` without a matching
    `NEW_KEY=` line in `.env.example`, or if such a line is deleted from the template.
    """
    referenced = {name for name, _ in compose_interpolations()}

    undocumented = sorted(referenced - documented_env_keys())

    assert not undocumented, (
        f"infra/docker-compose.yml interpolates {undocumented}, which .env.example does "
        "not document. Compose substitutes an empty string for an unset variable."
    )


def test_the_compose_file_carries_no_credential_of_its_own() -> None:
    """AC5: every value comes from `.env`; none has a fallback baked into the file.

    `${POSTGRES_PASSWORD:-stepkit}` is a committed password that works. It would make
    the stack start for someone with no `.env` and would therefore never be noticed --
    and the day the stack is reachable from anywhere but this machine, the password is
    in the git history of a public portfolio repository.

    Fails if any interpolation grows a `:-`, `-`, `:?` or `?` default.
    """
    with_defaults = sorted(
        f"${{{name}{suffix}}}" for name, suffix in compose_interpolations() if suffix
    )

    assert not with_defaults, (
        f"these interpolations carry a default: {with_defaults}. A default for a "
        "credential is a credential in the compose file (AC5)."
    )


def test_the_build_context_cannot_carry_a_real_env_file_into_an_image_layer() -> None:
    """A `.env` copied into a layer survives every later `rm` and ships with the image.

    `.dockerignore` is the only thing standing between a developer's `.env` and an image
    layer, because the build context is the repository root -- `uv sync --frozen` needs
    the whole workspace. The template is negated back in, since it holds placeholders and
    is what documents the keys.

    Fails if the `.env` / `.env.*` rules are removed, or if the `!.env.example` negation
    that keeps the template is dropped.
    """
    rules = [line.strip() for line in read(DOCKERIGNORE_PATH).splitlines() if line.strip()]

    assert ".env" in rules
    assert ".env.*" in rules
    assert "!.env.example" in rules
    # Order matters to Docker: a negation only takes effect after the rule it reverses.
    assert rules.index("!.env.example") > rules.index(".env.*")
    # D-010: the corpus and the blob store never enter an image either.
    assert "data/" in rules


# --------------------------------------------------------------------------- AC1


def test_the_api_container_names_the_factory_because_there_is_no_module_level_app() -> None:
    """The `--factory` flag is load-bearing, and this asserts *why*, not just that.

    `stepkit_api.main` exposes no module-level `app` on purpose: building one at import
    time would read `DATABASE_URL` during `import stepkit_api.main`. So `uvicorn
    stepkit_api.main:create_app` without `--factory` does not start -- uvicorn imports
    the attribute and finds a function where an ASGI application should be.

    Fails if `--factory` is dropped from the CMD, if the CMD stops naming `create_app`,
    or if somebody "helpfully" adds a module-level `app` to `stepkit_api.main` -- which
    would make the flag optional and the comment explaining it wrong.
    """
    cmd = dockerfile_instruction(read(API_DOCKERFILE), "CMD")

    assert "stepkit_api.main:create_app" in cmd
    assert "--factory" in cmd
    assert callable(stepkit_api.main.create_app)
    assert not hasattr(stepkit_api.main, "app"), (
        "stepkit_api.main grew a module-level `app`. That is the thing `--factory` and "
        "that module's docstring exist to prevent."
    )


def test_the_worker_container_runs_its_module_as_pid_one_so_sigterm_reaches_the_drain() -> None:
    """P0-11 AC2's drain only happens if the signal arrives at the process that handles it.

    `docker stop` sends SIGTERM to PID 1. In exec form PID 1 is Python and the handler
    `stepkit_worker.__main__.install_signal_handlers` installed runs. A shell form
    (`CMD python -m stepkit_worker`) makes `/bin/sh -c` PID 1 instead, and a shell that
    does not `exec` its child neither forwards the signal nor waits for a drain -- the
    job stays in state `claimed` until the visibility timeout expires.

    Fails if the CMD is rewritten in shell form, if an ENTRYPOINT wrapper is introduced,
    or if `SIGTERM` leaves `DRAIN_SIGNALS`.
    """
    text = read(WORKER_DOCKERFILE)
    cmd = dockerfile_instruction(text, "CMD")

    assert cmd.startswith('CMD ["python", "-m", "stepkit_worker"]'), cmd
    assert "ENTRYPOINT" not in text, (
        "an ENTRYPOINT would become PID 1 and would have to forward SIGTERM itself"
    )
    assert "SIGTERM" in {signal.name for signal in stepkit_worker.__main__.DRAIN_SIGNALS}
    # `--max-jobs` bounds one invocation; a deployment's worker is unbounded.
    assert "--max-jobs" not in cmd


# --------------------------------------------------------------------------- AC4 / D-024


@pytest.mark.parametrize("key", CONTAINER_PATH_KEYS)
def test_every_path_the_stack_passes_into_a_container_is_absolute(key: str) -> None:
    """A relative path here is re-anchored, and the blobs land off the volume.

    `stepkit_core.settings` resolves a relative path against the repository root it finds
    by walking up from its own file (D-024.1). Inside the image that root is `/app`, so
    `./data/blobs` would resolve to `/app/data/blobs` **today** and would move silently
    the moment the venv is installed anywhere else -- while the volume stays mounted
    where compose says. Naming the directory absolutely removes the coupling.

    Fails if either value in `infra/docker-compose.yml` is made relative.
    """
    value = compose_value(key)

    assert value.startswith("/"), f"{key} is {value!r}; compose must pass an absolute path"


def test_the_blob_path_compose_passes_is_the_path_the_settings_resolver_returns() -> None:
    """The mechanism half of the test above: the resolver must leave this value alone.

    Asserting `startswith('/')` only checks a spelling. This runs the real resolver over
    the real compose value and requires the output to be the input -- which is the
    property the volume mount depends on, and which a relative value breaks.

    The assertion is "the repository root is not in the answer", not string equality:
    this test runs on Windows, where `Path("/app/data/blobs").resolve()` acquires the
    current drive letter and becomes `C:/app/data/blobs`. The drive is a Windows
    artefact; what the volume mount depends on is that the *repository root was not
    prepended*, and that property is the same on both platforms.

    Fails if `BLOB_STORE_PATH` in the compose file is made relative -- the resolver then
    returns the repository root joined to it, which is not where the volume is mounted.
    """
    passed = compose_value(BLOB_STORE_PATH_ENV_VAR)

    resolved = load_settings({BLOB_STORE_PATH_ENV_VAR: passed}).blob_store_path

    assert not resolved.is_relative_to(REPOSITORY_ROOT), (
        f"{BLOB_STORE_PATH_ENV_VAR}={passed!r} was re-anchored to {resolved}; compose "
        "must pass a path the settings resolver leaves alone."
    )
    assert resolved.as_posix().endswith(passed)


def test_the_compose_postgres_is_the_major_the_test_suite_runs_against() -> None:
    """A stack on a different Postgres major than the suite is tested against nothing.

    P0-04 AC5 is explicit that the dialect is the reason the tests need a real server:
    `SELECT ... FOR UPDATE SKIP LOCKED`, partial unique indexes and regex CHECK
    constraints are version behaviour. `conftest.py` pins the image the suite runs; this
    requires the compose file to agree, rather than pinning a second literal that could
    be bumped on its own.

    Fails if either pin moves without the other, and if either is ever set to `latest`.
    """
    suite_image = re.search(r'POSTGRES_IMAGE = "([^"]+)"', read(CONFTEST_PATH))
    assert suite_image, "conftest.py no longer declares POSTGRES_IMAGE"
    compose_image = re.search(r"^\s*image: (postgres:\S+)$", compose_text(), re.MULTILINE)
    assert compose_image, "the compose file no longer declares a postgres image"

    assert compose_image.group(1) == suite_image.group(1)
    assert not compose_image.group(1).endswith(":latest")


def test_the_profiled_web_service_cannot_block_the_default_stack() -> None:
    """`docker compose up` must not need `apps/web/`, which P0-13 has not created yet.

    The `web` service is behind a profile for exactly that reason. The hazard the profile
    does not cover is a `depends_on: web` somewhere in the default set, which compose
    resolves whatever the profiles say -- so the default `up` would try to build a
    context with no source in it.

    Fails if `profiles` is removed from `web`, or if any service declares a dependency on
    it.
    """
    text = compose_text()

    assert re.search(r'^\s*profiles: \["web"\]$', text, re.MULTILINE), (
        "the web service lost its profile; `docker compose up` now needs apps/web/"
    )
    assert not re.search(r"^\s*web:\s*\n\s*condition:", text, re.MULTILINE), (
        "a service in the default profile depends on `web`"
    )


# --------------------------------------------------------------------------- M3 H2 / M1


#: What `docker stop` must allow beyond the ingest stage's own wall clock.
#:
#: `INGEST_TIMEOUT_SECONDS` is an `asyncio.timeout` around work that runs in a thread,
#: and a timeout cannot interrupt a `to_thread` call that is already inside PyMuPDF --
#: it fires when control comes back. `MAX_PIXELS` permits a 40 Mpx page, so one page's
#: render is the overrun, and the stage's commit, the fenced `complete` and the loop's
#: final log line follow it. 40s of render plus 20s of commit is the margin; 120 + 60
#: is the 180s the compose file carries.
DRAIN_MARGIN_SECONDS = 60.0

#: Services whose port may be published on every interface, each for a stated reason.
#: `api` is scanned from a phone on the LAN (P0-14) and `web` is the player that phone
#: loads; everything else is a host-tooling convenience and belongs on loopback.
PUBLICLY_BOUND_SERVICES = frozenset({"api", "web"})

#: `- "<publish spec>"` under a service's `ports:` key.
COMPOSE_PORT = re.compile(r'^      - "([^"]+)"\s*$')

#: A service name at the one indent compose gives them.
COMPOSE_SERVICE = re.compile(r"^  ([A-Za-z_][A-Za-z0-9_-]*):\s*$")


def published_ports() -> list[tuple[str, str]]:
    """Every `(service, publish spec)` the compose file publishes to the host.

    Text, not YAML, for the reason the module docstring gives. The extractor asserts it
    found the two mappings this file has always carried before returning, because a
    hand-rolled parser that quietly matches nothing is the green-by-absence shape this
    project keeps finding.
    """
    service = ""
    in_ports = False
    found: list[tuple[str, str]] = []
    for line in compose_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        header = COMPOSE_SERVICE.match(line)
        if header:
            service, in_ports = header.group(1), False
            continue
        if re.match(r"^    [A-Za-z_]", line):
            in_ports = line.strip() == "ports:"
            continue
        entry = COMPOSE_PORT.match(line)
        if in_ports and entry:
            found.append((service, entry.group(1)))
    services = {name for name, _ in found}
    assert {"postgres", "api"} <= services, (
        f"the compose port extractor found {sorted(services)}; it has stopped finding "
        "mappings this file has always carried"
    )
    return found


def test_the_workers_stop_grace_exceeds_the_slowest_stage_it_may_be_draining() -> None:
    """One number, two files, and the uploader decides which of them is right.

    `worker/stepkit_worker/loop.py` states that a drain finishes the job in flight, so
    its worst case *is* the slowest stage's bound -- `INGEST_TIMEOUT_SECONDS`. The
    compose file sets how long `docker stop` waits before SIGKILL. At 60s against 120s
    those two disagreed by a factor of two, and nothing in the suite related them, which
    is exactly why they drifted: a 35 KB 200-page PDF (every D-021 bound satisfied) made
    the stop hit the wall, the worker was killed, and a job was left `claimed` with the
    guide frozen and no error recorded anywhere -- the outcome `loop.py` calls the worst
    failure shape this project has, arriving through the door that claims to prevent it.

    Fails if `stop_grace_period` is lowered, or if `INGEST_TIMEOUT_SECONDS` is raised,
    without the other moving with it.
    """
    declared = re.search(r"^\s*stop_grace_period:\s*(\d+)s\s*$", compose_text(), re.MULTILINE)
    assert declared, "the compose file no longer declares stop_grace_period for the worker"

    grace = float(declared.group(1))

    assert grace >= INGEST_TIMEOUT_SECONDS + DRAIN_MARGIN_SECONDS, (
        f"stop_grace_period is {grace:.0f}s and the ingest stage may run for "
        f"{INGEST_TIMEOUT_SECONDS:.0f}s. A drain that is SIGKILLed leaves the job it "
        "claimed in state `claimed` until the visibility timeout expires."
    )


def test_no_service_but_the_api_and_the_player_is_published_on_every_interface() -> None:
    """A publish spec with no host address is open to the whole network the host is on.

    `- "5432:5432"` binds `0.0.0.0`, and this port was observed open on the machine's LAN
    address: every guide, every page key and every job row behind one password, reachable
    from any host on a cafe, hotel or shared-office network. The stated requirement is
    only that `poe test` and alembic reach the database *from the host*, which
    `127.0.0.1:5432:5432` satisfies exactly.

    `api` and `web` are exempt by name and not by accident -- P0-14 needs a phone on the
    LAN to reach them.

    Fails if a bind address is dropped from any other service's mapping, or if a new
    service publishes a port without one.
    """
    exposed = sorted(
        f"{service}: {mapping}"
        for service, mapping in published_ports()
        if service not in PUBLICLY_BOUND_SERVICES and not mapping.startswith("127.0.0.1:")
    )

    assert not exposed, (
        f"these mappings publish on every interface: {exposed}. Only "
        f"{sorted(PUBLICLY_BOUND_SERVICES)} are reached from another device."
    )


# --------------------------------------------------------------------------- M3 / D-012


#: What one container holds before it does any work, measured on the running stack with
#: `docker stats --no-stream` immediately after `up --force-recreate`: `stepkit-api-1
#: 156.2MiB`, `stepkit-worker-1 151.4MiB`. Rounded up to 256 MiB, because what this has
#: to cover is "the interpreter, the venv and onnxruntime's resident footprint plus some
#: slack", and a headroom figure tighter than the thing it covers is a ceiling that
#: fires on the first legitimate request.
RESIDENT_BASELINE_BYTES = 256 * 1024 * 1024

#: `fitz.Pixmap` over `csRGB` with no alpha, which is what `_render_page` asks for. The
#: samples buffer is the dominant allocation in a render, and `MAX_PIXELS` is the only
#: thing bounding it.
BYTES_PER_RGB_PIXEL = 3

#: `512m`, `1g`, `1073741824`. Compose accepts all three spellings for `mem_limit`.
MEMORY_SUFFIXES = {"b": 1, "k": 1024, "m": 1024**2, "g": 1024**3}


def parse_memory(value: str) -> int:
    """`512m` as a byte count, refusing a spelling this parser does not understand.

    The refusal matters more than the arithmetic. A parser that returned 0 for a
    spelling it could not read would make every assertion below fail loudly, which is
    the safe direction -- but one that fell back to a large number would make them pass,
    and that is the green-by-absence shape this module's docstring is about.
    """
    text = value.strip().strip("\"'").lower()
    if text.isdigit():
        return int(text)
    number, suffix = text[:-1], text[-1:]
    assert number.isdigit() and suffix in MEMORY_SUFFIXES, f"unparsable memory value {value!r}"
    return int(number) * MEMORY_SUFFIXES[suffix]


def service_keys() -> dict[str, dict[str, str]]:
    """Every `service -> {key: value}` the compose file sets at a service's own indent.

    Text, not YAML, for the reason the module docstring gives. Nested mappings (`build`,
    `environment`, `healthcheck`) sit two indents deeper and are skipped by the pattern,
    so what comes back is exactly the per-service scalars -- which is what every
    assertion below reads. The extractor asserts it found a key this file has carried
    since P0-11 before returning anything.
    """
    service = ""
    found: dict[str, dict[str, str]] = {}
    for line in compose_text().splitlines():
        if line.lstrip().startswith("#"):
            continue
        header = COMPOSE_SERVICE.match(line)
        if header:
            service = header.group(1)
            found.setdefault(service, {})
            continue
        scalar = re.match(r"^    ([a-z_]+):\s*(\S.*?)\s*$", line)
        if service and scalar:
            found[service][scalar.group(1)] = scalar.group(2)
    assert found.get("worker", {}).get("stop_grace_period") == "180s", (
        "the per-service scalar extractor has stopped finding keys this file carries"
    )
    return found


def test_the_api_memory_ceiling_covers_every_upload_it_admits_at_once() -> None:
    """`guides.py` sizes `MAX_CONCURRENT_UPLOADS` against a container limit; this is it.

    That module justifies four slots as "~200 MiB of worst-case resident bytes, which
    fits inside the 512 MiB a free-tier container gets (D-012)". Compose granted no
    limit at all -- `docker inspect` reported `mem=0` -- so the sizing argument was made
    against a bound that did not exist in the deployment that shipped, and a runaway
    renderer took the host rather than the container.

    The doubling is `await upload.read()` holding the body while `blobs.put` holds it
    again; the baseline is measured, not guessed (see `RESIDENT_BASELINE_BYTES`).

    Fails if `mem_limit` is lowered or removed from `api`, **and** if
    `MAX_CONCURRENT_UPLOADS` or `MAX_UPLOAD_BYTES_DEFAULT` is raised without it moving --
    which is the half a bare "mem_limit is set" assertion would stay green for.
    """
    limit = parse_memory(service_keys()["api"]["mem_limit"])

    admitted = MAX_CONCURRENT_UPLOADS * 2 * MAX_UPLOAD_BYTES_DEFAULT

    assert limit >= admitted + RESIDENT_BASELINE_BYTES, (
        f"api mem_limit is {limit / 1024**2:.0f} MiB. {MAX_CONCURRENT_UPLOADS} "
        f"concurrent uploads of {MAX_UPLOAD_BYTES_DEFAULT / 1024**2:.0f} MiB are held "
        f"twice each ({admitted / 1024**2:.0f} MiB) on top of a measured "
        f"{RESIDENT_BASELINE_BYTES / 1024**2:.0f} MiB resident baseline."
    )


def test_the_worker_memory_ceiling_covers_the_largest_page_its_own_bounds_admit() -> None:
    """The worker's worst case is a render, not a request body, and it is the larger one.

    `MAX_PDF_BYTES` stays resident for the whole ingest (D-021.1 checks it the moment
    the source is fetched) while `MAX_PIXELS` permits a 40 Mpx page, whose RGB samples
    buffer MuPDF allocates inside a thread. Those two constants are the only things
    bounding a worker's resident bytes, so they are what its ceiling has to cover.

    Fails if `mem_limit` is lowered or removed from `worker`, and if `MAX_PIXELS` or
    `MAX_PDF_BYTES` is raised without it moving.
    """
    limit = parse_memory(service_keys()["worker"]["mem_limit"])

    render = MAX_PDF_BYTES + MAX_PIXELS * BYTES_PER_RGB_PIXEL

    assert limit >= render + RESIDENT_BASELINE_BYTES, (
        f"worker mem_limit is {limit / 1024**2:.0f} MiB. One page at MAX_PIXELS is "
        f"{MAX_PIXELS * BYTES_PER_RGB_PIXEL / 1024**2:.0f} MiB of samples beside a "
        f"{MAX_PDF_BYTES / 1024**2:.0f} MiB source, on a measured "
        f"{RESIDENT_BASELINE_BYTES / 1024**2:.0f} MiB resident baseline."
    )


@pytest.mark.parametrize("service", ["api", "worker"])
def test_the_python_services_drop_every_capability_and_cannot_regain_one(service: str) -> None:
    """`docker inspect` reported `CapDrop=<none> SecurityOpt=<none>` on both.

    Non-root (`USER stepkit` in both Dockerfiles) held, and nothing else did: the
    containers kept the default capability set and could regain privilege through a
    setuid binary in the base image. Neither process calls a privileged syscall -- one
    binds 8000 as a non-root user inside its own network namespace, the other opens a
    socket to Postgres and writes a volume.

    Fails if either key is removed from either service, or if `cap_drop` is narrowed to
    anything other than everything.
    """
    keys = service_keys()[service]

    assert keys.get("cap_drop") == '["ALL"]', keys.get("cap_drop")
    assert keys.get("security_opt") == '["no-new-privileges:true"]', keys.get("security_opt")


@pytest.mark.parametrize("service", ["api", "worker"])
def test_a_writable_root_is_not_how_either_service_gets_its_scratch_space(service: str) -> None:
    """`read_only: true` is only safe because the two things that write have somewhere.

    Starlette rolls a multipart file part over to `tempfile.gettempdir()` above 1 MiB
    and MuPDF wants scratch, so `/tmp` must be a tmpfs; the worker writes page images to
    `/app/data/blobs`, which is a named volume and stays writable through a read-only
    root. Asserting `read_only` on its own would be asserting a setting that breaks
    uploads.

    Fails if `read_only` is dropped, and if `tmpfs` is dropped while it stays -- which is
    the combination that comes up healthy and then 500s on the first upload.
    """
    keys = service_keys()[service]

    assert keys.get("read_only") == "true", keys.get("read_only")
    assert keys.get("tmpfs") == '["/tmp"]', keys.get("tmpfs")
    # Measured task count at idle is 132 on both containers, so a 256 ceiling is 1.9x
    # the steady state and would be reached by ordinary burst traffic.
    assert int(keys["pids_limit"]) >= 256, keys.get("pids_limit")


def test_the_database_is_deliberately_left_without_a_memory_ceiling() -> None:
    """The one service that must not get one, asserted so it is a decision not a gap.

    `shared_buffers`, `work_mem` and `maintenance_work_mem` are all at their defaults
    here. A ceiling the server was not tuned for does not make a query fail, it makes
    the OOM killer take the postmaster mid-transaction -- a worse failure than none.

    Fails if somebody tidies this up by giving every service the same block.
    """
    assert "mem_limit" not in service_keys()["postgres"], (
        "postgres has acquired a mem_limit. See this test's docstring before removing it."
    )
