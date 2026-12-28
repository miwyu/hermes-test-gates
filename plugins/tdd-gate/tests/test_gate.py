import importlib.util, json, subprocess, sys
from pathlib import Path
import pytest

P = Path(__file__).resolve().parents[1] / "__init__.py"
spec = importlib.util.spec_from_file_location("tdd_gate", P)
g = importlib.util.module_from_spec(spec); spec.loader.exec_module(g)


@pytest.fixture
def repo(tmp_path, monkeypatch):
    monkeypatch.setenv("HERMES_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(g, "_home", lambda: tmp_path / "home")
    g._state.clear(); g._has_tests_cache.clear()
    # The shipped settings.json says {"stage2": false} (nudge-only). These tests describe the full gate, so they
    # switch stage 2 on explicitly instead of depending on the file next to the plugin (2026-11-30: with the
    # shipped file, 4 of the 13 older tests failed for that reason alone). Nudge-only tests set it to False.
    monkeypatch.setattr(g, "_stage2", lambda: True)
    r = tmp_path / "r"; (r / "tests").mkdir(parents=True)
    (r / "billing.py").write_text("x=1\n"); (r / "tests" / "test_b.py").write_text("def test(): pass\n")
    (r / "README.md").write_text("hi\n")
    subprocess.run(["git", "init", "-q", str(r)], check=True)
    monkeypatch.chdir(r)
    (r / "x").mkdir()
    return r


def run(cmd, out, sid="s"):
    return g.on_post_tool_call("terminal", {"command": cmd}, json.dumps({"output": out}), session_id=sid)


def edit(path, sid="s"):
    return g.on_pre_tool_call("write_file", {"path": str(path)}, session_id=sid)


@pytest.mark.parametrize("out,v", [("3 failed, 1 passed in 0.1s", "red"), ("1 error in 0.2s", "red"),
                                   ("4 passed in 0.01s", "green"), ("no tests ran", "none"),
                                   ("Tests:  2 failed, 3 total", "red"), ("collected 0 items", "none")])
def test_parse(out, v):
    assert g.parse_verdict(out) == v


def test_classify(repo, tmp_path):
    assert g.classify(str(repo / "billing.py")) == "prod"
    assert g.classify(str(repo / "tests" / "test_b.py")) == "test"
    assert g.classify(str(repo / "README.md")) == "other"
    nt = tmp_path / "nt"; nt.mkdir(); (nt / "s.py").write_text("")
    subprocess.run(["git", "init", "-q", str(nt)], check=True)
    assert g.classify(str(nt / "s.py")) == "exempt"          # repo without tests
    assert g.classify(str(Path.home() / ".hermes/skills/x/a.py")) == "exempt"


def test_flow_load_nudge_then_red_window(repo):
    assert edit(repo / "billing.py")["message"].startswith("tdd-gate: blocked once")
    assert edit(repo / "billing.py")["action"] == "block"       # stage 2: no RED yet
    assert edit(repo / "tests" / "test_b.py") is None            # tests always editable
    run("pytest -q", "1 failed in 0.1s")
    assert edit(repo / "billing.py") is None                     # window open
    run("cd x && /venv/bin/pytest -q", "2 passed")
    assert edit(repo / "billing.py")["action"] == "block"       # closed after green


def test_loaded_skill_skips_nudge(repo):
    g.on_post_tool_call("skill_view", {"name": "test-driven-development"}, "{}", session_id="s")
    assert "no failing test" in edit(repo / "billing.py")["message"]


def test_refactor_and_off(repo):
    g.on_post_tool_call("skill_view", {"name": "test-driven-development"}, "{}", session_id="s")
    run('echo "tdd-gate refactor: rename helper"', "")
    assert edit(repo / "billing.py") is None
    run("pytest", "1 failed")                                     # RED ends refactor mode
    run("pytest", "1 passed")
    assert edit(repo / "billing.py")["action"] == "block"
    run('echo "tdd-gate off: user asked for a quick spike"', "")
    assert edit(repo / "billing.py") is None


def test_sessions_isolated_and_cap(repo):
    for _ in range(g.MAX_BLOCKS):
        assert edit(repo / "billing.py", "a") is not None
    assert edit(repo / "billing.py", "a") is None                # fail-open after cap
    assert edit(repo / "billing.py", "b")["message"].startswith("tdd-gate: blocked once")


def test_log_written(repo, tmp_path):
    edit(repo / "billing.py")
    lines = (tmp_path / "home" / "logs" / "tdd-gate.jsonl").read_text().splitlines()
    assert json.loads(lines[-1])["stage"] == "load"


def test_relative_path_uses_task_cwd(repo, monkeypatch):
    import types
    fake = types.ModuleType("tools.file_tools")
    fake._resolve_path_for_task = lambda p, tid: str(repo / p)
    monkeypatch.setitem(sys.modules, "tools.file_tools", fake)
    monkeypatch.setitem(sys.modules, "tools", types.ModuleType("tools"))
    monkeypatch.chdir("/")
    assert g.classify("billing.py", "t1") == "prod"
    assert g.on_pre_tool_call("write_file", {"path": "billing.py"}, session_id="s", task_id="t1")["action"] == "block"


def loaded(sid="s"):
    g.on_post_tool_call("skill_view", {"name": "test-driven-development"}, "{}", session_id=sid)


def test_off_is_not_undone_by_a_later_refactor_declaration(repo):
    loaded()
    run('echo "tdd-gate off: spike"', "")
    run('echo "tdd-gate refactor: tidy"', "")
    run("pytest", "1 failed")          # under the old behaviour this RED turned refactor back into tdd ...
    run("pytest", "1 passed")          # ... and this GREEN closed the window, so the next edit was blocked
    assert edit(repo / "billing.py") is None
    assert g._st("s")["mode"] == "off"


def log_lines(tmp_path):
    return [json.loads(l) for l in (tmp_path / "home" / "logs" / "tdd-gate.jsonl").read_text().splitlines()]


def test_ignored_refactor_declaration_is_logged_as_ignored(repo, tmp_path):
    run('echo "tdd-gate off: spike"', "")
    run('echo "tdd-gate refactor: tidy"', "")
    off, ref = log_lines(tmp_path)[-2:]
    assert (off["event"], off["mode"]) == ("declare", "off") and off["reason"].startswith("spike")
    assert (ref["event"], ref["mode"], ref.get("requested")) == ("declare_ignored", "off", "refactor")
    assert ref["reason"].startswith("tidy")


def test_off_survives_a_failing_test_run(repo):
    loaded()
    run('echo "tdd-gate off: spike"', "")
    run("pytest", "1 failed"); run("pytest", "1 passed")
    assert g._st("s")["mode"] == "off" and edit(repo / "billing.py") is None


def test_off_twice_stays_off_and_logs_both_reasons(repo, tmp_path):
    run('echo "tdd-gate off: first"', ""); run('echo "tdd-gate off: second"', "")
    a, b = log_lines(tmp_path)[-2:]
    assert [(x["event"], x["mode"]) for x in (a, b)] == [("declare", "off")] * 2
    assert a["reason"].startswith("first") and b["reason"].startswith("second")
    assert g._st("s")["mode"] == "off"


def test_off_does_not_reach_another_session(repo):
    loaded("a"); loaded("b")
    run('echo "tdd-gate off: spike"', "", sid="a")
    assert edit(repo / "billing.py", "a") is None
    assert edit(repo / "billing.py", "b")["action"] == "block"


def test_nudge_only_mode_off_then_refactor_does_not_bring_the_load_nudge_back(repo, monkeypatch):
    monkeypatch.setattr(g, "_stage2", lambda: False)        # the shipped setting
    run('echo "tdd-gate off: spike"', "")
    run('echo "tdd-gate refactor: tidy"', "")
    assert edit(repo / "billing.py") is None                 # skill not loaded, never nudged: still no block
    assert g._st("s")["blocks"] == 0


def test_explicit_strict_only(tmp_path, monkeypatch):
    monkeypatch.setattr(g, "__file__", str(tmp_path / "__init__.py"))
    assert not g._stage2()
    for raw in ('{}', 'null', '{', '{"stage2":1}', '{"stage2":"true"}', '{"stage2":false}', '{"stage2":true}'):
        (tmp_path / 'settings.json').write_text(raw)
        assert g._stage2() is (raw == '{"stage2":true}')


def test_late_tests(repo, tmp_path):
    root = tmp_path / 'fresh'
    (root / '.git').mkdir(parents=True)
    assert edit(root / 'app.py') is None
    (root / 'test_app.py').touch()
    assert edit(root / 'app.py')['action'] == 'block'


def test_repo_windows(repo, tmp_path):
    other = tmp_path / 'other'
    (other / '.git').mkdir(parents=True)
    (other / 'test_b.py').touch()
    a, b = repo / 'billing.py', other / 'b.py'
    assert 'blocked once' in edit(a)['message']
    run('pytest', '1 failed')
    assert edit(a) is None
    assert 'no failing' in edit(b)['message']
    run('cd ../other && pytest', '1 passed')
    assert edit(a) is None
    g.on_post_tool_call('terminal', {'command': 'pytest', 'workdir': str(other)}, '1 failed', session_id='s')
    assert edit(b) is None
    assert edit(b, 'other-session')['action'] == 'block'
    run('pytest', '1 passed')
    assert edit(a)['action'] == 'block' and edit(b) is None
    run('echo "tdd-gate off: done"', '')
    assert edit(a) is edit(b) is None


@pytest.mark.parametrize('cmd', ['pytest --pyargs other_project.tests', 'pytest --rootdir=../else',
                                  'python -m pytest @suite.txt', 'pytest ../missing/test_other.py',
                                  'cd . "&&" pytest', 'pytest-wrapper', 'pytest --collect-only'])
def test_unknown_target_no_verdict(repo, cmd):
    loaded()
    run(cmd, '1 failed')
    assert edit(repo / 'billing.py')['action'] == 'block'
    run('python3 -m pytest tests/test_b.py::test', '1 failed')
    assert edit(repo / 'billing.py') is None
    run(cmd, '1 passed')
    assert edit(repo / 'billing.py') is None
