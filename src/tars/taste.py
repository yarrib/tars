"""The taste model: tars' running beliefs about what the user wants.

This is the part that makes tars more than a cron job with a prompt. Every
belief is a row in ``prefs`` with:

* a **source**: ``stated`` (you said it) or ``inferred`` (tars guessed it);
* a **confidence** in 0..1 that moves as evidence comes in;
* a **status**: ``active`` (used when researching), ``proposed`` (a guess
  tars wants you to confirm or reject), ``rejected`` (kept so it is never
  re-inferred).

Signals (thumbs up/down, dismissals, purchases, replies, edits) are logged
raw in ``signals``. ``reflect()`` periodically distills them into belief
changes, so a single click never rewrites your profile but a pattern does.
"""

from __future__ import annotations

import json
from typing import Literal

from pydantic import BaseModel, Field

from tars.db import DB, iso, new_id
from tars.llm import LLM
from tars.settings import Settings

# ---------------------------------------------------------------------------
# Reading the model


def relevant_prefs(db: DB, domain: str = "") -> list[dict]:
    domains = {"*", domain} if domain else {"*"}
    qs = ",".join("?" for _ in domains)
    return db.all(
        f"SELECT * FROM prefs WHERE domain IN ({qs}) AND status != 'rejected' "
        "ORDER BY status, confidence DESC",
        *domains,
    )


def rejected_prefs(db: DB, domain: str = "") -> list[dict]:
    domains = {"*", domain} if domain else {"*"}
    qs = ",".join("?" for _ in domains)
    return db.all(
        f"SELECT * FROM prefs WHERE domain IN ({qs}) AND status = 'rejected'", *domains
    )


def render_taste(db: DB, domain: str = "") -> str:
    """Taste model as prompt text, grouped by how sure we are."""
    prefs = relevant_prefs(db, domain)
    stated = [p for p in prefs if p["status"] == "active" and p["source"] == "stated"]
    inferred = [p for p in prefs if p["status"] == "active" and p["source"] == "inferred"]
    proposed = [p for p in prefs if p["status"] == "proposed"]
    rejected = rejected_prefs(db, domain)

    def lines(rows: list[dict], show_conf: bool = True) -> str:
        if not rows:
            return "  (none)"
        out = []
        for p in rows:
            conf = f", {p['confidence']:.2f}" if show_conf else ""
            out.append(f"  - [{p['id']}] ({p['domain']}{conf}) {p['statement']}")
        return "\n".join(out)

    return (
        "Stated by the user (treat as hard requirements unless they conflict):\n"
        f"{lines(stated, show_conf=False)}\n"
        "Inferred and accepted (strong defaults; weight by confidence):\n"
        f"{lines(inferred)}\n"
        "Unconfirmed hypotheses (lean on lightly; look for evidence either way):\n"
        f"{lines(proposed)}\n"
        "Rejected by the user (never assume these; do not re-propose them):\n"
        f"{lines(rejected, show_conf=False)}"
    )


def feedback_digest(db: DB, domain: str = "", thread_id: str | None = None, limit: int = 30) -> str:
    """Recent reactions to findings, the rawest evidence of taste."""
    rows = db.all(
        "SELECT f.title, f.merchant, f.price, f.currency, f.feedback, f.feedback_note, "
        "t.domain, t.id AS thread_id FROM findings f JOIN threads t ON t.id = f.thread_id "
        "WHERE f.feedback IS NOT NULL AND (t.domain = ? OR t.id = ?) "
        "ORDER BY f.updated_at DESC LIMIT ?",
        domain,
        thread_id or "",
        limit,
    )
    if not rows:
        return "  (no reactions yet)"
    out = []
    for r in rows:
        price = f" @ {r['price']} {r['currency'] or ''}".rstrip() if r["price"] is not None else ""
        note = f' -- "{r["feedback_note"]}"' if r["feedback_note"] else ""
        out.append(f"  - {r['feedback'].upper()}: {r['title']}{price} ({r['merchant'] or '?'}){note}")
    return "\n".join(out)


# ---------------------------------------------------------------------------
# Writing the model


def add_pref(
    db: DB,
    statement: str,
    *,
    source: Literal["stated", "inferred"],
    confidence: float,
    domain: str = "*",
    evidence: str = "",
    thread_id: str | None = None,
    settings: Settings | None = None,
) -> dict:
    settings = settings or Settings()
    if source == "stated":
        status = "active"
    else:
        status = "active" if confidence >= settings.auto_accept_confidence else "proposed"
    dup = db.one(
        "SELECT * FROM prefs WHERE lower(statement) = lower(?) AND domain = ?", statement, domain
    )
    if dup:
        if dup["status"] == "rejected" and source == "inferred":
            return dup  # the user said no; don't sneak it back in
        db.update(
            "prefs",
            dup["id"],
            {"confidence": max(dup["confidence"], confidence), "updated_at": iso()},
        )
        return db.one("SELECT * FROM prefs WHERE id = ?", dup["id"])
    ts = iso()
    return db.insert(
        "prefs",
        {
            "id": new_id("p"),
            "domain": domain or "*",
            "statement": statement.strip(),
            "source": source,
            "confidence": round(min(max(confidence, 0.0), 1.0), 2),
            "status": status,
            "evidence": evidence,
            "thread_id": thread_id,
            "created_at": ts,
            "updated_at": ts,
        },
    )


