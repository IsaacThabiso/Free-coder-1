"""The manager: decides who runs, in what order, and when to stop.

Three execution modes:

    PLAN    explore and plan only. Writes nothing, touches nothing, and is the
            only mode that will run on a dirty tree. Saves the plan so it can be
            reviewed and executed later.
    MANUAL  same pipeline, but every subtask needs your approval before the
            coder touches a file. Approve, skip, or quit at each step.
    AUTO    runs start to finish unattended. What you want once you trust it.

The loop is explore -> plan -> (code -> test -> retry) -> verify. Only summaries
travel between hops; raw file contents never do, which is what keeps a 6,000
tokens-per-minute ceiling survivable.

Two behaviours matter more than the happy path:

  * AUTO and MANUAL refuse to start on a dirty tree and print the baseline
    commit, so any run is one `git reset --hard` away from undone.
  * If the tester reports the TEST is wrong rather than the source, the run
    STOPS. Rewriting correct code to satisfy a broken test is the worst thing
    this loop can do, and it is a failure mode already observed in this project.
"""
from __future__ import annotations

import json
import sys
import time
from pathlib import Path

from ..jobs import git, head, is_clean, is_repo
from . import acceptance
from .base import Budget, BudgetExceeded, Result, RouterError
from .coder import Coder
from .explorer import Explorer
from .planner import Planner
from .tester import Tester
from .verifier import Verifier

MAX_RETRIES = 2
MAX_NUDGES = 2       # how often to push back on an incomplete commit
MODES = ("auto", "manual", "plan")


def targets_tests(subtask: dict) -> bool:
    """Is this subtask explicitly about writing or repairing tests?

    The "the test is wrong, so stop" guard exists to stop the loop rewriting
    correct source to satisfy a broken test. But when the job IS to fix the
    test, that same finding is the expected result, and halting on it makes the
    requested work impossible. So the guard is suspended for test-targeted
    subtasks.
    """
    files = " ".join(subtask.get("files") or []).lower()
    text = (subtask.get("title", "") + " " + subtask.get("detail", "")).lower()
    file_is_test = any(t in files for t in ("test_", "_test.", "tests/", "tests\\",
                                            ".spec.", ".test."))
    asked_for_tests = any(p in text for p in ("fix the test", "fix test", "the test is",
                                              "rewrite the test", "update the test",
                                              "correct the test", "test file"))
    return file_is_test or asked_for_tests


def plan_path(repo: Path) -> Path:
    """Where a saved plan lives, inside the target repo.

    Add `.freecoder/` to the repo's .gitignore - a saved plan is working state,
    not something to commit, and leaving it untracked otherwise shows up in
    every `git status` forever.
    """
    d = repo / ".freecoder"
    d.mkdir(exist_ok=True)
    return d / "plan.json"


def confirm(prompt: str, default: str = "q") -> str:
    """Ask the operator. Returns 'y', 's' (skip) or 'q' (quit).

    If there is no terminal to ask, this returns 'q'. Manual mode must never
    silently become auto mode just because stdin was closed.
    """
    if not sys.stdin or not sys.stdin.isatty():
        print("   (no terminal available for approval - stopping)")
        return "q"
    try:
        ans = input(prompt).strip().lower()
    except (EOFError, KeyboardInterrupt):
        print()
        return "q"
    if ans in ("y", "yes"):
        return "y"
    if ans in ("s", "skip"):
        return "s"
    if ans in ("q", "quit", "n", "no"):
        return "q"
    return default


