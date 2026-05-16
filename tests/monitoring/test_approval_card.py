"""Tests for `thabrew.monitoring.approval_card.render_approval_card`.

Pure-function rendering of LLMProposal -> Telegram message body.
Goldens cover the three venue paths: perp, polymarket, hedge.
"""

from __future__ import annotations

from tests.llm._goldens import assert_golden_text
from thabrew.llm.schemas import HedgeLeg, LLMProposal
from thabrew.monitoring.approval_card import render_approval_card

_EQUITY_USD = 1000.0


# ────────────────────────────────────────────────────────────────────────────
# Goldens (one per venue path)
# ────────────────────────────────────────────────────────────────────────────


def test_perp_proposal_card_golden() -> None:
    proposal = LLMProposal(
        item_ids=["cp-1", "wa-1"],
        venue="hyperliquid",
        symbol_or_market="BTC",
        side="long",
        thesis="BTC trades above $82,000 by Friday close.",
        catalyst="Fidelity reports $312M ETF inflow over past 24h.",
        confidence=0.85,
        time_horizon_hours=48,
        suggested_stop_pct=0.03,
        suggested_tp_pct=0.07,
        risk_flags=["thin_book_below_77k", "fomc_in_3_days"],
    )
    card = render_approval_card(proposal, account_equity_usd=_EQUITY_USD)
    assert_golden_text("approval_card_perp_basic.txt", card)


def test_polymarket_proposal_card_golden() -> None:
    proposal = LLMProposal(
        item_ids=["gamma-1", "cd-1"],
        venue="polymarket",
        symbol_or_market="fed-cuts-june-2026",
        side="yes",
        thesis="Polymarket 'Fed cuts June' YES resolves to $1.00.",
        catalyst="Powell dovish testimony + soft CPI + Treasury yields rolling over.",
        confidence=0.90,
        time_horizon_hours=36 * 24,
        polymarket_entry_price_max=0.15,
        polymarket_target_price=0.40,
        risk_flags=["assumes_no_fomc_schedule_change"],
    )
    card = render_approval_card(proposal, account_equity_usd=_EQUITY_USD)
    assert_golden_text("approval_card_polymarket_basic.txt", card)


def test_hedge_proposal_card_golden() -> None:
    proposal = LLMProposal(
        item_ids=["cd-1", "gamma-2"],
        venue="hedge",
        symbol_or_market="BTC + ETF-NO hedge",
        thesis="BTC closes above $85k OR ETF-NO resolves YES — one wins.",
        catalyst="Spot ETF decision Friday.",
        confidence=0.80,
        time_horizon_hours=72,
        hedge_legs=[
            HedgeLeg(
                venue="hyperliquid", symbol_or_market="BTC", side="long",
                suggested_stop_pct=0.02, suggested_tp_pct=0.05,
            ),
            HedgeLeg(
                venue="polymarket", symbol_or_market="etf-approved-no",
                side="yes",
                polymarket_entry_price_max=0.30,
                polymarket_target_price=0.60,
            ),
        ],
    )
    card = render_approval_card(proposal, account_equity_usd=_EQUITY_USD)
    assert_golden_text("approval_card_hedge_basic.txt", card)


# ────────────────────────────────────────────────────────────────────────────
# Tier mapping sanity (renderer mirrors risk-manager table)
# ────────────────────────────────────────────────────────────────────────────


def test_tier_pct_visible_in_card_at_each_band() -> None:
    """Probe each confidence band — the rendered tier % must match the
    risk-manager table from docs/03-risk-rules.md."""
    bands = [
        (0.65, "5% tier"),
        (0.75, "10% tier"),
        (0.85, "15% tier"),
        (0.95, "25% tier"),
    ]
    for conf, expected_label in bands:
        proposal = LLMProposal(
            item_ids=["i-1"],
            venue="hyperliquid",
            symbol_or_market="BTC",
            side="long",
            thesis="BTC reaches $82,000 by close.",
            catalyst="catalyst text",
            confidence=conf,
            time_horizon_hours=24,
            suggested_stop_pct=0.02,
            suggested_tp_pct=0.05,
        )
        card = render_approval_card(proposal, account_equity_usd=_EQUITY_USD)
        assert expected_label in card, (
            f"confidence={conf} should produce {expected_label!r} in card"
        )


def test_polymarket_card_calls_out_phase_7_5_gating() -> None:
    """Operator must see clearly that polymarket execution is deferred."""
    proposal = LLMProposal(
        item_ids=["i-1"],
        venue="polymarket",
        symbol_or_market="fed-cuts-june-2026",
        side="yes",
        thesis="Fed cuts June YES resolves to $1.00.",
        catalyst="Powell testimony",
        confidence=0.85,
        time_horizon_hours=24 * 30,
        polymarket_entry_price_max=0.15,
        polymarket_target_price=0.40,
    )
    card = render_approval_card(proposal, account_equity_usd=_EQUITY_USD)
    assert "Phase 7.5" in card
    assert "dispatcher rejects" in card


def test_hedge_card_calls_out_phase_7_5_gating() -> None:
    proposal = LLMProposal(
        item_ids=["i-1"],
        venue="hedge",
        symbol_or_market="BTC + ETF-NO",
        thesis="BTC closes above $85k OR ETF-NO resolves YES.",
        catalyst="ETF decision",
        confidence=0.80,
        time_horizon_hours=72,
        hedge_legs=[
            HedgeLeg(
                venue="hyperliquid", symbol_or_market="BTC", side="long",
                suggested_stop_pct=0.02, suggested_tp_pct=0.05,
            ),
            HedgeLeg(
                venue="polymarket", symbol_or_market="x", side="yes",
                polymarket_entry_price_max=0.30,
                polymarket_target_price=0.60,
            ),
        ],
    )
    card = render_approval_card(proposal, account_equity_usd=_EQUITY_USD)
    assert "Phase 7.5" in card


def test_perp_card_does_not_mention_phase_7_5() -> None:
    """Perp execution is live, the card must not surface the gating
    notice."""
    proposal = LLMProposal(
        item_ids=["i-1"],
        venue="hyperliquid",
        symbol_or_market="BTC",
        side="long",
        thesis="BTC closes above $82k by Friday.",
        catalyst="ETF inflow data",
        confidence=0.75,
        time_horizon_hours=24,
        suggested_stop_pct=0.02,
        suggested_tp_pct=0.05,
    )
    card = render_approval_card(proposal, account_equity_usd=_EQUITY_USD)
    assert "Phase 7.5" not in card
