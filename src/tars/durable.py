"""Durable execution with DBOS.

* ``research_run`` is a workflow: one research run on one thread. Every model
  turn and tool call is a checkpointed step, so if the worker dies (crash,
  redeploy, scale-down) the run resumes from its last finished step when a
  worker starts again -- no repeated searches, no duplicate findings.
* Runs go through the ``research`` queue: it caps how many run at once, and a
  per-thread deduplication id means a thread is never queued or run twice
  concurrently, however many triggers fire.
* ``tick`` is a cron-scheduled workflow: reflect on new feedback if due, then
  enqueue threads whose next run time has passed.

Two process roles share this module:

* **worker** (``start_worker``): launches DBOS, which recovers interrupted
  workflows, polls the queue, and fires the schedule. Runs as a long-lived
  process: ``tars worker``, a Vercel Daemon, or inside ``tars serve``.
* **web on serverless** (``Enqueuer`` with a ``DBOSClient``): only enqueues.
  It needs no background threads, so it is safe in a function that freezes
  after each response.
"""

from __future__ import annotations

import logging
from datetime import datetime
from typing import Any

from dbos import DBOS, DBOSClient, DBOSConfig, SetEnqueueOptions

# Not re-exported at the top level as of dbos 3.7 (pinned <4 in pyproject).
from dbos._error import DBOSQueueDeduplicatedError

from tars import agent, runtime
from tars.scheduling import due_thread_ids, reflect_if_due
from tars.settings import Settings

log = logging.getLogger(__name__)

QUEUE = "research"
RUN_WORKFLOW = "research_run"
TICK_SCHEDULE = "tick"


# -- steps -------------------------------------------------------------------
# A model call is retried on failure (transient API errors); database
# operations are not, so a real bug surfaces instead of looping.


@DBOS.step(retries_allowed=True, max_attempts=3, interval_seconds=5.0, backoff_rate=3.0)
def llm_step(op: str, *args: Any) -> Any:
    return agent.OPS[op](*args)


@DBOS.step()
def db_step(op: str, *args: Any) -> Any:
    return agent.OPS[op](*args)


def _durable_step(op: str, *args: Any) -> Any:
    return llm_step(op, *args) if op == "turn" else db_step(op, *args)


@DBOS.step()
def reflect_step() -> bool:
    return reflect_if_due(runtime.db(), runtime.llm(), runtime.settings())


@DBOS.step()
def due_step() -> list[str]:
    return due_thread_ids(runtime.db())


# -- workflows ---------------------------------------------------------------


@DBOS.workflow(name=RUN_WORKFLOW)
def research_run(thread_id: str, trigger: str) -> dict:
    # The workflow id doubles as the run id, so a resumed run keeps its row.
    return agent.research_loop(thread_id, trigger, DBOS.workflow_id, step=_durable_step)


@DBOS.workflow(name="tick")
def tick(scheduled_at: datetime, context: Any) -> list[str]:
    reflect_step()
    queued = []
    for thread_id in due_step():
        if enqueue_in_process(thread_id, "schedule"):
            queued.append(thread_id)
    return queued


# -- enqueueing --------------------------------------------------------------


def dedup_id(thread_id: str) -> str:
    return f"thread:{thread_id}"


def enqueue_in_process(thread_id: str, trigger: str) -> bool:
    """Enqueue from a process where DBOS is launched. False if already queued."""
    try:
        with SetEnqueueOptions(deduplication_id=dedup_id(thread_id)):
            DBOS.enqueue_workflow(QUEUE, research_run, thread_id, trigger)
        return True
    except DBOSQueueDeduplicatedError:
        return False


class Enqueuer:
    """How the web app asks for a run, whichever process shape it's in."""

    def __init__(self, client: DBOSClient | None = None):
        self.client = client

    def enqueue(self, thread_id: str, trigger: str) -> bool:
        if self.client is None:
            return enqueue_in_process(thread_id, trigger)
        try:
            self.client.enqueue(
                {"workflow_name": RUN_WORKFLOW, "queue_name": QUEUE,
                 "deduplication_id": dedup_id(thread_id)},
                thread_id, trigger,
            )
            return True
        except DBOSQueueDeduplicatedError:
            return False


# -- process roles -------------------------------------------------------------


def dbos_config(settings: Settings) -> DBOSConfig:
    return {"name": "tars", "system_database_url": settings.dbos_url}


def start_worker(settings: Settings) -> None:
    """Launch DBOS in this process: recover, poll the queue, fire the schedule.

    ``runtime.configure`` must have been called first.
    """
    DBOS(config=dbos_config(settings))
    DBOS.launch()
    DBOS.register_queue(
        QUEUE, worker_concurrency=settings.worker_concurrency, on_conflict="always_update"
    )
    existing = DBOS.get_schedule(TICK_SCHEDULE)
    if existing is None or existing.get("schedule") != settings.tick_cron:
        if existing is not None:
            DBOS.delete_schedule(TICK_SCHEDULE)
        DBOS.create_schedule(
            schedule_name=TICK_SCHEDULE, workflow_fn=tick, schedule=settings.tick_cron
        )
    log.info("tars worker running (queue=%s, concurrency=%d, tick=%s)",
             QUEUE, settings.worker_concurrency, settings.tick_cron)


def stop_worker() -> None:
    DBOS.destroy()


def client_enqueuer(settings: Settings) -> Enqueuer:
    # lazy: connect on first enqueue, not at cold start.
    return Enqueuer(DBOSClient(system_database_url=settings.dbos_url, lazy=True))
