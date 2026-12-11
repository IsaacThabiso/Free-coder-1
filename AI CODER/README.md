# FreeCoder

> **Start here: [HANDOVER.md](HANDOVER.md)** — commands to test every part yourself.
> For overnight and logged-out runs, see [docs/UNATTENDED.md](docs/UNATTENDED.md).
>
> This README covers the router and the free-tier findings. The agent harness
> (`build`, `auto`, `ideas`, `research`, run control) came later and is
> documented in HANDOVER.md.

A heavy-coding AI agent stack that costs **$0/month**, pooling free provider tiers so
you get far more agent turns than any single free tier allows.

**Live: Groq + Mistral + Google AI Studio — ~1,110 turns per 5 hours.** That clears the
~900 target at $0, using only providers verified working on this account.

> **Gemini CLI's free tier is gone.** Signing in succeeds and writes valid tokens, but the
> service then returns `IneligibleTierError / UNSUPPORTED_CLIENT` against `tierId:
> free-tier` — *"This client is no longer supported for Gemini Code Assist for
> individuals... migrate to the Antigravity suite"*. The 1,000/day Gemini 3 Pro route this
> project originally planned around **no longer exists**. See below.

| Provider | Status | Verified |
|---|---|---|
| **Mistral** | live — deepest pool (~1B tok/mo) | `mistral-large`, `zai-glm-5-2`, `devstral-medium`, `codestral` |
| **Groq** | live — fastest (~640ms) | `gpt-oss-20b`, `gpt-oss-120b`, `qwen3.6-27b` |
| **Google AI Studio** | live — **Flash only** | `gemini-3.7-flash`, `gemini-flash-lite-latest` |
| Gemini CLI (OAuth) | **free tier discontinued** | auth works, service returns `UNSUPPORTED_CLIENT` |
| Cerebras | key valid, **402 Payment required** | removed from lanes |
| GitHub Models | **being retired** (HTTP 410) | removed from lanes |
| OpenRouter | not configured | optional, 50/day |

Built for a 2-core / 5.9 GB laptop. Everything here is sized for that.

---

## Quick start

```bash
# 1. Add your free API keys (see docs/SETUP.md - ~20 min, no credit card)
python freecoder/checkkeys.py

# 2. Start the router. Leave it open. Boots in ~3s, idles at 30 MB.
router.cmd

# 3. Code. Launch once per session, not per question.
code.cmd            # fast lane  - mechanical edits
code.cmd smart      # smart lane - planning, debugging

# One-shot questions (instant - no agent startup)
ask.cmd fast how do I reverse a list in python

# See what quota you have left
status.cmd

# Automation: run tests, fix failures, commit (background priority)
fix.cmd . "python -m pytest -q"

# Full pipeline: plan -> code -> test -> verify
build.cmd -p "add user authentication"     # plan only, changes nothing
build.cmd -m "add user authentication"     # approve each step
build.cmd "add user authentication"        # unattended
```

---

## The agent pipeline (`build.cmd`) — AUTO / MANUAL / PLAN

One command runs the whole loop: **explore → plan → code → test → verify.**

```bash
build.cmd "add a median function with tests"        # AUTO   - unattended
build.cmd -p "add a median function with tests"     # PLAN   - changes nothing
build.cmd -m "add a median function with tests"     # MANUAL - approve each step
build.cmd --from-plan                               # execute a saved plan
build.cmd --from-plan -m                            # execute it, approving each step
```

### The three modes

| Mode | Writes? | Dirty tree? | What it does |
|---|---|---|---|
| **PLAN** | never | **allowed** | Explores, plans, prints and saves it. Costs ~1 turn. |
| **MANUAL** | on approval | refused | Same pipeline, but you approve each subtask: `y` / `s`kip / `q`uit. |
| **AUTO** | yes | refused | Runs start to finish unattended. |

PLAN is the only mode that runs on a dirty tree, because it writes nothing —
useful for asking "what would you do here?" mid-change. It saves to
`.freecoder/plan.json` so you can read it, edit it, then run it later with
`--from-plan`. Add `.freecoder/` to your `.gitignore`.

