"""HTTP API + static PWA host."""

from __future__ import annotations

import asyncio
import hmac
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Literal

from fastapi import APIRouter, Depends, FastAPI, HTTPException, Request
from fastapi.responses import FileResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel

from tars import taste
from tars.agent import run_thread
from tars.db import DB, iso, new_id, now
from tars.intake import run_intake
from tars.llm import LLM, LazyLLM
from tars.scheduler import Scheduler, tick_once
from tars.settings import Settings

WEB_DIR = Path(__file__).parent / "web"


class NewThread(BaseModel):
    request: str


class ThreadPatch(BaseModel):
    title: str | None = None
    status: Literal["active", "paused", "done"] | None = None
    cadence_hours: float | None = None


class NewMessage(BaseModel):
    body: str


class Feedback(BaseModel):
    feedback: Literal["up", "down", "dismissed", "saved", "bought"] | None
    note: str = ""


class NewPref(BaseModel):
    statement: str
    domain: str = "*"


class PrefPatch(BaseModel):
    statement: str


class RejectBody(BaseModel):
    note: str = ""


def create_app(
    settings: Settings | None = None,
    db: DB | None = None,
    llm: LLM | None = None,
    run_scheduler: bool | None = None,
) -> FastAPI:
    """Build the app.

    Long-lived process (``tars serve``): a background scheduler runs threads.
    Serverless (Vercel): no background work survives a response, so cron
    calls ``/api/cron/tick`` and "look now" runs inside its own request.
    """
    settings = settings or Settings.from_env()
    db = db or DB(settings.database_url)
    llm = llm or LazyLLM(settings)
    if run_scheduler is None:
        run_scheduler = not settings.serverless
    sched = Scheduler(db, llm, settings)

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        if run_scheduler:
            sched.start()
        yield
        await sched.stop()

    app = FastAPI(title="tars", lifespan=lifespan)
    app.state.db, app.state.scheduler = db, sched

    def auth(request: Request) -> None:
        if not settings.token:
            return
        header = request.headers.get("authorization", "")
        if not hmac.compare_digest(header, f"Bearer {settings.token}"):
            raise HTTPException(401, "bad token")

    def get_thread(thread_id: str) -> dict:
        t = db.thread(thread_id)
        if not t:
            raise HTTPException(404, "no such thread")
        return t

    def kick(thread_id: str, trigger: str) -> None:
        if run_scheduler:
            sched.launch(thread_id, trigger)
        else:
            # Serverless: due now; the client asks for /run, cron is the backstop.
            db.update_thread(thread_id, next_run_at=iso())

    def running_ids() -> list[str]:
        rows = db.all("SELECT id FROM threads WHERE claimed_until > ?", iso())
        return sorted({r["id"] for r in rows} | sched.in_flight)

    api = APIRouter(dependencies=[Depends(auth)])

    # -- inbox ---------------------------------------------------------------

    @api.get("/inbox")
    def inbox() -> dict:
        today = iso()
        must_act = db.all(
            "SELECT f.*, t.title AS thread_title FROM findings f JOIN threads t ON t.id = f.thread_id "
            "WHERE f.must_act = 1 AND f.feedback IS NULL AND (f.expires_at IS NULL OR f.expires_at >= ?) "
            "ORDER BY f.created_at DESC",
            today[:10],
        )
        fresh = db.all(
            "SELECT f.*, t.title AS thread_title FROM findings f JOIN threads t ON t.id = f.thread_id "
            "WHERE f.must_act = 0 AND f.feedback IS NULL ORDER BY f.score DESC, f.created_at DESC "
            "LIMIT 60"
        )
        questions = db.all(
            "SELECT m.*, t.title AS thread_title FROM messages m JOIN threads t ON t.id = m.thread_id "
            "WHERE m.is_question = 1 AND m.answered = 0 AND t.status = 'active' "
            "ORDER BY m.created_at DESC"
        )
        proposals = db.all(
            "SELECT * FROM prefs WHERE status = 'proposed' ORDER BY confidence DESC LIMIT 10"
        )
        return {"must_act": must_act, "fresh": fresh, "questions": questions,
                "proposals": proposals}

    # -- threads -------------------------------------------------------------

    @api.get("/threads")
    def threads() -> list[dict]:
        return db.all(
            "SELECT t.*, (SELECT count(*) FROM findings f WHERE f.thread_id = t.id "
            "AND f.feedback IS NULL) AS unreviewed FROM threads t "
            "ORDER BY CASE t.status WHEN 'active' THEN 0 WHEN 'paused' THEN 1 ELSE 2 END, "
            "t.updated_at DESC"
        )

    @api.post("/threads")
    async def new_thread(body: NewThread) -> dict:
        if not body.request.strip():
            raise HTTPException(400, "empty request")
        t = await asyncio.to_thread(run_intake, db, llm, settings, body.request.strip())
        kick(t["id"], "manual")
        return t

    @api.get("/threads/{thread_id}")
    def thread_detail(thread_id: str) -> dict:
        t = get_thread(thread_id)
        return {
            "thread": t,
            "running": thread_id in sched.in_flight or db.is_claimed(thread_id),
            "findings": db.all(
                "SELECT * FROM findings WHERE thread_id = ? ORDER BY created_at DESC", thread_id
            ),
            "messages": db.all(
                "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_at", thread_id
            ),
            "runs": db.all(
                "SELECT * FROM runs WHERE thread_id = ? ORDER BY started_at DESC LIMIT 20",
                thread_id,
            ),
            "prefs": taste.relevant_prefs(db, t["domain"]),
        }

    @api.patch("/threads/{thread_id}")
    def patch_thread(thread_id: str, body: ThreadPatch) -> dict:
        t = get_thread(thread_id)
        fields = body.model_dump(exclude_unset=True)
        if "cadence_hours" in fields and fields["cadence_hours"] is not None:
            fields["cadence_hours"] = max(fields["cadence_hours"], settings.min_cadence_hours)
        if fields.get("status") == "active" and t["status"] != "active":
            fields["next_run_at"] = iso()
        if fields.get("status") in ("paused", "done"):
            fields["next_run_at"] = None
        db.update_thread(thread_id, **fields)
        return db.thread(thread_id)

    @api.delete("/threads/{thread_id}")
    def delete_thread(thread_id: str) -> dict:
        get_thread(thread_id)
        db.exec("DELETE FROM threads WHERE id = ?", thread_id)
        return {"ok": True}

    @api.post("/threads/{thread_id}/run")
    async def run_now(thread_id: str) -> dict:
        get_thread(thread_id)
        if run_scheduler:
            return {"started": sched.launch(thread_id, "manual")}
        # Serverless: the run lives as long as this request does.
        run = await asyncio.to_thread(run_thread, db, llm, settings, thread_id, "manual")
        return {"started": run is not None, "run": run}

    @api.post("/threads/{thread_id}/messages")
    def post_message(thread_id: str, body: NewMessage) -> dict:
        t = get_thread(thread_id)
        text = body.body.strip()
        if not text:
            raise HTTPException(400, "empty message")
        open_q = db.one(
            "SELECT * FROM messages WHERE thread_id = ? AND is_question = 1 AND answered = 0 "
            "ORDER BY created_at DESC LIMIT 1",
            thread_id,
        )
        msg = db.insert("messages", {
            "id": new_id("m"), "thread_id": thread_id, "role": "user", "body": text,
            "is_question": 0, "answered": 0, "created_at": iso(),
        })
        if open_q:
            db.update("messages", open_q["id"], {"answered": 1})
        db.add_signal(
            "reply",
            {"thread": t["title"], "domain": t["domain"],
             "question": open_q["body"] if open_q else None, "reply": text},
            thread_id=thread_id,
        )
        if t["status"] == "active":
            kick(thread_id, "reply")
        return msg

    # -- findings ------------------------------------------------------------

    @api.post("/findings/{finding_id}/feedback")
    def feedback(finding_id: str, body: Feedback) -> dict:
        f = db.one("SELECT * FROM findings WHERE id = ?", finding_id)
        if not f:
            raise HTTPException(404, "no such finding")
        db.update("findings", finding_id, {
            "feedback": body.feedback, "feedback_note": body.note or None, "updated_at": iso(),
        })
        if body.feedback:
            t = db.thread(f["thread_id"]) or {}
            db.add_signal(
                "feedback",
                {"reaction": body.feedback, "note": body.note, "title": f["title"],
                 "merchant": f["merchant"], "price": f["price"], "currency": f["currency"],
                 "why_tars_picked_it": f["why"], "domain": t.get("domain")},
                thread_id=f["thread_id"], finding_id=finding_id,
            )
        return db.one("SELECT * FROM findings WHERE id = ?", finding_id)

    # -- taste model -----------------------------------------------------------

    @api.get("/prefs")
    def prefs() -> list[dict]:
        return db.all(
            "SELECT * FROM prefs ORDER BY CASE status WHEN 'proposed' THEN 0 "
            "WHEN 'active' THEN 1 ELSE 2 END, domain, confidence DESC"
        )

    @api.post("/prefs")
    def add_pref(body: NewPref) -> dict:
        return taste.add_pref(
            db, body.statement, source="stated", confidence=1.0,
            domain=body.domain.strip().lower() or "*", evidence="Added by user",
            settings=settings,
        )

    @api.patch("/prefs/{pref_id}")
    def edit_pref(pref_id: str, body: PrefPatch) -> dict:
        taste.edit_pref(db, pref_id, body.statement)
        return db.one("SELECT * FROM prefs WHERE id = ?", pref_id)

    @api.post("/prefs/{pref_id}/confirm")
    def confirm(pref_id: str) -> dict:
        taste.confirm_pref(db, pref_id)
        return db.one("SELECT * FROM prefs WHERE id = ?", pref_id)

    @api.post("/prefs/{pref_id}/reject")
    def reject(pref_id: str, body: RejectBody | None = None) -> dict:
        taste.reject_pref(db, pref_id, body.note if body else "")
        return db.one("SELECT * FROM prefs WHERE id = ?", pref_id)

    @api.delete("/prefs/{pref_id}")
    def delete_pref(pref_id: str) -> dict:
        db.exec("DELETE FROM prefs WHERE id = ?", pref_id)
        return {"ok": True}

    # -- activity ------------------------------------------------------------

    @api.get("/runs")
    def runs(limit: int = 30) -> list[dict]:
        return db.all(
            "SELECT r.*, t.title AS thread_title FROM runs r JOIN threads t ON t.id = r.thread_id "
            "ORDER BY r.started_at DESC LIMIT ?",
            min(limit, 200),
        )

    @api.get("/status")
    def status() -> dict:
        return {"now": iso(now()), "running": running_ids(), "auth": bool(settings.token),
                "serverless": not run_scheduler}

    app.include_router(api, prefix="/api")

    @app.get("/api/cron/tick")
    async def cron_tick(request: Request) -> dict:
        # Vercel Cron sends `Authorization: Bearer $CRON_SECRET`.
        expected = f"Bearer {settings.cron_secret}"
        if not settings.cron_secret or not hmac.compare_digest(
            request.headers.get("authorization", ""), expected
        ):
            raise HTTPException(401, "bad cron secret")
        return await asyncio.to_thread(tick_once, db, llm, settings)

    @app.get("/healthz")
    def healthz() -> dict:
        return {"ok": True}

    @app.get("/")
    def index() -> FileResponse:
        return FileResponse(WEB_DIR / "index.html")

    @app.get("/sw.js")
    def sw() -> FileResponse:
        # Served from the root so its scope covers the whole app.
        return FileResponse(WEB_DIR / "sw.js", media_type="text/javascript")

    app.mount("/", StaticFiles(directory=WEB_DIR), name="web")
    return app
