"""Vercel entrypoint (see [tool.vercel] in pyproject.toml)."""

import os
import sys
from pathlib import Path

# The package lives in src/; make it importable whether or not the build
# installed the project itself.
sys.path.insert(0, str(Path(__file__).parent / "src"))


def _setup_app():
    """Shown on Vercel until a database is attached, instead of a crash:
    the function filesystem is read-only, so there's no SQLite fallback."""
    from fastapi import FastAPI
    from fastapi.responses import HTMLResponse

    missing = [k for k in ("DATABASE_URL", "ANTHROPIC_API_KEY", "TARS_TOKEN") if not os.environ.get(k)]
    page = (
        "<!doctype html><meta name=viewport content='width=device-width,initial-scale=1'>"
        "<title>tars setup</title><body style='font:16px system-ui;max-width:36em;margin:3em auto;"
        "padding:0 16px'><h1>tars needs a little setup</h1><p>Set these in the Vercel project "
        "(Settings → Environment Variables, or add Neon under Storage for the database), then "
        "redeploy:</p><ul>" + "".join(f"<li><code>{k}</code></li>" for k in missing) + "</ul>"
    )
    setup = FastAPI()

    @setup.get("/{path:path}")
    def needs_setup(path: str) -> HTMLResponse:
        return HTMLResponse(page, status_code=503)

    return setup


if os.environ.get("VERCEL") and not os.environ.get("DATABASE_URL"):
    app = _setup_app()
else:
    from tars.api import create_app

    app = create_app()
