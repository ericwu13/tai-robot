"""Issue #603: a tracked portfolio entry reject with nothing filled.

Master re-sends that entry on every later bar, posts no reject notice,
and leaves the sleeve's simulated position open. These tests drive
``bind_portfolio_rejection`` → ``note_order_rejected`` → the next-bar
rebalance with the existing fakes.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

try:
    import time_machine
except ImportError:  # skip a frozen leg only when the package is absent
    time_machine = None

from scripts.run_portfolio import (
    bind_portfolio_order_notices,
    bind_portfolio_rejection,
    handle_portfolio_new_data,
)
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.fill_poller import FillPoller
from src.live.fill_report import RealFillTracker
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec

TPE = timezone(timedelta(hours=8))
DAY = datetime(2026, 12, 1)
# PR #596's TAI_TEST_NOW conftest is not on master. Freeze inline.
CLOCKS = (
    None,
    datetime(2026, 12, 31, 14, 59, tzinfo=TPE),
    datetime(2026, 12, 31, 15, 1, tzinfo=TPE),
    datetime(2026, 12, 31, 6, 30, tzinfo=TPE),
    datetime(2026, 12, 31, 4, 59, tzinfo=TPE),
    datetime(2026, 12, 31, 13, 44, tzinfo=TPE),
)
CLOCK_IDS = ("unfrozen", "14:59", "15:01", "06:30", "04:59", "13:44")


class _AlwaysLong1m(BacktestStrategy):
    display_name = "AlwaysLong1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


class _AlwaysLongH1(BacktestStrategy):
    display_name = "AlwaysLongH1"
    kline_type = 0
    kline_minute = 60

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("LongH1", OrderSide.LONG, qty=1)


class _WantLongH1(BacktestStrategy):
    """H1 sleeve that holds long while ``want`` is set."""

    display_name = "WantLongH1"
    kline_type = 0
    kline_minute = 60

    def __init__(self) -> None:
        self.want = True

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if self.want and broker.position_size == 0:
            broker.entry("LongH1", OrderSide.LONG, qty=1)
        elif not self.want and broker.position_size > 0:
            broker.close("LongH1", "SignalExit")


class _AlwaysShort1m(BacktestStrategy):
    display_name = "AlwaysShort1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Short", OrderSide.SHORT, qty=1)


class _WantShort(BacktestStrategy):
    display_name = "WantShort"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.want = True

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if self.want and broker.position_size == 0:
            broker.entry("Short", OrderSide.SHORT, qty=1)
        elif not self.want and broker.position_size > 0:
            broker.close("Short", "SignalExit")


class _AlwaysLong15m(BacktestStrategy):
    display_name = "AlwaysLong15m"
    kline_type = 0
    kline_minute = 15

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long15", OrderSide.LONG, qty=1)


class _WantLong(BacktestStrategy):
    """Holds long while ``want`` is set; flats when it is cleared."""

    display_name = "WantLong"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.want = True

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if self.want and broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)
        elif not self.want and broker.position_size > 0:
            broker.close("Long", "SignalExit")


class _ShortWhen(BacktestStrategy):
    display_name = "ShortWhen"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.go = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if self.go and broker.position_size == 0:
            broker.entry("Short", OrderSide.SHORT, qty=1)


class _LongTwo(BacktestStrategy):
    display_name = "LongTwo"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=2)


class _ExitOnDrop1m(BacktestStrategy):
    display_name = "ExitOnDrop1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.close >= 41000:
            broker.entry("Long", OrderSide.LONG, qty=1)
        elif broker.position_size > 0 and bar.close < 40950:
            broker.close("Long", "SignalExit")


def _at(minute: int, hour: int = 9) -> datetime:
    return DAY.replace(hour=hour, minute=minute)


def _bar(when: datetime, close: int = 41005) -> Bar:
    return Bar("TMF00", when, close, close + 10, close - 10, close, 50, 60)


def _cancel_row(seq: str, *, typ: str = "C", err: str = "N") -> str:
    fields = [""] * 26
    fields[0] = seq
    fields[2] = typ
    fields[3] = err
    fields[8] = "TM0000"
    fields[23] = "20261201"
    fields[24] = "09:01:02"
    return ",".join(fields)


def _deal_row(seq: str, price: str = "41005.000000", *, qty: str = "1",
              deal: str = "0000000001") -> str:
    fields = [""] * 48
    fields[2] = "D"
    fields[3] = "N"
    fields[8] = "TM0000"
    fields[11] = price
    fields[20] = qty
    fields[23] = "20261201"
    fields[24] = "09:01:02"
    fields[38] = deal
    fields[47] = seq
    return ",".join(fields)


def _drive(book, start: datetime, minutes: int, *, reject: bool = True) -> None:
    for i in range(minutes):
        book.feed(start + timedelta(minutes=i))
        if reject and book.coord._pending_order is not None:
            book.reject_pending()


def _decisions(runner) -> list[str]:
    path = Path(runner._session_path).parent / "decisions.csv"
    if not path.is_file():
        return []
    rows = path.read_text(encoding="utf-8").splitlines()
    actions = []
    for line in rows[1:]:
        parts = line.split(",")
        if len(parts) > 3:
            actions.append(parts[3])
    return actions


def _signed(runner) -> int:
    size = int(getattr(runner.broker, "position_size", 0) or 0)
    if size <= 0:
        return 0
    if runner.broker.position_side == OrderSide.SHORT:
        return -size
    return size


class _Book:
    def __init__(self, tmp_path, strategies, *, max_lots=None, max_net=2):
        self.sent: list[NetOrderIntent] = []
        self.posted: list[str] = []
        self.n = 0
        sleeves = {}
        specs = []
        for sid, strategy in strategies.items():
            sleeves[sid] = LiveRunner(
                strategy=strategy, symbol="TMF00", point_value=10,
                log_dir=str(tmp_path / "live"), bot_name=sid,
            )
            spec = SleeveSpec(
                sid, type(strategy).__name__, family="pullback_long",
                execution_mode="real",
            )
            if max_lots and sid in max_lots:
                spec.max_lots = max_lots[sid]
            specs.append(spec)
        self.coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, max_net_lots=max_net,
                max_gross_lots=max(max_net, 2),
                max_same_strategy_lots=max(max_net, 2),
                enable_regime_overlay=False,
            ),
            specs=specs,
            sleeves=sleeves,
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=self._exec,
        )
        bind_portfolio_order_notices(
            self.coord,
            lambda msg, priority=False: self.posted.append(msg),
        )
        self.coord.start_all()
        self.poller = FillPoller(self.coord.guard)
        self.tracker = RealFillTracker()
        bind_portfolio_rejection(self.coord, self.tracker, self.poller)

    def _exec(self, intent: NetOrderIntent) -> str:
        self.n += 1
        seq = f"23156000000{self.n:02d}"
        self.sent.append(intent)
        return seq

    def feed(self, when: datetime, close: int = 41005):
        return self.coord.on_1m_bar(_bar(when, close), now=when)

    def arm_pending(self, action: str, current: int, qty: int = 1) -> str:
        seq = self.coord._pending_order["seq"]
        side = "B" if self.coord._pending_order["intent"].buy_sell == "BUY" else "S"
        self.tracker.register_order(
            seq, action, 0, 41005, qty=qty, product="TM0000", side=side)
        self.poller.start(action, current, com_available=True, order_seq=seq)
        return seq

    def reject_pending(self, *, typ: str = "C", err: str = "N") -> str:
        pending = self.coord._pending_order
        assert pending is not None
        action = pending["action"]
        current = int(pending["intent"].current_net_qty)
        qty = abs(int(pending["delta"]))
        seq = self.arm_pending(action, current, qty=qty)
        handle_portfolio_new_data(
            self.coord, self.tracker, self.poller, _cancel_row(seq, typ=typ, err=err))
        return seq

    def fill_pending(self, qty: int = 1) -> str:
        pending = self.coord._pending_order
        assert pending is not None
        action = pending["action"]
        current = int(pending["intent"].current_net_qty)
        seq = self.arm_pending(action, current, qty=abs(int(pending["delta"])))
        handle_portfolio_new_data(
            self.coord, self.tracker, self.poller, _deal_row(seq, qty=str(qty)))
        return seq

    def order_sent(self) -> int:
        return sum(1 for msg in self.posted if "Order Sent" in msg)

    def order_failed(self) -> int:
        return sum(1 for msg in self.posted if "Order Failed" in msg)


@pytest.fixture(params=CLOCKS, ids=CLOCK_IDS)
def frozen_clock(request):
    instant = request.param
    if instant is None:
        yield "unfrozen"
        return
    if time_machine is None:
        pytest.skip("time_machine is not installed")
    with time_machine.travel(instant, tick=True):
        yield instant.strftime("%H:%M")


def test_twenty_bar_entry_reject_sends_once_and_notifies(tmp_path, frozen_clock):
    book = _Book(tmp_path, {"sleeve": _AlwaysLong1m()})
    start = _at(0)
    for i in range(20):
        book.feed(start + timedelta(minutes=i))
        if book.coord._pending_order is not None:
            book.reject_pending()
    runner = book.coord.sleeves["sleeve"]
    assert len(book.sent) == 1
    assert book.order_sent() == 1
    assert book.order_failed() == 1
    assert _signed(runner) == 0
    assert book.coord.current_real_net_qty == 0
    assert book.coord.guard.halted is False
    assert runner.broker.trades == []


@pytest.mark.parametrize("timeframe", ["1m", "H1"])
def test_new_entry_after_signal_reset_sends_once(tmp_path, frozen_clock, timeframe):
    if timeframe == "1m":
        strategy = _WantLong()
        book = _Book(tmp_path, {"sleeve": strategy})
        book.feed(_at(0))
        assert len(book.sent) == 1
        book.reject_pending()
        assert _signed(book.coord.sleeves["sleeve"]) == 0

        # Signal still on: flattening the sim is not a reset, so no re-send.
        book.feed(_at(1))
        assert len(book.sent) == 1
        assert _signed(book.coord.sleeves["sleeve"]) == 0

        strategy.want = False
        book.feed(_at(2))
        assert len(book.sent) == 1

        strategy.want = True
        book.feed(_at(3))
    else:
        strategy = _WantLongH1()
        book = _Book(tmp_path, {"sleeve": strategy})
        start = datetime(2026, 12, 1, 8, 45)
        _drive(book, start, 61)
        assert len(book.sent) == 1
        assert _signed(book.coord.sleeves["sleeve"]) == 0

        # Next H1 bar, signal still on: re-open is discarded, no second send.
        _drive(book, start + timedelta(minutes=61), 60)
        assert len(book.sent) == 1

        strategy.want = False
        _drive(book, start + timedelta(minutes=121), 60, reject=False)
        assert len(book.sent) == 1
        assert _signed(book.coord.sleeves["sleeve"]) == 0

        strategy.want = True
        _drive(book, start + timedelta(minutes=181), 60, reject=False)

    assert len(book.sent) == 2
    assert book.sent[-1].buy_sell == "BUY" and book.sent[-1].qty == 1
    assert book.order_failed() == 1


def test_h1_always_long_holds_across_strategy_bars_until_signal_reset(
        tmp_path, frozen_clock):
    strategy = _WantLongH1()
    book = _Book(tmp_path, {"sleeve": strategy})
    start = datetime(2026, 12, 1, 8, 45)
    # 08:45 through 11:44 covers the 09:45 and 10:45 H1 closes.
    _drive(book, start, 180)
    assert len(book.sent) == 1
    assert book.order_failed() == 1
    assert _signed(book.coord.sleeves["sleeve"]) == 0
    assert book.coord.guard.halted is False

    strategy.want = False
    _drive(book, start + timedelta(minutes=180), 60, reject=False)
    assert len(book.sent) == 1

    strategy.want = True
    _drive(book, start + timedelta(minutes=240), 60, reject=False)
    assert len(book.sent) == 2
    assert book.sent[-1].buy_sell == "BUY" and book.sent[-1].qty == 1


def test_always_short_reject_does_not_resend_until_release(tmp_path, frozen_clock):
    strategy = _WantShort()
    book = _Book(tmp_path, {"sleeve": strategy})
    book.feed(_at(0))
    assert len(book.sent) == 1 and book.sent[0].buy_sell == "SELL"
    book.reject_pending()
    assert _signed(book.coord.sleeves["sleeve"]) == 0

    book.feed(_at(1))
    assert len(book.sent) == 1
    assert _signed(book.coord.sleeves["sleeve"]) == 0

    strategy.want = False
    book.feed(_at(2))
    assert len(book.sent) == 1
    assert book.coord._entry_reject_hold == {}

    strategy.want = True
    book.feed(_at(3))
    assert len(book.sent) == 2
    assert book.sent[-1].buy_sell == "SELL" and book.sent[-1].qty == 1


def test_held_reopen_writes_no_trade_notice_or_order(tmp_path, frozen_clock):
    book = _Book(tmp_path, {"sleeve": _AlwaysLong1m()})
    book.feed(_at(0))
    book.reject_pending()
    runner = book.coord.sleeves["sleeve"]
    sent_after_reject = len(book.sent)
    notices_after_reject = len(book.posted)
    decisions_after_reject = _decisions(runner)

    book.feed(_at(1))
    assert len(book.sent) == sent_after_reject
    assert book.order_sent() == 1
    assert len(book.posted) == notices_after_reject
    assert runner.broker.trades == []
    assert _signed(runner) == 0
    # The strategy still logs its own sim entry before the hold discards it.
    assert _decisions(runner)[len(decisions_after_reject):] == ["ENTRY", "ENTRY_FILL"]


def test_fifteen_min_sleeve_does_not_resend_before_its_next_strategy_bar(
        tmp_path, frozen_clock):
    """A 1-min bar that does not finish the sleeve's timeframe is not a reset."""
    strategy = _AlwaysLong15m()
    book = _Book(tmp_path, {"sleeve": strategy})
    start = datetime(2026, 12, 1, 9, 0)
    for i in range(46):
        book.feed(start + timedelta(minutes=i))
        if book.coord._pending_order is not None:
            book.reject_pending()
    assert len(book.sent) == 1
    assert book.order_failed() == 1
    assert _signed(book.coord.sleeves["sleeve"]) == 0
    assert book.coord.guard.halted is False


