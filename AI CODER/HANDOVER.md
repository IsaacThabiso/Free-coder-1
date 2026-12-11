# FreeCoder — test it yourself

Everything below is a command you run. Nothing here needs me.

---

## 1. Does it work at all? (2 minutes, no quota spent)

```bash
cd "C:\Users\kinma\OneDrive\Desktop\AI CODER\freecoder"
python test_router.py
python test_agents.py
```

Expect `ALL PASS` and `32 passed, 0 failed`. These use fake providers — no
network, no quota. If these fail, nothing else will work.

```bash
python checkkeys.py
```

Expect **Groq, Mistral, GoogleAI live**. GitHub shows HTTP 410 (the service is
being retired) and OpenRouter has no key — both are expected and neither matters.

---

## 2. Is the router healthy?

```bash
router.cmd
```

Leave it open. It boots in ~3s and idles at ~30 MB. In another window:

```bash
status.cmd
```

Shows every lane, which provider it will pick, and your remaining quota. You do
**not** have to start it manually for normal use — every command starts it on
demand. This is just to see it.

---

## 3. Ask it something (~10 seconds)

```bash
ask.cmd fast What does Python's zip() do in one sentence?
ask.cmd pro   When is a hash map the wrong data structure?
```

`fast` is Groq (~700ms), `pro` is `mistral-large` (~1.6s). Both free.

---

## 4. Make it write code (~3 minutes)

Create a throwaway repo — **never point it at work you cannot lose**:

```bash
mkdir C:\temp\fctest && cd C:\temp\fctest
git init
echo def add(a, b): return a + b > math_utils.py
git add -A && git commit -m "initial"
```

Then:

```bash
cd "C:\Users\kinma\OneDrive\Desktop\AI CODER\freecoder"
python -m freerouter.cli build "Add a subtract(a, b) function to math_utils.py with pytest tests" --repo C:\temp\fctest
```

Watch: explorer → planner → coder → tester → verifier. When it finishes:

```bash
cd C:\temp\fctest
git log --oneline
python -m pytest -q
```

**To undo everything it did**, the run prints a baseline commit:

```bash
git reset --hard <baseline>
```

### Try the modes

```bash
--mode plan     # plans only, writes nothing, works on a dirty tree
--mode manual   # asks before every subtask
--mode auto     # unattended (default)
```

---

## 5. Let it run unattended

```bash
# goals.txt — one per line, # comments ignored
auto.cmd goals.txt C:\temp\fctest
```

While it runs, from another window:

```bash
python -m freerouter.cli watch  --repo C:\temp\fctest   # what is it doing
python -m freerouter.cli pause  --repo C:\temp\fctest   # hold
python -m freerouter.cli resume --repo C:\temp\fctest   # continue
python -m freerouter.cli stop   --repo C:\temp\fctest   # finish current step, exit
```

For a long run: `--hours 20 --resume`. See `docs\UNATTENDED.md` for overnight
runs, logged-out operation, and reboot resume.

---

## 6. Let it propose work (it never executes it)

```bash
python -m freerouter.cli ideas --repo C:\temp\fctest
```

Writes `.freecoder\ideas.txt`. **Verify for yourself that it changed nothing:**

```bash
cd C:\temp\fctest && git log --oneline
```

Same commits as before. Feeding that file to `auto` is your decision.

---

## 7. Research

```bash
python -m freerouter.cli research https://docs.python.org/3/library/dataclasses.html
```

Works with no key. Actual *search* needs `BRAVE_API_KEY` or `TAVILY_API_KEY` in
`%LOCALAPPDATA%\freecoder\.env` — without one it says so rather than scraping.

---

## 8. Give it a whole project

In the dashboard: the paperclip attaches files, the folder button attaches a
directory, and both accept drag-and-drop. Archives are unpacked server-side into
one attachment per file.

| Format | Handled by |
|---|---|
| `.zip`, `.jar`, `.whl` | `zipfile` |
| `.tar`, `.tar.gz`, `.tgz`, `.tar.bz2`, `.tar.xz` | `tarfile` |
| a lone `.gz` / `.bz2` / `.xz` | decompressed as a single file |
| `.7z`, `.rar` | **not supported** — it says so, and says to re-save as `.zip` |

