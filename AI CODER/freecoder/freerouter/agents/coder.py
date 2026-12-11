"""Coding agent - a wrapper around Aider.

Aider is not reimplemented here on purpose. It already does multi-file editing,
diff application, repo-mapping and a git commit per edit, and it has been
verified working through this router twice. Rebuilding that with weaker models
driving it would trade proven edit quality for control we do not need.

Two Windows details are load-bearing, both established the hard way:

  * the prompt goes in a FILE (`--message-file`). Passed inline, PowerShell
    splits the command at quote boundaries and cmd receives garbage.
  * the console window must be Minimized, not Hidden. Hidden gives Aider no
    allocated console and it reports "Can't initialize prompt toolkit".
"""
from __future__ import annotations

import os
import subprocess
import time
from pathlib import Path

from .base import Agent, Result
from ..jobs import git, head

AIDER = os.path.join(os.environ.get("USERPROFILE", ""), ".local", "bin", "aider.exe")


# Aider prints these on every run and they mean nothing. Reporting one as "the
# error" hides the actual cause - the SSL line in particular is just Aider
# failing to fetch litellm's pricing table, which has no effect on the edit.
NOISE = ("certificate verify failed", "unable to get local issuer",
         "HTTPSConnectionPool", "model_prices_and_context_window",
         "Unknown context window", "prompt toolkit", "Did you mean",
         "aider.chat/docs", "Aider v", "Repo-map:", "Git repo:", "Model:")


def _first_meaningful_line(output: str) -> str:
    """The first line that actually explains something, skipping known noise."""
    for line in output.splitlines():
        s = line.strip()
        if not s or len(s) > 220:
            continue
        if any(n.lower() in s.lower() for n in NOISE):
            continue
        if any(w in s.lower() for w in ("no changes", "error", "failed", "cannot",
                                        "unable", "not found", "refus")):
            return s
    return ""


def scratch_dir() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / "freecoder" / "agent"
    d.mkdir(parents=True, exist_ok=True)
    return d


class Coder(Agent):
    name = "coder"
    lane = "code"

    def run(self, task, context: dict) -> Result:
        repo = Path(self.repo)
        subtask = task if isinstance(task, dict) else {"title": str(task), "detail": str(task)}
        before = head(repo)

        prompt = subtask.get("detail") or subtask.get("title", "")
        if subtask.get("files"):
            prompt += "\n\nExpected files: " + ", ".join(subtask["files"])

        # The contract is the fix for spec drift. Without it the coder sees only
        # this subtask's wording and re-decides every shape from scratch, which
        # is how a nine-field dataclass ended up with a four-argument
        # constructor. Generated from the AST, so it is never stale.
        try:
            shapes = build_contract(repo, focus=subtask.get("files"))
        except Exception:
            shapes = ""          # never let contract extraction break an edit
        if shapes:
            prompt += "\n\n" + shapes

        prompt += ("\n\nMake only the change described. Do not refactor unrelated code "
                   "and do not modify tests unless the task says to.")

        d = scratch_dir()
        pfile, log = d / "prompt.txt", d / "aider.log"
        pfile.write_text(prompt, encoding="utf-8")
        bat = d / "run_aider.cmd"
        bat.write_text(
            "@echo off\r\n"
            "set OPENAI_API_BASE=http://127.0.0.1:4000/v1\r\n"
            "set OPENAI_API_KEY=freerouter-local\r\n"
            "set AIDER_CHECK_UPDATE=0\r\n"
            'cd /d "%s"\r\n' % repo +
            '"%s" --model openai/%s --map-tokens 1024 --no-stream --yes '
            '--no-check-update --no-show-model-warnings --message-file "%s" > "%s" 2>&1\r\n'
            % (AIDER, self.lane, pfile, log) +
            "exit\r\n", encoding="ascii")

        self.say("aider: %s" % subtask.get("title", "")[:60])
        t0 = time.time()
        # Minimized, not Hidden - Aider needs a real console allocated.
        try:
            subprocess.run(["cmd.exe", "/c", "start", "/min", "/wait", "cmd", "/c", str(bat)],
                           cwd=str(repo), capture_output=True,
                           stdin=subprocess.DEVNULL, timeout=600)
        except subprocess.TimeoutExpired:
            return Result(ok=False, summary="aider timed out after 600s", turns=1)

        after = head(repo)
        out = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
        self.budget.spend(self.name)

        if after == before:
            # "Nothing to do" is not a failure. Re-running a partially completed
            # plan reaches subtasks whose work already exists, and reporting that
            # as an error makes a correct run look broken.
            satisfied = any(
                p in out.lower() for p in
                ("no changes are needed", "no changes needed", "already exists",
                 "already implemented", "already present", "no changes were made"))
            hint = _first_meaningful_line(out)
            if satisfied:
                self.say("already satisfied - nothing to change")
                return Result(ok=True, turns=1,
                              summary="already satisfied, no commit needed",
                              data={"noop": True})
            return Result(ok=False, turns=1,
                          summary="aider made no commit (%.0fs)" % (time.time() - t0),
                          error=hint or out.strip()[-300:])

        rc, names = git(["diff", "--name-only", before, after], repo)
        touched = [n for n in names.splitlines() if n.strip()]
        self.say("committed %s  (%s)" % (after[:8], ", ".join(touched[:4]) or "?"))
        return Result(ok=True, turns=1,
                      summary="committed %s touching %d file(s)" % (after[:8], len(touched)),
                      data={"commit": after, "files": touched,
                            "seconds": round(time.time() - t0, 1)})
