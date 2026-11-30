"""Research runs as real DBOS workflows (SQLite system database)."""

import os
import threading
import time
from dataclasses import replace

import pytest
from dbos import DBOS, SetWorkflowID

from tars import durable
from tars.db import iso

from .conftest import FakeLLM, text, tool


@pytest.fixture(scope="module")
def worker(tmp_path_factory):
    # TARS_TEST_DBOS_URL runs these on a Postgres system database instead.
    url = os.environ.get("TARS_TEST_DBOS_URL") or (
        f"sqlite:///{tmp_path_factory.mktemp('dbos')}/sys.sqlite")
    from tars.settings import Settings

    durable.start_worker(replace(Settings(), dbos_url=url, worker_concurrency=4))
    yield
    durable.stop_worker()


def _wait(predicate, timeout=15.0):
    end = time.monotonic() + timeout
    while time.monotonic() < end:
        if predicate():
            return True
        time.sleep(0.05)
    return False


def test_queued_run_executes_with_checkpointed_steps(worker, db, use, make_thread):
    t = make_thread()
    use(FakeLLM(turns=[
        [tool("record_finding", kind="deal", title="Altra LP8", item_key="altra-lp8",
              price=99.0, why="fits", score=0.9)],
        [text("One good find.")],
    ]))
    assert durable.Enqueuer().enqueue(t["id"], "manual")
    assert _wait(lambda: db.one("SELECT status FROM runs WHERE thread_id = ? AND status = 'ok'",
                                t["id"]))
    run = db.one("SELECT * FROM runs WHERE thread_id = ?", t["id"])
    assert run["summary"] == "One good find."
    assert db.one("SELECT count(*) n FROM findings WHERE thread_id = ?", t["id"])["n"] == 1
    # start, turn, tool, turn, finish -- each recorded as a step of the workflow
    steps = DBOS.list_workflow_steps(run["id"])
    assert len(steps) == 5


def test_one_run_per_thread_at_a_time(worker, db, use, make_thread):
    t = make_thread()
    gate = threading.Event()

    def slow(_messages):
        gate.wait(10)
        return [text("done")]

    use(FakeLLM(turns=[slow]))
    enq = durable.Enqueuer()
    assert enq.enqueue(t["id"], "manual")
    assert not enq.enqueue(t["id"], "manual")  # deduplicated while queued/running
    gate.set()
    assert _wait(lambda: db.one("SELECT 1 FROM runs WHERE thread_id = ? AND status = 'ok'",
                                t["id"]))
    assert _wait(lambda: enq.enqueue(t["id"], "manual"))  # free again once finished


def test_tick_enqueues_due_threads(worker, db, use, make_thread):
    due = make_thread(title="due")
    later = make_thread(title="later", next_run_at="2999-01-01T00:00:00+00:00")
    use(FakeLLM())
    queued = durable.tick(None, None)
    assert due["id"] in queued and later["id"] not in queued
    assert _wait(lambda: db.one("SELECT 1 FROM runs WHERE thread_id = ? AND status = 'ok'",
                                due["id"]))


class Crash(BaseException):
    """Stands in for the process dying mid-run (not an ordinary error)."""


def test_interrupted_run_resumes_without_redoing_steps(worker, db, use, make_thread):
    t = make_thread()
    crash_once = {"armed": True}

    def second_turn(_messages):
        if crash_once["armed"]:
            crash_once["armed"] = False
            raise Crash
        return [text("Finished after resuming.")]

    llm = use(FakeLLM(turns=[
        [tool("record_finding", kind="deal", title="LP8", item_key="lp8", price=99.0,
              why="fits", score=0.9)],
        second_turn,
        second_turn,
    ]))
    wf_id = f"resume-{t['id']}"
    with pytest.raises(Crash), SetWorkflowID(wf_id):
        durable.research_run(t["id"], "manual")
    assert db.one("SELECT status FROM runs WHERE id = ?", wf_id)["status"] == "running"
    calls_before = len(llm.calls)

    # Recovery replays checkpointed steps from the database and only executes
    # what never finished: the first model turn and the finding are not redone.
    handle = DBOS.recover_workflows([DBOS.executor_id])
    results = {h.get_workflow_id(): h for h in handle}
    run = results[wf_id].get_result()
    assert run["status"] == "ok" and run["summary"] == "Finished after resuming."
    assert len(llm.calls) == calls_before + 1
    assert db.one("SELECT count(*) n FROM findings WHERE thread_id = ?", t["id"])["n"] == 1
    assert db.one("SELECT finished_at FROM runs WHERE id = ?", wf_id)["finished_at"] <= iso()
