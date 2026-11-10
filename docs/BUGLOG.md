# Bug Log

Non-trivial bugs hit during development, with root causes at low-level-design depth. A typo is not an entry; a design that *permitted* a typo to cause an outage is.

Written by whoever hit the bug, at the time they hit it. A task is not complete until its bugs are logged here.

**Entry format**

```
### B-00N — <short title>  [phase N / task PN-NN]

| Field | Detail |
| :--- | :--- |
| **Symptom** | What was observed: failing assertion, stack trace, wrong output. |
| **Root Cause** | The actual mechanism. Not "a typo" — why the design permitted it. |
| **Fix** | What changed, and why that is the right fix rather than the fastest one. |
| **Generalizable Rule** | The heuristic that prevents this class of bug. |

```diff
- buggy line
+ fixed line
```
`path/to/file.py:88`
```

Cap entries at ~25 lines.

---

### B-001 — Documented entry point did not exist on the development machine  [phase 0 / task P0-01]

| Field | Detail |
| :--- | :--- |
| **Symptom** | `make help` returned `/usr/bin/bash: line 7: make: command not found`. Every documented command in the README (`make setup`, `make dev`, `make check`) was unrunnable on the only machine the project is developed on. |
| **Root Cause** | A Makefile was written reflexively because that is the convention in Python and Go repositories, both of which overwhelmingly assume Linux or macOS. The assumption "a POSIX toolchain implies `make`" is false on Windows: Git Bash ships a shell, coreutils and `grep`, but no `make`. The deeper design fault is that the task runner was chosen before asking which machines must run it. CI would have been green, so the breakage would have been invisible to automation and visible only to the developer, every single day. |
| **Fix** | Replaced the Makefile with `poethepoet` tasks declared in `pyproject.toml`. It installs as a normal dev dependency through `uv`, which is already required, so it adds no system-level prerequisite and behaves identically on Windows and Linux. A thin Makefile delegating to `poe` was considered and rejected: two files describing the same tasks drift, and the Makefile would still fail on the primary dev machine. The faster fix — telling the developer to `scoop install make` — was rejected because it pushes an avoidable setup step onto every future contributor to satisfy a convention that buys nothing here. |
| **Generalizable Rule** | Developer tooling has to run on the machines people actually use, not the machine the convention assumes. Any entry point documented in the README must be executed on the primary development platform before that line is written down. |

```diff
- # Makefile
- help:
- 	@grep -hE '^[a-zA-Z_-]+:.*?## .*$$' $(MAKEFILE_LIST) | awk ...
+ # pyproject.toml
+ [tool.poe.tasks.check]
+ help = "Everything CI runs for Python"
+ sequence = ["lint", "types", "test"]
```
`pyproject.toml:68`

---
### B-002 — Two workspace members installed as empty shells and `uv sync` reported success  [phase 0 / task P0-01]

| Field | Detail |
| :--- | :--- |
| **Symptom** | `uv sync --all-packages` exited 0 and listed `stepkit-api` and `stepkit-worker` as installed, but `import stepkit_api` raised `ModuleNotFoundError`. Their `dist-info/RECORD` files contained metadata and no source entry. |
| **Root Cause** | Each member declared `[tool.hatch.build.targets.wheel] packages = ["stepkit_api"]` pointing at a directory that did not exist yet, because the package source was scheduled for a later task. Hatchling does not treat a missing package root as an error: it builds a wheel with an empty payload. uv then resolves the dependency successfully, so every signal in the toolchain says the workspace is wired. The real fault is that the only test asserting importability covered one member out of three, so two thirds of the workspace had no verification at all. The cost would have landed in P0-10, where creating the source directory still would not have fixed the import, because the empty editable install was already cached and `uv sync` saw nothing to change. |
| **Fix** | Created `stepkit_api/__init__.py` and `stepkit_worker/__init__.py` immediately, and parametrised the importability test across all three members. The test asserts `module.__version__ == importlib.metadata.version(dist_name)` rather than mere truthiness, so it also catches a module shadowed from elsewhere on `sys.path`. Recovery needed `--reinstall-package`, since the cached empty install was otherwise considered satisfied. |
| **Generalizable Rule** | A successful install is not evidence that a package exists. Assert importability for every member of a workspace, not a representative one — and prefer an equality check to a truthiness check, because truthiness passes on garbage. |

```diff
- def test_core_package_is_importable() -> None:
-     import stepkit_core
-     assert stepkit_core.__version__
+ @pytest.mark.parametrize(("module_name", "dist_name"), WORKSPACE_PACKAGES)
+ def test_workspace_package_is_installed_with_source(module_name, dist_name) -> None:
+     module = __import__(module_name)
+     assert module.__version__ == version(dist_name)
```
`tests/test_environment.py:38`

---

### B-003 — A warnings filter scoped by module silently did not apply  [phase 0 / task P0-01]

| Field | Detail |
| :--- | :--- |
| **Symptom** | `filterwarnings = ["error", "ignore::DeprecationWarning:testcontainers.*"]` was meant to exempt a known third-party deprecation. A probe test importing `testcontainers.postgres` still failed with `DeprecationWarning: testcontainers.postgres is deprecated`. |
| **Root Cause** | The `module` field of a Python warnings filter is matched against the `__name__` of the frame the warning is *attributed* to, which `stacklevel` controls — not the module whose source contains the `warnings.warn()` call. `testcontainers` warns with `stacklevel=2`, so the warning is attributed to the importing module, and a filter naming `testcontainers.*` can never match it. The filter looked precise and did nothing, which is the same silent-green failure mode as B-001 and the dead guard test in this task. |
| **Fix** | Deleted the exemption and switched to `from testcontainers.community.postgres import PostgresContainer`, the replacement the warning itself names. `filterwarnings` is now bare `error`. Matching on message text would also have worked, but suppressing a warning that tells you its own replacement trades a one-line import change for permanent config debt. |
| **Generalizable Rule** | A suppression you have not watched suppress something is not working. Before silencing a deprecation, read what it is asking for — the fix is usually smaller than the workaround. |

```diff
- filterwarnings = ["error", "ignore::DeprecationWarning:testcontainers.*"]
+ filterwarnings = ["error"]
```
`pyproject.toml:48`

---

### B-004 — A declarative-validation test suite went green without ever proving a constraint  [phase 0 / task P0-02]

