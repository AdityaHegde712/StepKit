# StepKit — Handoff

Rewritten 2026-11-10, after an overnight autonomous run. Read this, then
`.agent-tasks/PLAN.md`, `DECISIONS.md`, `TASKS.md`, and `docs/BUGLOG.md` before touching
code. Those four are gitignored by the owner's deliberate choice — do not commit them, do
not "fix" the ignore.

---

## 1. There is a working demo, and Phase 0 is complete. Start here.

**Scan `data/demo/demo-qr.png` with a phone on the same Wi-Fi**, or regenerate everything
with `uv run poe demo`. It opens an eight-step assembly guide with real page images,
swipe and arrow navigation, dark mode, and `?step=N` deep links.

**There are two players and both work.** The QR code points at the first one.

| | | |
| :--- | :--- | :--- |
| FastAPI, server-rendered HTML | `:8000/g/{slug}` | what QR codes resolve to |
| Next.js 15 (P0-13b) | `:3000/g/{slug}` | behind the `web` compose profile |

Picking one is a one-line change to `PLAYER_PATH_TEMPLATE` plus the `player_base_url`
alias, and deleting the loser costs nothing else. **This is deliberately left to you** --
the Next.js player is the better artifact (real pinch and double-tap zoom, proven back
button), the HTML player is one file with no Node toolchain. Neither is wrong.

| | |
| :--- | :--- |
| Demo guide | slug `s94m50ubgg7sdozu`, id `8e9eb7ea-69f0-4628-a3c8-3408d48db8e0` |
| Source | `sk204-manual.pdf`, 8 pages, generated in-process by `scratchpad/demo_manual.py` (D-010 forbids committing a manual) |
| Verified | real Chromium at 390×844 against the LAN address: images load (`naturalWidth > 0`), zero horizontal overflow, `?step=4` lands on step 4 |

If the stack is down:

```
docker compose --env-file <a copy of .env.example> -f infra/docker-compose.yml up -d
```

**Set `PLAYER_BASE_URL` to this machine's LAN address or the QR encodes `localhost`,**
which a phone resolves to itself. **There is still no `.env` and nothing may create one** —
`poe dev-env` refuses by the owner's ruling of 2026-11-07. Use `--force-recreate` when
rebuilding: a plain `up --build` was observed printing `Built` and then leaving the old
code running.

---

## 2. What this is

StepKit ingests PDF flat-pack assembly manuals and emits structured, interactive,
step-by-step guides served to a phone by QR code.

**Locked scope:** pipeline-as-a-service + human review UI + mobile player. **No auth, no
billing, no multi-tenancy** — deliberate (D-001), so never report their absence as a
defect. PDF only in v1; CAD dropped. Illustrations are **extracted and normalised, never
generated** (D-003). Under **$20 total** hosted spend, $0/month recurring (D-012).

**Who it is for:** the owner is a junior developer building a GitHub portfolio artifact.
Stated priority, verbatim: *"demonstrability followed by iterating for technical depth"*
and *"for me to learn good patterns and anti-patterns in designing such applications."*
They have asked explicitly for **rigorous, unsparing criticism over false reassurance.**

---

## 3. Where the work stands

```
8d43307  fix(security): bound the routes a stranger reads from, stop logging the slug
b86471b  ci: run lint, types and the whole suite on every push
1edbe23  feat(api): point the QR at the page, and name an origin a phone can reach
1da99e9  feat(api): render the guide a scan opens, and serve the pictures on it
ffcfd00  fix(security): remediate the M3 sweep -- two highs, both anonymous and cheap
8658810  feat(api): issue a QR code that a phone can actually scan
c3cb20e  docs(lessons): record L-005
031dad3  feat(infra): start the whole pipeline with one command
b96bae5  feat(worker): claim, run and drain a stage without ever dropping a job
```

`uv run poe check` is green at **838 passed, 2 skipped**. Working tree is clean.

