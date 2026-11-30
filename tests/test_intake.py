from tars.intake import InferredPref, Intake, run_intake

from .conftest import FakeLLM


def _intake(**kw):
    base = {"title": "Trail shoe deals", "kind": "watch", "domain": "Footwear",
                "goal": "Comfortable trail shoes under $130", "cadence_hours": 1.0,
                "stated_prefs": ["Trail running shoes"],
                "inferred_prefs": [InferredPref(statement="Wants reputable merchants",
                                             confidence=0.85, why="said 'good deals'"),
                                InferredPref(statement="Men's sizing", confidence=0.5, why="?")],
                "questions": ["What size?", "Any brands you love?", "Third?"],
                "plan": "- [ ] check REI"}
    return Intake(**{**base, **kw})


def test_intake_creates_thread_prefs_and_questions(db, settings):
    llm = FakeLLM(structured_out={"Intake": _intake()})
    t = run_intake(db, llm, settings, "find me some good trail shoe deals")
    assert t["kind"] == "watch" and t["domain"] == "footwear"
    assert t["cadence_hours"] == 4.0  # clamped to the floor
    assert t["next_run_at"] is not None
    prefs = {p["statement"]: p for p in db.all("SELECT * FROM prefs")}
    assert prefs["Trail running shoes"]["source"] == "stated"
    assert prefs["Wants reputable merchants"]["status"] == "active"
    assert prefs["Men's sizing"]["status"] == "proposed"
    qs = db.all("SELECT * FROM messages WHERE is_question = 1")
    assert len(qs) == 2  # capped


def test_project_has_no_cadence(db, settings):
    llm = FakeLLM(structured_out={"Intake": _intake(kind="project", cadence_hours=24,
                                                    domain="woodworking")})
    t = run_intake(db, llm, settings, "help me plan a built-in dining bench with storage")
    assert t["cadence_hours"] is None
