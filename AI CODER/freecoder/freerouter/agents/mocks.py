"""Detect tests that mock the code they are supposed to be testing.

The worst thing this project shipped: `test_tips.py` patched
`engine.edge_percent` and `tips.edge_percent`. The real function never ran, so
`match_winner_tip` went out comparing the bookmaker's price against itself,
produced zero tips on every fixture, and the suite stayed fully green through
four separate runs. A test that mocks its subject is worse than no test - it
manufactures confidence over broken code.

The rule is narrow on purpose. Patching `requests`, `time` or `pathlib` is
legitimate and common. Patching a module that lives in THIS repository is not.
Only the second is flagged, which keeps false positives rare.

Escape hatch: `# freecoder: allow-mock` on the patch line, or anywhere in the
enclosing function or its docstring. Without one, the first false positive would
get the whole check switched off.
"""
from __future__ import annotations

import ast
from pathlib import Path

from .explorer import SKIP_DIRS, walk

ALLOW_MARKER = "freecoder: allow-mock"
MOCK_NAMES = {"patch", "MagicMock", "Mock", "AsyncMock", "patch.object"}


def project_modules(repo: Path) -> set[str]:
    """Importable module names defined in this repo."""
    names = set()
    for p in walk(repo):
        if p.suffix == ".py" and not any(part in SKIP_DIRS for part in p.parts):
            names.add(p.stem)
    return names


def _dotted(node) -> str:
    """Render `a.b.c` from an attribute chain."""
    parts = []
    while isinstance(node, ast.Attribute):
        parts.append(node.attr)
        node = node.value
    if isinstance(node, ast.Name):
        parts.append(node.id)
    return ".".join(reversed(parts))


def _call_name(node: ast.Call) -> str:
    f = node.func
    if isinstance(f, ast.Name):
        return f.id
    if isinstance(f, ast.Attribute):
        return _dotted(f)
    return ""


def _targets_project(arg, modules: set[str]) -> str | None:
    """If a patch target names a module from this repo, return the target."""
    if not isinstance(arg, ast.Constant) or not isinstance(arg.value, str):
        return None
    head = arg.value.split(".")[0]
    return arg.value if head in modules else None


def find_self_mocks(repo) -> list[tuple[str, int, str]]:
    """Every place a test patches this project's own code.

    Returns (relative_path, line, target).
    """
    repo = Path(repo)
    modules = project_modules(repo)
    findings: list[tuple[str, int, str]] = []

    for path in walk(repo):
        name = path.name.lower()
        if not (name.startswith("test_") or name.endswith("_test.py")):
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (SyntaxError, OSError, ValueError):
            continue
        lines = source.splitlines()

        # Functions whose body or docstring opts out.
        exempt_ranges = []
        for node in ast.walk(tree):
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                doc = ast.get_docstring(node) or ""
                end = getattr(node, "end_lineno", node.lineno)
                if ALLOW_MARKER in doc:
                    exempt_ranges.append((node.lineno, end))

        def exempt(line_no: int) -> bool:
            if 0 < line_no <= len(lines) and ALLOW_MARKER in lines[line_no - 1]:
                return True
            # A decorator sits above its def; check the line before too.
            if 1 < line_no <= len(lines) and ALLOW_MARKER in lines[line_no - 2]:
                return True
            return any(lo <= line_no <= hi for lo, hi in exempt_ranges)

        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            fname = _call_name(node)
            if not any(fname == m or fname.endswith("." + m) for m in MOCK_NAMES):
                continue
            for arg in node.args:
                target = _targets_project(arg, modules)
                if target and not exempt(node.lineno):
                    findings.append(
                        (str(path.relative_to(repo)), node.lineno, target))
    return findings


def find_vacuous_tests(repo) -> list[tuple[str, int, str]]:
    """Test functions that assert nothing at all.

    When a test fails, the cheapest way to make it pass is to delete the
    assertion. That happened here verbatim - a test was left as a cache
    construction plus the comment "Removed the assertion that expects
    ValueError". It passed forever afterwards and checked nothing.

    A test with no assertion is worse than a missing test: it occupies the slot
    where real coverage would go and reports green while doing it.

    `pytest.raises` / `assertRaises` blocks count, since the assertion there is
    the context manager itself.
    """
    repo = Path(repo)
    findings: list[tuple[str, int, str]] = []

    for path in walk(repo):
        name = path.name.lower()
        if not (name.startswith("test_") or name.endswith("_test.py")):
            continue
        try:
            source = path.read_text(encoding="utf-8", errors="replace")
            tree = ast.parse(source)
        except (SyntaxError, OSError, ValueError):
            continue
        lines = source.splitlines()

        for node in ast.walk(tree):
            if not isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
                continue
            if not node.name.startswith("test_"):
                continue
            if any(ALLOW_MARKER in (l or "") for l in
                   lines[node.lineno - 1:getattr(node, "end_lineno", node.lineno)]):
                continue

            checks = 0
            for n in ast.walk(node):
                if isinstance(n, ast.Assert):
                    checks += 1
                elif isinstance(n, ast.Call):
                    fn = n.func
                    attr = getattr(fn, "attr", None) or getattr(fn, "id", "")
                    if attr.startswith("assert") or attr in ("raises", "fail"):
                        checks += 1
                elif isinstance(n, (ast.With, ast.AsyncWith)):
                    for item in n.items:
                        f = getattr(item.context_expr, "func", None)
                        a = getattr(f, "attr", None) or getattr(f, "id", "")
                        if a in ("raises", "assertRaises", "assertRaisesRegex"):
                            checks += 1
            if checks == 0:
                findings.append((str(path.relative_to(repo)), node.lineno, node.name))
    return findings


def describe_vacuous(findings) -> str:
    if not findings:
        return ""
    out = ["%d test(s) assert nothing:" % len(findings)]
    for rel, line, name in findings[:6]:
        out.append("   %s:%d %s" % (rel, line, name))
    out.append("A test with no assertion passes forever and checks nothing.")
    return "\n".join(out)


def describe(findings) -> str:
    if not findings:
        return ""
    out = ["%d test(s) mock this project's own code:" % len(findings)]
    for rel, line, target in findings[:6]:
        out.append("   %s:%d patches %s" % (rel, line, target))
    out.append("A test that mocks its subject cannot fail when the subject breaks.")
    out.append("Test the real function, or add '# %s' if the mock is genuinely needed."
               % ALLOW_MARKER)
    return "\n".join(out)
