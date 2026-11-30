from __future__ import annotations

import os
from collections.abc import Callable
from typing import Any

import pytest

from tars import runtime
from tars.db import DB
from tars.llm import TurnResult
from tars.settings import Settings


def text(t: str) -> dict:
    return {"type": "text", "text": t}


def tool(name: str, **inp: Any) -> dict:
    tool.n += 1
    return {"type": "tool_use", "name": name, "input": inp, "id": f"tu_{tool.n}"}


tool.n = 0


class FakeLLM:
    """Scripted LLM. `turns` is a list of content-block lists (or callables
    taking the messages so far); `structured_out` maps schema name -> value."""

    def __init__(self, turns: list | None = None, structured_out: dict | None = None):
        self.turns = list(turns or [])
        self.structured_out = structured_out or {}
        self.calls: list[dict] = []
        self.structured_calls: list[dict] = []

    def turn(self, *, system, messages, tools) -> TurnResult:
        self.calls.append({"system": system, "messages": list(messages), "tools": tools})
        step = self.turns.pop(0) if self.turns else [text("done")]
        if callable(step):
            step = step(messages)
        uses = [b for b in step if b["type"] == "tool_use"]
        return TurnResult(content=step, stop_reason="tool_use" if uses else "end_turn",
                          input_tokens=100, output_tokens=20)

    def structured(self, *, system, prompt, schema):
        self.structured_calls.append({"system": system, "prompt": prompt, "schema": schema})
        out = self.structured_out[schema.__name__]
        return out(prompt) if callable(out) else out


@pytest.fixture
def settings() -> Settings:
    return Settings(database_url=":memory:", min_cadence_hours=4.0, auto_accept_confidence=0.8)


PG_URL = os.environ.get("TARS_TEST_DATABASE_URL")
TABLES = ["signals", "messages", "prefs", "price_points", "findings", "runs", "threads"]


@pytest.fixture(params=["sqlite"] + (["postgres"] if PG_URL else []))
def db(request) -> DB:
    """Every test runs on SQLite, and also on Postgres when
    TARS_TEST_DATABASE_URL points at a scratch database."""
    if request.param == "sqlite":
        return DB(":memory:")
    import psycopg

    with psycopg.connect(PG_URL, autocommit=True) as c:
        for t in TABLES:
            c.execute(f"DROP TABLE IF EXISTS {t} CASCADE")
    return DB(PG_URL)


@pytest.fixture
def make_thread(db) -> Callable[..., dict]:
    def make(**kw):
        base = {"title": "Trail shoe deals", "kind": "watch", "brief": "find me good shoe deals",
                    "domain": "footwear", "cadence_hours": 24.0}
        return db.create_thread(**{**base, **kw})
    return make


@pytest.fixture
def use(db, settings) -> Callable[[FakeLLM], FakeLLM]:
    """Point the process runtime (what agent operations act on) at this test's
    database and a scripted LLM."""

    def configure(llm: FakeLLM) -> FakeLLM:
        runtime.configure(db, llm, settings)
        return llm

    configure(FakeLLM())
    return configure


class FakeEnqueuer:
    def __init__(self) -> None:
        self.calls: list[tuple[str, str]] = []

    def enqueue(self, thread_id: str, trigger: str) -> bool:
        self.calls.append((thread_id, trigger))
        return True
