"""One research run on one thread.

A run is a fresh, bounded agent loop, written as a sequence of named
operations (``OPS``): start, model turn, tool call, finish. ``research_loop``
drives them through a ``step`` function. Called plainly, that's an ordinary
loop; under DBOS (see ``durable.py``) every operation is a checkpointed step,
so a run interrupted by a crash or redeploy resumes from its last finished
step instead of starting over. Continuity between runs does not come
from replaying transcripts; it comes from state tars keeps on purpose: the
thread's plan and notes, findings already reported (and how you reacted),
price history, the conversation, and the taste model. That keeps every run
cheap, inspectable, and immune to a long transcript drifting off course.
"""

from __future__ import annotations

import json
import logging
from collections.abc import Callable
from datetime import timedelta
from typing import Any

from tars import runtime, taste
from tars.db import DB, iso, new_id, now
from tars.llm import web_tools
from tars.settings import Settings

log = logging.getLogger(__name__)

SYSTEM = """\
You are tars, a long-running research worker for one person. You are not a \
chat assistant. Each time you wake up you work one thread: an ongoing watch \
(e.g. deals on shoes that fit their taste) or a finite project (e.g. homework \
for building a built-in dining bench with storage). You research on the live \
web, record what is worth their attention, and go back to sleep.

What matters most is inferring what this person actually wants. The taste \
model you are given is your best evidence; their reactions to past findings \
are the next best. Read between the lines: a request for "good shoe deals" \
from someone who thumbs-down anything flashy and buys the same trail runner \
twice is a request for that shoe, or its true successor, cheaper -- not a \
list of sales.

How to work:
- Start from the thread state. Don't redo research that the notes say is \
done; extend it. Check whether earlier findings are still live when it matters.
- Verify on the merchant's own page before recording a price. Prefer \
reputable merchants. Note size/color availability when it is the constraint.
- Record only what clears the bar. Three excellent findings beat twelve okay \
ones. A watch run that finds nothing new should record nothing and say so.
- Every finding's `why` must tie to this person's taste (cite pref ids like \
[p_ab12]) -- not generic marketing copy.
- `must_act` is rare: only when something is time-limited AND clearly a \
great fit AND the price is genuinely good versus history. Never use it to \
create urgency. Everything else can wait for them to browse.
- For projects, produce real homework: dimensions, materials, cut lists, \
tool needs, cost estimates, code/safety considerations, sources. Keep the \
plan current; record decisions and open questions as findings of kind \
'insight' or 'step'.
- When you notice a pattern in what they like, propose a preference. When an \
answer from them would change the research a lot, ask -- at most one question \
per run, and only if you can't infer or look it up.
- Keep `notes` as your handoff to your future self: what you checked, \
where, what to look at next time, items you are tracking (with item_keys). \
Update notes as you make progress, not only at the end.
- End with a short plain-text summary of what changed this run."""

CUSTOM_TOOLS: list[dict] = [
    {
        "name": "record_finding",
        "description": (
            "Record something worth the user's attention: a deal, a product option, "
            "an insight, or a project step. Duplicates of an already-reported item at the "
            "same price are rejected; a lower price for a tracked item is recorded as a drop."
        ),
        "input_schema": {
            "type": "object",
            "properties": {
                "kind": {"type": "string", "enum": ["deal", "option", "insight", "step"]},
                "title": {"type": "string"},
                "url": {"type": "string"},
                "merchant": {"type": "string"},
                "price": {"type": "number"},
                "currency": {"type": "string", "description": "ISO code, e.g. USD"},
                "item_key": {
                    "type": "string",
                    "description": "Stable product identity: brand-model-variant, lowercase, "
                    "hyphenated, no merchant or size (e.g. 'altra-lone-peak-8-mens'). Reuse "
                    "the same key across runs to build price history.",
                },
                "why": {"type": "string", "description": "Why this fits them; cite pref ids."},
                "tradeoffs": {"type": "string"},
                "score": {"type": "number", "description": "0..1 predicted fit."},
                "must_act": {"type": "boolean"},
                "expires_at": {"type": "string", "description": "ISO date if time-limited."},
            },
            "required": ["kind", "title", "why", "score"],
        },
    },
    {
        "name": "get_price_history",
        "description": "Prices tars has seen for an item_key across all runs, newest first.",
        "input_schema": {
            "type": "object",
            "properties": {"item_key": {"type": "string"}},
            "required": ["item_key"],
        },
    },
    {
        "name": "update_thread",
        "description": "Rewrite the thread's plan (markdown checklist), notes (handoff to "
        "your future self), or goal. Send full replacement text for each field you change.",
        "input_schema": {
            "type": "object",
            "properties": {
                "plan": {"type": "string"},
                "notes": {"type": "string"},
                "goal": {"type": "string"},
            },
        },
    },
    {
        "name": "propose_preference",
        "description": "Add a belief to the taste model. Use source 'stated' only for "
        "something the user literally said in this thread's conversation.",
        "input_schema": {
            "type": "object",
            "properties": {
                "statement": {"type": "string"},
                "domain": {"type": "string", "description": "Thread domain, or '*' if universal."},
                "confidence": {"type": "number"},
                "evidence": {"type": "string"},
                "source": {"type": "string", "enum": ["inferred", "stated"]},
            },
            "required": ["statement", "confidence", "evidence"],
        },
    },
    {
        "name": "ask_user",
        "description": "Ask the user one question. They answer asynchronously; the thread "
        "re-runs when they reply. Don't block on it -- keep working with your best guess.",
        "input_schema": {
            "type": "object",
            "properties": {"question": {"type": "string"}},
            "required": ["question"],
        },
    },
    {
        "name": "schedule",
        "description": "Choose when this thread should wake next. For watches, match "
        "how fast prices move (e.g. sooner before a known sale event). For projects, pass "
        "null hours when you're waiting on the user or the work is done.",
        "input_schema": {
            "type": "object",
            "properties": {
                "hours": {"type": ["number", "null"]},
                "reason": {"type": "string"},
                "mark_done": {
                    "type": "boolean",
                    "description": "Project only: the deliverable is complete.",
                },
            },
            "required": ["reason"],
        },
    },
]


