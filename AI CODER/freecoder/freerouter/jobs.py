"""Background automation: run tests, fix failures, commit or revert.

This is the "heavy automation" half of the brief. It runs the loop the plan
describes - test -> read failure -> patch -> re-test -> commit - without an agent
front-end, because Aider costs ~125s just to start on this machine and an
automated loop pays that on every invocation. Talking to the router directly
makes each attempt a ~1s round-trip instead.

Safety model, since this machine cannot host a container:

  * refuses to run outside a git repo
  * refuses to start with a dirty working tree (your work is never at risk)
  * every attempt is committed or reverted - never left half-applied
  * never pushes, never touches remotes, never runs outside the repo
  * requests go out at BACKGROUND priority, so anything interactive preempts them

Usage:
    python -m freerouter.cli job --repo . --test "pytest -q"
    python -m freerouter.cli job --repo . --test "python -m pytest -q" --file calc.py
"""
from __future__ import annotations

import json
import re
import shlex
import subprocess
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

ROUTER = "http://127.0.0.1:4000/v1/chat/completions"
FENCE = re.compile(r"```(?:[a-zA-Z0-9_+-]*)\n(.*?)```", re.DOTALL)


# ----------------------------------------------------------------- shell/git
def split_cmd(cmd):
    r"""Split a command string into argv, Windows-style.

    posix=False keeps backslashes intact (C:\Program Files\... survives), but
    leaves the surrounding quotes attached to each token, so strip them after.
    """
    if not isinstance(cmd, str):
        return list(cmd)
    return [t[1:-1] if len(t) > 1 and t[0] == t[-1] == '"' else t
            for t in shlex.split(cmd, posix=False)]


def sh(cmd, cwd, timeout=120):
    """Run a command, capture everything. Returns (rc, combined_output).

    Two choices here are load-bearing, both found by bisecting an actual hang:

    * `stdin=DEVNULL` - a test runner that inherits this process's stdin can
      block forever waiting on a handle that never delivers. pytest did exactly
      that, looking indistinguishable from a slow suite.
    * never `shell=True` - routing through cmd.exe reintroduced the same hang
      even with stdin closed, so command strings are split into argv instead.
    """
    try:
        p = subprocess.run(split_cmd(cmd), cwd=str(cwd), shell=False,
                           stdin=subprocess.DEVNULL,
                           capture_output=True, text=True, timeout=timeout)
    except subprocess.TimeoutExpired:
        return 124, "TIMEOUT after %ss" % timeout
    except FileNotFoundError:
        return 127, "command not found: %s" % (split_cmd(cmd)[:1] or cmd)
    except Exception as e:
        return 127, "%s: %s" % (type(e).__name__, e)
    return p.returncode, (p.stdout or "") + (p.stderr or "")


def git(args, cwd):
    return sh(["git"] + args, cwd)


def is_repo(repo: Path) -> bool:
    rc, _ = git(["rev-parse", "--git-dir"], repo)
    return rc == 0


def is_clean(repo: Path) -> bool:
    """True when no TRACKED file has uncommitted modifications.

    Deliberately ignores untracked files. Running a test suite drops
    __pycache__/, .pytest_cache/ and friends into the tree, so a strict
    `status --porcelain` check would refuse to run a second time. Untracked
    files are also never touched by the revert path, so they are not at risk.
    """
    rc1, _ = git(["diff", "--quiet"], repo)              # unstaged changes
    rc2, _ = git(["diff", "--cached", "--quiet"], repo)  # staged changes
    return rc1 == 0 and rc2 == 0


def head(repo: Path) -> str:
    rc, out = git(["rev-parse", "HEAD"], repo)
    return out.strip() if rc == 0 else ""


# -------------------------------------------------------------------- router
def ask(lane: str, prompt: str, timeout=180) -> str:
    body = json.dumps({
        "model": lane,
        "messages": [{"role": "user", "content": prompt}],
        "max_tokens": 3000,
        "temperature": 0,
    }).encode()
    req = urllib.request.Request(ROUTER, data=body, headers={
        "Content-Type": "application/json",
        # Yield to anything the user is doing interactively.
        "X-FreeCoder-Priority": "background",
    })
    try:
        with urllib.request.urlopen(req, timeout=timeout) as r:
            d = json.loads(r.read())
    except urllib.error.HTTPError as e:
        raise RuntimeError("router %d: %s" % (e.code, e.read().decode("utf-8", "replace")[:200]))
    except Exception as e:
        raise RuntimeError("router unreachable (%s) - start it with router.cmd" % type(e).__name__)
    return d["choices"][0]["message"]["content"]


