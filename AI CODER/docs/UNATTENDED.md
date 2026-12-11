# Running FreeCoder unattended

## What "unattended" does and does not mean

**It does mean:** you are away, the screen is off, or you are **logged out** —
and the run **resumes automatically after a reboot**.

**It does not mean the computer is off.** Nothing runs on a machine with no
power. No software can do this. If you need work to happen while your laptop is
off, that requires a second machine or a cloud VM, neither of which is free.

---

## A 20-hour run

```bash
auto.cmd goals.txt C:\path\to\repo
```

or with the full options:

```bash
python -m freerouter.cli auto goals.txt --repo C:\path\to\repo --hours 20 --resume
```

| Flag | What it does |
|---|---|
| `--hours 20` | Wall-clock budget. The honest unit for "run overnight" |
| `--max-turns 400` | Turn budget. Whichever binds first ends the run |
| `--per-goal 18` | Cap on any single goal, so one bad goal cannot eat the night |
| `--resume` | Skip goals the journal says already succeeded |
| `--test "..."` | Test command, if detection guesses wrong |
| `--no-keep-awake` | Let the machine sleep (the run will end when it does) |
| `--dry-run` | Print the goal list and change nothing |

**Goals file** — one per line, `#` comments ignored:

```
# Anything after a hash is a comment
Add area_circle(radius) to shapes.py, raising ValueError for a negative radius.
Create test_shapes.py with pytest tests covering the negative radius case.
```

### What to expect

At the measured ~3 min/goal, **20 hours covers roughly 400 goals**. Quota is not
the limit — that is about 1,400 turns against Groq's 14,400/day. Wall clock is
the limit, and ~82% of it is Aider's startup.

---

## Stopping and pausing

These are **files**, not signals. A file works from any shell, from Explorer,
across processes, and survives the terminal closing.

```bash
freerouter stop   --repo <repo>     # finish the current step, then exit cleanly
freerouter pause  --repo <repo>     # hold between goals
freerouter resume --repo <repo>     # clear stop and pause
freerouter watch  --repo <repo>     # what is it doing right now
```

You can also just create or delete the files yourself:

```
<repo>\.freecoder\STOP      any content; its presence is the signal
<repo>\.freecoder\PAUSE
```

**Stop is graceful.** It finishes the step in flight rather than dying mid-edit,
so the tree is never left dirty with nobody there to clean it up. Killing the
window still works, but it is the thing this exists to avoid.

---

## Where to look afterwards

| File | Contents |
|---|---|
| `<repo>\.freecoder\autopilot.jsonl` | Every goal, outcome, turn cost, commit range |
| `<repo>\.freecoder\status.json` | Live state while running; final summary after |
| `git log` | The actual work |

Every run prints its baseline commit. **The whole night is one command away from
undone:**

```bash
git reset --hard <baseline>
```

---

## Running while logged out, and after a reboot

This needs a Windows **Scheduled Task**. It stores your password so Windows can
run as you without a session — **so you create it, not FreeCoder.** Handling
your password is not something this project will do.

Open an **Administrator** Command Prompt:

```
schtasks /Create /TN FreeCoderAuto /SC ONSTART /RU %USERNAME% /RP * /RL LIMITED ^
  /TR "\"C:\Users\kinma\OneDrive\Desktop\AI CODER\auto.cmd\" \"C:\path\goals.txt\" \"C:\path\repo\""
```

It prompts for your password (`/RP *` means "ask", so it never appears in your
command history or in this file).

| Flag | Why |
|---|---|
| `/SC ONSTART` | Runs at boot — this is what gives you resume after a reboot |
| `/RU %USERNAME%` | Runs as you, so it sees your `%LOCALAPPDATA%\freecoder\.env` |
| `/RL LIMITED` | **Not** elevated. An unattended agent should not run as admin |

Then verify, run on demand, or remove it:

```
schtasks /Query  /TN FreeCoderAuto
schtasks /Run    /TN FreeCoderAuto
schtasks /Delete /TN FreeCoderAuto /F
```

**Add `--resume` to the goals command** before doing this. Without it a reboot
loop would redo completed goals from the top every time.

---

## Sensible caution

- **Only point it at a git repo you can afford to `reset --hard`.** It refuses a
  dirty tree, but that is a floor, not a guarantee.
- **Read the journal before merging anything.** 400 unattended commits deserve
  the same review as 400 from a person — arguably more.
- **`ideas` never executes.** It writes proposals to `.freecoder\ideas.txt` for
  you to read. Feeding that file to `auto` is a decision you make, not one it
  makes for you.
- **Free tiers change.** Run `freerouter probe` if lanes start failing; three of
  the original six providers changed availability during this project.
