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
  PWA (vanilla JS, installable)          FastAPI  ──  SQLite
  Inbox · Threads · Taste · Activity       │
                                           ├── intake      one-line ask → thread, stated + inferred prefs, ≤2 questions
                                           ├── scheduler   wakes due threads, runs reflection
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
- `src/tars/llm.py`: the only module that calls the Claude API (Opus 5.5,
  adaptive thinking, streaming, server-side refusal fallback). Everything else
  talks to a small `LLM` protocol, which tests replace with a scripted fake.

## Run it

```bash
pip install -e ".[dev]"
export ANTHROPIC_API_KEY=...        # or `ant auth login`
export TARS_TOKEN=$(openssl rand -hex 16)   # required if reachable from the internet
tars serve --host 0.0.0.0 --port 8000
```

Open it on your phone and "Add to Home Screen". Paste the token under ⚙︎.

CLI without the UI:

```bash
tars new "find me some good trail shoe deals, I'm a 10.5 wide"
tars list
tars run th_abc123
```

### Settings (env vars)

| Var | Default | |
|---|---|---|
| `TARS_DB` | `data/tars.db` | SQLite path. Put it on a persistent volume |
| `TARS_TOKEN` | *(empty)* | Bearer token for `/api`. Empty = no auth (local only) |
| `TARS_MODEL` | `claude-opus-5-5` | Research model |
| `TARS_FAST_MODEL` | = `TARS_MODEL` | Intake + reflection |
| `TARS_EFFORT` | `high` | Effort for research runs |
| `TARS_MAX_TURNS` / `TARS_MAX_SEARCHES` / `TARS_MAX_FETCHES` | 24 / 12 / 16 | Per-run guardrails |
| `TARS_MIN_CADENCE_HOURS` | 4 | Floor on how often a watch can run |
| `TARS_AUTO_ACCEPT` | 0.8 | Inferred beliefs at or above this go active without asking |
| `TARS_TICK_SECONDS` / `TARS_MAX_CONCURRENT` | 60 / 2 | Scheduler |

### Deploying

It's one long-lived process (the scheduler runs in it) plus a SQLite file, so it
needs an always-on container with a volume, not a serverless function. Azure
Container Apps with `minReplicas: 1` and an Azure Files mount for `TARS_DB` fits.
Keep it at **one replica** so two schedulers don't race.

## Tests

```bash
pytest
ruff check src tests
```

No network or API key needed: the agent loop, intake, reflection, scheduler and
API all run against a scripted fake LLM.

## Roadmap

- Web Push for `must_act` items (VAPID + `pywebpush`), so you're only pinged
  when it's worth it.
- Merchant-specific price adapters (structured data / affiliate APIs) to reduce
  reliance on page fetches.
- Email ingestion (order confirmations → automatic "bought" signals).
- Export a project thread's plan as a doc / shopping list.