class Orchestrator:
    def __init__(self, repo, max_turns: int = 25, test_cmd: str | None = None,
                 mode: str = "auto", verbose: bool = True):
        self.repo = Path(repo).resolve()
        self.budget = Budget(max_turns)
        self.test_cmd = test_cmd
        self.mode = mode if mode in MODES else "auto"
        self.verbose = verbose

    def _agent(self, cls):
        return cls(self.budget, repo=self.repo, verbose=self.verbose)

    # ------------------------------------------------------------------ entry
    def build(self, request: str, from_plan: bool = False) -> int:
        repo = self.repo
        # Recover the original request before printing the header, so a
        # --from-plan run does not report an empty request line.
        saved = self._load_plan() if from_plan else None
        if from_plan and not saved:
            return 2
        if saved and not request:
            request = saved.get("request", "(from saved plan)")

        print()
        print("FreeCoder build   [mode: %s]" % self.mode.upper())
        print("=" * 72)
        print("request : %s" % request)
        print("repo    : %s" % repo)
        if self.mode != "plan":
            print("budget  : %d turns" % self.budget.max_turns)
        print("=" * 72)

        if not is_repo(repo):
            print("REFUSING: not a git repository. Git is the only undo this has.")
            return 2

        # PLAN mode changes nothing, so a dirty tree is not a risk there.
        if self.mode != "plan" and not is_clean(repo):
            print("REFUSING: working tree has uncommitted changes. Commit or stash first.")
            print("(`--mode plan` works on a dirty tree - it writes nothing.)")
            return 2

        baseline = head(repo)
        started = time.time()
        context = {"baseline": baseline, "test_cmd": self.test_cmd}
        if self.mode != "plan":
            print("baseline: %s" % baseline[:8])

        try:
            if from_plan:
                subtasks = saved["subtasks"]
                print("loaded %d subtask(s) from %s" % (len(subtasks), plan_path(repo)))
            else:
                print()
                ex = self._agent(Explorer).run(request, context)
                context["explorer"] = ex.data

                print()
                plan = self._agent(Planner).run(request, context)
                if not plan:
                    print()
                    print("Planning failed: %s" % (plan.error or plan.summary))
                    return 1
                subtasks = plan.data["subtasks"]

            context["subtasks"] = subtasks

            # ---------------------------------------------------- PLAN mode
            if self.mode == "plan":
                self._show_plan(request, subtasks)
                self._save_plan(request, subtasks)
                print()
                print("Nothing was changed. To execute this plan:")
                print("   freerouter build --from-plan --repo %s" % repo)
                print("   freerouter build --from-plan --mode manual --repo %s" % repo)
                print("cost    : %s" % self.budget.report())
                print("=" * 72)
                return 0

            if self.mode == "manual":
                self._show_plan(request, subtasks)
                print()
                if confirm("Proceed with this plan? [y/N] ") != "y":
                    print("Aborted. Nothing was changed.")
                    return 1

            # ------------------------------------------------- code and test
            done, failed, skipped = [], [], []
            for st in subtasks:
                print()
                print("-- subtask %d/%d: %s" % (st["n"], len(subtasks), st["title"]))

                if self.mode == "manual":
                    if st.get("files"):
                        print("   will touch: %s" % ", ".join(st["files"]))
                    print("   %s" % st["detail"][:200])
                    ans = confirm("   Run this subtask? [y/s=skip/q=quit] ")
                    if ans == "s":
                        print("   skipped")
                        skipped.append(st)
                        continue
                    if ans != "y":
                        print("   stopping here. %d subtask(s) already committed." % len(done))
                        break

                # Acceptance loop. Previously any commit counted as success, so
                # "add kelly_fraction import" satisfied a subtask asking for a
                # nine-field constructor - repeatedly, for ten commits.
                before_sub = head(repo)
                coded = self._agent(Coder).run(st, context)
                if not coded:
                    print("   coder failed: %s" % (coded.error or coded.summary)[:160])
                    failed.append(st)
                    continue

                accepted, why = acceptance.check(repo, st, before_sub, head(repo))
                nudges = 0
                while not accepted and nudges < MAX_NUDGES and self.budget.left > 3:
                    nudges += 1
                    print("   incomplete: %s" % why[:140])
                    print("   nudge %d/%d" % (nudges, MAX_NUDGES))
                    again = dict(st)
                    again["detail"] = (
                        "Your previous change was INCOMPLETE. %s\n\n"
                        "Finish the task properly this time. The original "
                        "instruction was:\n\n%s" % (why, st.get("detail", "")))
                    step = head(repo)
                    if not self._agent(Coder).run(again, context):
                        break
                    accepted, why = acceptance.check(repo, st, step, head(repo))
                if accepted:
                    print("   accepted: %s" % why[:120])
                elif nudges:
                    print("   still incomplete after %d nudge(s)" % nudges)

                tested = self._agent(Tester).run(st, context)
                if tested.data.get("test_cmd") and not context.get("test_cmd"):
                    context["test_cmd"] = tested.data["test_cmd"]

                tries = 0
                while (not tested) and tries < MAX_RETRIES and self.budget.left > 3:
                    if tested.data.get("test_at_fault") and not targets_tests(st):
                        print()
                        print("   STOPPING: the diagnosis says the TEST is wrong, not the code.")
                        print("   %s" % tested.data.get("diagnosis", "").strip()[:300])
                        print()
                        print("   Nothing further was changed. Review the test yourself -")
                        print("   rewriting correct source to satisfy a broken test is worse")
                        print("   than leaving the failure in place.")
                        self._finish(baseline, started)
                        return 1
                    tries += 1
                    if self.mode == "manual":
                        print("   tests failed: %s" % tested.summary)
                        if confirm("   Attempt fix %d/%d? [y/N] " % (tries, MAX_RETRIES)) != "y":
                            break
                    else:
                        print("   retry %d/%d" % (tries, MAX_RETRIES))
                    fix = dict(st)
                    fix["detail"] = ("The tests are failing after your change.\n\n"
                                     "FAILURE:\n%s\n\nDIAGNOSIS:\n%s\n\nFix the source."
                                     % (tested.data.get("excerpt", "")[:1200],
                                        tested.data.get("diagnosis", "")[:400]))
                    if not self._agent(Coder).run(fix, context):
                        break
                    tested = self._agent(Tester).run(st, context)

                (done if tested else failed).append(st)

            print()
            ver = self._agent(Verifier).run(request, context)

        except BudgetExceeded as e:
            print()
            print("STOPPED: %s" % e)
            self._finish(baseline, started)
            return 1
        except RouterError as e:
            print()
            print("STOPPED: %s" % e)
            self._finish(baseline, started)
            return 1

        print()
        print("=" * 72)
        print("subtasks: %d done, %d failed, %d skipped"
              % (len(done), len(failed), len(skipped)))
        for st in failed:
            print("   failed : %s" % st["title"])
        for st in skipped:
            print("   skipped: %s" % st["title"])
        print("verify  : %s" % ver.summary)
        if ver.data.get("advisory"):
            print()
            print("advisory review (non-blocking, may be wrong):")
            for line in ver.data["advisory"].strip().splitlines()[:4]:
                if line.strip():
                    print("   %s" % line.strip()[:100])
        self._finish(baseline, started)
        return 0 if (ver.ok and not failed) else 1

    # ------------------------------------------------------------- plan i/o
    def _show_plan(self, request: str, subtasks: list) -> None:
        print()
        print("PLAN  (%d subtask%s)" % (len(subtasks), "" if len(subtasks) == 1 else "s"))
        print("-" * 72)
        for st in subtasks:
            print("%d. %s" % (st["n"], st["title"]))
            if st.get("files"):
                print("     files : %s" % ", ".join(st["files"]))
            if st.get("detail"):
                print("     detail: %s" % st["detail"][:160])
            if st.get("verify"):
                print("     verify: %s" % st["verify"][:120])
        print("-" * 72)

    def _save_plan(self, request: str, subtasks: list) -> None:
        p = plan_path(self.repo)
        p.write_text(json.dumps({"request": request, "subtasks": subtasks,
                                 "created": time.strftime("%Y-%m-%d %H:%M")},
                                indent=1), encoding="utf-8")
        print()
        print("plan saved: %s" % p)

    def _load_plan(self):
        p = plan_path(self.repo)
        if not p.exists():
            print("No saved plan at %s" % p)
            print("Create one with:  freerouter build \"<request>\" --mode plan")
            return None
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except ValueError as e:
            print("Saved plan is unreadable: %s" % e)
            return None
        if not data.get("subtasks"):
            print("Saved plan has no subtasks.")
            return None
        return data

    def _finish(self, baseline: str, started: float) -> None:
        rc, log = git(["log", "--oneline", "%s..HEAD" % baseline], self.repo)
        commits = [l for l in log.splitlines() if l.strip()]
        print()
        print("commits : %d" % len(commits))
        for c in commits[:8]:
            print("   %s" % c)
        print("cost    : %s" % self.budget.report())
        print("elapsed : %.0fs" % (time.time() - started))
        if commits:
            print()
            print("undo everything:  git reset --hard %s" % baseline[:8])
        print("=" * 72)


