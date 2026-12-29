"""Completed real round trips for 實單帳本.

Implementation lives in ``src.scorecard.book``. This module re-exports those
names and keeps the dashboard seams tests patch: ``snapshot.read_session``,
``snapshot.trading_day_start``, and ``real_pnl.FEE_PER_SIDE``.
"""

from __future__ import annotations

from scripts.dashboard import fileio, real_pnl, snapshot
from src.scorecard import book as _book
from src.scorecard.book import (  # noqa: F401
    _CONTRIB_LIST_KEYS,
    _COST_RE,
    _LOOKAHEAD_DAYS,
    _PRE_CUTOVER_CACHE_CAP,
    _STRATEGY_CAP,
    _STRATEGY_JOIN_CAP,
    _WALK_CAP,
    _Episode,
    _as_pnl,
    _as_tpe,
    _bucket,
    _build_pre_cutover_trips,
    _contrib_item,
    _contrib_row_active,
    _copy_pre_cutover,
    _day_key,
    _effective_session_prices,
    _fallback_trading_date,
    _first_open_after,
    _is_paper,
    _leg_price,
    _leg_strategy_names,
    _moved_qty,
    _night_of,
    _parse_when,
    _pre_cutover_cache,
    _seq_set,
    _session_dirs,
    _session_fingerprint,
    _session_row,
    _trading_date_memo,
    _weekend_closed,
    _weighted,
    contrib_from_record,
    join_strategies,
    order_strategy_names,
    point_value_for,
    session_stat_signature,
    settle_order_price,
)


def _hooks() -> dict:
    """Dashboard seams, looked up at call time so monkeypatches still apply."""
    return {
        "read_session": snapshot.read_session,
        "read_text": fileio.read_text,
        "redact_line": snapshot.redact_line,
        "parse_tpe": snapshot.parse_tpe,
        "strategy_label": snapshot._strategy_label,
        "trading_day_start": snapshot.trading_day_start,
        "session_start": snapshot.session_start,
        "fee_per_side": real_pnl.FEE_PER_SIDE,
    }


def cost_per_rt_twd(base_dir: str) -> float:
    return _book.cost_per_rt_twd(base_dir, hooks=_hooks())


def taifex_trading_date(dt):
    return _book.taifex_trading_date(dt, hooks=_hooks())


def clean_strategy(value) -> str:
    return _book.clean_strategy(value, hooks=_hooks())


def _close_row(ep, point_value, cost_rt):
    return _book._close_row(ep, point_value, cost_rt, hooks=_hooks())


def pair_coordinator_trips(orders, *, point_value, cost_rt, legs=None,
                           sleeve_strategies=None):
    return _book.pair_coordinator_trips(
        orders, point_value=point_value, cost_rt=cost_rt, legs=legs,
        sleeve_strategies=sleeve_strategies, hooks=_hooks())


def coordinator_boundary(orders):
    return _book.coordinator_boundary(orders, hooks=_hooks())


def pre_cutover_trips(base_dir, orders, *, point_value, cost_rt, boundary):
    return _book.pre_cutover_trips(
        base_dir, orders, point_value=point_value, cost_rt=cost_rt,
        boundary=boundary, hooks=_hooks())


def summarize_trips(trips, now):
    return _book.summarize_trips(trips, now, hooks=_hooks())


def build_trips(base_dir, orders, legs, *, symbol, now, sleeve_strategies=None):
    return _book.build_trips(
        base_dir, orders, legs, symbol=symbol, now=now,
        sleeve_strategies=sleeve_strategies, hooks=_hooks())
