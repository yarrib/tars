# tars

A long-running research worker for shopping and project homework. You give it
a one-line ask; it keeps working that thread in the background for days or
weeks, learning what you actually want as it goes.

- *"Keep an eye out for good trail running shoe deals."* An ongoing **watch**.
  tars checks on a cadence, tracks price history per item, surfaces only what
  clears the bar, and flags the rare thing worth acting on now.
- *"Help me plan a built-in dining bench with storage."* A finite **project**.
  tars researches designs, dimensions, materials, cut lists and costs, keeps a
  living plan, and asks you the one question that matters (how wide is the nook?).

It is not an always-on chat assistant. It's closer to a researcher you hand
tickets to.

## What makes it different from a scheduled prompt

A scheduled task re-runs the same prompt. tars keeps **state about you and
about the work**, and every run starts from that:

| | Scheduled prompt | tars |
|---|---|---|
| What you want | Whatever's in the prompt | A **taste model**: beliefs with a source (you said it / tars inferred it), a confidence, and evidence |
| Learning | None | Your 👍/👎/dismiss/bought (and optional "what was off?") are logged as signals; a **reflect** step turns patterns into belief changes |
| Inferred guesses | Silent | Shown to you as *"tars thinks you…"*. Confirm or reject. Rejected beliefs are never re-inferred |
| Repeats | Same results every run | Dedupe by `item_key`; a re-surface needs a real price drop, and disliked items need 15%+ off |
| Prices | Point-in-time | Price history per item across runs |
| Continuity | Transcript or nothing | Per-thread plan + handoff notes the agent writes for its next run |
| Urgency | Everything is a notification | `must_act` is reserved for time-limited, strong-fit, genuinely good prices. Everything else waits in the inbox |
| Cadence | Fixed | The agent can pull a watch sooner (e.g. before a sale), within a floor you control |

## Architecture

```
  PWA (vanilla JS, installable)         FastAPI on Vercel  ──  Postgres (Neon)
  Inbox · Threads · Taste · Activity       │
                                           ├── intake      one-line ask → thread, stated + inferred prefs, ≤2 questions
                                           ├── cron tick   reflect if due, then run due threads that fit the time limit
                                           ├── agent       bounded Claude loop per run:
                                           │                 web_search / web_fetch (server-side)
                                           │                 record_finding, get_price_history, update_thread,
                                           │                 propose_preference, ask_user, schedule
                                           └── taste       prefs table + reflect(signals) → belief changes
```

- `src/tars/agent.py`: one run. Context = thread state + taste model + your
  reactions + prior findings + conversation. Runs are fresh and bounded; memory
  lives in state tars keeps on purpose, not in a replayed transcript.
- `src/tars/taste.py`: the taste model and reflection.
- `src/tars/intake.py`: turns a vague ask into a scoped thread.
- `src/tars/scheduler.py`: `tick_once` (serverless, cron-driven) and an asyncio
  loop for a long-lived process. Both take a per-thread lease in the database,
  so overlapping ticks and "look now" taps never run a thread twice.
- `src/tars/llm.py`: the only module that calls the Claude API (Opus 5.5,
  adaptive thinking, streaming, server-side refusal fallback). Everything else
  talks to a small `LLM` protocol, which tests replace with a scripted fake.
- `src/tars/db.py`: plain SQL that runs on Postgres (production) or SQLite
  (local dev, tests).

### How it fits serverless

Vercel functions don't run in the background and have a hard time limit, so:

- **Cron** calls `GET /api/cron/tick` (authorized with `CRON_SECRET`). A tick
  starts a run only if it can finish inside the function's time limit; the rest
  wait for the next tick.
- **"Look now"**, a new thread, or your reply starts a run inside that request.
  The app doesn't wait for it; it polls.
- **Each run has a time budget** (`TARS_RUN_BUDGET`). When it runs out, tars stops
  between steps, and the thread is due again on the next tick. The agent is told
  to keep its notes current as it goes, so no work is lost.
