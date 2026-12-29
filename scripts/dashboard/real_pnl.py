"""Real-order P&L from recorded fill prices, with an explicit trust rule.

Implementation lives in ``src.scorecard.book`` so the scorecard and the
frozen EXE can reuse it. This module re-exports those names. ``FEE_PER_SIDE``
stays here: tests patch this module's table, and ``trade_cost`` reads it.
"""

from __future__ import annotations

from src.scorecard.book import (  # noqa: F401
    CONFIGURED_COST,
    COUNTED,
    IMPLAUSIBLE_FRACTION,
    PRE_92,
    REAL_PRICES_TRUSTED_FROM,
    TAX_RATE,
    _int,
    _parse,
    _price_check,
    classify,
    is_real_order,
    summarize,
)
from src.scorecard import book as _book

# Round-trip cost. The futures transaction tax is 0.002% of the contract value
# per side, rounded to the dollar per contract. The TMF fee is the account's
# own rate: broker rows show 105 over 7 sides, and 9,370 gross for 9,186 net
# over 4 round trips on 2026-12-21. Other products have no observed fee, so
# they use the per-lot costs in portfolio.example.yaml.
FEE_PER_SIDE = {10: 15}                 # by point value


def trade_cost(point_value: int, entry: float, exit_: float, lots: int,
               default: float | None = None) -> float:
    """Fee and tax for ``lots`` round trips, in NTD (0 when nothing is known)."""
    return _book.trade_cost(
        point_value, entry, exit_, lots, default, fee_per_side=FEE_PER_SIDE)
