"""Issue #515: live force-close does not reset strategy per-trade state.

``LiveRunner.force_close_position`` closes the broker and leaves the
strategy instance alone. A strategy that clears trailing stops, bars-held
counters, and side flags only in its own exit branch then carries that
memory into the next trade. Generated strategies are told to reset that
state whenever ``broker.position_size == 0``.
"""

from datetime import datetime, timedelta

from src.ai.prompts import _CODE_CONTEXT_BODY
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.market_data.data_store import DataStore
from src.market_data.models import Bar


# ── Stateful strategies ──

class TrailingHoldStrategy(BacktestStrategy):
    """Long-only trail + time stop. Resets per-trade state when flat."""

    kline_type = 0
    kline_minute = 1
    reset_when_flat = True

    def __init__(self, **kwargs):
        self.trail_pts = int(kwargs.get("trail_pts", 40))
        self.max_hold = int(kwargs.get("max_hold", 5))
        self.trailing_stop = 0
        self.bars_held = 0
        self.side = None
        self.snapshots: list[tuple] = []

    def required_bars(self) -> int:
        return 1

    def _reset_trade_state(self) -> None:
        self.trailing_stop = 0
        self.bars_held = 0
        self.side = None

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        # External flatten (session-end, news FLATTEN, emergency stop) never
        # enters the exit branch below, so a strategy that keeps per-trade
        # memory must drop it as soon as the broker is flat.
        if self.reset_when_flat and broker.position_size == 0:
            self._reset_trade_state()

        if broker.position_size > 0:
            if self.trailing_stop == 0:
                entry = broker.effective_entry_price() or broker.entry_price
                self.trailing_stop = entry - self.trail_pts
            if self.side is None:
                self.side = broker.position_side
            self.bars_held += 1
            self.trailing_stop = max(self.trailing_stop, bar.close - self.trail_pts)
            if bar.low <= self.trailing_stop or self.bars_held >= self.max_hold:
                broker.close("Long", tag="TrailOrTime")
                if not self.reset_when_flat:
                    self._reset_trade_state()
        elif broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG)
            self.side = OrderSide.LONG

        self.snapshots.append((
            bar.dt,
            broker.position_size,
            self.bars_held,
            self.trailing_stop,
            None if self.side is None else self.side.value,
        ))


class StaleStateStrategy(TrailingHoldStrategy):
    """Same logic, but per-trade state is cleared only on the strategy's exit."""

    reset_when_flat = False


# ── Helpers ──

def _kline(dt: datetime, o: int, h: int, l: int, c: int, v: int = 100) -> str:
    return f"{dt.strftime('%m/%d/%Y %H:%M')},{o},{h},{l},{c},{v}"


def _bar(dt: datetime, o: int, h: int, l: int, c: int) -> Bar:
    return Bar(symbol="TX00", dt=dt, open=o, high=h, low=l, close=c,
               volume=100, interval=60)


def _warmup_klines() -> list[str]:
    t0 = datetime(2026, 3, 2, 9, 0)
    return [
        _kline(t0, 22000, 22010, 21990, 22000),
        _kline(t0 + timedelta(minutes=1), 22000, 22010, 21990, 22000),
    ]


def _first_trade_bars() -> list[Bar]:
    """Rising path: trail ratchets, time stop is not reached."""
    t = datetime(2026, 3, 2, 9, 2)
    return [
        _bar(t, 22100, 22110, 22090, 22100),
        _bar(t + timedelta(minutes=1), 22140, 22160, 22130, 22150),
        _bar(t + timedelta(minutes=2), 22190, 22210, 22180, 22200),
        _bar(t + timedelta(minutes=3), 22240, 22260, 22230, 22250),
    ]


def _second_trade_bars() -> list[Bar]:
    """Lower path a fresh trail can survive until the 5-bar time stop.

    The first-trade trail sits at 22210, above every low here, so a stale
    stop exits the second trade on its first in-position bar.
    """
    t = datetime(2026, 3, 2, 9, 6)
    return [
        _bar(t, 22000, 22010, 21990, 22000),
        _bar(t + timedelta(minutes=1), 22005, 22020, 21995, 22010),
        _bar(t + timedelta(minutes=2), 22010, 22030, 22000, 22020),
        _bar(t + timedelta(minutes=3), 22015, 22035, 22005, 22025),
        _bar(t + timedelta(minutes=4), 22020, 22040, 22010, 22030),
        _bar(t + timedelta(minutes=5), 22025, 22045, 22015, 22035),
    ]


def _make_runner(strategy: BacktestStrategy, log_dir) -> LiveRunner:
    runner = LiveRunner(strategy, "TX00", point_value=200, log_dir=str(log_dir))
    loaded = runner.feed_warmup_bars(_warmup_klines())
    assert loaded == 2
    return runner


def _feed(runner: LiveRunner, bars: list[Bar]) -> None:
    for bar in bars:
        completed = runner.feed_1m_bar(bar)
        assert completed is not None
        assert completed.dt == bar.dt


def _trade_view(trade) -> tuple:
    return (
        trade.entry_price,
        trade.exit_price,
        trade.exit_tag,
        trade.exit_bar_index - trade.entry_bar_index,
        trade.side.value,
    )