**MANUAL never silently becomes AUTO.** If there is no terminal to ask on, it
stops rather than proceeding — verified with a `y` already queued on a non-TTY
stdin. Unrecognised input also aborts rather than defaulting to yes.

### The agents

| Agent | Lane | Turns | Job |
|---|---|---|---|
| Explorer | — | **0** | ripgrep + AST: symbols, imports, relevant files |
| Planner | pro | 1 | request → 2–6 verifiable subtasks (hard cap) |
| Coder | code | 1/subtask | wraps Aider; one git commit per edit |
| Tester | code | 0 if green | runs the suite; diagnoses only on failure |
| Verifier | smart | 0–1 | mechanical checks, then advisory review |
| Orchestrator | — | 0 | sequencing, budget, rollback |

### Two design calls that differ from the usual advice

**Verification is mechanical first.** Tests passing, files parsing, diff scope —
zero-token ground truth. The LLM review still runs but is labelled ADVISORY and
never blocks alone. A free model asked "is this good code?" produces fluent wrong
answers; running the tests does not.

**Subagents return summaries, never file bodies.** With Groq's 6,000 TPM ceiling
that is a token-budget defence, not just context hygiene.

### It stops rather than doing damage

If the tester concludes the **test** is wrong rather than the source, the run
halts and says so. Rewriting correct code to satisfy a broken test is the worst
thing this loop can produce — and it happened in this project before that check
existed.

Every run prints its baseline commit. `git reset --hard <sha>` undoes the lot.

### Verified end to end

`"add a median function with tests"` → 4 commits, an implementation matching
`statistics.median` on every case, 5 tests passing.

That run also exposed a real bug: the tester read a test asserting `ValueError`,
advised returning `None`, and the coder faithfully implemented the wrong advice —
error compounding across agents. Fixed by making the debug prompt state that
**the test defines the contract**; it then fixed correctly on the first attempt.

**Speed is the honest cost.** Aider takes ~2 minutes per subtask on this machine,
so a 4-subtask run is roughly 8 minutes. Fewer, larger subtasks is the mitigation.

---

## Automation (`fix.cmd`)

Runs the loop the whole thing exists for: **test → read failure → patch → re-test →
commit**, at background priority so anything you do interactively preempts it.

```bash
fix.cmd <repo> "<test command>" [max-attempts]
fix.cmd . "python -m pytest -q"
fix.cmd . "npm test" 5
```

It talks to the router directly rather than driving Aider, because Aider costs ~125s just
to start and an automated loop would pay that every invocation. Each attempt is a ~1s
round-trip instead.

### Safety, given this machine can't run a container

| Guard | Behaviour |
|---|---|
| Not a git repo | refuses — git is the only undo |
| Uncommitted **tracked** changes | refuses, and names the files |
| Committed build artifacts | refuses, and tells you the `git rm --cached` fix |
| Tests already pass | exits, changes nothing |
| Fix works | commits it, one commit per successful attempt |
| Fix fails | reverts tracked files, **makes no commit** |
| Untracked files | **never touched**, even on a failed run |
| Remotes | never pushed, never contacted |

