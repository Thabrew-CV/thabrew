"""Plain-text report rendering for backtest results.

Compares a summary dict (from `metrics.compute_summary`) against the
acceptance criteria from docs/02-strategies.md. Output is markdown-ish
plain text suitable for stdout or a log entry.
"""

from __future__ import annotations

from dataclasses import dataclass


# Acceptance criteria from docs/02-strategies.md → "Backtest acceptance criteria".
# `comparator` is a string-encoded comparison; `min_n_trades` is implicit.
@dataclass(frozen=True)
class AcceptanceCriterion:
    label: str
    key: str            # key in summary dict
    comparator: str     # one of ">", ">=", "<", "<="
    threshold: float
    description: str


ACCEPTANCE_CRITERIA: tuple[AcceptanceCriterion, ...] = (
    AcceptanceCriterion(
        label="Max drawdown",
        key="max_drawdown_pct",
        comparator="<",
        threshold=35.0,
        description="< 35%",
    ),
    AcceptanceCriterion(
        label="Sharpe (annualised)",
        key="sharpe_annualised",
        comparator=">",
        threshold=1.0,
        description="> 1.0",
    ),
    AcceptanceCriterion(
        label="Win rate",
        key="win_rate",
        comparator=">=",
        threshold=0.35,
        description=">= 35%",
    ),
    AcceptanceCriterion(
        label="Win/loss ratio",
        key="win_loss_ratio",
        comparator=">=",
        threshold=1.6,
        description=">= 1.6 (avg winner / |avg loser|)",
    ),
    AcceptanceCriterion(
        label="Number of trades",
        key="n_trades",
        comparator=">=",
        threshold=100,
        description=">= 100",
    ),
)


def _passes(criterion: AcceptanceCriterion, value: float) -> bool:
    if criterion.comparator == ">":
        return value > criterion.threshold
    if criterion.comparator == ">=":
        return value >= criterion.threshold
    if criterion.comparator == "<":
        return value < criterion.threshold
    if criterion.comparator == "<=":
        return value <= criterion.threshold
    raise ValueError(f"unknown comparator {criterion.comparator!r}")


def render_report(
    summary: dict,
    *,
    title: str = "Backtest report",
    benchmark_return_pct: float | None = None,
) -> str:
    lines: list[str] = []
    lines.append(f"# {title}")
    lines.append("")
    lines.append("## Headline")
    lines.append(f"  Trades:        {summary.get('n_trades', 0)}")
    lines.append(f"  Start equity:  ${summary.get('initial_equity', 0):,.2f}")
    lines.append(f"  Final equity:  ${summary.get('final_equity', 0):,.2f}")
    lines.append(f"  Total return:  {summary.get('total_return_pct', 0):.2f}%")
    if benchmark_return_pct is not None:
        lines.append(f"  Benchmark (BTC buy-and-hold): {benchmark_return_pct:.2f}%")
    lines.append("")
    lines.append("## Stats")
    lines.append(f"  Win rate:           {summary.get('win_rate', 0):.1%}")
    lines.append(f"  Avg win  ($):       {summary.get('avg_win_pnl', 0):.2f}")
    lines.append(f"  Avg loss ($):       {summary.get('avg_loss_pnl', 0):.2f}")
    lines.append(f"  Win/loss ratio:     {summary.get('win_loss_ratio', 0):.2f}")
    lines.append(f"  Profit factor:      {summary.get('profit_factor', 0):.2f}")
    lines.append(f"  Max drawdown:       {summary.get('max_drawdown_pct', 0):.2f}%")
    lines.append(f"  Sharpe (annual):    {summary.get('sharpe_annualised', 0):.2f}")
    lines.append("")
    lines.append("## Exit reasons")
    for key in ("tp", "trailing_stop", "stop", "regime_stop", "time_stop"):
        k = f"exits_{key}"
        if k in summary:
            lines.append(f"  {key:>16}: {summary[k]}")
    lines.append("")
    if "duration_h_p50" in summary:
        lines.append("## Trade duration (hours)")
        lines.append(
            f"  p25 / p50 / p75 / max:   {summary['duration_h_p25']:.1f} / "
            f"{summary['duration_h_p50']:.1f} / {summary['duration_h_p75']:.1f} / "
            f"{summary['duration_h_max']:.1f}"
        )
        lines.append(f"  mean:                    {summary['duration_h_mean']:.1f}")
        lines.append("  buckets:")
        for label in ("<=4h", "4-12h", "12-24h", "1-3d", "3-7d", ">7d"):
            k = f"dur_{label}"
            if k in summary:
                lines.append(f"    {label:>8}: {summary[k]}")
        lines.append("")
    lines.append("## Acceptance criteria (docs/02-strategies.md)")
    all_pass = True
    for c in ACCEPTANCE_CRITERIA:
        v = summary.get(c.key, 0)
        ok = _passes(c, v)
        all_pass = all_pass and ok
        mark = "PASS" if ok else "FAIL"
        # Format value to type.
        if c.key == "win_rate":
            value_str = f"{v:.1%}"
        elif c.key == "n_trades":
            value_str = f"{v}"
        else:
            value_str = f"{v:.2f}"
        lines.append(f"  [{mark}] {c.label:<20} {c.description:<35} actual: {value_str}")
    if benchmark_return_pct is not None:
        ok = summary.get("total_return_pct", 0) > benchmark_return_pct
        all_pass = all_pass and ok
        mark = "PASS" if ok else "FAIL"
        lines.append(
            f"  [{mark}] {'vs BTC buy-and-hold':<20} {'> ' + f'{benchmark_return_pct:.2f}%':<35} "
            f"actual: {summary.get('total_return_pct', 0):.2f}%"
        )
    lines.append("")
    lines.append(f"## Overall: {'PASS' if all_pass else 'FAIL'}")
    return "\n".join(lines)
