"""Testing and debugging.

Running the suite costs nothing, so it runs on every subtask. The model is only
involved when something actually fails, and then it gets the traceback rather
than the whole repository.

Reuses `jobs.sh`, which must keep `stdin=DEVNULL` and `shell=False` - that exact
combination was bisected as the only one that does not hang pytest in this
environment.
"""
from __future__ import annotations

import re
from pathlib import Path

from .base import Agent, Result
from ..jobs import sh

PY = r'"C:\Program Files\Python312\python.exe"'

# Ordered by how specific the signal is. A repo with a package.json and a tests/
# directory is more likely Python-tested than npm-tested, so pytest is checked
# first when both exist.
DETECT = [
    ("pytest.ini", PY + " -m pytest -q"),
    ("pyproject.toml", PY + " -m pytest -q"),
    ("tests", PY + " -m pytest -q"),
    ("package.json", "npm test --silent"),
    ("go.mod", "go test ./..."),
    ("Cargo.toml", "cargo test"),
]

DEBUG_SYSTEM = """You are debugging a failing test.

FIRST decide which side is wrong. You are shown the source AND the test. Do not
assume the source is at fault - that assumption destroys working code.

The test is wrong when it calls an API that was never specified: passing a
keyword argument the class does not define, importing a name that does not
exist, or asserting behaviour the task never asked for. In that case reply
starting with the exact words THE TEST IS WRONG, then say which line and why.

The source is wrong when it fails to do what the test correctly demands. Then
THE TEST DEFINES THE CONTRACT: if it asserts a specific exception or value, your
fix must satisfy exactly that - never propose different behaviour.

Reply with at most 3 short lines:
  1. what broke
  2. which file is at fault
  3. the single change that fixes it"""


def detect_test_command(repo: Path) -> str | None:
    for marker, cmd in DETECT:
        if (repo / marker).exists():
            # A tests/ dir with no test files is a false positive.
            if marker == "tests" and not any(repo.glob("tests/test_*.py")):
                continue
            return cmd
    if any(repo.glob("test_*.py")):
        return PY + " -m pytest -q"
    return None


def failure_excerpt(output: str, limit: int = 2000) -> str:
    """The interesting part of a pytest run is the end, not the beginning."""
    lines = output.splitlines()
    for i, line in enumerate(lines):
        if re.search(r"=+ (FAILURES|ERRORS) =+", line):
            return "\n".join(lines[i:])[:limit]
    return "\n".join(lines[-40:])[:limit]


TRACE_REF = re.compile(r"([A-Za-z0-9_./\\-]+\.py):(\d+)")


