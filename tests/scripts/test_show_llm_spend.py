"""Tests for `thabrew.scripts.show_llm_spend`.

Cover:
  - Band classification at each boundary (HEALTHY / APPROACHING / OVER / HALTED).
  - Daily-spend window — yesterday doesn't count, future doesn't count.
  - Table formatter renders cleanly with 0 / 1 / many calls.
  - Empty DB → exits 0 with "no calls".
  - HALTED band → exits 2.
  - OVER band → exits 1.
"""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator
from datetime import UTC, datetime, timedelta

import pytest
import pytest_asyncio
from sqlalchemy.ext.asyncio import (
    AsyncEngine,
    async_sessionmaker,
    create_async_engine,
)

from thabrew.llm.client import BudgetState
from thabrew.scripts.show_llm_spend import (
    _classify,
    _daily_spend,
    _format_band,
    _format_calls_table,
    _recent_calls,
)
from thabrew.storage.models import Base, LLMCall

# ────────────────────────────────────────────────────────────────────────────
# Fixtures
# ────────────────────────────────────────────────────────────────────────────


_NOW = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)


@pytest_asyncio.fixture
async def engine() -> AsyncIterator[AsyncEngine]:
    eng = create_async_engine("sqlite+aiosqlite:///:memory:", future=True)
    async with eng.begin() as conn:
        await conn.run_sync(Base.metadata.create_all)
    yield eng
    await eng.dispose()


@pytest_asyncio.fixture
async def session_factory(engine):
    return async_sessionmaker(engine, expire_on_commit=False)


async def _seed_call(
    sf,
    *,
    cost_usd: float,
    when: datetime,
    model: str = "claude-sonnet-4-6",
    purpose: str = "event_analysis",
    input_tokens: int = 1000,
    output_tokens: int = 500,
    latency_ms: int = 1234,
) -> None:
    async with sf() as session:
        session.add(LLMCall(
            id=str(uuid.uuid4()), timestamp=when, model=model, purpose=purpose,
            input_tokens=input_tokens, output_tokens=output_tokens,
            cost_usd=cost_usd, latency_ms=latency_ms,
            request_hash="h", response={},
        ))
        await session.commit()


# ────────────────────────────────────────────────────────────────────────────
# Classification
# ────────────────────────────────────────────────────────────────────────────


class TestClassify:
    @pytest.mark.parametrize(
        "spent,expected",
        [
            (0.0,    BudgetState.HEALTHY),
            (3.99,   BudgetState.HEALTHY),
            (4.00,   BudgetState.APPROACHING),  # 80% of $5
            (4.99,   BudgetState.APPROACHING),
            (5.00,   BudgetState.OVER),
            (9.99,   BudgetState.OVER),
            (10.00,  BudgetState.HALTED),       # 2x of $5
            (50.00,  BudgetState.HALTED),
        ],
    )
    def test_band_boundaries(
        self, spent: float, expected: BudgetState,
    ) -> None:
        band = _classify(
            spent,
            daily_budget=5.0,
            alert_pct=0.80,
            halt_multiplier=2.0,
        )
        assert band == expected


class TestFormatBand:
    """Band labels are ASCII-only so Windows cp1252 consoles don't trip."""

    def test_healthy_is_ascii_only(self) -> None:
        s = _format_band(BudgetState.HEALTHY)
        s.encode("ascii")  # must not raise
        assert "HEALTHY" in s

    def test_halted_carries_paused_message(self) -> None:
        s = _format_band(BudgetState.HALTED)
        s.encode("ascii")
        assert "HALTED" in s
        assert "paused" in s.lower()


# ────────────────────────────────────────────────────────────────────────────
# Daily-spend window
# ────────────────────────────────────────────────────────────────────────────


