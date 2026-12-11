"""Work through a list of goals unattended, for minutes or for a whole night.

`build` handles one request end to end, but every run still needed a person to
launch it, watch it, and start the next one. Autopilot removes that: give it a
file of goals and walk away.

What a LONG run needs that a short one does not:

  * hours as the budget unit - nobody can estimate a 20-hour run in turns
  * resume, so a crash or reboot at hour 10 costs one goal, not ten hours
  * a clean stop that is not "kill the window", because killing mid-edit can
    leave a dirty tree with nobody there to fix it
  * the machine staying awake
  * waiting out a daily cap instead of failing on it

What it survives, because all three happened during real runs:

  * the router not being up      -> supervisor starts it
  * a rate-limit spike mid-run   -> the lane waits rather than aborting
  * one goal failing             -> the rest still run

    freerouter auto goals.txt --repo . --hours 20 --resume
    freerouter auto goals.txt --repo . --dry-run

Goals file: one goal per line. Blank lines and # comments ignored.

Nothing here runs on a powered-off computer. "Unattended" means you are away,
the screen is off, or you are logged out - see docs/UNATTENDED.md.
"""
from __future__ import annotations

import json
import time
from pathlib import Path

from . import control, supervisor
from .agents.orchestrator import Orchestrator
from .jobs import head, is_clean, is_repo

JOURNAL = "autopilot.jsonl"
MIN_TURNS_FOR_GOAL = 6          # below this, starting another goal is pointless
DAILY_WAIT_CAP = 3 * 3600       # never sleep more than 3h waiting for a reset


def journal_path(repo: Path) -> Path:
    d = repo / ".freecoder"
    d.mkdir(exist_ok=True)
    return d / JOURNAL


