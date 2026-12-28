"""Tests added after running the plugin's own mutation check on itself (64 of 190 changes survived the
first suite). Each test below targets a survivor that guards safety, time or correctness of the report;
tuning constants (timeouts, the 22 s budget value) are deliberately left unpinned.

- size cap: a repo over the file or byte cap is skipped; exactly at the cap it runs; .git does not count
- the scratch copy holds no .git and no virtualenv
- environment for test runs: no PYTHONPATH, bytecode writing off
- find_python: prefers the repo's own venv when it can run pytest, skips one that cannot
- no interpreter with pytest: skipped as no-pytest
- time budget: stops part-way, flags partial, and tried at least one
- timeouts are counted only for runs that timed out
- changed-line flag: a survivor on a changed line is not labelled as untouched, others are
- render: at most MAX_LISTED rows, the rest summarised; nothing to say when nothing was checked
- _attach: JSON without a string "output" gets the text appended, not injected
- hook: a non-production edit does not disable later reports; a non-run tool never triggers;
  relative paths resolve; no internal error is logged on the normal paths; settings reach check()
- `while` conditions get a `while False` mutant
"""
import importlib.util
import json
import os
import stat
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("mutation_check", Path(__file__).parents[1] / "__init__.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)
_tc = importlib.util.spec_from_file_location("test_check_shared2", Path(__file__).with_name("test_check.py"))
tc = importlib.util.module_from_spec(_tc)
_tc.loader.exec_module(tc)
FEES, WEAK, STRONG, make_repo = tc.FEES, tc.WEAK, tc.STRONG, tc.make_repo


def run(root, tmp_path, **kw):
    return mc.check(root, ["fees.py"], python=sys.executable, scratch=tmp_path / "scratch", **kw)


def worktree_files(root):
    return [p for p in root.rglob("*") if p.is_file() and ".git" not in p.parts]


def test_file_cap_skips_over_and_runs_at_the_cap(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    n = len(worktree_files(root))          # .git holds far more files than this and must not count
    monkeypatch.setattr(mc, "MAX_FILES", n)
    assert run(root, tmp_path)["status"] == "done"
    monkeypatch.setattr(mc, "MAX_FILES", n - 1)
    res = run(root, tmp_path)
    assert (res["status"], res["reason"], res["checked"]) == ("skipped", "repo-too-big", 0)


def test_byte_cap_skips_over_and_runs_at_the_cap(tmp_path, monkeypatch):
    root = make_repo(tmp_path)
    size = sum(p.stat().st_size for p in worktree_files(root))
    monkeypatch.setattr(mc, "MAX_BYTES", size)
    assert run(root, tmp_path)["status"] == "done"
    monkeypatch.setattr(mc, "MAX_BYTES", size - 1)
    assert run(root, tmp_path)["reason"] == "repo-too-big"


def test_scratch_copy_has_no_git_and_no_venv(tmp_path):
    root = make_repo(tmp_path)
    (root / ".venv" / "lib").mkdir(parents=True)
    (root / ".venv" / "lib" / "big.py").write_text("x = 1\n")
    run(root, tmp_path)
    copies = list((tmp_path / "scratch").glob("mutcheck-*"))
    assert len(copies) == 1 and (copies[0] / "fees.py").exists()
    assert not (copies[0] / ".git").exists() and not (copies[0] / ".venv").exists()


def test_env_for_test_runs(monkeypatch):
    monkeypatch.setenv("PYTHONPATH", "/somewhere")
    monkeypatch.setenv("KEEP_ME", "1")
    env = mc._env()
    assert "PYTHONPATH" not in env and env["KEEP_ME"] == "1" and env["PYTHONDONTWRITEBYTECODE"] == "1"


def fake_python(path: Path, rc: int):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(f"#!/bin/sh\nexit {rc}\n")
    path.chmod(path.stat().st_mode | stat.S_IXUSR)


def test_find_python_prefers_a_working_repo_venv(tmp_path):
    fake_python(tmp_path / ".venv/bin/python", 0)
    assert mc.find_python(tmp_path) == str(tmp_path / ".venv/bin/python")


def test_find_python_skips_a_venv_without_pytest(tmp_path):
    fake_python(tmp_path / ".venv/bin/python", 1)
    fake_python(tmp_path / "venv/bin/python", 0)
    assert mc.find_python(tmp_path) == str(tmp_path / "venv/bin/python")


def test_no_interpreter_with_pytest_is_skipped(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "find_python", lambda root: None)
    res = mc.check(make_repo(tmp_path), ["fees.py"], scratch=tmp_path / "scratch")
    assert (res["status"], res["reason"]) == ("skipped", "no-pytest")
    assert not (tmp_path / "scratch").exists()


def test_time_budget_stops_part_way(tmp_path, monkeypatch):
    clock = iter(range(0, 100000, 2))                      # every look at the clock costs 2 "seconds"
    monkeypatch.setattr(mc.time, "monotonic", lambda: next(clock))
    res = run(make_repo(tmp_path), tmp_path, budget_s=40.0, mutant_timeout_s=5.0)
    assert res["status"] == "done" and res["partial"]
    assert 0 < res["checked"] < res["total"]
    assert "partial" in mc.render(res) and f"{res['total'] - res['checked']} of {res['total']}" in mc.render(res)


def test_timeouts_counted_only_for_runs_that_timed_out(tmp_path):
    res = run(make_repo(tmp_path, tests=STRONG), tmp_path)
    assert res["timeouts"] == 0 and res["killed"] > 5


def test_changed_line_flag(tmp_path):
    res = run(make_repo(tmp_path), tmp_path, lines={"fees.py": {2}})
    hot = {(s[1], s[4]) for s in res["survivors"]}
    assert (2, True) in hot and all(flag is (line == 2) for line, flag in hot) and len({l for l, _ in hot}) > 1
    rows = [r for r in mc.render(res).splitlines() if r.startswith("  fees.py:")]
    assert all(("(line you did not change)" in r) is (not r.startswith("  fees.py:2 ")) for r in rows)
    assert rows[0].startswith("  fees.py:2 ")               # changed lines first


def sv(n):
    return [("a.py", i + 1, "x", "code", True) for i in range(n)]


def test_render_caps_the_list():
    base = dict(status="done", total=20, checked=20, killed=0, secs=1.0, partial=False)
    many = mc.render({**base, "survivors": sv(mc.MAX_LISTED + 2)})
    assert many.count("\n  a.py:") == mc.MAX_LISTED and "... and 2 more" in many
    assert "more" not in mc.render({**base, "survivors": sv(mc.MAX_LISTED)})
    assert mc.render({**base, "survivors": sv(mc.MAX_LISTED)}).count("\n  a.py:") == mc.MAX_LISTED


def test_render_says_nothing_when_nothing_was_checked():
    assert mc.render(dict(status="done", total=0, checked=0, killed=0, secs=0.1, partial=False, survivors=[])) == ""
    assert mc.render(dict(status="skipped", total=5, checked=5, killed=5, secs=0.1, partial=False, survivors=[])) == ""


@pytest.mark.parametrize("result", ['{"exit_code": 0}', '{"output": 3}', "[1, 2]", "plain"])
def test_attach_appends_when_there_is_no_string_output(result):
    assert mc._attach(result, "\n\nX") == result + "\n\nX"


def test_while_condition_gets_a_while_false_mutant():
    ms = mc.mutants("def f(n):\n    while n > 0:\n        n -= 1\n    return n\n")
    assert "while cond -> while False" in [m.label for m in ms if m.line == 2]


DONE = dict(status="done", reason="", total=3, checked=3, killed=2, timeouts=0, partial=False, secs=1.0,
            survivors=[("fees.py", 2, "<= -> ==", "if days <= 0:", True)])
GREEN = json.dumps({"output": "2 passed in 0.01s", "exit_code": 0})


@pytest.fixture
def env(tmp_path, monkeypatch):
    # Keep the runner spy in this process. End-to-end tests use the real worker.
    monkeypatch.setattr(mc, "_dispatch", mc._evaluate)
    calls = []
    monkeypatch.setattr(mc, "check", lambda root, rels, **kw: calls.append((Path(root), list(rels), kw)) or dict(DONE))
    monkeypatch.setattr(mc, "_home", lambda: tmp_path / "home")
    root = make_repo(tmp_path)
    monkeypatch.chdir(root)
    monkeypatch.setattr(mc, "_settings", lambda: {"trusted_roots": [str(root)]})
    mc._state.clear()
    return root, calls, tmp_path / "home/logs/mutation-check.jsonl"


def hook(tool, **args):
    return mc.on_transform(tool_name=tool, args=args, result=GREEN, session_id="s1")


def errors(log):
    return [l for l in log.read_text().splitlines() if '"error"' in l] if log.exists() else []


def test_non_production_edit_does_not_disable_later_reports(env):
    root, calls, log = env
    hook("write_file", path=str(root / "README.md"))
    hook("patch", path="")
    hook("patch", path=str(root.parent / "outside.py"))
    hook("patch", path=str(root / "fees.py"))
    assert hook("terminal", command="pytest -q") is not None and calls[0][1] == ["fees.py"]
    assert errors(log) == []


def test_only_run_tools_trigger_and_no_error_is_logged_when_idle(env):
    root, calls, log = env
    assert hook("terminal", command="pytest -q") is None        # nothing edited yet
    hook("patch", path=str(root / "fees.py"))
    assert hook("read_file", command="pytest -q", path="x") is None
    assert hook("terminal", command="pytest -q") is not None
    assert hook("terminal", command="pytest -q") is None        # same content: nothing left to check
    assert len(calls) == 1 and errors(log) == []


def test_relative_path_resolves_against_the_working_dir(env, monkeypatch):
    root, calls, _ = env
    monkeypatch.chdir(root)
    hook("patch", path="fees.py")
    assert hook("execute_code", code="import subprocess; subprocess.run(['pytest'])") is not None
    assert calls[0][0].resolve() == root.resolve()


def test_settings_python_and_scratch_reach_check(env, monkeypatch, tmp_path):
    root, calls, _ = env
    monkeypatch.setattr(mc, "_settings", lambda: {"trusted_roots": [str(root)], "python": "/x/python", "scratch": str(tmp_path / "s"), "other": 1})
    hook("patch", path=str(root / "fees.py"))
    hook("terminal", command="pytest -q")
    kw = calls[0][2]
    assert kw["python"] == "/x/python" and Path(kw["scratch"]) == tmp_path / "s" and "other" not in kw


def test_relative_path_uses_the_task_dir_from_hermes_not_the_process_cwd(env, monkeypatch, tmp_path):
    # In the Desktop's single serve process the cwd is not the task's `--in` dir (a known ~30% miss in
    # tdd-gate v0.2.0). The resolver Hermes provides must win over the process cwd.
    import types
    root, calls, _ = env
    seen = []
    fake = types.ModuleType("tools.file_tools")
    fake._resolve_path_for_task = lambda path, task_id: seen.append(task_id) or str(root / path)
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.setitem(sys.modules, "tools.file_tools", fake)
    elsewhere = tmp_path / "elsewhere"
    elsewhere.mkdir()
    monkeypatch.chdir(elsewhere)
    mc.on_transform(tool_name="patch", args={"path": "fees.py"}, result="ok", session_id="s1", task_id="t9")
    assert mc.on_transform("terminal", {"command": "pytest -q"}, GREEN, task_id="t9", session_id="s1")
    assert calls[0][0].resolve() == root.resolve() and seen == ["t9", "t9"]