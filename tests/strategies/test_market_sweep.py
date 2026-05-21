"""Tests for the proactive market-sweep strategy (Phase A layer 3)."""

from __future__ import annotations

from datetime import UTC, datetime
from unittest.mock import AsyncMock, MagicMock

import pytest

from thabrew.llm.prompts.market_sweep import render_market_sweep_prompt
from thabrew.llm.schemas import LLMProposal
from thabrew.strategies.market_sweep import MarketSweepStrategy


def _make_candles(n: int = 24, base: float = 80_000.0) -> list:
    """Build N MagicMock candle objects matching the HyperliquidReadClient
    return shape (Candle has timestamp/open/high/low/close/volume attrs)."""
    out = []
    for i in range(n):
        c = MagicMock()
        c.timestamp = datetime(2026, 5, 21, i, 0, tzinfo=UTC)
        c.open = base + i * 10
        c.high = base + i * 10 + 50
        c.low = base + i * 10 - 50
        c.close = base + i * 10 + 25
        c.volume = 1000 + i * 50
        out.append(c)
    return out


def _make_proposal(symbol: str = "BTC", confidence: float = 0.72) -> LLMProposal:
    return LLMProposal(
        item_ids=["sweep-input"],
        venue="hyperliquid",
        symbol_or_market=symbol,
        side="long",
        confidence=confidence,
        thesis="momentum continuation on 2x volume",
        catalyst="market_sweep - momentum-continuation",
        time_horizon_hours=12,
        suggested_stop_pct=0.02,
        suggested_tp_pct=0.06,
    )


# --- Prompt ---------------------------------------------------------------


def test_render_market_sweep_prompt_smoke() -> None:
    system, user = render_market_sweep_prompt(
        symbol="BTC",
        candles=[{
            "ts": "2026-05-21 12:00",
            "open": 80_000.0, "high": 80_200.0, "low": 79_900.0,
            "close": 80_150.0, "volume": 1234.0,
        }],
        funding_rate_now=0.00005,
        funding_rate_24h_avg=0.00003,
        account_equity_usd=56.0,
    )
    assert "BTC" in user
    assert "80,150" in user.replace(".0", "") or "80150" in user.replace(",", "")
    # Sanity that the system prompt loaded - venture-philosophy line.
    assert "confidence" in system.lower()
    assert "+0.50 bps" in user          # current funding rendered
    assert "$56.00" in user             # equity reference


def test_render_market_sweep_prompt_requires_symbol_and_candles() -> None:
    with pytest.raises(ValueError, match="symbol"):
        render_market_sweep_prompt(
            symbol="",
            candles=[{"ts": "x", "open": 1, "high": 1, "low": 1, "close": 1, "volume": 1}],
        )
    with pytest.raises(ValueError, match="candles"):
        render_market_sweep_prompt(symbol="BTC", candles=[])


# --- Strategy lifecycle ---------------------------------------------------


def test_market_sweep_requires_symbols() -> None:
    with pytest.raises(ValueError, match="symbol"):
        MarketSweepStrategy(
            read_client=MagicMock(),
            llm_client=MagicMock(),
            approval_submit=AsyncMock(),
            symbols=[],
            interval_s=3600.0,
        )


def test_market_sweep_requires_positive_interval() -> None:
    with pytest.raises(ValueError, match="interval"):
        MarketSweepStrategy(
            read_client=MagicMock(),
            llm_client=MagicMock(),
            approval_submit=AsyncMock(),
            symbols=["BTC"],
            interval_s=0,
        )


# --- tick_once ------------------------------------------------------------


@pytest.mark.asyncio
async def test_tick_once_submits_proposals(monkeypatch: pytest.MonkeyPatch) -> None:
    """Happy path: fetch candles, LLM returns proposal, submit called."""
    read = MagicMock()
    read.fetch_candles = AsyncMock(return_value=_make_candles())
    read.fetch_funding_history = AsyncMock(return_value=[])

    llm = MagicMock()
    llm.call = AsyncMock(return_value=MagicMock())

    # parse_llm_response is monkeypatched. Real signature:
    # parse_llm_response(args, *, request_hash=None) -> list[LLMProposal].
    proposal = _make_proposal()
    monkeypatch.setattr(
        "thabrew.strategies.market_sweep.parse_llm_response",
        lambda args, request_hash=None: [proposal],
    )

    submit = AsyncMock()
    sweep = MarketSweepStrategy(
        read_client=read, llm_client=llm,
        approval_submit=submit, symbols=["BTC"], interval_s=3600,
    )

    result = await sweep.tick_once()

    assert len(result) == 1
    submit.assert_awaited_once()
    args = submit.call_args.args
    assert args[0].symbol_or_market == "BTC"
    assert args[0].catalyst.startswith("market_sweep")
    # The card should be a non-empty string.
    assert isinstance(args[1], str) and len(args[1]) > 30
    # signal_id is a uuid hex.
    assert isinstance(args[2], str) and len(args[2]) == 32


