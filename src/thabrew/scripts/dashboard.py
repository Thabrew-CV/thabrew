"""Launch the Phase 7.6 operator web console.

Runs as a separate process from the main bot runtime. Both processes
read the same SQLite DB; SQLite's WAL mode handles concurrent reads
cleanly. The dashboard never writes.

Usage::

    .venv/Scripts/python.exe -m thabrew.scripts.dashboard
    .venv/Scripts/python.exe -m thabrew.scripts.dashboard --host 0.0.0.0 --port 8080

Bind to 127.0.0.1 by default (local only). The operator passes
``--host 0.0.0.0`` explicitly if they want phone-on-same-LAN access;
that's a deliberate, audited choice.
"""

from __future__ import annotations

import click
import uvicorn

from thabrew.config import get_settings
from thabrew.dashboard import create_app
from thabrew.storage.db import (
    create_engine,
    get_session_factory,
)
from thabrew.storage.init import init_db


@click.command()
@click.option(
    "--host",
    default="127.0.0.1",
    show_default=True,
    help="Bind address. Default is loopback only. Pass 0.0.0.0 to "
    "expose on the LAN (phone access from the same network).",
)
@click.option(
    "--port",
    default=8080,
    type=int,
    show_default=True,
)
@click.option(
    "--log-level",
    default="info",
    type=click.Choice(["critical", "error", "warning", "info", "debug"]),
    show_default=True,
)
def main(host: str, port: int, log_level: str) -> None:
    """Launch the dashboard against the local SQLite DB."""
    settings = get_settings()
    init_db()  # apply migrations if needed (no-op when already current).
    create_engine(settings.database_url)
    session_factory = get_session_factory()

    # Wire a public Hyperliquid read client as the price feed so the
    # dashboard can show live marks + unrealized P&L on open positions
    # (no API keys needed — reads are public). Without this, current_mark
    # is always None and the control center's live-price line never shows.
    mid_provider = None
    try:
        from thabrew.data.hyperliquid_client import HyperliquidReadClient
        mid_provider = HyperliquidReadClient(testnet=settings.hyperliquid_testnet)
    except Exception as exc:  # pragma: no cover - defensive
        click.echo(f"[dashboard] live-price feed unavailable: {exc}")

    app = create_app(session_factory, mid_provider=mid_provider)

    click.echo(
        f"Thabrew dashboard listening on http://{host}:{port}/  "
        f"(DB: {settings.database_url})"
    )
    if host == "0.0.0.0":
        click.echo(
            "Bound to 0.0.0.0 — reachable from any device on this LAN. "
            "No auth; the trust boundary is the LAN itself."
        )
    uvicorn.run(app, host=host, port=port, log_level=log_level)


if __name__ == "__main__":
    main()
