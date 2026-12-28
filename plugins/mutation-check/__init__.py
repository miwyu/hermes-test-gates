"""mutation-check — run a small mutation test automatically, so nobody has to remember to.

When a session has edited production Python (write_file / patch) in a git repo that has tests,
and a pytest command then runs, this plugin copies the repo to a scratch dir and, if the suite
passes there (the copy decides, not the command's output text),
applies one small change at a time to the edited files there (a boundary moved, a guard removed,
a constant changed), re-runs the tests for each, and appends the changes no test noticed to the
test result the model is about to read.

Only trusted roots opt in. Mutations target copies; test code itself is not isolated. Any internal error, a slow suite, or an exhausted time budget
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
import sys
import signal
import threading
import time
from collections import namedtuple
from pathlib import Path

EDIT_TOOLS = {"write_file", "patch"}
RUN_TOOLS = {"terminal", "execute_code"}
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)(test_[^/]*|[^/]*_test\.py|conftest\.py)$")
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


def _plans(source, hot):
    tree = ast.parse(source)
    for node, line, label, how in _sites(tree):
        yield (hot is not None and line not in hot, line, tree, node, label, how)


def _materialize(plan):
    _, line, tree, node, label, how = plan
    memo = {}
    clone = copy.deepcopy(tree, memo)
    _apply(memo[id(node)], how)
    return Mutant(line, label, ast.unparse(clone) + "\n")


def mutants(source: str, lines: set[int] | None = None) -> list[Mutant]:
    """List API for callers outside the time-bounded hook."""
    try:
        return [_materialize(p) for p in sorted(_plans(source, lines), key=lambda p: p[:2])]
    except SyntaxError:
        return []


def _env() -> dict:
    env = {k: v for k, v in os.environ.items() if k != "PYTHONPATH"}
    env["PYTHONDONTWRITEBYTECODE"] = "1"  # a stale .pyc would hide a mutant written within the same second
    return env


def run_tests(python: str, cwd: Path, timeout: float) -> str:
    """'pass' | 'fail' | 'timeout' | 'error' for the suite in `cwd`."""
    try:
        r = subprocess.run([python, "-m", "pytest", "-x", "-q", "-p", "no:cacheprovider"], cwd=str(cwd),
                           env=_env(), capture_output=True, timeout=max(timeout, 0.001))
    except subprocess.TimeoutExpired:
        return "timeout"
    except OSError:
        return "error"
    return {0: "pass", 1: "fail"}.get(r.returncode, "error")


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
    res = dict(status="skipped", reason="", total=0, checked=0, killed=0, errors=0, timeouts=0, survivors=[],
               partial=False, secs=0.0)

    def done(status, reason=""):
        res.update(status=status, reason=reason, secs=round(time.monotonic() - t0, 1))
        return res

    if left() <= 0:
        return done("skipped", "budget")
    root = Path(root)
    python = python or find_python(root)
    if not python:
        return done("skipped", "no-pytest")
    dest = Path(scratch or Path.home() / ".hermes/cache/scratch") / f"mutcheck-{time.strftime('%H%M%S')}-{os.getpid()}-{threading.get_ident() % 100000}"
    dest = dest.resolve()
    if dest.is_relative_to(root.resolve()):
        return done("skipped", "nested-scratch")
    dest.parent.mkdir(parents=True, exist_ok=True)
    if not copy_repo(root, dest):
        return done("skipped", "repo-too-big")
    b0 = time.monotonic()
    base = run_tests(python, dest, min(MAX_BASELINE_S, max(left(), 0.001)))
    btime = time.monotonic() - b0
    if base != "pass":
        return done("skipped", "baseline-" + base)
    per = mutant_timeout_s or max(3.0, 10 * btime)
    todo = []
    for rel in rels:
        if left() <= 0:
            return done("skipped", "budget")
        try:
            src = (dest / rel).read_text(encoding="utf-8")
            plans = sorted(_plans(src, (lines or {}).get(rel)), key=lambda p: p[:2])
        except (OSError, UnicodeError, SyntaxError):
            return done("skipped", "unreadable-source")
        todo.extend((rel, src, plan) for plan in plans)
    todo.sort(key=lambda item: item[2][0])
    res["total"] = len(todo)
    for rel, src, plan in todo:
        if left() < min(per, 1.0):
            res["partial"] = True
            break
        m = _materialize(plan)
        hot = not plan[0]
        f = dest / rel
        if left() <= 0 or f.resolve() != f or not f.is_relative_to(dest):
            res["partial"] = True
            break
        f.write_text(m.source, encoding="utf-8")
        try:
            v = run_tests(python, dest, min(per, max(left(), 0.001)))
        finally:
            f.write_text(src, encoding="utf-8")
        res["checked"] += 1
        if v == "pass":
            text = src.splitlines()[m.line - 1].strip() if m.line <= len(src.splitlines()) else ""
            res["survivors"].append((rel, m.line, m.label, text, hot))
        else:
            counter = {"fail": "killed", "timeout": "timeouts"}.get(v, "errors")
            res[counter] += 1
    return done("done")


def render(res: dict) -> str:
    """The text appended to the test result; empty when there is nothing trustworthy to say."""
    if res.get("status") != "done" or not res.get("total"):
        return ""
    sv = res["survivors"]
    head = (f"\n\n[mutation-check] automatic check, {res['secs']} s, on a scratch copy (your files were not touched): "
            f"{res['checked']} small changes were applied one at a time to the code you edited; "
            f"{res['killed']} made a test fail, {len(sv)} survived, "
            f"{res.get('timeouts', 0)} timeout(s), {res.get('errors', 0)} error(s), "
            f"{res['total'] - res['checked']} unchecked.")
    if res.get("partial"):
        head += f" partial: time budget reached, {res['total'] - res['checked']} of {res['total']} not tried."
    if not sv:
        incomplete = res.get("partial") or res.get("timeouts") or res.get("errors")
        return head if incomplete else head + " no survivors among those tried."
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
    """(git root, relative path) for production Python; check suite presence at run time; else None."""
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
    if TEST_PATH.search(rel):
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


def _runner_evidence(result):
    """Only dispatch after a real-looking summary; the copy still decides GREEN."""
    if isinstance(result, str):
        try:
            result = json.loads(result)
        except ValueError:
            pass
    code = None
    if isinstance(result, dict):
        code = result.get("exit_code")
        if result.get("error") or result.get("status") in ("error", "blocked") or code not in (None, 0, 1):
            return False
        result = result.get("output")
    if not isinstance(result, str):
        return False
    text = re.sub(r"\x1b\[[0-9;]*m", "", result)
    kind = "failed" if code == 1 else "passed"
    return bool(re.search(rf"(?m)^[= \t]*(?:\d+ [a-z]+, )*[1-9]\d* {kind}\b[^\n]* in \d+(?:\.\d+)?s\b", text))


def _invocation(tool, args, task_id):
    """Allow only bare full-suite calls and literal `cd DIR && ...`."""
    if args.get("background"):
        return None
    cwd = _abs(args.get("workdir") or ".", task_id)
    if tool == "terminal":
        command = args.get("command", "").strip()
        # Reject quoting and expansions rather than losing their shell semantics.
        if not re.fullmatch(r"[A-Za-z0-9_./& \t-]+", command):
            return None
        words = command.split()
        if words[:1] == ["cd"] and words[2:3] == ["&&"]:
            if words[1].startswith("-") or "&" in words[1] or os.environ.get("CDPATH"):
                return None
            cwd = cwd / words[1]
            words = words[3:]
    else:
        # Do not infer execution from arbitrary Python source or nested calls.
        body = ast.parse(args.get("code", "")).body
        if len(body) != 2 or ast.unparse(body[0]) != "import subprocess" or not isinstance(body[1], ast.Expr):
            return None
        call = body[1].value
        if not isinstance(call, ast.Call) or ast.unparse(call.func) != "subprocess.run" or call.keywords or len(call.args) != 1:
            return None
        words = ast.literal_eval(call.args[0])
        if not isinstance(words, list):
            return None
    if words[:3] in (["python", "-m", "pytest"], ["python3", "-m", "pytest"]):
        words = words[2:]
    if not words or words[0] not in ("pytest", "py.test") or any(w not in ("-q", "-v", "-x") for w in words[1:]):
        return None
    # Never collapse a failed traversal or assume shell logical `..` agrees
    # with the physical parent of a symlink. Stat the literal path in the worker.
    if ".." in cwd.parts:
        return None
    return cwd


def _trusted(root, cfg):
    roots = cfg.get("trusted_roots")
    return isinstance(roots, list) and any(
        isinstance(p, str) and Path(p).is_absolute() and Path(p).resolve() == root for p in roots)


def _snapshot(root):
    """Fingerprint tests, helpers, config and code, not just the edited files."""
    digest = hashlib.sha256()
    count = size = 0
    for directory, dirs, names in os.walk(root):
        dirs[:] = sorted(set(dirs) - SKIP_DIRS)
        if any((Path(directory) / d).is_symlink() for d in dirs):
            return None
        for name in sorted(names):
            path = Path(directory) / name
            if path.is_symlink() or not path.is_file():
                return None
            count += 1
            size += path.stat().st_size
            if count > MAX_FILES or size > MAX_BYTES:
                return None
            digest.update(os.fsencode(path.relative_to(root)) + b"\0")
            digest.update(hashlib.sha256(path.read_bytes()).digest())
    return digest.hexdigest()


def _evaluate(job):
    """One disposable worker owns filesystem scans and all test descendants."""
    cwd = Path(job["cwd"])
    if not cwd.is_dir() or not os.access(cwd, os.X_OK):
        return None
    root = cwd.resolve(strict=True)
    cfg = job["cfg"]
    if not _trusted(root, cfg) or not (root / ".git").exists():
        return None
    targets = {production_py(path) for path in job["edited"]}
    rels = sorted(hit[1] for hit in targets if hit and hit[0] == root and (root / hit[1]).is_file())
    if not rels or not _has_tests(root):
        return None
    fingerprint = _snapshot(root)
    rels = [rel for rel in rels if job["checked"].get(str(root / rel)) != fingerprint]
    if not fingerprint or not rels:
        return None
    extra = {k: cfg[k] for k in ("python", "scratch") if k in cfg}
    lines = {rel: changed_lines(root, rel) for rel in rels}
    remaining = job["deadline"] - time.monotonic() - 0.15
    if remaining <= 0:
        return None
    res = check(root, rels, lines=lines, budget_s=remaining, **extra)
    completed = {}
    if (res["status"] == "done" and not res["partial"] and not res["timeouts"]
            and not res.get("errors") and res["checked"] == res["total"] > 0):
        completed = {str(root / rel): fingerprint for rel in rels}
    event = {key: res[key] for key in ("status", "reason", "total", "checked", "killed", "timeouts", "partial")}
    event.update(files=len(rels), survivors=len(res["survivors"]), errors=res.get("errors", 0),
                 unchecked=res["total"] - res["checked"])
    return completed, event, render(res)


def _dispatch(job):
    # A thread timeout cannot interrupt copytree, AST work or grandchildren.
    if os.name != "posix":
        return None
    payload = json.dumps(job).encode()
    with subprocess.Popen([sys.executable, "-I", "-B", __file__], start_new_session=True,
                          stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.DEVNULL) as worker:
        try:
            output, _ = worker.communicate(payload, timeout=max(0, job["deadline"] - time.monotonic() - 0.05))
        finally:
            # Also reap lingering test descendants on a normal worker exit.
            try:
                os.killpg(worker.pid, signal.SIGKILL)
            except ProcessLookupError:
                pass
        if not worker.returncode:
            return json.loads(output)


def on_transform(tool_name: str = "", args: dict | None = None, result=None, task_id: str = "", **kw):
    """Remember potential edits; resolve them only inside the bounded worker."""
    start = time.monotonic()
    try:
        cfg = _settings()
        if cfg.get("enabled", True) is False or not cfg.get("trusted_roots"):
            return None
        args = args or {}
        sid = kw.get("session_id") or task_id or "?"
        with _lock:
            st = _state.setdefault(sid, {"edited": set(), "checked": {}})
            if tool_name in EDIT_TOOLS:
                path = str(args.get("path") or args.get("file_path") or "")
                if path.endswith(".py"):
                    st["edited"].add(str(_abs(path, task_id)))
                return None
            if tool_name not in RUN_TOOLS or not st["edited"]:
                return None
            job = dict(edited=sorted(st["edited"]), checked=st["checked"].copy(), cfg=cfg, deadline=start + BUDGET_S)
        cwd = _invocation(tool_name, args, task_id)
        if cwd is None or not _runner_evidence(result):
            return None
        job["cwd"] = str(cwd)
        try:
            response = _dispatch(job)
        except subprocess.TimeoutExpired:
            _log(dict(sid=sid, event="check", status="skipped", reason="budget", partial=True,
                      secs=round(time.monotonic() - start, 3)))
            return None
        if not response:
            return None
        completed, event, report = response
        with _lock:
            st["checked"].update(completed)
        _log(dict(event, sid=sid, event="check", secs=round(time.monotonic() - start, 3)))
        return _attach(result, report) if report else None
    except Exception as e:   # fail-open: the model gets the unmodified result
        _log({"event": "error", "error": repr(e)[:200]})
        return None


def register(ctx) -> None:
    ctx.register_hook("transform_tool_result", on_transform)

if __name__ == "__main__":
    print(json.dumps(_evaluate(json.load(sys.stdin))))