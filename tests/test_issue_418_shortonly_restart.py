"""#418: a ShortOnly-style class with no STATE_FIELDS keeps stop_points.

BollingerBreakoutATRShortOnly latches ``stop_points`` on entry and
re-anchors the resting stop from ``effective_entry_price()``. Master
saves no strategy_state for a class that declares no STATE_FIELDS, so a
mid-position restart comes back with ``stop_points == 0`` and the next
bar re-anchors the stop onto the entry price.

The fixture is an inline source string loaded through
``load_strategy_from_source``. Live ``strategies/`` is never read.
"""

from __future__ import annotations

from datetime import datetime

from dynamic_exit_pullback_strategy_v2 import DynamicExitPullbackStrategyV2
from src.ai.code_sandbox import load_strategy_from_source
from src.backtest.broker import OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar

SIM_ENTRY = 22560
REAL_ENTRY = 22520
STOP_POINTS = 135
RR_RATIO = 2.0

SHORTONLY_SOURCE = '''
from src.backtest.strategy import BacktestStrategy
from src.backtest.broker import BrokerContext, OrderSide
from src.market_data.models import Bar
from src.market_data.data_store import DataStore


class BollingerBreakoutATRShortOnly(BacktestStrategy):
    """Short-only BB breakout. Latches stop_points on entry; no STATE_FIELDS."""

    kline_type = 0
    kline_minute = 15

    def __init__(
        self,
        bb_period=20,
        bb_std=2.0,
        atr_period=14,
        atr_multiplier=2.0,
        rr_ratio=2.0,
    ):
        self.bb_period = bb_period
        self.bb_std = bb_std
        self.atr_period = atr_period
        self.atr_multiplier = atr_multiplier
        self.rr_ratio = rr_ratio
        self.stop_points = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        if broker.position_size == 0:
            if bar.close < bar.open:
                self.stop_points = 135
                broker.entry("Short", OrderSide.SHORT, qty=1)
                broker.exit(
                    "Exit",
                    "Short",
                    stop=bar.close + self.stop_points,
                    limit=bar.close - int(self.stop_points * self.rr_ratio),
                )
            return
        ep = broker.effective_entry_price()
        if ep > 0 and self.stop_points:
            broker.exit(
                "Exit",
                "Short",
                stop=ep + self.stop_points,
                limit=ep - int(self.stop_points * self.rr_ratio),
            )
'''


def _cls():
    return load_strategy_from_source(SHORTONLY_SOURCE)


def _bar(dt, open_, high, low, close) -> Bar:
    return Bar(
        symbol="TMF00",
        dt=dt,
        open=open_,
        high=high,
        low=low,
        close=close,
        volume=1,
        interval=900,
    )


def _kline(dt_str, o, h, low, c, v=1) -> str:
    dt = datetime.strptime(dt_str, "%Y-%m-%d %H:%M")
    return f"{dt.strftime('%m/%d/%Y %H:%M')},{o},{h},{low},{c},{v}"


def _runner(strategy, tmp_path, name) -> LiveRunner:
    return LiveRunner(
        strategy=strategy,
        symbol="TMF00",
        point_value=10,
        bot_name=name,
        log_dir=str(tmp_path),
    )


def _entry_bar() -> Bar:
    return _bar(datetime(2026, 12, 1, 10, 0), 22580, 22590, 22540, SIM_ENTRY)


def _next_bar() -> Bar:
    return _bar(datetime(2026, 12, 1, 10, 15), 22550, 22570, 22530, 22540)


def _open_short(runner: LiveRunner) -> None:
    bar = _entry_bar()
    runner.data_store.add_bar(bar)
    runner.strategy.on_bar(bar, runner.data_store, runner.broker.context)
    runner.broker.on_bar_close(1, SIM_ENTRY, "2026-12-01 10:00")
    assert runner.broker.position_size == 1
    assert runner.broker.position_side == OrderSide.SHORT
    assert runner.strategy.stop_points == STOP_POINTS
    assert runner.broker._pending_exits
    assert runner.broker._pending_exits[0].stop is not None


def _pending(runner: LiveRunner) -> tuple:
    order = runner.broker._pending_exits[0]
    return (order.stop, order.limit, order.tag, order.from_entry)


def _reanchor(runner: LiveRunner) -> None:
    bar = _next_bar()
    runner.data_store.add_bar(bar)
    runner.strategy.on_bar(bar, runner.data_store, runner.broker.context)


def _shift_real_entry(runner: LiveRunner) -> None:
    ok = runner.broker.try_set_real_entry_price(
        REAL_ENTRY, runner.broker.entry_bar_index, "2026-12-01 10:00:01",
    )
    assert ok is True
    assert runner.broker.effective_entry_price() == REAL_ENTRY


def test_shortonly_saves_stop_points(tmp_path):
    src = _cls()()
    runner = _runner(src, tmp_path, "save-stop")
    _open_short(runner)
    session = runner._base_session_data()
    assert session["strategy_state"] == {"stop_points": STOP_POINTS}
    assert session["strategy_state_class"] == "BollingerBreakoutATRShortOnly"