def main(argv) -> int:
    repo, request, max_turns, test_cmd = ".", [], 25, None
    mode, from_plan = "auto", False
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--repo" and i + 1 < len(argv):
            repo = argv[i + 1]; i += 2
        elif a == "--max-turns" and i + 1 < len(argv):
            max_turns = int(argv[i + 1]); i += 2
        elif a == "--test" and i + 1 < len(argv):
            test_cmd = argv[i + 1]; i += 2
        elif a == "--mode" and i + 1 < len(argv):
            mode = argv[i + 1].lower(); i += 2
        elif a in ("--plan", "-p"):
            mode = "plan"; i += 1
        elif a in ("--manual", "-m"):
            mode = "manual"; i += 1
        elif a in ("--auto", "-a"):
            mode = "auto"; i += 1
        elif a == "--from-plan":
            from_plan = True; i += 1
        else:
            request.append(a); i += 1

    if mode not in MODES:
        print("unknown mode %r - choose one of: %s" % (mode, ", ".join(MODES)))
        return 2
    if not request and not from_plan:
        print('usage: build "<request>" [--repo PATH] [--test CMD] [--max-turns N]')
        print()
        print("modes:")
        print("  --plan     -p   plan only, change nothing, save the plan")
        print("  --manual   -m   approve each subtask before it runs")
        print("  --auto     -a   run unattended (default)")
        print()
        print("  --from-plan     execute a plan saved earlier by --plan")
        return 2

    return Orchestrator(repo, max_turns, test_cmd, mode).build(
        " ".join(request), from_plan=from_plan)