def extract_code(text: str) -> str | None:
    """Pull the file body out of a fenced block.

    Whole-file replacement rather than diff application: weaker free models
    produce malformed unified diffs far more often than they mangle a whole
    file, and a bad write here is one `git checkout` away from undone.
    """
    blocks = FENCE.findall(text)
    if not blocks:
        return None
    return max(blocks, key=len).strip("\n") + "\n"


# ------------------------------------------------------------------ the loop
def looks_like_test(p: Path) -> bool:
    n = p.name.lower()
    return (n.startswith("test_") or n.endswith("_test.py") or n.endswith(".test.js")
            or n.endswith(".spec.js") or n.endswith(".spec.ts")
            or "test" in {part.lower() for part in p.parts[:-1]})


def guess_files(output: str, repo: Path) -> list[Path]:
    """Find repo files named in a traceback, best edit candidate first.

    Source files are ranked ahead of test files. A failing test usually means the
    source is wrong, and letting the model "fix" the failure by rewriting the
    assertion would make the loop worse than useless - it would report success
    while silently deleting the check.
    """
    found = []
    for m in re.finditer(r'([A-Za-z0-9_./\\-]+\.(?:py|js|ts|go|rs|java|rb|c|cpp|h))', output):
        cand = m.group(1).replace("\\", "/").lstrip("./")
        p = (repo / cand)
        if p.is_file():
            p = p.resolve()
            if p not in found:
                found.append(p)
    # Traceback frames run outermost-first, so later mentions are closer to the
    # fault; within that, source beats tests.
    found.reverse()
    ranked = sorted(found, key=looks_like_test)

    # If everything we found is a test file, the real suspect is whatever that
    # test imports. `pytest -q` often names only the test file, because that is
    # where the assertion lives - but the bug is nearly always in the module
    # under test.
    if ranked and all(looks_like_test(p) for p in ranked):
        for t in list(ranked):
            try:
                src = t.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            for m in re.finditer(r'^\s*(?:from|import)\s+([A-Za-z_][A-Za-z0-9_]*)', src, re.M):
                cand = (repo / (m.group(1) + ".py"))
                if cand.is_file():
                    cand = cand.resolve()
                    if cand not in ranked:
                        ranked.insert(0, cand)      # source first
    return ranked