def test_rejected_sleeve_does_not_hide_the_other_sleeve(tmp_path, frozen_clock):
    short = _ShortWhen()
    book = _Book(tmp_path, {"a": _AlwaysLong1m(), "b": short})
    book.feed(_at(0))
    assert len(book.sent) == 1 and book.sent[0].buy_sell == "BUY"
    book.reject_pending()
    assert _signed(book.coord.sleeves["a"]) == 0

    short.go = True
    book.feed(_at(1))
    assert _signed(book.coord.sleeves["a"]) == 0
    assert _signed(book.coord.sleeves["b"]) == -1
    assert len(book.sent) == 2
    assert book.sent[-1].buy_sell == "SELL" and book.sent[-1].qty == 1
    assert book.coord.current_real_net_qty == 0
    assert book.coord.guard.halted is False


def test_partial_fill_then_reject_keeps_booked_lots(tmp_path, frozen_clock):
    book = _Book(tmp_path, {"sleeve": _LongTwo()}, max_lots={"sleeve": 2}, max_net=2)
    book.feed(_at(0))
    assert book.sent[-1].qty == 2
    seq = book.arm_pending("entry", 0, qty=2)
    handle_portfolio_new_data(
        book.coord, book.tracker, book.poller, _deal_row(seq, qty="1"))
    assert book.coord.current_real_net_qty == 1
    handle_portfolio_new_data(
        book.coord, book.tracker, book.poller, _cancel_row(seq))
    runner = book.coord.sleeves["sleeve"]
    assert book.coord.current_real_net_qty == 1
    assert book.coord._pending_order is None
    assert book.coord.guard.halted is False
    assert int(runner.broker.real_lots or 0) == 1
    assert _signed(runner) == 2
    book.feed(_at(1))
    # Master leaves the unfilled remainder for the next rebalance.
    assert book.coord.guard.halted is False
    assert int(runner.broker.real_lots or 0) == 1


