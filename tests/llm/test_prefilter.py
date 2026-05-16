"""Tests for `thabrew.llm.prefilter.pre_filter_items`.

Cover:
  - Permissive defaults: zero-config run filters only by age + dedup.
  - Age filter: stale items dropped.
  - Dedup accepts any Container[str]: set, frozenset, dict_keys, custom.
  - Symbol relevance: passes via item.symbols intersection.
  - Symbol relevance: passes via content regex (word-boundary, case-
    insensitive) with optional aliases.
  - polymarket_market items pass when allowed, dropped when disabled.
  - Ordering preserved.
  - Filter does not mutate seen_ids.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest

from thabrew.llm.prefilter import RelevanceConfig, pre_filter_items
from thabrew.llm.schemas import FeedItem

# ────────────────────────────────────────────────────────────────────────────
# Fixtures
# ────────────────────────────────────────────────────────────────────────────


_NOW = datetime(2026, 5, 14, 12, 0, tzinfo=UTC)


def _item(
    *,
    id: str = "i-1",
    type: str = "news",
    age_minutes: float = 5.0,
    symbols: list[str] | None = None,
    content: str = "some news content here long enough to be meaningful.",
    source: str = "coindesk",
    polymarket_meta: dict | None = None,
) -> FeedItem:
    return FeedItem(
        id=id,
        type=type,  # type: ignore[arg-type]
        timestamp=_NOW - timedelta(minutes=age_minutes),
        symbols=symbols or [],
        content=content,
        source=source,
        polymarket_meta=polymarket_meta,
    )


# ────────────────────────────────────────────────────────────────────────────
# Defaults (permissive)
# ────────────────────────────────────────────────────────────────────────────


class TestDefaults:
    def test_zero_config_passes_fresh_item(self) -> None:
        """No config, no seen_ids, no universe -> a fresh item passes."""
        out = pre_filter_items(
            [_item()], seen_ids=set(), now=_NOW,
        )
        assert len(out) == 1

    def test_default_config_is_permissive_on_symbol_check(self) -> None:
        """RelevanceConfig() (no universe) accepts items regardless of
        whether their content mentions a symbol."""
        items = [
            _item(id="a", symbols=[], content="random news about widgets"),
            _item(id="b", symbols=["BTC"], content="BTC at 80k"),
        ]
        out = pre_filter_items(items, seen_ids=set(), now=_NOW)
        assert [i.id for i in out] == ["a", "b"]

    def test_default_max_age_60_minutes(self) -> None:
        items = [
            _item(id="fresh", age_minutes=30.0),
            _item(id="stale", age_minutes=90.0),
        ]
        out = pre_filter_items(items, seen_ids=set(), now=_NOW)
        assert [i.id for i in out] == ["fresh"]


# ────────────────────────────────────────────────────────────────────────────
# Age filter
# ────────────────────────────────────────────────────────────────────────────


class TestAgeFilter:
    def test_boundary_passes(self) -> None:
        """Item exactly at the cutoff is kept (strict less-than drops)."""
        items = [_item(id="at-boundary", age_minutes=60.0)]
        out = pre_filter_items(items, seen_ids=set(), now=_NOW)
        assert len(out) == 1

    def test_just_over_dropped(self) -> None:
        items = [_item(id="just-over", age_minutes=60.0001)]
        out = pre_filter_items(items, seen_ids=set(), now=_NOW)
        assert out == []

    def test_future_dated_items_pass(self) -> None:
        """Clock skew on a source feed shouldn't drop the item."""
        items = [_item(id="future", age_minutes=-5.0)]  # 5 min in the future
        out = pre_filter_items(items, seen_ids=set(), now=_NOW)
        assert len(out) == 1

    def test_custom_max_age(self) -> None:
        items = [
            _item(id="a", age_minutes=10.0),
            _item(id="b", age_minutes=20.0),
            _item(id="c", age_minutes=40.0),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(max_age_minutes=15.0),
        )
        assert [i.id for i in out] == ["a"]


