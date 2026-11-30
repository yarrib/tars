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
  PWA (vanilla JS, installable)
        │
  FastAPI on Vercel  ── enqueue ──▶  DBOS queue "research"  ──▶  worker (Vercel Daemon)
  (stateless; only reads/writes      (in Postgres)                 runs each research run as a
   tars tables and enqueues)                                       durable workflow; fires the
        │                                                          "tick" schedule; resumes
        └──────────────────── Postgres (Neon) ─────────────────────interrupted runs
                              tars tables + DBOS system schema
```

- `src/tars/agent.py`: one run, written as named operations (start, model
  turn, tool call, finish) driven by `research_loop`. Context = thread state +
  taste model + your reactions + prior findings + conversation.
- `src/tars/durable.py`: the DBOS layer. `research_run` is a workflow in which
  every model turn and tool call is a checkpointed step. If the worker dies
  mid-run, it resumes from the last finished step: no repeated searches, no
  duplicate findings. The `research` queue caps concurrency, and a per-thread
  deduplication id means a thread never runs twice at once. `tick` is a
  cron-scheduled workflow that reflects on new feedback and enqueues due threads.
- `src/tars/taste.py`: the taste model and reflection.
- `src/tars/intake.py`: turns a vague ask into a scoped thread.
- `src/tars/llm.py`: the only module that calls the Claude API (Opus 5.5,
  adaptive thinking, streaming, server-side refusal fallback). Everything else
  talks to a small `LLM` protocol, which tests replace with a scripted fake.
- `src/tars/db.py`: plain SQL that runs on Postgres (production) or SQLite
  (local dev, tests).

Process roles:

| Command | Does | Where |
|---|---|---|
| `main:app` (FastAPI) | API + PWA; enqueues runs with a `DBOSClient` | Vercel Functions |
| `tars worker` | DBOS: executes queued runs, fires the schedule, recovers | Vercel Daemon (`Dockerfile`), or any container host |
| `tars serve` | Both in one process, SQLite by default | Your laptop |

## Deploy on Vercel + Neon

1. Import the repo in Vercel (the FastAPI preset is detected; the entrypoint is
   `main:app`, set in `pyproject.toml`). `vercel.json` also declares the
   `worker` daemon, built from `Dockerfile`.
2. Add Neon from the Vercel Marketplace (Storage → Neon). It sets
   `DATABASE_URL` (pooled; used by the web app) and `DATABASE_URL_UNPOOLED`
   (direct; used by DBOS, which needs LISTEN/NOTIFY). Tables are created on
   first start.
3. Set environment variables:
   - `ANTHROPIC_API_KEY`
   - `TARS_TOKEN`: a long random string; the app asks for it once per device
4. Deploy to production (daemons run for production deployments), open it on
   your phone, "Add to Home Screen", paste the token under ⚙︎.

If your plan doesn't include Daemons, run the same image anywhere with the same
env vars (`docker build -t tars . && docker run --env-file .env tars`): Fly.io,
Azure Container Apps, a home server. Keep **one** worker instance.

## Run locally

```bash
pip install -e ".[dev]"
export ANTHROPIC_API_KEY=...        # or `ant auth login`
tars serve                          # web + worker in one process; SQLite in data/
# or against Neon:  DATABASE_URL=postgres://... tars serve
```

CLI without the UI:

```bash
tars new "find me some good trail shoe deals, I'm a 10.5 wide"
tars list
tars run th_abc123                  # foreground, not durable; for debugging
tars worker                         # the durable worker on its own
```

### Settings (env vars)

| Var | Default | |
|---|---|---|
| `DATABASE_URL` | *(unset)* | Postgres URL (Neon). Falls back to `TARS_DB`, then SQLite at `data/tars.db` |
| `DATABASE_URL_UNPOOLED` | *(unset)* | Direct Postgres URL for DBOS. Falls back to `DATABASE_URL`, then `TARS_DBOS_URL`, then SQLite at `data/tars-dbos.sqlite` |
| `TARS_TOKEN` | *(empty)* | Bearer token for `/api`. Empty = no auth (local only) |
| `TARS_MODEL` | `claude-opus-5-5` | Research model |
| `TARS_FAST_MODEL` | = `TARS_MODEL` | Intake + reflection |
| `TARS_EFFORT` | `high` | Effort for research runs |
| `TARS_TICK_CRON` | `*/10 * * * *` | How often the worker looks for due threads |
| `TARS_WORKER_CONCURRENCY` | 2 | Research runs at once |
| `TARS_MAX_TURNS` / `TARS_MAX_SEARCHES` / `TARS_MAX_FETCHES` | 24 / 12 / 16 | Per-run guardrails |
| `TARS_MIN_CADENCE_HOURS` | 4 | Floor on how often a watch can run |
| `TARS_AUTO_ACCEPT` | 0.8 | Inferred beliefs at or above this go active without asking |

## Tests

```bash
pytest
ruff check src tests
```

No network or API key needed: the agent loop, intake, reflection, scheduler and
API all run against a scripted fake LLM. `tests/test_durable.py` runs real DBOS
workflows, including a simulated crash mid-run that resumes without redoing
finished steps. Everything runs on SQLite; set `TARS_TEST_DATABASE_URL` and
`TARS_TEST_DBOS_URL` to scratch Postgres databases to run it on Postgres too
(CI does).

## Roadmap

- Web Push for `must_act` items (VAPID + `pywebpush`), so you're only pinged
  when it's worth it.
- Merchant-specific price adapters (structured data / affiliate APIs) to reduce
  reliance on page fetches.
- Email ingestion (order confirmations → automatic "bought" signals).
- Export a project thread's plan as a doc / shopping list.
