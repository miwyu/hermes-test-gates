"""Test list (slice 1: generating mutants)
- comparison boundary: `<=` yields `<` and `==` variants on the right line
- guard removal: `if cond:` yields `if False:` (cosmic-ray has no such operator)
- number constant +1
- and/or swap
- priority: sites on the requested lines come first
- each mutant differs from the source in exactly its site and still parses
- docstrings / strings are not mutated; `while` conditions are not forced True (endless loops)
"""
import ast
import importlib.util
from pathlib import Path

spec = importlib.util.spec_from_file_location("mutation_check", Path(__file__).parents[1] / "__init__.py")
mc = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mc)

SRC = '''\
def fee(days, member):
    """Late fee. 3 per day."""
    if days <= 0:
        return 0
    total = days * 3
    if member and total > 10:
        total = 10
    return total
'''


def labels(ms, line):
    return sorted(m.label for m in ms if m.line == line)


def test_comparison_boundary_variants_on_the_right_line():
    ms = mc.mutants(SRC)
    assert "<= -> <" in labels(ms, 3)
    assert "<= -> ==" in labels(ms, 3)


def test_guard_removal_if_false():
    ms = mc.mutants(SRC)
    assert "if cond -> if False" in labels(ms, 3)
    m = [m for m in ms if m.line == 3 and m.label == "if cond -> if False"][0]
    assert "if False:" in m.source


def test_number_constant_plus_one():
    ms = mc.mutants(SRC)
    m = [m for m in ms if m.line == 5 and m.label == "3 -> 4"][0]
    assert "days * 4" in m.source


def test_and_or_swap():
    assert "and -> or" in labels(mc.mutants(SRC), 6)


def test_requested_lines_come_first():
    ms = mc.mutants(SRC, lines={6, 7})
    first = [m.line for m in ms[:4]]
    assert set(first) <= {6, 7}
    assert any(m.line == 3 for m in ms)  # others still follow


def test_each_mutant_parses_and_differs():
    for m in mc.mutants(SRC):
        ast.parse(m.source)
        assert ast.dump(ast.parse(m.source)) != ast.dump(ast.parse(SRC))


def test_docstring_not_mutated_and_while_not_forced_true():
    src = 'def f(n):\n    """Wait 3 times."""\n    while n > 0:\n        n -= 1\n    return n\n'
    ms = mc.mutants(src)
    assert not [m for m in ms if m.line == 2]
    assert "while cond -> while True" not in labels(ms, 3)


def test_syntax_error_source_gives_no_mutants():
    assert mc.mutants("def broken(:\n") == []
