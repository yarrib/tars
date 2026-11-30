from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from tars.db import DB
from tars.llm import TurnResult
from tars.settings import Settings


def text(t: str) -> SimpleNamespace:
    return SimpleNamespace(type="text", text=t)


def tool(name: str, **inp: Any) -> SimpleNamespace:
    tool.n += 1
    return SimpleNamespace(type="tool_use", name=name, input=inp, id=f"tu_{tool.n}")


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
        uses = [b for b in step if b.type == "tool_use"]
        return TurnResult(content=step, stop_reason="tool_use" if uses else "end_turn",
                          input_tokens=100, output_tokens=20, tool_uses=uses)

    def structured(self, *, system, prompt, schema):
        self.structured_calls.append({"system": system, "prompt": prompt, "schema": schema})
        out = self.structured_out[schema.__name__]
        return out(prompt) if callable(out) else out


@pytest.fixture
def settings() -> Settings:
    return Settings(db_path=":memory:", min_cadence_hours=4.0, auto_accept_confidence=0.8)


@pytest.fixture
def db() -> DB:
    return DB(":memory:")


@pytest.fixture
def make_thread(db) -> Callable[..., dict]:
    def make(**kw):
        base = {"title": "Trail shoe deals", "kind": "watch", "brief": "find me good shoe deals",
                    "domain": "footwear", "cadence_hours": 24.0}
        return db.create_thread(**{**base, **kw})
    return make