That last two rows matter: an earlier draft called `git clean -fd` on the revert path,
which would have **deleted untracked files** — source you'd written but not yet `git
add`ed. Verified fixed: a failed run now leaves untracked files exactly where they were.

It also prefers **source over test files** when picking what to edit, resolving the module
from the test's imports when `pytest -q` names only the test. Letting a model "fix" a
failing test by rewriting the assertion would report success while deleting the check.

### Verified

- *Fix path:* a FizzBuzz missing its `%15` case — repaired on attempt 1, correctly
  ordering the `%15` branch before `%3`/`%5`, committed, suite green.
- *Revert path:* a deliberately unsatisfiable test — 2 attempts, then tracked files
  restored to the baseline commit, no commits made, untracked file intact.
- *Live end-to-end (2026-08-19):* a `parse_duration` that never reset its digit buffer
  (`1h30m` → 11400 instead of 5400). Fixed on attempt 1 with the exact one-line change
  (`num = ""`), committed `74bc62e`, suite green — **58s total**.

### The subprocess hang, and why `sh()` looks the way it does

Test runs hung indefinitely and read as "slow suite" — it burned 5 minutes before being
chased down. Bisected:

| config | result |
|---|---|
| `shell=True`, stdin inherited | hung |
| `shell=True`, stdin=DEVNULL | hung |
| `shell=False` list, stdin inherited | hung |
| `shell=False` list, **stdin=DEVNULL** | works |

pytest inheriting this environment's stdin blocks forever on a handle that never
delivers, and routing through `cmd.exe` reproduces it even with stdin closed. `sh()` now
always uses the one working combination. Dropping `shell=True` meant splitting command
strings itself — `shlex.split(posix=False)` keeps Windows paths intact.

**Use a test command that works standalone.** `py -3.12 -m pytest -q` hangs on this
machine even though `python -m pytest -q` does not.

---

## What this actually is

Three lanes over six free providers. The router picks the best model that still
has quota, and skips exhausted providers *before* spending a request on them.

| Lane | For | Chain (verified live 2026-08-19) |
|---|---|---|
| `fast` | mechanical turns — read file, apply patch, read stderr (~80% of traffic) | Groq `gpt-oss-20b` → Mistral `ministral-8b` → Groq `gpt-oss-120b` |
| `smart` | planning, debugging, architecture | Mistral `mistral-large` → Mistral `zai-glm-5-2` → Groq `gpt-oss-120b` |
| `code` | patch generation | Mistral `devstral-medium` → `mistral-code-agent` → `codestral` |

Measured round-trips: `fast` ~700ms, `smart` ~1.6s, `code` ~0.9s.

### Proven on a real edit

Not just "the API responds" — Aider drove the router through a full edit cycle on a git
repo and the result was correct code:

```
$ aider --model openai/code --message "Fix the divide-by-zero in average()"
  calc.py
  ```diff
  @@ -1,5 +1,7 @@
  -def average(numbers):
  +def average(numbers):
  +    if not numbers:
  +        return 0.0
  ```
  Applied edit to calc.py
  Commit 20f1528 fix: handle empty list in average() to avoid divide-by-zero
```

Verified afterwards: `average([1,2,3]) == 2.0`, `average([]) == 0.0`, one commit per
edit in `git log`. The model even stripped a stray UTF-8 BOM from the test file.

**Cost of that edit: 1,607 tokens across two round-trips** — against Mistral's ~1B/month.
Which is the whole argument for this design: real agent work is cheap, and the free pools
are deep enough to absorb it.

Both lanes were verified this way: `code` (Mistral Devstral) fixed the divide-by-zero,
`fast` (Groq gpt-oss-20b) added a `median()` with correct even/odd handling. All five
assertions pass, one commit per edit.

### Running Aider non-interactively on Windows

Two quirks, both cosmetic once you know them:

**Aider needs an allocated console.** Launched with `Start-Process -WindowStyle Hidden`
it prints `Can't initialize prompt toolkit: No Windows console found`. It still completes
the edit, but use `-WindowStyle Minimized` instead — that allocates a console.

**It warns about the model.** Aider tries to fetch litellm's pricing table from GitHub,
fails cert verification, then reports `openai/code: Unknown context window size and
costs`. Harmless: it is asking a pricing database about a *lane name*, which no database
knows. Add `--no-show-model-warnings`.

Also worth knowing: on this machine Aider takes ~60s to start and can be another ~60s
writing its edit. Reading its log too early looks exactly like a failed run — it isn't.

### Lane params: 71% fewer output tokens

Groq's gpt-oss models accept `reasoning_effort`. Measured on `gpt-oss-20b`:

| | output tokens | latency |
|---|---|---|
| default | 150 | 686ms |
| `reasoning_effort=low` | **44** | **474ms** |

