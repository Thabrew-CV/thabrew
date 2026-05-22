"""Wallet intelligence — survivorship-aware smart-money ranking
(POLYMARKET-STRATEGY §2A).

Polymarket is fully public on-chain, so we can mine the smart money — but
only if we dodge the survivorship trap (in a fat-tailed population *someone
always wins by variance alone*). This module is the **ranking layer**: given
per-wallet stats, it scores them survivorship-aware (sample size + ROI +
recency + low PnL-concentration) and emits a shortlist that feeds the LLM
router as **one confirmation signal — never a blind mirror**.

**Boundary with Research Track B (important).** Computing a wallet's ROI /
win-rate requires joining raw trades to *resolution outcomes* — that
attribution + the out-of-sample persistence test is the **pre-registered,
frozen Track B methodology** (`docs/research/track-b-whale-persistence-prereg`),
which must not be pre-empted ("no peeking"). So this module deliberately does
**not** compute stats from raw trades. It takes already-attributed
`WalletStats` as input — the §2A pipeline is:

    Data API / subgraph  →  (Track B attribution + out-of-sample filter)
                         →  WalletStats  →  score_wallets()  →  router signal

Keeping the scorer pure + decoupled means it is fully unit-testable and can
be wired to whatever attributed source Track B blesses, without touching the
research integrity guard.
"""

from __future__ import annotations

import math
from dataclasses import dataclass


@dataclass(frozen=True)
class WalletStats:
    """Attributed per-wallet performance (produced upstream by the Track-B
    attribution layer, never computed here from raw trades)."""

    wallet: str
    trade_count: int                 # sample size
    roi: float                       # return on capital, 0.30 = +30%
    last_trade_age_days: float       # recency / still-active-lately
    pnl_concentration: float         # 0..1: share of profit from the single best bet
    category: str | None = None      # dominant niche, for category-fit weighting


@dataclass(frozen=True)
class WalletScoreConfig:
    """Hard thresholds (the shortlist gate) + composite weights."""

    # Hard gates — a wallet must clear ALL of these to make the shortlist.
    min_trade_count: int = 50        # enough sample to not be luck
    min_roi: float = 0.0             # net positive
    max_age_days: float = 30.0       # winning *lately*, not one old score
    max_concentration: float = 0.5   # ≤50% of profit from one bet (luck filter)
    # Composite weights (applied to all wallets for ranking; sum ~1.0).
    w_sample: float = 0.30
    w_roi: float = 0.40
    w_recency: float = 0.15
    w_diversity: float = 0.15
    # Normalisation anchors.
    sample_full_marks: int = 400     # "400 trades up 30% is signal" (§2A)
    roi_full_marks: float = 1.0      # +100% ROI → full ROI sub-score


@dataclass(frozen=True)
class WalletScore:
    wallet: str
    score: float                     # 0..1 composite (ranking key)
    passes: bool                     # cleared every hard gate → shortlist
    trade_count: int
    roi: float
    last_trade_age_days: float
    pnl_concentration: float
    category: str | None
    notes: str                       # plain-English read


def _clip01(x: float) -> float:
    return 0.0 if x < 0.0 else 1.0 if x > 1.0 else x


def _sample_subscore(trade_count: int, full_marks: int) -> float:
    # Log scaling: diminishing returns past the anchor; few trades scores low.
    if trade_count <= 0 or full_marks <= 1:
        return 0.0
    return _clip01(math.log1p(trade_count) / math.log1p(full_marks))


def score_wallet(stats: WalletStats, cfg: WalletScoreConfig) -> WalletScore:
    """Score one wallet survivorship-aware. Pure + deterministic."""
    sample = _sample_subscore(stats.trade_count, cfg.sample_full_marks)
    roi_s = _clip01(stats.roi / cfg.roi_full_marks) if cfg.roi_full_marks else 0.0
    recency = _clip01(1.0 - (stats.last_trade_age_days / cfg.max_age_days)
                      if cfg.max_age_days else 0.0)
    diversity = _clip01(1.0 - stats.pnl_concentration)
    score = round(
        cfg.w_sample * sample
        + cfg.w_roi * roi_s
        + cfg.w_recency * recency
        + cfg.w_diversity * diversity,
        4,
    )

    fails: list[str] = []
    if stats.trade_count < cfg.min_trade_count:
        fails.append(f"thin sample ({stats.trade_count}<{cfg.min_trade_count})")
    if stats.roi < cfg.min_roi:
        fails.append(f"ROI below floor ({stats.roi:.2f}<{cfg.min_roi:.2f})")
    if stats.last_trade_age_days > cfg.max_age_days:
        fails.append(f"stale ({stats.last_trade_age_days:.0f}d)")
    if stats.pnl_concentration > cfg.max_concentration:
        fails.append(
            f"one-bet luck (conc {stats.pnl_concentration:.2f}>"
            f"{cfg.max_concentration:.2f})"
        )
    passes = not fails
    notes = (
        "survives survivorship filters — usable as a confirmation signal"
        if passes else "; ".join(fails)
    )
    return WalletScore(
        wallet=stats.wallet, score=score, passes=passes,
        trade_count=stats.trade_count, roi=stats.roi,
        last_trade_age_days=stats.last_trade_age_days,
        pnl_concentration=stats.pnl_concentration, category=stats.category,
        notes=notes,
    )


def score_wallets(
    stats: list[WalletStats], cfg: WalletScoreConfig | None = None,
) -> list[WalletScore]:
    """Score + rank a candidate universe, best first. Pure + empty-safe."""
    c = cfg or WalletScoreConfig()
    scored = [score_wallet(s, c) for s in stats]
    scored.sort(key=lambda w: w.score, reverse=True)
    return scored


def shortlist(
    stats: list[WalletStats], cfg: WalletScoreConfig | None = None,
    *, limit: int | None = None,
) -> list[WalletScore]:
    """The smart-money shortlist: only wallets that clear every hard gate,
    best first. This is what feeds the router as a confirmation signal — the
    AI still runs its own true-probability check before any bet."""
    passing = [w for w in score_wallets(stats, cfg) if w.passes]
    return passing[:limit] if limit is not None else passing


__all__ = [
    "WalletScore",
    "WalletScoreConfig",
    "WalletStats",
    "score_wallet",
    "score_wallets",
    "shortlist",
]
