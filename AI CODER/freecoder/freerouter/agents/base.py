"""Shared contract for every agent in the harness.

The one rule that matters: an agent gets its own context and returns a SUMMARY,
never raw file contents. Groq's ceiling is 6,000 tokens per minute, so a pipeline
that replays file bodies between hops exhausts the whole budget in two steps.

Every call goes through the running router, so the ledger, priority queue and
lane fallback all apply without any agent knowing they exist.
"""
from __future__ import annotations

import json
import time
import urllib.error
import urllib.request
from dataclasses import dataclass, field

ROUTER = "http://127.0.0.1:4000/v1/chat/completions"


@dataclass
class Result:
    """What every agent hands back to the orchestrator."""
    ok: bool
    summary: str                                    # one short paragraph, for the log
    data: dict = field(default_factory=dict)        # structured payload for the next agent
    turns: int = 0
    error: str = ""

    def __bool__(self) -> bool:
        return self.ok


class Budget:
    """Turn accounting for a whole pipeline run.

    A run that quietly spends 200 turns is worse than one that stops at 25 and
    says why, so this raises rather than warns.
    """

    def __init__(self, max_turns: int = 25):
        self.max_turns = max_turns
        self.used = 0
        self.by_agent: dict[str, int] = {}

    def spend(self, agent: str, n: int = 1) -> None:
        self.used += n
        self.by_agent[agent] = self.by_agent.get(agent, 0) + n
        if self.used > self.max_turns:
            raise BudgetExceeded(
                "turn budget exhausted: %d/%d used (%s)"
                % (self.used, self.max_turns,
                   ", ".join("%s=%d" % kv for kv in sorted(self.by_agent.items()))))

    @property
    def left(self) -> int:
        return max(0, self.max_turns - self.used)

    def report(self) -> str:
        parts = ", ".join("%s %d" % kv for kv in sorted(self.by_agent.items()))
        return "%d/%d turns (%s)" % (self.used, self.max_turns, parts or "none")


class BudgetExceeded(RuntimeError):
    pass


class RouterError(RuntimeError):
    pass


class Agent:
    """Base agent. Subclasses implement `run`."""

    name = "agent"
    lane = "fast"
    max_tokens = 2048

    def __init__(self, budget: Budget, repo=None, verbose: bool = True):
        self.budget = budget
        self.repo = repo
        self.verbose = verbose

    # ------------------------------------------------------------------ output
    def say(self, msg: str) -> None:
        if self.verbose:
            print("  [%-9s] %s" % (self.name, msg), flush=True)

    # -------------------------------------------------------------------- llm
    def ask(self, prompt: str, system: str = "", lane: str | None = None,
            max_tokens: int | None = None, timeout: int = 240) -> str:
        """One LLM call through the router. Counts against the budget."""
        self.budget.spend(self.name)
        messages = []
        if system:
            messages.append({"role": "system", "content": system})
        messages.append({"role": "user", "content": prompt})

        body = json.dumps({
            "model": lane or self.lane,
            "messages": messages,
            "max_tokens": max_tokens or self.max_tokens,
            "temperature": 0,
        }).encode()
        req = urllib.request.Request(ROUTER, data=body, headers={
            "Content-Type": "application/json",
            "X-FreeCoder-Priority": "interactive",
        })
        t0 = time.time()
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read())
        except urllib.error.HTTPError as e:
            raise RouterError("router %d: %s"
                              % (e.code, e.read().decode("utf-8", "replace")[:200]))
        except Exception as e:
            # One retry after bringing the router up. A pipeline that dies
            # because a background process was not running is not autonomous.
            from .. import supervisor
            if supervisor.ensure(quiet=True):
                try:
                    with urllib.request.urlopen(req, timeout=timeout) as r:
                        data = json.loads(r.read())
                    meta = data.get("_freerouter", {})
                    self.say("%s/%s (after router start)"
                             % (meta.get("provider"), meta.get("model")))
                    return data["choices"][0]["message"]["content"]
                except Exception:
                    pass
            raise RouterError("router unreachable (%s) and could not be started"
                              % type(e).__name__)
        meta = data.get("_freerouter", {})
        self.say("%s/%s %.1fs" % (meta.get("provider"), meta.get("model"),
                                  time.time() - t0))
        return data["choices"][0]["message"]["content"]

    def ask_json(self, prompt: str, system: str = "", **kw):
        """Ask for JSON and parse it, tolerating the usual model wrapping.

        Free models fence JSON in markdown, prefix it with prose, or both. Being
        strict here would fail runs for cosmetic reasons.
        """
        raw = self.ask(prompt, system, **kw)
        return parse_json(raw)

    def run(self, task, context: dict) -> Result:  # pragma: no cover - interface
        raise NotImplementedError


def parse_json(raw: str):
    """Best-effort JSON extraction from a model reply."""
    text = raw.strip()
    if "```" in text:
        # Take the largest fenced block; models often explain before and after.
        blocks, cur, inside = [], [], False
        for line in text.splitlines():
            if line.lstrip().startswith("```"):
                if inside:
                    blocks.append("\n".join(cur)); cur = []
                inside = not inside
                continue
            if inside:
                cur.append(line)
        if cur:
            blocks.append("\n".join(cur))
        if blocks:
            text = max(blocks, key=len)

    text = text.strip()
    try:
        return json.loads(text)
    except ValueError:
        pass
    # Fall back to the outermost bracketed span.
    for opener, closer in (("[", "]"), ("{", "}")):
        i, j = text.find(opener), text.rfind(closer)
        if i != -1 and j > i:
            try:
                return json.loads(text[i:j + 1])
            except ValueError:
                continue
    raise ValueError("no JSON found in reply: %s" % raw[:200])