class ThreadOps:
    """Context building and tool handlers for one thread within one run."""

    def __init__(self, db: DB, settings: Settings, thread_id: str, run_id: str, trigger: str = ""):
        self.db, self.s, self.run_id, self.trigger = db, settings, run_id, trigger
        t = db.thread(thread_id)
        if not t:
            raise KeyError(thread_id)
        self.thread = t
        self.scheduled = False
        self.tool_use_id = ""

    def context(self) -> str:
        t = self.thread
        findings = self.db.all(
            "SELECT * FROM findings WHERE thread_id = ? ORDER BY created_at DESC LIMIT 40",
            t["id"],
        )
        convo = self.db.all(
            "SELECT * FROM messages WHERE thread_id = ? ORDER BY created_at DESC LIMIT 20",
            t["id"],
        )[::-1]
        last_run = self.db.one(
            "SELECT * FROM runs WHERE thread_id = ? AND status = 'ok' "
            "ORDER BY started_at DESC LIMIT 1",
            t["id"],
        )

        def fmt_finding(f: dict) -> str:
            price = f" {f['price']} {f['currency'] or ''}".rstrip() if f["price"] is not None else ""
            fb = f" | reaction: {f['feedback']}" if f["feedback"] else ""
            note = f' "{f["feedback_note"]}"' if f["feedback_note"] else ""
            key = f" [{f['item_key']}]" if f["item_key"] else ""
            return f"- {f['created_at'][:10]} {f['kind']}: {f['title']}{key}{price}{fb}{note}"

        def fmt_msg(m: dict) -> str:
            tag = " (question)" if m["is_question"] else ""
            return f"- {m['created_at'][:16]} {m['role']}{tag}: {m['body']}"

        return f"""\
Today is {now().date().isoformat()}. This run was triggered by: {self.trigger}.

# Thread: {t['title']}  ({t['kind']}, domain: {t['domain'] or 'general'})
Original request: {t['brief']}
Goal: {t['goal'] or '(not set)'}
Cadence: {f"every {t['cadence_hours']}h" if t['cadence_hours'] else 'on demand'}
Last successful run: {last_run['started_at'] if last_run else 'never'}

## Plan
{t['plan'] or '(none yet)'}

## Your notes from previous runs
{t['notes'] or '(none yet -- this is the first run)'}

# Taste model
{taste.render_taste(self.db, t['domain'])}

# How they reacted to recent findings in this domain
{taste.feedback_digest(self.db, t['domain'], t['id'])}

# Findings already reported on this thread (newest first)
{chr(10).join(fmt_finding(f) for f in findings) or '(none)'}

# Conversation
{chr(10).join(fmt_msg(m) for m in convo) or '(none)'}

Do this run's work now."""

    # -- tools --------------------------------------------------------------

    def call(self, name: str, inp: dict, tool_use_id: str) -> dict:
        handlers: dict[str, Callable[[dict], Any]] = {
            "record_finding": self._record_finding,
            "get_price_history": self._price_history,
            "update_thread": self._update_thread,
            "propose_preference": self._propose_preference,
            "ask_user": self._ask_user,
            "schedule": self._schedule,
        }
        self.tool_use_id = tool_use_id
        handler = handlers.get(name)
        try:
            if not handler:
                raise ValueError(f"unknown tool {name}")
            out = handler(inp)
            return {"type": "tool_result", "tool_use_id": tool_use_id,
                    "content": out if isinstance(out, str) else json.dumps(out)}
        except Exception as e:  # noqa: BLE001 -- any failure goes back to the model as a tool error
            return {"type": "tool_result", "tool_use_id": tool_use_id, "is_error": True,
                    "content": f"{type(e).__name__}: {e}"}

    def _record_finding(self, i: dict) -> str:
        tid = self.thread["id"]
        # Deterministic id: if this step is re-run after a crash, don't record twice.
        fid = f"f_{self.tool_use_id}" if self.tool_use_id else new_id("f")
        if self.db.one("SELECT id FROM findings WHERE id = ?", fid):
            return f"Recorded {fid}."
        key = (i.get("item_key") or "").strip().lower() or None
        price = i.get("price")
        note = ""
        if key:
            prev = self.db.one(
                "SELECT * FROM findings WHERE thread_id = ? AND item_key = ? "
                "ORDER BY created_at DESC LIMIT 1",
                tid, key,
            )
            if prev:
                if prev["feedback"] in ("down", "dismissed") and (
                    price is None or prev["price"] is None or price >= prev["price"] * 0.85
                ):
                    return (f"Not recorded: user marked {key} as {prev['feedback']}. Only "
                            "re-surface it for a much better price (15%+ lower).")
                if price is None or prev["price"] is None or abs(price - prev["price"]) < 0.01:
                    return f"Not recorded: {key} was already reported at this price."
                if price > prev["price"]:
                    self.db.insert("price_points", {
                        "item_key": key, "price": price, "currency": i.get("currency"),
                        "url": i.get("url"), "merchant": i.get("merchant"), "seen_at": iso(),
                    })
                    return f"Not recorded: price rose from {prev['price']} to {price}; logged."
                note = f" (down from {prev['price']})"
        f = self.db.add_finding(
            id=fid, thread_id=tid, run_id=self.run_id, kind=i["kind"], title=i["title"] + note,
            url=i.get("url"), merchant=i.get("merchant"), price=price,
            currency=i.get("currency"), item_key=key, why=i.get("why", ""),
            tradeoffs=i.get("tradeoffs", ""),
            score=float(min(max(i.get("score", 0.5), 0.0), 1.0)),
            must_act=1 if i.get("must_act") else 0, expires_at=i.get("expires_at"),
        )
        return f"Recorded {f['id']}{note}."

    def _price_history(self, i: dict) -> list[dict] | str:
        hist = self.db.price_history(i["item_key"].strip().lower())
        return hist or "No price history for that item_key."

    def _update_thread(self, i: dict) -> str:
        fields = {k: v for k, v in i.items() if k in ("plan", "notes", "goal") and v is not None}
        self.db.update_thread(self.thread["id"], **fields)
        self.thread = self.db.thread(self.thread["id"])
        return f"Updated: {', '.join(fields) or 'nothing'}."

    def _propose_preference(self, i: dict) -> str:
        source = i.get("source", "inferred")
        p = taste.add_pref(
            self.db, i["statement"], source=source, confidence=float(i["confidence"]),
            domain=i.get("domain") or self.thread["domain"] or "*",
            evidence=i["evidence"], thread_id=self.thread["id"], settings=self.s,
        )
        if p["status"] == "rejected":
            return "The user previously rejected this belief; not added."
        return f"Saved {p['id']} as {p['status']}."

    def _ask_user(self, i: dict) -> str:
        open_q = self.db.one(
            "SELECT 1 FROM messages WHERE thread_id = ? AND is_question = 1 AND answered = 0 "
            "AND created_at >= ?",
            self.thread["id"], iso(now() - timedelta(days=3)),
        )
        if open_q:
            return "Not asked: there is already an open question. Proceed with your best guess."
        self.db.insert("messages", {
            "id": new_id("m"), "thread_id": self.thread["id"], "role": "tars",
            "body": i["question"], "is_question": 1, "answered": 0, "created_at": iso(),
        })
        return "Asked. Continue with your best guess meanwhile."

    def _schedule(self, i: dict) -> str:
        t = self.thread
        if i.get("mark_done") and t["kind"] == "project":
            self.db.update_thread(t["id"], status="done", next_run_at=None)
            self.scheduled = True
            return "Marked done."
        hours = i.get("hours")
        if hours is None:
            self.db.update_thread(t["id"], next_run_at=None)
            self.scheduled = True
            return "Will wake only when the user replies or asks."
        floor = self.s.min_cadence_hours if t["kind"] == "watch" else 1.0
        hours = max(float(hours), floor)
        self.db.update_thread(t["id"], next_run_at=iso(now() + timedelta(hours=hours)))
        self.scheduled = True
        return f"Next run in {hours:g}h."


