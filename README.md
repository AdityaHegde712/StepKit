# StepKit

Turns flat-pack **PDF assembly manuals** into interactive, step-by-step guides you follow on your phone by scanning a QR code on the box.

> **Status: Phase 0 — walking skeleton.** The pipeline runs end to end, but every stage is
> deliberately naive. Layout analysis is a passthrough, segmentation assumes one page is one
> step, and no vision model is involved yet. Instruction text is the literal placeholder
> `[not yet enriched]`, because a skeleton that invents plausible prose is worse than one that
> admits it has none. Real layout analysis lands in Phase 1, vision-model enrichment in Phase 2.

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
uv run poe dev               # start postgres, api, worker, web
uv run poe check             # lint, type-check, test
```

- API docs: <http://localhost:8000/docs>
- Web: <http://localhost:3000>

Run `uv run poe` to list every task. Tasks live in `pyproject.toml` rather than a
Makefile, because `make` is not available on Windows and a task runner that only works
in CI is worse than none at all.

## Repository layout

```
packages/core/     Domain models, ports, adapters, pipeline, persistence
apps/api/          FastAPI: upload, guide status, player read-API
apps/web/          Next.js: review UI and the public mobile player
worker/            Claims jobs from Postgres and runs pipeline stages
eval/              Offline evaluation harness and committed baselines
infra/             docker-compose and Dockerfiles
docs/              Architecture decisions, lessons, bug log
```

## Development notes

**Tests run against real Postgres, not SQLite.** `SKIP LOCKED` and `JSONB` do not exist in
SQLite, so a green SQLite suite would be actively misleading about the part of the system most
likely to be wrong. Integration tests spin up a throwaway container.

**No hosted model calls in tests.** The test suite may only construct the fixture-replay client;
CI fails if it ever reaches the network.

## Data and licensing

`data/` is gitignored in full and no manual PDFs are committed. IKEA assembly artwork is
copyright Inter IKEA Systems B.V.; the research datasets used for evaluation carry their own
separate terms — [IKEA-Manual](https://proceedings.neurips.cc/paper_files/paper/2022/hash/b645d1a085bcb39bece5c03703b62464-Abstract-Datasets_and_Benchmarks.html)
annotations are CC BY-NC-SA 4.0, and [IKEA Manuals at Work](https://github.com/yunongLiu1/IKEA-Manuals-at-Work)
annotations are CC-BY-4.0. Corpus files are fetched by script at runtime. Committed test
fixtures are self-authored or public domain.

Evaluation numbers, including the cases where the pipeline fails, are reported in `eval/`.
