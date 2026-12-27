# hermes-test-gates

Two zero-dependency, fail-open [Hermes Agent](https://hermes-agent.nousresearch.com/) plugins that enforce testing discipline via lifecycle hooks instead of relying on the LLM to remember a skill prompt:

- **`tdd-gate`** (`pre_tool_call` + `post_tool_call`): catches production-code edits in repositories that already have tests, nudging the agent to load TDD discipline (default) or gating edits behind an observed failing test run (opt-in strict mode).
- **`mutation-check`** (`transform_tool_result`): right after a green `pytest` run, copies the repository to a scratch directory, applies single-site AST mutations to the Python files edited in the session, and appends surviving mutants directly to the test output the model is about to read.

Both plugins use the Python standard library only, never mutate the working tree, fail open on any internal error, and ship with pre-registered A/B evaluation results—including negative findings and explicit limits.

---

## 日本語サマリー（Japanese Summary）

LLM に「TDD を守って」「テストの強さを確かめて」とスキルやプロンプトでお願いしても、肝心の編集やテスト完了の瞬間に忘れられがちです。このリポジトリは、**モデルの記憶ではなく Hermes Agent のツールフックで品質ゲートを挟む**2つのプラグインをまとめています。

- **`tdd-gate`**：テストを持つリポジトリで本番コードを編集しようとした瞬間に介入します。事前登録実験の結果、毎回の RED 強制は所要時間が 2.06 倍に膨らみ見送りとなったため、**初回1回だけ止める軽量モード（`stage2: false`）**をデフォルトにしています（非等価・仕様内の生存変異体ゼロ達成率が `1/13 → 9/13`、$p=0.004$）。
- **`mutation-check`**：`pytest` が緑になった直後、作業ツリーには一切触れずスクラッチ複製へ小さな AST 変異を1件ずつ当て、テストが気づかなかった変更（生き残り）をモデルが読むテスト出力の末尾に自動で追記します（報告到達 6/6、所要 1.6〜2.5 秒、作業ツリー汚染 0）。

どちらも **Python 標準ライブラリのみ・fail-open・単体テスト計 75 本つき** です。

---

## How They Fit Together

```text
  write_file / patch (production code in a git repo with tests)
        │
        ▼
  [ tdd-gate ] ── pre_tool_call: block once to load TDD discipline
        │         (optional stage2: require an observed RED test run)
        ▼
  pytest runs and passes (GREEN)
        │
        ▼
  [ mutation-check ] ── transform_tool_result: copy repo to scratch,
        │               mutate edited Python files within a 22s budget,
        ▼               append surviving mutants to the tool result
  Model reads test output + surviving mutants before reporting done
```

---

## Installation

### Option 1: Install both via Hermes Plugin Pack (pinned by commit SHA)

```bash
git clone https://github.com/miwyu/hermes-test-gates.git
hermes plugins pack show ./hermes-test-gates/hermes-pack.yaml
hermes plugins pack install ./hermes-test-gates/hermes-pack.yaml
```

### Option 2: Manual copy into `~/.hermes/plugins/`

```bash
cp -r plugins/tdd-gate ~/.hermes/plugins/tdd-gate
cp -r plugins/mutation-check ~/.hermes/plugins/mutation-check
hermes plugins enable tdd-gate
hermes plugins enable mutation-check
```

Restart Hermes (or Hermes Desktop) so the gateway loads the newly installed plugins.

---

## Plugin Overview & Configuration

### 1. `tdd-gate` (`plugins/tdd-gate/`)

- **Hooks**: `pre_tool_call`, `post_tool_call`
- **Scope**: Only gates production code files inside a git repository that already contains tests. Test files, documentation, config files, repositories without tests, and `~/.hermes/skills/` are exempt.
- **Modes** (`plugins/tdd-gate/settings.json`):
  - `{"stage2": false}` (**default, nudge-only**): blocks the first production edit once per session if the `test-driven-development` skill has not been loaded, returning a concise 5-step TDD checklist and asking the agent to load the skill.
  - `{"stage2": true}` (**opt-in strict RED window**): after the initial load gate, production edits are allowed only while the RED window is open (opened by a failing test run; closed by a passing test run).
- **Escape hatches** (both logged to `~/.hermes/logs/tdd-gate.jsonl`):
  - `echo "tdd-gate refactor: <reason>"` — allows edits under GREEN until the next RED run.
  - `echo "tdd-gate off: <reason>"` — disables the gate for the remainder of the session (`off` is absorbing: a later `refactor` declaration cannot re-enable the gate).
- **Deadlock guard**: `MAX_BLOCKS = 6` per session; past the cap the gate fails open and logs `fail_open_cap`.

### 2. `mutation-check` (`plugins/mutation-check/`)

- **Hooks**: `transform_tool_result`
- **Scope**: Python files edited via `write_file` or `patch` inside a git repository with tests, triggered when a `pytest` command runs.
- **Mutation operators**: `if`/`while` condition flips (`True`/`False`), comparison operator swaps (`<`, `<=`, `>`, `>=`, `==`, `!=`, `is`, `in`), boolean operator flips (`and` ↔ `or`), numeric constants (`n -> n + 1`). Changed lines (`git diff HEAD`) are prioritized before untouched lines.
- **Safety & time budget**:
  - Runs on a scratch copy (`~/.hermes/cache/scratch/` by default); the working tree is never written.
  - Skips silently if the repo exceeds 3,000 files or 30 MB, if the baseline suite fails or takes > 4.0 s, or if no `pytest` interpreter is found.
  - Hard budget of 22.0 s (below Hermes's default 30 s hook timeout); partial results are explicitly marked `partial`.
- **Configuration** (optional `settings.json` next to `__init__.py`):
  - `{"enabled": false}` disables the plugin immediately without a restart.
  - Optional `"python"` and `"scratch"` keys override the interpreter path and scratch directory.
- **Logging**: one JSON line per check in `~/.hermes/logs/mutation-check.jsonl`.

---

## Empirical Evidence (Pre-Registered A/B Evaluations)

Both plugins were evaluated under pre-registered plans before adoption, rather than kept on intuition. Full tables and methodology live in [`docs/experiments.md`](docs/experiments.md).

| Experiment | Setup | Key Metric | Result | Decision |
|---|---|---|---|---|
| **`tdd-gate` r0** (strict Stage 2) | 68 trials (Opus 5.5) | Test-first + RED / median wall time | `15/18 → 17/17` ($\Delta +0.17$, $p=0.23$); time **2.06×** (exceeded 2× cap) | **Rejected** as default |
| **`tdd-gate` s0** (nudge-only) | 26 trials (Opus 5.5) | Zero surviving non-equivalent in-spec mutants / time | **`1/13 → 9/13`** ($\Delta +0.62$, 95% CI $[+0.24, +0.81]$, Fisher $p=0.004$); time **1.96×** | **Adopted** as default |
| **`mutation-check` r2** | 12 trials (Opus 5.5) | Report delivery / harm | **6/6** delivered (1.6–2.5 s; max 3.9 s); 0 tree pollution; 0 interruptions | **Adopted** |
| **Dogfooding `mutation-check` on itself** | Full uncapped run | Surviving mutants in plugin's own code | Added tests **32 → 56**; survivors **64 → 34** | Added `test_strength.py` |

Two honest caveats from those experiments:
1. In `mutation-check` r2, **total surviving mutants did not drop automatically**; instead, when a weak boundary lived on an *untouched* line, the agent reported the suspected bug to the user (`0/3 → 3/3`) instead of silently freezing it with a test.
2. Evaluations used a single frontier model on small Python repositories. Behavior on larger codebases or other models is not yet benchmarked.

---

## Running Tests

No external runtime dependencies; only `pytest` is needed for the test suites.

```bash
(cd plugins/tdd-gate && pytest -q)
(cd plugins/mutation-check && pytest -q)
```

---

## Design Notes & Formal Verification

See [`docs/design-notes.md`](docs/design-notes.md) for:
- Why `tdd-gate` v0.2.2 made `off` an absorbing state after a Lean 4 state-machine model caught `off_not_absorbing`.
- Why `mutation-check` decides GREEN from its scratch copy rather than trusting tool stdout text, and unsets `PYTHONPATH` / sets `PYTHONDONTWRITEBYTECODE=1`.

---

## License

MIT — see [`LICENSE`](LICENSE).
