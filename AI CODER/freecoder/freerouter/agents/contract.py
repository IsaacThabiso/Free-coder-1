"""The project's real API shapes, derived from the code itself.

The coder used to see only a subtask description. It never saw the shape of the
code around it, so every run re-decided what things meant. The `Tip` dataclass
grew to nine fields in one run while the constructor call stayed at four from
another; nothing reconciled them and every call raised TypeError. Units drifted
the same way (0.02 against 2.0), as did dict keys (fixtures_with_tips against
tips).

A hand-written spec would go stale the first time the code changed. This is
generated from the AST at run start, so it cannot disagree with reality - it IS
reality, compressed.

Costs zero turns. Adds roughly 300 tokens to each coder prompt, against an
8192-token lane budget.
"""
from __future__ import annotations

import ast
from pathlib import Path

from .explorer import SKIP_DIRS, walk

# A contract listing every module in a large repo would swamp the prompt. These
# caps keep it useful: enough to prevent drift, small enough to stay cheap.
MAX_MODULES = 14
MAX_MEMBERS = 14


def _signature(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
    """Render a def's parameters, including defaults, without the body."""
    a = node.args
    parts: list[str] = []

    positional = list(a.posonlyargs) + list(a.args)
    # Defaults bind to the TAIL of the positional list, so offset from the end.
    first_default = len(positional) - len(a.defaults)
    for i, arg in enumerate(positional):
        if arg.arg in ("self", "cls"):
            continue
        if i >= first_default:
            parts.append("%s=%s" % (arg.arg, _literal(a.defaults[i - first_default])))
        else:
            parts.append(arg.arg)

    if a.vararg:
        parts.append("*" + a.vararg.arg)
    for arg, default in zip(a.kwonlyargs, a.kw_defaults):
        parts.append("%s=%s" % (arg.arg, _literal(default)) if default else arg.arg)
    if a.kwarg:
        parts.append("**" + a.kwarg.arg)
    return "%s(%s)" % (node.name, ", ".join(parts))


def _literal(node) -> str:
    if node is None:
        return "None"
    try:
        return repr(ast.literal_eval(node))
    except (ValueError, TypeError, SyntaxError):
        return "..."


def _is_dataclass(node: ast.ClassDef) -> bool:
    for d in node.decorator_list:
        target = d.func if isinstance(d, ast.Call) else d
        name = getattr(target, "id", None) or getattr(target, "attr", None)
        if name == "dataclass":
            return True
    return False


def _fields(node: ast.ClassDef) -> list[str]:
    """Annotated class attributes, in declaration order.

    Order matters: these are positional constructor arguments, and getting the
    order or the count wrong is exactly the bug this module exists to prevent.
    """
    out = []
    for item in node.body:
        if isinstance(item, ast.AnnAssign) and isinstance(item.target, ast.Name):
            out.append(item.target.id)
    return out


def module_contract(path: Path) -> list[str]:
    """One module's public shapes, as display lines."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, OSError, ValueError):
        return []

    lines: list[str] = []
    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            if _is_dataclass(node):
                f = _fields(node)
                lines.append("  @dataclass %s(%s)" % (node.name, ", ".join(f)))
            else:
                methods = [m.name for m in node.body
                           if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))
                           and not m.name.startswith("_")]
                lines.append("  class %s: %s" % (node.name, ", ".join(methods[:8])))
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                lines.append("  " + _signature(node))
        elif isinstance(node, ast.Assign):
            # Module-level constants are part of the contract too: MIN_EDGE
            # being 2.0 rather than 0.02 is precisely the kind of thing that
            # drifted between runs.
            for t in node.targets:
                if isinstance(t, ast.Name) and t.id.isupper():
                    lines.append("  %s = %s" % (t.id, _literal(node.value)))
    return lines[:MAX_MEMBERS]


def build_contract(repo, focus: list[str] | None = None) -> str:
    """A compact map of the repo's real API shapes.

    `focus` names files the current subtask touches; those are listed first so
    the most relevant shapes survive if the caps bite.
    """
    repo = Path(repo)
    py = [p for p in walk(repo)
          if p.suffix == ".py"
          and not any(part in SKIP_DIRS for part in p.parts)
          and not p.name.startswith("test_")]

    if focus:
        wanted = {f.replace("\\", "/").lower() for f in focus}
        py.sort(key=lambda p: str(p.relative_to(repo)).replace("\\", "/").lower()
                not in wanted)

    blocks = []
    for path in py[:MAX_MODULES]:
        lines = module_contract(path)
        if lines:
            blocks.append("%s\n%s" % (path.relative_to(repo), "\n".join(lines)))
    if not blocks:
        return ""

    return ("EXISTING CODE - these are the REAL shapes in this repository, read "
            "directly from the source. Match them exactly. Do not invent field "
            "names, reorder dataclass fields, or change a function's parameters "
            "unless the task explicitly says to.\n\n" + "\n\n".join(blocks))
