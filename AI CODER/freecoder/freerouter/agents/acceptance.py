"""Did the commit actually do the job?

The loop used to count any commit as success. So when asked for a nine-field
constructor written out verbatim, the coder committed "feat: add kelly_fraction
import to tips.py" and the run moved on satisfied. That happened repeatedly, and
ten commits later the constructor still had four arguments.

Two mechanical checks, both zero-token:

  * a diff that only touches import lines has not implemented anything
  * the planner already writes a `verify` step for every subtask, and until now
    nothing ever ran it (captured in planner.py, printed only in plan mode)

Neither asks a model whether the work is done. Both look at what changed.
"""
from __future__ import annotations

import re
from pathlib import Path

from ..jobs import git, sh

IMPORT_LINE = re.compile(r"^[+-]\s*(import\s+\w|from\s+[\w.]+\s+import)")
DIFF_META = re.compile(r"^(diff |index |--- |\+\+\+ |@@ |new file|deleted file|"
                       r"similarity |rename |Binary )")

# Wording that implies real logic, not just wiring. Used to decide whether an
# import-only diff is plausibly complete.
LOGIC_WORDS = ("implement", "compute", "calculate", "return", "populate", "field",
               "rewrite", "fix", "add a function", "constructor", "handle",
               "validate", "render", "route", "class", "method", "loop")


def changed_lines(repo: Path, before: str, after: str) -> tuple[int, int]:
    """(substantive, total) changed lines between two commits."""
    rc, diff = git(["diff", before, after], repo)
    if rc != 0:
        return (0, 0)
    total = substantive = 0
    for line in diff.splitlines():
        if DIFF_META.match(line) or not line[:1] in "+-":
            continue
        total += 1
        stripped = line[1:].strip()
        if not stripped or stripped.startswith("#"):
            continue
        if IMPORT_LINE.match(line):
            continue
        substantive += 1
    return (substantive, total)


# Words that look like identifiers but are just English in a task description.
_NOT_SYMBOLS = {
    "get_or", "make_sure", "test_the", "add_a", "the_file", "make_it",
    "instead_of", "as_well", "so_that", "such_as",
}


def named_symbols(subtask: dict) -> list[str]:
    """Identifiers the task explicitly names, e.g. get_or_default.

    Backticked or snake_case names in a request are the thing being asked for.
    If none of them appear anywhere in the diff, the commit did not do the job
    however substantial it looks.
    """
    text = (subtask.get("detail") or "") + " " + (subtask.get("title") or "")
    out, seen = [], set()
    # Backticked first - the most deliberate signal.
    for m in re.finditer(r"`([A-Za-z_][A-Za-z0-9_]{2,})`", text):
        n = m.group(1)
        if n not in seen:
            seen.add(n); out.append(n)
    # Then bare snake_case with at least one underscore, which English rarely is.
    for m in re.finditer(r"\b([a-z][a-z0-9]*(?:_[a-z0-9]+)+)\b", text):
        n = m.group(1)
        if n not in seen and n not in _NOT_SYMBOLS and not n.endswith("_py"):
            seen.add(n); out.append(n)
    return out[:6]


def mentions_named_symbol(repo: Path, subtask: dict, before: str, after: str) -> bool:
    """Did the diff touch at least one symbol the task actually named?"""
    wanted = named_symbols(subtask)
    if not wanted:
        return True                       # nothing named: nothing to check
    rc, diff = git(["diff", before, after], repo)
    if rc != 0:
        return True
    added = "\n".join(l for l in diff.splitlines() if l.startswith("+"))
    return any(w in added for w in wanted)


def looks_like_command(verify: str) -> bool:
    v = (verify or "").strip()
    if not v or len(v) > 300 or "\n" in v:
        return False
    return v.split()[0] in ("python", "pytest", "npm", "go", "cargo", "py", "make")


def check(repo, subtask: dict, before: str, after: str,
          run_verify: bool = True) -> tuple[bool, str]:
    """True when the commit plausibly completed the subtask.

    Returns (accepted, reason). The reason is fed straight back to the coder on
    rejection, because previously it got no signal at all that it had
    under-delivered.
    """
    repo = Path(repo)

    if before == after:
        return False, "no commit was made"

    substantive, total = changed_lines(repo, before, after)
    detail = ((subtask.get("detail") or "") + " " + (subtask.get("title") or "")).lower()
    wants_logic = any(w in detail for w in LOGIC_WORDS)

    if substantive == 0 and total > 0:
        return False, ("the diff only adds import lines - no logic was changed. "
                       "The task was: %s" % (subtask.get("title") or "")[:120])

    # A task asking for real logic that produced one or two substantive lines is
    # almost always a fragment - an import plus a stray blank, or a signature
    # touched without a body.
    if wants_logic and substantive < 3:
        return False, ("only %d line(s) of real change for a task that asks for "
                       "logic. This looks unfinished. The task was: %s"
                       % (substantive, (subtask.get("title") or "")[:120]))

    # A commit can be substantial and still miss the point. Asked to add tests
    # for get_or_default, the coder wrote four tests that all called get()
    # instead - green suite, new method completely untested. Substantive-line
    # counting cannot see that; naming can.
    if not mentions_named_symbol(repo, subtask, before, after):
        named = ", ".join(named_symbols(subtask))
        return False, ("the change never mentions %s, which the task is about. "
                       "It may have modified the wrong thing." % named)

    verify = subtask.get("verify") or ""
    if run_verify and looks_like_command(verify):
        rc, out = sh(verify, repo, timeout=120)
        if rc == 124:
            return True, "verify command timed out - accepted on the diff"
        if rc != 0:
            tail = [l for l in out.splitlines() if l.strip()][-2:]
            return False, ("the subtask's own verify step failed: %s -> %s"
                           % (verify[:80], "; ".join(tail)[:160]))

    return True, "%d substantive line(s) changed" % substantive