Groq's **6K TPM is the binding limit**, so cutting output tokens by 71% directly
multiplies how many turns the fast lane gets. It's applied automatically via per-entry
`params` in `config.toml` — per-entry rather than per-lane because it's provider-specific
(Mistral would reject Groq's reasoning knobs).

Anything you pass in the request still wins over the lane default.

**The trick that makes $0 work:** most agent turns are mechanical and don't need a
frontier model. Spending them on Groq leaves the scarce good quota for the turns
that actually need it.

**Gemini CLI: planned as a separate lane, now unavailable.** The design kept it out of
the router deliberately — its quota was tied to that tool, and lifting its OAuth
credentials into a proxy would have violated Google's terms. That reasoning still holds,
but the question is now moot: Google discontinued the individual free tier. OAuth
completes and tokens are written, then every request fails with:

```
IneligibleTierError: UNSUPPORTED_CLIENT
tierId: 'free-tier', tierName: 'Gemini Code Assist for individuals'
"...migrate to the Antigravity suite of products: https://antigravity.google"
```

Upgrading 0.55.1 -> 0.56.0 does not help; the rejection is server-side, keyed on the
client and tier rather than the version. **Gemini Pro is not currently reachable for
free from this stack.** Google AI Studio's key still serves Flash, which is what the
lanes use. If you want to chase Pro, Antigravity is the successor product to look at —
unverified here.

---

## What went wrong when this first met the real APIs

Four things, all worth knowing because they'll recur.

**1. Cloudflare blocks Python's default User-Agent.** Groq and Cerebras both returned
`HTTP 403 - error code: 1010`, which reads exactly like an invalid key and isn't:
1010 is Cloudflare rejecting the client fingerprint. `Python-urllib/3.12` is banned.
Every request now sends a real `User-Agent`. If you write any other tool against these
APIs, do the same before you conclude your key is broken.

**2. Two of the six providers turned out to be unavailable.**

*Cerebras:* the free tier is not actually free on this account. `/v1/models` lists
models happily; `/v1/chat/completions` returns `HTTP 402 Payment required`. The
advertised 1M tokens/day doesn't apply here.

*GitHub Models:* both its catalog and inference endpoints return HTTP 410 with
`github_models_retirement_brownout` — the service is being **shut down**. The token
itself is fine (`api.github.com` accepts it); there's just nothing left to call.

Both are removed from every lane but kept in config so `probe` keeps watching them.

*And one pleasant surprise:* Google AI Studio's free key serves `gemini-3.7-flash` and
`gemini-flash-lite-latest` (1.2s, ~42 tok/turn — the most economical model in the whole
stack). But **every Pro model returns 429 with zero quota** on a free key. The `gemini`
CLI's OAuth login is genuinely the only free path to Gemini Pro — which is exactly why
it stays a separate lane instead of being folded into the router.

**3. The published model lists were wrong within days.** The first config — written
from documentation and provider blogs — listed Groq's `qwen3-32b`,
`llama-4-scout-17b`, and `llama-3.3-70b-versatile`, plus Cerebras' `zai-glm-4.7`.
**None of those exist.** Groq's live catalog is 13 models, of which 6 are chat-capable.
Cerebras' is 2. Every lane is now built from `/v1/models` output, not from docs.

The upside: Mistral turned out far richer than documented — `mistral-large-latest`,
`zai-glm-5-2` (GLM 5.2), `devstral-medium-latest` and `mistral-code-agent-latest` are
all live on the free tier, which is why Mistral now leads the `smart` and `code` lanes.

**4. One model leaks its reasoning.** Groq's `qwen3.6-27b` emits `<think>...</think>`
inline — 110 tokens to answer "reply OK". Aider parses replies as diffs, so that
corrupts edits. The router strips `<think>` blocks from every response, and that model
sits last in the lane.

A bug this surfaced: `402` wasn't in the retryable set, so a payment-required provider
would abort a lane instead of falling through. Now everything except `400` falls
through to the next provider — `400` is the only status that means *your request* is
wrong rather than *that provider* being unavailable.

---

## Measured on this machine

Real numbers from this laptop, not estimates:

| Thing | Time / size |
|---|---|
| Router boot | **0.2s** |
| Router idle RAM | **30 MB** |
| Aider startup, cold | **485s** |
| Aider startup, warm | **66s** |
| Gemini CLI startup | **60s** |
| `ask.cmd` (via running router) | instant |

### Why the agents take a minute to start

Aider imports litellm, which is thousands of files. On 2 cores with real-time AV
scanning, that costs a minute. **This is the machine, not the tool.**

Two consequences worth internalising:

1. **Launch `code.cmd` once and stay in the session.** Never use it for a quick
   question — that's what `ask.cmd` is for, and it's instant because the router
   is already running.
2. **The router deliberately has no dependencies.** It's stdlib-only — no
   litellm, no FastAPI — precisely so it boots in 0.2s instead of 66s. All six
   providers speak the OpenAI chat-completions shape, so nothing is lost.

### What's actually eating your RAM

Measured during this build, of 5.95 GB total:

| Process | RAM |
|---|---|
| **Chrome (31 processes)** | **2,189 MB** |
| Claude Code | 767 MB |
| svchost (Windows) | 687 MB |
| OneDrive | 336 MB |
| Avast (3 processes) | 397 MB |
| **FreeCoder router** | **30 MB** |

Free RAM at that moment: **0.73 GB**.

The AI tooling is not your problem — Chrome is using 70x more RAM than the
router. Before a coding session:

- **Close Chrome**, or cut it to a few tabs. Frees 1.5–2 GB.
- **Pause OneDrive sync** (right-click tray icon → Pause). It's 336 MB and it
  re-syncs every file your agent touches.
- Run **one** agent at a time. Router concurrency is capped at 2 to match your
  2 cores.

### One optional change that may cut startup a lot

Avast scans every file on first read, which is likely a large share of that 66s
Aider startup. Adding an exclusion for your Python install and the pipx venv
directory would probably help substantially:

```
C:\Program Files\Python312
C:\Users\kinma\AppData\Local\pipx
C:\Users\kinma\.local\bin
```

**I haven't done this and you should decide for yourself** — it's a security
setting, and excluding a directory means Avast stops watching it. These paths
only contain code you installed deliberately, so the risk is low, but it's your
call, not mine. Avast → Menu → Settings → Exceptions.

---

## Layout

```
router.cmd  code.cmd  ask.cmd  status.cmd     launchers
freecoder/
  checkkeys.py            key presence + live catalog check
  test_router.py          end-to-end tests against fake providers (7/7 pass)
  freerouter/
    config.toml           providers, free-tier limits, lane chains
    config.py             config + .env loading
    providers.py          OpenAI-compatible HTTP calls (stdlib urllib)
    ledger.py             SQLite quota ledger, sliding windows
    lanes.py              lane resolution, best-with-headroom first
    queue.py              priority semaphore: interactive preempts background
    server.py             the router
    cli.py                status / probe / serve / ask
    probe.py              validate model ids against live catalogs
docs/SETUP.md             getting the six free keys
```

**Secrets and the quota DB live in `%LOCALAPPDATA%\freecoder\`, never here** —
this folder is inside OneDrive, and neither your API keys nor a
written-on-every-request SQLite file belong in cloud sync.

---

## Keeping it working

Free tiers change without warning. During 2026, Qwen's free tier was withdrawn
entirely and Cerebras' catalog shrank from ~12 models to 2. When a lane starts
failing:

```bash
cd freecoder && python -m freerouter.probe
```

It checks every model id in `config.toml` against each provider's live catalog
and tells you which ones no longer exist. Run it every few weeks regardless.

---

## Honest limits

- **This is not frontier quality on every turn.** It's Gemini 3 Pro for ~1,000
  turns/day via `gemini`, GLM-4.7 for a few hundred, and good-but-not-frontier
  for the rest. For most coding that gap is small. For genuinely hard novel
  problems it is not.
- **Streaming isn't supported yet.** `code.cmd` passes `--no-stream`. Responses
  arrive whole rather than token-by-token.
- **Aider auto-commits every edit** — that's your undo button and your substitute
  for the Docker sandbox this machine can't host. Only run it inside a git repo,
  and don't pass `--yes-always` for shell commands.
- **Free tiers may train on your prompts** (Mistral's requires opting in). Fine
  for personal projects; don't put anything confidential through this.
- If you ever sell something built with this, re-check each provider's
  commercial terms — Cohere's trial key is non-commercial, and Mistral's free
  dev tier has caveats.
