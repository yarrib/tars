import asyncio
from datetime import timedelta

from tars.db import iso, now
from tars.scheduler import Scheduler
from tars.taste import Reflection

from .conftest import FakeLLM, text


def test_tick_runs_due_threads_once(db, settings, make_thread):
    due = make_thread()
    later = make_thread(title="later")
    db.update_thread(later["id"], next_run_at=iso(now() + timedelta(hours=5)))
    paused = make_thread(title="paused", status="paused")
    llm = FakeLLM(turns=[[text("a")], [text("b")]])

    async def go():
        s = Scheduler(db, llm, settings)
        await s.tick()
        await s.tick()  # in-flight guard: no double launch
        while s.in_flight:
            await asyncio.sleep(0.01)

    asyncio.run(go())
    runs = db.all("SELECT thread_id FROM runs")
    assert [r["thread_id"] for r in runs] == [due["id"]]
    assert paused["id"] not in {r["thread_id"] for r in runs}


def test_reflect_waits_for_enough_signals(db, settings):
    llm = FakeLLM(structured_out={"Reflection": Reflection(changes=[])})
    s = Scheduler(db, llm, settings)
    db.add_signal("feedback", {"reaction": "up"})
    asyncio.run(s.maybe_reflect())
    assert llm.structured_calls == []
    for _ in range(4):
        db.add_signal("feedback", {"reaction": "up"})
    asyncio.run(s.maybe_reflect())
    assert len(llm.structured_calls) == 1
