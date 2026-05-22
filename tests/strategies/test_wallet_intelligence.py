"""Tests for the survivorship-aware wallet scorer (POLYMARKET-STRATEGY §2A)."""

from __future__ import annotations

from thabrew.strategies.wallet_intelligence import (
    WalletScoreConfig,
    WalletStats,
    score_wallet,
    score_wallets,
    shortlist,
)


def _stats(**over) -> WalletStats:
    base = dict(
        wallet="0xabc", trade_count=400, roi=0.30, last_trade_age_days=3.0,
        pnl_concentration=0.2, category="macro",
    )
    base.update(over)
    return WalletStats(**base)


class TestHardGates:
    def test_clean_wallet_passes(self):
        s = score_wallet(_stats(), WalletScoreConfig())
        assert s.passes is True
        assert "confirmation signal" in s.notes

    def test_thin_sample_fails(self):
        s = score_wallet(_stats(trade_count=5), WalletScoreConfig())
        assert s.passes is False and "thin sample" in s.notes

    def test_negative_roi_fails(self):
        s = score_wallet(_stats(roi=-0.1), WalletScoreConfig())
        assert s.passes is False and "ROI below floor" in s.notes

    def test_stale_fails(self):
        s = score_wallet(_stats(last_trade_age_days=90), WalletScoreConfig())
        assert s.passes is False and "stale" in s.notes

    def test_one_bet_luck_fails(self):
        # The single best luck-filter: most profit from one bet.
        s = score_wallet(_stats(pnl_concentration=0.9), WalletScoreConfig())
        assert s.passes is False and "one-bet luck" in s.notes


class TestScoring:
    def test_score_in_unit_range(self):
        assert 0.0 <= score_wallet(_stats(), WalletScoreConfig()).score <= 1.0

    def test_more_trades_scores_higher(self):
        cfg = WalletScoreConfig()
        lo = score_wallet(_stats(trade_count=60), cfg).score
        hi = score_wallet(_stats(trade_count=400), cfg).score
        assert hi > lo

    def test_lower_concentration_scores_higher(self):
        cfg = WalletScoreConfig()
        diverse = score_wallet(_stats(pnl_concentration=0.1), cfg).score
        concentrated = score_wallet(_stats(pnl_concentration=0.45), cfg).score
        assert diverse > concentrated

    def test_recent_scores_higher(self):
        cfg = WalletScoreConfig()
        fresh = score_wallet(_stats(last_trade_age_days=1), cfg).score
        old = score_wallet(_stats(last_trade_age_days=25), cfg).score
        assert fresh > old


class TestRankingAndShortlist:
    def test_ranked_best_first(self):
        a = _stats(wallet="weak", trade_count=60, roi=0.05,
                   last_trade_age_days=20, pnl_concentration=0.45)
        b = _stats(wallet="strong", trade_count=400, roi=0.6,
                   last_trade_age_days=2, pnl_concentration=0.1)
        ranked = score_wallets([a, b])
        assert ranked[0].wallet == "strong"

    def test_shortlist_excludes_failures(self):
        good = _stats(wallet="good")
        bad = _stats(wallet="bad", trade_count=3)  # thin sample
        sl = shortlist([good, bad])
        assert [w.wallet for w in sl] == ["good"]

    def test_shortlist_limit(self):
        many = [_stats(wallet=f"w{i}") for i in range(5)]
        assert len(shortlist(many, limit=2)) == 2

    def test_empty_is_empty(self):
        assert score_wallets([]) == []
        assert shortlist([]) == []
