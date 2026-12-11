"""FreeCoder CLI.

    status         quota headroom + lane readiness
    probe          validate model ids against live catalogs
    serve          start the router
    ask            one-shot question through any lane
    chat           unlimited conversation with persistent memory
    work           work agent - non-coding tasks on their own lane
    image          image generation (keyless, unmetered)
    memory         inspect stored memory
    experimental   watch provider catalogs for newly added models
    job            background test-and-fix loop
    build          full agent pipeline: plan -> code -> test -> verify
    auto           work through a file of goals unattended
    stop/pause/resume/watch   control a long unattended run
    research       fetch a URL, or search if a key is set
    ideas          propose work to a file - never executes it

`status` is the "900 messages / 5 hours" feature inverted: it reports capacity
you still have rather than a cap you are being held to.
"""
from __future__ import annotations

import json
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

from . import config as cfgmod
from .lanes import LaneResolver
from .ledger import Ledger

# Windows consoles default to cp1252, which mangles anything a model emits
# outside Latin-1 - em-dashes, smart quotes, and any non-ASCII in generated
# code. Force UTF-8 on our own streams.
for _stream in (sys.stdout, sys.stderr):
    try:
        _stream.reconfigure(encoding="utf-8", errors="replace")
    except (AttributeError, ValueError):
        pass

ROUTER = "http://127.0.0.1:4000"
BAR_W = 22


def _bar(left, cap):
    if not cap:
        return "unmetered"
    used = max(0, cap - (left or 0))
    fill = int(BAR_W * used / cap) if cap else 0
    return "[%s%s] %s/%s" % ("#" * fill, "." * (BAR_W - fill), f"{used:,}", f"{cap:,}")


def _post(lane, messages, priority="interactive", timeout=300):
    # Start the router rather than telling the user to. Nothing about that
    # step needed a human, and a dead router used to fail every command.
    from . import supervisor
    supervisor.ensure(quiet=True)
    body = json.dumps({"model": lane, "messages": messages}).encode()
    req = urllib.request.Request(ROUTER + "/v1/chat/completions", data=body,
                                 headers={"Content-Type": "application/json",
                                          "X-FreeCoder-Priority": priority})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return json.loads(r.read())


def _router_error(e) -> str:
    if isinstance(e, urllib.error.HTTPError):
        return "router %d: %s" % (e.code, e.read().decode("utf-8", "replace")[:300])
    return ("cannot reach router on :4000 (%s) - start it with router.cmd"
            % type(e).__name__)


# --------------------------------------------------------------------- status
def cmd_status(argv):
    cfgmod.load_env()
    cfg = cfgmod.load()
    limits = cfgmod.limits(cfg)
    ledger = Ledger(limits=limits)
    lanes = LaneResolver(cfg, ledger)
    have = cfgmod.available_providers(cfg)
    tier = cfg.get("tier", {})

    print()
    print("FreeCoder status   [tier: %s]" % tier.get("name", "free"))
    print("=" * 74)
    print("Turns served, last 5 hours : %d" % ledger.total_turns(5 * 3600))
    print("Target from the plan       : ~900")
    print("Concurrency                : %d (%d reserved for interactive)"
          % (tier.get("concurrency", 2), tier.get("reserve_slots", 0)))
    print("Ledger                     : %s" % ledger.path)
    print("=" * 74)

    for prov in sorted(limits):
        lim = limits[prov]
        hr = ledger.headroom(prov)
        mark = "  " if prov in have else "--"
        state = "READY" if (hr["ok"] and prov in have) else (
            "no key" if prov not in have else "blocked:" + ",".join(hr["blocked_by"]))
        print("%s %-11s %s" % (mark, prov, state))
        for w in ("rpm", "rpd", "tpm", "tpd"):
            if lim.get(w):
                print("       %-4s %s" % (w, _bar(hr[w], lim[w])))
    print("=" * 74)
    caps = tier.get("max_tokens", {})
    for lane in lanes.lane_names():
        print("[%s]  max output %s tokens" % (lane, caps.get(lane, "default")))
        print(lanes.explain(lane))
    print()
    if not have:
        print("No provider keys found. See docs/SETUP.md, then:")
        print("  python freecoder/checkkeys.py")
    return 0


def cmd_probe(argv):
    from .probe import run
    return run()


def cmd_serve(argv):
    from .server import serve
    port = int(argv[0]) if argv else 4000
    slots = int(argv[1]) if len(argv) > 1 else 2
    serve(port=port, slots=slots)
    return 0


