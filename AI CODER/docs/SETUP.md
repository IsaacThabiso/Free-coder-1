# FreeCoder Setup

Everything here is **$0** and **no credit card**. Budget ~20 minutes.

## Why keys live outside this folder

This project sits in `OneDrive\Desktop\AI CODER`. OneDrive syncs everything in it to
Microsoft's cloud. Two things must therefore stay out:

- **`.env`** — six API keys uploaded to a cloud drive is a bad idea even for free keys.
- **the SQLite quota ledger** — it's written on every request; OneDrive would re-sync it
  constantly, burning CPU you don't have and risking a corrupted DB mid-write.

Both live in `%LOCALAPPDATA%\freecoder\` instead, which is never synced.

```
Code      →  OneDrive\Desktop\AI CODER\   (synced, version-controlled — good)
Secrets   →  %LOCALAPPDATA%\freecoder\    (not synced — correct for keys + DB)
```

---

## Step 1 — Gemini CLI (your most valuable lane)

This is the single biggest free source: **1,000 Gemini 3 Pro requests/day, 60 RPM.**

```bash
gemini
```

On first run it opens a browser. **Sign in with a personal Google account.**

> **This step is worth doing carefully.** OAuth sign-in = 1,000/day on Gemini 3 Pro.
> Pasting an unpaid API key instead = 250/day on Flash only. Same tool, 4x the requests
> and a much stronger model. If it ever asks for an API key, back out and use OAuth.

Verify:
```bash
gemini -p "What model are you? Answer in one line."
```
You want **Gemini 3 Pro**, not Flash.

---

## Step 2 — The six API keys

Copy the template, then fill it in:

```bash
cp freecoder/.env.example "$LOCALAPPDATA/freecoder/.env"
```

Open `%LOCALAPPDATA%\freecoder\.env` and paste each key as you collect it.

| # | Provider | Where | Free tier | Status (verified 2026-08-19) |
|---|---|---|---|---|
| 1 | **Mistral** | [console.mistral.ai/api-keys](https://console.mistral.ai/api-keys) | ~1B tok/month | **LIVE — the deepest pool.** Leads `smart` + `code`. Requires training opt-in. |
| 2 | **Groq** | [console.groq.com/keys](https://console.groq.com/keys) | 6K TPM, 14,400/day | **LIVE — fastest (~640ms).** Leads `fast`. |
| 3 | **Google AI Studio** | [aistudio.google.com/apikey](https://aistudio.google.com/apikey) | 15 RPM, ~250/day | **LIVE, but Flash only** — see below. |
| 4 | **OpenRouter** | [openrouter.ai/keys](https://openrouter.ai/keys) | 50/day at $0 | Optional. Emergency reserve. |
| ~~5~~ | ~~Cerebras~~ | — | — | **UNUSABLE.** Key authenticates; completions return HTTP 402 Payment required. |
| ~~6~~ | ~~GitHub Models~~ | — | — | **RETIRED.** Endpoints return HTTP 410 `github_models_retirement_brownout`. |

Three working keys is the whole stack. Do **Mistral first** — it does the most work.

Cerebras and GitHub are left in `config.toml` but removed from every lane, so `probe`
keeps watching them in case either comes back.

### Gemini Pro is only reachable through the CLI

A free Google AI Studio **API key gives you Flash only**. `gemini-pro-latest` and
`gemini-3.1-pro-preview` both return HTTP 429 with zero quota — confirmed by direct test,
not assumed.

The **only** free route to Gemini 3 Pro is signing in to the `gemini` CLI with a personal
Google account (Step 1). That's 1,000 Pro requests/day — the single largest free-quota
source in this stack, and worth doing.

---

## Step 3 — Check your keys

```bash
python freecoder/checkkeys.py
```

Reports which keys are present and live-tests each provider. Missing keys are fine —
the router routes around whatever is absent. Groq alone is enough to start.

---

## Daily use

```bash
# Multi-file editing — auto-commits every change (this is your undo button)
aider --model groq/qwen3-32b --map-tokens 1024

# Hard reasoning / architecture — separate quota, doesn't touch the above
gemini
```

Inside aider, `/model cerebras/zai-glm-4.7` switches provider without restarting.

### Rules that keep this working

1. **Only run aider inside a git repo.** It auto-commits each edit; `git reset --hard`
   undoes anything. This replaces the Docker sandbox you don't have the disk for.
2. **Don't use `--yes-always` for shell commands.** Approve them yourself.
3. **Run one agent at a time.** You have 2 cores and ~3 GB free RAM.
4. **Keep `--map-tokens` low.** TPM is what throttles you, not request count.
   A lean context is the difference between 360 turns and 90.
