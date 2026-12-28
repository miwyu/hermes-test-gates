"""tdd-gate — make TDD happen at the moment code is edited, not when the model remembers a skill.

Stage 1 (load gate): the first production-code edit in a session whose agent has not loaded the
`test-driven-development` skill is blocked once with a short TDD summary and an instruction to load
the skill.
Stage 2 (RED window): a production-code edit is allowed only while the window is open. A test run
whose summary reports failures/errors (RED) opens it; a fully passing run (GREEN) closes it.
Escape hatches, both logged: run `echo "tdd-gate refactor: <reason>"` (edits allowed under GREEN
until the next RED) or `echo "tdd-gate off: <reason>"` (gate off for the session).
Only repos that already contain tests are gated; tests, docs, config and Hermes' own files never are.
Fail-open: any internal error allows the edit. Stdlib only.
"""
from __future__ import annotations

import json
import os
import re
import threading
import time
from pathlib import Path

SKILL = "test-driven-development"
EDIT_TOOLS = {"write_file", "patch"}
RUN_TOOLS = {"terminal", "execute_code"}
CODE_EXT = {".py", ".ts", ".tsx", ".js", ".jsx", ".mjs", ".cjs", ".php", ".rb", ".go", ".rs",
            ".java", ".kt", ".swift", ".vue", ".svelte"}
TEST_PATH = re.compile(r"(^|/)(tests?|__tests__|spec)/|(^|/)(test_[^/]*|[^/]*_test\.[a-z]+|[^/]*\.(test|spec)\.[a-z]+|conftest\.py)$")
TEST_CMD = re.compile(r"\b(pytest|py\.test|vitest|jest|phpunit|npm (run )?test|pnpm test|yarn test|go test|cargo test|unittest)\b")
DECLARE = re.compile(r"tdd-gate (refactor|off):\s*(\S.*)", re.I)
MAX_BLOCKS = 6  # per session; past this the gate fails open (logged) so a run can never deadlock


def _stage2() -> bool:
    """settings.json next to this file: {"stage2": false} = nudge-only (load gate only)."""
    try:
        return json.loads(Path(__file__).with_name("settings.json").read_text()).get("stage2") is True
    except (OSError, ValueError, AttributeError, RecursionError):
        return False

LOAD_MSG = (
    "tdd-gate: blocked once — this repo has tests and you are editing production code without the "
    "test-driven-development skill loaded. TDD essentials: (1) write the test list; (2) add ONE "
    "failing test and run it — see it fail for the right reason (RED); (3) write the minimum code to "
    "pass (GREEN); (4) refactor under green; (5) for tests that pass from the start, break the code "
    "on purpose to see them fail. Call skill_view(name='test-driven-development') now, then retry. "
    "Production edits from here on need a RED test run first.")
LOAD_MSG_NUDGE = LOAD_MSG.replace(" Production edits from here on need a RED test run first.", "")
RED_MSG = (
    "tdd-gate: production-code edit blocked — no failing test run since the last green (or none yet). "
    "Write or extend a test for this behaviour, run the tests, and see it FAIL; then retry this edit. "
    "If this edit changes no behaviour (pure refactor), first run: "
    "echo \"tdd-gate refactor: <reason>\". If TDD truly does not apply here, run: "
    "echo \"tdd-gate off: <reason>\" and tell the user why.")

_lock = threading.Lock()
_state: dict[str, dict] = {}


def _home() -> Path:
    try:
        from hermes_constants import get_hermes_home
        return Path(get_hermes_home())
    except Exception:
        return Path(os.environ.get("HERMES_HOME") or Path.home() / ".hermes")


def _log(event: dict) -> None:
    try:
        p = _home() / "logs" / "tdd-gate.jsonl"
        p.parent.mkdir(parents=True, exist_ok=True)
        with p.open("a", encoding="utf-8") as f:
            f.write(json.dumps({"ts": round(time.time(), 3), **event}, ensure_ascii=False) + "\n")
    except Exception:
        pass


def _st(sid: str) -> dict:
    with _lock:
        return _state.setdefault(sid or "?", {"loaded": False, "nudged": False, "windows": {},
                                              "mode": "tdd", "blocks": 0})


def _git_root(p: Path) -> Path | None:
    for d in [p, *p.parents]:
        if (d / ".git").exists():
            return d
    return None


