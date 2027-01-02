"""#549: a restart with an open position keeps the strategy's own stop.

Most saved strategies keep their stop in their own attributes and declare no
``STATE_FIELDS``. A fresh instance then came back without it: the stop no
longer moved, and a stop checked only by the strategy was gone.

The restarts here go through ``LiveRunner``: save, JSON, a new strategy
instance, restore, and the rest of the bars.
"""

import json
from datetime import date, datetime, timedelta

import pytest

from src.backtest.broker import OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner, LiveState
from src.live.regime_switching_runner import RegimeSwitchingRunner, note_strategy_built
from src.market_data.models import Bar
from tests.test_regime_switching_runner import _make_cfg

T0 = datetime(2026, 12, 1, 9, 0)


class _MovingStop(BacktestStrategy):
    """Buys the first bar. Its stop follows the close, 50 points below."""

    kline_type = 0
    kline_minute = 1

    def __init__(self, **kwargs):
        self.distance = kwargs.get("distance", 50)
        self.side = None
        self.trail = 0
        self.target = 0

    def required_bars(self) -> int:
        return 1

    def exit_levels(self) -> dict:
        return {"stop": self.trail, "limit": self.target} if self.trail else {}

    def on_bar(self, bar, data_store, broker) -> None:
        if broker.position_size == 0:
            self.side, self.trail = OrderSide.LONG, bar.close - self.distance
            self.target = bar.close + 60  # shown, never traded
            broker.entry("Long", OrderSide.LONG)
        elif self.side == OrderSide.LONG:
            if bar.low <= self.trail:
                broker.close("Long", tag="Trail")
            self.trail = max(self.trail, bar.close - self.distance)


class _HiddenStop(_MovingStop):
    """The same stop, but it reports nothing to the program."""

    def exit_levels(self) -> dict:
        return {}


class _WithList(_MovingStop):
    """Also keeps a list, which a session file does not hold."""

    def on_bar(self, bar, data_store, broker) -> None:
        super().on_bar(bar, data_store, broker)
        self.closes = [*getattr(self, "closes", []), bar.close]


def _runner(strategy, folder):
    r = LiveRunner(strategy, "TMF00", point_value=10, log_dir=str(folder), bot_name="b549")
    r.state = LiveState.RUNNING
    return r


