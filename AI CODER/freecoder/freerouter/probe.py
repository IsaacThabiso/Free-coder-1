"""Validate config.toml model ids against each provider's live catalog.

Free-tier catalogs churn without notice. During 2026 Cerebras went from ~12
models to 2, and Qwen's free tier was withdrawn entirely. A config that was
correct last month can be silently pointing at models that no longer exist, and
the only symptom is every request in a lane failing.

Run this after any provider outage, and every few weeks regardless.
"""
from __future__ import annotations

import json
import os
import ssl
import urllib.error
import urllib.request

from . import config as cfgmod

TIMEOUT = 20
_SSL = ssl.create_default_context()
USER_AGENT = "FreeCoder/1.0 (+https://localhost) python-urllib"


def fetch_catalog(provider: str, pcfg: dict) -> list[str]:
    key = os.environ.get(pcfg.get("env", ""), "").strip()
    if not key:
        raise RuntimeError("no key")
    url = pcfg.get("catalog") or (pcfg["base_url"].rstrip("/") + "/models")
    req = urllib.request.Request(url)
    if "generativelanguage.googleapis.com" in url:
        # Google's native catalog uses its own header, not Bearer. (Its
        # OpenAI-compatible /openai/ endpoint does take Bearer - different API.)
        req.add_header("x-goog-api-key", key)
    else:
        req.add_header("Authorization", "Bearer " + key)
    req.add_header("Accept", "application/json")
    req.add_header("User-Agent", USER_AGENT)
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=_SSL) as r:
        payload = json.loads(r.read().decode("utf-8", "replace"))

    rows = payload if isinstance(payload, list) else (
        payload.get("data") or payload.get("models") or [])
    out = []
    for m in rows:
        if isinstance(m, str):
            out.append(m)
        elif isinstance(m, dict):
            mid = m.get("id") or m.get("name") or m.get("model")
            if mid:
                out.append(str(mid).replace("models/", ""))
    return sorted(set(out))


def run() -> int:
    cfgmod.load_env()
    cfg = cfgmod.load()
    print()
    print("Catalog probe - checking config.toml against live provider catalogs")
    print("=" * 74)

    catalogs, stale, unreachable = {}, [], []

    for prov, pcfg in cfg["providers"].items():
        try:
            catalogs[prov] = fetch_catalog(prov, pcfg)
            print("[OK] %-11s %d models live" % (prov, len(catalogs[prov])))
        except RuntimeError:
            print("[  ] %-11s no key configured - lane entries will be skipped" % prov)
        except urllib.error.HTTPError as e:
            why = "bad/expired key" if e.code in (401, 403) else "HTTP %d" % e.code
            print("[!!] %-11s %s" % (prov, why))
            unreachable.append(prov)
        except Exception as e:
            print("[!!] %-11s unreachable (%s)" % (prov, type(e).__name__))
            unreachable.append(prov)

    print("-" * 74)
    print("Configured lane entries:")
    for lane, entries in sorted(cfg["lanes"].items()):
        print("  [%s]" % lane)
        for e in entries:
            prov, model = e["provider"], e["model"]
            if prov not in catalogs:
                print("      ?   %-11s %s" % (prov, model))
                continue
            if model in catalogs[prov]:
                print("      ok  %-11s %s" % (prov, model))
            else:
                print("      X   %-11s %s   <-- NOT IN CATALOG" % (prov, model))
                stale.append((lane, prov, model))

    print("=" * 74)
    if stale:
        print("%d stale model id(s). Fix config.toml before relying on those lanes." % len(stale))
        for lane, prov, model in stale:
            near = [m for m in catalogs.get(prov, []) if m.split("/")[-1][:6] in model or
                    model.split("/")[-1][:6] in m]
            hint = ("  try: " + ", ".join(near[:3])) if near else ""
            print("  [%s] %s/%s%s" % (lane, prov, model, hint))
    else:
        print("All configured models exist in their provider catalogs.")
    if unreachable:
        print("Unreachable providers: %s" % ", ".join(unreachable))
    print()
    return 1 if stale else 0


if __name__ == "__main__":
    raise SystemExit(run())
