"""Operator-supervised single live test order on Polymarket V2.

Places ONE small GTC limit buy on a market the operator picks, persists the
position to the live DB (with the on-chain conditionId, so the running
service's reconciler can later mark → detect resolution → redeem it), and
prints the result. This is the audit's "$1 test": enter → track → resolve →
claim, run with the operator present.

DRY-RUN by default — prints the plan and places nothing. Add --confirm to
actually place the order.

    # see the plan (no order placed):
    .venv/bin/python -m thabrew.scripts.pm_v2_test_order --slug <slug> --outcome yes --usd 2
    # actually place it:
    .venv/bin/python -m thabrew.scripts.pm_v2_test_order --slug <slug> --outcome yes --usd 2 --confirm

It deliberately bypasses the strategy/risk-gate path (this is a manual,
supervised probe of the live order path, not an auto-bet). The private key
is never printed.
"""

from __future__ import annotations

import argparse
import asyncio
import math
import os
import re
import sys
import uuid
from datetime import UTC, datetime
from pathlib import Path


def _load_env(path: str = ".env.live") -> None:
    p = Path(path)
    if not p.exists():
        print(f"WARN: {path} not found in {Path.cwd()}")
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = re.match(r"\s*([A-Z][A-Z0-9_]*)\s*=(.*)", line)
        if m:
            os.environ.setdefault(m.group(1), m.group(2).strip())


async def _run(slug: str, outcome: str, usd: float, confirm: bool) -> int:
    # Windows consoles default to cp1252, which can't encode Gamma text
    # (en-dashes etc.) — force UTF-8 so prints never crash.
    import contextlib
    with contextlib.suppress(Exception):
        sys.stdout.reconfigure(encoding="utf-8", errors="replace")
    _load_env()
    from thabrew.config.settings import get_settings
    from thabrew.data.polymarket_gamma import PolymarketGammaClient
    from thabrew.execution.polymarket_client import PolymarketTradingClient

    if outcome not in ("yes", "no"):
        print("FAIL: --outcome must be 'yes' or 'no'")
        return 1
    s = get_settings()
    if not s.polymarket_private_key or not s.polymarket_proxy_address:
        print("FAIL: POLYMARKET creds not set in .env.live")
        return 1

    gamma = PolymarketGammaClient()
    market = await gamma.fetch_market(slug)
    if market is None:
        print(f"FAIL: market '{slug}' not found on Gamma")
        return 1
    if not market.is_binary():
        print(f"FAIL: '{slug}' is not a binary (2-outcome) market — "
              f"token_ids={market.token_ids}. Pick a simple Yes/No market for the test.")
        return 1
    if market.closed:
        print(f"FAIL: '{slug}' is already closed/resolved.")
        return 1
    if not market.condition_id:
        print("WARN: Gamma did not return a conditionId — a winner could not be "
              "auto-redeemed. Pick another market or proceed knowing redeem is manual.")

    idx = 0 if outcome == "yes" else 1
    token_id = market.token_ids[idx]

    async def _resolver(_slug: str, _outcome: str) -> str | None:
        return market.token_ids[0 if _outcome == "yes" else 1]

    def _sv(x):
        return x.get_secret_value() if x is not None else None

    client = PolymarketTradingClient.from_credentials(
        private_key=s.polymarket_private_key.get_secret_value(),
        funder_address=s.polymarket_proxy_address,
        token_resolver=_resolver,
        signature_type=s.polymarket_signature_type,
        api_key=_sv(s.polymarket_api_key),
        api_secret=_sv(s.polymarket_api_secret),
        api_passphrase=_sv(s.polymarket_api_passphrase),
    )

    ask = await client.get_market_price(slug, outcome)
    if ask <= 0:
        print(f"FAIL: could not read a positive ask for {slug}/{outcome} (got {ask}).")
        return 1
    shares = math.floor(usd / ask)
    if shares < 5:
        shares = 5  # Polymarket protocol minimum
    cost = round(shares * ask, 4)

    print("-- Test order plan ------------------------------------------")
    print(f"  market    : {slug}")
    print(f"  question  : {market.question}")
    print(f"  conditionId: {market.condition_id or '(none — redeem would be manual)'}")
    print(f"  outcome   : {outcome}  (token {token_id})")
    print(f"  best ask  : ${ask:.4f}/share")
    print(f"  shares    : {shares}  (>=5 protocol min)")
    print(f"  est. cost : ${cost:.4f}")
    print("-------------------------------------------------------------")

    if not confirm:
        print("DRY-RUN — no order placed. Re-run with --confirm to place it.")
        return 0

    print("PLACING ORDER…")
    coid = f"test-{slug}-{outcome}-{int(datetime.now(UTC).timestamp())}"
    result = await client.place_polymarket_limit(
        market_slug=slug, outcome=outcome, shares=shares,
        max_price=ask, client_order_id=coid,
    )
    print(f"  order_id  : {result.order_id}")
    print(f"  status    : {result.status}")
    print(f"  filled    : {result.filled_shares} @ ${result.avg_fill_price:.4f}")

    if result.status == "filled" and result.filled_shares > 0:
        await _persist(s, market, outcome, token_id, result)
        print("  persisted : position row written to the live DB "
              "(reconciler will mark → resolve → redeem it).")
        print("TEST ORDER PLACED + PERSISTED.")
        return 0
    print(f"  NOTE: order is {result.status} (not filled). It may rest on the book; "
          "check the dashboard / Polymarket.")
    return 0


async def _persist(s, market, outcome, token_id, result) -> None:
    from sqlalchemy.ext.asyncio import async_sessionmaker, create_async_engine

    from thabrew.storage.models import PolymarketPosition

    usdc_in = round(result.filled_shares * result.avg_fill_price, 6)
    engine = create_async_engine(s.database_url)
    try:
        sf = async_sessionmaker(engine, expire_on_commit=False)
        async with sf() as session:
            session.add(PolymarketPosition(
                id=str(uuid.uuid4()),
                signal_id="manual-test",
                market_slug=market.slug,
                market_question=market.question,
                outcome=outcome,
                condition_id=market.condition_id or None,
                token_id=token_id,
                entry_time=datetime.now(UTC),
                entry_price=result.avg_fill_price,
                quantity=result.filled_shares,
                usdc_in=usdc_in,
                target_exit_price=None,
                current_mark_price=result.avg_fill_price,
                status="open",
                exchange_order_id=result.order_id,
                last_synced_at=datetime.now(UTC),
                confidence=None,
                paper=False,
            ))
            await session.commit()
    finally:
        await engine.dispose()


def main() -> int:
    ap = argparse.ArgumentParser(description="Polymarket V2 supervised test order")
    ap.add_argument("--slug", required=True, help="Gamma market slug")
    ap.add_argument("--outcome", required=True, choices=["yes", "no"])
    ap.add_argument("--usd", type=float, default=2.0, help="approx USD to spend")
    ap.add_argument("--confirm", action="store_true", help="actually place the order")
    args = ap.parse_args()
    return asyncio.run(_run(args.slug, args.outcome, args.usd, args.confirm))


if __name__ == "__main__":
    sys.exit(main())
