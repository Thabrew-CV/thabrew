"""Execution layer — venue-agnostic ExchangeClient protocol + per-venue
trading clients + order manager.

Spec: docs/05-api-integrations.md → "ExchangeClient protocol", and
docs/03-risk-rules.md → "Order placement contract".
"""

from thabrew.execution.protocol import ExchangeClient

__all__ = ["ExchangeClient"]
