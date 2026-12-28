# hermes-test-gates

> **Pack 0.2.0** — `tdd-gate` 0.3.0 and `mutation-check` 0.2.0. [Changes](CHANGELOG.md) · [Upgrade and rollback](docs/migration.md)

Two zero-dependency, fail-open [Hermes Agent](https://hermes-agent.nousresearch.com/) plugins that enforce testing discipline via lifecycle hooks instead of relying on the LLM to remember a skill prompt:

- **`tdd-gate`** (`pre_tool_call` + `post_tool_call`): catches production-code edits in repositories that already have tests, nudging the agent to load TDD discipline (default) or gating edits behind an observed failing test run (opt-in strict mode).
- **`mutation-check`** (`transform_tool_result`): after a supported full-suite `pytest` invocation in an explicitly trusted root, copies the repository to a scratch directory, applies single-site AST mutations to the Python files edited in the session, and appends surviving mutants directly to the test output the model is about to read.

Both plugins use the Python standard library only, apply mutations only to copies (not a sandbox), fail open on any internal error, and ship with pre-registered A/B evaluation results—including negative findings and explicit limits.

---

## 日本語サマリー（Japanese Summary）

LLM に「TDD を守って」「テストの強さを確かめて」とスキルやプロンプトでお願いしても、肝心の編集やテスト完了の瞬間に忘れられがちです。このリポジトリは、**モデルの記憶ではなく Hermes Agent のツールフックで品質ゲートを挟む**2つのプラグインをまとめています。

- **`tdd-gate`**：テストを持つリポジトリで本番コードを編集しようとした瞬間に介入します。事前登録実験の結果、毎回の RED 強制は所要時間が 2.06 倍に膨らみ見送りとなったため、**初回1回だけ止める軽量モード（`stage2: false`）**をデフォルトにしています。旧版の実験では、仕様内の非等価な生存変異体がゼロだった試行は `1/13 → 9/13`、所要時間の中央値は1.96倍でした。本バージョンでは同じ実験を再実施していません。
- **`mutation-check`**：信頼するリポジトリの絶対パスを `trusted_roots` に登録すると、ルートでの全件 `pytest` 実行をきっかけに、複製上で再テストしてから変異を検査します。対象指定時は実行しません。複製は権限の隔離ではなく、テストから外部サービスなどにアクセスできます。

**更新する方へ：** Pack 0.2.0では `mutation-check` の自動検査はPOSIX環境でのみ動作し、信頼設定がなければ実行されません。[移行・復旧手順](docs/migration.md)をご覧ください。

---

## How They Fit Together

```text
  write_file / patch (production code in a git repo with tests)
        │
        ▼
  [ tdd-gate ] ── pre_tool_call: block once to load TDD discipline
        │         (optional stage2: require an observed RED test run)
        ▼
  Supported full pytest invocation → GREEN baseline on trusted copy
        │
        ▼
  [ mutation-check ] ── transform_tool_result: copy repo to scratch,
        │               mutate edited Python files within a 22s budget,
        ▼               append surviving mutants to the tool result
  Model reads test output + surviving mutants before reporting done
```

---

## Installation

### Plugin Pack (fresh installation)

For an existing installation, read the [migration guide](docs/migration.md) first. For a new installation, inspect the pinned sources before approving each plugin:

```bash
git clone --branch v0.2.0 https://github.com/miwyu/hermes-test-gates.git
cd hermes-test-gates
hermes plugins pack show ./hermes-pack.yaml
hermes plugins pack install ./hermes-pack.yaml
```

Configure `trusted_roots` as described below before expecting automatic mutation reports. Restart Hermes after installation.

### Alternative: manual copy (fresh default profile only)

Run from the root of a checkout containing the plugin versions above. Do not run these commands over an existing installation. For existing installations see [migration](docs/migration.md).

```bash
(
  set -eu
  dest="$HOME/.hermes/plugins"
  mkdir -p "$dest"
  for name in tdd-gate mutation-check; do
    if [ -e "$dest/$name" ] || [ -L "$dest/$name" ]; then
      echo "Existing $name: follow the migration guide instead." >&2
      exit 1
    fi
  done
  cp -R plugins/tdd-gate "$dest/tdd-gate"
  cp -R plugins/mutation-check "$dest/mutation-check"
)
```

Only after both copies succeed, configure trusted roots as described below, then enable the plugins:

```bash
hermes plugins enable tdd-gate
hermes plugins enable mutation-check
```

Restart Hermes (fully quit and reopen Desktop) to load the new code.

---

## Plugin Overview & Configuration

### 1. `tdd-gate` (`plugins/tdd-gate/`)

- **Hooks**: `pre_tool_call`, `post_tool_call`
- **Scope**: Only gates production code files inside a git repository that already contains tests. Test files, documentation, config files, repositories without tests, and `~/.hermes/skills/` are exempt.
- **Modes** (`plugins/tdd-gate/settings.json`):
  - `{"stage2": false}` (**default, nudge-only**): blocks the first production edit once per session if the `test-driven-development` skill has not been loaded, returning a concise 5-step TDD checklist and asking the agent to load the skill.
  - `{"stage2": true}` (**opt-in strict RED window**): after the initial load gate, production edits are allowed only while the RED window is open (opened by a failing test run; closed by a passing test run). Only JSON boolean `true` opts in. Missing, unreadable or malformed settings use nudge-only. RED/GREEN belongs to one session and Git root; the first nudge, cap and declarations remain session-wide. Use a direct terminal test command from the target repository (task cwd, `workdir` or simple `cd DIR && ...`); only simple invocations with recognized flags (e.g. `-q`) and existing in-repo paths or node IDs update the window. Package selectors (`--pyargs`), unknown options, shell expansions and complex wrappers are ignored.
- **Escape hatches** (both logged to `~/.hermes/logs/tdd-gate.jsonl`):
  - `echo "tdd-gate refactor: <reason>"` — allows edits under GREEN until the next RED run.
  - `echo "tdd-gate off: <reason>"` — disables the gate for the remainder of the session (`off` is absorbing: a later `refactor` declaration cannot re-enable the gate).
- **Deadlock guard**: `MAX_BLOCKS = 6` per session; past the cap the gate fails open and logs `fail_open_cap`.

### 2. `mutation-check` (`plugins/mutation-check/`)

- **Hooks**: `transform_tool_result`
- **Opt in per repository**: by default no project is trusted. Put `settings.json` next to the installed `mutation-check/__init__.py` before editing, for example:

  ```json
  {"trusted_roots": ["/absolute/path/to/repo"]}
  ```

  Use exact absolute Git roots, not parent folders or globs. Missing or invalid settings grant no trust.
- **Scope**: production `.py` files edited via `write_file` or `patch` in this session. From the trusted root use `pytest`, `py.test`, `python -m pytest` or `python3 -m pytest`, optionally with separate `-q`, `-v`, `-x` flags. An unquoted `cd DIR &&` (simple ASCII paths only, no `..` components, `CDPATH`, quoting or shell expansions) or `workdir` can identify the root. A simple `import subprocess; subprocess.run(['pytest'])` with literal list arguments is also recognized. A matching pytest summary (including elapsed seconds) must also be visible; missing output, launcher errors and unsupported exit codes skip the check. This is evidence of execution, not the verdict: a separate full baseline must pass on the copy. `py.test` is an executable alias only, not a Python module. Selectors, paths, node IDs, collection/help/version flags, subdirectory runs, background commands and unsupported wrappers are skipped rather than widened.
- **Mutation operators**: `if`/`while` condition flips (`True`/`False`), comparison operator swaps (`<`, `<=`, `>`, `>=`, `==`, `!=`, `is`, `in`), boolean operator flips (`and` ↔ `or`), numeric constants (`n -> n + 1`). Changed lines (`git diff HEAD`) are prioritized before untouched lines.
- **Safety & time budget**:
  - **Only trust code you would run repeatedly.** Mutations are written under scratch (`~/.hermes/cache/scratch/` by default), not to the checkout. This is **not a sandbox**. The interpreter, pytest plugins, `conftest.py` and tests may execute arbitrary code with the user's permissions, inherited environment (except `PYTHONPATH`), network, files, databases and API access. Copies may contain ignored/private files. Keep scratch outside the repo.
  - Skips silently if the repo exceeds 3,000 files or 30 MB, if the baseline suite fails or takes > 4.0 s, or if no `pytest` interpreter is found.
  - POSIX only: a 22 s deadline covers worker startup, scans, interpreter search, diffs, copying, baseline, one-at-a-time mutation checks and result delivery. The parent terminates the worker process group on deadline and leaves the original result intact. OS scheduling, blocked system calls and cleanup can add latency; this is not a real-time guarantee or containment of deliberately detached processes. Unsupported platforms and symlinked inputs are skipped.
  - pytest exit 0 means survived; exit 1 means killed. Timeouts, other errors and unchecked candidates are separate. `partial` means the list was not completed. Only complete, conclusive runs are cached. Changes to tests or other included files invalidate that cache.
- **Other settings**:
  - `{"enabled": false}` disables the plugin immediately without a restart.
  - Optional `"python"` and `"scratch"` keys override the interpreter path and scratch directory.
- **Logging**: completed checks and worker timeouts go to `logs/mutation-check.jsonl` under the active Hermes home. Early skips may produce no log.

---

## Empirical Evidence (Pre-Registered A/B Evaluations)

These results describe earlier revisions, not this release. Passing the regression suite does not establish the same effect on agent behavior. Full tables and methodology live in [`docs/experiments.md`](docs/experiments.md).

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

The plugins use the Python standard library. To run both suites, use a POSIX host with Git and `pytest` available in the selected Python environment.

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