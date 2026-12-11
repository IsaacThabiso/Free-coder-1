"""Lane resolution: pick the best free model that still has quota.

A lane is an ordered fallback chain (see config.toml). Resolution walks it
top-down and returns every candidate whose provider has a key AND has ledger
headroom, best first. The server tries them in order.

Splitting traffic across lanes is the whole trick: roughly 80% of agent turns
are mechanical (read a file, apply a patch, read stderr) and belong on `fast`,
which leaves the scarce good quota for the turns that actually need it.
"""
from __future__ import annotations

from . import config as cfg_mod


class LaneResolver:
    def __init__(self, cfg: dict, ledger):
        self.cfg = cfg
        self.ledger = ledger
        self.lanes = cfg.get("lanes", {})

    def lane_names(self) -> list[str]:
        return sorted(self.lanes)

    def candidates(self, lane: str, need_tokens: int = 0, include_blocked: bool = False):
        """Ordered [(provider, model, params, headroom)] for a lane.

        `params` are per-entry extras from config (e.g. reasoning_effort=low on
        Groq's gpt-oss models, which cut output tokens ~70%). They are per-entry
        rather than per-lane because they are provider-specific - Mistral would
        reject Groq's reasoning knobs.
        """
        entries = self.lanes.get(lane)
        if entries is None:
            raise KeyError("unknown lane %r (have: %s)" % (lane, ", ".join(self.lane_names())))

        have_keys = cfg_mod.available_providers(self.cfg)
        out = []
        for e in entries:
            prov, model = e["provider"], e["model"]
            if prov not in have_keys:
                continue                       # no key configured - silently skip
            hr = self.ledger.headroom(prov, need_tokens=need_tokens)
            if hr["ok"] or include_blocked:
                out.append((prov, model, dict(e.get("params") or {}), hr))
        return out

    def explain(self, lane: str, need_tokens: int = 0) -> str:
        """Human-readable why-this-provider, for the status dashboard."""
        have_keys = cfg_mod.available_providers(self.cfg)
        rows = []
        for e in self.lanes.get(lane, []):
            prov, model = e["provider"], e["model"]
            if prov not in have_keys:
                rows.append("  --  %-11s %-45s no key" % (prov, model))
                continue
            hr = self.ledger.headroom(prov, need_tokens=need_tokens)
            state = "READY" if hr["ok"] else "blocked:" + ",".join(hr["blocked_by"])
            rows.append("  %s %-11s %-45s %s" % ("->" if hr["ok"] else "  ", prov, model, state))
        return "\n".join(rows) or "  (no entries)"
