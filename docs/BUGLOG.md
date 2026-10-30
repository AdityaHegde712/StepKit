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

_No entries yet — Phase 0 has not started._
