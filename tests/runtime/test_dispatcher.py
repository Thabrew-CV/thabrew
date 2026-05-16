"""Tests for `thabrew.runtime.dispatcher.VenueDispatcher`."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from thabrew.runtime.dispatcher import UnknownVenue, VenueDispatcher


def _fake_om(paper: bool):
    om = MagicMock()
    om.paper = paper
    return om


def test_dispatcher_refuses_empty():
    with pytest.raises(ValueError, match="at least one"):
        VenueDispatcher(order_managers={})


def test_dispatcher_refuses_mixed_paper_live():
    with pytest.raises(ValueError, match="cannot mix"):
        VenueDispatcher(
            order_managers={
                "hyperliquid": _fake_om(paper=True),
                "bybit": _fake_om(paper=False),
            }
        )


def test_dispatcher_routes_by_venue():
    om_hl = _fake_om(paper=True)
    dispatcher = VenueDispatcher(order_managers={"hyperliquid": om_hl})
    assert dispatcher.order_manager_for("hyperliquid") is om_hl
    assert dispatcher.paper is True
    assert dispatcher.venues == ["hyperliquid"]


def test_dispatcher_unknown_venue_raises():
    dispatcher = VenueDispatcher(order_managers={"hyperliquid": _fake_om(paper=True)})
    with pytest.raises(UnknownVenue, match="bybit"):
        dispatcher.order_manager_for("bybit")