@pytest.mark.asyncio
async def test_tick_once_no_candles_skips_symbol() -> None:
    """If HL returns no candles for a symbol, skip it (don't call LLM)."""
    read = MagicMock()
    read.fetch_candles = AsyncMock(return_value=[])

    llm = MagicMock()
    llm.call = AsyncMock()

    submit = AsyncMock()
    sweep = MarketSweepStrategy(
        read_client=read, llm_client=llm,
        approval_submit=submit, symbols=["NONE"], interval_s=3600,
    )

    result = await sweep.tick_once()
    assert result == []
    llm.call.assert_not_awaited()
    submit.assert_not_awaited()


@pytest.mark.asyncio
async def test_tick_once_caps_to_one_proposal_per_symbol(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """LLM defying the prompt and returning > 1 proposal - defensive cap."""
    read = MagicMock()
    read.fetch_candles = AsyncMock(return_value=_make_candles())
    read.fetch_funding_history = AsyncMock(return_value=[])

    llm = MagicMock()
    llm.call = AsyncMock(return_value=MagicMock())

    monkeypatch.setattr(
        "thabrew.strategies.market_sweep.parse_llm_response",
        lambda args, request_hash=None: [
            _make_proposal("BTC", 0.72),
            _make_proposal("BTC", 0.68),
        ],
    )

    submit = AsyncMock()
    sweep = MarketSweepStrategy(
        read_client=read, llm_client=llm,
        approval_submit=submit, symbols=["BTC"], interval_s=3600,
    )

    result = await sweep.tick_once()
    assert len(result) == 1
    submit.assert_awaited_once()


@pytest.mark.asyncio
async def test_tick_once_correlation_cap_keeps_highest_confidence(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """5 symbols each propose a long; the per-tick cap keeps only the
    top-2 by confidence (bounds correlated-burst risk)."""
    read = MagicMock()
    read.fetch_candles = AsyncMock(return_value=_make_candles())
    read.fetch_funding_history = AsyncMock(return_value=[])

    llm = MagicMock()
    llm.call = AsyncMock(return_value=MagicMock())

    # Each symbol returns one proposal; confidence varies by symbol so
    # we can assert the cap keeps the strongest.
    confidences = {"BTC": 0.62, "ETH": 0.88, "SOL": 0.71, "BNB": 0.79, "XRP": 0.65}

    def _parse(args, request_hash=None):
        # The strategy calls _analyze_symbol per symbol; we can't see the
        # symbol here, so cycle deterministically via a mutable counter.
        sym = _parse.order.pop(0)
        return [_make_proposal(sym, confidences[sym])]
    _parse.order = ["BTC", "ETH", "SOL", "BNB", "XRP"]
    monkeypatch.setattr(
        "thabrew.strategies.market_sweep.parse_llm_response", _parse,
    )

    submit = AsyncMock()
    sweep = MarketSweepStrategy(
        read_client=read, llm_client=llm, approval_submit=submit,
        symbols=["BTC", "ETH", "SOL", "BNB", "XRP"],
        interval_s=3600, max_proposals_per_tick=2,
    )

    result = await sweep.tick_once()
    assert len(result) == 2
    kept_symbols = {p.symbol_or_market for p in result}
    # ETH (0.88) and BNB (0.79) are the two highest.
    assert kept_symbols == {"ETH", "BNB"}
    assert submit.await_count == 2


@pytest.mark.asyncio
async def test_tick_once_symbol_failure_does_not_block_others(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A symbol whose candle fetch raises shouldn't stop the next symbol."""
    read = MagicMock()

    async def _candles(symbol, timeframe, start_ms, end_ms):
        if symbol == "BAD":
            raise RuntimeError("hl rate-limited")
        return _make_candles()
    read.fetch_candles = AsyncMock(side_effect=_candles)
    read.fetch_funding_history = AsyncMock(return_value=[])

    llm = MagicMock()
    llm.call = AsyncMock(return_value=MagicMock())

    monkeypatch.setattr(
        "thabrew.strategies.market_sweep.parse_llm_response",
        lambda args, request_hash=None: [_make_proposal("ETH")],
    )

    submit = AsyncMock()
    sweep = MarketSweepStrategy(
        read_client=read, llm_client=llm,
        approval_submit=submit, symbols=["BAD", "ETH"], interval_s=3600,
    )

    result = await sweep.tick_once()
    assert len(result) == 1
    assert result[0].symbol_or_market == "ETH"


@pytest.mark.asyncio
async def test_tick_once_tags_catalyst_when_llm_omits_prefix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """If the LLM forgets the `market_sweep` catalyst prefix, the strategy
    adds it so calibration data stays clean."""
    read = MagicMock()
    read.fetch_candles = AsyncMock(return_value=_make_candles())
    read.fetch_funding_history = AsyncMock(return_value=[])

    llm = MagicMock()
    llm.call = AsyncMock(return_value=MagicMock())

    bare = _make_proposal().model_copy(update={"catalyst": "momentum-continuation"})
    monkeypatch.setattr(
        "thabrew.strategies.market_sweep.parse_llm_response",
        lambda args, request_hash=None: [bare],
    )

    submit = AsyncMock()
    sweep = MarketSweepStrategy(
        read_client=read, llm_client=llm,
        approval_submit=submit, symbols=["BTC"], interval_s=3600,
    )

    result = await sweep.tick_once()
    assert len(result) == 1
    assert result[0].catalyst.startswith("market_sweep")
    assert "momentum-continuation" in result[0].catalyst
