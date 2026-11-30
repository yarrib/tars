from tars import taste
from tars.agent import run_thread

from .conftest import FakeLLM, text, tool


def test_run_records_findings_and_schedules(db, settings, make_thread):
    t = make_thread()
    llm = FakeLLM(turns=[
        [text("Looking."), tool("record_finding", kind="deal", title="Altra Lone Peak 8",
                                 url="https://rei.com/x", merchant="REI", price=99.0,
                                 currency="USD", item_key="Altra-Lone-Peak-8-Mens",
                                 why="Wide toe box [p_1]", score=0.9)],
        [tool("update_thread", notes="Checked REI, Running Warehouse."),
         tool("schedule", hours=1, reason="sale ends soon")],
        [text("Found one strong deal.")],
    ])
    run = run_thread(db, llm, settings, t["id"], "schedule")
    assert run["status"] == "ok"
    assert run["summary"] == "Found one strong deal."
    assert run["input_tokens"] == 300
    f = db.all("SELECT * FROM findings")
    assert len(f) == 1 and f[0]["item_key"] == "altra-lone-peak-8-mens"
    assert db.price_history("altra-lone-peak-8-mens")[0]["price"] == 99.0
    th = db.thread(t["id"])
    assert th["notes"].startswith("Checked REI")
    # watch cadence floor (4h) applies even though the agent asked for 1h
    assert th["next_run_at"] > db.one("SELECT started_at FROM runs")["started_at"]


def test_context_includes_taste_feedback_and_history(db, settings, make_thread):
    t = make_thread()
    taste.add_pref(db, "Wears 10.5 wide", source="stated", confidence=1, domain="footwear")
    db.add_finding(thread_id=t["id"], kind="deal", title="Hoka Bondi", price=165.0,
                   currency="USD", item_key="hoka-bondi-9", feedback="down",
                   feedback_note="too squishy")
    llm = FakeLLM(turns=[[text("nothing new")]])
    run_thread(db, llm, settings, t["id"])
    ctx = llm.calls[0]["messages"][0]["content"]
    assert "Wears 10.5 wide" in ctx
    assert "DOWN: Hoka Bondi" in ctx and "too squishy" in ctx
    assert "find me good shoe deals" in ctx
    # system prompt is cacheable and web tools are present
    assert llm.calls[0]["system"][0]["cache_control"] == {"type": "ephemeral"}
    names = {x["name"] for x in llm.calls[0]["tools"]}
    assert {"web_search", "web_fetch", "record_finding", "ask_user"} <= names


def _record(**kw):
    base = {"kind": "deal", "title": "Altra Lone Peak 8", "item_key": "altra-lp8", "why": "fits",
                "score": 0.8, "price": 120.0, "currency": "USD"}
    return tool("record_finding", **{**base, **kw})


def _results(llm, call_index):
    return [b["content"] for b in llm.calls[call_index]["messages"][-1]["content"]]


def test_dedupe_and_price_drop(db, settings, make_thread):
    t = make_thread()
    llm = FakeLLM(turns=[[_record()], [text("ok")]])
    run_thread(db, llm, settings, t["id"])
    llm = FakeLLM(turns=[[_record(), _record(price=130.0), _record(price=99.0)], [text("ok")]])
    run_thread(db, llm, settings, t["id"])
    same, rose, drop = _results(llm, 1)
    assert same.startswith("Not recorded") and "already reported" in same
    assert "rose" in rose
    assert "down from 120" in drop
    assert [h["price"] for h in db.price_history("altra-lp8")] == [99.0, 130.0, 120.0]
    assert db.one("SELECT count(*) n FROM findings")["n"] == 2


def test_disliked_item_needs_big_drop_to_resurface(db, settings, make_thread):
    t = make_thread()
    db.add_finding(thread_id=t["id"], kind="deal", title="X", price=100.0, item_key="x",
                   feedback="down")
    llm = FakeLLM(turns=[[_record(item_key="x", price=95.0), _record(item_key="x", price=80.0)],
                         [text("ok")]])
    run_thread(db, llm, settings, t["id"])
    small, big = _results(llm, 1)
    assert "marked x as down" in small
    assert big.startswith("Recorded")


def test_ask_user_limits_open_questions(db, settings, make_thread):
    t = make_thread()
    llm = FakeLLM(turns=[[tool("ask_user", question="What size?"),
                          tool("ask_user", question="What color?")], [text("ok")]])
    run_thread(db, llm, settings, t["id"])
    first, second = _results(llm, 1)
    assert first.startswith("Asked") and second.startswith("Not asked")
    assert db.one("SELECT count(*) n FROM messages WHERE is_question = 1")["n"] == 1


def test_propose_preference_respects_rejection(db, settings, make_thread):
    t = make_thread()
    p = taste.add_pref(db, "Likes neon", source="inferred", confidence=0.4, domain="footwear")
    taste.reject_pref(db, p["id"])
    llm = FakeLLM(turns=[[tool("propose_preference", statement="likes neon", confidence=0.9,
                               evidence="x"),
                          tool("propose_preference", statement="Prefers zero-drop",
                               confidence=0.6, evidence="liked 2 Altras")], [text("ok")]])
    run_thread(db, llm, settings, t["id"])
    rej, ok = _results(llm, 1)
    assert "rejected" in rej
    assert "proposed" in ok


def test_project_mark_done_and_wait(db, settings, make_thread):
    t = make_thread(kind="project", cadence_hours=None, title="Dining bench", domain="woodworking")
    llm = FakeLLM(turns=[[tool("schedule", hours=None, reason="waiting on dimensions")],
                         [text("ok")]])
    run_thread(db, llm, settings, t["id"])
    assert db.thread(t["id"])["next_run_at"] is None
    llm = FakeLLM(turns=[[tool("schedule", mark_done=True, reason="plan complete")], [text("ok")]])
    run_thread(db, llm, settings, t["id"])
    assert db.thread(t["id"])["status"] == "done"


def test_tool_errors_are_reported_not_raised(db, settings, make_thread):
    t = make_thread()
    llm = FakeLLM(turns=[[tool("nope"), tool("record_finding", title="missing kind")],
                         [text("ok")]])
    run = run_thread(db, llm, settings, t["id"])
    assert run["status"] == "ok"
    blocks = llm.calls[1]["messages"][-1]["content"]
    assert all(b["is_error"] for b in blocks)


def test_llm_crash_marks_error_and_backs_off(db, settings, make_thread):
    t = make_thread()

    class Boom(FakeLLM):
        def turn(self, **kw):
            raise RuntimeError("api down")

    run = run_thread(db, Boom(), settings, t["id"])
    assert run["status"] == "error" and "api down" in run["error"]
    assert db.thread(t["id"])["next_run_at"] is not None


def test_turn_limit(db, settings, make_thread):
    t = make_thread()
    loop = [lambda m: [tool("get_price_history", item_key="x")]] * 50
    run = run_thread(db, FakeLLM(turns=loop), settings, t["id"])
    assert run["status"] == "ok"
    assert db.one("SELECT count(*) n FROM runs")["n"] == 1
