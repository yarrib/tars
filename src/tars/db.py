"""SQLite storage.

One file, no ORM. Every table is small and single-user, so plain SQL keeps
the moving parts obvious. Rows come back as dicts.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

SCHEMA = """
CREATE TABLE IF NOT EXISTS threads (
    id            TEXT PRIMARY KEY,
    title         TEXT NOT NULL,
    kind          TEXT NOT NULL,            -- 'watch' (ongoing) | 'project' (finite homework)
    brief         TEXT NOT NULL,            -- what the user originally asked, verbatim
    domain        TEXT NOT NULL DEFAULT '', -- e.g. 'footwear', 'woodworking'
    goal          TEXT NOT NULL DEFAULT '', -- tars' restatement of what success looks like
    plan          TEXT NOT NULL DEFAULT '', -- markdown, agent-maintained
    notes         TEXT NOT NULL DEFAULT '', -- agent's working memory between runs
    status        TEXT NOT NULL DEFAULT 'active',  -- active | paused | done
    cadence_hours REAL,                     -- NULL = run only on demand
    next_run_at   TEXT,
    created_at    TEXT NOT NULL,
    updated_at    TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS runs (
    id            TEXT PRIMARY KEY,
    thread_id     TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    trigger       TEXT NOT NULL,            -- schedule | manual | reply
    status        TEXT NOT NULL,            -- running | ok | error
    summary       TEXT NOT NULL DEFAULT '',
    error         TEXT,
    input_tokens  INTEGER NOT NULL DEFAULT 0,
    output_tokens INTEGER NOT NULL DEFAULT 0,
    started_at    TEXT NOT NULL,
    finished_at   TEXT
);

CREATE TABLE IF NOT EXISTS findings (
    id          TEXT PRIMARY KEY,
    thread_id   TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    run_id      TEXT,
    kind        TEXT NOT NULL,              -- deal | option | insight | step
    title       TEXT NOT NULL,
    url         TEXT,
    merchant    TEXT,
    price       REAL,
    currency    TEXT,
    item_key    TEXT,                       -- stable identity for dedupe + price history
    why         TEXT NOT NULL DEFAULT '',   -- why it fits *this user*
    tradeoffs   TEXT NOT NULL DEFAULT '',
    score       REAL NOT NULL DEFAULT 0.5,  -- 0..1 predicted fit
    must_act    INTEGER NOT NULL DEFAULT 0, -- time-sensitive and clearly worth it
    expires_at  TEXT,
    feedback    TEXT,                       -- NULL | up | down | dismissed | saved | bought
    feedback_note TEXT,
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS findings_thread ON findings(thread_id, created_at);
CREATE INDEX IF NOT EXISTS findings_item ON findings(thread_id, item_key);

CREATE TABLE IF NOT EXISTS price_points (
    item_key  TEXT NOT NULL,
    price     REAL NOT NULL,
    currency  TEXT,
    url       TEXT,
    merchant  TEXT,
    seen_at   TEXT NOT NULL
);
CREATE INDEX IF NOT EXISTS price_item ON price_points(item_key, seen_at);

-- The taste model. One row = one belief about what the user wants.
CREATE TABLE IF NOT EXISTS prefs (
    id          TEXT PRIMARY KEY,
    domain      TEXT NOT NULL DEFAULT '*',  -- '*' = applies everywhere
    statement   TEXT NOT NULL,
    source      TEXT NOT NULL,              -- stated | inferred
    confidence  REAL NOT NULL,              -- 0..1
    status      TEXT NOT NULL,              -- active | proposed | rejected
    evidence    TEXT NOT NULL DEFAULT '',
    thread_id   TEXT,                       -- where it was learned, if anywhere
    created_at  TEXT NOT NULL,
    updated_at  TEXT NOT NULL
);

CREATE TABLE IF NOT EXISTS messages (
    id         TEXT PRIMARY KEY,
    thread_id  TEXT NOT NULL REFERENCES threads(id) ON DELETE CASCADE,
    role       TEXT NOT NULL,               -- user | tars
    body       TEXT NOT NULL,
    is_question INTEGER NOT NULL DEFAULT 0,
    answered   INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);

-- Raw signal log; the reflect step distills these into prefs.
CREATE TABLE IF NOT EXISTS signals (
    id         TEXT PRIMARY KEY,
    thread_id  TEXT,
    finding_id TEXT,
    kind       TEXT NOT NULL,               -- feedback | reply | pref_confirm | pref_reject | pref_edit
    payload    TEXT NOT NULL,               -- JSON
    reflected  INTEGER NOT NULL DEFAULT 0,
    created_at TEXT NOT NULL
);
"""


def now() -> datetime:
    return datetime.now(timezone.utc)


def iso(dt: datetime | None = None) -> str:
    return (dt or now()).isoformat(timespec="seconds")


def parse_iso(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class DB:
    """Thread-safe-enough wrapper: one connection, one lock.

    The scheduler runs agent loops in worker threads; every DB touch is
    short, so a single serialized connection is simpler than a pool.
    """

    def __init__(self, path: str | Path):
        self.path = str(path)
        if self.path != ":memory:":
            Path(self.path).parent.mkdir(parents=True, exist_ok=True)
        self._conn = sqlite3.connect(self.path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA foreign_keys = ON")
        self._conn.execute("PRAGMA journal_mode = WAL")
        self._lock = threading.RLock()
        with self._lock:
            self._conn.executescript(SCHEMA)

    @contextmanager
    def tx(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def all(self, sql: str, *args: Any) -> list[dict]:
        with self._lock:
            return [dict(r) for r in self._conn.execute(sql, args).fetchall()]

    def one(self, sql: str, *args: Any) -> dict | None:
        with self._lock:
            row = self._conn.execute(sql, args).fetchone()
            return dict(row) if row else None

    def exec(self, sql: str, *args: Any) -> None:
        with self.tx() as c:
            c.execute(sql, args)

    def insert(self, table: str, row: dict) -> dict:
        cols = ", ".join(row)
        qs = ", ".join("?" for _ in row)
        self.exec(f"INSERT INTO {table} ({cols}) VALUES ({qs})", *row.values())
        return row

    def update(self, table: str, id_: str, fields: dict) -> None:
        if not fields:
            return
        sets = ", ".join(f"{k} = ?" for k in fields)
        self.exec(f"UPDATE {table} SET {sets} WHERE id = ?", *fields.values(), id_)

    # -- threads --------------------------------------------------------

    def create_thread(self, **fields: Any) -> dict:
        ts = iso()
        row = {
            "id": new_id("th"),
            "domain": "",
            "goal": "",
            "plan": "",
            "notes": "",
            "status": "active",
            "cadence_hours": None,
            "next_run_at": ts,  # run once right away
            "created_at": ts,
            "updated_at": ts,
            **fields,
        }
        return self.insert("threads", row)

    def thread(self, thread_id: str) -> dict | None:
        return self.one("SELECT * FROM threads WHERE id = ?", thread_id)

    def update_thread(self, thread_id: str, **fields: Any) -> None:
        fields["updated_at"] = iso()
        self.update("threads", thread_id, fields)

    def due_threads(self, at: datetime | None = None) -> list[dict]:
        return self.all(
            "SELECT * FROM threads WHERE status = 'active' AND next_run_at IS NOT NULL "
            "AND next_run_at <= ? ORDER BY next_run_at",
            iso(at),
        )

    def schedule_next(self, thread: dict, hours: float | None = None) -> None:
        cadence = hours if hours is not None else thread.get("cadence_hours")
        nxt = iso(now() + timedelta(hours=cadence)) if cadence else None
        self.update_thread(thread["id"], next_run_at=nxt)

    # -- findings -------------------------------------------------------

    def add_finding(self, **fields: Any) -> dict:
        ts = iso()
        row = {
            "id": new_id("f"),
            "why": "",
            "tradeoffs": "",
            "score": 0.5,
            "must_act": 0,
            "created_at": ts,
            "updated_at": ts,
            **fields,
        }
        self.insert("findings", row)
        if row.get("item_key") and row.get("price") is not None:
            self.insert(
                "price_points",
                {
                    "item_key": row["item_key"],
                    "price": row["price"],
                    "currency": row.get("currency"),
                    "url": row.get("url"),
                    "merchant": row.get("merchant"),
                    "seen_at": ts,
                },
            )
        return row

    def price_history(self, item_key: str, limit: int = 20) -> list[dict]:
        return self.all(
            "SELECT price, currency, merchant, url, seen_at FROM price_points "
            "WHERE item_key = ? ORDER BY seen_at DESC LIMIT ?",
            item_key,
            limit,
        )

    # -- signals --------------------------------------------------------

    def add_signal(
        self,
        kind: str,
        payload: dict,
        thread_id: str | None = None,
        finding_id: str | None = None,
    ) -> None:
        self.insert(
            "signals",
            {
                "id": new_id("s"),
                "thread_id": thread_id,
                "finding_id": finding_id,
                "kind": kind,
                "payload": json.dumps(payload),
                "reflected": 0,
                "created_at": iso(),
            },
        )