| Milestone | Tasks | State |
| :--- | :--- | :--- |
| M0 Contracts | P0-01..03 | **closed** |
| M1 Persistence & orchestration | P0-04..06 | **closed** |
| M2 Pipeline stages | P0-07..09 | **closed** |
| M3 Service surface | P0-02a, P0-10..12 | **closed** — INTEGRATION, SEC run; 2 Highs remediated |
| M4 Client & CI | P0-13..15 | **closed** — SEC run, 1 High + 3 Mediums remediated |
| P0-13b Next.js player | — | **done** — 11 Playwright probes, 12 planted reverts |

**P0-16 (test reorganisation) is cut from Phase 0** and moves to Phase 5 — the owner
deferred it so files are not moved while findings are open, and findings are still open.

**Phase 0 is complete.** Every remaining item in §5 needs a decision from you, a new
dependency, or an API key — which is why the overnight run stopped where it did rather
than inventing work.

---

## 4. The decision to check first

**The player ships as server-rendered HTML from the FastAPI service, not as Next.js.**
A deliberate deviation from **D-009**, taken under the owner's explicit overnight
authority, recorded as **D-032**.

The reasoning is `docs/LESSONS.md` **L-005**, which is the owner's own correction and the
most important thing written this week: *a walking skeleton is defined by reaching both
ends, not by being small.* Phase 0 had been planned bottom-up by layer, so nothing was
demonstrable until commit 20 of 20 on day 9 — which does not merely delay a walking
skeleton, it contradicts the pattern. Shipping a new Node toolchain overnight, with an
`infra/web.Dockerfile` that had never once been built, risked a morning with nothing
working.

**Nothing about D-009 was deleted.** `apps/web/` is still the planned home, the Dockerfile
still ships behind the `web` compose profile, and the work is carried forward verbatim as
**P0-13b**. The HTML player is self-contained in `apps/api/stepkit_api/player_html.py` and
`routers/page.py`; deleting it costs nothing else.

`PLAYER_PATH_TEMPLATE` is now `/g/{slug}`, the path PLAN 2.4 always named.
`/player/{slug}` is untouched and still serves JSON beside it.

---

## 5. Open items that need the owner, not an agent

1. **M4 — the user-facing error branch is still a denylist.** `_headline` publishes
   `str(exc)` through the denylist B-016 proved blind. **Latent, not live**: every current
   user-facing message is a module constant interpolating only ordinals and counts, and
   two sweeps confirmed it. But the only thing standing between an anonymous reader and
   the next leak is that five authors each happened to write a constant. One natural
   `UnprocessablePdf(f"page {n}: {exc}")` reopens the High that published the DB host,
   port, live SQL and another uploader's bound parameters — and **no test turns red.**
   Fixing it means changing `stepkit_core.errors`, locked under D-021.3.
2. **H1/B-019 residuals — bounded, not closed.** An uploader sending at or above the
   128 KiB/s floor still occupies all four upload slots; sixteen slow readers still
   occupy the whole read surface. With no auth, nothing distinguishes them from real
   users. Needs admission control or a reverse proxy, not a wider semaphore.
3. **The coverage gate is decorative** — 98.5% actual on `packages/core` against a 70%
   floor. Left alone deliberately: a floor just under today's number fails every honest
   refactor. The right number depends on Phase 1 churn.
4. **`.github/dependabot.yml` vs `pip-audit`** — still unanswered from the last handoff.
   It also gates SHA-pinning the CI actions, which are currently on mutable major tags.
5. **Blob scoping (M4 Low).** `/blobs/{key}` serves any key in the store, including the
   original uploaded PDF at `sha256(file)`. Not enumerable at 256 bits, but it is a
   document-possession oracle. Fix is one indexed lookup against `pages.image_blob_key`;
   deferred overnight only because it changes what the demo can fetch.
6. **Slug and guide id are interchangeable** (`/player/{slug}` returns `guide_id`;
   `/guides/{id}/qr.png` returns the slug), so D-026's withholding of `public_slug` from
   the status route now buys nothing. Dropping `guide_id` from `GuideDocument` touches a
   locked domain seam.