| Field | Detail |
| :--- | :--- |
| **Symptom** | The first RED run of `test_domain.py` was a single collection-time `ImportError: cannot import name 'NOT_YET_ENRICHED'`. Writing the models in one pass would have taken the suite straight from that error to 50 passed. Not one of the 23 constraint assertions (`gt=0`, `ge=0.0/le=1.0`, corner ordering, `frozen`, `AwareDatetime`) would ever have been observed failing. |
| **Root Cause** | With Pydantic, a validation rule is a keyword argument on the same line that declares the field, so the test and the production code are written in one motion and the gap between them never exists. The usual TDD safeguard — "the test fails, therefore it is wired to the behaviour" — is satisfied vacuously by an `ImportError`, which proves only that a name is absent. A real fault in this class is a one-character slip: `ge=0` instead of `gt=0` admits `ordinal=0`, `le=1.0` dropped admits a `BBox` off the page. Either is invisible to a suite that was never seen red for the right reason, and both would surface two tasks later as a corrupt crop or an off-by-one in the player. Same silent-green family as B-002 and B-003. |
| **Fix** | Split the green step in two. First pass declared every model with field names and types only and **no constraints**, which produced a meaningful red: 23 failures, 27 passes, each failure naming the specific rule it wanted. Only then were the constraints added. The cheaper alternative — mutation-testing the finished models — was rejected for this task because it needs a tool in the dev group and a CI budget that Phase 0 does not have yet; the two-pass split costs one extra test run and buys the same evidence for the rules that exist today. |
| **Generalizable Rule** | An `ImportError` is not a red test. When the constraint and the declaration are the same line of code, write the declaration without the constraint first, watch the constraint assertions fail, and only then add it. A test whose failure you have only inferred is a test you have not run. |
| **What the rule still did not cover** | Written as stated, the rule covers *field* constraints and was then immediately violated one level up. `model_config = ConfigDict(extra="forbid", validate_assignment=True)` is also declarative config, and the suite only ever assigned a *valid* status: deleting `validate_assignment` left all 55 tests green. Caught at review, fixed by two assertions that assign a garbage status and an unknown attribute. The same hole existed in `BBox`'s rejection of `nan`/`inf`, which held only as a side effect of the `ge`/`le` pair -- `allow_inf_nan` defaults to `True`, so relaxing either bound would have let NaN through silently. **Model-level config is a constraint too, and config is exactly what nobody writes a failing test for.** A third instance appeared while proving the strengthened import guard: three of four probes were scored on exit status alone, and all three "failed" from an unrelated `SchemaError` in a mis-escaped regex, not from the guard. A red run must be read for its reason, not its exit code -- which is this entry's own rule applied to the verification step. |

```diff
- ordinal: int
+ # 1-based; 0 would be a silent off-by-one against every other ordinal in the domain.
+ ordinal: int = Field(gt=0)
```
`packages/core/stepkit_core/domain/step.py:28`

---

### B-005 — mypy's `files` list silently excluded the entire core test suite  [phase 0 / task P0-03]

| Field | Detail |
| :--- | :--- |
| **Symptom** | `uv run poe check` reported `Success: no issues found in 22 source files` with a brand-new 450-line `packages/core/tests/test_ports.py` in the tree. Running `mypy packages/core/tests/test_ports.py` by hand immediately produced six errors, including three stale `# type: ignore` comments and an `Any` leaking out of a function annotated `-> bool`. Two more stale ignores were sitting unnoticed in `test_domain.py` from P0-02. |
| **Root Cause** | `files = [..., "tests"]` is a list of **paths**, not a glob or a basename pattern. It matched the repository-root `tests/` directory and nothing else, so `packages/core/tests/` — where every model and port contract test lives — was never analysed. The config read as though it were covered, and a comment three lines above it stated the intent outright ("Tests are checked too... Excluding tests would disarm it exactly where the fakes live"). The design fault is that `pytest`'s `testpaths` in the same file *does* enumerate all four test directories, so the two tools disagreed about what the test suite is, and only one of them said so. Under D-008 structural typing is the only thing binding a fake to the Protocol it claims to satisfy, and that binding exists exclusively at the type-check boundary — so the hole was precisely under the tests that need it most. |
| **Fix** | Enumerated every test directory in `files` explicitly and fixed the eight errors that surfaced. Enumeration beats the alternatives: `mypy .` would sweep `eval/`, `infra/` and `data/`, and dropping `files` so the pre-commit hook passes paths would make `uv run poe types` and CI check different sets — a second source of truth, which is the D-013 Makefile mistake wearing different clothes. The stale ignores were deleted rather than retargeted; removing a `# type: ignore` strengthens the check and weakens no assertion. |
| **Generalizable Rule** | A tool's file selector is a claim about coverage, and an unverified claim is a guess. Read the *count* a checker prints, not its exit status: "no issues in 22 files" when you just added a file is a failure report. Where two tools in one config both name the project's test suite, assert that they name the same thing. |

```diff
- files = ["packages/core/stepkit_core", "apps/api/stepkit_api", "worker/stepkit_worker", "tests"]
+ files = [
+     "packages/core/stepkit_core",
+     ...
+     "tests",
+     "packages/core/tests",
+ ]
```
`pyproject.toml:86`

---

### B-006 — The AC4 guard test failed with somebody else's TypeError and looked like it was working  [phase 0 / task P0-03]

| Field | Detail |
| :--- | :--- |
| **Symptom** | In the planned RED run, `test_no_port_module_defines_a_class_that_implements_a_port` failed for `blobstore.py` and `queue.py`. The reason was not its assertion: `TypeError: Instance and class checks can only be used with @runtime_checkable protocols`, raised from `typing.py` inside the list comprehension. Two of the 31 red results were therefore evidence of nothing. |
| **Root Cause** | The test asks "does any class in `ports/` structurally satisfy a port?" by calling `issubclass(cls, proto)`. That question is only answerable for a `@runtime_checkable` Protocol; CPython raises for any other. So the test carried an unstated precondition on the very property a *different* test in the same file was asserting, and in the red state that precondition was false by construction — the whole point of the red state was that the decorators were absent. Scored by exit status the test looked like it had done its job both red and green, while in red it had never reached its own assertion and so had never exercised the AC4 detection at all. This is B-004's closing rule ("a red run must be read for its reason, not its exit code") recurring one task later, in the test written *because* of B-004. |
| **Fix** | Made the precondition an explicit assertion at the top of the test, so an absent `@runtime_checkable` now fails with a sentence naming the missing decorator instead of a `typing` internals traceback. Wrapping the `issubclass` call in `try/except TypeError` was rejected outright: it converts the only unambiguous signal into a silent pass, which is the exact failure the test exists to prevent. The detection itself was then proven independently by planting `class LocalBlobStore` (caught: structural check, class census, and the module-level-function check) and `class SneakyStore(BaseModel)` (caught by the structural check alone, which is why that signal is kept separate from the census). |
| **Generalizable Rule** | A guard test with an unstated precondition is two tests sharing one result. Assert the precondition in the test that depends on it, and never satisfy it with `except`. The corollary: every failure in a red run must be matched to the assertion you expected, by its message — a failure count is not a reading. |

