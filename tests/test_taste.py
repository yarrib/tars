from tars import taste
from tars.taste import PrefChange, Reflection

from .conftest import FakeLLM


def test_inferred_pref_is_proposed_below_threshold(db, settings):
    p = taste.add_pref(db, "Prefers wide toe box", source="inferred", confidence=0.5,
                       domain="footwear", settings=settings)
    assert p["status"] == "proposed"
    q = taste.add_pref(db, "Wears size 10.5", source="inferred", confidence=0.9,
                       domain="footwear", settings=settings)
    assert q["status"] == "active"


def test_stated_pref_is_active(db, settings):
    p = taste.add_pref(db, "No leather", source="stated", confidence=1.0, settings=settings)
    assert p["status"] == "active" and p["domain"] == "*"


def test_rejected_pref_is_never_reinferred(db, settings):
    p = taste.add_pref(db, "Likes bright colors", source="inferred", confidence=0.5,
                       domain="footwear", settings=settings)
    taste.reject_pref(db, p["id"])
    again = taste.add_pref(db, "likes bright colors", source="inferred", confidence=0.95,
                           domain="footwear", settings=settings)
    assert again["status"] == "rejected"
    assert "Rejected by the user" in taste.render_taste(db, "footwear")
    assert "Likes bright colors" in taste.render_taste(db, "footwear").split("Rejected")[1]


def test_render_groups_by_certainty(db, settings):
    taste.add_pref(db, "Budget under $120", source="stated", confidence=1, domain="footwear")
    taste.add_pref(db, "Trusts REI", source="inferred", confidence=0.85, domain="*")
    taste.add_pref(db, "Avoids max-cushion shoes", source="inferred", confidence=0.4,
                   domain="footwear")
    taste.add_pref(db, "Cherry wood", source="stated", confidence=1, domain="woodworking")
    out = taste.render_taste(db, "footwear")
    stated, rest = out.split("Inferred and accepted")
    assert "Budget under $120" in stated
    inferred, rest = rest.split("Unconfirmed hypotheses")
    assert "Trusts REI" in inferred
    assert "Avoids max-cushion" in rest
    assert "Cherry wood" not in out  # other domain


def test_reflect_applies_changes_and_marks_signals(db, settings):
    p = taste.add_pref(db, "Avoids max-cushion shoes", source="inferred", confidence=0.5,
                       domain="footwear", settings=settings)
    db.add_signal("feedback", {"reaction": "down", "title": "Hoka Bondi 9"})
    db.add_signal("feedback", {"reaction": "down", "title": "Asics Gel-Nimbus"})
    llm = FakeLLM(structured_out={"Reflection": Reflection(changes=[
        PrefChange(action="strengthen", pref_id=p["id"], confidence=0.85, evidence="2 downs"),
        PrefChange(action="add", domain="footwear", statement="Price ceiling around $130",
                   confidence=0.55, evidence="downs were all $160+"),
    ])})
    changes = taste.reflect(db, llm, settings)
    assert len(changes) == 2
    assert db.one("SELECT * FROM prefs WHERE id = ?", p["id"])["status"] == "active"
    assert db.one("SELECT * FROM prefs WHERE statement LIKE 'Price ceiling%'")["status"] == "proposed"
    assert db.one("SELECT count(*) n FROM signals WHERE reflected = 0")["n"] == 0
    assert "Hoka Bondi 9" in llm.structured_calls[0]["prompt"]
    # nothing new -> no call
    assert taste.reflect(db, llm, settings) == []
    assert len(llm.structured_calls) == 1


def test_reflect_cannot_retire_stated_or_touch_rejected(db, settings):
    s = taste.add_pref(db, "Size 10.5", source="stated", confidence=1, domain="footwear")
    r = taste.add_pref(db, "Likes neon", source="inferred", confidence=0.5, domain="footwear")
    taste.reject_pref(db, r["id"])
    taste.apply_changes(db, [
        PrefChange(action="retire", pref_id=s["id"], confidence=0.1, evidence="x"),
        PrefChange(action="strengthen", pref_id=r["id"], confidence=0.99, evidence="x"),
    ], settings)
    assert db.one("SELECT status FROM prefs WHERE id=?", s["id"])["status"] == "active"
    assert db.one("SELECT status FROM prefs WHERE id=?", r["id"])["status"] == "rejected"


def test_edit_makes_pref_stated(db, settings):
    p = taste.add_pref(db, "Likes grey", source="inferred", confidence=0.4, settings=settings)
    taste.edit_pref(db, p["id"], "Likes grey or black, never white")
    row = db.one("SELECT * FROM prefs WHERE id=?", p["id"])
    assert row["source"] == "stated" and row["status"] == "active"