---

## 6. Known gaps in what shipped

- **Swipe is implemented but asserted by nothing.** Touch handlers exist (48 px
  threshold, horizontal-dominant); Playwright drives buttons and arrow keys only.
  Unverified on real glass.
- **Zoom is the browser's.** `touch-action: pinch-zoom` and no custom engine, on purpose.
- **CI has never executed on GitHub.** The 6-minute budget is a projection from a Windows
  laptop. The likeliest first failure is `tests/test_dockerignore_binding.py`, which runs
  a real `docker build` on the runner.
- **The worker image predates the last `packages/core` change.** `path_for` is additive
  and the worker never calls it; it picks it up on the next build.
- **`blobs.py` has two serving branches** and the non-local one is dead in production.
  Deliberate — the alternative was widening the locked `BlobStore` port with a `path_for`
  that an R2 implementation would have to lie about.

---

## 7. How this project is run

The owner invokes the `project-orchestrator` skill. You are the Engineering Manager: you
interview, decompose, delegate to subagents, enforce gates, integrate and teach. **You do
not write feature code yourself.**

- **Autonomous execution.** Do not ask for approval per task. Keep going unless a genuine
  blocker, a hard stop, or a learning moment arrives.
- **Review at milestones, not per task.** `INTEGRATION` → `REVIEW` → `SEC` run at the
  milestone boundary. `TDD` and `RUN` stay per task.
- **Debriefs are one batched session with ONE low-level-design theme.** No sequential
  quiz, no questions about individual lines of code.
- **BUGLOG scope is narrow.** `docs/BUGLOG.md` takes **behavioural defects observed during
  working-run verification or reported by the owner** — nothing else. Internal TDD
  iterations, type errors and toolchain problems are excluded.
- **Output style.** Terse. Bulleted. Plain language. No apologies, no preamble, no
  narrating routine state-file maintenance.

### Dispatch discipline

Every subagent prompt must carry: the acceptance criteria verbatim; the binding DECISIONS
entries; "follow the test-driven-development skill, write the failing test first"; the
BUGLOG scope rule; and "never touch `.env`, escalate rather than improvise on the
hard-stop list." Subagents are stateless.

**Verify every claim a subagent makes against source.** Run `poe check` yourself; never
take a pasted summary as evidence. This has caught a Critical, a dropped finding, several
tests that did not prove what they claimed, and — this week — a prescribed fix of mine
that was measurably wrong.

### Commit discipline

One commit per task, after its gates pass. Conventional Commits, imperative subject under
72 chars, body explaining **why**. The git log is the project's narrative.

Attribution lines for every commit:

```
Co-Authored-By: Claude Opus 5 <noreply@anthropic.com>
Claude-Session: <the session URL from the system reminder>
```

### Hard stops — escalate, never act

1. **Secrets.** Never read, edit, search or create `.env`. `.env.example` only.
2. **Money and external provisioning.** Paid tiers, cloud resources, live deploys, API
   keys of any kind.
3. **Destructive and remote ops.** Migrations against real data, DB drops, force-push,
   branch deletion, `rm -rf` outside scratch, pushing to remote `main`.
4. **Dependency and architecture shifts.** A new dependency, or deviating from a locked
   DECISIONS entry.

Also: never run a process over 60 s synchronously — launch detached with a log.

### Test immutability (Directive 4)

Test assertions are an immutable behavioural contract. Subagents must **never** modify,
weaken or delete an existing assertion without explicit written permission in the brief.
Exceptions granted so far, each because the assertion **encoded the defect** or because a
guard was working as designed:

- M1's C2, P0-10's SEC6 and SEC1/SEC2 (see git history).
- `test_an_exception_outside_the_stage_does_not_stop_the_loop` — asserted an outcome
  impossible under its own setup.
- `test_the_openapi_schema_generates_and_describes_every_route` — a standing exception.
  It is an exhaustive route census that must gain each new path. That is the guard
  working, not a weakening.

---

## 8. The thing that keeps going wrong