```diff
+     not_checkable = [
+         p.__name__ for p in ALL_PROTOCOLS if not getattr(p, "_is_runtime_protocol", False)
+     ]
+     assert not not_checkable, (
+         f"Cannot run the structural check: {not_checkable} are not @runtime_checkable."
+     )
      namespace = vars(importlib.import_module(dotted))
```
`packages/core/tests/test_ports.py:432`

---

### B-007 — A guard was proven red by a probe drawn from the guard's own design  [phase 0 / task P0-03]

| Field | Detail |
| :--- | :--- |
| **Symptom** | The AC4 "no runtime implementation in `ports/`" guard shipped with what looked like strong evidence: four independent signals, each proven red by planting a defect and reading the assertion text. Code review then found a hole none of the four covered — a `@property` or `@model_validator` on `BlobRef` or `JobRecord` is executable code in `ports/` and every signal passed it. Re-run with that plant and only the pre-fix signals enabled: `24 passed`. |
| **Root Cause** | The task brief specified both the candidate signals ("every method body is `...`, no module-level non-Protocol class, no function with a real body") and the probe used to validate them ("make the test fail if someone later adds a concrete class, and prove that by temporarily adding one"). Design and probe therefore shared an author, so the probe could only exercise shapes the design already anticipated: a top-level class and a module-level function. The uncovered shape was a method *inside* a class the census deliberately permits — and signal 4 iterates `parse(path).body`, so a method nested in a class is invisible to it by construction, not by oversight. House style made the gap likely rather than theoretical: `domain/bbox.py:51` and `domain/step.py:35` both carry exactly that pattern, and `ports/__init__.py` meanwhile claimed the package forbids "any executable code at all" — a claim three of the four signals never tested. A red run proves a test is wired to *some* behaviour; it says nothing about the behaviours nobody thought to plant. |
| **Fix** | Generalised signal 1 from "every function in a Protocol classdef" to "every function anywhere in the module" via `ast.walk`, which subsumes signal 4 for any body with real statements and closes the nested-method hole. Signal 4 was kept for the degenerate `def helper(): ...` that signal 1 passes. Re-proven with a plant the design did *not* anticipate — a `@property` on `BlobRef`, per the reviewer's instruction to use something other than another top-level class. Widening the class census to ban `BaseModel` outright was rejected: `BlobRef` and `JobRecord` must exist, and a rule that forbids the only legal classes is a rule that gets deleted. |
| **Generalizable Rule** | Evidence is only as independent as its author. A probe written by whoever designed the guard tests the design's intent, not its coverage — so derive probes from the *claim* in the docstring ("no executable code at all"), not from the signals, and have someone who did not write the guard choose at least one. Corollary for AST guards: `module.body` and `ast.walk` are different claims, and nesting is the gap between them. |

```diff
- for node in ast.walk(parse(path))
- if isinstance(node, ast.ClassDef) and is_protocol_classdef(node)
- for fn in functions_in(node)
- if not is_declaration_only(fn)
+ for fn in ast.walk(parse(path))
+ if isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef) and not is_declaration_only(fn)
```
`packages/core/tests/test_ports.py:526`

---

### B-008 — One schema defect crashed 13 integration tests before any of them reached an assertion  [phase 0 / task P0-04]

| Field | Detail |
| :--- | :--- |
| **Symptom** | The planned RED run for P0-04 reported `48 failed, 36 passed`. Reading the failures rather than the count: 13 of them were the same `asyncpg.exceptions.DataError: invalid input for query argument $7 ... can't subtract offset-naive and offset-aware datetimes`, raised while *inserting the fixture guide*. Those 13 include the AC1 cascade test, the AC3 runtime boundary test, the AC4 scoping test and the AC6 unique-slug test. Not one of them executed its own assertion. |
| **Root Cause** | Every database test in the file begins by inserting a `Guide`, so they all share one setup path, and the naive-first implementation's `DateTime()` (no `timezone=True`) made that path raise. A failure count cannot distinguish "the guard fired" from "the guard never ran", and here two thirds of the integration red was the latter. The structural cause is that an integration test has a long prologue -- schema, migration, fixture rows -- and any defect in the prologue masks every assertion behind it, which is strictly worse than the unit-test case B-004 and B-006 describe: there, one unstated precondition masked one test. Pass 1 deliberately contained *several* independent defects at once, which maximised the masking. |
| **Fix** | Staged the verification instead of staging only the implementation. The declarative constraints were proven red by their own messages in `test_store_schema.py`, which needs no database and so has no prologue to crash. The behavioural guards were then each proven separately, after green, by planting one defect at a time and reading the assertion: unscoping the stage delete yields `assert 0 == 1 where 0 = len([])` in `test_stage_replacement_is_scoped_to_one_guide`; making `_row_to_guide` return the ORM row yields `call[1] is a declarative ORM row: <class '...GuideRow'>`. The faster alternative -- accepting "48 failed" as the red -- was rejected because it is exactly the evidence B-006 showed to be worthless, and the assertions it would have left unverified are the ones that encode D-007 and AC3. |
| **Generalizable Rule** | Count the failures that reached an assertion, not the failures. For a suite whose tests share a setup prologue, put every assertion that can be made without the prologue in a file that has none, and prove the rest one planted defect at a time -- a red run with several simultaneous defects proves less than a red run with one. |

```diff
-    created_at: Mapped[datetime] = mapped_column(DateTime())
+    created_at: Mapped[datetime] = mapped_column(DateTime(timezone=True))
```
`packages/core/stepkit_core/store/models.py:103`

---

### B-009 — A defence was added on reasoning alone, and no probe could make it fail  [phase 0 / task P0-04]

