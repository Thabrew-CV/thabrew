"""Phase 3 testnet acceptance helper — end-to-end smoke test against
Hyperliquid and/or Bybit testnet.

Per docs/07-build-phases.md Phase 3 acceptance:
  - Real order on Hyperliquid testnet with stop attached.
  - Same on Bybit testnet.
  - Mid-trade-kill drill (NOT covered by this script — run manually with
    the main bot loop once Phase 4 wires the entry point).

This script does exactly what unit tests can't: hit the actual venue with
the actual SDK + real (testnet) credentials. It places a tiny market
order with brackets, confirms the position lands in `get_positions()`,
flattens it, confirms the position is gone, prints PASS/FAIL.

Usage:
    python -m thabrew.scripts.testnet_integration_check --venues both
    python -m thabrew.scripts.testnet_integration_check --venues hyperliquid
    python -m thabrew.scripts.testnet_integration_check --venues bybit \\
        --symbol BTCUSDT --quantity 0.001

Required env (in .env):
  - For Hyperliquid: HYPERLIQUID_PRIVATE_KEY, HYPERLIQUID_MAIN_ADDRESS,
    HYPERLIQUID_TESTNET=true
  - For Bybit: BYBIT_API_KEY, BYBIT_API_SECRET, BYBIT_TESTNET=true

This script is intentionally outside the live signal path. It does NOT
talk to the risk manager. It exercises only the execution clients.
"""

from __future__ import annotations

import asyncio
import sys
import time
from dataclasses import dataclass, field

import click

from thabrew.config import configure_logging, get_logger, get_settings
from thabrew.execution.bybit_client import BybitTradingClient
from thabrew.execution.hyperliquid_client import HyperliquidTradingClient
from thabrew.storage.schemas import (
    Balance,
    ExchangePosition,
    OrderPlacementError,
)

# Eventual consistency: how long to wait for the venue to reflect our
# order in subsequent reads before declaring failure.
_SETTLE_SLEEP_S = 3.0


@dataclass
class VenueReport:
    venue: str
    passed: bool = False
    steps: list[str] = field(default_factory=list)
    errors: list[str] = field(default_factory=list)

    def step(self, msg: str) -> None:
        self.steps.append(msg)

    def err(self, msg: str) -> None:
        self.errors.append(msg)
        self.passed = False


def _print_report(reports: list[VenueReport]) -> int:
    """Print human-readable PASS/FAIL summary. Returns exit code 0/1."""
    print()
    print("=" * 60)
    print("Phase 3 testnet integration check — results")
    print("=" * 60)
    any_fail = False
    for r in reports:
        verdict = "PASS" if r.passed else "FAIL"
        print(f"\n[{verdict}] {r.venue}")
        for s in r.steps:
            print(f"  - {s}")
        if r.errors:
            any_fail = True
            print(f"  errors ({len(r.errors)}):")
            for e in r.errors:
                print(f"    ! {e}")
    print()
    print("=" * 60)
    if any_fail:
        print("OVERALL: FAIL")
        return 1
    if not reports:
        print("OVERALL: NO VENUES SELECTED")
        return 1
    print("OVERALL: PASS")
    return 0


async def _check_balance_nonzero(
    client, report: VenueReport, min_equity_usd: float
) -> Balance | None:
    try:
        bal: Balance = await client.get_balance()
    except Exception as exc:
        report.err(f"get_balance failed: {exc}")
        return None
    report.step(
        f"balance: equity=${bal.equity:.2f} available=${bal.available:.2f} "
        f"used=${bal.used_margin:.2f}"
    )
    if bal.equity < min_equity_usd:
        report.err(
            f"insufficient testnet balance: equity ${bal.equity:.2f} < required "
            f"${min_equity_usd:.2f}. Top up the testnet faucet and re-run."
        )
        return None
    return bal


async def _find_position(
    client, symbol: str
) -> ExchangePosition | None:
    positions = await client.get_positions()
    return next((p for p in positions if p.symbol == symbol), None)


async def _wait_for_position(
    client, symbol: str, *, expected_open: bool, settle_s: float = _SETTLE_SLEEP_S,
) -> ExchangePosition | None:
    """Poll get_positions() for up to `settle_s` seconds for the expected state."""
    deadline = time.monotonic() + settle_s
    while time.monotonic() < deadline:
        pos = await _find_position(client, symbol)
        if expected_open and pos is not None:
            return pos
        if not expected_open and pos is None:
            return None
        await asyncio.sleep(0.5)
    return await _find_position(client, symbol)


