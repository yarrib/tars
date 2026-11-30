"""Process-wide handles the durable operations use.

DBOS workflows and steps take only plain, serializable arguments, so the
database, model client and settings they act on are configured here once per
process instead of being passed around.
"""

from __future__ import annotations

from tars.db import DB
from tars.llm import LLM
from tars.settings import Settings

_db: DB | None = None
_llm: LLM | None = None
_settings: Settings | None = None


def configure(db: DB, llm: LLM, settings: Settings) -> None:
    global _db, _llm, _settings
    _db, _llm, _settings = db, llm, settings


def db() -> DB:
    if _db is None:
        raise RuntimeError("tars.runtime.configure() was not called")
    return _db


def llm() -> LLM:
    if _llm is None:
        raise RuntimeError("tars.runtime.configure() was not called")
    return _llm


def settings() -> Settings:
    return _settings or Settings()