def _feed(r, closes, start=0):
    for i, c in enumerate(closes, start):
        tick_dt = (T0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M:%S")
        r.check_tick_exit(c, tick_dt=tick_dt)
        r.feed_1m_bar(Bar(symbol="TMF00", dt=T0 + timedelta(minutes=i), open=c, high=c, low=c,
                          close=c, volume=1, interval=60))


def _restart(r, folder, strategy):
    saved = json.loads(json.dumps(r._base_session_data()))
    new = _runner(strategy, folder)
    new.restore_session(saved)
    return new, saved


RISE_THEN_FALL = [1020, 1040, 1080, 1120, 1140, 1130, 1100, 1080, 1060, 1040, 1000, 940]


@pytest.mark.parametrize("cls", [_MovingStop, _HiddenStop])
@pytest.mark.parametrize("cut", [0, 1, 3, 5])
def test_the_exit_is_the_same_with_and_without_a_restart(tmp_path, cls, cut):
    straight = _runner(cls(), tmp_path / "a")
    _feed(straight, [1000, *RISE_THEN_FALL])

    r = _runner(cls(), tmp_path / "b")
    _feed(r, [1000, *RISE_THEN_FALL[:cut]])
    assert r.broker.position_size == 1
    r, _ = _restart(r, tmp_path / "c", cls())
    _feed(r, RISE_THEN_FALL[cut:], start=1 + cut)

    want, got = straight.broker.trades[0], r.broker.trades[0]
    assert (want.exit_price, want.exit_tag) == (1080, "Trail")
    # The tag may be "restored_exit": the stop saved at the restart also
    # rests as an order, and a tick can reach it before the bar closes.
    assert got.exit_price == want.exit_price


def test_a_limit_for_the_display_does_not_become_an_order(tmp_path):
    r = _runner(_MovingStop(), tmp_path / "a")
    _feed(r, [1000])
    new, saved = _restart(r, tmp_path / "b", _MovingStop())
    assert saved["exit_levels"]["limit"] == 1060
    assert [(o.stop, o.limit) for o in new.broker._pending_exits] == [(950, None)]


def test_a_resting_limit_stays(tmp_path):
    class _RestingLimit(_MovingStop):
        def on_bar(self, bar, data_store, broker) -> None:
            super().on_bar(bar, data_store, broker)
            broker.exit("TP", "Long", limit=1200)

    r = _runner(_RestingLimit(), tmp_path / "a")
    _feed(r, [1000, 1010])
    new, _ = _restart(r, tmp_path / "b", _RestingLimit())
    assert 1200 in [o.limit for o in new.broker._pending_exits]


def test_settings_are_not_saved_as_values(tmp_path):
    r = _runner(_MovingStop(distance=70), tmp_path / "a")
    _feed(r, [1000])
    new, saved = _restart(r, tmp_path / "b", _MovingStop(distance=30))
    assert set(saved["strategy_state"]) == {"side", "trail", "target"}
    assert new.strategy.distance == 30
    assert (new.strategy.side, new.strategy.trail) == (OrderSide.LONG, 930)


def test_a_value_that_cannot_be_saved_keeps_all_of_them_out(tmp_path):
    r = _runner(_WithList(), tmp_path / "a")
    _feed(r, [1000])
    new, saved = _restart(r, tmp_path / "b", _WithList())
    assert "strategy_state" not in saved
    # as before #549: the saved levels come back as one order
    assert new.strategy.side is None
    assert [(o.stop, o.limit) for o in new.broker._pending_exits] == [(950, 1060)]


def test_dates_come_back_as_dates():
    s = _MovingStop()
    s.note_built()
    s.day, s.at = date(2026, 12, 1), datetime(2026, 12, 1, 9, 30)
    fresh = _MovingStop()
    fresh.note_built()
    fresh.restore_state(json.loads(json.dumps(s.get_state())))
    assert (fresh.day, fresh.at) == (s.day, s.at)
    fresh.restore_state({"day": {"__date__": "junk"}, "_built": "x"})
    assert fresh.day == s.day and isinstance(fresh._built, dict)


def test_a_list_changed_in_place_counts_as_changed():
    s = _MovingStop()
    s.levels = []
    s.note_built()
    s.trail = 5
    assert set(s.get_state()) == {"trail"}
    s.levels.append(1)
    assert s.get_state() == {}


def test_another_class_takes_nothing(tmp_path):
    r = _runner(_MovingStop(), tmp_path / "a")
    _feed(r, [1000])
    new, _ = _restart(r, tmp_path / "b", _HiddenStop())
    assert new.strategy.side is None and new.strategy.trail == 0


def test_a_swapped_strategy_is_noted_too(tmp_path):
    r = _runner(_MovingStop(), tmp_path / "a")
    r.data_store.add_bar(Bar(symbol="TMF00", dt=T0, open=1, high=1, low=1, close=1, volume=1, interval=60))
    leg = _MovingStop()
    ok, why = r.swap_strategy(leg, "leg")
    assert ok, why
    leg.trail = 7
    assert leg.get_state() == {"trail": 7}


def test_a_regime_leg_gets_its_values_back(tmp_path):
    """The regime bot builds the leg after the first restore step."""
    a = _runner(_MovingStop(), tmp_path / "a")
    _feed(a, [1000, 1040])
    saved = json.loads(json.dumps({**a._base_session_data(), "active_leg": "long"}))
    b = RegimeSwitchingRunner(
        _HiddenStop(), "TMF00", log_dir=str(tmp_path / "b"), bot_name="r549", regime_cfg=_make_cfg(),
        long_strategy_name="L", short_strategy_name="S",
        strategies_registry={"L": _MovingStop, "S": _HiddenStop}, bars_provider=lambda: [])
    b.restore_session(saved)
    assert type(b.strategy) is _MovingStop
    assert (b.strategy.side, b.strategy.trail) == (OrderSide.LONG, 990)
    assert [(o.stop, o.limit) for o in b.broker._pending_exits] == [(990, None)]


def test_a_double_without_the_method_is_accepted():
    note_strategy_built(object())
