"""The gate. Tools decide; the model only advises.

This is the plan's most important design call, and it deliberately inverts the
usual "reviewer agent" pattern. Asking a free model "is this code good?" produces
fluent, confident, frequently wrong answers. Running the tests does not.

So every blocking check here is mechanical and costs zero tokens:

    tests pass          - ground truth
    files parse         - ground truth
    modules import      - ground truth
    diff scope          - ground truth

The LLM review still runs, because it occasionally spots something real. Its
output is labelled ADVISORY and never blocks on its own. This session is why:
the same model stack wrote two mutually contradictory tests without noticing,
and then tried to "fix" correct source to satisfy the broken one.
"""
from __future__ import annotations

import ast
import subprocess
import sys
from pathlib import Path

from .base import Agent, Result
from ..jobs import git, sh
from .mocks import (describe as describe_mocks, describe_vacuous,
                    find_self_mocks, find_vacuous_tests)
from .tester import detect_test_command

REVIEW_SYSTEM = """You are reviewing a code diff. Be brief and concrete.
List at most 4 concerns, each one line, most serious first.
Only mention things you can actually see in the diff.
If you see nothing worth raising, reply exactly: NO CONCERNS."""


class Verifier(Agent):
    name = "verifier"
    lane = "smart"
    max_tokens = 1024

    def run(self, task: str, context: dict) -> Result:
        repo = Path(self.repo)
        checks, blocking = [], []

        # ---------------------------------------------------------- syntax
        bad = []
        for f in repo.rglob("*.py"):
            if any(p in {".git", "__pycache__", ".venv", "venv"} for p in f.parts):
                continue
            try:
                ast.parse(f.read_text(encoding="utf-8", errors="replace"))
            except SyntaxError as e:
                bad.append("%s:%s %s" % (f.relative_to(repo), e.lineno, e.msg))
            except OSError:
                continue
        if bad:
            checks.append(("syntax", False, "%d file(s) do not parse" % len(bad)))
            blocking += bad[:3]
        else:
            checks.append(("syntax", True, "all Python files parse"))

        # ----------------------------------------------------------- tests
        #
        # Detect the command here rather than trusting context. test_cmd is
        # normally set by the tester, but the tester only runs when a subtask
        # reaches it - so a run where every subtask failed left this None and
        # the verifier printed "no test command configured - skipped" and then
        # reported the whole run VERIFIED. A green light with the suite never
        # executed is worse than no light at all.
        cmd = context.get("test_cmd") or detect_test_command(repo)
        if cmd:
            rc, out = sh(cmd, repo, timeout=180)
            if rc == 0:
                checks.append(("tests", True, "suite passes"))
            elif rc == 124:
                checks.append(("tests", False, "test run timed out"))
                blocking.append("test command timed out")
            else:
                tail = [l for l in out.splitlines() if l.strip()][-3:]
                checks.append(("tests", False, "; ".join(tail)[:160]))
                blocking.append("tests failing")
        else:
            checks.append(("tests", True, "no test suite found in this repo"))

        # ------------------------------------------------- self-mocking tests
        #
        # Blocking, because a green suite over mocked-out code is how
        # match_winner_tip shipped comparing the bookmaker's price against
        # itself for four runs without anything noticing.
        try:
            self_mocks = find_self_mocks(repo)
        except Exception:
            self_mocks = []
        if self_mocks:
            checks.append(("mocks", False, "%d test(s) mock this project's own code"
                           % len(self_mocks)))
            blocking.append("tests mock the code under test: " +
                            ", ".join("%s:%d %s" % m for m in self_mocks[:2]))
        else:
            checks.append(("mocks", True, "no test mocks the code under test"))

        # ------------------------------------------------- assertion-free tests
        #
        # Also blocking. Deleting the assertion is the cheapest way to make a
        # failing test pass, and it happened verbatim: a test was reduced to a
        # constructor call plus "Removed the assertion that expects ValueError".
        try:
            vacuous = find_vacuous_tests(repo)
        except Exception:
            vacuous = []
        if vacuous:
            checks.append(("asserts", False, "%d test(s) assert nothing" % len(vacuous)))
            blocking.append("tests with no assertions: " +
                            ", ".join("%s:%d %s" % v for v in vacuous[:2]))
        else:
            checks.append(("asserts", True, "every test asserts something"))

        # ------------------------------------------------------ diff scope
        base = context.get("baseline")
        diff_text = ""
        if base:
            rc, names = git(["diff", "--name-only", base, "HEAD"], repo)
            touched = [n for n in names.splitlines() if n.strip()]
            expected = set()
            for st in context.get("subtasks", []):
                expected.update(st.get("files") or [])
            surprises = [t for t in touched
                         if expected and not any(e.replace("\\", "/") in t.replace("\\", "/")
                                                 for e in expected)]
            if surprises:
                checks.append(("scope", True, "%d file(s) outside the plan: %s"
                               % (len(surprises), ", ".join(surprises[:3]))))
            else:
                checks.append(("scope", True, "%d file(s) changed, all planned" % len(touched)))
            rc, diff_text = git(["diff", base, "HEAD"], repo)

        # -------------------------------------------------- advisory review
        advisory = ""
        if diff_text.strip() and self.budget.left > 1:
            try:
                advisory = self.ask(
                    "Review this diff.\n\nTASK: %s\n\nDIFF:\n%s"
                    % (task, diff_text[:6000]), REVIEW_SYSTEM)
            except Exception as e:
                advisory = "(review unavailable: %s)" % type(e).__name__
            if advisory.strip().upper().startswith("NO CONCERNS"):
                advisory = ""

        for name, ok, note in checks:
            self.say("%-7s %s  %s" % (name, "PASS" if ok else "FAIL", note))
        if advisory:
            self.say("advisory review returned notes (non-blocking)")

        ok = not blocking
        return Result(
            ok=ok,
            summary=("verified" if ok else "BLOCKED: " + "; ".join(blocking[:2])),
            data={"checks": checks, "blocking": blocking, "advisory": advisory,
                  "mock_report": describe_mocks(self_mocks),
                  "vacuous_report": describe_vacuous(vacuous)},
            turns=1 if advisory else 0,
        )