def confirm_pref(db: DB, pref_id: str) -> None:
    db.update(
        "prefs", pref_id, {"status": "active", "confidence": 1.0, "updated_at": iso()}
    )
    db.add_signal("pref_confirm", {"pref_id": pref_id})


def reject_pref(db: DB, pref_id: str, note: str = "") -> None:
    db.update("prefs", pref_id, {"status": "rejected", "updated_at": iso()})
    db.add_signal("pref_reject", {"pref_id": pref_id, "note": note})


def edit_pref(db: DB, pref_id: str, statement: str) -> None:
    old = db.one("SELECT statement FROM prefs WHERE id = ?", pref_id)
    db.update(
        "prefs",
        pref_id,
        {
            "statement": statement,
            "source": "stated",
            "status": "active",
            "confidence": 1.0,
            "updated_at": iso(),
        },
    )
    db.add_signal("pref_edit", {"pref_id": pref_id, "old": old and old["statement"], "new": statement})


# ---------------------------------------------------------------------------
# Reflection: signals -> belief updates


class PrefChange(BaseModel):
    action: Literal["add", "strengthen", "weaken", "retire"]
    pref_id: str | None = Field(
        default=None, description="Existing pref id for strengthen/weaken/retire."
    )
    domain: str = Field(default="*", description="'*' if it applies across all shopping.")
    statement: str = Field(
        default="",
        description="For add: a concrete, testable preference, e.g. 'Prefers wide toe box "
        "running shoes; avoids narrow European lasts'.",
    )
    confidence: float = Field(description="New confidence 0..1.")
    evidence: str = Field(description="Which signals support this, briefly.")


class Reflection(BaseModel):
    changes: list[PrefChange]


REFLECT_SYSTEM = """\
You maintain a taste model for one person: beliefs about what they want when \
they shop and plan projects. You are given the current beliefs and a batch of \
new raw signals (reactions to recommendations, replies, edits).

Infer underlying desires, not surface facts. "Thumbs down on three $180+ \
shoes, thumbs up on a $95 one" suggests a price ceiling; "dismissed every \
pick from one marketplace" suggests distrust of that seller. Prefer a few \
well-supported changes over many speculative ones. One signal alone rarely \
justifies confidence above 0.6. Never re-add a belief the user rejected. If \
the signals do not support any change, return an empty list."""


def reflect(db: DB, llm: LLM, settings: Settings, max_signals: int = 60) -> list[PrefChange]:
    signals = db.all(
        "SELECT * FROM signals WHERE reflected = 0 ORDER BY created_at LIMIT ?", max_signals
    )
    if not signals:
        return []

    lines = []
    for s in signals:
        p = json.loads(s["payload"])
        lines.append(f"- {s['created_at']} {s['kind']}: {json.dumps(p, ensure_ascii=False)}")

    domains = {
        r["domain"]
        for r in db.all("SELECT DISTINCT domain FROM threads WHERE domain != ''")
    }
    taste = "\n\n".join(f"## {d}\n{render_taste(db, d)}" for d in sorted(domains)) or render_taste(db)

    prompt = f"# Current beliefs\n{taste}\n\n# New signals\n" + "\n".join(lines)
    out = llm.structured(system=REFLECT_SYSTEM, prompt=prompt, schema=Reflection)
    apply_changes(db, out.changes, settings)

    ids = [s["id"] for s in signals]
    db.exec(
        f"UPDATE signals SET reflected = 1 WHERE id IN ({','.join('?' for _ in ids)})", *ids
    )
    return out.changes


def apply_changes(db: DB, changes: list[PrefChange], settings: Settings) -> None:
    for c in changes:
        existing = (
            db.one("SELECT * FROM prefs WHERE id = ?", c.pref_id) if c.pref_id else None
        )
        if c.action == "add":
            if c.statement:
                add_pref(
                    db,
                    c.statement,
                    source="inferred",
                    confidence=c.confidence,
                    domain=c.domain,
                    evidence=c.evidence,
                    settings=settings,
                )
            continue
        if not existing or existing["status"] == "rejected":
            continue
        if c.action == "retire":
            if existing["source"] == "stated":
                continue  # only the user retires what the user said
            # Demote to a hypothesis rather than delete: the user gets to
            # see the doubt and settle it.
            db.update(
                "prefs",
                existing["id"],
                {
                    "status": "proposed",
                    "confidence": min(c.confidence, 0.3),
                    "evidence": c.evidence,
                    "updated_at": iso(),
                },
            )
            continue
        fields: dict = {"confidence": round(min(max(c.confidence, 0.0), 1.0), 2),
                        "evidence": c.evidence, "updated_at": iso()}
        if existing["source"] == "inferred":
            # Inferred beliefs graduate or fall back based on confidence;
            # stated ones stay active -- only the user retires those.
            fields["status"] = (
                "active" if fields["confidence"] >= settings.auto_accept_confidence else "proposed"
            )
        db.update("prefs", existing["id"], fields)