def test_exit_reject_halts(tmp_path, frozen_clock):
    book = _Book(tmp_path, {"sleeve": _ExitOnDrop1m()})
    book.feed(_at(0), close=41005)
    book.fill_pending()
    assert book.coord.current_real_net_qty == 1
    book.feed(_at(1), close=40940)
    assert book.coord._pending_order is not None
    assert book.coord._pending_order["action"] == "exit"
    book.reject_pending()
    assert book.coord.guard.halted is True
    assert book.coord.current_real_net_qty == 1
    assert _signed(book.coord.sleeves["sleeve"]) == 0
    book.feed(_at(2), close=40930)
    assert len(book.sent) == 2


def test_untracked_reject_halts(tmp_path, frozen_clock):
    book = _Book(tmp_path, {"sleeve": _AlwaysLong1m()})
    book.feed(_at(0))
    seq = book.coord._pending_order["seq"]
    book.tracker.register_order(seq, "entry", 0, 41005, product="TM0000", side="B")
    # Poller never started: bind treats the row as untracked and halts.
    handle_portfolio_new_data(
        book.coord, book.tracker, book.poller, _cancel_row(seq))
    assert book.coord.guard.halted is True
    assert book.coord._pending_order is not None
    assert _signed(book.coord.sleeves["sleeve"]) == 1
    book.feed(_at(1))
    assert len(book.sent) == 1
