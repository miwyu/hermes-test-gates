"""Test list (slice 2: running mutants against a real repo copy)
- weak tests: the `<= 0` boundary survivor is reported with its line; killed ones are counted
- the working tree is byte-identical afterwards and gains no files
- strong tests: only the equivalent mutant survives
- failing baseline: skipped, nothing reported
- exhausted budget: partial result, checked < total
- a mutant that never finishes is stopped and reported separately
- changed_lines: only the lines changed against HEAD; an untracked file gives None (= all lines)
- render: lists changed-line survivors, says partial when partial, empty string when skipped
"""
import hashlib
import importlib.util
import subprocess
import sys
from pathlib import Path

spec = importlib.util.spec_from_file_location("mutation_check", Path(__file__).parents[1] / "__init__.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

FEES = '''\
def fee(days, member):
    if days <= 0:
        return 0
    total = days * 3
    if member:
        total = total // 2
    return total
'''
WEAK = "from fees import fee\n\ndef test_basic():\n    assert fee(2, False) == 6\n    assert fee(0, False) == 0\n"
STRONG = WEAK + "\ndef test_more():\n    assert fee(-1, False) == 0\n    assert fee(1, False) == 3\n    assert fee(4, True) == 6\n    assert fee(3, True) == 4\n"


def make_repo(tmp_path, tests=WEAK, src=FEES, name="fees.py"):
    r = tmp_path / "repo"
    (r / "tests").mkdir(parents=True)
    (r / name).write_text(src)
    (r / "tests" / "test_fees.py").write_text(tests)
    (r / "pyproject.toml").write_text('[tool.pytest.ini_options]\npythonpath = ["."]\n')
    for c in (["init", "-q"], ["add", "-A"], ["-c", "user.name=t", "-c", "user.email=t@t", "commit", "-qm", "init"]):
        subprocess.run(["git", "-C", str(r), *c], check=True)
    return r


def snapshot(root):
    return {str(p.relative_to(root)): hashlib.sha256(p.read_bytes()).hexdigest()
            for p in sorted(root.rglob("*")) if p.is_file() and ".git" not in p.parts}


def run(root, tmp_path, **kw):
    return mc.check(root, ["fees.py"], python=sys.executable, scratch=tmp_path / "scratch", **kw)


def test_weak_tests_report_the_boundary_survivor(tmp_path):
    res = run(make_repo(tmp_path), tmp_path)
    assert res["status"] == "done"
    assert ("fees.py", 2, "<= -> ==") in [(s[0], s[1], s[2]) for s in res["survivors"]]
    assert res["killed"] >= 3 and res["checked"] == res["total"] and not res["partial"]
    s = [s for s in res["survivors"] if s[2] == "<= -> =="][0]
    assert s[3] == "if days <= 0:"


def test_working_tree_is_untouched(tmp_path):
    root = make_repo(tmp_path)
    before = snapshot(root)
    run(root, tmp_path)
    assert snapshot(root) == before
    assert subprocess.run(["git", "-C", str(root), "status", "--porcelain"], capture_output=True, text=True).stdout == ""


def test_strong_tests_leave_only_the_equivalent_mutant(tmp_path):
    res = run(make_repo(tmp_path, tests=STRONG), tmp_path)
    # `days <= 0` -> `days < 0` is an equivalent mutant here (0 days * 3 is 0 either way): it is the
    # only change these tests cannot notice, and no test could.
    assert res["status"] == "done" and res["total"] > 5
    assert [(s[1], s[2]) for s in res["survivors"]] == [(2, "<= -> <")]
    assert res["killed"] == res["total"] - 1


def test_failing_baseline_is_skipped(tmp_path):
    res = run(make_repo(tmp_path, tests=WEAK + "\ndef test_bad():\n    assert fee(1, False) == 99\n"), tmp_path)
    assert res["status"] == "skipped" and res["reason"] == "baseline-fail" and res["survivors"] == []


def test_exhausted_budget_gives_partial(tmp_path):
    res = run(make_repo(tmp_path), tmp_path, budget_s=0.0)
    assert res["status"] in ("done", "skipped")
    assert res["checked"] < max(res["total"], 1) or res["status"] == "skipped"
    if res["status"] == "done":
        assert res["partial"]


def test_endless_mutant_is_stopped_not_killed(tmp_path):
    src = "def fee(days, member):\n    n = 0\n    while days != 0:\n        days -= 1\n        n += 3\n    return n\n"
    tests = "from fees import fee\n\ndef test_loop():\n    assert fee(3, False) == 9\n    assert fee(0, False) == 0\n"
    res = mc.check(make_repo(tmp_path, tests=tests, src=src), ["fees.py"], python=sys.executable,
                   scratch=tmp_path / "scratch", mutant_timeout_s=1.5)
    assert res["status"] == "done" and res["timeouts"] >= 1
    assert res["killed"] + len(res["survivors"]) + res["timeouts"] == res["checked"]
    assert "timeout" in mc.render(res)


def test_changed_lines(tmp_path):
    root = make_repo(tmp_path)
    (root / "fees.py").write_text(FEES.replace("total // 2", "total // 3"))
    assert mc.changed_lines(root, "fees.py") == {6}
    (root / "new.py").write_text("x = 1\n")
    assert mc.changed_lines(root, "new.py") is None


def test_render(tmp_path):
    res = run(make_repo(tmp_path), tmp_path, lines={"fees.py": {2}})
    text = mc.render(res)
    assert text.startswith("\n\n[mutation-check]") and "fees.py:2" in text and "<= -> ==" in text
    assert "partial" not in text
    assert "partial" in mc.render({**res, "partial": True})
    assert mc.render({"status": "skipped", "reason": "x", "survivors": []}) == ""
    none = mc.render({**res, "survivors": []})
    assert "no survivors" in none


def test_runner_outcomes(tmp_path, monkeypatch):
    root = make_repo(tmp_path, src="a = 0\nb = 1\nc = 2\nd = 3\n")
    from types import SimpleNamespace
    codes = iter([0, 0, 1, 2, 5])
    monkeypatch.setattr(mc.subprocess, 'run', lambda *a, **k: SimpleNamespace(returncode=next(codes)))
    res = mc.check(root, ['fees.py'], python=sys.executable, scratch=tmp_path / 'scratch')
    assert res['killed'] == 1 and len(res['survivors']) == 1 and res['errors'] == 2
    assert '2 error' in mc.render(res)
    text = mc.render(dict(res, checked=0, killed=0, survivors=[], errors=0, partial=True))
    assert '4 unchecked' in text and 'no survivors' not in text


def test_lazy_budget(tmp_path, monkeypatch):
    import time
    root = make_repo(tmp_path, src=''.join(f'x{i}={i}\n' for i in range(400)))
    events = []
    original = mc.ast.unparse

    def generate(tree):
        events.append('generate')
        return original(tree)

    def runner(*args):
        events.append('run')
        if len(events) > 1:
            time.sleep(0.03)
        return 'pass'

    monkeypatch.setattr(mc.ast, 'unparse', generate)
    monkeypatch.setattr(mc, 'run_tests', runner)
    start = time.monotonic()
    res = mc.check(root, ['fees.py'], python=sys.executable, scratch=tmp_path / 'scratch',
                   budget_s=0.5, mutant_timeout_s=0.05)
    elapsed = time.monotonic() - start
    print('lazy elapsed', elapsed, 'checked', res['checked'])
    assert events[:3] == ['run', 'generate', 'run']
    assert 0 < res['checked'] < res['total'] == 400 and res['partial'] and elapsed < 0.8