def test_shortonly_restart_restores_stop_points(tmp_path):
    src = _cls()()
    runner = _runner(src, tmp_path, "restore-src")
    _open_short(runner)
    saved_exits = _pending(runner)
    session = runner._base_session_data()

    fresh = _cls()()
    restarted = _runner(fresh, tmp_path, "restore-dst")
    alerts: list[str] = []
    restarted.restore_session(session)
    restarted.on("on_alert", alerts.append)
    restarted.feed_warmup_bars([
        _kline("2026-12-01 09:00", SIM_ENTRY, SIM_ENTRY + 10, SIM_ENTRY - 10, SIM_ENTRY),
        _kline("2026-12-01 09:15", SIM_ENTRY, SIM_ENTRY + 10, SIM_ENTRY - 10, SIM_ENTRY),
    ])
    assert fresh.stop_points == STOP_POINTS
    assert restarted.broker._pending_exits
    assert _pending(restarted) == saved_exits
    assert restarted.restored_without_stop is False
    assert alerts == []


def test_shortonly_restart_reanchors_like_uninterrupted(tmp_path):
    live_src = _cls()()
    live = _runner(live_src, tmp_path, "live-reanchor")
    _open_short(live)
    _shift_real_entry(live)
    session = live._base_session_data()
    _reanchor(live)
    expected = _pending(live)
    assert expected[0] == REAL_ENTRY + STOP_POINTS
    assert expected[1] == REAL_ENTRY - int(STOP_POINTS * RR_RATIO)

    fresh = _cls()()
    restarted = _runner(fresh, tmp_path, "restart-reanchor")
    restarted.restore_session(session)
    assert fresh.stop_points == STOP_POINTS
    assert restarted.broker.effective_entry_price() == REAL_ENTRY
    _reanchor(restarted)
    assert _pending(restarted) == expected
    assert restarted.broker._pending_exits[0].stop == REAL_ENTRY + STOP_POINTS


def test_legacy_session_without_strategy_state_unchanged(tmp_path):
    src = _cls()()
    runner = _runner(src, tmp_path, "legacy-src")
    _open_short(runner)
    saved_exits = _pending(runner)
    session = runner._base_session_data()
    session.pop("strategy_state", None)
    session.pop("strategy_state_class", None)

    fresh = _cls()()
    restarted = _runner(fresh, tmp_path, "legacy-dst")
    restarted.restore_session(session)
    assert fresh.stop_points == 0
    assert restarted.broker._pending_exits
    assert _pending(restarted) == saved_exits


def test_declared_state_fields_unaffected():
    dep = DynamicExitPullbackStrategyV2(atr_stop_mult=2.5)
    dep.side = OrderSide.LONG
    dep.trailing_stop_price = 40820.5
    dep.stop_points = STOP_POINTS
    saved = dep.get_state()
    assert "stop_points" not in saved
    assert saved["trailing_stop_price"] == 40820.5
    restored = DynamicExitPullbackStrategyV2(atr_stop_mult=2.5)
    restored.restore_state({**saved, "stop_points": 99})
    assert getattr(restored, "stop_points", 0) != 99
    assert restored.side == OrderSide.LONG
    assert restored.trailing_stop_price == 40820.5

    class _Declared(BacktestStrategy):
        kline_type = 0
        kline_minute = 15
        STATE_FIELDS = ("side",)

        def __init__(self):
            self.side = None
            self.stop_points = 0

        def required_bars(self) -> int:
            return 1

        def on_bar(self, bar, data_store, broker) -> None:
            pass

    declared = _Declared()
    declared.side = OrderSide.SHORT
    declared.stop_points = STOP_POINTS
    snap = declared.get_state()
    assert snap == {"side": {"__enum__": "OrderSide", "value": "SHORT"}}
    assert "stop_points" not in snap
    other = _Declared()
    other.restore_state({**snap, "stop_points": 99})
    assert other.side == OrderSide.SHORT
    assert other.stop_points == 0


def test_flat_restart_ignores_saved_stop_points(tmp_path):
    src = _cls()()
    runner = _runner(src, tmp_path, "flat-src")
    session = runner._base_session_data()
    session["strategy_state"] = {"stop_points": STOP_POINTS}
    session["strategy_state_class"] = "BollingerBreakoutATRShortOnly"
    assert runner.broker.position_size == 0

    fresh = _cls()()
    restarted = _runner(fresh, tmp_path, "flat-dst")
    restarted.restore_session(session)
    assert fresh.stop_points == 0
    assert restarted.broker.position_size == 0


def test_class_mismatch_skips_implicit_state(tmp_path):
    src = _cls()()
    runner = _runner(src, tmp_path, "mismatch-src")
    _open_short(runner)
    session = runner._base_session_data()
    session["strategy_state_class"] = "SomeOtherStrategy"

    fresh = _cls()()
    restarted = _runner(fresh, tmp_path, "mismatch-dst")
    restarted.restore_session(session)
    assert fresh.stop_points == 0
    assert restarted.broker.position_size == 1
