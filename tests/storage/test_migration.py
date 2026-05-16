"""End-to-end Alembic migration test — apply head to a fresh DB."""

from __future__ import annotations

import sqlite3
from pathlib import Path

import pytest

from thabrew.storage.init import init_db

EXPECTED_TABLES = {
    "bot_state",
    "candles",
    "equity_snapshots",
    "funding_rates",
    "llm_calls",
    "positions",
    "signals",
    "trades",
    "universe_snapshots",
    "alembic_version",
}


def test_alembic_upgrade_head_creates_all_tables(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    db_file = tmp_path / "test.db"
    monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_file}")
    # Settings is cached — clear so it picks up our override.
    from thabrew.config.settings import get_settings
    get_settings.cache_clear()

    init_db(alembic_ini=Path(__file__).resolve().parents[2] / "alembic.ini")

    assert db_file.exists()
    conn = sqlite3.connect(str(db_file))
    try:
        tables = {
            r[0] for r in conn.execute(
                "SELECT name FROM sqlite_master WHERE type='table'"
            )
        }
    finally:
        conn.close()
    assert EXPECTED_TABLES.issubset(tables), f"missing: {EXPECTED_TABLES - tables}"

    # Reset cache so other tests aren't affected.
    get_settings.cache_clear()
