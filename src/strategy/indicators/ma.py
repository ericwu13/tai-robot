"""Moving average indicators: SMA and EMA.

All functions are pure — no state, easy to test.
"""

from __future__ import annotations


def sma(values: list[int | float], period: int) -> float | None:
    """Simple Moving Average over the last `period` values.

    Returns None if not enough data.
    """
    if len(values) < period:
        return None
    return sum(values[-period:]) / period


def ema(values: list[int | float], period: int) -> float | None:
    """Exponential Moving Average over all values using the given period.

    Uses the standard multiplier: 2 / (period + 1).
    Returns None if not enough data.
    """
    n = len(values)
    if n < period:
        return None
    # EMA decay after 20*period steps is < e^-38 (< float64 epsilon).
    tail = max(250, 20 * period)
    start = n - tail if n > tail else 0
    multiplier = 2.0 / (period + 1)
    # Seed with SMA of the first `period` values in the window
    seed_end = start + period
    result = sum(values[start:seed_end]) / period
    for v in values[seed_end:]:
        result = (v - result) * multiplier + result
    return result
