"""Relative Strength Index (RSI) indicator."""

from __future__ import annotations


def rsi(values: list[int | float], period: int = 14) -> float | None:
    """Calculate RSI using Wilder's smoothing method.

    Requires at least `period + 1` values.
    Returns a value between 0 and 100, or None if insufficient data.
    """
    n = len(values)
    if n < period + 1:
        return None

    # Wilder's smoothing decay after 40*period steps is < 1e-17 (< float64 eps).
    tail = max(500, 40 * period) + 1
    start = n - tail if n > tail else 0
    first_end = start + 1 + period

    gain_sum = 0.0
    loss_sum = 0.0
    for i in range(start + 1, first_end):
        c = values[i] - values[i - 1]
        if c > 0:
            gain_sum += c
        elif c < 0:
            loss_sum -= c

    avg_gain = gain_sum / period
    avg_loss = loss_sum / period
    p_minus_1 = period - 1

    # Wilder's smoothing for remaining changes
    for i in range(first_end, n):
        c = values[i] - values[i - 1]
        gain = c if c > 0 else 0.0
        loss = -c if c < 0 else 0.0
        avg_gain = (avg_gain * p_minus_1 + gain) / period
        avg_loss = (avg_loss * p_minus_1 + loss) / period

    if avg_loss == 0:
        return 100.0
    rs = avg_gain / avg_loss
    return 100.0 - (100.0 / (1.0 + rs))
