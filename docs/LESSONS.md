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
