"""Risk manager — pure synchronous function gating every order.

See docs/03-risk-rules.md. There is no override path in code.
"""

from thabrew.risk.manager import (
    REASON_CODES,
    RISK_HARD_CAPS,
    RiskConfig,
    evaluate_perp_order,
)

__all__ = [
    "REASON_CODES",
    "RISK_HARD_CAPS",
    "RiskConfig",
    "evaluate_perp_order",
]
