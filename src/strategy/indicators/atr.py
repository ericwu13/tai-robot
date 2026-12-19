"""Average True Range (ATR) indicator."""

from __future__ import annotations


def true_range(high: int, low: int, prev_close: int) -> int:
    """Calculate True Range for a single bar."""
    return max(high - low, abs(high - prev_close), abs(low - prev_close))


def atr(
    highs: list[int], lows: list[int], closes: list[int], period: int = 14,
) -> float | None:
    """Calculate ATR using RMA (Wilder's smoothing), matching TradingView's ta.atr().

    Returns the current ATR value, or None if insufficient data.
    """
    n = len(highs)
    if n < period + 1:
        return None

    # Wilder's RMA decay after k steps is (1 - 1/period)^k; at k = 40*period
    # (min 500 bars) the weight of earlier history is < 1e-17 (< float64 eps).
    # Slicing avoids O(N^2) backtests on long 15m/1m series with identical output.
    tail = max(500, 40 * period) + 1
    start = n - tail if n > tail else 0

    first_end = start + 1 + period
    tr_sum = 0
    for i in range(start + 1, first_end):
        tr_sum += true_range(highs[i], lows[i], closes[i - 1])

    rma = tr_sum / period
    alpha = 1.0 / period
    inv_alpha = 1.0 - alpha
    for i in range(first_end, n):
        tr = true_range(highs[i], lows[i], closes[i - 1])
        rma = alpha * tr + inv_alpha * rma

    return rma
