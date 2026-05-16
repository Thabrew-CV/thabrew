"""Technical indicators used by the trend strategy.

Pure numpy. Each function takes a 1-D array (or arrays) and returns a
1-D array of the same length, with `NaN` in positions where the indicator
has insufficient data to be defined.

Conventions:
- EMA uses the standard exponential smoothing factor `alpha = 2 / (length + 1)`.
- RSI and ATR use Wilder's smoothing (`alpha = 1 / length`), seeded by a
  simple mean of the first `length` values, which is the most widely
  documented convention.
- The first valid output index for an indicator of period `length` is
  `length - 1` (for SMA, EMA, Volume MA, ATR) or `length` (for RSI, because
  RSI is computed on diffs which have one fewer element).
"""

from __future__ import annotations

import numpy as np
from numpy.typing import NDArray


def sma(values: NDArray[np.floating], length: int) -> NDArray[np.float64]:
    """Simple moving average."""
    if length <= 0:
        raise ValueError("length must be > 0")
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < length:
        return out
    arr = np.asarray(values, dtype=np.float64)
    cumsum = np.cumsum(arr)
    # First valid SMA at index length-1.
    out[length - 1] = cumsum[length - 1] / length
    out[length:] = (cumsum[length:] - cumsum[:-length]) / length
    return out


def ema(values: NDArray[np.floating], length: int) -> NDArray[np.float64]:
    """Exponential moving average, seeded with SMA over first `length` points."""
    if length <= 0:
        raise ValueError("length must be > 0")
    n = len(values)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < length:
        return out
    arr = np.asarray(values, dtype=np.float64)
    alpha = 2.0 / (length + 1)
    out[length - 1] = arr[:length].mean()
    for i in range(length, n):
        out[i] = alpha * arr[i] + (1 - alpha) * out[i - 1]
    return out


def rsi(close: NDArray[np.floating], length: int = 14) -> NDArray[np.float64]:
    """Relative Strength Index, Wilder smoothing.

    `length` is the period (default 14). Output[i] is NaN for i < length.
    """
    if length <= 0:
        raise ValueError("length must be > 0")
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float64)
    if n <= length:
        return out

    arr = np.asarray(close, dtype=np.float64)
    diff = np.diff(arr)
    gains = np.where(diff > 0, diff, 0.0)
    losses = np.where(diff < 0, -diff, 0.0)

    avg_gain = gains[:length].mean()
    avg_loss = losses[:length].mean()

    def _rsi_from(g: float, ls: float) -> float:
        if ls == 0:
            return 100.0 if g > 0 else 50.0
        rs = g / ls
        return 100.0 - 100.0 / (1.0 + rs)

    out[length] = _rsi_from(avg_gain, avg_loss)
    for i in range(length + 1, n):
        gain = gains[i - 1]
        loss = losses[i - 1]
        avg_gain = (avg_gain * (length - 1) + gain) / length
        avg_loss = (avg_loss * (length - 1) + loss) / length
        out[i] = _rsi_from(avg_gain, avg_loss)
    return out


def true_range(
    high: NDArray[np.floating],
    low: NDArray[np.floating],
    close: NDArray[np.floating],
) -> NDArray[np.float64]:
    """True Range = max(H-L, |H - prevC|, |L - prevC|).

    TR[0] = H[0] - L[0] (no previous close yet).
    """
    h = np.asarray(high, dtype=np.float64)
    lo = np.asarray(low, dtype=np.float64)
    c = np.asarray(close, dtype=np.float64)
    n = len(c)
    if not (len(h) == len(lo) == n):
        raise ValueError("high/low/close must be the same length")
    if n == 0:
        return np.empty(0, dtype=np.float64)
    prev_c = np.concatenate(([c[0]], c[:-1]))
    return np.maximum(h - lo, np.maximum(np.abs(h - prev_c), np.abs(lo - prev_c)))


def atr(
    high: NDArray[np.floating],
    low: NDArray[np.floating],
    close: NDArray[np.floating],
    length: int = 14,
) -> NDArray[np.float64]:
    """Average True Range, Wilder smoothing. First valid value at index length-1."""
    if length <= 0:
        raise ValueError("length must be > 0")
    n = len(close)
    out = np.full(n, np.nan, dtype=np.float64)
    if n < length:
        return out
    tr = true_range(high, low, close)
    out[length - 1] = tr[:length].mean()
    for i in range(length, n):
        out[i] = (out[i - 1] * (length - 1) + tr[i]) / length
    return out
