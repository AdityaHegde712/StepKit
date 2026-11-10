# StepKit

Turns flat-pack **PDF assembly manuals** into interactive, step-by-step guides you follow on your phone by scanning a QR code on the box.

> **Status: Phase 0 — walking skeleton, and it walks.** Upload a PDF, a worker drives it
> through five pipeline stages, and a QR code opens the result on a phone. Every stage is
> deliberately naive: layout analysis is a passthrough, segmentation assumes one page is one
> step, and no vision model is involved. Steps carry **no** instruction text — the field is
> `null` and the reader is told so, because a skeleton that invents plausible prose is worse
> than one that admits it has none. Real layout analysis lands in Phase 1, vision-model
> enrichment in Phase 2.

---

## Why this exists

Flat-pack assembly is a measurably bad experience: [one in five Europeans has argued with their
partner mid-build](https://www.galaxus.ch/en/page/italys-couples-argue-over-flatpacks-switzerlands-keep-a-cool-head-42966),
12% have injured themselves, and [54% of consumers say they would return a product simply
because it was hard to install](https://techsee.com/?p=11896). The instructions causing it are
still a PDF of wordless line drawings, designed once and never revisited.

Several companies already sell interactive assembly guides — [Assemblio](https://assemblio.com),
[Cadasio](https://visiativ.co.uk/solutions/cadasio/), [Canvas GFX Envision](https://canvasgfx.com/solution/assembly),
[Cortona3D RapidManual](https://cortona3d.com/rapidmanual). Every one of them starts from clean
CAD data. **None of them automate the path from the messy PDF a brand already has.**

That gap is the whole project. It is also the only part of this problem that is genuinely a
machine-learning problem rather than a geometry-plumbing problem.

## What it does

```
PDF manual  ->  rasterize  ->  layout analysis  ->  step segmentation
                                                          |
                                                          v
  phone  <-  QR code  <-  published version  <-  human review  <-  VLM enrichment
```

Each arrow is a separately retryable worker job. A guide reaches the public player only after a
human has reviewed and approved it.

## Architecture at a glance

| Concern | Choice | Why |
| :--- | :--- | :--- |
| Orchestration | Postgres job queue, `SELECT ... FOR UPDATE SKIP LOCKED` | Job state stays transactional with domain state, and the stack is one service lighter than Redis + Celery |
| Stage boundaries | `typing.Protocol` ports, one implementation each | Adding depth means writing a class, not restructuring |
| Idempotency | Keyed on `(guide_id, stage)` | Crash recovery, retries, and "re-run just segmentation" are all the same operation |
| Inference | Local VLM first, hosted fallback, recorded fixtures in tests | Tests cost nothing and run offline; spend is capped in code |
| Illustrations | Extracted and normalized, never generated | A generated diagram of *your* wardrobe is confidently wrong, and wrong assembly instructions injure people |

Full reasoning, including rejected alternatives, lands in `docs/adr/`.

## Quick start

Requires Docker, [uv](https://docs.astral.sh/uv/), and Node 20+.

```bash
cp .env.example .env         # then fill it in; no agent reads this file
uv sync --all-packages       # install the Python workspace (pinned to 3.12)
uv run poe dev               # start postgres, migrations, api, worker
uv run poe demo              # seed a guide and write a QR code to scan
uv run poe check             # lint, type-check, test
```

`poe demo` draws an eight-page assembly manual, pushes it through the real API, waits for
the worker to reach `DRAFTED`, and writes `data/demo/demo-qr.png`. **Scan that with a
phone on the same network and you are looking at the whole pipeline's output.**

One thing will catch you: a phone cannot resolve `localhost` — it resolves it to itself.
Set `PLAYER_BASE_URL` to this machine's LAN address in `.env` and restart the API, or the
QR code will be perfectly scannable and completely useless.

- Player: <http://localhost:8000/g/{slug}>
- API docs: <http://localhost:8000/docs>

`poe dev` does **not** create `.env` and never will. Copying a template is a thing you do
once, knowingly; a tool that does it for you is a tool that can also overwrite it.

Run `uv run poe` to list every task. Tasks live in `pyproject.toml` rather than a
Makefile, because `make` is not available on Windows and a task runner that only works
in CI is worse than none at all.

## Repository layout

```
packages/core/     Domain models, ports, adapters, pipeline, persistence
apps/api/          FastAPI: upload, guide status, player read-API
apps/web/          Next.js: review UI and the public mobile player (Phase 0: the
                   player ships from apps/api as server-rendered HTML instead -- see D-032)
tools/             Scripts a human runs: the demo seeder
worker/            Claims jobs from Postgres and runs pipeline stages
eval/              Offline evaluation harness and committed baselines
infra/             docker-compose and Dockerfiles
docs/              Architecture decisions, lessons, bug log
```

## Development notes

**Tests run against real Postgres, not SQLite.** `SKIP LOCKED` and `JSONB` do not exist in
SQLite, so a green SQLite suite would be actively misleading about the part of the system most
likely to be wrong. Integration tests spin up a throwaway container.

**No hosted model calls in tests.** The test suite may only construct the fixture-replay
client (D-005). This is held by a static guard rather than by watching the network:
`tests/test_no_hosted_model_calls.py` fails if anything under the three shipped packages
imports a hosted-inference SDK or spells a provider endpoint, and if `.env.example` stops
selecting `fixture`. A static check covers every code path, not only the ones a given run
executes.

## Continuous integration

`.github/workflows/ci.yml` runs on every push to `main` and on every pull request, in two
jobs so that one failure never hides another:

| Job | What it runs |
| :--- | :--- |
| `static` | `ruff check .`, `ruff format --check .`, `mypy` |
| `test` | the whole pytest suite, with coverage over `packages/core/stepkit_core` and a 70% floor |

Both install from `uv.lock` with `uv sync --frozen`, so CI never resolves a dependency set
nobody has, and the interpreter comes from `.python-version` rather than from the workflow.

`mypy` is invoked bare. Its `files` list lives in `pyproject.toml` and covers four source
trees plus four test suites; naming a path on the command line would silently check less
than the local run does.

There is no Postgres service container. The suite starts its own throwaway Postgres
through testcontainers, so a service container would be a second database nothing
connects to. The image version is read out of `conftest.py` at run time, which keeps CI
from becoming a third answer alongside `conftest.py` and `infra/docker-compose.yml`.

No Node job yet: `apps/web/` does not exist until P0-13. The workflow says in one place
exactly what goes there and what it needs, rather than carrying a step that passes
because there is nothing to run.

**No secrets.** No job reads one, and none is needed: tests use the fixture-replay VLM
client, and `tests/test_no_hosted_model_calls.py` statically asserts that nothing shipping
imports a hosted-inference SDK or names a provider endpoint.

### Branch protection — enable this by hand

Agents do not change repository settings. Set this once, under
**Settings → Branches → Add branch ruleset** (or classic branch protection) for `main`:

1. **Require a pull request before merging.** Approvals may stay at 0 for a solo project;
   the point is that `main` is never written to directly.
2. **Require status checks to pass**, and select both `Lint, format and types` and
   `Tests and coverage`. Tick **Require branches to be up to date before merging**.
3. **Block force pushes** to `main`, and **restrict deletions**.
4. **Require conversation resolution before merging.**
5. Leave **Allow bypass** empty, including for administrators — a protection with a
   bypass for the only contributor protects nothing.

Status checks appear in that picker only after the workflow has run at least once, so
push the branch, let CI run, then configure.

## Data and licensing

`data/` is gitignored in full and no manual PDFs are committed. IKEA assembly artwork is
copyright Inter IKEA Systems B.V.; the research datasets used for evaluation carry their own
separate terms — [IKEA-Manual](https://proceedings.neurips.cc/paper_files/paper/2022/hash/b645d1a085bcb39bece5c03703b62464-Abstract-Datasets_and_Benchmarks.html)
annotations are CC BY-NC-SA 4.0, and [IKEA Manuals at Work](https://github.com/yunongLiu1/IKEA-Manuals-at-Work)
annotations are CC-BY-4.0. Corpus files are fetched by script at runtime. Committed test
fixtures are self-authored or public domain.

Evaluation numbers, including the cases where the pipeline fails, are reported in `eval/`.
