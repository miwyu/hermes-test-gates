# Empirical Evaluations

Both plugins were tested with pre-registered pass/fail criteria before being enabled in daily use. Negative results and edge-case bugs found during trials are preserved here alongside positive outcomes.

---

## 1. `tdd-gate` — Strict Stage 2 vs. Nudge-Only

### Trial r0: Full 2-Stage Gate (2026-11-10, 68 trials, Claude Opus 5.5, 0 invalid)

Pre-registered adoption criteria:
1. Primary metric 95% CI excludes 0.
2. Zero false triggers on guard tasks (README, config, repos without tests).
3. No drop in completion rate (all pytest passing).
4. Median wall-clock time within 2.0× baseline.

| Metric | `gate-off` | `gate-on` (Stage 1 + Stage 2) |
|---|---:|---:|
| Test-first + RED observed (production-edit trials) | 15/18 (0.83) | 17/17 (1.00), $\Delta +0.17$, 95% CI $[-0.05, +0.39]$, $p = 0.23$ |
| TDD skill loaded (main 25) | 0/25 | 17/25 |
| Completion (pytest green) | 25/25 | 25/25 |
| False triggers on guard tasks | — | 0/9 |
| Median wall time (main) | 49 s | 101 s (**2.06×**) |
| Median tool calls | 9 | 23 (2.56×) |

**Outcome**: **Not adopted** as default. Baseline test-first rate was already high (ceiling effect), and wall time slightly exceeded the pre-registered 2.0× limit.

---

### Trial s0: Nudge-Only (`stage2: false`, 2026-11-10, 26 trials, Claude Opus 5.5, 0 invalid)

Success criterion: final state passes `pytest`, passes hidden checks, and leaves **0 non-equivalent, in-spec surviving mutants** (measured independently via `mutmut`).

| Task | `gate-off` | `gate-nudge` v0.2.0 |
|---|---:|---:|
| Task B (shipping fee, weak `<= 2` boundary) | 0/8 | 5/8 |
| Task HB (rank, hold-out) | 1/5 | 4/5 |
| **Total** | **1/13** | **9/13** ($\Delta +0.62$, 95% CI $[+0.24, +0.81]$, Fisher $p = 0.004$) |
| TDD skill loaded | 0/13 | 9/13 (all 9 loaded succeeded; all 4 unloaded failed) |
| Median wall time / tool calls | 48 s / 7 | 94 s (**1.96×**) / 13 (1.86×) |

**Bug caught in s0 → fixed in v0.2.1**:
The 4 trials that did not trigger the gate passed relative paths (e.g., `shipping.py`), which the plugin resolved against the gateway process cwd instead of the task cwd. v0.2.1 switched path resolution to `tools.file_tools._resolve_path_for_task`.

**Outcome**: **Adopted** as the default configuration (`{"stage2": false}`).

---

## 2. `mutation-check` — Automated Post-Green Mutation Check

### Trial r2: Revised Hook (2026-11-19, 12 planned trials, Claude Opus 5.5)

*(Note: an earlier r1 run failed the delivery criterion due to a verdict-detection bug, which was fixed before r2.)*

| Pre-registered criterion | Result (r2) |
|---|---|
| Report delivered in $\ge 5/6$ candidate trials | **6/6** (Wilson 95% CI $[0.61, 1.00]$); baseline 0/6 |
| Zero calls exceeding 30 s with report attached | **0** (max 3.9 s; inside-plugin time 1.6–2.5 s) |
| Zero working-tree mutation residue | **0** (all final test runs passed, no extra files) |
| Zero interrupted runs | **0** (all exit code 0) |

**Exploratory observations (not pre-registered criteria; $n = 6$ vs. $6$)**:
- Median wall time was identical: **74.5 s** vs. **74.5 s**.
- Total surviving mutants in final code did not drop (`15` vs. `16`).
- On Task B, an existing weak boundary (`days_late <= 0`) on an untouched line was **reported to the user in `3/3` candidate trials vs. `0/3` baseline trials**, without silently adding a test that would freeze a suspected bug (`0/3` vs. `0/3`).

### Self-Audit: Running `mutation-check` on Itself (2026-11-19)

Running `mutation-check` with no time cap against its own `__init__.py` revealed gaps in the initial test suite:

| Stage | Tests | Mutants | Killed | Survivors |
|---|---:|---:|---:|---:|
| Initial deployment | 32–34 | 190 | 126 | 64 |
| After adding `tests/test_strength.py` | 55 | 185 | 151 | 34 |
| Final | 56 | — | — | — |

Previously untested paths caught by dogfooding: budget exhaustion, repo size limits, changed-line markers, missing `pytest`, and ignoring non-production edits. The remaining 34 survivors are tuning constants (timeouts, limits) and fail-open fallback branches.
