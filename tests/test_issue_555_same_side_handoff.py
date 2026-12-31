"""Issue #555: a same-side real-sleeve handoff with no net order.

Dec 31 TPE night: V3 short @38655, then on the 01:01 bar V3 takes profit
and ShortOnly enters short. Account net stays -1, so no order is sent.
The transferred lot is booked at V3's recorded real entry (38655) in
ledger-only handoff fields. Live real_* prices and stops stay as master.
Fixtures go through the real PortfolioCoordinator, sleeve brokers,
session.json save/load and the real_book loader. Seqs are synthetic.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

import pytest

from scripts.dashboard import real_book, snapshot
from scripts.dashboard.real_pnl import classify
from scripts.monitor.common import TZ_TPE
from src.backtest.broker import BrokerContext, OrderSide, Trade
from src.backtest.engine import BacktestEngine
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner, LiveState
from src.live.session_store import load_session, save_session
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec
from src.scorecard import book
from src.utils import sleeve_book

NIGHT = datetime(2026, 12, 31)
BOOK_NOW = datetime(2026, 12, 31, 8, 0, tzinfo=TZ_TPE)
STOP_POINTS = 453
RR_RATIO = 1.5
HANDOFF = "handoff"
ENTRY_PX = 38655
EXIT_PX = 38479
HANDOFF_BAR = 38465


def _at(hour: int, minute: int) -> datetime:
    return NIGHT.replace(hour=hour, minute=minute)


def _bar(dt: datetime, close: int, *, high: int | None = None,
         low: int | None = None) -> Bar:
    return Bar("TMF00", dt, close, close + 10 if high is None else high,
               close - 10 if low is None else low, close, 50, 60)


def _clear_caches():
    real_book._orders_cache.clear()
    real_book._full_book_cache.clear()
    snapshot._stat_cache.clear()
    sleeve_book._STAT_CACHE.clear()
    book._orders_cache.clear()
    book._full_book_cache.clear()
    book._stat_cache.clear()


class _V3Short(BacktestStrategy):
    """Short on the first bar, take-profit on the 01:01 bar."""

    display_name = "2.11BbandSmaShortV3"
    kline_type = 0
    kline_minute = 1

    def __init__(self, *, qty: int = 1, exit_at: datetime | None = None) -> None:
        self.qty = qty
        self.exit_at = exit_at or _at(1, 1)
        self.entered = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("V3Short", OrderSide.SHORT, qty=self.qty)
            self.entered = True
        elif broker.position_size > 0 and bar.dt >= self.exit_at:
            broker.close("V3Short", tag="TP")


class _ShortOnly(BacktestStrategy):
    """Enter short on the handoff bar and re-anchor stop/target every bar."""

    display_name = "BollingerBreakoutATRShortOnly"
    kline_type = 0
    kline_minute = 1

    def __init__(self, *, qty: int = 1, enter_at: datetime | None = None) -> None:
        self.qty = qty
        self.enter_at = enter_at or _at(1, 1)
        self.last_ep = 0
        self.last_stop = 0
        self.last_target = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.dt >= self.enter_at:
            broker.entry("ShortOnly", OrderSide.SHORT, qty=self.qty)
            return
        if broker.position_size > 0:
            ep = broker.effective_entry_price()
            self.last_ep = ep
            self.last_stop = ep + STOP_POINTS
            self.last_target = ep - int(STOP_POINTS * RR_RATIO)


class _V3Long(_V3Short):
    display_name = "LongV3"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("V3Long", OrderSide.LONG, qty=self.qty)
            self.entered = True
        elif broker.position_size > 0 and bar.dt >= self.exit_at:
            broker.close("V3Long", tag="TP")


class _LongOnly(_ShortOnly):
    display_name = "BollingerBreakoutATRLongOnly"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.dt >= self.enter_at:
            broker.entry("LongOnly", OrderSide.LONG, qty=self.qty)
            return
        if broker.position_size > 0:
            ep = broker.effective_entry_price()
            self.last_ep = ep
            self.last_stop = ep - STOP_POINTS
            self.last_target = ep + int(STOP_POINTS * RR_RATIO)


class _HoldShort(BacktestStrategy):
    display_name = "HoldShort"
    kline_type = 0
    kline_minute = 1

    def __init__(self, *, qty: int = 1, enter: bool = True) -> None:
        self.qty = qty
        self.enter = enter
        self.entered = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if (self.enter and broker.position_size == 0 and not self.entered):
            broker.entry("Hold", OrderSide.SHORT, qty=self.qty)
            self.entered = True


class _LateShort(_HoldShort):
    display_name = "LateShort"

    def __init__(self, *, qty: int = 1, enter_at: datetime | None = None) -> None:
        super().__init__(qty=qty)
        self.enter_at = enter_at or _at(1, 1)
        self.entered = False

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered and bar.dt >= self.enter_at:
            broker.entry("Late", OrderSide.SHORT, qty=self.qty)
            self.entered = True


def _runner(tmp_path: Path, name: str, strategy: BacktestStrategy) -> LiveRunner:
    return LiveRunner(
        strategy=strategy, symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name=name,
    )


def _coord(tmp_path: Path, strategies: dict, *, real: tuple,
           executor=None, max_lots: int = 2) -> PortfolioCoordinator:
    sleeves = {sid: _runner(tmp_path, sid, s) for sid, s in strategies.items()}
    specs = [
        SleeveSpec(sid, type(s).__name__, family="breakout_short",
                   execution_mode="real" if sid in real else "paper",
                   max_lots=max_lots)
        for sid, s in strategies.items()
    ]
    return PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=max_lots,
            max_same_strategy_lots=max_lots, enable_regime_overlay=False,
        ),
        specs=specs,
        sleeves=sleeves,
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=executor,
    )


def _recorder(sent: list):
    def _exec(intent: NetOrderIntent) -> str:
        sent.append(intent)
        return f"23156274{len(sent):05d}"
    return _exec


def _session(runner: LiveRunner) -> dict:
    return load_session(runner._session_path) or {}


def _trades(runner: LiveRunner) -> list[dict]:
    return _session(runner)["broker"]["trades"]


def _fill(coord: PortfolioCoordinator, price: int, when: datetime, qty: int = 1):
    seq = coord._pending_order["seq"]
    stamp = when.strftime("%Y%m%d %H:%M:%S")
    assert coord.note_seq_fill(seq, price, qty=qty, now=when, fill_dt=stamp)
    return seq


def _open_v3(coord, sent, *, entry_px: int = ENTRY_PX, qty: int = 1,
             fill_px: int | None = None):
    coord.start_all()
    coord.on_1m_bar(_bar(_at(0, 0), entry_px), now=_at(0, 0))
    assert sent and sent[-1].buy_sell in ("SELL", "BUY")
    return _fill(coord, entry_px if fill_px is None else fill_px,
                 _at(0, 1), qty=qty)


def _handoff_bar(coord, sent, close: int = HANDOFF_BAR):
    before = len(sent)
    coord.on_1m_bar(_bar(_at(1, 1), close), now=_at(1, 1))
    return before


def _flatten(coord, sent, price: int = EXIT_PX, qty: int = 1):
    coord.on_1m_bar(_bar(_at(4, 58), price), now=_at(4, 58))
    assert sent[-1].buy_sell in ("BUY", "SELL")
    return _fill(coord, price, _at(4, 58), qty=qty)


def _book(tmp_path: Path) -> dict:
    _clear_caches()
    return real_book.real_book(BOOK_NOW, str(tmp_path / "live"))


def _api_trades(tmp_path: Path) -> list[dict]:
    got = snapshot.fleet_trades(
        BOOK_NOW, str(tmp_path / "live"), session="2026-12-30")
    return got["trades"]


def _freeze_wall(monkeypatch, when: datetime) -> None:
    """Pin LiveRunner / coordinator wall clocks. Production bar stamps
    must ignore this; a leak shows up as a trading-day bridge miss."""
    real = datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            stamp = when
            if tz is None:
                return stamp.replace(tzinfo=None)
            if stamp.tzinfo is None:
                return stamp.replace(tzinfo=tz)
            return stamp.astimezone(tz)

    monkeypatch.setattr("src.live.live_runner.datetime", _Frozen)
    monkeypatch.setattr("src.portfolio.coordinator.datetime", _Frozen)


def _run_dec31_handoff(tmp_path: Path):
    sent: list[NetOrderIntent] = []
    coord = _coord(tmp_path, {"v3": _V3Short(), "short": _ShortOnly()},
                   real=("v3", "short"), executor=_recorder(sent))
    _open_v3(coord, sent)
    _handoff_bar(coord, sent)
    _flatten(coord, sent)
    return coord, _book(tmp_path)


class TestDec31Fixture:
    @pytest.mark.parametrize("wall", [
        None,
        datetime(2026, 12, 31, 14, 59, tzinfo=TZ_TPE),
        datetime(2026, 12, 31, 15, 13, tzinfo=TZ_TPE),
    ])
    def test_handoff_books_broker_cost_and_the_session_bridge_is_zero(
            self, tmp_path, monkeypatch, wall):
        if wall is not None:
            _freeze_wall(monkeypatch, wall)
        sent: list[NetOrderIntent] = []
        v3 = _V3Short()
        short = _ShortOnly()
        coord = _coord(tmp_path, {"v3": v3, "short": short},
                       real=("v3", "short"), executor=_recorder(sent))
        entry_seq = _open_v3(coord, sent)
        assert coord.current_real_net_qty == -1
        assert coord.sleeves["v3"].broker.real_entry_price == ENTRY_PX

        before = _handoff_bar(coord, sent)
        assert len(sent) == before
        assert coord._pending_order is None
        assert coord.current_real_net_qty == -1

        v3_trade = coord.sleeves["v3"].broker.trades[-1]
        assert v3_trade.real_exit_price == 0
        assert v3_trade.exit_handoff == HANDOFF
        assert v3_trade.exit_handoff_price == ENTRY_PX
        assert v3_trade.exit_order_seq == ""
        assert v3_trade.real_entry_price == ENTRY_PX
        assert v3_trade.entry_order_seq == entry_seq

        opener = coord.sleeves["short"].broker
        assert opener.position_size == 1
        assert opener.real_entry_price == 0
        assert opener.net_fill_price == 0
        assert opener.real_lots is None
        assert opener.entry_handoff == HANDOFF
        assert opener.entry_handoff_price == ENTRY_PX
        assert opener.entry_order_seq == ""
        saved_open = _session(coord.sleeves["short"])["broker"]
        assert saved_open["real_entry_price"] == 0
        assert saved_open["entry_handoff"] == HANDOFF
        assert saved_open["entry_handoff_price"] == ENTRY_PX
        saved_v3 = _trades(coord.sleeves["v3"])[-1]
        assert saved_v3["real_exit_price"] == 0
        assert saved_v3["exit_handoff"] == HANDOFF
        assert saved_v3["exit_handoff_price"] == ENTRY_PX

        exit_seq = _flatten(coord, sent)
        short_trade = _trades(coord.sleeves["short"])[-1]
        assert short_trade["real_entry_price"] == 0
        assert short_trade["real_exit_price"] == EXIT_PX
        assert short_trade["entry_handoff"] == HANDOFF
        assert short_trade["entry_handoff_price"] == ENTRY_PX
        assert short_trade["exit_order_seq"] == exit_seq
        assert short_trade["source"] == "real"
        assert short_trade["real_lots"] == 1

        got = _book(tmp_path)
        rows = {r["strategy"]: r for r in got["sleeve_trips"]}
        v3_row = rows["2.11BbandSmaShortV3"]
        so_row = rows["BollingerBreakoutATRShortOnly"]
        assert v3_row["unattributed"] is False and v3_row["missing"] is False
        assert so_row["unattributed"] is False and so_row["missing"] is False
        assert (v3_row["entry_price"], v3_row["exit_price"]) == (ENTRY_PX, ENTRY_PX)
        assert (so_row["entry_price"], so_row["exit_price"]) == (ENTRY_PX, EXIT_PX)
        assert v3_row["gross_pnl"] == 0
        assert so_row["gross_pnl"] == (ENTRY_PX - EXIT_PX) * 10
        assert got["bridge"]["session"]["bridge_net"] == 0
        assert got["bridge"]["trading_day"]["bridge_net"] == 0
        assert v3_row["trading_day"] == "2026-12-31"
        assert so_row["trading_day"] == "2026-12-31"
        assert len(got["trips"]) == 1
        assert got["trips"][0]["missing"] is False

        api = {r["bot_id"]: r for r in _api_trades(tmp_path)}
        assert api["TMF00_v3"]["real_status"] == "real"
        assert api["TMF00_short"]["real_status"] == "real"
        assert classify(saved_v3, 10)["status"] == "real"
        assert classify(short_trade, 10)["status"] == "real"

    @pytest.mark.parametrize("wall", [
        datetime(2026, 12, 31, 8, 0, tzinfo=TZ_TPE),
        datetime(2026, 12, 31, 14, 59, tzinfo=TZ_TPE),
        datetime(2026, 12, 31, 15, 0, tzinfo=TZ_TPE),
        datetime(2026, 12, 31, 15, 13, tzinfo=TZ_TPE),
        datetime(2026, 12, 31, 23, 59, 30, tzinfo=TZ_TPE),
        datetime(2026, 12, 30, 10, 0, tzinfo=TZ_TPE),
        datetime(2027, 1, 1, 0, 0, 30, tzinfo=TZ_TPE),
        datetime(2027, 1, 5, 10, 0, tzinfo=TZ_TPE),
    ])
    def test_handoff_bridge_stays_zero_under_frozen_wall_clocks(
            self, tmp_path, monkeypatch, wall):
        _freeze_wall(monkeypatch, wall)
        coord, got = _run_dec31_handoff(tmp_path)
        rows = {r["strategy"]: r for r in got["sleeve_trips"]}
        v3_row = rows["2.11BbandSmaShortV3"]
        so_row = rows["BollingerBreakoutATRShortOnly"]
        v3_trade = _trades(coord.sleeves["v3"])[-1]
        short_trade = _trades(coord.sleeves["short"])[-1]
        assert v3_trade["exit_dt"] == "2026-12-31 01:02:00"
        assert short_trade["entry_dt"] == "2026-12-31 01:02:00"
        assert short_trade["exit_dt"] == "2026-12-31 04:58"
        assert v3_row["trading_day"] == "2026-12-31"
        assert so_row["trading_day"] == "2026-12-31"
        assert v3_row["exit_time"].startswith("2026-12-31")
        assert got["bridge"]["session"]["bridge_net"] == 0
        assert got["bridge"]["trading_day"]["bridge_net"] == 0
        assert got["bridge"]["trading_day"]["account_net"] == 1714
        assert got["bridge"]["trading_day"]["strategy_net"] == 1714

    def test_short_only_stop_stays_on_its_own_entry_across_restart(self, tmp_path):
        sent: list[NetOrderIntent] = []
        short = _ShortOnly()
        coord = _coord(tmp_path, {"v3": _V3Short(), "short": short},
                       real=("v3", "short"), executor=_recorder(sent))
        _open_v3(coord, sent)
        _handoff_bar(coord, sent)
        own = coord.sleeves["short"].broker.entry_price
        coord.on_1m_bar(_bar(_at(1, 2), 38460), now=_at(1, 2))
        assert coord.sleeves["short"].broker.real_entry_price == 0
        assert short.last_ep == own
        assert short.last_stop == own + STOP_POINTS
        assert short.last_target == own - int(STOP_POINTS * RR_RATIO)
        assert short.last_ep != ENTRY_PX

        saved = load_session(coord.sleeves["short"]._session_path)
        restored = LiveRunner(
            strategy=_ShortOnly(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "restore"), bot_name="short",
        )
        restored.restore_session(saved)
        assert restored.broker.real_entry_price == 0
        assert restored.broker.entry_handoff == HANDOFF
        assert restored.broker.entry_handoff_price == ENTRY_PX
        assert restored.broker.effective_entry_price() == own
        ep = restored.broker.effective_entry_price()
        assert ep + STOP_POINTS == own + STOP_POINTS
        assert ep - int(STOP_POINTS * RR_RATIO) == own - int(STOP_POINTS * RR_RATIO)

        sent2: list[NetOrderIntent] = []
        short2 = _ShortOnly()
        coord2 = _coord(tmp_path, {"v3": _HoldShort(enter=False), "short": short2},
                        real=("v3", "short"), executor=_recorder(sent2))
        assert coord2.start_all(
            broker_net_qty=-1, oi_known=True, now=_at(1, 3)) == "resumed"
        assert coord2.sleeves["short"].broker.real_entry_price == 0
        assert coord2.sleeves["short"].broker.entry_handoff_price == ENTRY_PX
        assert coord2.sleeves["short"].broker.effective_entry_price() == own
        coord2.on_1m_bar(_bar(_at(1, 3), 38455), now=_at(1, 3))
        assert short2.last_ep == own
        assert short2.last_stop == own + STOP_POINTS
        assert short2.last_target == own - int(STOP_POINTS * RR_RATIO)
        assert sent2 == []


class TestLongMirror:
    @pytest.mark.parametrize("wall", [
        None,
        datetime(2026, 12, 31, 14, 59, tzinfo=TZ_TPE),
        datetime(2026, 12, 31, 15, 13, tzinfo=TZ_TPE),
    ])
    def test_long_handoff_books_the_closing_sleeves_real_cost(
            self, tmp_path, monkeypatch, wall):
        if wall is not None:
            _freeze_wall(monkeypatch, wall)
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"v3": _V3Long(), "long": _LongOnly()},
                       real=("v3", "long"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(0, 0), ENTRY_PX), now=_at(0, 0))
        assert sent[-1].buy_sell == "BUY"
        _fill(coord, ENTRY_PX, _at(0, 1))
        assert coord.current_real_net_qty == 1

        before = len(sent)
        coord.on_1m_bar(_bar(_at(1, 1), 38670), now=_at(1, 1))
        assert len(sent) == before
        assert coord.sleeves["v3"].broker.trades[-1].real_exit_price == 0
        assert coord.sleeves["v3"].broker.trades[-1].exit_handoff == HANDOFF
        assert coord.sleeves["v3"].broker.trades[-1].exit_handoff_price == ENTRY_PX
        assert coord.sleeves["long"].broker.real_entry_price == 0
        assert coord.sleeves["long"].broker.entry_handoff == HANDOFF
        assert coord.sleeves["long"].broker.entry_handoff_price == ENTRY_PX

        coord.on_1m_bar(_bar(_at(4, 58), 38720), now=_at(4, 58))
        assert sent[-1].buy_sell == "SELL"
        _fill(coord, 38720, _at(4, 58))
        got = _book(tmp_path)
        rows = {r["strategy"]: r for r in got["sleeve_trips"]}
        assert rows["LongV3"]["unattributed"] is False
        assert rows["BollingerBreakoutATRLongOnly"]["unattributed"] is False
        assert rows["LongV3"]["gross_pnl"] == 0
        assert rows["BollingerBreakoutATRLongOnly"]["gross_pnl"] == (38720 - ENTRY_PX) * 10
        assert got["bridge"]["session"]["bridge_net"] == 0
        assert got["bridge"]["trading_day"]["bridge_net"] == 0


class TestNoWrite:
    def test_delta_zero_with_no_ownership_change_writes_nothing(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"hold": _HoldShort()},
                       real=("hold",), executor=_recorder(sent))
        _open_v3(coord, sent)
        before = dict(_session(coord.sleeves["hold"])["broker"])
        coord.on_1m_bar(_bar(_at(1, 1), HANDOFF_BAR), now=_at(1, 1))
        assert len(sent) == 1
        broker = coord.sleeves["hold"].broker
        assert broker.position_size == 1
        assert broker.real_entry_price == ENTRY_PX
        assert broker.entry_handoff == ""
        assert _session(coord.sleeves["hold"])["broker"]["real_entry_price"] == before["real_entry_price"]
        assert coord.sleeves["hold"].broker.trades == []

    def test_handoff_without_a_recorded_real_price_writes_nothing(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"v3": _V3Short(), "short": _ShortOnly()},
                       real=("v3", "short"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(0, 0), ENTRY_PX), now=_at(0, 0))
        _fill(coord, 0, _at(0, 1))
        assert coord.sleeves["v3"].broker.real_entry_price == 0

        before = len(sent)
        coord.on_1m_bar(_bar(_at(1, 1), HANDOFF_BAR), now=_at(1, 1))
        assert len(sent) == before
        v3_trade = coord.sleeves["v3"].broker.trades[-1]
        assert v3_trade.real_exit_price == 0
        assert v3_trade.exit_handoff == ""
        opener = coord.sleeves["short"].broker
        assert opener.real_entry_price == 0
        assert opener.entry_handoff == ""


class TestOppositeReversalUnchanged:
    def test_opposite_side_reversal_still_sends_orders_and_writes_no_handoff(
            self, tmp_path):
        sent: list[NetOrderIntent] = []

        class _LongThenExit(BacktestStrategy):
            display_name = "LongThenExit"
            kline_type = 0
            kline_minute = 1

            def required_bars(self) -> int:
                return 1

            def on_bar(self, bar, data_store, broker: BrokerContext):
                if broker.position_size == 0 and bar.dt < _at(1, 1):
                    broker.entry("L", OrderSide.LONG, qty=1)
                elif broker.position_size > 0 and bar.dt >= _at(1, 1):
                    broker.close("L", tag="X")

        class _ShortOnHandoff(BacktestStrategy):
            display_name = "ShortOnHandoff"
            kline_type = 0
            kline_minute = 1

            def required_bars(self) -> int:
                return 1

            def on_bar(self, bar, data_store, broker: BrokerContext):
                if broker.position_size == 0 and bar.dt >= _at(1, 1):
                    broker.entry("S", OrderSide.SHORT, qty=1)

        coord = _coord(tmp_path, {"a": _LongThenExit(), "b": _ShortOnHandoff()},
                       real=("a", "b"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(0, 0), 39000), now=_at(0, 0))
        _fill(coord, 39000, _at(0, 1))
        coord.on_1m_bar(_bar(_at(1, 1), 39010), now=_at(1, 1))
        assert sent[-1].buy_sell == "SELL"
        assert coord._pending_order is not None
        close_seq = _fill(coord, 39010, _at(1, 2))
        coord.on_1m_bar(_bar(_at(1, 2), 39010), now=_at(1, 2))
        assert sent[-1].target_net_qty == -1
        open_seq = _fill(coord, 39020, _at(1, 3))
        a = coord.sleeves["a"].broker.trades[-1]
        assert (a.real_entry_price, a.real_exit_price) == (39000, 39010)
        assert a.exit_order_seq == close_seq
        assert a.exit_handoff == ""
        b = coord.sleeves["b"].broker
        assert b.real_entry_price == 39020
        assert b.entry_order_seq == open_seq
        assert b.entry_handoff == ""


class TestMultiLot:
    @pytest.mark.parametrize("wall", [
        None,
        datetime(2026, 12, 31, 14, 59, tzinfo=TZ_TPE),
        datetime(2026, 12, 31, 15, 13, tzinfo=TZ_TPE),
    ])
    def test_two_lot_full_handoff_uses_the_recorded_real_price(
            self, tmp_path, monkeypatch, wall):
        if wall is not None:
            _freeze_wall(monkeypatch, wall)
        sent: list[NetOrderIntent] = []
        coord = _coord(
            tmp_path,
            {"v3": _V3Short(qty=2), "short": _ShortOnly(qty=2)},
            real=("v3", "short"), executor=_recorder(sent), max_lots=2,
        )
        _open_v3(coord, sent, qty=2)
        assert coord.current_real_net_qty == -2
        before = _handoff_bar(coord, sent)
        assert len(sent) == before
        assert coord.sleeves["v3"].broker.trades[-1].real_exit_price == 0
        assert coord.sleeves["v3"].broker.trades[-1].exit_handoff == HANDOFF
        assert coord.sleeves["v3"].broker.trades[-1].exit_handoff_price == ENTRY_PX
        assert coord.sleeves["short"].broker.real_entry_price == 0
        assert coord.sleeves["short"].broker.entry_handoff_price == ENTRY_PX
        assert coord.sleeves["short"].broker.real_lots is None
        _flatten(coord, sent, qty=2)
        got = _book(tmp_path)
        rows = {r["strategy"]: r for r in got["sleeve_trips"]}
        assert rows["2.11BbandSmaShortV3"]["lots"] == 2
        assert rows["2.11BbandSmaShortV3"]["unattributed"] is False
        assert rows["BollingerBreakoutATRShortOnly"]["unattributed"] is False
        assert got["bridge"]["session"]["bridge_net"] == 0
        assert got["bridge"]["trading_day"]["bridge_net"] == 0

    def test_partial_qty_mismatch_writes_nothing_and_sends_no_order(self, tmp_path):
        # A holds 2 and goes flat while C and D each open 1. Net stays -2
        # and no order is sent, but two openers cannot be priced from A's
        # one recorded cost, so nothing is written.
        sent: list[NetOrderIntent] = []
        coord = _coord(
            tmp_path,
            {"a": _V3Short(qty=2), "c": _LateShort(qty=1),
             "d": _LateShort(qty=1)},
            real=("a", "c", "d"), executor=_recorder(sent), max_lots=2,
        )
        coord.start_all()
        coord.on_1m_bar(_bar(_at(0, 0), ENTRY_PX), now=_at(0, 0))
        assert sent[-1].qty == 2
        _fill(coord, ENTRY_PX, _at(0, 1), qty=2)
        assert coord.current_real_net_qty == -2
        before = len(sent)
        coord.on_1m_bar(_bar(_at(1, 1), HANDOFF_BAR), now=_at(1, 1))
        assert len(sent) == before
        assert coord._pending_order is None
        assert coord.current_real_net_qty == -2
        assert coord.sleeves["a"].broker.trades[-1].real_exit_price == 0
        assert coord.sleeves["a"].broker.trades[-1].exit_handoff == ""
        assert coord.sleeves["c"].broker.position_size == 1
        assert coord.sleeves["d"].broker.position_size == 1
        assert coord.sleeves["c"].broker.real_entry_price == 0
        assert coord.sleeves["c"].broker.entry_handoff == ""
        assert coord.sleeves["d"].broker.real_entry_price == 0
        assert coord.sleeves["d"].broker.entry_handoff == ""


class _StopOutCloser(BacktestStrategy):
    """Short, then market-close once the bar trades at or above 38400."""

    display_name = "StopOutCloser"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.entered = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("C", OrderSide.SHORT, qty=1)
            self.entered = True
        elif broker.position_size > 0 and bar.high >= 38400:
            broker.close("C", tag="SL")


class _StopFromOwnEntry(BacktestStrategy):
    """Short on the handoff bar and park a stop from its own entry."""

    display_name = "StopFromOwnEntry"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.dt >= _at(1, 1):
            broker.entry("O", OrderSide.SHORT, qty=1)
            return
        if broker.position_size > 0:
            ep = broker.effective_entry_price()
            broker.exit("O", "O", stop=ep + STOP_POINTS)


class TestStopStaysOnOwnEntry:
    def test_rally_handoff_does_not_stop_the_opener_on_the_next_bar(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(
            tmp_path, {"closer": _StopOutCloser(), "opener": _StopFromOwnEntry()},
            real=("closer", "opener"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(0, 0), 38000), now=_at(0, 0))
        _fill(coord, 38000, _at(0, 1))
        coord.on_1m_bar(_bar(_at(0, 30), 38100), now=_at(0, 30))
        assert len(sent) == 1

        coord.on_1m_bar(
            _bar(_at(1, 1), 38400, high=38410, low=38390), now=_at(1, 1))
        assert len(sent) == 1
        assert coord._pending_order is None
        opener = coord.sleeves["opener"].broker
        assert opener.position_size == 1
        assert opener.real_entry_price == 0
        assert opener.entry_handoff_price == 38000
        own = opener.entry_price
        assert opener.effective_entry_price() == own
        # A stop anchored at the closer's 38000 would sit at 38453.
        assert own + STOP_POINTS > 38460

        coord.on_1m_bar(
            _bar(_at(1, 2), 38450, high=38460, low=38440), now=_at(1, 2))
        assert len(sent) == 1
        assert coord._pending_order is None
        assert coord.sleeves["opener"].broker.position_size == 1
        log = (tmp_path / "portfolio" / "net_orders.jsonl").read_text(encoding="utf-8")
        assert log.count("\n") == 1
        assert '"buy_sell": "SELL"' in log
        assert '"buy_sell": "BUY"' not in log


class TestClassifyMatchesMasterWithoutMarker:
    def test_standalone_empty_seq_keeps_the_recorded_real_price(self):
        trade = {
            "side": "SHORT", "qty": 1, "entry_price": 38655, "exit_price": 38479,
            "pnl": 1760, "entry_dt": "2026-12-31 00:01:00",
            "exit_dt": "2026-12-31 04:58:00",
            "real_entry_price": 38655, "real_exit_price": 38479,
            "real_entry_dt": "2026-12-31 00:01:02",
            "real_exit_dt": "2026-12-31 04:58:02",
            "source": "real", "entry_order_seq": "", "exit_order_seq": "",
            "seq_tracked": True, "real_lots": 1,
        }
        got = classify(trade, 10)
        assert got["status"] == "real"
        assert got["real_pnl"] == (38479 - 38655) * -1 * 10


OLD_WALL_ENTRY_DT = "2026-12-31 10:01:01"


class _CloseLater(_HoldShort):
    display_name = "CloseLater"

    def __init__(self, *, exit_at: datetime | None = None) -> None:
        super().__init__()
        self.exit_at = exit_at or _at(1, 1)

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("Hold", OrderSide.SHORT, qty=self.qty)
            self.entered = True
        elif broker.position_size > 0 and bar.dt >= self.exit_at:
            broker.close("Hold", tag="X")


class TestPersistedStampSurvivesRestart:
    def test_old_wall_clock_entry_dt_is_kept_and_the_exit_fill_matches(
            self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"hold": _HoldShort()},
                       real=("hold",), executor=_recorder(sent))
        entry_seq = _open_v3(coord, sent)
        path = coord.sleeves["hold"]._session_path
        saved = load_session(path)
        saved["broker"]["_entry_dt"] = OLD_WALL_ENTRY_DT
        save_session(path, saved)
        assert load_session(path)["broker"]["_entry_dt"] == OLD_WALL_ENTRY_DT

        sent2: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent2.append(intent)
            return f"23156274{len(sent) + len(sent2):05d}"

        coord2 = _coord(tmp_path, {"hold": _CloseLater()},
                        real=("hold",), executor=_exec)
        assert coord2.start_all(
            broker_net_qty=-1, oi_known=True, now=_at(0, 2)) == "resumed"
        assert coord2.guard.halted is False
        restored = coord2.sleeves["hold"].broker
        assert restored._entry_dt == OLD_WALL_ENTRY_DT
        assert restored.position_size == 1
        assert restored.entry_order_seq == entry_seq

        coord2.on_1m_bar(_bar(_at(1, 1), EXIT_PX), now=_at(1, 1))
        assert sent2 and sent2[-1].buy_sell == "BUY"
        exit_seq = _fill(coord2, EXIT_PX, _at(1, 2))
        assert coord2.guard.halted is False
        trade = _trades(coord2.sleeves["hold"])[-1]
        assert trade["entry_dt"] == OLD_WALL_ENTRY_DT
        assert trade["entry_order_seq"] == entry_seq
        assert trade["exit_order_seq"] == exit_seq
        assert trade["real_exit_price"] == EXIT_PX

        got = _book(tmp_path)
        assert len(got["sleeve_trips"]) == 1
        row = got["sleeve_trips"][0]
        assert row["unattributed"] is False and row["missing"] is False
        assert row["entry_price"] == ENTRY_PX
        assert row["exit_price"] == EXIT_PX
        log = (tmp_path / "portfolio" / "net_orders.jsonl").read_text(
            encoding="utf-8")
        assert log.count('"buy_sell": "SELL"') == 1
        assert log.count('"buy_sell": "BUY"') == 1
        assert entry_seq in log and exit_seq in log

    def test_restart_keeps_old_stamp_through_exit_and_handoff(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"v3": _V3Short(), "short": _ShortOnly()},
                       real=("v3", "short"), executor=_recorder(sent))
        entry_seq = _open_v3(coord, sent)
        path = coord.sleeves["v3"]._session_path
        saved = load_session(path)
        saved["broker"]["_entry_dt"] = OLD_WALL_ENTRY_DT
        save_session(path, saved)

        sent2: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent2.append(intent)
            return f"23156274{len(sent) + len(sent2):05d}"

        coord2 = _coord(tmp_path, {"v3": _V3Short(), "short": _ShortOnly()},
                        real=("v3", "short"), executor=_exec)
        assert coord2.start_all(
            broker_net_qty=-1, oi_known=True, now=_at(0, 2)) == "resumed"
        assert coord2.guard.halted is False
        assert coord2.sleeves["v3"].broker._entry_dt == OLD_WALL_ENTRY_DT

        before = len(sent2)
        coord2.on_1m_bar(_bar(_at(1, 1), HANDOFF_BAR), now=_at(1, 1))
        assert len(sent2) == before
        assert coord2._pending_order is None
        v3_trade = _trades(coord2.sleeves["v3"])[-1]
        assert v3_trade["entry_dt"] == OLD_WALL_ENTRY_DT
        assert v3_trade["exit_handoff"] == HANDOFF
        assert v3_trade["entry_order_seq"] == entry_seq
        assert coord2.sleeves["short"].broker.entry_handoff == HANDOFF

        exit_seq = _flatten(coord2, sent2)
        got = _book(tmp_path)
        rows = {r["strategy"]: r for r in got["sleeve_trips"]}
        assert rows["2.11BbandSmaShortV3"]["unattributed"] is False
        assert rows["BollingerBreakoutATRShortOnly"]["unattributed"] is False
        assert got["bridge"]["session"]["bridge_net"] == 0
        assert got["bridge"]["trading_day"]["bridge_net"] == 0
        assert coord2.guard.halted is False
        log = (tmp_path / "portfolio" / "net_orders.jsonl").read_text(
            encoding="utf-8")
        assert log.count('"buy_sell": "SELL"') == 1
        assert log.count('"buy_sell": "BUY"') == 1
        assert entry_seq in log and exit_seq in log


class TestGuiFeedKeepsWallClock:
    def test_standalone_feed_without_now_stamps_the_wall_clock(
            self, tmp_path, monkeypatch):
        wall = datetime(2026, 12, 31, 11, 15, 1, tzinfo=TZ_TPE)
        _freeze_wall(monkeypatch, wall)
        runner = LiveRunner(
            strategy=_HoldShort(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "gui"), bot_name="gui",
        )
        runner.state = LiveState.RUNNING
        runner.feed_1m_bar(_bar(_at(11, 14), ENTRY_PX))
        assert runner.broker.position_size == 1
        assert runner.broker._entry_dt == "2026-12-31 11:15:01"
        runner.broker.queue_market_close("X", "Hold")
        runner.feed_1m_bar(_bar(_at(11, 15), EXIT_PX))
        trade = runner.broker.trades[-1]
        assert trade.entry_dt == "2026-12-31 11:15:01"
        assert trade.exit_dt == "2026-12-31 11:15:01"

    def test_manual_stop_and_news_flatten_still_stamp_the_wall_clock(
            self, tmp_path, monkeypatch):
        wall = datetime(2026, 12, 31, 11, 15, 1, tzinfo=TZ_TPE)
        _freeze_wall(monkeypatch, wall)
        runner = LiveRunner(
            strategy=_HoldShort(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "stop"), bot_name="stop",
        )
        runner.state = LiveState.RUNNING
        runner.feed_1m_bar(_bar(_at(11, 14), ENTRY_PX))
        runner.force_close_position("stop", "live runner stopped")
        assert runner.broker.trades[-1].exit_dt == "2026-12-31 11:15:01"

        news = LiveRunner(
            strategy=_HoldShort(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "news"), bot_name="news",
        )
        news.state = LiveState.RUNNING
        news.feed_1m_bar(_bar(_at(11, 14), ENTRY_PX))
        news.force_close_position("news_risk_off", "news flatten")
        assert news.broker.trades[-1].exit_dt == "2026-12-31 11:15:01"


class _StopExit(_HoldShort):
    display_name = "StopExit"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("Hold", OrderSide.SHORT, qty=self.qty)
            self.entered = True
            return
        if broker.position_size > 0:
            broker.exit("Hold", "Hold", stop=bar.close + 5)


class _LimitExit(_HoldShort):
    display_name = "LimitExit"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("Hold", OrderSide.SHORT, qty=self.qty)
            self.entered = True
            return
        if broker.position_size > 0:
            broker.exit("Hold", "Hold", limit=bar.close - 5)


def _assert_parity(live, bt) -> None:
    from src.evolution.family_roster import daily_pnl_series
    assert live.entry_dt == bt.entry_dt
    assert live.exit_dt == bt.exit_dt
    assert daily_pnl_series([live]) == daily_pnl_series([bt])


class TestPortfolioStampMatchesBacktest:
    def test_on_close_entry_stamps_equal_the_backtest(self, tmp_path):
        bars = [
            _bar(_at(0, 0), ENTRY_PX),
            _bar(_at(1, 1), HANDOFF_BAR),
        ]
        bt = BacktestEngine(
            _CloseLater(), point_value=10, fill_mode="on_close").run(bars).trades[-1]
        live = _live_round_trip(tmp_path, _CloseLater(), bars)
        _assert_parity(live, bt)
        assert live.entry_dt == "2026-12-31 00:01:00"

    def test_next_open_entry_stamps_equal_the_backtest(self, tmp_path):
        # Contiguous 1-min bars: next_open fills on the following bar at
        # that bar's open, which is the same instant as the signal bar's
        # close. Live portfolio entries fill on_close at that close stamp.
        bars = [
            _bar(_at(0, 0), ENTRY_PX),
            _bar(_at(0, 1), ENTRY_PX),
            _bar(_at(1, 1), HANDOFF_BAR),
        ]
        bt = BacktestEngine(
            _CloseLater(), point_value=10, fill_mode="next_open").run(bars).trades[-1]
        live = _live_round_trip(tmp_path, _CloseLater(), bars)
        assert bt.entry_dt == "2026-12-31 00:01:00"
        _assert_parity(live, bt)

    def test_signal_exit_stamps_equal_the_backtest(self, tmp_path):
        bars = [
            _bar(_at(0, 0), ENTRY_PX),
            _bar(_at(1, 1), HANDOFF_BAR),
        ]
        bt = BacktestEngine(_CloseLater(), point_value=10).run(bars).trades[-1]
        live = _live_round_trip(tmp_path, _CloseLater(), bars)
        _assert_parity(live, bt)
        assert live.exit_dt == "2026-12-31 01:02:00"

    def test_stop_exit_stamps_equal_the_backtest(self, tmp_path):
        bars = [
            _bar(_at(0, 0), ENTRY_PX),
            _bar(_at(0, 1), ENTRY_PX),
            Bar("TMF00", _at(0, 2), ENTRY_PX, ENTRY_PX + 20, ENTRY_PX - 5,
                ENTRY_PX + 10, 50, 60),
        ]
        bt = BacktestEngine(_StopExit(), point_value=10).run(bars).trades[-1]
        live = _live_round_trip(tmp_path, _StopExit(), bars, fill_exit=False)
        _assert_parity(live, bt)
        assert live.exit_tag == bt.exit_tag

    def test_limit_exit_stamps_equal_the_backtest(self, tmp_path):
        bars = [
            _bar(_at(0, 0), ENTRY_PX),
            _bar(_at(0, 1), ENTRY_PX),
            Bar("TMF00", _at(0, 2), ENTRY_PX, ENTRY_PX + 5, ENTRY_PX - 20,
                ENTRY_PX - 10, 50, 60),
        ]
        bt = BacktestEngine(_LimitExit(), point_value=10).run(bars).trades[-1]
        live = _live_round_trip(tmp_path, _LimitExit(), bars, fill_exit=False)
        _assert_parity(live, bt)
        assert live.exit_tag == bt.exit_tag

    def test_night_2359_exit_stamps_and_daily_pnl_dates_match(self, tmp_path):
        bars = [
            _bar(datetime(2026, 12, 28, 23, 58), 39000),
            _bar(datetime(2026, 12, 28, 23, 59), 40000),
        ]
        strategy = _CloseLaterExitAt(datetime(2026, 12, 28, 23, 59))
        bt = BacktestEngine(strategy, point_value=10).run(bars).trades[-1]
        live = _live_round_trip(
            tmp_path, _CloseLaterExitAt(datetime(2026, 12, 28, 23, 59)), bars)
        _assert_parity(live, bt)
        assert live.exit_dt == "2026-12-29 00:00:00"
        assert list(daily_pnl_series_dates(live)) == ["2026-12-29"]

    def test_session_end_flatten_stamp_equals_the_backtest_force_close(
            self, tmp_path):
        bars = [
            _bar(_at(0, 0), ENTRY_PX),
            _bar(_at(4, 58), EXIT_PX),
        ]
        bt = BacktestEngine(_HoldShort(), point_value=10).run(bars).trades[-1]
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"hold": _HoldShort()},
                       real=("hold",), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(bars[0])
        _fill(coord, ENTRY_PX, _at(0, 1))
        coord.on_1m_bar(bars[1])
        live = coord.sleeves["hold"].broker.trades[-1]
        _assert_parity(live, bt)
        assert live.exit_dt == "2026-12-31 04:58"


def daily_pnl_series_dates(trade):
    from src.evolution.family_roster import daily_pnl_series
    return daily_pnl_series([trade]).keys()


def _live_round_trip(tmp_path, strategy, bars, *, fill_exit=True):
    sent: list[NetOrderIntent] = []
    coord = _coord(tmp_path, {"hold": strategy},
                   real=("hold",), executor=_recorder(sent))
    coord.start_all()
    coord.on_1m_bar(bars[0])
    _fill(coord, bars[0].close, _at(0, 1))
    for bar in bars[1:]:
        coord.on_1m_bar(bar)
        if fill_exit and coord._pending_order is not None:
            _fill(coord, bar.close, bar.dt)
    return coord.sleeves["hold"].broker.trades[-1]


class TestInvVolUsesBacktestExitDate:
    def test_2359_loss_keeps_master_weights_and_the_next_order(self, tmp_path):
        from src.evolution.family_roster import daily_pnl_series
        from src.portfolio.overlay import compute_causal_inv_vol_multipliers

        bars = [
            _bar(datetime(2026, 12, 28, 23, 58), 39000),
            _bar(datetime(2026, 12, 28, 23, 59), 40000),
        ]
        bt = BacktestEngine(_CloseLaterExitAt(datetime(2026, 12, 28, 23, 59)),
                            point_value=10).run(bars).trades[-1]
        assert bt.exit_dt == "2026-12-29 00:00:00"

        sent: list[NetOrderIntent] = []
        coord = _coord_inv(tmp_path, sent)
        coord.start_all()
        coord.on_1m_bar(bars[0])
        _fill(coord, 39000, datetime(2026, 12, 28, 23, 59))
        coord.on_1m_bar(bars[1])
        _fill(coord, 40000, datetime(2026, 12, 29, 0, 0))
        live = coord.sleeves["loss"].broker.trades[-1]
        assert live.exit_dt == bt.exit_dt
        assert live.exit_dt[:10] == "2026-12-29"

        prior = {
            "loss": {f"2026-12-{d:02d}": 100.0 for d in range(20, 28)},
            "gain": {f"2026-12-{d:02d}": -50.0 for d in range(20, 28)},
        }
        live_daily = {
            "loss": {**prior["loss"], **daily_pnl_series(
                coord.sleeves["loss"].broker.trades)},
            "gain": dict(prior["gain"]),
        }
        bt_daily = {
            "loss": {**prior["loss"], **daily_pnl_series([bt])},
            "gain": dict(prior["gain"]),
        }
        live_w = compute_causal_inv_vol_multipliers(
            live_daily, ["loss", "gain"], as_of_date="2026-12-29")
        bt_w = compute_causal_inv_vol_multipliers(
            bt_daily, ["loss", "gain"], as_of_date="2026-12-29")
        assert live_w == bt_w
        wrong = dict(live_daily["loss"])
        wrong.pop("2026-12-29", None)
        wrong["2026-12-28"] = wrong.get("2026-12-28", 0.0) + float(live.pnl)
        wrong_w = compute_causal_inv_vol_multipliers(
            {"loss": wrong, "gain": live_daily["gain"]},
            ["loss", "gain"], as_of_date="2026-12-29")
        assert wrong_w != live_w

        for sid, days in prior.items():
            broker = coord.sleeves[sid].broker
            for day, pnl in days.items():
                broker.trades.append(Trade(
                    tag="H", side=OrderSide.LONG, qty=1,
                    entry_price=39000, exit_price=39000, entry_bar_index=0,
                    exit_bar_index=0, pnl=int(pnl),
                    entry_dt=f"{day} 10:00:00", exit_dt=f"{day} 11:00:00",
                ))
        weights = coord.refresh_inv_vol_weights(
            now=datetime(2026, 12, 29, 15, 0, tzinfo=TZ_TPE))
        assert weights == live_w

        coord.sleeves["loss"].strategy = _LongAt1500()
        coord.sleeves["gain"].strategy = _ShortAt1500()
        before = len(sent)
        coord.on_1m_bar(_bar(datetime(2026, 12, 29, 15, 0), 39100))
        # Equal weights: long 1 and short 1 net to 0, same as the backtest date.
        assert len(sent) == before
        assert coord.current_real_net_qty == 0


class _LongAt1500(BacktestStrategy):
    display_name = "LongAt1500"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.dt >= datetime(2026, 12, 29, 15, 0):
            broker.entry("L", OrderSide.LONG, qty=1)


class _ShortAt1500(BacktestStrategy):
    display_name = "ShortAt1500"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.dt >= datetime(2026, 12, 29, 15, 0):
            broker.entry("S", OrderSide.SHORT, qty=1)


class _CloseLaterExitAt(_HoldShort):
    display_name = "CloseLaterExitAt"

    def __init__(self, exit_at: datetime) -> None:
        super().__init__()
        self.exit_at = exit_at

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("Hold", OrderSide.SHORT, qty=self.qty)
            self.entered = True
        elif broker.position_size > 0 and bar.dt >= self.exit_at:
            broker.close("Hold", tag="X")


def _coord_inv(tmp_path: Path, sent: list) -> PortfolioCoordinator:
    sleeves = {
        "loss": _runner(tmp_path, "loss", _CloseLaterExitAt(
            datetime(2026, 12, 28, 23, 59))),
        "gain": _runner(tmp_path, "gain", _HoldShort(enter=False)),
    }
    specs = [
        SleeveSpec(sid, type(s.strategy).__name__, family="breakout_short",
                   execution_mode="real", max_lots=2)
        for sid, s in sleeves.items()
    ]
    return PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2,
            max_same_strategy_lots=2, enable_regime_overlay=False,
            enable_inv_vol_weights=True,
        ),
        specs=specs,
        sleeves=sleeves,
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=_recorder(sent),
    )
