"""Command line: serve the app, or poke threads without the UI."""

from __future__ import annotations

import json
import logging

import click

from tars.settings import Settings


@click.group()
def cli() -> None:
    """tars -- a long-running shopping and project research worker."""
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")


@cli.command()
@click.option("--host", default="127.0.0.1")
@click.option("--port", default=8000, type=int)
def serve(host: str, port: int) -> None:
    """Run the API, PWA, and background scheduler."""
    import uvicorn

    from tars.api import create_app

    uvicorn.run(create_app(), host=host, port=port)


@cli.command()
@click.argument("request")
def new(request: str) -> None:
    """Create a thread from a one-line request (runs intake only)."""
    from tars.db import DB
    from tars.intake import run_intake
    from tars.llm import AnthropicLLM

    s = Settings.from_env()
    t = run_intake(DB(s.database_url), AnthropicLLM(s), s, request)
    click.echo(json.dumps(t, indent=2))


@cli.command()
@click.argument("thread_id")
def run(thread_id: str) -> None:
    """Run one thread now, in the foreground."""
    from tars.agent import run_thread
    from tars.db import DB
    from tars.llm import AnthropicLLM

    s = Settings.from_env()
    r = run_thread(DB(s.database_url), AnthropicLLM(s), s, thread_id, "manual")
    click.echo(json.dumps(r, indent=2))


@cli.command("list")
def list_threads() -> None:
    """List threads."""
    from tars.db import DB

    s = Settings.from_env()
    for t in DB(s.database_url).all("SELECT id, status, kind, title, next_run_at FROM threads"):
        click.echo(f"{t['id']}  {t['status']:<7} {t['kind']:<8} {t['title']}  next={t['next_run_at']}")


if __name__ == "__main__":
    cli()
