"""Test list (slice 3: the transform_tool_result hook)
- an edit of a production .py in a git repo with tests is remembered; the edit result is not changed
- a green pytest run after it returns the result with the report inside the JSON "output" (still valid JSON)
- a plain-string result gets the report appended
- non-pytest command or no edit: None
- the scratch copy's baseline decides green, not the output text (mixed output still reports; a red tree is
  skipped and tried again on the next run)
- test files, repos without tests, files outside git, non-.py: never checked
- the same file content is checked once; a new edit is checked again
- skipped check (no report): None
- any exception inside: None (fail-open)
- settings.json {"enabled": false}: None
- end to end with the real runner: the survivor line reaches the result
"""
import importlib.util
import json
import subprocess
import sys
from pathlib import Path

import pytest

spec = importlib.util.spec_from_file_location("mutation_check", Path(__file__).parents[1] / "__init__.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

_tc = importlib.util.spec_from_file_location("test_check_shared", Path(__file__).with_name("test_check.py"))
tc = importlib.util.module_from_spec(_tc)
_tc.loader.exec_module(tc)
FEES, make_repo = tc.FEES, tc.make_repo

DONE = dict(status="done", reason="", total=3, checked=3, killed=2, timeouts=0, partial=False, secs=1.0,
            survivors=[("fees.py", 2, "<= -> ==", "if days <= 0:", True)])
GREEN = json.dumps({"output": "..\n2 passed in 0.01s", "exit_code": 0})
RED = json.dumps({"output": "F.\n1 failed, 1 passed in 0.01s", "exit_code": 1})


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
    return root, calls


def edit(root, rel="fees.py", sid="s1"):
    return mc.on_transform(tool_name="patch", args={"path": str(root / rel)}, result='{"success": true}', session_id=sid)


def pytest_run(result=GREEN, cmd="python3 -m pytest -q", sid="s1"):
    return mc.on_transform(tool_name="terminal", args={"command": cmd}, result=result, session_id=sid)


def test_edit_is_remembered_and_its_result_unchanged(env):
    root, calls = env
    assert edit(root) is None
    assert pytest_run() is not None and calls[0][0] == root and calls[0][1] == ["fees.py"]


def test_green_run_puts_report_inside_json_output(env):
    root, _ = env
    edit(root)
    out = json.loads(pytest_run())
    assert out["exit_code"] == 0
    assert out["output"].startswith("..\n2 passed in 0.01s\n\n[mutation-check]") and "fees.py:2" in out["output"]


def test_plain_string_result_gets_report_appended(env):
    root, _ = env
    edit(root)
    out = pytest_run(result="2 passed in 0.01s")
    assert out.startswith("2 passed in 0.01s\n\n[mutation-check]")


def test_non_pytest_or_no_edit_returns_none(env):
    root, calls = env
    assert pytest_run() is None            # no edit yet
    edit(root)
    assert pytest_run(cmd="ls -la") is None
    assert calls == []


MIXED = json.dumps({"output": "........\n8 passed in 0.01s\n== mutant 1\n1 failed, 7 passed in 0.02s\nrestored", "exit_code": 0})


def test_green_run_batched_with_the_models_own_failing_hand_mutations_still_reports(env):
    # r1: the model ran pytest and its own hand-mutation loop in ONE command, so the output held
    # "1 failed" lines although the tree was green. The copy's baseline decides, not the output text.
    root, _ = env
    edit(root)
    assert "[mutation-check]" in json.loads(pytest_run(result=MIXED))["output"]


def test_red_tree_is_skipped_and_checked_again_once_green(env, monkeypatch):
    root, calls = env
    verdicts = [dict(DONE, status="skipped", reason="baseline-fail", checked=0, survivors=[]), dict(DONE)]
    monkeypatch.setattr(mc, "check", lambda *a, **k: calls.append(1) or verdicts[len(calls) - 1])
    edit(root)
    assert pytest_run(result=RED) is None
    assert pytest_run() is not None and len(calls) == 2


@pytest.mark.parametrize("rel", ["tests/test_fees.py", "README.md"])
def test_non_production_paths_are_not_remembered(env, rel):
    root, calls = env
    (root / rel).write_text("x = 1\n")
    edit(root, rel)
    assert pytest_run() is None and calls == []


def test_repo_without_tests_and_file_outside_git_are_not_remembered(env, tmp_path):
    _, calls = env
    lone = tmp_path / "lone.py"
    lone.write_text("x = 1\n")
    mc.on_transform(tool_name="write_file", args={"path": str(lone)}, result="ok", session_id="s1")
    bare = tmp_path / "bare"
    bare.mkdir()
    subprocess.run(["git", "-C", str(bare), "init", "-q"], check=True)
    (bare / "app.py").write_text("x = 1\n")
    mc.on_transform(tool_name="write_file", args={"path": str(bare / "app.py")}, result="ok", session_id="s1")
    assert pytest_run() is None and calls == []


def test_same_content_checked_once_new_edit_checked_again(env):
    root, calls = env
    edit(root)
    assert pytest_run() is not None
    assert pytest_run() is None
    (root / "fees.py").write_text(FEES.replace("* 3", "* 4"))
    edit(root)
    assert pytest_run() is not None and len(calls) == 2


def test_lines_passed_are_the_lines_changed_against_head(env):
    root, calls = env
    (root / "fees.py").write_text(FEES.replace("total // 2", "total // 3"))
    edit(root)
    pytest_run()
    assert calls[0][2]["lines"] == {"fees.py": {6}}


def test_skipped_check_returns_none(env, monkeypatch):
    root, _ = env
    monkeypatch.setattr(mc, "check", lambda *a, **k: dict(DONE, status="skipped", reason="baseline-fail", checked=0))
    edit(root)
    assert pytest_run() is None


def test_exception_inside_fails_open(env, monkeypatch):
    root, _ = env
    monkeypatch.setattr(mc, "check", lambda *a, **k: 1 / 0)
    edit(root)
    assert pytest_run() is None


def test_disabled_by_settings(env, monkeypatch):
    root, calls = env
    monkeypatch.setattr(mc, "_settings", lambda: {"enabled": False})
    edit(root)
    assert pytest_run() is None and calls == []


def test_sessions_do_not_share_edits(env):
    root, calls = env
    edit(root, sid="a")
    assert pytest_run(sid="b") is None and calls == []


def test_event_is_logged(env, tmp_path):
    root, _ = env
    edit(root)
    pytest_run()
    rows = [json.loads(l) for l in (tmp_path / "home/logs/mutation-check.jsonl").read_text().splitlines()]
    assert rows[-1]["event"] == "check" and rows[-1]["survivors"] == 1 and rows[-1]["sid"] == "s1"


def test_end_to_end_with_real_runner(tmp_path, monkeypatch):
    monkeypatch.setattr(mc, "_home", lambda: tmp_path / "home")
    monkeypatch.setattr(mc, "_settings", lambda: {"trusted_roots": [str(root)], "python": sys.executable, "scratch": str(tmp_path / "scratch")})
    mc._state.clear()
    root = make_repo(tmp_path)
    monkeypatch.chdir(root)
    edit(root)
    out = json.loads(pytest_run())["output"]
    assert "fees.py:2  <= -> ==" in out
    assert subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True, text=True).stdout == ""


