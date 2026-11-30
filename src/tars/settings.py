"""Runtime settings, all from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


def _dbos_url(url: str | None) -> str | None:
    """Only a Postgres app database doubles as the DBOS system database."""
    return url if url and url.startswith(("postgres://", "postgresql://")) else None


@dataclass(frozen=True)
class Settings:
    # postgres://... (Neon) or a SQLite file path.
    database_url: str = "data/tars.db"
    # Bearer token the PWA must send. Empty = no auth (local dev only).
    token: str = ""
    # DBOS system database (workflow checkpoints, queue). Postgres in
    # production -- a *direct* connection, since DBOS uses LISTEN/NOTIFY,
    # which poolers don't support -- or a SQLite URL locally.
    dbos_url: str = "sqlite:///data/tars-dbos.sqlite"
    # True on Vercel: the web app only enqueues; a separate worker runs.
    serverless: bool = False
    # How often the worker checks for due threads (cron, UTC).
    tick_cron: str = "*/10 * * * *"
    model: str = "claude-opus-5-5"
    # Used for intake + reflection (structured, cheaper calls).
    fast_model: str = "claude-opus-5-5"
    effort: str = "high"
    # Research runs executing at once on one worker.
    worker_concurrency: int = 2
    # Per-run guardrails
    max_turns: int = 24
    max_searches: int = 12
    max_fetches: int = 16
    # Watch threads may not schedule themselves more often than this.
    min_cadence_hours: float = 4.0
    # Inferred prefs at or above this become active without asking.
    auto_accept_confidence: float = 0.8

    @classmethod
    def from_env(cls) -> Settings:
        e = os.environ.get
        serverless = bool(e("VERCEL")) or e("TARS_SERVERLESS") == "1"
        return cls(
            database_url=e("DATABASE_URL") or e("TARS_DB") or cls.database_url,
            token=e("TARS_TOKEN", ""),
            dbos_url=_dbos_url(e("DATABASE_URL_UNPOOLED") or e("DATABASE_URL"))
            or e("TARS_DBOS_URL") or cls.dbos_url,
            serverless=serverless,
            tick_cron=e("TARS_TICK_CRON", cls.tick_cron),
            model=e("TARS_MODEL", cls.model),
            fast_model=e("TARS_FAST_MODEL", e("TARS_MODEL", cls.fast_model)),
            effort=e("TARS_EFFORT", cls.effort),
            worker_concurrency=int(_f("TARS_WORKER_CONCURRENCY", cls.worker_concurrency)),
            max_turns=int(_f("TARS_MAX_TURNS", cls.max_turns)),
            max_searches=int(_f("TARS_MAX_SEARCHES", cls.max_searches)),
            max_fetches=int(_f("TARS_MAX_FETCHES", cls.max_fetches)),
            min_cadence_hours=_f("TARS_MIN_CADENCE_HOURS", cls.min_cadence_hours),
            auto_accept_confidence=_f("TARS_AUTO_ACCEPT", cls.auto_accept_confidence),
        )