# ---------------------------------------------------------------------------
# Operations. Each takes and returns plain data, so a durable executor can
# checkpoint its output and replay it instead of re-running it.


def op_start(thread_id: str, trigger: str, run_id: str) -> str:
    """Record the run (idempotently) and build the opening context."""
    db, s = runtime.db(), runtime.settings()
    ops = ThreadOps(db, s, thread_id, run_id, trigger)
    if not db.one("SELECT id FROM runs WHERE id = ?", run_id):
        db.insert("runs", {
            "id": run_id, "thread_id": thread_id, "trigger": trigger, "status": "running",
            "summary": "", "input_tokens": 0, "output_tokens": 0, "started_at": iso(),
        })
    return ops.context()


def op_turn(messages: list[dict]) -> dict:
    s = runtime.settings()
    system = [{"type": "text", "text": SYSTEM, "cache_control": {"type": "ephemeral"}}]
    tools = web_tools(s.max_searches, s.max_fetches) + CUSTOM_TOOLS
    res = runtime.llm().turn(system=system, messages=messages, tools=tools)
    return {"content": res.content, "stop_reason": res.stop_reason,
            "input_tokens": res.input_tokens, "output_tokens": res.output_tokens}


def op_tool(thread_id: str, run_id: str, name: str, inp: dict, tool_use_id: str) -> dict:
    ops = ThreadOps(runtime.db(), runtime.settings(), thread_id, run_id)
    result = ops.call(name, inp, tool_use_id)
    return {"result": result, "scheduled": ops.scheduled}


