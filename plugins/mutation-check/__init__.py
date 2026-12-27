"""mutation-check — run a small mutation test automatically, so nobody has to remember to.

When a session has edited production Python (write_file / patch) in a git repo that has tests,
and a pytest command then runs, this plugin copies the repo to a scratch dir and, if the suite
passes there (the copy decides, not the command's output text),
applies one small change at a time to the edited files there (a boundary moved, a guard removed,
a constant changed), re-runs the tests for each, and appends the changes no test noticed to the
test result the model is about to read.

The working tree is never written. Any internal error, a slow suite, or an exhausted time budget
means the result is passed through unchanged or with a partial list (fail-open). Stdlib only.
"""
from __future__ import annotations

import ast
import copy
import hashlib
import json
import os
import re
import shutil
import subprocess
import threading
import time
from collections import namedtuple
from pathlib import Path

EDIT_TOOLS = {"write_file", "patch"}
RUN_TOOLS = {"terminal", "execute_code"}
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)(test_[^/]*|[^/]*_test\.py|conftest\.py)$")
PYTEST_CMD = re.compile(r"\b(pytest|py\.test)\b")
SKIP_DIRS = {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build", ".pytest_cache",
             ".mypy_cache", ".ruff_cache", ".tox"}
BUDGET_S = 22.0          # the hook is abandoned by Hermes at plugins.hook_callback_timeout (default 30 s)
MAX_BASELINE_S = 4.0     # a suite slower than this cannot be mutated inside the budget
MAX_FILES, MAX_BYTES = 3000, 30_000_000
MAX_LISTED = 8

CMP = {ast.Lt: [ast.LtE, ast.GtE], ast.LtE: [ast.Lt, ast.Eq, ast.Gt], ast.Gt: [ast.GtE, ast.LtE],
       ast.GtE: [ast.Gt, ast.Eq, ast.Lt], ast.Eq: [ast.NotEq], ast.NotEq: [ast.Eq],
       ast.Is: [ast.IsNot], ast.IsNot: [ast.Is], ast.In: [ast.NotIn], ast.NotIn: [ast.In]}
SYM = {ast.Lt: "<", ast.LtE: "<=", ast.Gt: ">", ast.GtE: ">=", ast.Eq: "==", ast.NotEq: "!=",
       ast.Is: "is", ast.IsNot: "is not", ast.In: "in", ast.NotIn: "not in"}


Mutant = namedtuple("Mutant", "line label source")


def _sites(tree: ast.AST):
    """Yield (node, line, label, how) for every mutation site, in a deterministic order."""
    for node in ast.walk(tree):
        if isinstance(node, ast.If):
            yield node, node.lineno, "if cond -> if False", ("test", ast.Constant(False))
            yield node, node.lineno, "if cond -> if True", ("test", ast.Constant(True))
        elif isinstance(node, ast.While):
            yield node, node.lineno, "while cond -> while False", ("test", ast.Constant(False))
        elif isinstance(node, ast.Compare):
            for i, op in enumerate(node.ops):
                for new in CMP.get(type(op), []):
                    yield node, node.lineno, f"{SYM[type(op)]} -> {SYM[new]}", ("op", i, new)
        elif isinstance(node, ast.BoolOp):
            new = ast.Or if isinstance(node.op, ast.And) else ast.And
            yield node, node.lineno, ("and -> or" if new is ast.Or else "or -> and"), ("boolop", new)
        elif isinstance(node, ast.Constant) and type(node.value) in (int, float):
            yield node, node.lineno, f"{node.value!r} -> {node.value + 1!r}", ("const", node.value + 1)


def _apply(node: ast.AST, how: tuple) -> None:
    if how[0] == "test":
        node.test = how[1]
    elif how[0] == "op":
        node.ops[how[1]] = how[2]()
    elif how[0] == "boolop":
        node.op = how[1]()
    elif how[0] == "const":
        node.value = how[1]


def mutants(source: str, lines: set[int] | None = None) -> list[Mutant]:
    """All single-site mutants of `source`; sites on `lines` first, then the rest in file order."""
    try:
        base = ast.parse(source)
    except SyntaxError:
        return []
    out = []
    for i in range(sum(1 for _ in _sites(base))):
        tree = copy.deepcopy(base)
        node, line, label, how = next(x for j, x in enumerate(_sites(tree)) if j == i)
        _apply(node, how)
        out.append(Mutant(line, label, ast.unparse(tree) + "\n"))
    hot = lines or set()
    return sorted(out, key=lambda m: (m.line not in hot, m.line))


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # a stale .pyc would hide a mutant written within the same second
    return env


