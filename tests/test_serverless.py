"""The Vercel shape: leases, time budgets, cron ticks, in-request runs."""

from dataclasses import replace
from datetime import timedelta

import pytest
from fastapi.testclient import TestClient

from tars.agent import run_thread
from tars.api import create_app
from tars.db import iso, now
from tars.scheduler import reap_stale_runs, tick_once

from .conftest import FakeLLM, text, tool


def test_lease_blocks_concurrent_runs(db, settings, make_thread):
    t = make_thread()
    assert db.claim(t["id"], 60)
    assert not db.claim(t["id"], 60)
    assert db.is_claimed(t["id"])
    assert run_thread(db, FakeLLM(), settings, t["id"]) is None
    assert t["id"] not in {x["id"] for x in db.due_threads()}
    db.release(t["id"])
    assert run_thread(db, FakeLLM(), settings, t["id"])["status"] == "ok"
    assert not db.is_claimed(t["id"])  # released after the run


def test_expired_lease_can_be_reclaimed(db, make_thread):
    t = make_thread()
    db.update_thread(t["id"], claimed_until=iso(now() - timedelta(seconds=1)))
    assert db.claim(t["id"], 60)


def test_time_budget_pauses_and_requeues(db, settings, make_thread):
    t = make_thread()
    s = replace(settings, run_budget_seconds=0)
    llm = FakeLLM(turns=[[tool("get_price_history", item_key="x")]] * 5)
    run = run_thread(db, llm, s, t["id"])
    assert run["status"] == "ok" and "time budget" in run["summary"]
    assert len(llm.calls) == 0
    assert db.thread(t["id"])["next_run_at"] <= iso()


def test_tick_runs_due_threads_and_respects_budget(db, settings, make_thread):
    a, b = make_thread(title="a"), make_thread(title="b")
    out = tick_once(db, FakeLLM(), settings)
    assert sorted(out["ran"]) == sorted([a["id"], b["id"]])
    assert db.due_threads() == []  # both rescheduled into the future
    make_thread(title="c")
    assert tick_once(db, FakeLLM(), replace(settings, function_seconds=0))["ran"] == []


def test_reap_marks_cut_off_runs(db, settings, make_thread):
    t = make_thread()
    db.insert("runs", {"id": "r_old", "thread_id": t["id"], "trigger": "schedule",
                       "status": "running", "started_at": iso(now() - timedelta(days=1))})
    assert reap_stale_runs(db, settings) == 1
    assert db.one("SELECT status FROM runs WHERE id='r_old'")["status"] == "error"


@pytest.fixture
def serverless(db, settings):
    s = replace(settings, serverless=True, cron_secret="cron-s3cret", token="tok")
    llm = FakeLLM(turns=[[text("ran in-request")]] * 10)
    with TestClient(create_app(s, db=db, llm=llm)) as c:
        c.headers["authorization"] = "Bearer tok"
        yield c


def test_cron_tick_requires_secret(serverless, make_thread):
    make_thread()
    assert serverless.get("/api/cron/tick").status_code == 401  # app token isn't enough
    r = serverless.get("/api/cron/tick", headers={"authorization": "Bearer cron-s3cret"})
    assert r.status_code == 200 and len(r.json()["ran"]) == 1


def test_run_now_executes_in_request(serverless, make_thread):
    t = make_thread()
    r = serverless.post(f"/api/threads/{t['id']}/run").json()
    assert r["started"] and r["run"]["summary"] == "ran in-request"
    assert serverless.get("/api/status").json()["serverless"] is True


def test_reply_makes_thread_due(serverless, db, make_thread):
    t = make_thread()
    db.update_thread(t["id"], next_run_at=iso(now() + timedelta(days=1)))
    serverless.post(f"/api/threads/{t['id']}/messages", json={"body": "under $100 please"})
    assert db.thread(t["id"])["next_run_at"] <= iso()
