"""Intake: turn a one-line ask into a thread tars can work on.

"Find me good shoe deals" is under-specified on purpose -- people don't
write specs. Intake reads it against the existing taste model and decides
what kind of work it is, how often to look, what the user plainly said,
what they probably meant, and the (at most two) questions worth asking.
"""

from __future__ import annotations

from typing import Literal

from pydantic import BaseModel, Field

from tars import taste
from tars.db import DB, iso, new_id
from tars.llm import LLM
from tars.settings import Settings


class InferredPref(BaseModel):
    statement: str
    confidence: float = Field(description="0..1; how likely this is what they meant.")
    why: str


class Intake(BaseModel):
    title: str = Field(description="Short label, 2-6 words.")
    kind: Literal["watch", "project"] = Field(
        description="watch = ongoing monitoring (deals, restocks, price drops); "
        "project = finite homework with a deliverable (plan, comparison, shopping list)."
    )
    domain: str = Field(
        description="Lowercase single word or short slug for the taste area, e.g. "
        "'footwear', 'woodworking', 'kitchen'. Reuse an existing domain when it fits."
    )
    goal: str = Field(description="One or two sentences: what 'done' or 'a great find' means.")
    cadence_hours: float | None = Field(
        description="For watch: how often to look, in hours (deals: 12-48). For project: null."
    )
    stated_prefs: list[str] = Field(
        description="Preferences the user explicitly said in this request. Empty if none."
    )
    inferred_prefs: list[InferredPref] = Field(
        description="What they probably want but didn't say. Max 5, specific and testable."
    )
    questions: list[str] = Field(
        description="0-2 questions whose answers would most change the research. "
        "Skip anything you can reasonably infer or find out."
    )
    plan: str = Field(description="Markdown checklist of the research approach.")


INTAKE_SYSTEM = """\
You are the intake step for tars, a research worker that shops and does \
project homework for one person over days or weeks. You read a short request \
and set up the thread. The real skill is inferring what the person desires \
from little text plus what is already known about their taste. Be concrete. \
Don't ask questions you could answer by researching or by reading the taste \
model."""


def run_intake(db: DB, llm: LLM, settings: Settings, request: str) -> dict:
    domains = [r["domain"] for r in db.all("SELECT DISTINCT domain FROM threads WHERE domain != ''")]
    prompt = (
        f"# Request\n{request}\n\n"
        f"# Existing taste domains\n{', '.join(domains) or '(none yet)'}\n\n"
        f"# Taste model (global)\n{taste.render_taste(db)}\n"
    )
    for d in domains:
        prompt += f"\n## {d}\n{taste.render_taste(db, d)}\n"

    out = llm.structured(system=INTAKE_SYSTEM, prompt=prompt, schema=Intake)
    return create_from_intake(db, settings, request, out)


def create_from_intake(db: DB, settings: Settings, request: str, out: Intake) -> dict:
    cadence = None
    if out.kind == "watch":
        cadence = max(out.cadence_hours or 24.0, settings.min_cadence_hours)

    thread = db.create_thread(
        title=out.title,
        kind=out.kind,
        brief=request,
        domain=out.domain.strip().lower(),
        goal=out.goal,
        plan=out.plan,
        cadence_hours=cadence,
    )
    for s in out.stated_prefs:
        taste.add_pref(
            db, s, source="stated", confidence=1.0, domain=thread["domain"],
            evidence="Said in request", thread_id=thread["id"], settings=settings,
        )
    for p in out.inferred_prefs:
        taste.add_pref(
            db, p.statement, source="inferred", confidence=p.confidence,
            domain=thread["domain"], evidence=p.why, thread_id=thread["id"], settings=settings,
        )
    db.insert("messages", {
        "id": new_id("m"), "thread_id": thread["id"], "role": "user",
        "body": request, "is_question": 0, "answered": 0, "created_at": iso(),
    })
    for q in out.questions[:2]:
        db.insert("messages", {
            "id": new_id("m"), "thread_id": thread["id"], "role": "tars",
            "body": q, "is_question": 1, "answered": 0, "created_at": iso(),
        })
    return db.thread(thread["id"])
