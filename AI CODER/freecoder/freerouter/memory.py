"""Persistent conversation memory and context assembly.

"Maximum memory and context" on free tiers is not the same problem as on a paid
frontier model. There the constraint is the context window; here it is tokens
per minute. Groq allows 6,000 TPM - so replaying a long history verbatim on
every turn throttles you within a handful of messages.

So this keeps full history on disk, and sends a budgeted slice: pinned facts,
a running summary of older turns, and the most recent messages in full. The
budget is per-lane and expressed in tokens.

Stored in %LOCALAPPDATA%\\freecoder\\memory.db, never in a synced folder.
"""
from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from pathlib import Path

# Roughly 4 characters per token; exactness is not needed to build a budget.
CHARS_PER_TOKEN = 4


def default_db_path() -> Path:
    base = os.environ.get("LOCALAPPDATA") or os.path.expanduser("~")
    d = Path(base) / "freecoder"
    d.mkdir(parents=True, exist_ok=True)
    return d / "memory.db"


def est_tokens(text: str) -> int:
    return max(1, len(text) // CHARS_PER_TOKEN)


class Memory:
    def __init__(self, db_path: Path | None = None):
        self.path = Path(db_path) if db_path else default_db_path()
        self._lock = threading.Lock()
        self._c = sqlite3.connect(str(self.path), check_same_thread=False, timeout=10.0)
        self._c.execute("PRAGMA journal_mode=WAL")
        self._c.executescript("""
            CREATE TABLE IF NOT EXISTS turns (
                id INTEGER PRIMARY KEY,
                session TEXT NOT NULL,
                ts REAL NOT NULL,
                role TEXT NOT NULL,
                content TEXT NOT NULL
            );
            CREATE TABLE IF NOT EXISTS facts (
                id INTEGER PRIMARY KEY,
                session TEXT NOT NULL,
                ts REAL NOT NULL,
                text TEXT NOT NULL UNIQUE
            );
            CREATE TABLE IF NOT EXISTS summaries (
                session TEXT PRIMARY KEY,
                ts REAL NOT NULL,
                text TEXT NOT NULL,
                upto INTEGER NOT NULL
            );
            CREATE INDEX IF NOT EXISTS idx_turns ON turns(session, id);
        """)
        self._c.commit()

    # ------------------------------------------------------------------ write
    def add_turn(self, session: str, role: str, content: str) -> None:
        with self._lock:
            self._c.execute("INSERT INTO turns(session,ts,role,content) VALUES (?,?,?,?)",
                            (session, time.time(), role, content))
            self._c.commit()

    def pin(self, session: str, text: str) -> bool:
        """Pin a fact that should survive into every future context.

        Returns False when it was already pinned.
        """
        with self._lock:
            try:
                self._c.execute("INSERT INTO facts(session,ts,text) VALUES (?,?,?)",
                                (session, time.time(), text))
                self._c.commit()
                return True
            except sqlite3.IntegrityError:
                return False

    def unpin(self, session: str, needle: str) -> int:
        with self._lock:
            cur = self._c.execute("DELETE FROM facts WHERE session=? AND text LIKE ?",
                                  (session, "%" + needle + "%"))
            self._c.commit()
            return cur.rowcount

    def set_summary(self, session: str, text: str, upto: int) -> None:
        with self._lock:
            self._c.execute(
                "INSERT INTO summaries(session,ts,text,upto) VALUES (?,?,?,?) "
                "ON CONFLICT(session) DO UPDATE SET ts=excluded.ts, text=excluded.text, "
                "upto=excluded.upto",
                (session, time.time(), text, upto))
            self._c.commit()

    # ------------------------------------------------------------------- read
    def facts(self, session: str) -> list[str]:
        with self._lock:
            return [r[0] for r in self._c.execute(
                "SELECT text FROM facts WHERE session=? ORDER BY id", (session,))]

    def summary(self, session: str) -> tuple[str, int]:
        with self._lock:
            row = self._c.execute("SELECT text, upto FROM summaries WHERE session=?",
                                  (session,)).fetchone()
        return (row[0], row[1]) if row else ("", 0)

    def turns(self, session: str, after_id: int = 0) -> list[dict]:
        with self._lock:
            rows = self._c.execute(
                "SELECT id, role, content FROM turns WHERE session=? AND id>? ORDER BY id",
                (session, after_id)).fetchall()
        return [{"id": i, "role": r, "content": c} for i, r, c in rows]

    def sessions(self) -> list[tuple[str, int, float]]:
        with self._lock:
            return list(self._c.execute(
                "SELECT session, COUNT(*), MAX(ts) FROM turns GROUP BY session "
                "ORDER BY MAX(ts) DESC"))

    # ---------------------------------------------------------------- context
    def build_context(self, session: str, budget_tokens: int = 3000) -> list[dict]:
        """Assemble messages for the next call, within a token budget.

        Priority order, because this is what survives truncation:
          1. pinned facts   - never dropped
          2. running summary of older turns
          3. recent turns, newest first, until the budget is spent

        Recency wins over completeness deliberately. Sending everything is what
        burns a 6,000 TPM ceiling in five messages.
        """
        msgs: list[dict] = []
        spent = 0

        facts = self.facts(session)
        if facts:
            block = "Known facts about this project:\n" + "\n".join("- " + f for f in facts)
            msgs.append({"role": "system", "content": block})
            spent += est_tokens(block)

        summary, upto = self.summary(session)
        if summary:
            block = "Summary of earlier conversation:\n" + summary
            msgs.append({"role": "system", "content": block})
            spent += est_tokens(block)

        recent = self.turns(session, after_id=upto)
        keep: list[dict] = []
        for t in reversed(recent):                      # newest first
            cost = est_tokens(t["content"])
            if spent + cost > budget_tokens and keep:
                break
            keep.append({"role": t["role"], "content": t["content"]})
            spent += cost
        keep.reverse()
        return msgs + keep

    def stats(self, session: str) -> dict:
        with self._lock:
            n = self._c.execute("SELECT COUNT(*) FROM turns WHERE session=?",
                                (session,)).fetchone()[0]
            chars = self._c.execute(
                "SELECT COALESCE(SUM(LENGTH(content)),0) FROM turns WHERE session=?",
                (session,)).fetchone()[0]
        summary, upto = self.summary(session)
        return {"session": session, "turns": n, "stored_tokens": chars // CHARS_PER_TOKEN,
                "pinned": len(self.facts(session)),
                "summarised_upto": upto, "has_summary": bool(summary)}

    def close(self) -> None:
        with self._lock:
            self._c.close()
