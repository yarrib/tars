"""The worker loop: wake due threads, reflect on new signals, sleep."""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta

from tars import taste
from tars.agent import run_thread
from tars.db import DB, now, parse_iso
from tars.llm import LLM
from tars.settings import Settings

log = logging.getLogger(__name__)


class Scheduler:
    def __init__(self, db: DB, llm: LLM, settings: Settings):
        self.db, self.llm, self.s = db, llm, settings
        self.in_flight: set[str] = set()
        self._sem = asyncio.Semaphore(settings.max_concurrent_runs)
        self._task: asyncio.Task | None = None
        self._wake = asyncio.Event()

    def start(self) -> None:
        self._task = asyncio.create_task(self._loop())

    async def stop(self) -> None:
        if self._task:
            self._task.cancel()
            try:
                await self._task
            except asyncio.CancelledError:
                pass

    def poke(self) -> None:
        """Check for due work now instead of at the next tick."""
        self._wake.set()

    async def _loop(self) -> None:
        while True:
            try:
                await self.tick()
            except Exception:
                log.exception("scheduler tick failed")
            try:
                await asyncio.wait_for(self._wake.wait(), timeout=self.s.tick_seconds)
            except asyncio.TimeoutError:
                pass
            self._wake.clear()

    async def tick(self) -> None:
        for t in self.db.due_threads():
            if t["id"] not in self.in_flight:
                self.launch(t["id"], "schedule")
        await self.maybe_reflect()

    def launch(self, thread_id: str, trigger: str) -> bool:
        if thread_id in self.in_flight:
            return False
        self.in_flight.add(thread_id)
        asyncio.create_task(self._run(thread_id, trigger))
        return True

    async def _run(self, thread_id: str, trigger: str) -> None:
        try:
            async with self._sem:
                await asyncio.to_thread(run_thread, self.db, self.llm, self.s, thread_id, trigger)
        finally:
            self.in_flight.discard(thread_id)

    async def maybe_reflect(self) -> None:
        """Reflect when a few signals pile up, or any have waited an hour."""
        pending = self.db.all(
            "SELECT created_at FROM signals WHERE reflected = 0 ORDER BY created_at"
        )
        if not pending:
            return
        oldest = parse_iso(pending[0]["created_at"])
        if len(pending) >= 5 or (oldest and now() - oldest > timedelta(hours=1)):
            try:
                await asyncio.to_thread(taste.reflect, self.db, self.llm, self.s)
            except Exception:
                log.exception("reflection failed; signals stay queued")