def record(repo: Path, entry: dict) -> None:
    """Append-only. An unattended run is only useful if you can read it after."""
    entry["at"] = time.strftime("%Y-%m-%d %H:%M:%S")
    try:
        with open(journal_path(repo), "a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry) + "\n")
    except OSError:
        pass


def completed_goals(repo: Path) -> set[str]:
    """Goals the journal says already succeeded, for --resume."""
    done = set()
    p = journal_path(repo)
    if not p.exists():
        return done
    try:
        for line in p.read_text(encoding="utf-8").splitlines():
            try:
                e = json.loads(line)
            except ValueError:
                continue
            if e.get("event") == "goal" and e.get("ok"):
                done.add(e.get("goal", "")[:300])
    except OSError:
        pass
    return done


def read_goals(path: Path) -> list[str]:
    if not path.exists():
        return []
    goals = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if line and not line.startswith("#"):
            goals.append(line)
    return goals


def wait_for_quota(repo: Path, quiet_seconds: int = 300) -> bool:
    """Sleep out a daily cap rather than failing on it.

    Per-minute windows are handled inside the router. This is the other case:
    every provider in a lane daily-capped, which will happen on a long run once
    Google AI's 250/day is gone. Returns False if STOP arrives while waiting.
    """
    print("  all lanes are daily-capped - waiting %d min for a reset"
          % (quiet_seconds // 60), flush=True)
    record(repo, {"event": "quota_wait", "seconds": quiet_seconds})
    waited = 0
    while waited < quiet_seconds:
        if control.stop_requested(repo):
            return False
        time.sleep(min(30, quiet_seconds - waited))
        waited += 30
    return True


def run(repo, goals: list[str], max_turns: int = 60, per_goal: int = 18,
        test_cmd: str | None = None, dry_run: bool = False,
        hours: float | None = None, resume: bool = False,
        keep_awake: bool = True) -> int:
    repo = Path(repo).resolve()
    deadline = time.time() + hours * 3600 if hours else None

    print()
    print("FreeCoder autopilot")
    print("=" * 72)
    print("repo    : %s" % repo)
    print("goals   : %d" % len(goals))
    print("budget  : %d turns total, %d per goal%s"
          % (max_turns, per_goal, (", %.2gh wall clock" % hours) if hours else ""))
    print("journal : %s" % journal_path(repo))
    print("stop    : create %s" % (repo / ".freecoder" / "STOP"))
    print("=" * 72)

    if not is_repo(repo):
        print("REFUSING: not a git repository. Git is the only undo this has.")
        return 2
    if not is_clean(repo):
        print("REFUSING: working tree has uncommitted changes. Commit or stash first.")
        return 2

    if resume:
        already = completed_goals(repo)
        before_n = len(goals)
        goals = [g for g in goals if g[:300] not in already]
        if before_n != len(goals):
            print("resuming: skipping %d goal(s) already completed"
                  % (before_n - len(goals)))

    if not goals:
        print("No goals left to run.")
        return 0 if resume else 2

    if dry_run:
        for i, g in enumerate(goals, 1):
            print("  %d. %s" % (i, g[:100]))
        print()
        print("Dry run - nothing was executed.")
        return 0

    # A stale STOP from a previous run would end this one immediately.
    control.clear_controls(repo)

    if not supervisor.ensure():
        print("Could not reach or start the router. Stopping.")
        return 1

    baseline = head(repo)
    record(repo, {"event": "start", "goals": len(goals), "baseline": baseline,
                  "hours": hours, "resume": resume})

    spent, results, quota_waits = 0, [], 0
    started = time.time()
    stopped_by = None

    # KeepAwake is a context manager so the request is released even if the run
    # raises - leaving it set would keep the machine awake indefinitely.
    with control.KeepAwake(keep_awake) as awake:
        if keep_awake:
            print("keep-awake: %s (display still sleeps)"
                  % ("on" if awake.active else "unavailable"))
        print()

        for i, goal in enumerate(goals, 1):
            if control.stop_requested(repo):
                stopped_by = "stop file"
                break
            if not control.wait_while_paused(repo):
                stopped_by = "stop file (while paused)"
                break

            left = max_turns - spent
            if left < MIN_TURNS_FOR_GOAL:
                stopped_by = "turn budget (%d left)" % left
                break
            if deadline and time.time() >= deadline:
                stopped_by = "time budget"
                break

            remaining = ("%.1fh" % ((deadline - time.time()) / 3600)) if deadline else "-"
            control.write_status(repo, state="running", goal_n=i, goals=len(goals),
                                 goal=goal[:200], turns_used=spent,
                                 turns_left=left, time_left=remaining,
                                 started=time.strftime("%H:%M", time.localtime(started)))

            print()
            print("#" * 72)
            print("GOAL %d/%d  (%d turns left, %s wall clock)" % (i, len(goals), left, remaining))
            print("  %s" % goal[:160])
            print("#" * 72)

            before = head(repo)
            orch = Orchestrator(repo, max_turns=min(per_goal, left),
                                test_cmd=test_cmd, mode="auto")
            try:
                rc = orch.build(goal)
            except Exception as e:
                # One goal blowing up must not end the run - that is the whole
                # point of walking away from it.
                print("  goal raised %s: %s" % (type(e).__name__, str(e)[:160]))
                rc = 1

            used = orch.budget.used
            spent += used
            after = head(repo)
            ok = (rc == 0)
            results.append((goal, ok, used, before != after))

            record(repo, {"event": "goal", "n": i, "goal": goal[:300], "ok": ok,
                          "turns": used, "committed": before != after,
                          "from": before[:8], "to": after[:8]})

            if not ok and before == after:
                # Nothing changed and it failed. Either the router died or every
                # lane is capped - both are worth handling rather than grinding
                # through the rest of the list failing identically.
                if not supervisor.is_up():
                    print()
                    print("Router is down and a goal changed nothing. Stopping.")
                    record(repo, {"event": "router_down_stop"})
                    stopped_by = "router down"
                    break
                if used == 0 and quota_waits * 300 < DAILY_WAIT_CAP:
                    quota_waits += 1
                    control.write_status(repo, state="waiting_for_quota",
                                         goal_n=i, turns_used=spent)
                    if not wait_for_quota(repo):
                        stopped_by = "stop file (while waiting for quota)"
                        break

    # ---------------------------------------------------------------- report
    elapsed_min = (time.time() - started) / 60
    done = sum(1 for _g, ok, _t, _c in results if ok)

    print()
    print("=" * 72)
    print("AUTOPILOT COMPLETE" + (" (stopped: %s)" % stopped_by if stopped_by else ""))
    for n, (goal, ok, used, committed) in enumerate(results, 1):
        print("  %d. %-6s %2d turns  %s  %s"
              % (n, "OK" if ok else "FAILED", used,
                 "committed" if committed else "no change", goal[:70]))
    print("-" * 72)
    print("  %d/%d goals succeeded, %d turns, %.0f min"
          % (done, len(results), spent, elapsed_min))
    print("  baseline %s   undo everything: git reset --hard %s"
          % (baseline[:8], baseline[:8]))
    print("=" * 72)

    control.write_status(repo, state="finished", succeeded=done,
                         attempted=len(results), turns=spent,
                         minutes=round(elapsed_min), stopped_by=stopped_by)
    record(repo, {"event": "finish", "succeeded": done, "attempted": len(results),
                  "turns": spent, "minutes": round(elapsed_min),
                  "stopped_by": stopped_by})
    control.notify("FreeCoder autopilot",
                   "%d/%d goals succeeded in %.0f min" % (done, len(results), elapsed_min))
    return 0 if results and done == len(results) else 1


def main(argv) -> int:
    goals_file, repo, max_turns, per_goal = None, ".", 60, 18
    test_cmd, dry, hours, resume, awake = None, False, None, False, True
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--repo" and i + 1 < len(argv):
            repo = argv[i + 1]; i += 2
        elif a == "--max-turns" and i + 1 < len(argv):
            max_turns = int(argv[i + 1]); i += 2
        elif a == "--per-goal" and i + 1 < len(argv):
            per_goal = int(argv[i + 1]); i += 2
        elif a == "--hours" and i + 1 < len(argv):
            hours = float(argv[i + 1]); i += 2
        elif a == "--test" and i + 1 < len(argv):
            test_cmd = argv[i + 1]; i += 2
        elif a == "--dry-run":
            dry = True; i += 1
        elif a == "--resume":
            resume = True; i += 1
        elif a == "--no-keep-awake":
            awake = False; i += 1
        elif goals_file is None:
            goals_file = a; i += 1
        else:
            print("unknown argument %r" % a); return 2

    if not goals_file:
        print("usage: auto <goals-file> [--repo PATH] [--hours N] [--max-turns N]")
        print("            [--per-goal N] [--test CMD] [--resume] [--dry-run]")
        print("            [--no-keep-awake]")
        return 2
    goals = read_goals(Path(goals_file))
    if not goals:
        print("no goals found in %s" % goals_file)
        return 2
    return run(repo, goals, max_turns, per_goal, test_cmd, dry, hours, resume, awake)
