"""Venue dispatcher — Phase 5.

Maps `signal.venue` plus current mode to an `OrderManager`. Strategies
never see this; they emit venue-tagged signals and the dispatcher routes
them to the right execution wire. In Phase 5 paper-mode there is exactly
one wire (paper-on-HL), but the shape is identical to live mode (one
wire per venue) so Phase 6 needs no restructuring.

Construction is deliberately explicit — the caller passes a
`{venue: OrderManager}` mapping rather than this module touching env
config. That keeps test setup obvious and the live/paper branch decision
in one place (`main.py`).
"""

from __future__ import annotations

import logging

from thabrew.execution.order_manager import OrderManager

_log = logging.getLogger(__name__)


class UnknownVenue(LookupError):
    """Raised when no OrderManager is wired for the signal's venue."""


class VenueDispatcher:
    """`signal.venue` → OrderManager router."""

    def __init__(
        self,
        *,
        order_managers: dict[str, OrderManager],
    ) -> None:
        if not order_managers:
            raise ValueError("VenueDispatcher requires at least one OrderManager")
        self._order_managers = dict(order_managers)
        # Consistency check — refuse to compose paper and live in one runtime.
        # Mixed modes would defeat the per-row paper flag's reporting value.
        modes = {om.paper for om in self._order_managers.values()}
        if len(modes) > 1:
            raise ValueError(
                "VenueDispatcher cannot mix paper and live OrderManagers; "
                "all clients must agree on mode"
            )
        self._paper = next(iter(modes))

    @property
    def paper(self) -> bool:
        return self._paper

    @property
    def venues(self) -> list[str]:
        return sorted(self._order_managers)

    def order_manager_for(self, venue: str) -> OrderManager:
        try:
            return self._order_managers[venue]
        except KeyError:
            raise UnknownVenue(
                f"no OrderManager wired for venue {venue!r}; "
                f"have {sorted(self._order_managers)!r}"
            ) from None


__all__ = ["UnknownVenue", "VenueDispatcher"]