async def _check_venue(
    *,
    name: str,
    client,
    symbol: str,
    quantity: float,
    stop_pct: float = 0.01,
    tp_pct: float = 0.01,
    min_equity_usd: float = 10.0,
) -> VenueReport:
    report = VenueReport(venue=name, passed=True)

    # 1. Balance.
    bal = await _check_balance_nonzero(client, report, min_equity_usd)
    if bal is None:
        return report

    # 2. Refuse to run if there's already a position on this symbol.
    # Don't want to step on whatever's already there.
    existing = await _find_position(client, symbol)
    if existing is not None:
        report.err(
            f"existing {existing.side} position on {symbol} (qty={existing.quantity}). "
            "Close it manually before running this check."
        )
        return report
    report.step(f"no pre-existing position on {symbol}")

    # 3. Need a reference price for stop/tp computation. Use the venue's
    # own balance/positions API doesn't give us mark price cheaply, so we
    # use a small order placeholder; the client validates internally.
    # For Bybit we can derive from positions after the fill; for HL we can
    # use info.all_mids. To keep this self-contained, we fetch the venue's
    # mid via the client's underlying connection in a venue-specific way.
    try:
        mid = await _get_mark_price(client, symbol)
    except Exception as exc:
        report.err(f"could not read mid price for {symbol}: {exc}")
        return report
    if mid <= 0:
        report.err(f"got non-positive mid price for {symbol}: {mid}")
        return report
    stop_price = mid * (1.0 - stop_pct)
    tp_price = mid * (1.0 + tp_pct)
    report.step(
        f"mid={mid:.4f} → stop={stop_price:.4f} (-{stop_pct:.1%}) "
        f"tp={tp_price:.4f} (+{tp_pct:.1%})"
    )

    # 4. Place market with brackets.
    cloid = f"thab-itest-{int(time.time())}"
    try:
        result = await client.place_market_with_brackets(
            symbol=symbol, side="long", quantity=quantity, leverage=2.0,
            stop_price=stop_price, tp_price=tp_price, client_order_id=cloid,
        )
    except OrderPlacementError as exc:
        report.err(f"place_market_with_brackets failed: {exc.kind} — {exc}")
        return report
    except Exception as exc:
        report.err(f"place_market_with_brackets unexpected error: {exc}")
        return report
    report.step(
        f"entry placed: oid={result.entry_order_id} "
        f"qty={result.filled_quantity} avg_px={result.avg_fill_price:.4f} "
        f"stop_oid={result.stop_order_id} tp_oid={result.tp_order_id}"
    )

    # 5. Confirm position visible.
    open_pos = await _wait_for_position(client, symbol, expected_open=True)
    if open_pos is None:
        report.err(
            f"placed order but position not visible in get_positions() "
            f"after {_SETTLE_SLEEP_S}s"
        )
        # Try to close anyway to leave the account clean.
        import contextlib
        with contextlib.suppress(Exception):
            await client.close_position(symbol)
        return report
    report.step(
        f"position visible: side={open_pos.side} qty={open_pos.quantity} "
        f"entry={open_pos.entry_price:.4f}"
    )

    # 6. Close the position.
    try:
        close_result = await client.close_position(symbol)
    except Exception as exc:
        report.err(f"close_position failed: {exc}")
        return report
    report.step(
        f"close placed: oid={close_result.entry_order_id} "
        f"qty={close_result.filled_quantity} avg_px={close_result.avg_fill_price:.4f}"
    )

    # 7. Confirm position gone.
    leftover = await _wait_for_position(client, symbol, expected_open=False)
    if leftover is not None:
        report.err(
            f"close placed but position still visible: "
            f"qty={leftover.quantity} side={leftover.side}"
        )
        return report
    report.step("position flattened — clean exit")

    report.passed = True
    return report


