"""Vercel entrypoint (see [tool.vercel] in pyproject.toml)."""

import sys
from pathlib import Path

# The package lives in src/; make it importable whether or not the build
# installed the project itself.
sys.path.insert(0, str(Path(__file__).parent / "src"))

from tars.api import create_app

app = create_app()
