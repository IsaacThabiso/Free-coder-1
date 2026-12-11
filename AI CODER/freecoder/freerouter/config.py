"""Config loading + provider metadata shared across the router."""
from __future__ import annotations

import os
import tomllib
from pathlib import Path

CONFIG_PATH = Path(__file__).with_name("config.toml")

# provider key -> LiteLLM route prefix
LITELLM_PREFIX = {
    "groq": "groq",
    "cerebras": "cerebras",
    "mistral": "mistral",
    "github": "github",
    "googleai": "gemini",
    "openrouter": "openrouter",
}


def env_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    return Path(base) / "freecoder" / ".env"


def load_env(path: Path | None = None) -> bool:
    """Load the non-synced .env. Deliberately not python-dotenv - one less dep."""
    p = path or env_path()
    if not p.exists():
        return False
    for line in p.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, _, v = line.partition("=")
        v = v.strip().strip('"').strip("'")
        if v:
            os.environ.setdefault(k.strip(), v)
    return True


def load(path: Path | None = None) -> dict:
    with open(path or CONFIG_PATH, "rb") as fh:
        cfg = tomllib.load(fh)
    cfg.pop("limits_note", None)
    return cfg


def limits(cfg: dict) -> dict:
    """provider -> {rpm, rpd, tpm, tpd} for the Ledger."""
    return {
        name: {k: int(p.get(k, 0) or 0) for k in ("rpm", "rpd", "tpm", "tpd")}
        for name, p in cfg["providers"].items()
    }


def available_providers(cfg: dict) -> set[str]:
    """Providers whose API key is actually present in the environment."""
    return {
        name for name, p in cfg["providers"].items()
        if os.environ.get(p.get("env", ""), "").strip()
    }


def litellm_model(provider: str, model: str) -> str:
    return "%s/%s" % (LITELLM_PREFIX.get(provider, provider), model)
