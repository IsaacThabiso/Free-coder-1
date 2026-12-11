"""Early access: notice new models the moment a provider ships them.

Free providers add and remove models without announcement - three of the six
configured here changed availability during this project's first week. That
churn cuts both ways: it is how `zai-glm-5-2` and `gemini-3.7-flash` appeared.

This keeps a snapshot of each provider's catalog and diffs it, so a newly added
model shows up as something to try rather than something you find out about
months later.
"""
from __future__ import annotations

import json
import os
import time
from pathlib import Path

from . import config as cfgmod
from .probe import fetch_catalog

# Substrings suggesting a model is worth trying for coding or reasoning work.
INTERESTING = ("coder", "code", "devstral", "codestral", "glm", "qwen", "deepseek",
               "gpt-oss", "magistral", "large", "pro", "reason", "think", "r1",
               "kimi", "llama-4", "mistral-medium", "gemini-3", "gemini-4")


def snapshot_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / "freecoder"
    d.mkdir(parents=True, exist_ok=True)
    return d / "catalog_snapshot.json"


def _load() -> dict:
    p = snapshot_path()
    if not p.exists():
        return {}
    try:
        return json.loads(p.read_text(encoding="utf-8"))
    except (ValueError, OSError):
        return {}


def _save(data: dict) -> None:
    snapshot_path().write_text(json.dumps(data, indent=1), encoding="utf-8")


def check(update: bool = True) -> dict:
    """Diff every provider's live catalog against the last snapshot."""
    cfgmod.load_env()
    cfg = cfgmod.load()
    previous = _load()
    now, report = {}, {"added": [], "removed": [], "unreachable": [], "first_run": not previous}

    for prov, pcfg in cfg["providers"].items():
        try:
            live = fetch_catalog(prov, pcfg)
        except Exception:
            report["unreachable"].append(prov)
            # Keep the old snapshot for an unreachable provider: overwriting it
            # with nothing would report every model as "removed", then report
            # them all as "added" the moment the provider came back.
            if prov in previous:
                now[prov] = previous[prov]
            continue
        now[prov] = live
        was = set(previous.get(prov, []))
        if not was:
            continue
        for m in sorted(set(live) - was):
            report["added"].append((prov, m))
        for m in sorted(was - set(live)):
            report["removed"].append((prov, m))

    if update:
        _save(now)
    report["catalogs"] = {k: len(v) for k, v in now.items()}
    report["checked"] = time.strftime("%Y-%m-%d %H:%M")
    return report


def interesting(models) -> list:
    return [(p, m) for p, m in models if any(h in m.lower() for h in INTERESTING)]


def run() -> int:
    r = check()
    print()
    print("Experimental: provider catalog watch")
    print("=" * 70)
    for p, n in sorted(r["catalogs"].items()):
        print("  %-11s %d models" % (p, n))
    if r["unreachable"]:
        print("  unreachable: %s (previous snapshot kept)" % ", ".join(r["unreachable"]))
    print("-" * 70)

    if r["first_run"]:
        print("First run - snapshot saved. Re-run later to see what changed.")
        print()
        return 0

    if r["added"]:
        hot = interesting(r["added"])
        print("NEW models since last check (%d):" % len(r["added"]))
        for p, m in r["added"]:
            mark = "  <- worth trying" if (p, m) in hot else ""
            print("   + %-11s %s%s" % (p, m, mark))
        if hot:
            print()
            print("Try one without editing config:")
            print("   freerouter ask %s/%s \"...\"" % (hot[0][0], hot[0][1]))
    if r["removed"]:
        print("REMOVED since last check (%d):" % len(r["removed"]))
        for p, m in r["removed"]:
            print("   - %-11s %s" % (p, m))
        print()
        print("If a lane references a removed model, run `probe` and fix config.toml.")
    if not r["added"] and not r["removed"]:
        print("No catalog changes.")
    print()
    return 0


if __name__ == "__main__":
    raise SystemExit(run())
