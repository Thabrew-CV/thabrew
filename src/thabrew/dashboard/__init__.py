"""Phase 7.6 — operator web console.

A read-only FastAPI app surfacing the live state of the running bot
plus historical proposals/trades and an equity attribution view. Runs
as a separate process from the main runtime; both read the same
SQLite DB (WAL mode handles concurrent readers).

Module surface:
  - `app.create_app(session_factory) -> FastAPI` — the route table.
  - `queries.*` — read-only query functions, one per panel.
  - `templates/` — Jinja2 templates (base + per-view + per-panel partials).

The launcher script (`thabrew.scripts.dashboard`) constructs the app,
binds it to a uvicorn server, and starts it. The dashboard does not
touch the main runtime's TaskGroup.
"""

from thabrew.dashboard.app import create_app

__all__ = ["create_app"]
