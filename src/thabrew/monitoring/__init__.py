"""Monitoring layer — Telegram bot, alerts, heartbeat, dashboard.

Phase 4 per docs/07-build-phases.md. The Telegram bot is the operator's
primary interface to the running system; the dashboard is a backup for
ad-hoc spot-checks.
"""

from thabrew.monitoring.alerts import AlertLevel, AlertRouter
from thabrew.monitoring.approval import ApprovalDecision, ApprovalManager
from thabrew.monitoring.telegram_bot import TelegramBot

__all__ = [
    "AlertLevel",
    "AlertRouter",
    "ApprovalDecision",
    "ApprovalManager",
    "TelegramBot",
]