_has_tests_cache: dict[str, bool] = {}


def repo_has_tests(root: Path) -> bool:
    key = str(root)
    if key not in _has_tests_cache:
        found = False
        for n, (dirpath, dirnames, filenames) in enumerate(os.walk(root)):
            dirnames[:] = [d for d in dirnames if d not in {".git", "node_modules", ".venv", "venv", "__pycache__", "dist", "build"}]
            rel = os.path.relpath(dirpath, root).replace(os.sep, "/")
            if any(TEST_PATH.search(f"{rel}/{f}".lstrip("./")) and os.path.splitext(f)[1] in CODE_EXT for f in filenames):
                found = True
                break
            if n > 2000:
                break
        if not found:
            return False  # A first test may appear on the very next edit.
        _has_tests_cache[key] = True
    return _has_tests_cache[key]


def _abs(path: str, task_id: str = "") -> Path:
    """Relative paths resolve against the task's cwd (``hermes chat --in``), not the serve process cwd."""
    p = Path(os.path.expanduser(path))
    if p.is_absolute():
        return p
    try:
        from tools.file_tools import _resolve_path_for_task
        return Path(_resolve_path_for_task(path, task_id or "default"))
    except Exception:
        return Path.cwd() / p


def classify(path: str, task_id: str = "") -> str:
    """'prod' | 'test' | 'other' | 'exempt'."""
    if not path:
        return "other"
    p = _abs(path, task_id)
    p = p.resolve() if p.exists() else p
    hermes = Path.home() / ".hermes"
    try:
        p.relative_to(hermes / "skills"); return "exempt"
    except ValueError:
        pass
    if str(p).startswith(str(hermes)) and "/projects/" not in str(p):
        return "exempt"
    if p.suffix not in CODE_EXT:
        return "other"
    root = _git_root(p.parent)
    if root is None:
        return "exempt"
    rel = str(p.relative_to(root)).replace(os.sep, "/")
    if TEST_PATH.search(rel):
        return "test"
    if not repo_has_tests(root):
        return "exempt"
    return "prod"


def parse_verdict(output: str) -> str:
    """'red' | 'green' | 'none' from a test runner's summary (pytest/jest/vitest/phpunit/go)."""
    t = output or ""
    if t.lstrip().startswith("{"):
        try:
            payload = json.loads(t)
        except (ValueError, RecursionError):
            pass  # Raw runner output can also begin with a brace.
        else:
            t = payload.get("output", "")
            if not isinstance(t, str):
                return "none"
    summaries = re.findall(
        r"^Ran (\d+) tests? in \d+(?:\.\d+)?s\s*\n(FAILED|OK)(?: \(([^)\n]+)\))?\r?$", t, re.M
    )
    if any(status == "FAILED" for _, status, _ in summaries):
        return "red"
    m = re.findall(r"(\d+) (failed|passed|errors?)\b", t)
    if m:
        cnt = {"failed": 0, "passed": 0, "error": 0}
        for n, k in m:
            cnt["error" if k.startswith("error") else k] += int(n)
        if cnt["failed"] or cnt["error"]:
            return "red"
        return "green" if cnt["passed"] else "none"
    if re.search(r"Tests?:\s+\d+ failed|FAILURES!|^--- FAIL|^FAIL\b", t, re.M):
        return "red"
    if re.search(r"Tests?:\s+\d+ passed|^OK \(\d+ test|^ok\s+\S+", t, re.M):
        return "green"
    for count, _, details in summaries:
        skipped = re.search(r"\bskipped=(\d+)", details)
        if int(count) > (int(skipped[1]) if skipped else 0):
            return "green"
    return "none"