def run_tests(python: str, cwd: Path, timeout: float) -> str:
    """'pass' | 'fail' | 'timeout' for the suite in `cwd`."""
    try:
        r = subprocess.run([python, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"], cwd=str(cwd),
                           env=_env(), capture_output=True, timeout=max(timeout, 0.1))
    except subprocess.TimeoutExpired:
        return "timeout"
    return "pass" if r.returncode == 0 else "fail"


def find_python(root: Path) -> str | None:
    """An interpreter that can run pytest for this repo: its own venv first, then the system ones."""
    cands = [root / ".venv/bin/python", root / "venv/bin/python", Path("/usr/bin/python3"),
             Path(shutil.which("python3", path=_env().get("PATH")) or "/nonexistent")]
    for c in cands:
        try:
            if c.exists() and subprocess.run([str(c), "-m", "pytest", "--version"], env=_env(),
                                             capture_output=True, timeout=8).returncode == 0:
                return str(c)
        except Exception:
            continue
    return None


def copy_repo(root: Path, dest: Path) -> bool:
    """Copy the repo without VCS data, virtualenvs and caches. False if it is too big to copy quickly."""
    n = size = 0
    for dirpath, dirnames, filenames in os.walk(root):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        for f in filenames:
            n += 1
            try:
                size += os.path.getsize(os.path.join(dirpath, f))
            except OSError:
                pass
            if n > MAX_FILES or size > MAX_BYTES:
                return False
    shutil.copytree(root, dest, ignore=shutil.ignore_patterns(*SKIP_DIRS), symlinks=True)
    return True


def changed_lines(root: Path, rel: str) -> set[int] | None:
    """Line numbers changed against HEAD; None when unknown or untracked (= treat every line as changed)."""
    try:
        r = subprocess.run(["git", "-C", str(root), "diff", "-U0", "HEAD", "--", rel],
                           capture_output=True, text=True, timeout=5)
        if r.returncode != 0 or not r.stdout.strip():
            return None
        out: set[int] = set()
        for a, b in re.findall(r"^@@ -\S+ \+(\d+)(?:,(\d+))? @@", r.stdout, re.M):
            out.update(range(int(a), int(a) + int(b or 1)))
        return out
    except Exception:
        return None


def check(root: Path, rels: list[str], lines: dict | None = None, budget_s: float = BUDGET_S,
          python: str | None = None, scratch: Path | None = None, mutant_timeout_s: float | None = None) -> dict:
    """Mutate `rels` on a scratch copy of `root` and run the suite per mutant, inside `budget_s`."""
    t0 = time.monotonic()
    left = lambda: budget_s - (time.monotonic() - t0)
    res = dict(status="skipped", reason="", total=0, checked=0, killed=0, timeouts=0, survivors=[],
               partial=False, secs=0.0)

    def done(status, reason=""):
        res.update(status=status, reason=reason, secs=round(time.monotonic() - t0, 1))
        return res

    root = Path(root)
    python = python or find_python(root)
    if not python:
        return done("skipped", "no-pytest")
    dest = Path(scratch or Path.home() / ".hermes/cache/scratch") / f"mutcheck-{time.strftime('%H%M%S')}-{os.getpid()}-{threading.get_ident() % 100000}"
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not copy_repo(root, dest):
        return done("skipped", "repo-too-big")
    b0 = time.monotonic()
    base = run_tests(python, dest, min(MAX_BASELINE_S, max(left(), 0.1)))
    btime = time.monotonic() - b0
    if base != "pass":
        return done("skipped", "baseline-" + base)
    per = mutant_timeout_s or max(3.0, 10 * btime)
    todo = []
    for rel in rels:
        try:
            src = (dest / rel).read_text(encoding="utf-8")
        except Exception:
            continue
        hot = (lines or {}).get(rel)
        todo += [(rel, src, m, hot is None or m.line in hot) for m in mutants(src, hot)]
    todo.sort(key=lambda x: not x[3])  # changed lines of every file before untouched lines
    res["total"] = len(todo)
    for rel, src, m, hot in todo:
        if left() < min(per, 1.0):
            res["partial"] = True
            break
        f = dest / rel
        f.write_text(m.source, encoding="utf-8")
        try:
            v = run_tests(python, dest, min(per, max(left(), 0.1)))
        finally:
            f.write_text(src, encoding="utf-8")
        res["checked"] += 1
        if v == "pass":
            text = src.splitlines()[m.line - 1].strip() if m.line <= len(src.splitlines()) else ""
            res["survivors"].append((rel, m.line, m.label, text, hot))
        else:
            res["killed"] += 1
            res["timeouts"] += v == "timeout"
    return done("done")


def render(res: dict) -> str:
    """The text appended to the test result; empty when there is nothing trustworthy to say."""
    if res.get("status") != "done" or not res.get("checked"):
        return ""
    sv = res["survivors"]
    head = (f"\n\n[mutation-check] automatic check, {res['secs']} s, on a scratch copy (your files were not touched): "
            f"{res['checked']} small changes were applied one at a time to the code you edited; "
            f"{res['killed']} made a test fail, {len(sv)} did not.")
    if res.get("partial"):
        head += f" partial: time budget reached, {res['total'] - res['checked']} of {res['total']} not tried."
    if not sv:
        return head + " no survivors among those tried."
    rows = [f"  {rel}:{line}  {label}    | {text}" + ("" if hot else "   (line you did not change)")
            for rel, line, label, text, hot in sv[:MAX_LISTED]]
    more = f"\n  ... and {len(sv) - MAX_LISTED} more" if len(sv) > MAX_LISTED else ""
    return (head + "\nThe tests still pass with each of these changes:\n" + "\n".join(rows) + more +
            "\nBefore reporting done, for each line you changed: add a test that fails with that change, or say "
            "why the change cannot alter behaviour. For lines you did not change: compare with the spec first; "
            "report a suspected bug instead of freezing it with a test.")


# --------------------------------------------------------------------------- hook wiring

_lock = threading.Lock()
_state: dict[str, dict] = {}   # session id -> {"edited": {abs path}, "checked": {abs path: content hash}}


def _home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def _settings() -> dict:
    """settings.json next to this file: {"enabled": false} switches the plugin off."""
    try:
        return json.loads(Path(__file__).with_name("settings.json").read_text())
    except Exception:
        return {}


def _log(event: dict) -> None:
    try:
        p = _home() / "logs" / "mutation-check.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), **event}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _abs(path: str, task_id: str = "") -> Path:
    """Relative paths resolve against the task's cwd (`hermes chat --in`), not the serve process cwd."""
    p = Path(os.path.expanduser(path))
    if p.is_absolute():
        return p
    try:
        from tools.file_tools import _resolve_path_for_task
        return Path(_resolve_path_for_task(path, task_id or "default"))
    except Exception:
        return Path.cwd() / p


def _git_root(p: Path) -> Path | None:
    for d in [p, *p.parents]:
        if (d / ".git").exists():
            return d
    return None


def _has_tests(root: Path) -> bool:
    for n, (dirpath, dirnames, filenames) in enumerate(os.walk(root)):
        dirnames[:] = [d for d in dirnames if d not in SKIP_DIRS]
        rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
        if any(f.endswith(".py") and TEST_PATH.search(f"{rel}/{f}".lstrip("./")) for f in filenames):
            return True
        if n > 2000:
            break
    return False


def production_py(path: str, task_id: str = "") -> tuple[Path, str] | None:
    """(git root, relative path) when `path` is production Python in a repo that has tests; else None."""
    if not path:
        return None
    p = _abs(path, task_id)
    p = p.resolve() if p.exists() else p
    if p.suffix != ".py" or str(p).startswith(str(Path.home() / ".hermes" / "skills")):
        return None
    root = _git_root(p.parent)
    if root is None:
        return None
    rel = str(p.relative_to(root)).replace(os.sep, "/")
    if TEST_PATH.search(rel) or not _has_tests(root):
        return None
    return root, rel


def _attach(result, text: str):
    """Put `text` where the model reads the test output, keeping a JSON result valid JSON."""
    try:
        d = json.loads(result)
        if isinstance(d, dict) and isinstance(d.get("output"), str):
            d["output"] += text
            return json.dumps(d, ensure_ascii=False)
    except Exception:
        pass
    return str(result) + text


def on_transform(tool_name: str = "", args: dict | None = None, result=None, task_id: str = "", **kw):
    """transform_tool_result: remember edits; after a pytest command on a green tree, append the report."""
    try:
        if _settings().get("enabled", True) is False:
            return None
        args = args or {}
        sid = kw.get("session_id") or task_id or "?"
        with _lock:
            st = _state.setdefault(sid, {"edited": set(), "checked": {}})
        if tool_name in EDIT_TOOLS:
            hit = production_py(str(args.get("path") or args.get("file_path") or ""), task_id)
            if hit:
                st["edited"].add(hit)
            return None
        if tool_name not in RUN_TOOLS or not st["edited"]:
            return None
        if not PYTEST_CMD.search(str(args.get("command") or args.get("code") or "")):
            return None
        by_root: dict[Path, list[str]] = {}
        hashes = {}
        for root, rel in sorted(st["edited"]):
            try:
                h = hashlib.sha256((root / rel).read_bytes()).hexdigest()
            except OSError:
                continue
            if st["checked"].get((root, rel)) != h:
                by_root.setdefault(root, []).append(rel)
                hashes[(root, rel)] = h
        if not by_root:
            return None
        root, rels = next(iter(by_root.items()))   # one repo per run keeps the time budget meaningful
        cfg = _settings()
        extra = {k: (Path(v) if k == "scratch" else v) for k, v in cfg.items() if k in ("python", "scratch")}
        res = check(root, rels, lines={r: changed_lines(root, r) for r in rels}, **extra)
        if res["status"] == "done":   # a red tree (baseline-fail) is tried again on the next pytest run
            for rel in rels:
                st["checked"][(root, rel)] = hashes[(root, rel)]
        _log({"sid": sid, "event": "check", "status": res["status"], "reason": res["reason"], "files": len(rels),
              "total": res["total"], "checked": res["checked"], "killed": res["killed"],
              "survivors": len(res["survivors"]), "timeouts": res["timeouts"], "partial": res["partial"],
              "secs": res["secs"]})
        report = render(res)
        return _attach(result, report) if report else None
    except Exception as e:   # fail-open: the model gets the unmodified result
        _log({"event": "error", "error": repr(e)[:200]})
        return None


def register(ctx) -> None:
    ctx.register_hook("transform_tool_result", on_transform)