def _second_trade_snapshots(strategy: TrailingHoldStrategy) -> list[tuple]:
    start = datetime(2026, 3, 2, 9, 6)
    return [row[1:] for row in strategy.snapshots if row[0] >= start]


# ── Tests ──

def test_code_context_requires_flat_reset_after_external_close():
    """#515: generated strategies must be told to reset when the broker is flat."""
    body = _CODE_CONTEXT_BODY
    assert "broker.position_size == 0" in body
    pos_line_idx = body.index("`broker.position_size`")
    section = body[pos_line_idx:body.index("`broker.trades`")]
    assert "broker.position_size == 0" in section
    assert "trailing stops" in section
    assert "bars-held counters" in section
    assert "direction/side flags" in section
    assert "daily loss counters" in section
    assert "constructor knobs" in section
    assert "force-close" in section
    assert "session-end auto-close" in section
    assert "news FLATTEN" in section
    assert "emergency stop" in section
    assert "before checking entry conditions" in section


def test_force_close_does_not_reset_strategy_state(tmp_path):
    """LiveRunner.force_close_position closes the broker and leaves the strategy."""
    strategy = TrailingHoldStrategy()
    runner = _make_runner(strategy, tmp_path / "untouched")
    _feed(runner, _first_trade_bars())

    assert runner.broker.position_size == 1
    assert strategy.bars_held == 3
    assert strategy.trailing_stop == 22210
    assert strategy.side == OrderSide.LONG

    exit_price = runner.force_close_position("session_end", "test")

    assert exit_price > 0
    assert runner.broker.position_size == 0
    assert runner.broker.trades[-1].exit_tag == "force_close"
    # The runner never calls back into the strategy.
    assert strategy.bars_held == 3
    assert strategy.trailing_stop == 22210
    assert strategy.side == OrderSide.LONG


def test_reset_when_flat_second_trade_matches_fresh_runner(tmp_path):
    """With the flat reset, the trade after force_close matches a fresh instance."""
    resetting = TrailingHoldStrategy()
    runner = _make_runner(resetting, tmp_path / "reset")
    _feed(runner, _first_trade_bars())
    runner.force_close_position("session_end", "test")
    assert runner.broker.position_size == 0

    second = _second_trade_bars()
    _feed(runner, second)

    # First bar of the second trade is the entry bar: reset ran, bars-held is 0.
    entry_snap = next(row for row in resetting.snapshots if row[0] == second[0].dt)
    assert entry_snap[1] == 0  # still flat during on_bar; fill is after
    assert entry_snap[2] == 0
    assert entry_snap[3] == 0
    first_hold = next(row for row in resetting.snapshots if row[0] == second[1].dt)
    assert first_hold[2] == 1  # bars-held starts at 0, then increments to 1

    fresh = TrailingHoldStrategy()
    fresh_runner = _make_runner(fresh, tmp_path / "fresh")
    _feed(fresh_runner, second)

    assert len(runner.broker.trades) == 2
    assert len(fresh_runner.broker.trades) == 1
    assert _trade_view(runner.broker.trades[1]) == _trade_view(fresh_runner.broker.trades[0])
    assert _second_trade_snapshots(resetting) == [
        row[1:] for row in fresh.snapshots
    ]
    # Fresh trail, not the first trade's 22210 stop: the second trade lasts
    # until the time stop instead of exiting on the first hold bar.
    assert runner.broker.trades[1].exit_tag == "TrailOrTime"
    assert runner.broker.trades[1].exit_bar_index - runner.broker.trades[1].entry_bar_index == 5
    assert resetting.trailing_stop == fresh.trailing_stop
    assert resetting.bars_held == fresh.bars_held == 5


def test_stale_state_exits_second_trade_prematurely(tmp_path):
    """Without the flat reset, #515: stale trail/bars-held cut the next trade short."""
    stale = StaleStateStrategy()
    runner = _make_runner(stale, tmp_path / "stale")
    first = _first_trade_bars()
    second = _second_trade_bars()
    _feed(runner, first)
    runner.force_close_position("session_end", "test")

    assert runner.broker.position_size == 0
    assert stale.bars_held == 3
    assert stale.trailing_stop == 22210
    assert stale.side == OrderSide.LONG

    _feed(runner, second)

    entry_snap = next(row for row in stale.snapshots if row[0] == second[0].dt)
    # Entry bar still sees the closed trade's memory.
    assert entry_snap[2] == 3
    assert entry_snap[3] == 22210
    assert entry_snap[4] == "LONG"

    assert len(runner.broker.trades) >= 2
    premature = runner.broker.trades[1]
    assert premature.exit_tag == "TrailOrTime"
    assert premature.exit_bar_index - premature.entry_bar_index == 1
    assert premature.exit_price == second[1].close

    fresh = TrailingHoldStrategy()
    fresh_runner = _make_runner(fresh, tmp_path / "fresh_vs_stale")
    _feed(fresh_runner, second)
    healthy = fresh_runner.broker.trades[0]
    assert healthy.exit_bar_index - healthy.entry_bar_index == 5
    assert premature.exit_price != healthy.exit_price
    assert _trade_view(premature) != _trade_view(healthy)
