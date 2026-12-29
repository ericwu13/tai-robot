"""Scorecard book move: src.scorecard.book matches the dashboard shims."""

from __future__ import annotations

import json
import subprocess
import sys
from datetime import datetime
from pathlib import Path

from scripts.dashboard import real_book, real_pnl, real_trips, snapshot
from scripts.monitor.common import TZ_TPE
from src.scorecard import book
from tests.test_dashboard_real_book import NOW, _book, _order
from tests.test_dashboard_real_pnl import DAY_START, PV, trade

REPO = Path(__file__).resolve().parents[1]


def _clear_caches():
    real_book._orders_cache.clear()
    real_book._full_book_cache.clear()
    real_trips._trading_date_memo.clear()
    real_trips._pre_cutover_cache.clear()
    snapshot._stat_cache.clear()
    book._orders_cache.clear()
    book._full_book_cache.clear()
    book._trading_date_memo.clear()
    book._pre_cutover_cache.clear()
    book._stat_cache.clear()


def _tpe(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ_TPE)


def test_scorecard_book_import_loads_no_scripts_modules():
    code = (
        "import sys\n"
        "import src.scorecard.book\n"
        "leaked = sorted(n for n in sys.modules "
        "if n == 'scripts' or n.startswith('scripts.'))\n"
        "assert not leaked, leaked\n"
    )
    subprocess.check_call([sys.executable, "-c", code], cwd=str(REPO))


def test_cost_and_classify_match_dashboard_shims():
    samples = [
        trade(side="SHORT", entry=45000, exit_=44900, real_entry=44980,
              real_exit=44921, real_entry_dt="2026-10-20 09:00:02",
              real_exit_dt="2026-10-20 13:43:03"),
        trade(source="paper"),
        trade(source="real"),
        trade(real_entry=45000, real_exit=45811, source=""),
    ]
    for row in samples:
        assert real_pnl.classify(row, PV) == book.classify(row, PV)
        assert real_pnl.is_real_order(row) == book.is_real_order(row)
    assert real_pnl.trade_cost(10, 45000, 44900, 2) == book.trade_cost(10, 45000, 44900, 2)
    assert real_pnl.trade_cost(50, 45000, 44900, 1) == book.trade_cost(50, 45000, 44900, 1)
    assert real_pnl.summarize(samples, PV, DAY_START) == book.summarize(samples, PV, DAY_START)


def test_taifex_trading_date_friday_and_holiday_nights_match():
    stamps = [
        "2026-12-18 17:17",  # Friday night
        "2026-12-19 04:58",
        "2026-12-21 09:16",
        "2026-12-21 15:00",
        "2026-12-31 20:00",  # night before 2027-01-01 holiday
        "2027-01-01 10:00",
        "2026-12-25 10:19",
    ]
    _clear_caches()
    for stamp in stamps:
        when = _tpe(stamp)
        assert real_trips.taifex_trading_date(when) == book.taifex_trading_date(when)
        assert snapshot.trading_day_start(when) == book.trading_day_start(when)


def test_order_grouping_and_trip_pairing_match():
    records = [
        _order("S1", 0, -1, 38531, "2026-12-09 09:46:05"),
        _order("S2", -1, 0, 38886, "2026-12-09 10:01:03"),
    ]
    grouped_old = real_book.group_orders(records)
    grouped_new = book.group_orders(records)
    assert grouped_old == grouped_new
    old_trips, old_open = real_trips.pair_coordinator_trips(
        [real_trips.settle_order_price(row, []) for row in grouped_old],
        point_value=10, cost_rt=70.0)
    new_trips, new_open = book.pair_coordinator_trips(
        [book.settle_order_price(row, []) for row in grouped_new],
        point_value=10, cost_rt=70.0)
    assert old_trips == new_trips
    assert old_open == new_open
    assert real_trips.summarize_trips(old_trips, NOW) == book.summarize_trips(new_trips, NOW)


def _payload(fn, now, live):
    _clear_caches()
    got = fn(now, str(live))
    got.pop("revision", None)
    got.pop("mtime_ns", None)
    return got


def test_real_book_matches_on_weekday_friday_and_holiday_nights(tmp_path):
    friday_orders = [
        _order("D1", 0, 1, 39010, "2026-12-18 17:17:00"),
        _order("D2", 1, 0, 39023, "2026-12-18 23:01:00"),
        _order("D3", 0, 1, 39273, "2026-12-21 09:01:00"),
        _order("D4", 1, 0, 39265, "2026-12-21 09:16:00"),
    ]
    holiday_orders = [
        _order("H1", 0, -1, 38531, "2026-12-31 20:00:00"),
        _order("H2", -1, 0, 38480, "2027-01-04 09:16:00"),
    ]
    cases = [
        (_book(tmp_path / "weekday"), NOW),
        (_book(tmp_path / "friday", orders=friday_orders, sessions=False),
         _tpe("2026-12-21 13:42")),
        (_book(tmp_path / "holiday", orders=holiday_orders, sessions=False),
         _tpe("2027-01-04 10:00")),
    ]
    for (live, _state), now in cases:
        old = _payload(real_book.real_book, now, live)
        new = _payload(book.real_book, now, live)
        assert json.dumps(old, sort_keys=True, default=str) == json.dumps(
            new, sort_keys=True, default=str)
        assert old["available"] is True
        if now.hour >= 15 or now.weekday() >= 5 or now.month == 1:
            assert old["current_trading_day"]
