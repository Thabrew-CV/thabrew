"""One-page terminal dashboard.

Per the Phase 4 plan: a static snapshot, not a live-refreshing TUI.
Useful for ad-hoc `python -m thabrew.monitoring.dashboard` spot-checks.
The Telegram bot is the primary operator interface.
"""

from __future__ import annotations

import asyncio
import sys

import click
from rich.console import Console
from rich.panel import Panel

from thabrew.config import configure_logging, get_settings
from thabrew.monitoring import views
from thabrew.storage.db import create_engine, dispose_engine, get_session_factory
from thabrew.storage.init import init_db


async def _render() -> str:
    return await views.render_dashboard(get_session_factory())


async def _run_async() -> None:
    settings = get_settings()
    configure_logging("dashboard", log_dir=settings.log_dir, level=settings.log_level)
    create_engine(settings.database_url)
    try:
        text = await _render()
    finally:
        await dispose_engine()
    console = Console()
    console.print(Panel.fit(text, title="thabrew", border_style="cyan"))


@click.command()
def main() -> None:
    """Print a one-page status snapshot. Use Ctrl+C if it hangs (it shouldn't)."""
    init_db()
    try:
        asyncio.run(_run_async())
    except KeyboardInterrupt:  # pragma: no cover
        sys.exit(130)


if __name__ == "__main__":
    main()