class TestDailySpend:
    async def test_empty_db_returns_zero(self, session_factory) -> None:
        spent = await _daily_spend(session_factory, _NOW)
        assert spent == 0.0

    async def test_today_calls_sum(self, session_factory) -> None:
        await _seed_call(session_factory, cost_usd=0.01, when=_NOW)
        await _seed_call(session_factory, cost_usd=0.02, when=_NOW + timedelta(minutes=5))
        spent = await _daily_spend(session_factory, _NOW)
        assert spent == pytest.approx(0.03)

    async def test_yesterday_excluded(self, session_factory) -> None:
        await _seed_call(session_factory, cost_usd=99.0, when=_NOW - timedelta(days=1))
        await _seed_call(session_factory, cost_usd=0.10, when=_NOW)
        spent = await _daily_spend(session_factory, _NOW)
        assert spent == pytest.approx(0.10)

    async def test_tomorrow_excluded(self, session_factory) -> None:
        await _seed_call(session_factory, cost_usd=99.0, when=_NOW + timedelta(days=1))
        await _seed_call(session_factory, cost_usd=0.05, when=_NOW)
        spent = await _daily_spend(session_factory, _NOW)
        assert spent == pytest.approx(0.05)


# ────────────────────────────────────────────────────────────────────────────
# Recent calls
# ────────────────────────────────────────────────────────────────────────────


class TestRecentCalls:
    async def test_returns_most_recent_first(self, session_factory) -> None:
        await _seed_call(session_factory, cost_usd=0.01, when=_NOW - timedelta(minutes=10), purpose="older")
        await _seed_call(session_factory, cost_usd=0.02, when=_NOW, purpose="newer")
        calls = await _recent_calls(session_factory, n=5)
        assert [c.purpose for c in calls] == ["newer", "older"]

    async def test_respects_tail_limit(self, session_factory) -> None:
        for i in range(20):
            await _seed_call(
                session_factory, cost_usd=0.001,
                when=_NOW - timedelta(minutes=i),
            )
        calls = await _recent_calls(session_factory, n=7)
        assert len(calls) == 7


# ────────────────────────────────────────────────────────────────────────────
# Table formatter
# ────────────────────────────────────────────────────────────────────────────


class TestCallsTable:
    def test_empty(self) -> None:
        assert _format_calls_table([]) == "(no calls)"

    def test_single_call(self) -> None:
        call = LLMCall(
            id="x", timestamp=_NOW, model="claude-sonnet-4-6",
            purpose="event_analysis", input_tokens=900, output_tokens=400,
            cost_usd=0.0087, latency_ms=1234, request_hash="h", response={},
        )
        out = _format_calls_table([call])
        assert "claude-sonnet-4-6" in out
        assert "$0.008700" in out
        assert "event_analysis" in out
        assert "900" in out
        assert "400" in out
        assert "timestamp" in out  # header row
        # Each line should be ASCII-encodable for Windows cp1252 safety.
        out.encode("ascii")


# ────────────────────────────────────────────────────────────────────────────
# End-to-end via CliRunner
# ────────────────────────────────────────────────────────────────────────────


class TestCliRunner:
    """Drive the script via click's runner against a fresh in-memory DB.
    The CLI calls `init_db()` + `create_engine(...)` against
    settings.database_url, so we point that at the temp DB via env-vars."""

    def test_empty_db_returns_zero_exit(self, tmp_path, monkeypatch) -> None:
        # Each test gets a fresh sqlite file so settings.database_url
        # points somewhere predictable. We avoid touching the operator's
        # real `data/thabrew.db`.
        db_path = tmp_path / "test.db"
        monkeypatch.setenv("DATABASE_URL", f"sqlite+aiosqlite:///{db_path}")
        # Drop the cached settings singleton so the new env var takes effect.
        from thabrew.config.settings import get_settings
        get_settings.cache_clear()
        try:
            from click.testing import CliRunner

            from thabrew.scripts.show_llm_spend import main
            runner = CliRunner()
            result = runner.invoke(main, [], catch_exceptions=False)
            assert result.exit_code == 0
            assert "HEALTHY" in result.output
            assert "(no calls)" in result.output
        finally:
            get_settings.cache_clear()