# ------------------------------------------------------------------ one-shots
def cmd_ask(argv):
    """One-shot completion through any lane."""
    if not argv:
        print("usage: ask <lane> <question...>   lanes: pro|smart|code|work|fast|chat")
        return 2
    lane, question = argv[0], " ".join(argv[1:])
    if not question:
        print("no question given")
        return 2
    try:
        data = _post(lane, [{"role": "user", "content": question}], timeout=300)
    except Exception as e:
        print(_router_error(e))
        return 1
    meta = data.get("_freerouter", {})
    print(data["choices"][0]["message"]["content"])
    print()
    print("-- %s / %s, %dms" % (meta.get("provider"), meta.get("model"),
                                meta.get("latency_ms", 0)))
    return 0


def cmd_work(argv):
    """Work agent: non-coding tasks, on their own lane and quota.

    Separate from `code` so a long writing job cannot drain the quota the
    coding agent depends on.
    """
    if not argv:
        print("usage: work <task...>     e.g. work summarise these release notes")
        return 2
    return cmd_ask(["work"] + argv)


# ----------------------------------------------------------------------- chat
def cmd_chat(argv):
    """Unlimited conversation with persistent memory.

    Runs on the `chat` lane, deliberately the cheapest one - Groq's 14,400
    requests/day is what makes "unlimited" close to honest. Chatting never eats
    the quota the coding agent depends on.
    """
    from .memory import Memory
    session = argv[0] if argv else "default"
    mem = Memory()
    print("FreeCoder chat  [session: %s]  lane: chat" % session)
    print("  /pin <fact>  remember permanently     /facts  list pinned")
    print("  /stats       memory usage             /exit   quit")
    print("-" * 66)
    while True:
        try:
            line = input(chr(10) + "you > ").strip()
        except (EOFError, KeyboardInterrupt):
            print()
            break
        if not line:
            continue
        if line in ("/exit", "/quit"):
            break
        if line.startswith("/pin "):
            print("  pinned" if mem.pin(session, line[5:].strip()) else "  already pinned")
            continue
        if line == "/facts":
            for f in mem.facts(session) or ["(none)"]:
                print("  - " + f)
            continue
        if line == "/stats":
            for k, v in mem.stats(session).items():
                print("  %-16s %s" % (k, v))
            continue

        mem.add_turn(session, "user", line)
        try:
            data = _post("chat", mem.build_context(session, budget_tokens=3000))
        except Exception as e:
            print("  " + _router_error(e))
            continue
        reply = data["choices"][0]["message"]["content"]
        meta = data.get("_freerouter", {})
        mem.add_turn(session, "assistant", reply)
        print(chr(10) + "ai  > " + reply)
        print("      -- %s/%s %dms" % (meta.get("provider"), meta.get("model"),
                                       meta.get("latency_ms", 0)))
    mem.close()
    return 0


# --------------------------------------------------------------------- images
def cmd_image(argv):
    """Image generation. Keyless, so there is no quota to meter."""
    from . import images
    if not argv:
        print("usage: image [-n COUNT] [-o DIR] <prompt...>")
        return 2
    count, out_dir, words, i = 1, ".", [], 0
    while i < len(argv):
        if argv[i] in ("-n", "--count") and i + 1 < len(argv):
            count = int(argv[i + 1]); i += 2
        elif argv[i] in ("-o", "--out") and i + 1 < len(argv):
            out_dir = argv[i + 1]; i += 2
        else:
            words.append(argv[i]); i += 1
    prompt = " ".join(words)
    if not prompt:
        print("no prompt given")
        return 2
    t0 = time.time()
    try:
        paths = (images.generate_many(prompt, count, out_dir) if count > 1
                 else [images.generate(prompt)])
    except Exception as e:
        print("image generation failed: %s: %s" % (type(e).__name__, e))
        return 1
    for p in paths:
        print("  %s  (%.0f KB)" % (p, p.stat().st_size / 1024))
    print("  %d image(s) in %.1fs" % (len(paths), time.time() - t0))
    return 0


