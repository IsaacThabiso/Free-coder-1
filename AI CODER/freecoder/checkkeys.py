#!/usr/bin/env python3
"""Check which FreeCoder provider keys are present and live.

Stdlib only - runs before any pip install completes.

Also prints each provider's CURRENT model catalog. That matters: free-tier
catalogs churn without notice (Cerebras dropped from ~12 models to 2 during
2026, Qwen's free tier vanished entirely in April). Never hardcode a model
name you haven't seen in this output.
"""
import json
import os
import ssl
import sys
import urllib.error
import urllib.request
from pathlib import Path

ENV_PATH = Path(os.environ.get("LOCALAPPDATA", "")) / "freecoder" / ".env"
TIMEOUT = 20

# name -> (env var, models endpoint, auth style, hint shown when key is absent)
PROVIDERS = [
    ("Groq",       "GROQ_API_KEY",       "https://api.groq.com/openai/v1/models",              "bearer", "console.groq.com/keys"),
    ("Cerebras",   "CEREBRAS_API_KEY",   "https://api.cerebras.ai/v1/models",                  "bearer", "cloud.cerebras.ai"),
    ("Mistral",    "MISTRAL_API_KEY",    "https://api.mistral.ai/v1/models",                   "bearer", "console.mistral.ai/api-keys"),
    ("GitHub",     "GITHUB_TOKEN",       "https://models.github.ai/catalog/models",            "bearer", "github.com/settings/personal-access-tokens"),
    ("GoogleAI",   "GEMINI_API_KEY",     "https://generativelanguage.googleapis.com/v1beta/models", "goog", "aistudio.google.com/apikey"),
    ("OpenRouter", "OPENROUTER_API_KEY", "https://openrouter.ai/api/v1/models",                "bearer", "openrouter.ai/keys"),
]

# Substrings worth calling out as good coding models.
CODING_HINTS = ("coder", "code", "devstral", "glm", "qwen", "deepseek",
                "gpt-oss", "llama-4", "codestral", "magistral", "kimi")


def load_env(path):
    """Minimal .env parser - avoids a python-dotenv dependency."""
    if not path.exists():
        return False
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip().strip('"').strip("'")
        if v:
            os.environ.setdefault(k.strip(), v)
    return True


def fetch(url, key, style):
    req = urllib.request.Request(url)
    if style == "goog":
        # Header auth, not ?key= - keeps the secret out of URLs and access logs.
        req.add_header("x-goog-api-key", key)
    else:
        req.add_header("Authorization", "Bearer " + key)
    req.add_header("Accept", "application/json")
    # Cloudflare 403s the default Python-urllib UA (error code 1010).
    req.add_header("User-Agent", "FreeCoder/1.0 (+https://localhost) python-urllib")
    ctx = ssl.create_default_context()
    with urllib.request.urlopen(req, timeout=TIMEOUT, context=ctx) as r:
        return json.loads(r.read().decode("utf-8", "replace"))


def model_ids(payload):
    if isinstance(payload, list):
        rows = payload
    else:
        rows = payload.get("data") or payload.get("models") or []
    out = []
    for m in rows:
        if isinstance(m, str):
            out.append(m)
        elif isinstance(m, dict):
            mid = m.get("id") or m.get("name") or m.get("model")
            if mid:
                out.append(str(mid).replace("models/", ""))
    return sorted(set(out))


def main():
    print()
    print("FreeCoder provider check")
    print("=" * 62)

    if load_env(ENV_PATH):
        print("env    : %s" % ENV_PATH)
    else:
        print("env    : NOT FOUND at %s" % ENV_PATH)
        print("         cp freecoder/.env.example \"%s\"" % ENV_PATH)
    print("=" * 62)

    live, missing, broken = [], [], []

    for name, var, url, style, hint in PROVIDERS:
        key = os.environ.get(var, "").strip()
        if not key:
            print("[  ] %-11s no key           -> %s" % (name, hint))
            missing.append(name)
            continue
        try:
            ids = model_ids(fetch(url, key, style))
            print("[OK] %-11s %d models" % (name, len(ids)))
            picks = [m for m in ids if any(h in m.lower() for h in CODING_HINTS)]
            for m in picks[:6]:
                print("       - %s" % m)
            if len(picks) > 6:
                print("       ... and %d more coding models" % (len(picks) - 6))
            live.append(name)
        except urllib.error.HTTPError as e:
            why = "bad/expired key" if e.code in (401, 403) else "HTTP %d" % e.code
            print("[!!] %-11s %s" % (name, why))
            broken.append(name)
        except Exception as e:
            print("[!!] %-11s unreachable (%s)" % (name, type(e).__name__))
            broken.append(name)

    print("=" * 62)
    print("live: %d   missing: %d   broken: %d" % (len(live), len(missing), len(broken)))
    if live:
        print("Working providers: %s" % ", ".join(live))
        print("Enough to start. The router skips whatever is absent.")
    else:
        print("No providers live yet. Add GROQ_API_KEY first - it is the workhorse.")
    print()
    return 0 if live else 1


if __name__ == "__main__":
    sys.exit(main())