def test_register_wires_the_transform_hook():
    seen = []
    mc.register(type("Ctx", (), {"register_hook": lambda self, name, cb: seen.append((name, cb))})())
    assert seen == [("transform_tool_result", mc.on_transform)]


@pytest.mark.parametrize('cmd', ['pytest --version', 'pytest --help', 'pytest --collect-only',
    'echo pytest', '# pytest', 'pytest -k cost', 'pytest tests/unit', 'pytest tests/a.py::test_a',
    'pytest -m unit', 'false && pytest', 'pytest | tee log', 'echo hi; pytest'])
def test_no_broader_run(env, cmd):
    root, calls = env
    edit(root)
    assert pytest_run(cmd=cmd) is None and not calls


def test_requires_trust(env, monkeypatch):
    root, calls = env
    monkeypatch.setattr(mc, '_settings', lambda: {})
    edit(root)
    assert pytest_run() is None and not calls


def test_run_target(env, tmp_path, monkeypatch):
    root, calls = env
    other = make_repo(tmp_path / 'z')
    monkeypatch.setattr(mc, '_settings', lambda: {'trusted_roots': [str(root), str(other)]})
    edit(root); edit(other)
    assert mc.on_transform('terminal', {'command': 'pytest', 'workdir': str(other)}, GREEN, session_id='s1')
    assert calls[0][0] == other
    assert pytest_run(cmd=f'cd {root} && pytest -q') and calls[1][0] == root
    edit(root, sid='second')
    assert pytest_run(sid='second') and len(calls) == 3


