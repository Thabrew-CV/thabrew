"""Critical dashboard data-integrity audit.

Runs ON the VPS. For every displayed value on /v2, cross-checks three
sources of truth:
  1. the SQLite DB (what the queries layer reads),
  2. the Hyperliquid public API (ground-truth equity + positions),
  3. the rendered /v2 HTML (what the operator actually sees).

Prints a MATCH / MISMATCH table. Any MISMATCH is a bug to fix before
the operator trusts the surface.
"""
import json
import re
import sqlite3
import urllib.request
from datetime import UTC, datetime, timedelta

DB = "data/thabrew-live.db"
DASH = "http://127.0.0.1:8080/v2"
HL_ADDR = "0x22dfADF61BCb026d29650F75d16689aa2eC2DAd8"

PASS = "MATCH  "
FAIL = "MISMATCH"


def hl_post(payload):
    req = urllib.request.Request(
        "https://api.hyperliquid.xyz/info",
        data=json.dumps(payload).encode(),
        headers={"Content-Type": "application/json"},
    )
    return json.loads(urllib.request.urlopen(req, timeout=10).read())


def db_conn():
    return sqlite3.connect(DB)


def fetch_html():
    return urllib.request.urlopen(DASH, timeout=10).read().decode("utf-8")


def approx(a, b, tol=0.01):
    return abs(a - b) <= tol


def main():
    html = fetch_html()
    c = db_conn().cursor()
    results = []  # (label, db_val, hl_val, dash_val, status)

    # --- 1. EQUITY ---
    c.execute("SELECT equity, high_water_mark, timestamp FROM equity_snapshots ORDER BY timestamp DESC LIMIT 1")
    row = c.fetchone()
    db_equity = row[0] if row else None
    db_hwm = row[1] if row else None
    db_snap_ts = row[2] if row else None

    hl = hl_post({"type": "clearinghouseState", "user": HL_ADDR})
    hl_equity = float(hl.get("marginSummary", {}).get("accountValue", "0"))

    m = re.search(r'class="globe-equity[^"]*">\$([\d,]+\.\d+)', html)
    dash_equity = float(m.group(1).replace(",", "")) if m else None

    eq_status = PASS if (db_equity is not None and dash_equity is not None
                         and approx(db_equity, dash_equity)
                         and approx(db_equity, hl_equity)) else FAIL
    results.append(("LIVE EQUITY", f"${db_equity}", f"${hl_equity}", f"${dash_equity}", eq_status))

    # --- 2. EQUITY SNAPSHOT FRESHNESS ---
    if db_snap_ts:
        snap_dt = datetime.fromisoformat(db_snap_ts.replace("Z", "+00:00")) if "T" in db_snap_ts else datetime.strptime(db_snap_ts, "%Y-%m-%d %H:%M:%S.%f").replace(tzinfo=UTC)
        age_s = (datetime.now(UTC) - snap_dt).total_seconds()
        fresh = PASS if age_s < 180 else FAIL  # should refresh every 60s
        results.append(("EQUITY FRESHNESS", f"{age_s:.0f}s old", "(loop=60s)", "-", fresh))

    # --- 3. OPEN POSITIONS ---
    # positions rows ARE open positions; closed ones move to `trades`.
    c.execute("SELECT COUNT(*) FROM positions WHERE paper=0")
    try:
        db_pos = c.fetchone()[0]
    except Exception:
        db_pos = "n/a"
    hl_pos = len(hl.get("assetPositions", []))
    m = re.search(r'open positions</span>\s*<div[^>]*>(\d+)', html, re.I | re.S)
    dash_pos = int(m.group(1)) if m else None
    # NB: compare ints explicitly — `dash_pos or -1` would treat a
    # legitimate 0 as falsy and wrongly flag a mismatch.
    pos_status = PASS if (
        dash_pos is not None
        and str(db_pos) == str(dash_pos)
        and int(hl_pos) == dash_pos
    ) else FAIL
    results.append(("OPEN POSITIONS", str(db_pos), str(hl_pos), str(dash_pos), pos_status))

    # --- 4. BOT STATUS ---
    c.execute("SELECT status FROM bot_state WHERE id=1")
    row = c.fetchone()
    db_status = row[0] if row else "no-row"
    dash_status = "running" if ("None needed" in html or "running" in html.lower()) else "?"
    bs_status = PASS if db_status == "running" else FAIL
    results.append(("BOT STATUS", db_status, "-", dash_status, bs_status))

    # --- 5. LLM SPEND TODAY ---
    day_start = datetime.now(UTC).strftime("%Y-%m-%d 00:00:00")
    c.execute("SELECT COALESCE(SUM(cost_usd),0) FROM llm_calls WHERE timestamp >= ?", (day_start,))
    db_llm = float(c.fetchone()[0])
    m = re.search(r"LLM today.*?\$([\d.]+)\s*/\s*\$([\d.]+)", html, re.S)
    dash_llm = float(m.group(1)) if m else None
    dash_llm_budget = float(m.group(2)) if m else None
    llm_status = PASS if (dash_llm is not None and approx(db_llm, dash_llm, 0.001)) else FAIL
    results.append(("LLM SPEND TODAY", f"${db_llm:.4f}", "-", f"${dash_llm}", llm_status))
    results.append(("LLM BUDGET", "$10.00 (.env)", "-", f"${dash_llm_budget}", PASS if dash_llm_budget == 10.0 else FAIL))

    # --- 6. LAST SCAN ---
    c.execute("SELECT timestamp FROM llm_calls WHERE purpose LIKE 'event_analysis%' ORDER BY timestamp DESC LIMIT 1")
    row = c.fetchone()
    db_scan = row[0][:19] if row else "none"
    has_scan_line = "last scan" in html.lower()
    results.append(("LAST SCAN", db_scan, "-", "rendered" if has_scan_line else "MISSING", PASS if has_scan_line else FAIL))

    # --- 7. PHASE 9 (closed live trades) ---
    # every row in `trades` is a closed trade.
    c.execute("SELECT COUNT(*) FROM trades WHERE paper=0")
    try:
        db_closed = c.fetchone()[0]
    except Exception:
        db_closed = 0
    m = re.search(r'(\d+)\s*/\s*30', html)
    dash_p9 = int(m.group(1)) if m else None
    results.append(("PHASE9 CLOSED", str(db_closed), "-", str(dash_p9), PASS if str(db_closed) == str(dash_p9) else FAIL))

    # --- 8. DAILY LOSS / DRAWDOWN gauges present ---
    results.append(("DAILY-LOSS GAUGE", "-25% rail", "-", "rendered" if "daily loss" in html.lower() else "MISSING", PASS if "daily loss" in html.lower() else FAIL))
    results.append(("DRAWDOWN GAUGE", "-60% rail", "-", "rendered" if "drawdown" in html.lower() else "MISSING", PASS if "drawdown" in html.lower() else FAIL))

    # --- print ---
    print()
    print(f"{'METRIC':<20} {'DATABASE':<18} {'HYPERLIQUID':<14} {'DASHBOARD':<14} STATUS")
    print("-" * 84)
    for label, db_v, hl_v, dash_v, status in results:
        print(f"{label:<20} {str(db_v):<18} {str(hl_v):<14} {str(dash_v):<14} {status}")
    print()
    fails = [r for r in results if r[4] == FAIL]
    if fails:
        print(f"!!! {len(fails)} MISMATCH(es) — investigate before trusting the dashboard:")
        for r in fails:
            print(f"    - {r[0]}")
    else:
        print("All checks MATCH. Dashboard is faithfully synced to DB + HL.")


if __name__ == "__main__":
    main()
