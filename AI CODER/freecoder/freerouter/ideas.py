"""Propose work. Never do it.

Analyses a repository and suggests concrete improvements, written to
`.freecoder/ideas.txt` in exactly the format `auto` consumes.

It does not execute anything, and `ideas` and `auto` are deliberately separate
commands. An agent that invents its own work and runs it unsupervised overnight
is how you come back to four hundred commits you did not ask for. You read the
file, delete what you disagree with, and feed back what is left.

Reuses the AST work already in contract.py and explorer.py rather than adding
more - the point is to spend one turn thinking, not ten turns re-reading files.
"""
from __future__ import annotations

import re
from pathlib import Path

from .agents.base import Agent, Budget, parse_json
from .agents.contract import build_contract
from .agents.explorer import SKIP_DIRS, walk

SYSTEM = """You are proposing improvements to a codebase.

Reply with ONLY a JSON array, at most 8 elements. Each element:
{
  "goal":   an imperative instruction, phrased so a coding agent could execute
            it directly - name real files and real functions,
  "why":    one sentence on the benefit,
  "risk":   "low" | "medium" | "high"
}

Rules:
- Propose work that is concrete and verifiable. "Improve error handling" is
  useless; "add a ValueError for a negative radius in area_circle" is not.
- Prefer things the evidence supports: untested modules, missing edge cases,
  duplicated definitions, TODO comments.
- Do NOT propose rewrites, framework changes, or anything touching more than
  two files - those do not survive an automated run.
- No prose outside the JSON."""


def find_todos(repo: Path, limit: int = 12) -> list[str]:
    out = []
    for p in walk(repo):
        if p.suffix != ".py" or any(part in SKIP_DIRS for part in p.parts):
            continue
        try:
            for n, line in enumerate(p.read_text(encoding="utf-8",
                                                 errors="replace").splitlines(), 1):
                if re.search(r"#\s*(TODO|FIXME|HACK|XXX)\b", line):
                    out.append("%s:%d %s" % (p.relative_to(repo), n, line.strip()[:90]))
                    if len(out) >= limit:
                        return out
        except OSError:
            continue
    return out


def untested_modules(repo: Path) -> list[str]:
    """Modules no test file appears to import - the most useful single signal."""
    tests, modules = [], []
    for p in walk(repo):
        if p.suffix != ".py" or any(part in SKIP_DIRS for part in p.parts):
            continue
        (tests if p.name.startswith("test_") or p.name.endswith("_test.py")
         else modules).append(p)

    imported = set()
    for t in tests:
        try:
            src = t.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        for m in re.finditer(r"^\s*(?:from|import)\s+([A-Za-z_][\w.]*)", src, re.M):
            imported.add(m.group(1).split(".")[0])
    return [str(m.relative_to(repo)) for m in modules if m.stem not in imported]


def gather(repo: Path) -> str:
    parts = [build_contract(repo)]
    untested = untested_modules(repo)
    if untested:
        parts.append("MODULES NO TEST IMPORTS:\n  " + "\n  ".join(untested[:10]))
    todos = find_todos(repo)
    if todos:
        parts.append("TODO/FIXME COMMENTS:\n  " + "\n  ".join(todos))
    if not any(t.name.startswith("test_") for t in walk(repo)):
        parts.append("NOTE: this repository appears to have no tests at all.")
    return "\n\n".join(p for p in parts if p)


def ideas_path(repo: Path) -> Path:
    d = repo / ".freecoder"
    d.mkdir(exist_ok=True)
    return d / "ideas.txt"


class Ideator(Agent):
    name = "ideas"
    lane = "pro"
    max_tokens = 2048


def run(repo, limit: int = 8) -> int:
    repo = Path(repo).resolve()
    evidence = gather(repo)
    if not evidence.strip():
        print("Nothing to analyse - is %s a code repository?" % repo)
        return 2

    print()
    print("FreeCoder ideas")
    print("=" * 72)
    print("repo : %s" % repo)
    print("=" * 72)

    agent = Ideator(Budget(4), repo=repo)
    try:
        raw = agent.ask_json("Repository evidence:\n\n%s\n\nPropose improvements now."
                             % evidence[:7000], SYSTEM)
    except Exception as e:
        print("  could not get proposals: %s: %s" % (type(e).__name__, str(e)[:160]))
        return 1

    if isinstance(raw, dict):
        raw = raw.get("ideas") or raw.get("proposals") or [raw]
    proposals = [p for p in raw if isinstance(p, dict) and p.get("goal")][:limit]
    if not proposals:
        print("  no usable proposals came back")
        return 1

    lines = ["# FreeCoder proposals for %s" % repo.name,
             "# Review these. Delete what you disagree with, then:",
             "#     freerouter auto .freecoder/ideas.txt --repo %s" % repo,
             "#",
             "# NOTHING HERE HAS BEEN EXECUTED.",
             ""]
    for p in proposals:
        risk = str(p.get("risk", "?")).lower()
        lines.append("# [%s risk] %s" % (risk, str(p.get("why", ""))[:140]))
        lines.append(str(p["goal"]).strip())
        lines.append("")
        print("  [%-6s] %s" % (risk, str(p["goal"])[:88]))

    out = ideas_path(repo)
    out.write_text("\n".join(lines), encoding="utf-8")
    print("=" * 72)
    print("  %d proposal(s) written to %s" % (len(proposals), out))
    print("  Nothing was executed and no commit was made.")
    print("=" * 72)
    return 0


def main(argv) -> int:
    repo, limit = ".", 8
    i = 0
    while i < len(argv):
        if argv[i] == "--repo" and i + 1 < len(argv):
            repo = argv[i + 1]; i += 2
        elif argv[i] == "--limit" and i + 1 < len(argv):
            limit = int(argv[i + 1]); i += 2
        else:
            print("usage: ideas [--repo PATH] [--limit N]"); return 2
    return run(repo, limit)
