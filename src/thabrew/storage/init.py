"""DB init / migration runner.

Invoked as `python -m thabrew.storage.init` — runs `alembic upgrade head`
against the URL configured in .env. Creates the SQLite parent directory
if missing.
"""

from __future__ import annotations

import sys
from pathlib import Path

from alembic import command
from alembic.config import Config

from thabrew.config import configure_logging, get_logger, get_settings


def _ensure_sqlite_parent_dir(database_url: str) -> None:
    """For sqlite URLs, mkdir -p the parent directory of the .db file."""
    prefix = "sqlite+aiosqlite:///"
    if not database_url.startswith(prefix):
        return
    db_path = Path(database_url[len(prefix):])
    if db_path.parent and not db_path.parent.exists():
        db_path.parent.mkdir(parents=True, exist_ok=True)


def init_db(alembic_ini: str | Path = "alembic.ini") -> None:
    """Run `alembic upgrade head`."""
    settings = get_settings()
    _ensure_sqlite_parent_dir(settings.database_url)

    cfg = Config(str(alembic_ini))
    # env.py reads from Settings() at runtime, so this is informational only.
    cfg.set_main_option("sqlalchemy.url", settings.database_url)
    command.upgrade(cfg, "head")


def main() -> None:
    configure_logging("init", log_dir=get_settings().log_dir, level=get_settings().log_level)
    log = get_logger("thabrew.storage.init")
    settings = get_settings()
    log.info("initialising_db", database_url=settings.database_url)
    try:
        init_db()
    except Exception as exc:
        log.error("init_failed", error=str(exc), error_type=type(exc).__name__)
        raise
    log.info("init_complete")


if __name__ == "__main__":
    sys.exit(main())