def op_finish(thread_id: str, run_id: str, outcome: dict) -> dict:
    db = runtime.db()
    t = db.thread(thread_id)
    if t and not outcome["scheduled"]:
        if outcome["status"] == "error":
            # Back off rather than hammer a failing thread.
            db.update_thread(thread_id, next_run_at=iso(now() + timedelta(hours=6)))
        else:
            db.schedule_next(t)
    db.exec("UPDATE messages SET answered = 1 WHERE thread_id = ? AND role = 'user'", thread_id)
    db.update("runs", run_id, {
        "status": outcome["status"], "summary": outcome["summary"], "error": outcome["error"],
        "input_tokens": outcome["input_tokens"], "output_tokens": outcome["output_tokens"],
        "finished_at": iso(),
    })
    return db.one("SELECT * FROM runs WHERE id = ?", run_id)


OPS: dict[str, Callable[..., Any]] = {
    "start": op_start, "turn": op_turn, "tool": op_tool, "finish": op_finish,
}


def direct(op: str, *args: Any) -> Any:
    return OPS[op](*args)


def _text(content: list[dict]) -> str:
    return "\n".join(b.get("text", "") for b in content if b.get("type") == "text").strip()


def research_loop(
    thread_id: str, trigger: str, run_id: str, step: Callable[..., Any] = direct
) -> dict:
    """The agent loop. All side effects and nondeterminism go through ``step``."""
    s = runtime.settings()
    messages: list[dict] = [{"role": "user", "content": step("start", thread_id, trigger, run_id)}]
    out = {"status": "ok", "summary": "", "error": None, "input_tokens": 0,
           "output_tokens": 0, "scheduled": False}
    try:
        for _ in range(s.max_turns):
            res = step("turn", messages)
            out["input_tokens"] += res["input_tokens"]
            out["output_tokens"] += res["output_tokens"]
            messages.append({"role": "assistant", "content": res["content"]})
            if text := _text(res["content"]):
                out["summary"] = text
            if res["stop_reason"] == "pause_turn":
                continue  # server-side search loop paused; resend to resume
            uses = [b for b in res["content"] if b.get("type") == "tool_use"]
            if res["stop_reason"] == "tool_use" and uses:
                results = []
                for b in uses:
                    r = step("tool", thread_id, run_id, b["name"], dict(b.get("input") or {}), b["id"])
                    out["scheduled"] = out["scheduled"] or r["scheduled"]
                    results.append(r["result"])
                messages.append({"role": "user", "content": results})
                continue
            if res["stop_reason"] == "refusal":
                out["status"], out["error"] = "error", "model declined this request"
            break
        else:
            out["summary"] = out["summary"] or "Stopped at the turn limit; notes carry the progress."
    except Exception as e:
        log.exception("run %s failed", run_id)
        out["status"], out["error"] = "error", f"{type(e).__name__}: {e}"
    return step("finish", thread_id, run_id, out)


def run_thread(thread_id: str, trigger: str = "manual") -> dict:
    """Run a thread in the foreground, without durability (CLI, tests)."""
    return research_loop(thread_id, trigger, new_id("r"))