def cited_code(repo: Path, output: str, span: int = 8, budget: int = 2600) -> str:
    """Source around every file:line the traceback cites.

    Without this the diagnosis is blind: it sees "Player got an unexpected
    keyword argument 'throw'" and cannot tell whether the test is wrong or the
    class is incomplete. Asked to guess, a free model reliably blames the
    source - which is the one answer that destroys working code.

    Showing both sides is what makes "which of these two is wrong?" answerable.
    """
    seen, chunks, used = set(), [], 0
    for m in TRACE_REF.finditer(output):
        rel, line_no = m.group(1), int(m.group(2))
        path = (repo / rel.replace("\\", "/")).resolve()
        key = (str(path), line_no // 20)
        if key in seen or not path.is_file():
            continue
        seen.add(key)
        try:
            lines = path.read_text(encoding="utf-8", errors="replace").splitlines()
        except OSError:
            continue
        lo, hi = max(0, line_no - span), min(len(lines), line_no + span)
        body = "\n".join("%5d| %s" % (i + 1, lines[i]) for i in range(lo, hi))
        chunk = "--- %s (around line %d) ---\n%s" % (rel, line_no, body)
        if used + len(chunk) > budget:
            break
        chunks.append(chunk)
        used += len(chunk)
    return "\n\n".join(chunks)


# Names appearing in an error message that are worth looking up, e.g. the
# "Player" in "Player.__init__() got an unexpected keyword argument 'throw'".
ERROR_SYMBOL = re.compile(r"\b([A-Za-z_][A-Za-z0-9_]{2,})(?=\.__init__|\.\w+\(|\()")


def symbol_definitions(repo: Path, output: str, limit: int = 2) -> str:
    """Definitions of symbols named in the error but absent from the traceback.

    cited_code follows file:line references, which covers most failures. It does
    not cover an error that names a symbol defined somewhere the traceback never
    points at - and that was exactly the case that produced the worst diagnosis
    of this project: told only that Player got an unexpected keyword, the model
    proposed adding that keyword to a perfectly correct class.
    """
    error_lines = [l for l in output.splitlines()
                   if "Error" in l or "error:" in l]
    names, seen = [], set()
    for line in error_lines:
        for m in ERROR_SYMBOL.finditer(line):
            n = m.group(1)
            if n in seen or n in ("self", "cls", "assert", "print", "Error"):
                continue
            seen.add(n)
            names.append(n)

    chunks = []
    for name in names[:limit]:
        for path in repo.rglob("*.py"):
            if any(p in {".git", "__pycache__", ".venv", "venv"} for p in path.parts):
                continue
            try:
                src = path.read_text(encoding="utf-8", errors="replace").splitlines()
            except OSError:
                continue
            for i, line in enumerate(src):
                if re.match(r"\s*(class|def)\s+%s\b" % re.escape(name), line):
                    body = "\n".join("%5d| %s" % (j + 1, src[j])
                                     for j in range(i, min(len(src), i + 12)))
                    chunks.append("--- definition of %s in %s ---\n%s"
                                  % (name, path.relative_to(repo), body))
                    break
            if chunks and chunks[-1].startswith("--- definition of %s" % name):
                break
    return "\n\n".join(chunks)


class Tester(Agent):
    name = "tester"
    lane = "code"
    max_tokens = 1024

    def run(self, task, context: dict) -> Result:
        repo = Path(self.repo)
        cmd = context.get("test_cmd") or detect_test_command(repo)
        if not cmd:
            self.say("no test suite detected - skipping")
            return Result(ok=True, summary="no tests to run", turns=0,
                          data={"skipped": True})

        rc, out = sh(cmd, repo, timeout=180)
        if rc == 0:
            passed = re.search(r"(\d+) passed", out)
            self.say("PASS%s" % ("  (%s tests)" % passed.group(1) if passed else ""))
            return Result(ok=True, summary="tests pass", turns=0,
                          data={"test_cmd": cmd})
        if rc == 124:
            self.say("test command timed out")
            return Result(ok=False, summary="test run timed out", turns=0,
                          data={"test_cmd": cmd, "timeout": True})

        excerpt = failure_excerpt(out)
        failed = re.findall(r"FAILED (\S+)", out)
        self.say("FAIL%s" % ("  " + ", ".join(failed[:3]) if failed else ""))

        diagnosis = ""
        if self.budget.left > 2:
            try:
                code = cited_code(repo, out)
                defs = symbol_definitions(repo, out)
                evidence = "\n\n".join(x for x in (code, defs) if x)
                diagnosis = self.ask(
                    "Test command: %s\n\nFAILURE OUTPUT:\n%s\n\nRELEVANT SOURCE:\n%s"
                    % (cmd, excerpt, evidence or "(none located)"), DEBUG_SYSTEM)
                for line in diagnosis.strip().splitlines()[:3]:
                    if line.strip():
                        self.say("  " + line.strip()[:100])
            except Exception as e:
                diagnosis = "(diagnosis unavailable: %s)" % type(e).__name__

        # A model that says the TEST is wrong is worth surfacing loudly: the
        # loop's worst failure mode is rewriting correct source to satisfy a
        # broken test, which happened in this project before this check existed.
        test_at_fault = bool(re.search(
            r"THE TEST IS WRONG|\btests?\b[^.\n]{0,40}\b(is wrong|are wrong|at fault|"
            r"incorrect|contradic)", diagnosis, re.I))
        return Result(ok=False, turns=1 if diagnosis else 0,
                      summary="tests failing: %s" % (", ".join(failed[:2]) or "see output"),
                      data={"test_cmd": cmd, "excerpt": excerpt, "failed": failed,
                            "diagnosis": diagnosis, "test_at_fault": test_at_fault})