# ────────────────────────────────────────────────────────────────────────────
# Dedup against any Container[str]
# ────────────────────────────────────────────────────────────────────────────


class TestDedupContainer:
    def test_set(self) -> None:
        items = [_item(id="seen"), _item(id="new")]
        out = pre_filter_items(items, seen_ids={"seen"}, now=_NOW)
        assert [i.id for i in out] == ["new"]

    def test_frozenset(self) -> None:
        items = [_item(id="seen"), _item(id="new")]
        out = pre_filter_items(items, seen_ids=frozenset({"seen"}), now=_NOW)
        assert [i.id for i in out] == ["new"]

    def test_dict_keys_view(self) -> None:
        seen_db_rows = {"seen": "row-1", "another": "row-2"}
        items = [_item(id="seen"), _item(id="new")]
        out = pre_filter_items(items, seen_ids=seen_db_rows.keys(), now=_NOW)
        assert [i.id for i in out] == ["new"]

    def test_custom_container(self) -> None:
        """Anything with __contains__ works."""

        class _DBSeen:
            def __contains__(self, key: object) -> bool:
                return key == "from-db"

        items = [_item(id="from-db"), _item(id="not-from-db")]
        out = pre_filter_items(items, seen_ids=_DBSeen(), now=_NOW)
        assert [i.id for i in out] == ["not-from-db"]

    def test_does_not_mutate_seen_ids(self) -> None:
        """The filter must never add to the caller's seen_ids container."""
        seen: set[str] = {"existing"}
        items = [_item(id="new-1"), _item(id="new-2")]
        pre_filter_items(items, seen_ids=seen, now=_NOW)
        assert seen == {"existing"}


# ────────────────────────────────────────────────────────────────────────────
# Symbol relevance — universe configured
# ────────────────────────────────────────────────────────────────────────────


class TestRelevanceUniverse:
    def test_pass_via_item_symbols_intersection(self) -> None:
        items = [
            _item(id="hit", symbols=["BTC"], content="news here"),
            _item(id="miss", symbols=["DOGE"], content="news here"),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(universe_symbols=frozenset({"BTC", "ETH"})),
        )
        assert [i.id for i in out] == ["hit"]

    def test_pass_via_content_match(self) -> None:
        items = [
            _item(id="hit", symbols=[], content="BTC just hit 80k"),
            _item(id="miss", symbols=[], content="silver up 3% today"),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(universe_symbols=frozenset({"BTC", "ETH"})),
        )
        assert [i.id for i in out] == ["hit"]

    def test_content_match_is_case_insensitive(self) -> None:
        items = [_item(id="lower", symbols=[], content="btc rallied today")]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(universe_symbols=frozenset({"BTC"})),
        )
        assert len(out) == 1

    def test_content_match_word_boundary(self) -> None:
        """BTC must not match PBTC or BTCE."""
        items = [
            _item(id="false-prefix", content="PBTC token launches today"),
            _item(id="false-suffix", content="BTCE exchange shuts down"),
            _item(id="real", content="BTC at all-time high"),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(universe_symbols=frozenset({"BTC"})),
        )
        assert [i.id for i in out] == ["real"]

    def test_aliases_match(self) -> None:
        items = [
            _item(id="bitcoin", content="Bitcoin investors are bullish"),
            _item(id="ethereum", content="Ethereum upgrade ships next week"),
            _item(id="unrelated", content="Federal Reserve announces"),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(
                universe_symbols=frozenset({"BTC", "ETH"}),
                symbol_aliases={
                    "BTC": ["Bitcoin"],
                    "ETH": ["Ethereum", "Ether"],
                },
            ),
        )
        assert [i.id for i in out] == ["bitcoin", "ethereum"]

    def test_aliases_case_insensitive(self) -> None:
        items = [_item(id="lc", content="bitcoin trading flat")]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(
                universe_symbols=frozenset({"BTC"}),
                symbol_aliases={"BTC": ["Bitcoin"]},
            ),
        )
        assert len(out) == 1

    def test_no_universe_keeps_all_items(self) -> None:
        items = [
            _item(id="a", content="something irrelevant"),
            _item(id="b", content="another irrelevant thing"),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(universe_symbols=None),
        )
        assert [i.id for i in out] == ["a", "b"]

    def test_empty_universe_drops_non_polymarket(self) -> None:
        """An empty (but not None) universe means 'no symbols are
        relevant'. Only polymarket_market items survive (default-allowed)."""
        items = [
            _item(id="news", symbols=["BTC"], content="BTC"),
            _item(id="pm", type="polymarket_market", content="market"),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(universe_symbols=frozenset()),
        )
        assert [i.id for i in out] == ["pm"]


