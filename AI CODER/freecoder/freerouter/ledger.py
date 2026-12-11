"""SQLite quota ledger with sliding windows.

Replaces the Redis zset limiter from the original SaaS design. One table of
(provider, ts, tokens) rows; windows are computed by range query and old rows
pruned opportunistically. No Redis process, ~0 idle RAM.

The important behaviour is PRE-FLIGHT selection. LiteLLM's built-in cooldown is
reactive: it learns a provider is exhausted by spending a request and eating the
429. On Cerebras (5 RPM) a wasted request costs 12 seconds of your budget. This
ledger predicts headroom and skips dead providers before the call goes out.

DB lives in %LOCALAPPDATA%/freecoder/, never in the OneDrive project folder -
it is written on every request and OneDrive would re-sync it constantly.
"""
from __future__ import annotations

import os
import sqlite3
import threading
import time
from pathlib import Path

DAY = 86400.0
MINUTE = 60.0


def default_db_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / "freecoder"
    d.mkdir(parents=True, exist_ok=True)
    return d / "ledger.db"


class Ledger:
    def __init__(self, db_path: Path | None = None, limits: dict | None = None):
        self.path = Path(db_path) if db_path else default_db_path()
        self.limits = limits or {}
        self._lock = threading.Lock()
        self._conn = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        # WAL keeps reads from blocking the writer; this DB is tiny and hot.
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute(
            "CREATE TABLE IF NOT EXISTS usage ("
            " provider TEXT NOT NULL,"
            " ts       REAL NOT NULL,"
            " tokens   INTEGER NOT NULL DEFAULT 0)"
        )
        self._conn.execute("CREATE INDEX IF NOT EXISTS idx_usage ON usage(provider, ts)")
        self._conn.commit()
        self._last_prune = 0.0

    # ------------------------------------------------------------------ write
    def record(self, provider: str, tokens: int = 0) -> None:
        with self._lock:
            self._conn.execute(
                "INSERT INTO usage(provider, ts, tokens) VALUES (?,?,?)",
                (provider, time.time(), int(tokens or 0)),
            )
            self._conn.commit()
            self._maybe_prune()

    def _maybe_prune(self) -> None:
        now = time.time()
        if now - self._last_prune < 300:
            return
        self._last_prune = now
        # Nothing older than a day can affect any window we track.
        self._conn.execute("DELETE FROM usage WHERE ts < ?", (now - DAY - 60,))
        self._conn.commit()

    # ------------------------------------------------------------------- read
    def _window(self, provider: str, seconds: float) -> tuple[int, int]:
        """(requests, tokens) for `provider` within the last `seconds`."""
        cur = self._conn.execute(
            "SELECT COUNT(*), COALESCE(SUM(tokens),0) FROM usage "
            "WHERE provider=? AND ts >= ?",
            (provider, time.time() - seconds),
        )
        n, tok = cur.fetchone()
        return int(n or 0), int(tok or 0)

    def headroom(self, provider: str, need_tokens: int = 0) -> dict:
        """How much of each limit is left, and whether a call should be attempted.

        `need_tokens` is the caller's estimate for the request about to be sent,
        so a request that would blow the TPM ceiling is deferred rather than sent
        and rejected.
        """
        lim = self.limits.get(provider, {})
        with self._lock:
            rpm_n, tpm_t = self._window(provider, MINUTE)
            rpd_n, tpd_t = self._window(provider, DAY)

        out, blockers = {}, []

        def check(name, used, cap):
            if not cap:                      # 0 / missing = no documented cap
                out[name] = None
                return
            left = cap - used
            out[name] = max(0, left)
            if left <= 0:
                blockers.append(name)

        check("rpm", rpm_n, lim.get("rpm", 0))
        check("rpd", rpd_n, lim.get("rpd", 0))
        check("tpm", tpm_t + need_tokens, lim.get("tpm", 0))
        check("tpd", tpd_t + need_tokens, lim.get("tpd", 0))

        out["provider"] = provider
        out["ok"] = not blockers
        out["blocked_by"] = blockers
        out["reset_in"] = self._reset_in(blockers)
        return out

    @staticmethod
    def _reset_in(blockers) -> float:
        """Seconds until the tightest exhausted window frees up (approximate)."""
        if not blockers:
            return 0.0
        # Per-minute windows recover fast; daily ones do not.
        return 60.0 if all(b.endswith("pm") for b in blockers) else DAY

    def snapshot(self) -> list[dict]:
        return [self.headroom(p) for p in sorted(self.limits)]

    def total_turns(self, seconds: float = 5 * 3600) -> int:
        """Requests served across all providers in a window.

        This is the '900 messages / 5 hours' number, measured rather than enforced.
        """
        with self._lock:
            cur = self._conn.execute(
                "SELECT COUNT(*) FROM usage WHERE ts >= ?", (time.time() - seconds,)
            )
            return int(cur.fetchone()[0] or 0)

    def close(self) -> None:
        with self._lock:
            self._conn.close()


def estimate_tokens(messages) -> int:
    """Cheap pre-flight token estimate (~4 chars/token) plus headroom for output.

    Deliberately not tiktoken: exactness is not needed to decide whether a
    provider has room, and the dependency is not worth 2 cores.
    """
    chars = 0
    for m in messages or []:
        c = m.get("content") if isinstance(m, dict) else None
        if isinstance(c, str):
            chars += len(c)
        elif isinstance(c, list):
            for part in c:
                if isinstance(part, dict) and isinstance(part.get("text"), str):
                    chars += len(part["text"])
    return chars // 4 + 512