Both libraries are in Python's standard library, so this installs nothing. The
format is decided by **magic number, not by file name** — a `.zip` you renamed
still unpacks, and a `.zip` that is really a tarball also unpacks.

What gets dropped on the way in, so it does not eat the context window:

| Dropped | Why |
|---|---|
| `node_modules`, `.venv`, `__pycache__`, `dist`, `build` | Dependencies and build output |
| Anything hidden (`.git`, `.claude`, `.aider.chat.history.md`) | Local tool state, not source |
| Files over 200 KB, or past 2 MB / 60 files total | One file would swamp the lane |
| Anything with a NUL byte in the first block | Binary, whatever the extension says |
| Symlinks, and members whose path escapes the archive | An upload is untrusted input |

`.gitignore`, `.env`, and `.github/workflows` are kept by name. Whatever is
skipped for a stated reason is summarised above the composer — in one line per
drop, not one popup per file. Silence would leave you guessing why the model had
not seen a file.

### Documents

A `.docx` is a zip holding `word/document.xml`, so the same standard library
reads it. No install, no service.

| Format | Result |
|---|---|
| `.docx` | Text, one line per paragraph |
| `.xlsx` | Each sheet as TSV, shared strings resolved |
| `.pptx` | One section per slide, in slide order |
| `.pdf` | Text from the content streams — see below |
| `.doc`, `.xls`, `.ppt` | Refused: the pre-2007 binary formats need a library |
| Images | Refused: these models read text |

**PDF is best-effort and says when it fails.** Text lives in compressed content
streams, and a subset-embedded font decodes to symbols rather than letters. What
comes out is therefore checked for readability before it is returned — a scanned
page or an exotic encoding gets *"this PDF's text could not be read"* instead of
plausible-looking garbage. Spending the context window on garbage is worse than
being told to paste the text.

A document that holds no text at all — a form that is really a picture, say —
reports that rather than attaching an empty file.

> Measured on this project's own `lru-cache` folder, zipped whole with `.git`
> included: **3,727 tokens sent instead of 21,371**, because an AI tool's chat
> history had been five times larger than all the source combined.

---

## Everything else

| Command | Does |
|---|---|
| `chat.cmd` / `cli chat` | Conversation with persistent memory, on the cheapest lane |
| `cli work <task>` | Non-coding work on its own quota |
| `cli image <prompt>` | Image generation, keyless and unmetered |
| `fix.cmd <repo> "<test cmd>"` | Run tests, fix failures, commit |
| `cli probe` | Check config models against live provider catalogs |
| `cli experimental` | Show newly added / removed provider models |
| `cli memory list` | Stored chat sessions |

---

## Before you deploy — read this

**Only point it at a git repo you can afford to `git reset --hard`.** It refuses
a dirty tree, but that is a floor, not a guarantee.

**Read the journal before merging.** `.freecoder\autopilot.jsonl` records every
goal, outcome and commit range. 400 unattended commits deserve the same review
as 400 from a person.

**Keys live in `%LOCALAPPDATA%\freecoder\.env`**, deliberately outside OneDrive.
Do not move them into the project folder.

**Run `cli probe` when lanes start failing.** Three of the original six
providers changed availability during this project. It will happen again.

### Real limits, stated plainly

- **No frontier model is available free.** `pro` is `mistral-large`. There is no
  free route to Opus, GPT-5 or Gemini Pro — all three verified closed.
- **~3 min per goal**, of which ~82% is Aider startup. 20 hours ≈ 400 goals.
- **Two files that must change together is the weak spot.** The contract makes
  drift much less likely, but this is still the case most likely to stall.
- **It cannot tell when it is confidently wrong.** The mechanical checks —
  tests, syntax, diff scope, self-mock detection — are what catch that, not the
  model. Trust those, not its prose.
- **Nothing runs on a powered-off computer.**

---

## If something breaks

| Symptom | Cause |
|---|---|
| `router unreachable` | Should self-start; run `router.cmd` to see the error |
| Every lane blocked | Daily cap. `status.cmd` shows the reset |
| `HTTP 403 error code 1010` | Cloudflare blocking a missing User-Agent, not a bad key |
| Lane fails on every request | Model withdrawn. `cli probe`, then edit `config.toml` |
| Aider "prompt toolkit" warning | Cosmetic. It needs a console; harmless |
| A run left a mess | `git reset --hard <baseline>` from the run output |
