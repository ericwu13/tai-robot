"""#549: a mid-position restart keeps a strategy's own moved stop.

Without STATE_FIELDS, master saved only ``stop_points``. A trailing stop
held in a runtime attribute (``self.trailing_stop_price``) came back at
its constructed value, so the position kept the last saved static stop.

The restart path is the live one: ``_auto_save_session`` →
``load_session`` → new instance → ``restore_session`` → warmup →
``reload_1m_bars`` → remaining bars. The clock freeze is the #482
replay harness helper.
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

from dynamic_exit_pullback_strategy_v2 import DynamicExitPullbackStrategyV2
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.live.session_store import load_session
from src.market_data.data_store import DataStore
from src.market_data.models import Bar
from tests.helpers.portfolio_replay import ReplayClock, install_clock


TRAIL_PTS = 40
DISPLAY_LIMIT_OFFSET = 800


class TrailStopStrategy(BacktestStrategy):
    """Minimal trailing-stop class. No STATE_FIELDS. Display-only limit."""

    kline_type = 0
    kline_minute = 1

    def __init__(self, trail_pts=TRAIL_PTS, display_limit_offset=DISPLAY_LIMIT_OFFSET):
        self.trail_pts = int(trail_pts)
        self.display_limit_offset = int(display_limit_offset)
        self.trailing_stop_price = 0
        self.side = None

    def required_bars(self) -> int:
        return 1

    def exit_levels(self) -> dict:
        if not self.trailing_stop_price:
            return {}
        return {
            "stop": self.trailing_stop_price,
            "limit": self.trailing_stop_price + self.display_limit_offset,
        }

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        if broker.position_size == 0:
            self.side = None
            self.trailing_stop_price = 0
            if bar.close > bar.open:
                self.side = OrderSide.LONG
                self.trailing_stop_price = bar.close - self.trail_pts
                broker.entry("Long", OrderSide.LONG, qty=1)
            return
        # A restart that lost ``side`` / ``trailing_stop_price`` must not
        # rebuild the trail from the current bar: that would hide the bug.
        if self.side != OrderSide.LONG or not self.trailing_stop_price:
            return
        if bar.low <= self.trailing_stop_price:
            broker.close("Long", tag="Trail")
            return
        raised = bar.close - self.trail_pts
        if raised > self.trailing_stop_price:
            self.trailing_stop_price = raised


class TrailStopWithHistory(TrailStopStrategy):
    """Same trail, plus a list that changes. Save must fall back."""

    def __init__(self, trail_pts=TRAIL_PTS, display_limit_offset=DISPLAY_LIMIT_OFFSET):
        super().__init__(trail_pts, display_limit_offset)
        self.history = []

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        self.history.append(bar.close)
        super().on_bar(bar, data_store, broker)


class InRepoTrailNoStateFields(DynamicExitPullbackStrategyV2):
    """In-repo trailing-stop class with STATE_FIELDS cleared."""

    STATE_FIELDS = ()
    kline_minute = 1

    def __init__(self, **kwargs):
        kwargs.setdefault("ema_period", 5)
        kwargs.setdefault("atr_period", 3)
        kwargs.setdefault("atr_stop_mult", 1.0)
        kwargs.setdefault("atr_buffer_mult", 2.0)
        super().__init__(**kwargs)


def _kline(dt: datetime, o: int, h: int, low: int, c: int, v: int = 100) -> str:
    return f"{dt.strftime('%m/%d/%Y %H:%M')},{o},{h},{low},{c},{v}"


def _bar(dt: datetime, o: int, h: int, low: int, c: int) -> Bar:
    return Bar(
        symbol="TX00", dt=dt, open=o, high=h, low=low, close=c,
        volume=100, interval=60,
    )


def _warmup_klines() -> list[str]:
    t0 = datetime(2026, 3, 2, 9, 0)
    return [
        _kline(t0, 22000, 22010, 21990, 22000),
        _kline(t0 + timedelta(minutes=1), 22000, 22010, 21990, 22000),
    ]


def _trail_bars() -> tuple[list[Bar], list[Bar], list[Bar]]:
    """Entry + first rise, later rise, then a fall through the moved stop.

    Restart sits after the first rise. The fall low stays above the
    save-time stop and through the stop that kept trailing.
    """
    t = datetime(2026, 3, 2, 9, 2)
    before = [
        _bar(t, 22090, 22110, 22080, 22100),                       # entry
        _bar(t + timedelta(minutes=1), 22120, 22160, 22115, 22150),  # trail up
    ]
    rise = [
        _bar(t + timedelta(minutes=2), 22170, 22210, 22165, 22200),
        _bar(t + timedelta(minutes=3), 22220, 22260, 22215, 22250),
    ]
    fall = [
        # save-time trail is 22150-40=22110; moved trail is 22250-40=22210
        _bar(t + timedelta(minutes=4), 22240, 22245, 22180, 22190),
    ]
    return before, rise, fall


def _inrepo_bars() -> tuple[list[Bar], list[Bar], list[Bar]]:
    """Uptrend entry, first trail, later rise, then a fall through the moved stop.

    Restart sits after the first trail. The fall stays above the save-time
    stop so a frozen trail would leave the position open.
    """
    t = datetime(2026, 3, 2, 9, 2)
    before: list[Bar] = []
    price = 22000
    for i in range(7):
        o = price
        c = price + 20
        before.append(_bar(t + timedelta(minutes=i), o, c + 5, o - 5, c))
        price = c
    rise_t = t + timedelta(minutes=7)
    rise = [
        _bar(rise_t, price, price + 25, price - 5, price + 20),
        _bar(rise_t + timedelta(minutes=1), price + 20, price + 45, price + 15, price + 40),
        _bar(rise_t + timedelta(minutes=2), price + 40, price + 65, price + 35, price + 60),
    ]
    last = rise[-1].close
    # After the rise the trail sits near last-close minus ATR. Drop through
    # that moved stop without reaching the save-time trail from ``before``.
    fall_t = rise_t + timedelta(minutes=3)
    fall = [
        _bar(fall_t, last - 5, last, last - 50, last - 40),
    ]
    return before, rise, fall


def _trade_view(trade) -> tuple:
    return (
        trade.side.value if trade.side is not None else "",
        trade.entry_price,
        trade.exit_price,
        trade.tag,
        trade.exit_tag,
        trade.entry_dt,
        trade.exit_dt,
    )


def _pending_view(runner: LiveRunner) -> list[tuple]:
    return [
        (o.tag, o.stop, o.limit, o.from_entry)
        for o in runner.broker._pending_exits
    ]


def _make_runner(strategy, tmp_path, name) -> LiveRunner:
    runner = LiveRunner(
        strategy, "TX00", point_value=200,
        log_dir=str(tmp_path), bot_name=name,
    )
    loaded = runner.feed_warmup_bars(_warmup_klines())
    assert loaded == 2
    return runner


def _feed(runner: LiveRunner, bars: list[Bar]) -> None:
    for bar in bars:
        completed = runner.feed_1m_bar(bar)
        assert completed is not None
        assert completed.dt == bar.dt


def _save_and_load(runner: LiveRunner) -> dict:
    runner._auto_save_session()
    session = load_session(runner.session_path)
    assert session is not None
    runner.csv_logger.close()
    return session


def _resume(strategy, tmp_path, name, session) -> LiveRunner:
    runner = LiveRunner(
        strategy, "TX00", point_value=200,
        log_dir=str(tmp_path), bot_name=name,
    )
    runner.restore_session(session)
    loaded = runner.feed_warmup_bars(_warmup_klines())
    assert loaded == 2
    runner.reload_1m_bars()
    return runner


def _run_uninterrupted(factory, tmp_path, name, before, rise, fall) -> LiveRunner:
    runner = _make_runner(factory(), tmp_path, name)
    _feed(runner, before + rise + fall)
    return runner


def _run_restarted(factory, tmp_path, name, before, rise, fall) -> LiveRunner:
    first = _make_runner(factory(), tmp_path, name)
    _feed(first, before)
    assert first.broker.position_size == 1
    saved_trail = getattr(first.strategy, "trailing_stop_price", None)
    session = _save_and_load(first)
    resumed = _resume(factory(), tmp_path, name, session)
    if saved_trail:
        assert resumed.strategy.trailing_stop_price == saved_trail
    _feed(resumed, rise + fall)
    return resumed


def test_baseline_is_captured_after_subclass_init():
    strat = TrailStopStrategy(trail_pts=40)
    assert strat.trail_pts == 40
    assert strat.trailing_stop_price == 0
    # Constructor values are the baseline, so a fresh instance saves nothing
    # beyond the implicit stop_points slot (absent here).
    assert strat.get_state() == {}
    strat.trailing_stop_price = 22110
    saved = strat.get_state()
    assert saved["trailing_stop_price"] == 22110
    assert "trail_pts" not in saved


def test_private_and_constructor_attrs_are_not_saved():
    class _Priv(BacktestStrategy):
        kline_type = 0
        kline_minute = 1

        def __init__(self, trail_pts=10):
            self.trail_pts = trail_pts
            self._secret = 1
            self.note = "a"

        def required_bars(self) -> int:
            return 1

        def on_bar(self, bar, data_store, broker) -> None:
            pass

    strat = _Priv()
    strat.trail_pts = 99
    strat._secret = 2
    strat.note = "b"
    saved = strat.get_state()
    assert saved == {"note": "b"}
    other = _Priv(trail_pts=3)
    other.restore_state({**saved, "trail_pts": 50, "_secret": 9})
    assert other.trail_pts == 3
    assert other._secret == 1
    assert other.note == "b"


def test_unsaveable_changed_attr_falls_back_to_master_fields():
    class _HasStop(BacktestStrategy):
        def __init__(self):
            self.stop_points = 0
            self.trail = 0
            self.history = []

        def required_bars(self) -> int:
            return 1

        def on_bar(self, bar, data_store, broker) -> None:
            pass

    strat = _HasStop()
    strat.stop_points = 40
    strat.trail = 12
    strat.history.append(1)
    assert strat.get_state() == {"stop_points": 40}

    nan_strat = _HasStop()
    nan_strat.trail = math.nan
    nan_strat.stop_points = 15
    assert nan_strat.get_state() == {"stop_points": 15}


def test_declared_state_fields_match_master_snapshot():
    dep = DynamicExitPullbackStrategyV2(atr_stop_mult=2.5)
    dep.side = OrderSide.LONG
    dep.trailing_stop_price = 40820.5
    dep.stop_points = 40
    saved = dep.get_state()
    assert saved == {
        "side": {"__enum__": "OrderSide", "value": "LONG"},
        "trailing_stop_price": 40820.5,
    }
    restored = DynamicExitPullbackStrategyV2(atr_stop_mult=2.5)
    restored.restore_state({**saved, "stop_points": 99, "mystery": 1})
    assert restored.side == OrderSide.LONG
    assert restored.trailing_stop_price == 40820.5
    assert getattr(restored, "stop_points", 0) != 99


def test_fresh_run_does_not_turn_display_limit_into_an_order(tmp_path, monkeypatch):
    install_clock(monkeypatch, ReplayClock(now=datetime(2026, 3, 2, 9, 10)))
    before, rise, fall = _trail_bars()
    runner = _make_runner(TrailStopStrategy(), tmp_path, "fresh")
    _feed(runner, before + rise)
    assert runner.broker.position_size == 1
    # Display limit lives only in exit_levels(); a fresh run never installs it.
    for order in runner.broker._pending_exits:
        assert order.limit is None
    info = runner.get_exit_info()
    assert info["limit"] == runner.strategy.trailing_stop_price + DISPLAY_LIMIT_OFFSET
    _feed(runner, fall)
    assert runner.broker.position_size == 0
    assert runner.broker.trades[-1].exit_tag == "Trail"


def test_display_limit_does_not_become_an_order_after_restore(tmp_path, monkeypatch):
    install_clock(monkeypatch, ReplayClock(now=datetime(2026, 3, 2, 9, 10)))
    before, rise, _fall = _trail_bars()
    first = _make_runner(TrailStopStrategy(), tmp_path, "limit")
    _feed(first, before)
    session = _save_and_load(first)
    resumed = _resume(TrailStopStrategy(), tmp_path, "limit", session)
    assert resumed.strategy.trailing_stop_price == first.strategy.trailing_stop_price
    pending = resumed.broker._pending_exits
    assert pending
    assert pending[0].stop is not None
    assert pending[0].limit is None
    # A high through the display limit must not take profit.
    spike_dt = rise[-1].dt + timedelta(minutes=1)
    display = resumed.strategy.trailing_stop_price + DISPLAY_LIMIT_OFFSET
    _feed(resumed, [_bar(spike_dt, 22200, display + 50, 22190, 22210)])
    assert resumed.broker.position_size == 1


def _assert_restart_matches_uninterrupted(factory, tmp_path, monkeypatch, bars, name):
    install_clock(monkeypatch, ReplayClock(now=datetime(2026, 3, 2, 10, 0)))
    before, rise, fall = bars
    live = _run_uninterrupted(factory, tmp_path / "live", f"{name}-live", before, rise, fall)
    restarted = _run_restarted(
        factory, tmp_path / "restart", f"{name}-restart", before, rise, fall)
    assert live.broker.trades, "uninterrupted run must close the trailed position"
    assert [_trade_view(t) for t in restarted.broker.trades] == [
        _trade_view(t) for t in live.broker.trades
    ]
    assert restarted.broker.position_size == live.broker.position_size


def test_synthetic_trail_restart_matches_uninterrupted(tmp_path, monkeypatch):
    _assert_restart_matches_uninterrupted(
        TrailStopStrategy, tmp_path, monkeypatch, _trail_bars(), "synth")


def test_inrepo_trail_restart_matches_uninterrupted(tmp_path, monkeypatch):
    _assert_restart_matches_uninterrupted(
        InRepoTrailNoStateFields, tmp_path, monkeypatch, _inrepo_bars(), "inrepo")


def test_declared_state_fields_restart_trades_match_uninterrupted(tmp_path, monkeypatch):
    class _DeclaredTrail(TrailStopStrategy):
        STATE_FIELDS = ("side", "trailing_stop_price")

    _assert_restart_matches_uninterrupted(
        _DeclaredTrail, tmp_path, monkeypatch, _trail_bars(), "declared")


def test_unsaveable_history_restart_keeps_master_saved_state(tmp_path, monkeypatch):
    install_clock(monkeypatch, ReplayClock(now=datetime(2026, 3, 2, 9, 10)))
    before, _rise, _fall = _trail_bars()
    runner = _make_runner(TrailStopWithHistory(), tmp_path, "hist")
    _feed(runner, before)
    session = _save_and_load(runner)
    # List mutation forces the master fallback: no trailing_stop_price.
    assert "strategy_state" not in session or session.get("strategy_state") in (
        None, {},
    )
    assert "trailing_stop_price" not in (session.get("strategy_state") or {})
