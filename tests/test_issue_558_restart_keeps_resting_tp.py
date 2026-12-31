"""#558: a restart must keep a queued take-profit, stop_points, and safe indexes.

The live resume path is restore_session, then feed_warmup_bars, then ticks
and bars. These checks follow that path. A display-only exit_levels() limit
still must not become a resting order.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta

import numpy as np
import pytest

from src.backtest.broker import OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner, LiveState
from src.live.regime_switching_runner import RegimeSwitchingRunner
from src.market_data.models import Bar
from tests.test_regime_switching_runner import _make_cfg

T0 = datetime(2026, 12, 1, 9, 0)


class _StopAndQueuedTP(BacktestStrategy):
    """Reports its stop. Queues a limit-only take-profit once, at entry."""

    kline_type = 0
    kline_minute = 1

    def __init__(self):
        self.side = None
        self.trail = 0
        self.tp = 0

    def required_bars(self) -> int:
        return 1

    def exit_levels(self) -> dict:
        return {"stop": self.trail} if self.trail else {}

    def on_bar(self, bar, data_store, broker) -> None:
        if broker.position_size == 0 and self.side is None:
            self.side = OrderSide.LONG
            self.trail = 950
            self.tp = 1080
            broker.entry("Long", OrderSide.LONG)
            broker.exit("TP", "Long", limit=1080)


class _DisplayLimitOnly(_StopAndQueuedTP):
    """Reports a display limit and queues no resting take-profit."""

    def exit_levels(self) -> dict:
        if not self.trail:
            return {}
        return {"stop": self.trail, "limit": 1060}

    def on_bar(self, bar, data_store, broker) -> None:
        if broker.position_size == 0 and self.side is None:
            self.side = OrderSide.LONG
            self.trail = 950
            broker.entry("Long", OrderSide.LONG)


class _NumpyStop(BacktestStrategy):
    """Keeps stop_points and an ndarray the session file cannot store."""

    kline_type = 0
    kline_minute = 1

    def __init__(self):
        self.stop_points = None
        self.closes = np.array([1.0, 2.0])

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker) -> None:
        if broker.position_size == 0:
            self.stop_points = 40
            broker.entry("Long", OrderSide.LONG)
        self.closes = np.append(self.closes, float(bar.close))


class _EntryIndexStop(BacktestStrategy):
    """Exits from an absolute data_store index saved at entry."""

    kline_type = 0
    kline_minute = 1

    def __init__(self):
        self.side = None
        self.entry_i = None
        self.trail = 0

    def required_bars(self) -> int:
        return 1

    def exit_levels(self) -> dict:
        return {"stop": self.trail} if self.trail else {}

    def on_bar(self, bar, data_store, broker) -> None:
        bars = data_store.get_bars()
        if broker.position_size == 0 and self.side is None:
            if bar.close == 1100:
                self.side = OrderSide.LONG
                self.trail = 950
                self.entry_i = len(bars) - 1
                broker.entry("Long", OrderSide.LONG)
            return
        if self.entry_i is None or not (0 <= self.entry_i < len(bars)):
            return
        if bar.close < bars[self.entry_i].low:
            broker.close("Long", tag="EntryLow")


def _bar(i, close, high=None, low=None) -> Bar:
    high = close if high is None else high
    low = close if low is None else low
    return Bar(
        symbol="TMF00", dt=T0 + timedelta(minutes=i),
        open=close, high=high, low=low, close=close, volume=1, interval=60,
    )


def _kline(i, close) -> str:
    dt = (T0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M")
    return f"{dt},{close},{close},{close},{close},1"


def _exits(runner):
    return [(o.tag, o.stop, o.limit) for o in runner.broker._pending_exits]


def _runner(strategy, folder, *, mode="auto", name="b558"):
    runner = LiveRunner(
        strategy, "TMF00", point_value=10, log_dir=str(folder), bot_name=name)
    runner.trading_mode = mode
    runner.state = LiveState.RUNNING
    return runner


def _open_tp(folder, *, mode="auto"):
    runner = _runner(_StopAndQueuedTP(), folder, mode=mode)
    runner.feed_1m_bar(_bar(0, 1000))
    assert runner.broker.position_size == 1
    assert _exits(runner) == [("TP", None, 1080)]
    return runner


def _save(runner) -> dict:
    return json.loads(json.dumps(runner._base_session_data()))


def _resume(saved, folder, *, mode="auto", strategy=None):
    runner = _runner(strategy or _StopAndQueuedTP(), folder, mode=mode, name="b558r")
    runner.restore_session(saved)
    runner.feed_warmup_bars([_kline(0, 1000)])
    runner.state = LiveState.RUNNING
    return runner


def test_warmup_keeps_queued_tp_and_tick_fills_it(tmp_path):
    opened = _open_tp(tmp_path / "a")
    saved = _save(opened)
    resumed = _resume(saved, tmp_path / "b")
    assert (950, 1080) in [(stop, limit) for _tag, stop, limit in _exits(resumed)]
    hit = resumed.check_tick_exit(1080, tick_dt="2026-12-01 09:01:00")
    assert hit is not None
    assert hit["price"] == 1080
    assert resumed.broker.trades[-1].exit_tag == "TP"
    assert resumed.broker.position_size == 0


def test_two_restarts_still_fill_the_queued_tp(tmp_path):
    opened = _open_tp(tmp_path / "a")
    first = _resume(_save(opened), tmp_path / "b")
    assert (950, 1080) in [(stop, limit) for _tag, stop, limit in _exits(first)]
    second_saved = _save(first)
    assert second_saved["broker"]["pending_exits"][0]["limit"] == 1080
    second = _resume(second_saved, tmp_path / "c")
    assert (950, 1080) in [(stop, limit) for _tag, stop, limit in _exits(second)]
    hit = second.check_tick_exit(1080, tick_dt="2026-12-01 09:01:00")
    assert hit is not None and hit["price"] == 1080
    assert second.broker.trades[-1].exit_tag == "TP"


def test_paper_warmup_keeps_queued_tp(tmp_path):
    opened = _open_tp(tmp_path / "a", mode="paper")
    resumed = _resume(_save(opened), tmp_path / "b", mode="paper")
    assert (950, 1080) in [(stop, limit) for _tag, stop, limit in _exits(resumed)]
    hit = resumed.check_tick_exit(1080, tick_dt="2026-12-01 09:01:00")
    assert hit is not None and hit["price"] == 1080
    assert resumed.broker.trades[-1].exit_tag == "TP"


def test_regime_second_reconcile_keeps_queued_tp(tmp_path):
    opened = _open_tp(tmp_path / "a")
    saved = _save(opened)
    saved["active_leg"] = "long"
    saved["regime_mode"] = True
    resumed = RegimeSwitchingRunner(
        _StopAndQueuedTP(), "TMF00", log_dir=str(tmp_path / "b"), bot_name="r558",
        regime_cfg=_make_cfg(), long_strategy_name="L", short_strategy_name="S",
        strategies_registry={"L": _StopAndQueuedTP, "S": _DisplayLimitOnly},
        bars_provider=lambda: [])
    resumed.trading_mode = "auto"
    resumed.restore_session(saved)
    resumed.feed_warmup_bars([_kline(0, 1000)])
    resumed.state = LiveState.RUNNING
    assert (950, 1080) in [(stop, limit) for _tag, stop, limit in _exits(resumed)]
    hit = resumed.check_tick_exit(1080, tick_dt="2026-12-01 09:01:00")
    assert hit is not None and hit["price"] == 1080
    assert resumed.broker.trades[-1].exit_tag == "TP"


def test_limit_fill_emits_trade_close_for_the_real_rod(tmp_path):
    """A bar that tags 1080 must emit TRADE_CLOSE the real sender reads.

    ``_send_real_order`` sends the ROD only when exit_type is limit and
    exit_limit is set (run_backtest.py). The tick logger does not attach
    those fields; the bar path does.
    """
    opened = _open_tp(tmp_path / "a")
    resumed = _resume(_save(opened), tmp_path / "b")
    decisions = []
    resumed.on("on_decision", decisions.append)
    resumed.feed_1m_bar(_bar(1, 1080, high=1080, low=1070))
    closes = [d for d in decisions if d.get("action") == "TRADE_CLOSE"]
    assert len(closes) == 1
    assert closes[0]["exit_type"] == "limit"
    assert closes[0]["exit_limit"] == 1080
    assert closes[0]["tag"] == "TP"
    assert resumed.broker.position_size == 0


def test_display_only_limit_does_not_become_an_exit_after_warmup(tmp_path):
    opened = _runner(_DisplayLimitOnly(), tmp_path / "a")
    opened.feed_1m_bar(_bar(0, 1000))
    saved = _save(opened)
    assert saved["exit_levels"]["limit"] == 1060
    assert saved["broker"].get("pending_exits") in (None, [])
    resumed = _resume(saved, tmp_path / "b", strategy=_DisplayLimitOnly())
    assert [(stop, limit) for _tag, stop, limit in _exits(resumed)] == [(950, None)]
    hit = resumed.check_tick_exit(1060, tick_dt="2026-12-01 09:01:00")
    assert hit is None
    assert resumed.broker.position_size == 1


def test_numpy_attribute_still_saves_and_restores_stop_points(tmp_path):
    opened = _runner(_NumpyStop(), tmp_path / "a")
    opened.feed_1m_bar(_bar(0, 1000))
    assert opened.strategy.stop_points == 40
    state = opened.strategy.get_state()
    assert state == {"stop_points": 40}
    saved = _save(opened)
    assert saved["strategy_state"] == {"stop_points": 40}
    resumed = _runner(_NumpyStop(), tmp_path / "b", name="np558")
    resumed.restore_session(saved)
    assert resumed.strategy.stop_points == 40


def test_stale_bar_index_is_not_restored_onto_a_shorter_warmup(tmp_path):
    history = [_bar(i, 1000, high=1005, low=995) for i in range(6)]
    history.append(_bar(6, 1100, high=1110, low=1090))
    history.append(_bar(7, 1100, high=1105, low=1095))
    opened = _runner(_EntryIndexStop(), tmp_path / "a")
    for bar in history:
        opened.feed_1m_bar(bar)
    assert opened.strategy.entry_i == 6
    saved = _save(opened)
    assert "entry_i" not in saved.get("strategy_state", {})
    assert saved["strategy_state"]["trail"] == 950

    resumed = _runner(_EntryIndexStop(), tmp_path / "b", name="idx558")
    resumed.restore_session(saved)
    short = history[-3:]
    resumed.feed_warmup_bars([
        f"{b.dt.strftime('%Y-%m-%d %H:%M')},{b.open},{b.high},{b.low},{b.close},1"
        for b in short
    ])
    resumed.state = LiveState.RUNNING
    assert resumed.strategy.entry_i is None
    assert resumed.strategy.trail == 950
    # Pre-#553 left entry_i unset, so this live bar does not raise and
    # does not take the index-based exit.
    resumed.feed_1m_bar(_bar(8, 1080, high=1096, low=1075))
    assert resumed.broker.position_size == 1
    assert resumed.broker.trades == []
