# Design Notes

## 1. Shared Principles

- **Stdlib only**: neither plugin requires third-party packages at runtime, avoiding dependency conflicts inside the Hermes gateway environment.
- **Fail-open**: any unexpected exception inside a hook is caught, logged to `~/.hermes/logs/<plugin>.jsonl`, and returns `None` so an agent session is never bricked by a quality gate.
- **Per-turn `HERMES_HOME` resolution**: Hermes Desktop runs a single gateway process across profiles, so both plugins resolve logs via `hermes_constants.get_hermes_home()` rather than relying solely on `os.environ["HERMES_HOME"]`.
- **Task-relative path resolution**: relative paths passed to `write_file`/`patch` are resolved against the task's working directory (`tools.file_tools._resolve_path_for_task`), not the gateway process cwd.

---

## 2. `tdd-gate`: State Machine & Formal Verification Finding (v0.2.2)

`tdd-gate` tracks a small per-session state machine:
- `loaded: bool` — whether `skill_view(name="test-driven-development")` has been called.
- `nudged: bool` — whether the one-time load gate has already fired.
- `windows: dict[Path, str]` — per-Git-root RED window for Stage 2 (`open` after a failing test run, `closed` after a passing test run).
- `mode: "tdd" | "refactor" | "off"` — active enforcement mode.
- `blocks: int` — hard cap (`MAX_BLOCKS = 6`) to prevent deadlocks.

### The `off_not_absorbing` bug

The docstring promised `tdd-gate off: <reason>` disables the gate *for the session*. However, when the state machine was modeled in Lean 4 and checked with differential testing against Python, the model exposed a counterexample: declaring `tdd-gate off` followed by `tdd-gate refactor` silently switched `mode` back from `"off"` to `"refactor"` (and a subsequent RED run returned it to `"tdd"`).

v0.2.2 fixed this via TDD: once `mode == "off"`, any non-`off` declaration is ignored and logged as `declare_ignored`, keeping `off` strictly absorbing for the rest of the session.

---

## 3. `mutation-check`: Why Scratch Copies & Clean Env Matter

- **Scratch copy decides GREEN, not stdout text**: LLM tool output can contain mixed logs, warnings, or partial pytest invocations. `mutation-check` copies the repo to a scratch directory and runs `pytest -x -q -p no:cacheprovider` itself to establish a trustworthy baseline before mutating anything.
- **Unsetting `PYTHONPATH` and disabling `.pyc` writes**:
  - Hermes's terminal environment may export `PYTHONPATH` pointing to Hermes's runtime venv, which can break target repositories' own virtualenvs. `mutation-check` strips `PYTHONPATH` before invoking target `pytest`.
  - Writing two mutants within the same second can fool Python's `.pyc` timestamp check; setting `PYTHONDONTWRITEBYTECODE=1` eliminates stale bytecode false passes.
- **Changed-line prioritization**: `git diff -U0 HEAD` identifies lines modified in the current working tree. Mutants on those lines are always tested first so that if the 22-second budget runs out on a larger file, the most relevant lines were already checked.
- **Untouched-line etiquette**: surviving mutants on lines the agent did *not* change are tagged `(line you did not change)`, and the appended prompt instructs the agent to compare with the spec and report suspected bugs rather than blindly freezing existing behavior with a test.