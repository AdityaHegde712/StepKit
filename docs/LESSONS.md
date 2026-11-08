# Lessons

Design-decision corrections made during this project. One entry per correction, written to be read later by a human, not by an agent.

Entries are scored 1-5 on the proposal that was corrected: `5` Principal/Staff · `4` Senior · `3` Mid · `2` Junior · `1` fragile anti-pattern.

---

### L-001 — Three ingestion modalities before one is proven  [scored 2/5]

| Field | Detail |
| :--- | :--- |
| **My Original Call** | Ship PDF, CAD (STEP/glTF), and part-photo ingestion all in v1, because the product brief listed all three as inputs and they felt like variations on one "ingest" feature. |
| **Failure Mode** | They are not variations — they are three unrelated subsystems sharing only an output type. CAD alone is roughly 90% non-ML plumbing: AP242 vendor variance, unit and up-axis normalization (STEP stores no up-axis, so you choose one and live with it), tessellation tolerance tuning, and shipping OCCT/CadQuery wheels that are heavy enough to break free-tier container limits. The available tooling is pre-release or hobbyist. Concretely: ~2-3 weeks spent to arrive exactly where Assemblio and Cadasio already are, while the PDF path — the only one with ML novelty — stays unfinished. The predictable end state is three half-built ingestors and nothing demoable. |
| **Better Design** | Phase the modalities. PDF only in v1, fully evaluated against public ground truth. Define an `Ingestor` Protocol on day one so additional modalities are new implementations rather than a restructure. CAD dropped permanently (commodity, competitor-owned); part photos deferred to Phase 6. |
| **Why It Wins** | A narrow system that works end to end is evidence. Three broad ones that do not are a story about effort. The Protocol costs about an hour and buys the extensibility that the broad build was trying to buy with weeks. The trade-off accepted: the demo shows a single input type on day one, and some real customers with only CAD assets cannot be served. |
| **Generalizable Rule** | Count subsystems, not features. If a "feature" has its own file format, its own failure modes, and its own libraries, it is a subsystem — sequence it, and prove one before starting the next. |

**Decided in:** `.agent-tasks/DECISIONS.md` D-002 · surfaced during DISCOVER, before any code.

---

### L-002 — "Generate illustrations" taken at face value  [scored 2/5]

| Field | Detail |
| :--- | :--- |
| **My Original Call** | The source brief says StepKit "generates consistent illustrations". The literal reading is a diffusion model producing step artwork, which is the demo-friendly interpretation and the one that sounds most impressive. |
| **Failure Mode** | Image models cannot render a *specific* physical product's parts with technical accuracy. They produce something that looks like an assembly diagram and shows the wrong bracket, the wrong screw count, or the wrong orientation. For assembly instructions that is the worst available failure mode: confidently wrong output in a domain where 12% of people already injure themselves. It also cannot be evaluated — there is no ground truth for an image that was invented. |
| **Better Design** | Extract and normalize the manufacturer's existing artwork: detect diagram regions, crop at high DPI, deskew, trim whitespace, normalize contrast, auto-zoom to the active part. Generation, if explored at all, is a clearly-labelled research spike that never touches the publish path. |
| **Why It Wins** | Output stays faithful to artwork the brand already approved, which is also the only version a brand would ever sign off on. Extraction is deterministic, so it can be measured against labelled data and regressions can be caught in CI. The trade-off accepted: visual quality is capped by the source PDF, and bad scans stay bad. |
| **Generalizable Rule** | When a spec says "generate", ask what the ground truth is. If you cannot name a correct answer to compare against, you are not building a feature — you are building an unfalsifiable claim. |

**Decided in:** `.agent-tasks/DECISIONS.md` D-003.

---

### L-003 — I verified a sanitiser with the inputs it was built for  [my error, scored 2/5]

| Field | Detail |
| :--- | :--- |
| **My Original Call** | P0-06 shipped `summarise_failure`, which redacts secrets out of an exception before it is written to `guides.last_error`. I did not take the implementer's word for it — I wrote my own probe, fed it a DSN with a password and a Windows absolute path nested through a cause chain, watched the credential, host and path all disappear, and reported the control verified. |
| **Failure Mode** | Both of my inputs were the two forms the redactor's two regexes were written against. The M1 security sweep fed it the forms nobody had thought about, and I reproduced every one: `str()` on any SQLAlchemy `StatementError` appends `[SQL: ...]` and `[parameters: ...]`, so a CHECK violation on a stage insert publishes the live schema and the bound row values. A Pydantic `ValidationError` embeds `input_value=` verbatim, so a value lifted out of an attacker's PDF is reflected straight back. Control characters, CR/LF and ANSI escapes pass through untouched — into a field the worker logs, which is log-line forgery, and which an operator's terminal renders. A libpq keyword DSN (`password=hunter2`) and a UNC path both survive in full, because the regexes require a URL scheme and a drive letter. |
| **Better Design** | Deny by default. A sanitiser must not be handed a string and asked to clean it; it must *construct* the string from fields it chose — exception type, a per-type message extractor, frame basenames — so an unknown exception class with a hostile `__str__` is quiet by default instead of leaking until somebody writes another regex. |
| **Why It Wins** | Every one of the five leaks is the same structural bug: an allowlist problem solved with a denylist. A denylist sanitiser is only ever as good as the last input somebody imagined, and the next exception type is always unimagined. The trade accepted is less diagnostic detail in `last_error` — paid back by keeping the full chain on `__cause__` for local debugging. |
| **Generalizable Rule** | A probe drawn from the implementation tests the implementation; only a probe drawn from the *threat* tests the control. Before trusting a sanitiser, name the inputs its author did not have in mind — and if you cannot name any, you are not qualified to sign it off yet. |

