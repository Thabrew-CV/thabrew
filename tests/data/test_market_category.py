"""Tests for the pure market-category classifier (POLYMARKET-STRATEGY §2I)."""

from __future__ import annotations

import pytest

from thabrew.data.market_category import (
    CATEGORIES,
    classify_category,
    normalize_gamma_category,
)


class TestNormalizeGamma:
    @pytest.mark.parametrize("raw,expected", [
        ("Crypto", "crypto"),
        ("US-Politics", "politics"),
        ("Elections", "politics"),
        ("NBA", "sports"),
        ("Economics", "macro"),
        ("Pop-Culture", "culture"),
        ("pop culture", "culture"),
        ("crypto", "crypto"),          # bare bucket passes through
    ])
    def test_known_maps(self, raw, expected):
        assert normalize_gamma_category(raw) == expected

    @pytest.mark.parametrize("raw", [None, "", "   ", "weather", "misc"])
    def test_unknown_is_none(self, raw):
        assert normalize_gamma_category(raw) is None


class TestClassify:
    def test_gamma_category_wins_over_keywords(self):
        # Slug screams crypto, but Gamma says politics → trust Gamma.
        assert classify_category(
            "btc-100k", "Will BTC hit 100k?", gamma_category="Politics",
        ) == "politics"

    @pytest.mark.parametrize("slug,expected", [
        ("nba-finals-2026-lakers", "sports"),
        ("trump-wins-2028", "politics"),
        ("fed-cuts-june-2026", "macro"),
        ("btc-above-100k-eoy", "crypto"),
        ("oscars-best-picture-2027", "culture"),
        ("will-it-rain-in-london", "other"),
    ])
    def test_keyword_fallback(self, slug, expected):
        assert classify_category(slug) == expected

    def test_macro_beats_crypto_on_fed(self):
        # A Fed market that mentions crypto should still file as macro.
        assert classify_category(
            "fed-rate-decision", "Does the Fed cut while BTC rallies?",
        ) == "macro"

    def test_question_used_when_slug_opaque(self):
        assert classify_category(
            "market-0x1234", "Who wins the Super Bowl?",
        ) == "sports"

    def test_empty_is_other(self):
        assert classify_category("", "") == "other"
        assert classify_category(None, None) == "other"

    def test_always_returns_a_valid_bucket(self):
        for s in ("random-thing", "fed", "nba", "trump", "btc", "oscars", ""):
            assert classify_category(s) in CATEGORIES
