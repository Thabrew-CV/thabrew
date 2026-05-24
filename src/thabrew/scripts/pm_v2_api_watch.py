"""Watcher: alert (Telegram) when Polymarket's deposit-wallet CLOB API is fixed.

Polymarket's `py-clob-client-v2` cannot mint API creds for deposit/proxy
wallets (the /auth/api-key endpoint is ECDSA-only; SDK issues #70/#76). Our V2
bot is fully built and waiting on that upstream fix. This watcher runs weekly
(VPS cron) and pings the operator the moment a fix signal appears, so we can
flip the (already-built) bot on with NO scraping.

Fix signals (any one):
  - issue #70 or #76 transitions to CLOSED on Polymarket/py-clob-client-v2
  - a new py-clob-client-v2 release lands (version > the pinned baseline)

State is kept in data/pm_api_watch_state.json so the alert fires ONCE per
transition (no weekly spam). Network failures are logged and exit 0 (never
breaks cron). Usage:

    python -m thabrew.scripts.pm_v2_api_watch            # check + alert-on-change
    python -m thabrew.scripts.pm_v2_api_watch --test     # send a test Telegram now
"""

from __future__ import annotations

import json
import os
import re
import sys
from pathlib import Path

_REPO = "Polymarket/py-clob-client-v2"
_WATCH_ISSUES = (70, 76)
_BASELINE_VERSION = (1, 0, 1)
_STATE_PATH = Path("data/pm_api_watch_state.json")
_GH_HEADERS = {"User-Agent": "thabrew-pm-watch/1.0", "Accept": "application/vnd.github+json"}


def _load_env(path: str = ".env.live") -> None:
    p = Path(path)
    if not p.exists():
        return
    for line in p.read_text(encoding="utf-8").splitlines():
        if line.lstrip().startswith("#"):
            continue
        m = re.match(r"\s*([A-Z][A-Z0-9_]*)\s*=(.*)", line)
        if m:
            os.environ.setdefault(m.group(1), m.group(2).strip())


def _telegram(text: str) -> bool:
    import httpx

    token = os.environ.get("TELEGRAM_BOT_TOKEN", "").strip()
    chat = os.environ.get("TELEGRAM_CHAT_ID", "").strip()
    if not token or not chat:
        print("WARN: TELEGRAM_BOT_TOKEN/CHAT_ID not set — cannot alert")
        return False
    try:
        r = httpx.post(
            f"https://api.telegram.org/bot{token}/sendMessage",
            json={"chat_id": chat, "text": text, "disable_web_page_preview": True},
            timeout=20.0,
        )
        ok = r.status_code == 200
        print("telegram_sent" if ok else f"telegram_failed {r.status_code} {r.text[:120]}")
        return ok
    except Exception as exc:  # pragma: no cover - network
        print(f"telegram_error {exc}")
        return False


def _issue_state(num: int) -> str | None:
    import httpx

    try:
        r = httpx.get(
            f"https://api.github.com/repos/{_REPO}/issues/{num}",
            headers=_GH_HEADERS, timeout=20.0,
        )
        if r.status_code == 200:
            return str(r.json().get("state", "")).lower()
        print(f"gh_issue_{num}_http {r.status_code}")
    except Exception as exc:  # pragma: no cover - network
        print(f"gh_issue_{num}_error {exc}")
    return None


def _latest_version() -> tuple[int, ...] | None:
    import httpx

    try:
        r = httpx.get(
            f"https://api.github.com/repos/{_REPO}/releases/latest",
            headers=_GH_HEADERS, timeout=20.0,
        )
        if r.status_code == 200:
            tag = str(r.json().get("tag_name", "")).lstrip("v")
            parts = re.findall(r"\d+", tag)
            if parts:
                return tuple(int(x) for x in parts[:3])
        # no releases is a 404 — not an error for us
    except Exception as exc:  # pragma: no cover - network
        print(f"gh_release_error {exc}")
    return None


def main() -> int:
    _load_env()
    test_mode = "--test" in sys.argv

    if test_mode:
        _telegram(
            "🔔 Thabrew watcher test: I'm watching Polymarket's deposit-wallet "
            "API bug (py-clob-client-v2 #70/#76). You'll get one message here "
            "the day it's fixed — then we flip the bot on. (This is just a test.)"
        )
        return 0

    states = {n: _issue_state(n) for n in _WATCH_ISSUES}
    version = _latest_version()
    issue_fixed = any(s == "closed" for s in states.values())
    version_bump = version is not None and version > _BASELINE_VERSION
    fixed_signal = issue_fixed or version_bump

    prev = {}
    if _STATE_PATH.exists():
        try:
            prev = json.loads(_STATE_PATH.read_text(encoding="utf-8"))
        except Exception:
            prev = {}
    already_alerted = bool(prev.get("alerted"))

    print(
        f"pm_api_watch issues={states} latest_version={version} "
        f"fixed_signal={fixed_signal} already_alerted={already_alerted}"
    )

    if fixed_signal and not already_alerted:
        why = []
        for n, s in states.items():
            if s == "closed":
                why.append(f"issue #{n} CLOSED")
        if version_bump:
            why.append(f"new release v{'.'.join(map(str, version))}")
        _telegram(
            "🟢 Polymarket deposit-wallet API may be FIXED — " + "; ".join(why) + ".\n"
            "The Thabrew V2 bot is built and ready. Tell Claude to verify + resume "
            "the Polymarket sleeve (re-add the private key, derive official API "
            "creds, run the $1 test)."
        )
        prev = {"alerted": True, "states": states, "version": version}
    elif not fixed_signal:
        prev = {"alerted": False, "states": states, "version": version}

    _STATE_PATH.parent.mkdir(parents=True, exist_ok=True)
    _STATE_PATH.write_text(json.dumps(prev), encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