def _run_root(args, task_id):
    """Recognize one runner, optionally after a literal cd. Never guess across repos."""
    command = args.get("command", "").strip()
    if args.get("background") or not re.fullmatch(r"[\w./:& \t-]+", command):
        return None
    words = command.split()
    cwd = _abs(args.get("workdir") or ".", task_id)
    if words[:1] == ["cd"] and words[2:3] == ["&&"]:
        if words[1].startswith("-") or "&" in words[1] or os.environ.get("CDPATH"):
            return None
        cwd = cwd / words[1]
        words = words[3:]
    if not words or any("&" in w for w in words) or not cwd.is_dir():
        return None
    if re.fullmatch(r"python[0-9.]*", Path(words[0]).name) and words[1:2] == ["-m"]:
        words = words[2:]
    if not words:
        return None
    words[0] = Path(words[0]).name
    width = next((n for n in (3, 2, 1) if len(words) >= n and TEST_CMD.fullmatch(" ".join(words[:n]))), None)
    if width is None:
        return None
    root = _git_root(cwd.resolve())
    for arg in words[width:]:
        if arg in {"-q", "-qq", "-x", "-v", "-vv", "-s", "--verbose", "--quiet", "--runInBand"}:
            continue
        if arg.startswith("-"):
            return None
        path = cwd / arg.split("::")[0]
        if not path.exists() or _git_root(path.resolve()) != root:
            return None
    return root


def _sid(kw: dict) -> str:
    return kw.get("session_id") or kw.get("task_id") or "?"


def on_post_tool_call(tool_name: str = "", args: dict | None = None, result=None, **kw):
    try:
        args = args or {}
        st = _st(_sid(kw))
        if tool_name == "skill_view" and str(args.get("name", "")).split("/")[-1] == SKILL:
            st["loaded"] = True
            _log({"sid": _sid(kw), "event": "skill_loaded"})
            return None
        if tool_name in RUN_TOOLS:
            cmd = str(args.get("command") or args.get("code") or "")
            d = DECLARE.search(cmd)
            if d:
                want = d.group(1).lower()
                if st["mode"] == "off" and want != "off":      # off holds for the rest of the session
                    _log({"sid": _sid(kw), "event": "declare_ignored", "mode": "off", "requested": want,
                          "reason": d.group(2)[:200]})
                    return None
                st["mode"] = want
                _log({"sid": _sid(kw), "event": "declare", "mode": st["mode"], "reason": d.group(2)[:200]})
                return None
            if TEST_CMD.search(cmd):
                root = _run_root(args, kw.get("task_id") or "")
                if root is None:
                    return None
                v = parse_verdict(result if isinstance(result, str) else json.dumps(result, ensure_ascii=False))
                if v == "red":
                    st["windows"][root] = "open"
                    if st["mode"] == "refactor":
                        st["mode"] = "tdd"
                elif v == "green":
                    st["windows"][root] = "closed"
                _log({"sid": _sid(kw), "event": "test_run", "verdict": v, "root": str(root), "window": st["windows"].get(root, "closed")})
    except Exception as e:  # observer: never break the turn
        _log({"event": "error", "where": "post", "error": repr(e)[:200]})
    return None


def on_pre_tool_call(tool_name: str = "", args: dict | None = None, **kw):
    try:
        if tool_name not in EDIT_TOOLS:
            return None
        args = args or {}
        path = str(args.get("path") or args.get("file_path") or "")
        kind = classify(path, kw.get("task_id") or "")
        sid = _sid(kw)
        st = _st(sid)
        if kind != "prod" or st["mode"] == "off":
            return None
        if st["blocks"] >= MAX_BLOCKS:
            _log({"sid": sid, "event": "fail_open_cap", "path": path, "kind": kind})
            return None
        if not st["loaded"] and not st["nudged"]:
            st["nudged"] = True
            st["blocks"] += 1
            _log({"sid": sid, "event": "block", "stage": "load", "path": path, "kind": kind})
            return {"action": "block", "message": LOAD_MSG if _stage2() else LOAD_MSG_NUDGE}
        root = _git_root(_abs(path, kw.get("task_id") or "").resolve().parent)
        window = st["windows"].get(root, "closed")
        if not _stage2() or window == "open" or st["mode"] == "refactor":
            _log({"sid": sid, "event": "allow", "path": path, "window": window, "mode": st["mode"]})
            return None
        st["blocks"] += 1
        _log({"sid": sid, "event": "block", "stage": "red", "path": path, "kind": kind})
        return {"action": "block", "message": RED_MSG}
    except Exception as e:  # fail-open
        _log({"event": "error", "where": "pre", "error": repr(e)[:200]})
        return None


def register(ctx) -> None:
    ctx.register_hook("pre_tool_call", on_pre_tool_call)
    ctx.register_hook("post_tool_call", on_post_tool_call)