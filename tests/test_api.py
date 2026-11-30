import pytest
from fastapi.testclient import TestClient

from tars.api import create_app
from tars.intake import Intake
from tars.settings import Settings

from .conftest import FakeEnqueuer, FakeLLM


@pytest.fixture
def client(db):
    llm = FakeLLM(structured_out={"Intake": Intake(
        title="Bench", kind="project", domain="woodworking", goal="g", cadence_hours=None,
        stated_prefs=[], inferred_prefs=[], questions=["How wide is the nook?"], plan="- a")})
    app = create_app(Settings(database_url=":memory:"), db=db, llm=llm, enqueuer=FakeEnqueuer())
    with TestClient(app) as c:
        yield c


def test_thread_lifecycle(client, db):
    t = client.post("/api/threads", json={"request": "dining bench with storage"}).json()
    assert t["title"] == "Bench"
    inbox = client.get("/api/inbox").json()
    assert inbox["questions"][0]["body"] == "How wide is the nook?"

    client.post(f"/api/threads/{t['id']}/messages", json={"body": "72 inches"})
    calls = client.app.state.enqueuer.calls
    assert calls == [(t["id"], "manual"), (t["id"], "reply")]
    assert client.post(f"/api/threads/{t['id']}/run").json() == {"queued": True}
    assert client.get("/api/inbox").json()["questions"] == []
    sig = db.one("SELECT * FROM signals WHERE kind = 'reply'")
    assert "72 inches" in sig["payload"] and "How wide" in sig["payload"]

    d = client.get(f"/api/threads/{t['id']}").json()
    assert [m["role"] for m in d["messages"]] == ["user", "tars", "user"]

    assert client.patch(f"/api/threads/{t['id']}", json={"status": "paused"}).json()["next_run_at"] is None
    assert client.delete(f"/api/threads/{t['id']}").json() == {"ok": True}
    assert client.get(f"/api/threads/{t['id']}").status_code == 404


def test_feedback_creates_signal_and_leaves_inbox(client, db, make_thread):
    t = make_thread()
    f = db.add_finding(thread_id=t["id"], kind="deal", title="Shoe", price=90.0, must_act=1)
    assert len(client.get("/api/inbox").json()["must_act"]) == 1
    r = client.post(f"/api/findings/{f['id']}/feedback", json={"feedback": "down", "note": "ugly"})
    assert r.json()["feedback"] == "down"
    assert client.get("/api/inbox").json()["must_act"] == []
    assert db.one("SELECT count(*) n FROM signals WHERE kind='feedback'")["n"] == 1


def test_pref_endpoints(client):
    p = client.post("/api/prefs", json={"statement": "Size 10.5", "domain": "Footwear"}).json()
    assert p["domain"] == "footwear" and p["status"] == "active"
    assert client.post(f"/api/prefs/{p['id']}/reject", json={}).json()["status"] == "rejected"
    assert client.post(f"/api/prefs/{p['id']}/confirm").json()["status"] == "active"
    assert client.patch(f"/api/prefs/{p['id']}", json={"statement": "Size 11"}).json()["statement"] == "Size 11"


def test_auth_required_when_token_set(db):
    app = create_app(Settings(database_url=":memory:", token="s3cret"), db=db, llm=FakeLLM(),
                     enqueuer=FakeEnqueuer())
    with TestClient(app) as c:
        assert c.get("/api/threads").status_code == 401
        assert c.get("/api/threads", headers={"authorization": "Bearer s3cret"}).status_code == 200
        assert c.get("/").status_code == 200  # the shell itself is public
        assert c.get("/sw.js").status_code == 200
