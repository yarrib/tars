"""Runtime settings, all from environment variables."""

from __future__ import annotations

import os
from dataclasses import dataclass


def _f(name: str, default: float) -> float:
    return float(os.environ.get(name, default))


@dataclass(frozen=True)
class Settings:
    db_path: str = "data/tars.db"
    # Bearer token the PWA must send. Empty = no auth (local dev only).
    token: str = ""
    model: str = "claude-opus-5-5"
    # Used for intake + reflection (structured, cheaper calls).
    fast_model: str = "claude-opus-5-5"
    effort: str = "high"
    # Scheduler
    tick_seconds: float = 60.0
    max_concurrent_runs: int = 2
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
        return cls(
            db_path=e("TARS_DB", cls.db_path),
            token=e("TARS_TOKEN", ""),
            model=e("TARS_MODEL", cls.model),
            fast_model=e("TARS_FAST_MODEL", e("TARS_MODEL", cls.fast_model)),
            effort=e("TARS_EFFORT", cls.effort),
            tick_seconds=_f("TARS_TICK_SECONDS", cls.tick_seconds),
            max_concurrent_runs=int(_f("TARS_MAX_CONCURRENT", cls.max_concurrent_runs)),
            max_turns=int(_f("TARS_MAX_TURNS", cls.max_turns)),
            max_searches=int(_f("TARS_MAX_SEARCHES", cls.max_searches)),
            max_fetches=int(_f("TARS_MAX_FETCHES", cls.max_fetches)),
            min_cadence_hours=_f("TARS_MIN_CADENCE_HOURS", cls.min_cadence_hours),
            auto_accept_confidence=_f("TARS_AUTO_ACCEPT", cls.auto_accept_confidence),
        )
