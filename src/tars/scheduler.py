"""Waking threads up.

Two ways to drive the same work:

* ``tick_once``: synchronous, for serverless (Vercel). A cron request runs
  one tick: tidy up, reflect if due, then run due threads one after another
  while another run can still finish inside the function's time limit.
  Whatever is left waits for the next tick.
* ``Scheduler``: an asyncio loop for a long-lived process (``tars serve``),
  calling the same pieces on a timer and running threads concurrently.

Either way, ``run_thread`` takes a lease in the database, so overlapping
ticks or a "look now" tap can never run the same thread twice at once.
"""

from __future__ import annotations

import asyncio
import logging
import time
from datetime import timedelta

from tars import taste
from tars.agent import run_thread
from tars.db import DB, iso, now, parse_iso
from tars.llm import LLM
from tars.settings import Settings

log = logging.getLogger(__name__)

# How long one model turn (with server-side searches) may still take after a
# run's time budget has expired.
TURN_SLACK_SECONDS = 90.0


def reap_stale_runs(db: DB, settings: Settings) -> int:
    """Mark runs whose function was killed mid-flight (e.g. hit maxDuration)."""
    cutoff = iso(now() - timedelta(seconds=settings.run_budget_seconds + 900))
    return db.exec(
        "UPDATE runs SET status = 'error', error = 'run was cut off before finishing', "
        "finished_at = ? WHERE status = 'running' AND started_at < ?",
        iso(), cutoff,
    )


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


def tick_once(db: DB, llm: LLM, settings: Settings) -> dict:
    started = time.monotonic()
    reaped = reap_stale_runs(db, settings)
    reflected = reflect_if_due(db, llm, settings)
    ran: list[str] = []
    for t in db.due_threads():
        # Only start a run that can finish before the function is killed,
        # counting the turn that may still be in flight when the run's budget
        # expires. The next tick takes whatever is left.
        elapsed = time.monotonic() - started
        if elapsed + settings.run_budget_seconds + TURN_SLACK_SECONDS > settings.function_seconds:
            break
        if run_thread(db, llm, settings, t["id"], "schedule"):
            ran.append(t["id"])
    return {"ran": ran, "reflected": reflected, "reaped": reaped,
            "seconds": round(time.monotonic() - started, 1)}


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
        await asyncio.to_thread(reap_stale_runs, self.db, self.s)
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
        await asyncio.to_thread(reflect_if_due, self.db, self.llm, self.s)