| Field | Detail |
| :--- | :--- |
| **Symptom** | Every repository read was wrapped in `_fresh(...)`, adding `execution_options(populate_existing=True)`, to stop SQLAlchemy's identity map returning a stale row after a D-007 re-run rewrites the same primary keys. Removing it: `24 passed`. Replacing the ORM-entity deletes with Core-table deletes as well, so the session could not synchronise either: `24 passed`. The guard could not be made to fail. |
| **Root Cause** | The hazard is real in general and unreachable in this design, and the two were not distinguished before writing code. SQLAlchemy's identity map holds weak references; these repositories convert every row to a domain model and drop the row, which is the AC3 boundary doing its job, so by the next read nothing holds a strong reference and the map is empty. The guard was therefore protecting against a state the boundary already makes unreachable. Left in, it would have read to the next maintainer as evidence that the hazard *is* live -- an unverified claim embedded in code, which is what B-005 is about -- and it would have been copied into P0-05's queue reads, where the queue genuinely does hold `JobRecord`s and the reasoning differs. |
| **Fix** | Deleted `_fresh` and kept the test that would catch the hazard returning: `test_rerunning_a_stage_with_identical_ids_overwrites_the_previous_rows` writes the same `Step.id` twice with different text, reads in between to populate the map, and asserts the second value wins. Keeping the flag "just in case" was rejected on D-008 grounds -- it is machinery with no demonstrated user -- and because a guard whose removal changes no test is indistinguishable from dead code. The module docstring now records that the absence is a measurement, not an oversight, and names the test that enforces it. |
| **Generalizable Rule** | Before keeping a defence, make it fail. If no probe derived from its own claim can turn it red, either the hazard is unreachable -- say why, in the place a reader will look -- or the defence does not work; both outcomes are worth more than the defence. A test that fails without the guard is the only thing that earns the guard a place in the file. |

```diff
-def _fresh[SelectT: Select[Any]](statement: SelectT) -> SelectT:
-    return statement.execution_options(populate_existing=True)
-
-        result = await self._session.execute(_fresh(select(GuideRow)...))
+        result = await self._session.execute(select(GuideRow).where(GuideRow.id == guide_id))
```
`packages/core/stepkit_core/store/repositories.py:231`

---

### B-010 — The AC2 negative control proved the wrong half of `FOR UPDATE SKIP LOCKED`  [phase 0 / task P0-05]

| Field | Detail |
| :--- | :--- |
| **Symptom** | `test_four_concurrent_claimers_split_twenty_jobs_with_no_duplicates` shipped with the docstring claim *"dropping `SKIP LOCKED` from the claim query makes this fail"*. Running that probe — `skip_locked=True` → `skip_locked=False`, nothing else changed — gave `1 passed`. A bare `FOR UPDATE` split all 20 jobs across 4 claimers with zero duplicates. Only deleting `.with_for_update(...)` altogether produced a failure: `AssertionError: a job was claimed twice: 34 claims, 20 distinct`. |
| **Root Cause** | D-006 names `SELECT ... FOR UPDATE SKIP LOCKED` as a single phrase, and the probe was derived from that phrase rather than from what each half does. Mutual exclusion is bought by `FOR UPDATE` alone: a claimer that blocks on a locked row is re-checked by Postgres's EvalPlanQual once the lock is released, sees `state` is no longer `pending`, filters the row and scans on to the next match — correct, merely serialised. `SKIP LOCKED` buys **liveness**, not correctness, and the 20-job test is structurally blind to liveness because every claim transaction in it commits immediately. The real worker does the opposite: it holds the claim transaction open for the whole stage (D-015.5), so without `SKIP LOCKED` one slow rasterize blocks every other worker's poll on the oldest claimed row. B-007 recurring one task later — the probe tested the author's model of the design instead of the design's claim. |
| **Fix** | One negative control per half, because they fail in different ways and one assertion covering both would not say which broke. The 20-job test is now stated as the probe for the row lock, and its docstring says outright that it does *not* detect a missing `skip_locked`. A second test, `test_a_claimer_is_not_blocked_by_another_workers_open_claim`, holds one claim transaction open — which is what a running stage does — and asserts a second claimer still gets the *other* job inside a bounded wait. With `skip_locked=False` it fails with `TimeoutError`. Weakening to a single "concurrency works" probe was rejected: duplicate work and a stalled pool are different defects, and the pasted evidence for AC2 has to name which one it rules out. |
| **Generalizable Rule** | A compound SQL clause is not one claim. When a feature is named by a phrase — `FOR UPDATE SKIP LOCKED`, `ON CONFLICT DO NOTHING`, `INSERT ... RETURNING` — write one probe per word and run each. A word whose removal breaks nothing is either unnecessary or is buying a property the test cannot observe; both answers are findings, and "it is in the ADR" is neither. |

```diff
+    async with session_scope(factory) as holder, session_scope(factory) as poller:
+        async with holder.begin():
+            held = await PostgresJobQueue(holder).claim("worker-slow")
+            async with poller.begin():
+                other = await asyncio.wait_for(
+                    PostgresJobQueue(poller).claim("worker-fast"), timeout=BLOCKED_CLAIM_TIMEOUT
+                )
+    assert other.id != held.id
```
`packages/core/tests/test_queue_concurrency.py:288`

---

### B-011 — An exponential-backoff cap that `MAX_ATTEMPTS` had already made unreachable  [phase 0 / task P0-05]

| Field | Detail |
| :--- | :--- |
| **Symptom** | In the first green run, 18 of 19 tests passed and `test_backoff_is_capped` failed: `assert datetime(2026, 1, 1, 12, 0, tzinfo=utc) == (datetime(2026, 1, 1, 12, 0, tzinfo=utc) + timedelta(seconds=300))`. The test saturated a job to `attempts=40` and expected `next_attempt_at == EPOCH + BACKOFF_CAP`; the job had gone to `DEAD` instead, which schedules nothing. No input reachable through `JobQueue` could make the capped branch return the cap. |
| **Root Cause** | `BACKOFF_CAP = 5 minutes` and a `_MAX_BACKOFF_SHIFT` overflow guard were written from the general shape of exponential backoff rather than from this queue's own bounds. `fail` moves a job to `DEAD` at `attempts >= MAX_ATTEMPTS`, and `MAX_ATTEMPTS` is 3, so `_backoff_for` is only ever called with 1 and 2 — delays of 5s and 10s. The cap sat 30x above the largest value the function can produce, and the overflow guard above a shift that cannot exceed 1. Both read to the next maintainer as evidence that a long delay is possible here, which is the unverified-claim-embedded-in-code failure of B-005, and `_MAX_BACKOFF_SHIFT` would have been copied forward as precedent. Same family as B-009, one task later, but caught by a test this time instead of by review. |
| **Fix** | Deleted both constants; `_backoff_for` is a plain doubling. The test was replaced rather than dropped: `test_the_retry_schedule_is_bounded_without_a_cap` asserts `_backoff_for(MAX_ATTEMPTS - 1) <= 1 minute` and fails with a message naming `store/queue.py`, so raising `MAX_ATTEMPTS` to the point a cap is actually needed is a red test rather than a retry scheduled past the end of the demo. Keeping the cap "for when `MAX_ATTEMPTS` grows" was rejected on B-009's rule — a guard no probe can turn red is indistinguishable from dead code — and it is a weaker protection than the assertion, which fires at the moment the bound changes rather than silently absorbing it. |
| **Generalizable Rule** | B-009 extended: when a defence guards a *computed* value, write down the largest input the function can actually receive before writing the guard, and look for the constant in the same module that already bounds it. If another constant bounds it, the defence is dead — assert the relationship between the two constants instead, so the day the bound moves is the day a test fails. |

