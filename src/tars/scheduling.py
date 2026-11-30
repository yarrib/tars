"""What the periodic tick decides: which threads are due, whether to reflect."""

from __future__ import annotations

import logging
from datetime import timedelta

from tars import taste
from tars.db import DB, now, parse_iso
from tars.llm import LLM
from tars.settings import Settings

log = logging.getLogger(__name__)


def due_thread_ids(db: DB) -> list[str]:
    return [t["id"] for t in db.due_threads()]


def reflect_if_due(db: DB, llm: LLM, settings: Settings) -> bool:
    """Reflect when a few signals pile up, or any have waited an hour."""
    pending = db.all("SELECT created_at FROM signals WHERE reflected = 0 ORDER BY created_at")
    if not pending:
        return False
    oldest = parse_iso(pending[0]["created_at"])
    if len(pending) < 5 and not (oldest and now() - oldest > timedelta(hours=1)):
        return False
    try:
        taste.reflect(db, llm, settings)
        return True
    except Exception:
        log.exception("reflection failed; signals stay queued")
        return False