**Read this before reviewing anything.** It is the single most valuable fact in this
handoff, and the owner's main learning thread.

Across eight audits, one defect class accounts for most findings: **we assert that the
right thing happened, rather than that the mechanism we built is what made it happen.**

Recent instances, each caught by *planting* rather than reasoning:

- **P0-11's `CORRELATION_KEYS`** — the assertion read the constant it was testing, so
  shrinking the constant shrank both sides and no removal could fail it. Caught before
  shipping.
- **The H1 idle bound and outer deadline** — two mechanisms that can each answer the same
  request, so whichever survived answered and neither probe could tell which guard it was
  testing. **Redundant mechanisms make each other's tests vacuous.**
- **The QR path guard** — built its set of served routes from one router, so it was blind
  to exactly the flip it existed to police.
- **The hosted-SDK guard** — scanned `packages/core` only while its two siblings scanned
  all three packages, leaving `worker/stepkit_worker/stages.py` — the documented
  composition root where a hosted client *will* be wired — unguarded.
- **B-019's flood probe** — passed with the bound deleted at 150 connections. Measured
  instead of guessed; shipped at 1000.
- **B-019 itself** — `If-None-Match` was credited in a decision record with bounding a
  route's cost. A conditional request is a courtesy the attacker omits.

**The working counter-measure, use it:** for every test, require the author to finish the
sentence *"this test fails if X is reverted"* with a concrete X — and then **actually
plant X and watch it go red.** Reasoning about it is not enough.

Two rules that have earned their place:

- **A rule placed where it cannot see the whole property it governs is not a rule.**
- **A cost control that only fires when the caller cooperates is an optimisation, not a
  bound.** Before crediting one, finish: *an attacker who declines to do X still gets —.*

---

## 9. Architecture, in brief

**Stack:** uv virtual workspace, Python 3.12, Pydantic v2, SQLAlchemy 2.0 async, alembic,
FastAPI, testcontainers, poethepoet, ruff, mypy strict. MIT licence.

**Layout:** `packages/core/stepkit_core/` holds `domain/`, `ports/`, `store/`, `pipeline/`,
`adapters/`, `settings.py`, `errors.py`. `apps/api/` is the FastAPI service — now also the
player (`player_html.py`, `routers/page.py`, `routers/blobs.py`). `worker/` is the queue
worker. `infra/` holds compose and the Dockerfiles. Root `conftest.py` so one Postgres
container serves every test tree.

**Pipeline state machine over a `Guide`:**
`RECEIVED → RASTERIZED → LAID_OUT → SEGMENTED → ENRICHED → DRAFTED → PUBLISHED`, plus
`FAILED`. Every stage target has a self-loop, because a timed-out worker's `complete` is
silently fenced out and the stage re-runs against a guide already at the target status.

**Queue:** Postgres `SELECT ... FOR UPDATE SKIP LOCKED`. No Redis, no Celery (D-006).

**Public surface:** `POST /guides`, `GET /guides/{id}`, `GET /guides/{id}/qr.png`,
`GET /g/{slug}` (HTML), `GET /player/{slug}` (JSON), `GET /blobs/{key}`, `GET /healthz`.
All anonymous by design. Every read route sits behind a 16-slot semaphore (D-033); the
upload route behind four slots, a 128 KiB/s floor and a 25 MiB ceiling.

**Key decisions you will trip over if you do not know them:** D-007 + D-019 (re-running a
stage invalidates everything downstream; the runner enqueues the immediate successor
only), D-018 (`StageOutput`, never a bare row list), D-016.1 (`autobegin=False`), D-021
(the four uploader-controlled bounds), D-025.2 (**two** upload bounds on purpose — do not
unify), D-026.1 (`summarise_failure` builds a headline at storage time), D-022 (PyMuPDF
stays at 2.x; the image bound was amended to 800 MB instead, D-028.10), D-027 (the stage
map lives in the worker), D-032 (the HTML player), D-033 (the public read bound), D-010
(no copyrighted manuals in the repo, ever).