```diff
-BACKOFF_CAP: Final = timedelta(minutes=5)
-_MAX_BACKOFF_SHIFT: Final = 32
-
 def _backoff_for(attempts: int) -> timedelta:
-    delay = BACKOFF_BASE * 2 ** min(attempts - 1, _MAX_BACKOFF_SHIFT)
-    return min(delay, BACKOFF_CAP)
+    return BACKOFF_BASE * 2 ** (attempts - 1)
```
`packages/core/stepkit_core/store/queue.py:106`

---

### B-012 — A test that proved a table was immutable by mutating it  [phase 0 / task P0-06]

| Field | Detail |
| :--- | :--- |
| **Symptom** | The first red run of `test_pipeline.py` gave `39 failed`, and 30 of them were tests of transitions that are plainly legal: `IllegalTransition: RECEIVED -> RASTERIZED`, repeated through every integration test in the file. Running any one of them alone passed. `test_every_legal_pair_is_permitted[RECEIVED-RASTERIZED]` failed on a pair that `LEGAL_PAIRS` — computed from the same table, in the same process — had just classified as legal. |
| **Root Cause** | `test_legal_transitions_is_a_frozen_mapping_of_frozen_sets` asserted immutability by attempting the write: `with pytest.raises(TypeError): LEGAL_TRANSITIONS[RECEIVED] = frozenset()`. On the naive first pass the table was a plain `dict`, so the write did not raise — it **succeeded**, emptying `RECEIVED`'s row. The probe did not merely fail to detect the defect, it *caused* a second one, and because a module constant is process-global the damage reached every test that imported it afterwards. The test was therefore both the detector and the mutation it was detecting, and its own failure was the quietest line in a 1061-line log. Same family as B-008: one defect masking a crowd of assertions that never got to run, except here the mask was manufactured by the test suite itself. |
| **Fix** | Assert by type (`not isinstance(LEGAL_TRANSITIONS, MutableMapping)`), which is the actual claim and cannot alter the subject; the implementation wraps both tables in `MappingProxyType`, so the assertion fails the moment either goes back to a bare `dict`. Keeping the mutating probe with a save/restore around it was rejected: restoring hides the failure mode in fixture bookkeeping that the next person deletes, and a probe that needs a cleanup to be safe is one `pytest.raises` away from poisoning the run again. |
| **Generalizable Rule** | A probe for immutability must not be the thing that breaks it, and more generally: when a test's failure path would *write* to shared process state — a module constant, a class attribute, an `environ` key — assert the property, do not attempt the violation. Corollary for reading a red run: a cluster of failures that all name the same shared value is a cascade, not a result. Find the one test that wrote to it before counting anything. |

```diff
-    with pytest.raises(TypeError):
-        LEGAL_TRANSITIONS[GuideStatus.RECEIVED] = frozenset()  # type: ignore[index]
+    assert not isinstance(LEGAL_TRANSITIONS, MutableMapping), type(LEGAL_TRANSITIONS)
+    assert not isinstance(STAGE_SUCCESSOR, MutableMapping), type(STAGE_SUCCESSOR)
```
`packages/core/tests/test_pipeline.py:159`

---

### B-013 — A pre-flight read inside a `try` that only had a `finally`  [phase 0 / task P0-07]

| Field | Detail |
| :--- | :--- |
| **Symptom** | A 238-byte PDF whose page tree is empty but declares `/Count 9999999` opens cleanly, and `document.page_count` then raises `RuntimeError: code=7: Invalid number of pages`. It escaped `ingest` untranslated: `pytest.raises(UnprocessablePdf)` failed with `RuntimeError: code=7: Invalid number of pages` at `pymupdf/extra.py:125`. AC3 — "an encrypted, corrupt, or zero-page PDF raises `UnprocessablePdf` ... it does not crash the worker" — was false for every structurally-broken-but-openable document. |
| **Root Cause** | `_open` was given a translation seam (`except _LIBRARY_ERRORS as exc: raise UnprocessablePdf(...) from exc`) because opening is the step that was *expected* to fail. The two reads immediately after it — `document.needs_pass` and `document.page_count` — sat inside a bare `try:` / `finally: document.close()`, which reads like protection and is none: a `finally` closes the document and re-raises whatever came out. The reasoning error was treating "the document opened" as "the document parsed". MuPDF opens lazily, so the page tree is not walked until something asks about it, and `page_count` is the first thing that does. None of the three AC3 fixtures could show this: a corrupt file dies in `open`, an encrypted one answers `needs_pass` honestly, and a zero-page one has a page tree that is empty and *says so*. All three fixtures were derived from AC3's own wording, which is B-007 recurring — a probe set drawn from the claim rather than from where the claim could be false. |
| **Fix** | The pre-flight reads go through the same seam `_open` uses, and `page_count` is read **once** into a local — it was read twice, and a property that can raise is also a property that can disagree with itself across two reads. A fourth fixture, `build_bad_page_count_pdf`, is authored in-process at ~240 bytes (D-010/AC5 untouched) and added to the existing `MALFORMED` parameterisation, so both AC3 tests cover it without either being rewritten. Catching `Exception` around the whole body was rejected for the reason `_LIBRARY_ERRORS` is spelled out at all: it would swallow an `AssertionError` raised by a test probe inside the render seam, turning a red probe green. |
| **Generalizable Rule** | A `try` whose only clause is `finally` protects the *resource*, never the *caller*: it changes nothing about what escapes. When an adapter owns a translation seam for a library, every read of that library's objects belongs inside it — not only the call that was expected to fail. Lazy parsers move the failure to the first property access, so the boundary is the whole span the handle is alive, not the constructor. |

```diff
-            if document.needs_pass:
-                raise UnprocessablePdf(ENCRYPTED_MESSAGE)
-            if document.page_count == 0:
-                raise UnprocessablePdf(EMPTY_MESSAGE)
+            try:
+                encrypted = bool(document.needs_pass)
+                page_count = int(document.page_count)
+            except _LIBRARY_ERRORS as exc:
+                raise UnprocessablePdf(CORRUPT_MESSAGE) from exc
```
`packages/core/stepkit_core/adapters/ingest/pdf.py:260`

---

### B-014 — A published guide could be silently short a page  [phase 0 / task P0-09]