def fix_tests(repo: Path, test_cmd: str, target: Path | None = None,
              lane: str = "code", max_attempts: int = 3, timeout: int = 120) -> int:
    repo = repo.resolve()
    print("repo      : %s" % repo)
    print("test cmd  : %s" % test_cmd)
    print("lane      : %s (background priority)" % lane)
    print("timeout   : %ss per test run" % timeout)
    print("-" * 72)

    if not is_repo(repo):
        print("REFUSING: %s is not a git repository." % repo)
        print("This loop rewrites files; git is the only thing that can undo it.")
        return 2
    if not is_clean(repo):
        rc, dirty = git(["diff", "--name-only", "HEAD"], repo)
        names = [n for n in dirty.splitlines() if n.strip()]
        print("REFUSING: working tree has uncommitted changes:")
        for n in names[:10]:
            print("    %s" % n)
        if len(names) > 10:
            print("    ... and %d more" % (len(names) - 10))
        # Tracked build artifacts dirty themselves on every run, which would
        # otherwise make this refusal permanent and inexplicable.
        junk = [n for n in names if "__pycache__" in n or n.endswith((".pyc", ".pyo"))
                or ".pytest_cache" in n or "node_modules" in n]
        if junk:
            print()
            print("Those are build artifacts that got committed. Untrack them:")
            print("    git rm -r --cached __pycache__ .pytest_cache")
            print("    echo __pycache__/ >> .gitignore && git commit -am 'ignore artifacts'")
        else:
            print()
            print("Commit or stash first - I will not risk work that isn't saved.")
        return 2

    start = head(repo)
    rc, out = sh(test_cmd, repo, timeout)
    if rc == 124:
        print("Test command timed out after %ss - it never returned." % timeout)
        print("Check the command runs standalone. On Windows prefer a full")
        print("interpreter path over the `py -3.x` launcher, which can hang")
        print("when it has no console attached.")
        return 2
    if rc == 0:
        print("Tests already pass. Nothing to do.")
        return 0
    print("Tests failing (rc=%d). Starting fix loop.\n" % rc)

    for attempt in range(1, max_attempts + 1):
        cands = [target] if target else guess_files(out, repo)
        if not cands:
            print("Could not identify a file to edit from the output.")
            print("Re-run with --file <path> to point at it.")
            break
        path = cands[0]
        rel = path.relative_to(repo)
        current = path.read_text(encoding="utf-8", errors="replace")

        print("attempt %d/%d - editing %s" % (attempt, max_attempts, rel))
        prompt = (
            "A test run is failing. Fix the source file.\n\n"
            "TEST COMMAND:\n%s\n\nFAILING OUTPUT:\n%s\n\n"
            "FILE %s:\n```\n%s```\n\n"
            "Return the COMPLETE corrected contents of %s in ONE fenced code block. "
            "No explanation, no diff, just the whole file."
            % (test_cmd, out[-3000:], rel, current, rel)
        )
        try:
            reply = ask(lane, prompt)
        except RuntimeError as e:
            print("  %s" % e)
            return 1

        new = extract_code(reply)
        if not new or new.strip() == current.strip():
            print("  model returned no usable change; stopping.")
            break

        path.write_text(new, encoding="utf-8")
        rc, out = sh(test_cmd, repo, timeout)
        if rc == 124:
            print("  test run timed out after %ss - reverting." % timeout)
            break
        if rc == 0:
            git(["add", "-A"], repo)
            git(["commit", "-m", "fix: repair failing tests (freecoder attempt %d)" % attempt], repo)
            print("  tests PASS - committed %s\n" % head(repo)[:8])
            print("-" * 72)
            print("Done in %d attempt(s)." % attempt)
            return 0
        print("  still failing (rc=%d)\n" % rc)

    # Nothing worked - restore the tracked files we modified.
    #
    # `git checkout -- .` only, deliberately NOT `git clean -fd`: clean would
    # delete untracked files, which on a failed run could destroy source the
    # user had written but not yet added. Reverting our own edits is the job;
    # deleting their files is not.
    git(["checkout", "--", "."], repo)
    print("-" * 72)
    print("Gave up after %d attempt(s). Tracked files reverted to %s." % (max_attempts, start[:8]))
    print("No commits made. Untracked files left alone.")
    return 1


def main(argv) -> int:
    # A fix attempt takes tens of seconds. Block-buffered stdout would show the
    # user nothing at all until the job ended, which is indistinguishable from
    # a hang.
    try:
        sys.stdout.reconfigure(line_buffering=True)
    except Exception:
        pass
    repo, test_cmd, target, lane, attempts, timeout = Path("."), None, None, "code", 3, 120
    i = 0
    while i < len(argv):
        a = argv[i]
        if a == "--repo" and i + 1 < len(argv):
            repo = Path(argv[i + 1]); i += 2
        elif a == "--test" and i + 1 < len(argv):
            test_cmd = argv[i + 1]; i += 2
        elif a == "--file" and i + 1 < len(argv):
            target = Path(argv[i + 1]); i += 2
        elif a == "--lane" and i + 1 < len(argv):
            lane = argv[i + 1]; i += 2
        elif a in ("--max-attempts", "-n") and i + 1 < len(argv):
            attempts = int(argv[i + 1]); i += 2
        elif a == "--timeout" and i + 1 < len(argv):
            timeout = int(argv[i + 1]); i += 2
        else:
            print("unknown argument %r" % a); return 2
    if not test_cmd:
        print(__doc__.strip().split("Usage:")[-1].strip())
        return 2
    if target and not target.is_absolute():
        target = (repo / target).resolve()
    return fix_tests(repo, test_cmd, target, lane, attempts, timeout)


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
