"""實單帳本: what the portfolio coordinator's ONE broker account did.

Implementation lives in ``src.scorecard.book``. This module re-exports those
names and keeps the dashboard seams tests patch: ``fileio.open_shared`` /
``fileio.read_json``, ``snapshot.read_session``, and ``real_pnl.FEE_PER_SIDE``.
"""

from __future__ import annotations

from scripts.dashboard import fileio, snapshot
from src.scorecard import book as _book
from src.scorecard.book import (  # noqa: F401
    ALL_PAGE_LIMIT,
    BOOK_RANGES,
    HTTP_DEFAULT_RANGE,
    ORDERS_NAME,
    STATE_NAME,
    _FULL_BOOK_CACHE_CAP,
    _TEXT_CAP,
    _book_revision,
    _copy_book,
    _day_in_bounds,
    _deepcopy_jsonish,
    _file_stat,
    _full_book_cache,
    _hedge,
    _leg,
    _orders_cache,
    _page_trips,
    _parse_int,
    _portfolio_yaml_stat,
    _settle_price,
    _state_candidates,
    _when,
    book_range_bounds,
    effect,
    find_state,
    parse_portfolio_query,
    shift_iso_day,
    skipped_order_lines,
)

# Dashboard callers and tests still see the book-local int parser.
_int = _book._book_int


def _hooks() -> dict:
    """Dashboard seams, looked up at call time so monkeypatches still apply."""
    from scripts.dashboard import real_pnl
    return {
        "read_session": snapshot.read_session,
        "open_shared": fileio.open_shared,
        "read_text": fileio.read_text,
        "read_json": fileio.read_json,
        "tail_lines": fileio.tail_lines,
        "redact_line": snapshot.redact_line,
        "parse_tpe": snapshot.parse_tpe,
        "last_bar": snapshot.last_bar,
        "strategy_label": snapshot._strategy_label,
        "trading_day_start": snapshot.trading_day_start,
        "session_start": snapshot.session_start,
        "fee_per_side": real_pnl.FEE_PER_SIDE,
    }


def _load_all(path: str):
    return _book._load_all(path, hooks=_hooks())


def read_orders(path: str) -> list[dict]:
    return _book.read_orders(path, hooks=_hooks())


def _text(value) -> str:
    return _book._text(value, hooks=_hooks())


def group_orders(records: list[dict]) -> list[dict]:
    return _book.group_orders(records, hooks=_hooks())


def _sleeve_dirs(base_dir: str, state: dict):
    return _book._sleeve_dirs(base_dir, state, hooks=_hooks())


def leg_index(base_dir: str, state: dict):
    return _book.leg_index(base_dir, state, hooks=_hooks())


def _account(state: dict, now):
    return _book._account(state, now, hooks=_hooks())


def _broker_period(book: dict, now, last_price=None):
    return _book._broker_period(book, now, last_price, hooks=_hooks())


def _order_trading_day(row: dict) -> str:
    return _book._order_trading_day(row, hooks=_hooks())


def apply_book_range(payload: dict, *, book_range: str, offset: int = 0,
                     limit: int | None = None) -> dict:
    return _book.apply_book_range(
        payload, book_range=book_range, offset=offset, limit=limit,
        hooks=_hooks())


def real_book(now, base_dir: str, *, book=None, book_range: str | None = None,
              offset: int = 0, limit: int | None = None) -> dict:
    return _book.real_book(
        now, base_dir, book=book, book_range=book_range, offset=offset,
        limit=limit, hooks=_hooks())


def _build_full_book(now, base_dir, status, path, state, orders_path, day_start,
                     sessions) -> dict:
    return _book._build_full_book(
        now, base_dir, status, path, state, orders_path, day_start, sessions,
        hooks=_hooks())