| Field | Detail |
| :--- | :--- |
| **Symptom** | A three-page guide whose SEGMENTED output covered only pages 1 and 2 assembled, validated, drafted and published without a word. The missing page appears nowhere: the document has two correctly numbered steps, each with a picture, and `Guide.last_error` is `None`. Reproduced by `test_a_guide_whose_steps_leave_a_page_unshown_is_refused_and_names_the_page`, which before the fix reported `Failed: DID NOT RAISE DraftInvalid`. |
| **Root Cause** | Every rule the draft path enforces is a property of the **step list** — gaps, duplicates, start-at-one, a step with no picture, a dangling region id, an empty guide — and the step list of a short guide is perfectly well formed. Nothing related the steps back to the **page list**, so the one fact that would expose the loss was never computed. `assemble_document` did read the pages, and even computed `barren`, the set of pages no region lies on — but used it only to *format* the message of a different refusal. The information was in hand and was not treated as a rule. The missing relation was invisible because the only segmenter is `OnePageOneStepSegmenter`, which produces exactly one step per page by construction, so in Phase 0 the two lists cannot disagree and no fixture made them. A Phase 1 segmenter that groups steps is where that stops being true, and it would have arrived with no probe to meet it. |
| **Fix** | After the step loop and before the document is constructed, the assembler computes the set of page ids reachable through the steps' regions and raises `DraftInvalid` naming the **ordinals** of the pages nothing shows. It lives in the assembler and not on `GuideDocument` for D-023.3's reason: the message has to name a page, and the document deliberately carries no pages — a weaker copy on the model would mean the useless message is the one a reviewer sees. Asserting the count (`len(steps) == len(pages)`) was rejected: it is true for the Phase 0 segmenter by accident, false for every later one, and it cannot name which page went missing. |
| **Generalizable Rule** | When validation is split across two collections, write down the rule that spans them before writing the rules inside each. A check that both lists are individually well formed says nothing about whether they agree, and the pair that cannot disagree *today* is the pair whose guard nobody writes. Corollary: a value computed only to interpolate into an error message is a rule that was noticed and then not enforced — the sign is a local used once, in a `format` call. |

```diff
+    shown = {
+        region_by_id[region_id].page_id
+        for step in steps
+        for region_id in step.region_ids
+        if region_id in region_by_id
+    }
+    unshown = [page.ordinal for page in sorted(pages, ...) if page.id not in shown]
+    if unshown:
+        raise DraftInvalid(UNSHOWN_PAGES_MESSAGE.format(pages=...))
```
`packages/core/stepkit_core/pipeline/draft.py:222`

---

### B-015 — A partly orphaned step rendered fewer pictures than it referenced  [phase 0 / task P0-09]