# --------------------------------------------------------------------- memory
def cmd_memory(argv):
    """Inspect stored memory across sessions."""
    from .memory import Memory
    mem = Memory()
    sub = argv[0] if argv else "list"
    rc = 0
    if sub == "list":
        rows = mem.sessions()
        if not rows:
            print("no sessions yet - start one with:  freerouter chat mysession")
        for name, n, ts in rows:
            print("  %-22s %4d turns   last %s"
                  % (name, n, time.strftime("%Y-%m-%d %H:%M", time.localtime(ts))))
    elif sub == "show" and len(argv) > 1:
        for k, v in mem.stats(argv[1]).items():
            print("  %-16s %s" % (k, v))
        print("  pinned facts:")
        for f in mem.facts(argv[1]) or ["    (none)"]:
            print("    - " + f)
    else:
        print("usage: memory list | memory show <session>")
        rc = 2
    mem.close()
    return rc


def cmd_experimental(argv):
    from .experimental import run
    return run()



# ------------------------------------------------------- long-run control
def _repo_arg(argv, default="."):
    for i, a in enumerate(argv):
        if a == "--repo" and i + 1 < len(argv):
            return argv[i + 1]
    return argv[0] if argv and not argv[0].startswith("-") else default


def cmd_stop(argv):
    """Ask a running autopilot to finish cleanly."""
    from . import control
    repo = Path(_repo_arg(argv))
    p = control.request_stop(repo)
    print("stop requested: %s" % p)
    print("The run finishes its current step and exits. Delete the file to cancel.")
    return 0


def cmd_pause(argv):
    from . import control
    p = control.request_pause(Path(_repo_arg(argv)))
    print("pause requested: %s" % p)
    print("Delete that file (or run `resume`) to continue.")
    return 0


def cmd_resume(argv):
    from . import control
    control.clear_controls(Path(_repo_arg(argv)))
    print("stop/pause cleared - a paused run continues within a few seconds.")
    return 0


def cmd_watch(argv):
    """What is it doing right now, without opening a log."""
    from . import control
    repo = Path(_repo_arg(argv))
    st = control.read_status(repo)
    if not st:
        print("no run status found in %s" % (repo / ".freecoder"))
        return 1
    for k in ("state", "goal_n", "goals", "goal", "turns_used", "turns_left",
              "time_left", "succeeded", "attempted", "stopped_by", "updated", "pid"):
        if k in st:
            print("  %-12s %s" % (k, st[k]))
    return 0


def cmd_research(argv):
    """Fetch a URL, or search when a key is configured."""
    from . import research
    if not argv:
        print("usage: research <url|question>")
        return 2
    target = " ".join(argv)
    if target.lower().startswith(("http://", "https://", "www.")):
        try:
            page = research.fetch(target)
        except research.ResearchError as e:
            print(e)
            return 1
        print("  %s" % (page["title"] or page["url"]))
        print("  %s%s" % (page["url"], "  (truncated)" if page["truncated"] else ""))
        print("-" * 70)
        print(page["text"][:4000])
        return 0

    hits = research.search(target)
    if not hits:
        print(research.why_no_search())
        return 1
    for h in hits:
        print("  %s" % h["title"][:90])
        print("    %s" % h["url"])
        if h.get("snippet"):
            print("    %s" % h["snippet"][:160].replace(chr(10), " "))
    return 0


def cmd_ideas(argv):
    """Propose work. Never executes it."""
    from .ideas import main as ideas_main
    return ideas_main(argv)


def cmd_auto(argv):
    """Work through a file of goals unattended."""
    from .autopilot import main as auto_main
    return auto_main(argv)


def cmd_build(argv):
    """Full agent pipeline: explore -> plan -> code -> test -> verify."""
    from .agents.orchestrator import main as orch_main
    return orch_main(argv)


def cmd_job(argv):
    """Background test-and-fix loop. Requires a clean git repo."""
    from .jobs import main as jobs_main
    return jobs_main(argv)


COMMANDS = {
    "status": cmd_status, "probe": cmd_probe, "serve": cmd_serve, "ask": cmd_ask,
    "chat": cmd_chat, "work": cmd_work, "image": cmd_image, "memory": cmd_memory,
    "experimental": cmd_experimental, "job": cmd_job, "build": cmd_build,
    "auto": cmd_auto, "stop": cmd_stop, "pause": cmd_pause,
    "resume": cmd_resume, "watch": cmd_watch, "research": cmd_research,
    "ideas": cmd_ideas,
}


def main(argv=None):
    argv = list(argv if argv is not None else sys.argv[1:])
    cmd = argv.pop(0) if argv else "status"
    fn = COMMANDS.get(cmd)
    if not fn:
        print("usage: python -m freerouter.cli {%s}" % "|".join(sorted(COMMANDS)))
        return 2
    return fn(argv)


if __name__ == "__main__":
    raise SystemExit(main())