# ────────────────────────────────────────────────────────────────────────────
# Polymarket pass-through
# ────────────────────────────────────────────────────────────────────────────


class TestPolymarketPassThrough:
    def test_polymarket_market_passes_with_universe(self) -> None:
        """A polymarket_market item passes the symbol check even when
        its content has no universe-matching token."""
        items = [
            _item(
                id="pm",
                type="polymarket_market",
                content="Will the Fed cut rates in June 2026?",
            ),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(universe_symbols=frozenset({"BTC"})),
        )
        assert len(out) == 1

    def test_polymarket_market_disabled_drops_them(self) -> None:
        items = [
            _item(
                id="pm",
                type="polymarket_market",
                content="Will the Fed cut rates in June 2026?",
            ),
        ]
        out = pre_filter_items(
            items, seen_ids=set(), now=_NOW,
            config=RelevanceConfig(
                universe_symbols=frozenset({"BTC"}),
                allow_polymarket_items=False,
            ),
        )
        assert out == []

    def test_polymarket_market_still_age_filtered(self) -> None:
        """The polymarket bypass is for the SYMBOL check only — age
        and dedup still apply."""
        items = [
            _item(
                id="stale-pm",
                type="polymarket_market",
                age_minutes=90.0,
                content="market",
            ),
        ]
        out = pre_filter_items(items, seen_ids=set(), now=_NOW)
        assert out == []


# ────────────────────────────────────────────────────────────────────────────
# Ordering + misc
# ────────────────────────────────────────────────────────────────────────────


class TestMisc:
    def test_input_order_preserved(self) -> None:
        items = [_item(id=str(i)) for i in range(5)]
        out = pre_filter_items(items, seen_ids=set(), now=_NOW)
        assert [i.id for i in out] == ["0", "1", "2", "3", "4"]

    def test_empty_input(self) -> None:
        assert pre_filter_items([], seen_ids=set(), now=_NOW) == []

    def test_generator_input(self) -> None:
        """Filter accepts Iterable, not just list — consume a generator."""
        def gen():
            for i in range(3):
                yield _item(id=f"g-{i}")

        out = pre_filter_items(gen(), seen_ids=set(), now=_NOW)
        assert [i.id for i in out] == ["g-0", "g-1", "g-2"]


# ────────────────────────────────────────────────────────────────────────────
# RelevanceConfig validation
# ────────────────────────────────────────────────────────────────────────────


class TestRelevanceConfig:
    def test_max_age_must_be_positive(self) -> None:
        with pytest.raises(ValueError, match="max_age_minutes"):
            RelevanceConfig(max_age_minutes=0.0)

    def test_negative_max_age_rejected(self) -> None:
        with pytest.raises(ValueError, match="max_age_minutes"):
            RelevanceConfig(max_age_minutes=-1.0)

    def test_default_config_constructs_clean(self) -> None:
        cfg = RelevanceConfig()
        assert cfg.max_age_minutes == 60.0
        assert cfg.universe_symbols is None
        assert cfg.symbol_aliases == {}
        assert cfg.allow_polymarket_items is True