| Field | Detail |
| :--- | :--- |
| **Symptom** | A step whose `region_ids` are `[valid_id, orphaned_id]` assembled cleanly and produced a `DocumentStep` with one image URL instead of two. No refusal, no warning: the player shows a step missing half its illustration, and the published version freezes that. `ORPHANED_REGIONS_MESSAGE` — "the page areas it was built from are no longer part of this guide" — describes exactly this case and could never fire for it. |
| **Root Cause** | `_image_urls` walked `region_ids`, `continue`d past anything that did not resolve to a region and a page, and returned the URLs it managed to build. The caller refused the step on `if not urls`, which is only true when **every** id fails. So the guard was written against the all-or-nothing shape and the partial shape fell through the same `continue` that was there to tolerate it. The existing probe replaced a step's whole `region_ids` with one orphan, which proves the all-dangling case and is silent about the other — the probe and the code shared the author's single mental model (B-007's class). Partial is in fact the likelier shape: a D-019 cascade re-runs an upstream stage and orphans *some* ids, and Phase 1 puts several regions in one step, so a step with one surviving region is what an operator's re-run produces. |
| **Fix** | `_image_urls` now returns the URLs **and** the ids that resolved to nothing, and the caller refuses as soon as any id failed, naming how many of how many are gone. Dropping the dead id and rendering what survives was rejected outright: the step's region list is what the segmenter decided the step *is*, so a step rendered from a subset of it is a different step presented as the original, and the failure is invisible at every layer above. Counting URLs against `len(region_ids)` was rejected too — the URLs are deduplicated, so two regions on one page legitimately yield one URL and the count would raise on a healthy step. |
| **Generalizable Rule** | A loop that `continue`s past a value it could not resolve has made a decision, and "all of them failed" is a different decision from "some of them did". When a guard fires on the empty result of such a loop, ask what the partial result means — and make the probe mixed, not uniform, because a fixture where every element fails cannot tell the two apart. |

```diff
-        if region is None:
-            continue
-        page = pages.get(region.page_id)
-        if page is None:
-            continue
+        page = pages.get(region.page_id) if region is not None else None
+        if page is None:
+            unresolved.append(region_id)
+            continue
```
`packages/core/stepkit_core/pipeline/draft.py:145`

---

### B-016 — The sanitiser could not see a `host:port` tuple, and the API published it  [phase 0 / task P0-10]

| Field | Detail |
| :--- | :--- |
| **Symptom** | `GET /guides/{id}` on a guide whose stage failed with a chained driver error returned, to an anonymous caller: `OperationalError: (ConnectionRefusedError) [Errno 111] Connect call failed ('10.1.2.3', 5432)` followed by `[SQL: INSERT INTO guides (id, source_filename) VALUES ($1, $2)]` and `[parameters: {'source_filename': 'another-uploaders-secret-manual.pdf'}]`, plus eight `at <basename>:<lineno> in <function>` frames. Confirmed against a running service: an upload, a `StageRunner` run whose stage raised that shape, and one `curl` of the status route. The database host, its port, the live statement, another uploader's filename and a frame map, on a route with no authentication in front of it (D-001). |
| **Root Cause** | `summarise_failure` redacts with `_redact`, which is two regexes: one for anything carrying a URL scheme, one for an absolute path. A `('10.1.2.3', 5432)` tuple is neither, so the function the design relies on could not see it — and `runner.py` persists that output for **any** `Exception`, while `routers/guides.py` published the column verbatim. The real fault is one layer up from the missing pattern: the component is a denylist, so it is only ever as good as the last `__str__` somebody imagined, and `str()` on a SQLAlchemy `StatementError` appends the statement and the bound row values to whatever message it was given. This is the fourth occurrence of that shape in this project (B-007, B-013, B-015, `docs/LESSONS.md` L-003) and the second on this exact function: L-003 recorded "deny by default; construct the string from fields you chose" as the correction, and the correction was not applied — only two more patterns were. |
| **Fix** | An allowlist at the publication boundary. `summarise_failure` now *constructs* a headline as line one — the author's own sentence for an exception marked `user_facing` (D-021.3), otherwise `type(exc).__name__` plus a generated `error_id` — and `publishable_summary` projects that line out of the stored column for the API to publish. The message, the chain and the frames stay in `Guide.last_error` and in the `logger.error` line the runner writes against the same id, so an operator loses nothing and a reporter quoting an id gets a diagnosis. Adding `[SQL:]` and `[parameters:]` strippers was rejected explicitly: it is a third pattern on a denylist, and the next exception class's `__str__` is always one nobody has imagined yet. The probe is six hostile shapes the redactor was *not* written against — a `host:port` tuple, a libpq keyword DSN, a UNC path, pydantic's `input_value=`, ANSI escapes and a NUL — which is L-003's rule about where a probe must come from, applied this time. |
| **Generalizable Rule** | Deciding *what may be said* and deciding *what must be removed* are different jobs, and only the first one terminates. If a sanitiser's signature is `str -> str`, it is a denylist whatever its docstring says: it has been handed a string an unknown author wrote and asked to find the bad parts. Give it the exception instead, and have it build the answer out of fields the publisher chose — then an unimagined exception class is quiet by default rather than leaking until somebody writes another regex. |

```diff
-    described: list[str] = []
+    described: list[str] = [_headline(exc)]
...
-        last_error=guide.last_error,
+        last_error=publishable_summary(guide.last_error),
```
`packages/core/stepkit_core/pipeline/runner.py:155` · `apps/api/stepkit_api/routers/guides.py:383`

---

### B-017 — Four dripping uploads held every slot and `POST /guides` answered nobody else  [phase 0 / task P0-12 / M3 SEC]

| Field | Detail |
| :--- | :--- |
| **Symptom** | Against the running stack: four anonymous `Transfer-Encoding: chunked` POSTs that sent a well-formed multipart part header and then one byte per second were **still holding after 45 s**, and a legitimate upload sent three seconds into the attack was refused `503 {"detail":"This service is handling as many uploads as it can. Try again shortly."}`. No size bound fired, no log line named a slow client, and nothing bounded how long the four would have gone on. Four sockets and no credentials take the only write endpoint this service has offline for as long as the attacker cares to hold them. |
| **Root Cause** | `MAX_CONCURRENT_UPLOADS` is a semaphore over how **many** uploads are in flight, and the constant's own docstring justified the number 4 purely on resident memory — "one upload at the 25 MiB limit is ~50 MiB resident ... four is ~200 MiB". It never asked what happens when a slot is held by a request that never becomes resident bytes. The slot was taken before the body was read, `_bounded_stream` raised only once the ceiling had actually arrived and never because it had not, and uvicorn applies no read timeout to a request body — so nothing in the whole path could observe a request that was making no progress. The number chosen to make the memory bound tight is exactly what makes the availability bound cheap to exhaust: a smaller concurrency limit is a *better* memory bound and a *worse* denial-of-service bound, and one constant was credited with both. |
| **Fix** | Two bounds, both at the seam that can see what they govern. `_bounded_stream` — the one place each chunk passes through — now requires `received >= MIN_UPLOAD_BYTES_PER_SECOND * (elapsed - grace)` and drives `anext` by hand so every read carries its own `UPLOAD_IDLE_SECONDS`, which catches the body that never starts and therefore never iterates. Both refuse `408` through the existing `_refuse`, with their own reason tokens. `upload_read_timeout_seconds(limit)` wraps the whole read as the backstop for the parser's own work, and is **derived** from the floor rate and `max_upload_bytes` rather than being a second constant: a fixed deadline is one number living in two files, which is the defect logged below this one. A fixed 30 s deadline was rejected for that reason and because, at the committed 25 MiB limit, it refuses any client slower than 7 Mbit/s. |
| **Generalizable Rule** | A bound on *how many* says nothing about *how long*, and a resource is held for the product of the two. When a limit is justified by one dimension of a cost, name the other dimension out loud and say what holds it — and put the rule where that dimension is observable. Concurrency is visible at the semaphore; progress is only visible where the bytes arrive, so a rule about progress written anywhere else is a rule that cannot fire. |

```diff
-    received = 0
-    async for chunk in request.stream():
-        received += len(chunk)
+    started = time.monotonic()
+    received = 0
+    chunks = request.stream().__aiter__()
+    while True:
+        async with asyncio.timeout(UPLOAD_IDLE_SECONDS):
+            chunk = await anext(chunks)
+        received += len(chunk)
+        if received < MIN_UPLOAD_BYTES_PER_SECOND * (
+            time.monotonic() - started - UPLOAD_READ_GRACE_SECONDS
+        ):
+            raise _UploadTooSlow
```
`apps/api/stepkit_api/routers/guides.py:299` · verified: 408 at 2.4 s, concurrent legitimate upload 202 at 0.0 s

---

### B-018 — A 35 KB upload decided whether a restart stranded a job in `claimed`  [phase 0 / task P0-12 / M3 SEC]

| Field | Detail |
| :--- | :--- |
| **Symptom** | A self-authored 33,760-byte PDF of 200 pages at 39.8 Mpx each — under `MAX_PAGES`, under `MAX_PIXELS`, so every D-021 guard accepted it — was uploaded, and the worker was stopped mid-ingest. `docker stop` took **60.432 s** and the container exited **137**: it hit the grace wall and PID 1 was SIGKILLed. The last event the worker logged was `worker.signalled`; no `worker.stopped` line was ever written. The job was left `RASTERIZED | claimed | attempts 0` and the guide frozen at `RECEIVED` with **no error recorded anywhere**, for the full five-minute `VISIBILITY_TIMEOUT`. That is verbatim the outcome `worker/stepkit_worker/loop.py` calls "the exact failure shape this project treats as its worst", and the outcome the `stop_grace_period` comment claims to prevent. |
| **Root Cause** | One number lived in two files that nothing related. `infra/docker-compose.yml` set `stop_grace_period: 60s`; `adapters/ingest/pdf.py` set `INGEST_TIMEOUT_SECONDS = 120.0`; and `loop.py` states in prose that the drain finishes the job it claimed, so its worst case **is** that ingest timeout. The two halves disagreed by a factor of two, and **the uploader picked which half was right**, because the uploader picks the page count. Both files were individually correct and individually reviewed; the relation between them existed only in a docstring, and a contract in a docstring is enforced by nobody. 733 tests related no pair of them, which is why they drifted without a signal. |
| **Fix** | `stop_grace_period` is raised to `180s` and **derived in the file**: 120 s of `INGEST_TIMEOUT_SECONDS`, plus 40 s for one page's render past that deadline (`asyncio.timeout` cannot interrupt work already inside `to_thread`, and `MAX_PIXELS` permits 40 Mpx), plus 20 s for the commit, the fenced `complete` and the final log line. More importantly the relation is now **assertable**: `tests/test_infra.py` reads the value out of the compose file, imports the ingest constant and requires the grace to exceed it by that margin. Adding a `release` to `ports.JobQueue` so a drain could hand the job back was rejected — that port is locked (D-015), and the trade is logged rather than taken. |
| **Generalizable Rule** | When one quantity is split across two artefacts in different languages — a YAML timeout and a Python constant, a migration and a model, a Dockerfile and a settings default — the documentation that relates them is not the relation; it is a note about a relation nobody checks. Derive one from the other, or write the test that reads both and asserts the inequality. If neither is possible, the number is not one number and the design should say which half wins. |

```diff
-    stop_grace_period: 60s
+    stop_grace_period: 180s
+# tests/test_infra.py:
+assert grace >= INGEST_TIMEOUT_SECONDS + DRAIN_MARGIN_SECONDS
```
`infra/docker-compose.yml:189` · `tests/test_infra.py` · planted `30s`, red: `assert 30.0 >= (120.0 + 60.0)`

The same stop against the fixed value: **87.510 s**, exit **0**, `worker.stopped` written, the job `RASTERIZED | done` with its successor `LAID_OUT | pending` and nothing left `claimed`. The drain genuinely needed 87 s, which is why 60 s was not merely untidy.

---

### B-019 — The three routes a stranger reads from were bounded by nothing, and `/healthz` was the first thing to fall over  [phase 0 / task P0-13 / M4 SEC]

| Field | Detail |
| :--- | :--- |
| **Symptom** | Measured against the running stack, from one host over loopback. A ~90-byte `GET /blobs/<key>` returned **130,724 bytes** — a ~1450x amplifier, and roughly **75x cheaper in attacker bandwidth** than the upload lever B-017 closed two days earlier. 100 concurrent anonymous GETs on a single key drove `/healthz` from **4.8 ms to 4.83 s**: 48% of the compose healthcheck's 10 s timeout, from one machine, with no authentication and nothing stored. The same flood reproduced in the test harness against `/g/{slug}`: a reader arriving mid-flood waited **3.98 s** for a page that takes tens of milliseconds idle. |
| **Root Cause** | Two halves, and the pair is the finding. **(a) The asymmetry.** `POST /guides` — the one route where a stranger *spends* resources — is bounded five ways: a 25 MiB ceiling (D-025.2), a counting stream, a 4-slot semaphore, a 128 KiB/s floor rate and a derived read deadline (D-030). The three routes M4 added, where a stranger *extracts* resources, are bounded zero ways. Nobody decided that; the write edge was audited twice and the read edge was never asked the question, because "reads are cheap" is true per request and false per second. **(b) The control that was credited anyway.** `player.py` and D-026.3 credit the `If-None-Match` fast path with bounding the cost of a repeat scan, and `/blobs/{key}`'s content-hash `ETag` inherited that credit. Both are real optimisations and neither is a bound: **they fire only when the caller sends the header**, and a caller who wants the bytes does not. That is `MAX_CONCURRENT_UPLOADS` being credited with bounding duration (B-017) wearing a different hat. Compounding both: `read_blob` read the whole file into memory before answering, so the amplification was paid in resident bytes as well as in wire bytes; and `/healthz` drew from the same 15-connection pool (`pool_size=5, max_overflow=10`) as the routes under load, so the liveness signal was not independent of the thing it reports on. |
| **Fix** | **One bound on the surface, not three patches.** `public_read_slot` (`deps.py`) is a dependency mounted on `blobs.router`, `page.router` and `qr.router`: 16 concurrent reads, 1.0 s of patience, then 503 with `Retry-After` through the one refusal shape (D-026.6). Sixteen is sized by the demo it must never refuse — a page plus eight images is at most seven concurrent over HTTP/1.1 — and sits one above the connection pool, because `/blobs/{key}` needs no connection at all. `read_blob` serves a `FileResponse`; the docstring's reason for reading first ("a 304 decided first would answer a key that names nothing") is satisfied by a stat and a **16-byte** read, which the magic-number sniffer (D-032.1) needs anyway. `/healthz` gets its own engine and therefore its own pool. Rejected: a rate-limit dependency (no new dependency), and three per-route bounds (a bound written into three handlers is three decisions, and the fourth route is whatever its author remembered). |
| **Generalizable Rule** | **A cost control that only fires when the caller cooperates is an optimisation, not a bound.** Conditional requests, pagination defaults, client-side caching and compression all make the *well-behaved* case cheap and say nothing about the case that matters. Before crediting one in a decision record, finish the sentence "an attacker who declines to do X still gets —". And the sibling rule the asymmetry exposes: **audit the read surface and the write surface against the same question.** The instinct is to count what a stranger can *send* you, because that is where the bytes arrive; the cheaper lever is usually what they can make you *send them*. The measurement that settles it is bytes-out over bytes-in, per route, and the route that wins it is rarely the one with the upload form on it. |

```diff
-    data = await blobs.get(ref)          # the whole file, resident, per request
-    return Response(content=data, ...)
+    head = await asyncio.to_thread(_read_head, path)   # 16 bytes, for the sniffer
+    return _BlobFileResponse(path, media_type=sniff_content_type(head), headers=headers)

-router = APIRouter(tags=["blobs"])
+router = APIRouter(tags=["blobs"], dependencies=[Depends(public_read_slot)])

-    engine = resources(request).engine        # /healthz, sharing the request pool
+    engine = resources(request).health_engine
```
`apps/api/stepkit_api/deps.py` · `routers/blobs.py` · `routers/page.py` · `routers/qr.py` · `main.py`

**After, against the same live stack:** `/healthz` under the same 100 concurrent blob
reads is **max 351 ms, median 36 ms** (idle: max 5.5 ms, median 5.0 ms) — down from
4.83 s. All 100 flooders still got 200; the bound queues and drains, it does not refuse
ordinary load. One scan — the page plus all eight images, issued concurrently — is
**nine 200s in 56 ms**. The per-request amplification is unchanged at ~1151x and always
will be: a picture is bigger than a request for it. What is bounded is how many of them
are in flight.

**The test that holds it is not "a seventeenth request gets 503."** That asserts a
semaphore exists. `test_a_flood_of_anonymous_reads_cannot_queue_a_legitimate_reader`
floods the page route with 1000 requests and measures what a *reader* experiences.
Planted the revert — deleted `dependencies=[Depends(public_read_slot)]` from all three
routers — and it went red: `a reader waited 3.90s behind a flood of 1000`, against 1.13 s
with the bound and a 2.5 s threshold. **At the flood size first written (150) the planted
revert stayed green at 0.57 s**, which is why the constant was measured rather than
chosen, and is the reason this paragraph exists.

---

