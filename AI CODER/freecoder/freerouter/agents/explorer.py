"""Codebase understanding, done with tools rather than tokens.

Search is free; model calls are not. So this builds its picture of the repo from
ripgrep and Python's `ast` module, and spends at most one LLM call turning the
findings into a brief.

What it returns is deliberately small - a symbol index and a shortlist of
relevant files, never file bodies. The next agent gets orientation, not payload.
"""
from __future__ import annotations

import ast
import re
import subprocess
from pathlib import Path

from .base import Agent, Result

# Directories never worth walking.
SKIP_DIRS = {".git", "__pycache__", ".venv", "venv", "node_modules", ".pytest_cache",
             "dist", "build", ".mypy_cache", ".ruff_cache", ".aider.tags.cache.v3"}
CODE_EXT = {".py", ".js", ".ts", ".tsx", ".jsx", ".go", ".rs", ".java", ".rb",
            ".c", ".cpp", ".h", ".css", ".html", ".toml", ".json", ".md"}

STOPWORDS = {"the", "a", "an", "and", "or", "to", "for", "with", "add", "make",
             "create", "build", "into", "that", "this", "from", "of", "in", "on",
             "it", "is", "be", "new", "use", "using", "should", "please", "then"}


def walk(repo: Path, limit: int = 400) -> list[Path]:
    out = []
    for p in repo.rglob("*"):
        if len(out) >= limit:
            break
        if p.is_dir() or p.suffix.lower() not in CODE_EXT:
            continue
        if any(part in SKIP_DIRS for part in p.parts):
            continue
        out.append(p)
    return out


def python_symbols(path: Path) -> dict:
    """Top-level functions, classes and imports, via AST - no LLM, no regex guessing."""
    try:
        tree = ast.parse(path.read_text(encoding="utf-8", errors="replace"))
    except (SyntaxError, OSError, ValueError):
        return {"functions": [], "classes": [], "imports": []}
    funcs, classes, imports = [], [], []
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            funcs.append(node.name)
        elif isinstance(node, ast.ClassDef):
            classes.append(node.name)
            funcs.extend("%s.%s" % (node.name, m.name) for m in node.body
                         if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef)))
        elif isinstance(node, ast.Import):
            imports.extend(a.name for a in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            imports.append(node.module)
    return {"functions": funcs, "classes": classes, "imports": imports}


def keywords(text: str) -> list[str]:
    words = re.findall(r"[A-Za-z_][A-Za-z0-9_]{2,}", text.lower())
    seen, out = set(), []
    for w in words:
        if w in STOPWORDS or w in seen:
            continue
        seen.add(w)
        out.append(w)
    return out[:12]


def _is_noise(path: str) -> bool:
    """Agent scratch files match task keywords trivially and mean nothing.

    `.aider.chat.history.md` contains the whole conversation, so it matches every
    keyword in the request and would always rank first.
    """
    name = Path(path).name.lower()
    return name.startswith(".aider") or name.endswith(".log")


def grep(repo: Path, terms: list[str], limit: int = 40) -> dict:
    """Score files by how many task keywords they contain.

    Uses ripgrep when available (it ships with Git for Windows) and falls back to
    reading files directly, so this never hard-depends on an external binary.
    """
    hits: dict[str, int] = {}
    rg = _find_rg()
    for term in terms:
        if rg:
            try:
                p = subprocess.run([rg, "-l", "-i", "--max-count", "1", term, str(repo)],
                                   capture_output=True, text=True,
                                   stdin=subprocess.DEVNULL, timeout=25)
                files = [l.strip() for l in p.stdout.splitlines() if l.strip()]
            except Exception:
                files = []
        else:
            files = []
            for f in walk(repo):
                try:
                    if term in f.read_text(encoding="utf-8", errors="replace").lower():
                        files.append(str(f))
                except OSError:
                    continue
        for f in files:
            if any(part in SKIP_DIRS for part in Path(f).parts) or _is_noise(f):
                continue
            hits[f] = hits.get(f, 0) + 1
    return dict(sorted(hits.items(), key=lambda kv: -kv[1])[:limit])


def _find_rg():
    for cand in ("rg", r"C:\Program Files\Git\usr\bin\rg.exe"):
        try:
            subprocess.run([cand, "--version"], capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=10)
            return cand
        except Exception:
            continue
    return None


class Explorer(Agent):
    name = "explorer"
    lane = "fast"
    max_tokens = 1024

    def run(self, task: str, context: dict) -> Result:
        repo = Path(self.repo)
        files = walk(repo)
        self.say("%d source files" % len(files))

        symbols, py_count = {}, 0
        for f in files:
            if f.suffix == ".py":
                s = python_symbols(f)
                if s["functions"] or s["classes"]:
                    symbols[str(f.relative_to(repo))] = s
                    py_count += 1

        terms = keywords(task)
        relevant = grep(repo, terms)
        rel = [str(Path(f).relative_to(repo)) if str(f).startswith(str(repo)) else f
               for f in relevant]
        self.say("keywords %s -> %d candidate files" % (",".join(terms[:5]), len(rel)))

        tests = [str(f.relative_to(repo)) for f in files
                 if f.name.startswith("test_") or f.name.endswith("_test.py")]

        brief = {
            "file_count": len(files),
            "python_modules": py_count,
            "relevant_files": rel[:12],
            "test_files": tests[:10],
            "symbols": {k: v["functions"][:8] for k, v in list(symbols.items())[:12]},
            "keywords": terms,
        }

        # A compact text brief for the planner. Costs zero turns to produce - the
        # LLM is not involved in exploration at all.
        lines = ["Repository: %d files, %d Python modules." % (len(files), py_count)]
        if rel:
            lines.append("Files matching the request: " + ", ".join(rel[:8]))
        if tests:
            lines.append("Existing tests: " + ", ".join(tests[:6]))
        for path, syms in list(brief["symbols"].items())[:8]:
            if syms:
                lines.append("  %s: %s" % (path, ", ".join(syms[:6])))
        brief["text"] = "\n".join(lines)

        return Result(ok=True, summary="%d files scanned, %d relevant"
                      % (len(files), len(rel)), data=brief, turns=0)
