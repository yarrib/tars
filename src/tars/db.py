"""Storage: Postgres (Neon) in production, SQLite locally.

No ORM. Every table is small and single-user, so plain SQL keeps the moving
parts obvious. Timestamps are ISO-8601 UTC strings, which sort correctly as
text on both backends. Rows come back as dicts.
"""

from __future__ import annotations

import json
import sqlite3
import threading
import uuid
from collections.abc import Iterator
from contextlib import contextmanager, suppress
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
    claimed_until TEXT,                     -- run lease; see DB.claim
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
    return (dt or now()).isoformat(timespec="microseconds")


def parse_iso(s: str | None) -> datetime | None:
    return datetime.fromisoformat(s) if s else None


def _pg_errors() -> tuple[type[Exception], ...]:
    try:
        import psycopg
    except ImportError:
        return ()
    return (psycopg.Error,)


def _is_disconnect(e: Exception) -> bool:
    try:
        import psycopg
    except ImportError:
        return False
    return isinstance(e, (psycopg.OperationalError, psycopg.InterfaceError))


def new_id(prefix: str) -> str:
    return f"{prefix}_{uuid.uuid4().hex[:12]}"


class DB:
    """Storage on Postgres (Neon, in production) or SQLite (local dev, tests).

    Pass a ``postgres://`` URL for Postgres; anything else is a SQLite path.
    SQL in this codebase is written once, with ``?`` placeholders, and
    translated for Postgres. One connection guarded by one lock: every query
    is short, and a serverless instance serves one user.
    """

    def __init__(self, url: str | Path):
        self.url = str(url)
        self.pg = self.url.startswith(("postgres://", "postgresql://"))
        self._lock = threading.RLock()
        self._conn: Any = None
        self._connect()
        with self.tx() as c:
            if self.pg:
                c.execute(SCHEMA.replace(" REAL", " DOUBLE PRECISION"))
            else:
                c.executescript(SCHEMA)

    def _connect(self) -> None:
        if self.pg:
            import psycopg
            from psycopg.rows import dict_row

            self._conn = psycopg.connect(self.url, row_factory=dict_row)
        else:
            if self.url != ":memory:":
                Path(self.url).parent.mkdir(parents=True, exist_ok=True)
            self._conn = sqlite3.connect(self.url, check_same_thread=False)
            self._conn.row_factory = sqlite3.Row
            self._conn.execute("PRAGMA foreign_keys = ON")
            self._conn.execute("PRAGMA journal_mode = WAL")

    def _sql(self, sql: str) -> str:
        return sql.replace("%", "%%").replace("?", "%s") if self.pg else sql

    def _run(self, fn: Any) -> Any:
        """Run fn(conn) in a transaction; on Postgres, reconnect once if the
        pooled connection was dropped while the function instance slept."""
        with self._lock:
            for attempt in (0, 1):
                try:
                    out = fn(self._conn)
                    self._conn.commit()
                    return out
                except Exception as e:
                    # The connection may already be dead; rolling back is best-effort.
                    with suppress(sqlite3.Error, OSError, *_pg_errors()):
                        self._conn.rollback()
                    if self.pg and attempt == 0 and _is_disconnect(e):
                        self._connect()
                        continue
                    raise

    @contextmanager
    def tx(self) -> Iterator[Any]:
        with self._lock:
            try:
                yield self._conn
                self._conn.commit()
            except Exception:
                self._conn.rollback()
                raise

    def all(self, sql: str, *args: Any) -> list[dict]:
        q = self._sql(sql)
        return self._run(lambda c: [dict(r) for r in c.execute(q, args).fetchall()])

    def one(self, sql: str, *args: Any) -> dict | None:
        q = self._sql(sql)

        def go(c: Any) -> dict | None:
            row = c.execute(q, args).fetchone()
            return dict(row) if row else None

        return self._run(go)

    def exec(self, sql: str, *args: Any) -> int:
        """Execute a statement; returns the affected row count."""
        q = self._sql(sql)
        return self._run(lambda c: c.execute(q, args).rowcount)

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

    # -- run leases -----------------------------------------------------

    def claim(self, thread_id: str, seconds: float) -> bool:
        """Take a lease on a thread so overlapping cron ticks, a "look now"
        tap, or a second instance can't run it twice at once."""
        t = now()
        return self.exec(
            "UPDATE threads SET claimed_until = ? WHERE id = ? "
            "AND (claimed_until IS NULL OR claimed_until < ?)",
            iso(t + timedelta(seconds=seconds)), thread_id, iso(t),
        ) == 1

    def release(self, thread_id: str) -> None:
        self.exec("UPDATE threads SET claimed_until = NULL WHERE id = ?", thread_id)

    def is_claimed(self, thread_id: str) -> bool:
        r = self.one("SELECT claimed_until FROM threads WHERE id = ?", thread_id)
        return bool(r and r["claimed_until"] and r["claimed_until"] > iso())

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
            "AND next_run_at <= ? AND (claimed_until IS NULL OR claimed_until < ?) "
            "ORDER BY next_run_at",
            iso(at), iso(at),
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
