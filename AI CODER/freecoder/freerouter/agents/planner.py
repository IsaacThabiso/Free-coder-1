"""Turn a request into an ordered list of subtasks.

Hard cap of 6 subtasks, for two reasons. Aider costs ~60s to start and runs once
per subtask, so a 10-step plan spends ten minutes just launching. And a free
model asked for "a detailed plan" will happily produce twenty vague steps, which
is worse than four concrete ones.

When a request genuinely needs more, the honest answer is to say so rather than
produce a plan that will not survive contact with the repo.
"""
from __future__ import annotations

from .base import Agent, Result

MAX_SUBTASKS = 4

SYSTEM = """You are a planning agent for a software project.
Break the user's request into the SMALLEST number of concrete subtasks that
completes it - never more than %d.

Reply with ONLY a JSON array. Each element:
{
  "title":  short imperative description,
  "files":  array of file paths this will create or modify,
  "detail": one or two sentences of precise instruction for the coding agent,
  "verify": how to check it worked (a test command, or what to assert)
}

Rules:
- Prefer 2-3 subtasks. MERGE aggressively: each subtask costs about two
  minutes of tool startup, so splitting work is expensive here.
- Each subtask must be independently completable and verifiable.
- Name real files from the repository brief where possible.
- If the request is too large for %d subtasks, return a single element with
  "title": "TOO_LARGE" and "detail" explaining how to narrow it.
- No prose outside the JSON.""" % (MAX_SUBTASKS, MAX_SUBTASKS)


class Planner(Agent):
    name = "planner"
    lane = "pro"
    max_tokens = 2048

    def run(self, task: str, context: dict) -> Result:
        brief = (context.get("explorer") or {}).get("text", "(no repository brief)")
        prompt = ("REQUEST:\n%s\n\nREPOSITORY:\n%s\n\n"
                  "Produce the subtask JSON array now." % (task, brief))
        try:
            plan = self.ask_json(prompt, SYSTEM)
        except ValueError as e:
            return Result(ok=False, summary="planner returned unparseable JSON",
                          error=str(e), turns=1)

        if isinstance(plan, dict):
            plan = plan.get("subtasks") or plan.get("tasks") or [plan]
        if not isinstance(plan, list) or not plan:
            return Result(ok=False, summary="planner returned no subtasks", turns=1)

        if str(plan[0].get("title", "")).upper() == "TOO_LARGE":
            return Result(ok=False, summary="request too large to plan",
                          error=plan[0].get("detail", "narrow the request"), turns=1)

        clean = []
        for i, st in enumerate(plan[:MAX_SUBTASKS], 1):
            if not isinstance(st, dict) or not st.get("title"):
                continue
            clean.append({
                "n": i,
                "title": str(st["title"])[:120],
                "files": [str(f) for f in (st.get("files") or [])][:6],
                "detail": str(st.get("detail") or st["title"])[:600],
                "verify": str(st.get("verify") or "")[:200],
            })
        if not clean:
            return Result(ok=False, summary="planner produced no usable subtasks", turns=1)

        for st in clean:
            self.say("%d. %s%s" % (st["n"], st["title"],
                                   ("  -> " + ", ".join(st["files"])) if st["files"] else ""))
        return Result(ok=True, summary="%d subtasks" % len(clean),
                      data={"subtasks": clean}, turns=1)