@pytest.mark.parametrize('change', [dict(partial=True, checked=0), dict(timeouts=1), dict(errors=1), dict(checked=0)])
def test_retry_incomplete(env, monkeypatch, change):
    root, calls = env
    responses = iter([dict(DONE, **change), dict(DONE)])
    monkeypatch.setattr(mc, 'check', lambda *a, **kw: next(responses))
    edit(root)
    pytest_run()
    assert pytest_run() and pytest_run() is None


def test_recheck_test_only(env):
    root, calls = env
    edit(root)
    assert pytest_run() and pytest_run() is None
    (root / 'tests/test_fees.py').write_text(tc.STRONG)
    assert pytest_run() and pytest_run() is None
    (root / 'tests/new.py').write_text('def test_new(): pass')
    assert pytest_run() and len(calls) == 3


def test_first_suite_after_edit(env, monkeypatch):
    root, calls = env
    fresh = root.parent / 'fresh'
    (fresh / '.git').mkdir(parents=True)
    (fresh / 'fees.py').write_text(FEES)
    monkeypatch.chdir(fresh)
    monkeypatch.setattr(mc, '_settings', lambda: {'trusted_roots': [str(fresh)]})
    edit(fresh)
    assert pytest_run() is None
    (fresh / 'test_new.py').touch()
    assert pytest_run() and len(calls) == 1


def test_hook_deadline_tree(tmp_path, monkeypatch):
    import time
    root = make_repo(tmp_path)
    monkeypatch.chdir(root)
    marker = tmp_path / 'late'
    started = tmp_path / 'started'
    slow = root / '.venv/bin/python'
    slow.parent.mkdir(parents=True)
    slow.write_text(f'#!/bin/sh\ntouch "{started}"\n(sleep 1; touch "{marker}") &\nwait\nexit 0\n')
    slow.chmod(0o755)
    monkeypatch.setattr(mc, '_home', lambda: tmp_path / 'home')
    monkeypatch.setattr(mc, '_settings', lambda: {'trusted_roots': [str(root)], 'scratch': str(tmp_path / 's')})
    monkeypatch.setattr(mc, 'BUDGET_S', 0.6)
    mc._state.clear()
    edit(root)
    start = time.monotonic()
    result = pytest_run()
    elapsed = time.monotonic() - start
    print('hook elapsed', elapsed)
    assert started.exists() and elapsed < 0.85 and result is None
    time.sleep(0.8)
    assert not marker.exists()


@pytest.mark.parametrize('command', ['cd "~" && pytest', 'cd . "&&" pytest', 'cd . && pytest # note'])
def test_literal_cd_only(env, monkeypatch, command):
    root, calls = env
    monkeypatch.setenv('HOME', str(root))
    edit(root)
    assert pytest_run(cmd=command) is None and not calls
    assert pytest_run(cmd='cd . && pytest') and len(calls) == 1


@pytest.mark.parametrize('path', ['missing/..', 'fees.py/..', 'missing/../.', 'tests/../missing/..'])
def test_failed_cd_never_dispatches(env, path, monkeypatch):
    root, calls = env
    dispatched = []
    monkeypatch.setattr(mc, '_dispatch', lambda job: dispatched.append(job) or mc._evaluate(job))
    edit(root)
    assert pytest_run(cmd=f'cd {path} && pytest') is None
    assert not dispatched and not calls
    assert pytest_run(cmd='cd . && pytest') and len(calls) == 1


@pytest.mark.parametrize('cmd, result', [
    ('python -m py.test', GREEN), ('python3 -m py.test', GREEN),
    ('python -m pytest', json.dumps({'exit_code': 1, 'output': 'No module named pytest'})),
    ('pytest', json.dumps({'exit_code': 127, 'output': 'pytest: command not found'})),
    ('pytest', 'blocked'), ('pytest', None), ('pytest', '{"output":"","exit_code":0}'),
    ('pytest', json.dumps({'exit_code': 2, 'output': '1 passed in 0.1s'})),
])
def test_require_runner_evidence(env, cmd, result):
    root, calls = env
    edit(root)
    assert pytest_run(result=result, cmd=cmd) is None and not calls
    assert pytest_run(cmd='python -m pytest') and len(calls) == 1
