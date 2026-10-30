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
