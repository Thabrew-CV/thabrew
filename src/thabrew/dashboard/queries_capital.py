"""Capital-flows query — deposits / withdrawals / transfers.

Fetches Hyperliquid's non-funding ledger (`userNonFundingLedgerUpdates`)
so the dashboard can show the operator exactly where equity changes came
from: real capital they added/removed vs trading P&L. This is the
companion to the Today-P&L fix — together they make it impossible to
confuse "I deposited $15" with "I made $15 trading".

Fetched live (the ledger is tiny and changes rarely) with a short
module-level cache so rapid dashboard refreshes don't hammer HL. On any
error the summary degrades gracefully (`available=False`) and the panel
renders an "unavailable" state rather than erroring the whole page.
"""

from __future__ import annotations

import time
from dataclasses import dataclass, field
from datetime import UTC, datetime

import httpx

_MAINNET = "https://api.hyperliquid.xyz/info"
_TESTNET = "https://api.hyperliquid-testnet.xyz/info"

# Module-level cache: {address: (fetched_at_monotonic, summary)}
_CACHE: dict[str, tuple[float, CapitalFlowSummary]] = {}
_CACHE_TTL_S = 60.0


@dataclass(frozen=True)
class CapitalFlow:
    """One ledger entry the operator cares about."""

    timestamp: datetime
    kind: str            # "Deposit" | "Withdrawal" | "Transfer in" | "Transfer out" | raw type
    amount_usd: float
    inflow: bool         # True = money entered the account


@dataclass(frozen=True)
class CapitalFlowSummary:
    flows: list[CapitalFlow] = field(default_factory=list)
    total_deposited_usd: float = 0.0
    total_withdrawn_usd: float = 0.0
    net_capital_usd: float = 0.0
    available: bool = True


# Map raw HL ledger delta types to operator-facing labels + direction.
# inflow=True means it increased the account's USD.
_TYPE_MAP: dict[str, tuple[str, bool]] = {
    "deposit": ("Deposit", True),
    "withdraw": ("Withdrawal", False),
    "receive": ("Transfer in", True),
    "send": ("Transfer out", False),
    "internalTransfer": ("Internal transfer", True),
    "accountClassTransfer": ("Spot/Perps transfer", True),
    "subAccountTransfer": ("Sub-account transfer", True),
}


def _extract_amount(delta: dict) -> float:
    """Pull a USD amount from a ledger delta across its field variants."""
    for key in ("usdc", "usdcValue", "amount"):
        v = delta.get(key)
        if v is not None:
            try:
                return abs(float(v))
            except (TypeError, ValueError):
                continue
    return 0.0


async def capital_flows(
    *,
    address: str | None,
    testnet: bool = False,
    now: datetime | None = None,
) -> CapitalFlowSummary:
    """Fetch + summarise the account's capital-flow ledger.

    Returns an empty `available=False` summary when no address is
    configured or the HL fetch fails.
    """
    if not address:
        return CapitalFlowSummary(available=False)

    # Serve from cache when fresh.
    cached = _CACHE.get(address)
    if cached is not None and (time.monotonic() - cached[0]) < _CACHE_TTL_S:
        return cached[1]

    url = _TESTNET if testnet else _MAINNET
    try:
        async with httpx.AsyncClient(timeout=10.0) as client:
            resp = await client.post(
                url,
                json={"type": "userNonFundingLedgerUpdates", "user": address},
            )
            resp.raise_for_status()
            raw = resp.json()
    except Exception:
        # Degrade gracefully — keep the last good cache if we have one.
        if cached is not None:
            return cached[1]
        return CapitalFlowSummary(available=False)

    flows: list[CapitalFlow] = []
    total_in = 0.0
    total_out = 0.0
    for entry in raw:
        delta = entry.get("delta", {}) or {}
        raw_type = str(delta.get("type", "")) or "unknown"
        label, inflow = _TYPE_MAP.get(raw_type, (raw_type, True))
        amount = _extract_amount(delta)
        if amount <= 0:
            continue
        ts_ms = entry.get("time")
        ts = (
            datetime.fromtimestamp(int(ts_ms) / 1000, tz=UTC)
            if ts_ms is not None
            else (now or datetime.now(UTC))
        )
        flows.append(CapitalFlow(
            timestamp=ts, kind=label, amount_usd=amount, inflow=inflow,
        ))
        # Only count true external deposits/withdrawals toward net capital;
        # internal spot/perps moves net to zero across the account.
        if raw_type == "deposit":
            total_in += amount
        elif raw_type == "withdraw":
            total_out += amount

    # Newest first for display.
    flows.sort(key=lambda f: f.timestamp, reverse=True)

    summary = CapitalFlowSummary(
        flows=flows,
        total_deposited_usd=total_in,
        total_withdrawn_usd=total_out,
        net_capital_usd=total_in - total_out,
        available=True,
    )
    _CACHE[address] = (time.monotonic(), summary)
    return summary


__all__ = ["CapitalFlow", "CapitalFlowSummary", "capital_flows"]