async def _get_mark_price(client, symbol: str) -> float:
    """Venue-specific mid-price lookup. We avoid adding this to the
    ExchangeClient protocol because it's only needed for this script —
    production code uses cached mark prices from the data layer."""
    venue = getattr(client, "venue", "")
    if venue == "hyperliquid":
        info = client._info
        mids = await asyncio.to_thread(info.all_mids)
        if symbol in mids:
            return float(mids[symbol])
        raise RuntimeError(f"symbol {symbol} not in HL mids")
    if venue == "bybit":
        # Use CCXT fetch_ticker via the sync exchange handle.
        ex = client._exchange
        from thabrew.execution.bybit_client import _to_ccxt_symbol
        ccxt_sym = _to_ccxt_symbol(symbol)
        ticker = await asyncio.to_thread(
            ex.fetch_ticker, ccxt_sym, {"category": "linear"}
        )
        last = ticker.get("last") or ticker.get("close") or ticker.get("info", {}).get("lastPrice")
        if last is None:
            raise RuntimeError(f"no last price for {symbol}")
        return float(last)
    raise RuntimeError(f"unknown venue {venue!r}")


async def _run_hyperliquid(symbol: str, quantity: float) -> VenueReport:
    settings = get_settings()
    pk = settings.hyperliquid_private_key
    addr = settings.hyperliquid_main_address
    if pk is None or not addr:
        report = VenueReport(venue="hyperliquid")
        report.err(
            "HYPERLIQUID_PRIVATE_KEY and/or HYPERLIQUID_MAIN_ADDRESS not set in .env"
        )
        return report
    if not settings.hyperliquid_testnet:
        report = VenueReport(venue="hyperliquid")
        report.err(
            "HYPERLIQUID_TESTNET is not true — refusing to run against mainnet"
        )
        return report
    client = HyperliquidTradingClient.from_credentials(
        private_key=pk.get_secret_value(),
        account_address=addr,
        testnet=True,
    )
    return await _check_venue(
        name="hyperliquid", client=client, symbol=symbol, quantity=quantity,
    )


async def _run_bybit(symbol: str, quantity: float) -> VenueReport:
    settings = get_settings()
    if settings.bybit_api_key is None or settings.bybit_api_secret is None:
        report = VenueReport(venue="bybit")
        report.err("BYBIT_API_KEY and/or BYBIT_API_SECRET not set in .env")
        return report
    if not settings.bybit_testnet:
        report = VenueReport(venue="bybit")
        report.err("BYBIT_TESTNET is not true — refusing to run against mainnet")
        return report
    client = BybitTradingClient.from_credentials(
        api_key=settings.bybit_api_key.get_secret_value(),
        api_secret=settings.bybit_api_secret.get_secret_value(),
        testnet=True,
    )
    try:
        return await _check_venue(
            name="bybit", client=client, symbol=symbol, quantity=quantity,
        )
    finally:
        await client.aclose()


async def _main_async(venues: str, symbol: str, quantity: float) -> int:
    settings = get_settings()
    configure_logging("testnet_check", log_dir=settings.log_dir, level=settings.log_level)
    log = get_logger("thabrew.scripts.testnet_integration_check")
    log.info(
        "testnet_check_starting venues=%s symbol=%s quantity=%s",
        venues, symbol, quantity,
    )

    reports: list[VenueReport] = []
    if venues in ("hyperliquid", "both"):
        # Hyperliquid symbol convention: bare ticker, no USDT suffix.
        hl_symbol = symbol.replace("USDT", "") if symbol.endswith("USDT") else symbol
        reports.append(await _run_hyperliquid(hl_symbol, quantity))
    if venues in ("bybit", "both"):
        # Bybit convention: USDT suffix.
        by_symbol = symbol if symbol.endswith("USDT") else symbol + "USDT"
        reports.append(await _run_bybit(by_symbol, quantity))

    return _print_report(reports)


@click.command()
@click.option(
    "--venues",
    type=click.Choice(["hyperliquid", "bybit", "both"]),
    default="both",
    show_default=True,
    help="Which testnet(s) to exercise.",
)
@click.option(
    "--symbol",
    type=str,
    default="BTC",
    show_default=True,
    help="Symbol root (e.g. BTC, ETH). Suffix is added per venue convention.",
)
@click.option(
    "--quantity",
    type=float,
    default=0.001,
    show_default=True,
    help=(
        "Base-unit quantity for the test order. Default 0.001 BTC ~= $80 at "
        "$80k mark, comfortably above Bybit's $5 min-notional and HL's "
        "0.0001 min size."
    ),
)
def main(venues: str, symbol: str, quantity: float) -> None:
    """Run the Phase 3 testnet integration check on one or both venues."""
    code = asyncio.run(_main_async(venues, symbol, quantity))
    sys.exit(code)


if __name__ == "__main__":
    main()