```diff
- # verified: DSN with password, Windows absolute path -> both redacted. Control verified.
+ # Those were the two shapes the two regexes were written for.
+ # Unverified and leaking: StatementError SQL + bound parameters, ValidationError
+ # input_value, C0/C1 controls, ANSI escapes, libpq keyword DSNs, UNC paths.
```
`packages/core/stepkit_core/pipeline/runner.py:126`

**Related:** this is B-007 for the third time — a guard proven by an example drawn from the guard's own design. B-007 was my error too. The rule did not stick because I wrote it about *guards* and then applied it to a *sanitiser* without noticing they are the same shape.

### L-004 — A stage label where the problem was arity  [scored 2/5]
| Field | Detail |
| :--- | :--- |
| **My Original Call** | Yours, at the M1 gate: let the runner own output replacement, and inject a stage-label flag into the output so the write path can dispatch on it. |
| **Failure Mode** | C1 survives it unchanged. `OutputRepository.replace` already received `stage`; dispatching was never blocked. `ENRICHED` writes two things — `parts` rows and `steps.instruction_text` on rows `SEGMENTED` owns — and a flat `rows` sequence has one slot. The clear-before-insert still runs after the enricher wrote the text, still nulls it, and the stage still cannot reach `DRAFTED`. |
| **Better Design** | A frozen `StageOutput(rows=(), patches=())` returned by every stage, handed whole to one transactional write (D-018). |
| **Why It Wins** | It fixes the representation rather than the dispatch. Both fields default empty, so the seven single-output stages are untouched; a stage with only `patches` is an enrichment by its shape, so nothing branches on status to write correctly. The trade-off accepted: every stage signature changes. Cheap at M1 with zero stages written, expensive after P0-07/08/09. |
| **Generalizable Rule** | When a call site cannot express what the caller produced, add the missing *slot*, not a flag describing what is already in the signature. |

Prior art confirms the shape: the classic Unit of Work keeps two collections, new records
and modified records, flushed in one transaction
(<https://www.codeproject.com/Articles/581487/UNIT-of-Work-Design-Pattern>), and an
aggregate root with new child rows plus updated existing rows is the canonical
single-commit unit
(<https://www.cleverence.com/articles/oracle-documentation/unit-of-work-basics-6382/>).

```diff
- rows = await stage_fn(guide, self._outputs)
- if stage in STAGE_OUTPUT_ROWS:
-     await self._outputs.replace(guide_id, stage, rows)
+ output = await stage_fn(guide)
+ await self._outputs.replace(guide_id, stage, output)
```
`packages/core/stepkit_core/pipeline/runner.py:247`

---

### L-005 — A "walking skeleton" built bottom-up is not a walking skeleton  [owner's correction, scored 5/5]

| Field | Detail |
| :--- | :--- |
| **My Original Call** | Phase 0 decomposed into 16 tasks ordered by layer: domain models, then persistence, then the queue, then the pipeline, then the API, then the worker, then containers, and only then the player, the QR code and CI. Each task's seam was correct before anything was built on it, and the dependency ordering never had to be revised. I defended the pace as the cost of a quality protocol. |
| **Failure Mode** | Nothing was demonstrable until commit 20 of 20, on day 9. The owner's stated priority is *"demonstrability followed by iterating for technical depth"* — the plan inverted it exactly. The concrete cost is not slowness, it is **the absence of a feedback signal**: for nine days no one could see the product, so no scope error, no interaction mistake and no wrong assumption about what the artifact should feel like could possibly surface. A bottom-up plan defers every learning opportunity to the end, which is where it is most expensive to act on. The owner is building a portfolio artifact; for nine days there was nothing to show. |
| **Better Design** | A real walking skeleton: the **thinnest end-to-end thread that runs**, demonstrable from day one, with every layer deliberately and visibly bad. Hard-code a guide. Serve one ugly page. Encode a QR to it. Scan it with a phone. *Then* replace each layer in place while the thread keeps running. |
| **Why It Wins** | The thread is the integration proof, and it exists before there is anything to integrate — so integration risk is paid down first rather than discovered last. Every subsequent task becomes a replacement inside a system that already works end to end, which is also the only state in which "did this break the demo?" is a question you can answer in seconds. The trade-off it accepts is real and I should have named it: some early work is deliberately thrown away, and the seams get designed under less information. This project chose the opposite trade and got correct seams at the price of nine blind days. |
| **Generalizable Rule** | A walking skeleton is defined by **reaching both ends**, not by being small. If the plan's first demonstrable moment is not in its first slice, the plan is bottom-up layering wearing the name — rename it or re-order it, but do not let the label hide the inversion. |

The correction is the owner's and it is exact: depth-before-demonstrability does not merely delay a
walking skeleton, it **contradicts the pattern's definition**. I had described the symptom (nothing
to show until the end) and scored the decomposition 3/5 for it, while still treating the ordering as
defensible. It was not. The dependency ordering was sound; the *slicing* was wrong. Those are
different axes and I had collapsed them.

**Acted on, same day:** Phase 0's remaining tasks were re-ordered to put the scannable thread first.
See `.agent-tasks/TASKS.md` and PLAN.md's M4 entry.

---
