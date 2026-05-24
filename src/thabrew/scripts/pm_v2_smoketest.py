"""One-shot CLOB V2 smoke test — auth + read pUSD balance. $0 risk, no order.

Run on the VPS after deploying the V2 code + installing the SDK:

    ~/thabrew/.venv/bin/python -m thabrew.scripts.pm_v2_smoketest

It loads ``.env.live``, builds the real V2 CLOB adapter (L1 wallet auth →
derive API creds → L2), and reads the wallet's pUSD collateral balance. This
validates the riskiest part of the migration — that the (early-stage) V2 SDK
can authenticate from the operator's EOA and read the balance — *before* any
real money is risked. Errors are surfaced (not swallowed) so an auth failure
is visible.

Prints the signer address + balance only. The private key is never printed.
"""

from __future__ import annotations

import os
import re
import sys
from pathlib import Path


def _load_env(path: str = ".env.live") -> None:
    """Populate os.environ from .env.live (a proper line parser — avoids the
    bash-source comma pitfalls). Does not override already-set vars."""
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


def main() -> int:
    _load_env()
    from thabrew.config.settings import get_settings
    from thabrew.execution.polymarket_client import (
        _DEFAULT_HOST,
        _POLYGON_CHAIN_ID,
        _build_real_clob_adapter,
        _parse_balance,
    )

    s = get_settings()
    if not s.polymarket_private_key or not s.polymarket_proxy_address:
        print("FAIL: POLYMARKET_PRIVATE_KEY / POLYMARKET_PROXY_ADDRESS not set")
        return 1

    print(
        f"Building V2 client: sig_type={s.polymarket_signature_type} "
        f"funder={s.polymarket_proxy_address} host={_DEFAULT_HOST}"
    )
    # _build_real_clob_adapter does L1 auth + create_or_derive_api_key +
    # set_api_creds — i.e. the whole authentication handshake. Any failure
    # (SDK bug, sig-type mismatch, etc.) raises HERE, which is what we want
    # to see in a smoke test.
    adapter = _build_real_clob_adapter(
        private_key=s.polymarket_private_key.get_secret_value(),
        funder=s.polymarket_proxy_address,
        signature_type=s.polymarket_signature_type,
        host=_DEFAULT_HOST,
        chain_id=_POLYGON_CHAIN_ID,
    )
    print("OK: authenticated (L1 + derived API creds + L2).")

    raw = adapter.get_collateral_balance()
    bal = _parse_balance(raw)
    print(f"raw balance-allowance response: {raw}")
    print(f"PARSED pUSD collateral balance = ${bal:.4f}")
    if bal <= 0:
        print(
            "NOTE: parsed balance is 0. If the wallet truly holds pUSD, the "
            "decimals/shape assumption may differ — inspect the raw response "
            "above (see _COLLATERAL_DECIMALS in polymarket_client.py)."
        )
        return 2
    print("SMOKE TEST PASSED — V2 auth + balance read work.")
    return 0


if __name__ == "__main__":
    sys.exit(main())
