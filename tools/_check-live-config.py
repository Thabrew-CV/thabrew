"""Inspect .env.live for the critical operational settings.

Compares to defaults in settings.py to surface anything that's
silently falling back to a default the operator didn't intend.
"""
import re

KEYS = [
    "TRADING_MODE",
    "HYPERLIQUID_TESTNET",
    "LIVE_AUTO_EXECUTE_CONFIDENCE_FLOOR",
    "SCANNER_INTERVAL_SECONDS",
    "ANTHROPIC_DAILY_BUDGET_USD",
    "PAPER_STARTING_EQUITY_USD",
    "HYPERLIQUID_MAIN_ADDRESS",
    "LLM_PRIMARY_MODEL",
    "LLM_VERIFICATION_MODEL",
    "LLM_ENABLE_MULTI_ANGLE",
]

with open(".env.live", encoding="utf-8") as f:
    text = f.read()

for k in KEYS:
    m = re.search(rf"^\s*{k}\s*=\s*(.+?)\s*$", text, re.M)
    val = m.group(1).strip() if m else "(NOT SET — uses default)"
    print(f"  {k:40} = {val}")