- Runs that were killed anyway (function timeout) are marked as errors on the
  next tick, and their lease expires on its own.

## Deploy on Vercel + Neon

1. Import the repo in Vercel (the FastAPI preset is detected; the entrypoint is
   `main:app`, set in `pyproject.toml`).
2. Add Neon from the Vercel Marketplace (Storage → Neon). It sets
   `DATABASE_URL`. Use the **pooled** connection string. Tables are created on
   first start.
3. Set environment variables:
   - `ANTHROPIC_API_KEY`
   - `TARS_TOKEN`: a long random string; the app asks for it once per device
   - `CRON_SECRET`: another long random string; Vercel sends it to the cron route
4. Deploy, open it on your phone, "Add to Home Screen", paste the token under ⚙︎.

**Time limit.** `vercel.json` sets `maxDuration: 300` with a 150-second run
budget. If your plan allows longer functions, raise `maxDuration` and set
`TARS_FUNCTION_SECONDS` to match, then raise `TARS_RUN_BUDGET` (e.g. 800 / 800 /
500). Longer runs mean fewer "paused, continuing next time" splits.

**Cadence.** The Vercel cron in `vercel.json` runs once a day, so it deploys on
every plan. For a finer cadence, either change its schedule (if your plan allows)
or set the `TARS_URL` and `CRON_SECRET` repository secrets. Then the
`.github/workflows/tick.yml` action calls the tick every 30 minutes. Watches
still run only as often as their own cadence says; the tick just checks.

## Run locally

```bash
pip install -e ".[dev]"
export ANTHROPIC_API_KEY=...        # or `ant auth login`
tars serve                          # SQLite in data/, background scheduler
# or against Neon:  DATABASE_URL=postgres://... tars serve
```

CLI without the UI:

```bash
tars new "find me some good trail shoe deals, I'm a 10.5 wide"
tars list
tars run th_abc123
```

### Settings (env vars)

| Var | Default | |
|---|---|---|
| `DATABASE_URL` | *(unset)* | Postgres URL (Neon). Falls back to `TARS_DB`, then SQLite at `data/tars.db` |
| `TARS_TOKEN` | *(empty)* | Bearer token for `/api`. Empty = no auth (local only) |
| `CRON_SECRET` | *(empty)* | Required for `/api/cron/tick` |
| `TARS_MODEL` | `claude-opus-5-5` | Research model |
| `TARS_FAST_MODEL` | = `TARS_MODEL` | Intake + reflection |
| `TARS_EFFORT` | `high` | Effort for research runs |
| `TARS_RUN_BUDGET` | 150 on Vercel, 1800 otherwise | Seconds per run before pausing |
| `TARS_FUNCTION_SECONDS` | 300 | Match `maxDuration` in `vercel.json` |
| `TARS_MAX_TURNS` / `TARS_MAX_SEARCHES` / `TARS_MAX_FETCHES` | 24 / 12 / 16 | Per-run guardrails |
| `TARS_MIN_CADENCE_HOURS` | 4 | Floor on how often a watch can run |
| `TARS_AUTO_ACCEPT` | 0.8 | Inferred beliefs at or above this go active without asking |

## Tests

```bash
pytest
ruff check src tests
```

No network or API key needed: the agent loop, intake, reflection, scheduler and
API all run against a scripted fake LLM. Every test runs on SQLite; set
`TARS_TEST_DATABASE_URL` to a scratch Postgres database to run each one on
Postgres too (CI does).

## Roadmap

- Web Push for `must_act` items (VAPID + `pywebpush`), so you're only pinged
  when it's worth it.
- Merchant-specific price adapters (structured data / affiliate APIs) to reduce
  reliance on page fetches.
- Email ingestion (order confirmations → automatic "bought" signals).
- Export a project thread's plan as a doc / shopping list.
