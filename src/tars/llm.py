"""The only module that talks to the Claude API.

Everything else depends on the small ``LLM`` protocol, so tests swap in a
scripted fake and nothing else needs to know about the SDK.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol, TypeVar

from pydantic import BaseModel

from tars.settings import Settings

T = TypeVar("T", bound=BaseModel)


@dataclass
class TurnResult:
    """One assistant turn, normalized."""

    # Content blocks as plain dicts, passed back verbatim on the next request.
    # Plain data so a durable executor can checkpoint a turn and replay it.
    content: list[dict]
    stop_reason: str
    input_tokens: int = 0
    output_tokens: int = 0


class LLM(Protocol):
    def turn(self, *, system: list[dict], messages: list[dict], tools: list[dict]) -> TurnResult:
        """Run one model turn (may include server-side web search/fetch)."""

    def structured(self, *, system: str, prompt: str, schema: type[T]) -> T:
        """Single call constrained to a pydantic schema."""


def web_tools(max_searches: int, max_fetches: int) -> list[dict]:
    return [
        {"type": "web_search_20260209", "name": "web_search", "max_uses": max_searches},
        {"type": "web_fetch_20260209", "name": "web_fetch", "max_uses": max_fetches},
    ]


class AnthropicLLM:
    FALLBACK_BETA = "server-side-fallback-2026-07-01"

    def __init__(self, settings: Settings):
        import anthropic

        self.s = settings
        self.client = anthropic.Anthropic()

    def turn(self, *, system: list[dict], messages: list[dict], tools: list[dict]) -> TurnResult:
        # Streaming keeps long research turns clear of HTTP timeouts.
        # Server-side fallbacks re-run a safety-declined request on another
        # model instead of stopping the thread cold.
        with self.client.beta.messages.stream(
            model=self.s.model,
            max_tokens=64000,
            system=system,
            messages=messages,
            tools=tools,
            thinking={"type": "adaptive"},
            output_config={"effort": self.s.effort},
            betas=[self.FALLBACK_BETA],
            fallbacks="default",
        ) as stream:
            msg = stream.get_final_message()
        return TurnResult(
            content=[b.to_dict() for b in msg.content],
            stop_reason=msg.stop_reason or "end_turn",
            input_tokens=msg.usage.input_tokens or 0,
            output_tokens=msg.usage.output_tokens or 0,
        )

    def structured(self, *, system: str, prompt: str, schema: type[T]) -> T:
        resp = self.client.messages.parse(
            model=self.s.fast_model,
            max_tokens=16000,
            system=system,
            messages=[{"role": "user", "content": prompt}],
            output_config={"effort": "medium"},
            output_format=schema,
        )
        if resp.stop_reason == "refusal" or resp.parsed_output is None:
            raise RuntimeError(f"structured call returned no output ({resp.stop_reason})")
        return resp.parsed_output


class LazyLLM:
    """Builds the real client on first use, so importing the app (as a
    serverless cold start does) never needs API credentials."""

    def __init__(self, settings: Settings):
        self.s = settings
        self._llm: AnthropicLLM | None = None

    def _get(self) -> AnthropicLLM:
        if self._llm is None:
            self._llm = AnthropicLLM(self.s)
        return self._llm

    def turn(self, **kw: Any) -> TurnResult:
        return self._get().turn(**kw)

    def structured(self, **kw: Any) -> Any:
        return self._get().structured(**kw)
