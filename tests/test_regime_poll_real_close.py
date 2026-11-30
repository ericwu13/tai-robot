"""Defer regime classify on a real bot while a real close is pending.

The 04:58 status poll force-closes and then classifies. Classification
reloads every 1-min CSV on the Tk thread, and the real exit is only sent
from the decision callback queued with ``root.after(0)``. On a real bot
that callback must run before any bar load.

The skip applies only inside the session-end force-close window (the same
``_session_end_close_due_minutes`` test the force close uses). After 05:00,
and mid-session, a stuck flag does not skip the poll.
"""

from __future__ import annotations

import csv
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

import run_backtest as rb
from src.backtest.broker import OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveState, load_1m_bars_from_csvs
from src.live.regime_switching_runner import RegimeSwitchingRunner
from src.live.trading_guard import TradingGuard
from src.market_data.models import Bar
from src.regime.state_machine import RegimeConfig

_TZ = timezone(timedelta(hours=8))
# Night that opened 2026-07-09 15:00, still open at 04:58, closed at 05:00.
AT_0458 = datetime(2026, 7, 10, 4, 58, 6, tzinfo=_TZ)
AT_0510 = datetime(2026, 7, 10, 5, 10, 0, tzinfo=_TZ)
# Friday day session, well before the 13:45 close. The 07-09 night has
# already closed, so master catch-up classifies and records it here.
AT_1000 = datetime(2026, 7, 10, 10, 0, tzinfo=_TZ)
NIGHT_KEY = "2026-07-09|NIGHT"
NIGHT_PNL = 123.0


class FlatStrategy(BacktestStrategy):
    """Never trades. The test opens the position itself."""

    name = "Flat"
    kline_type = 0
    kline_minute = 15

    def on_bar(self, bar, data_store, broker):
        return None

    def required_bars(self) -> int:
        return 1


class LongStrategy(BacktestStrategy):
    name = "TestLong"
    kline_type = 0
    kline_minute = 15

    def on_bar(self, bar, data_store, broker):
        return None

    def required_bars(self) -> int:
        return 2


class ShortStrategy(BacktestStrategy):
    name = "TestShort"
    kline_type = 0
    kline_minute = 15

    def on_bar(self, bar, data_store, broker):
        return None

    def required_bars(self) -> int:
        return 2


_REGISTRY = {"TestLong": LongStrategy, "TestShort": ShortStrategy}


def _cfg():
    return RegimeConfig(
        enabled=True, adx_enter=25.0, adx_exit=20.0,
        confirm_sessions=2, vol_spike_ratio=1.5,
        long_strategy="TestLong", short_strategy="TestShort",
        range_bias_action="sit_out", classify_interval=3600,
    )


def _make_bars(count=60):
    bars = []
    base = datetime(2026, 7, 1, 9, 0)
    for i in range(count * 60):
        dt = base + timedelta(minutes=i)
        price = 22000 + (i % 500)
        bars.append(Bar("TX00", dt, price, price + 10, price - 5, price + 5, 100, 60))
    return bars


def _klines(n=4):
    lines = []
    start = datetime(2026, 7, 9, 15, 0)
    for i in range(n):
        dt = start + timedelta(minutes=15 * i)
        price = 22500 + i
        lines.append(
            f"{dt.strftime('%m/%d/%Y %H:%M')},{price},{price + 10},"
            f"{price - 5},{price + 3},{50 + i}")
    return lines


class _Root:
    def __init__(self):
        self.calls = []

    def after(self, ms, fn, *args):
        self.calls.append((ms, fn, args))
        return len(self.calls)


def _flush_zero(root):
    queued = [item for item in root.calls if item[0] == 0]
    root.calls = [item for item in root.calls if item[0] != 0]
    for _, fn, args in queued:
        fn(*args)


def _freeze(monkeypatch, when):
    import src.live.live_runner as live_runner
    import src.live.regime_switching_runner as rsr

    class _DT(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return when.replace(tzinfo=None)
            return when.astimezone(tz)

    monkeypatch.setattr(rsr, "datetime", _DT)
    monkeypatch.setattr(rb, "_taipei_now", lambda: when)
    monkeypatch.setattr(live_runner, "_taipei_now", lambda: when)


def _runner(tmp_path, *, bars_provider=None):
    runner = RegimeSwitchingRunner(
        FlatStrategy(), "TX00", log_dir=str(tmp_path),
        bot_name="regime_close",
        regime_cfg=_cfg(),
        long_strategy_name="TestLong",
        short_strategy_name="TestShort",
        strategies_registry=_REGISTRY,
        bars_provider=bars_provider,
    )
    runner.feed_warmup_bars(_klines())
    runner._is_reloading = False
    assert runner.state == LiveState.RUNNING
    assert runner._aggregated_bars
    return runner


def _open_real_long(runner):
    runner.broker.position_size = 1
    runner.broker.position_side = OrderSide.LONG
    runner.broker.entry_price = 22500
    runner.broker.entry_tag = "Long"
    runner.broker.entry_bar_index = max(runner._bar_index - 1, 0)
    runner.broker._entry_dt = "2026-07-09 22:00:00"
    runner.broker.real_entry_price = 22510
    runner.broker.trade_source = "real"
    runner.trading_mode = "auto"


def _app(runner, mode):
    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app._live_runner = runner
    app._trading_mode = mode
    app._trading_guard = TradingGuard()
    app._session_end_exit_pending = False
    app._settings = {
        "evolution_auto_pipeline": False,
        "taifex_margin_sync": False,
    }
    app._live_log_msg = lambda *a, **k: None
    app._live_chart = None
    app._live_last_tick_price = 0
    app._live_last_tick_dt = None
    app._last_status_poll_wall = 0.0
    app.root = _Root()
    app._update_live_status = lambda: None
    app._check_tick_watchdog = lambda: None
    return app


def _poll(app, when, monkeypatch):
    _freeze(monkeypatch, when)
    rb.BacktestApp._check_regime_poll(app)


def _add_night_trade(runner, pnl=NIGHT_PNL):
    """An exit inside the 2026-07-09 night, so the catch-up record has a P&L."""
    runner.broker.trades.append(
        SimpleNamespace(exit_dt="2026-07-10 03:20", pnl=pnl))


def _history_pnl(runner, date="2026-07-09", session="NIGHT"):
    path = runner._manager._hist_path
    with open(path, newline="", encoding="utf-8") as f:
        rows = list(csv.reader(f))
    if not rows:
        return None
    header = rows[0]
    pnl_i = header.index("pnl")
    sess_i = header.index("session")
    for row in reversed(rows[1:]):
        if len(row) > pnl_i and row[0] == date and row[sess_i] == session:
            return row[pnl_i]
    return None


def test_real_0458_send_precedes_bar_load(tmp_path, monkeypatch):
    """04:58 poll, real bot, open position: the real send is queued and
    runs before any classifier bar load."""
    events = []
    sent = {}

    def _load(bot_dir, symbol):
        events.append("load")
        return load_1m_bars_from_csvs(bot_dir, symbol)

    def _send(*args, **kwargs):
        events.append("send")
        sent["action_type"] = args[2]
        sent["new_close"] = kwargs.get("new_close")
        return True

    monkeypatch.setattr(
        "src.live.regime_switching_runner.load_1m_bars_from_csvs", _load)
    runner = _runner(tmp_path)
    _open_real_long(runner)
    app = _app(runner, "auto")
    app._trading_guard.real_entry_confirmed = True
    app._send_real_order = _send
    runner.on(
        "on_decision",
        lambda d: app.root.after(0, app._on_live_decision, d),
    )
    _freeze(monkeypatch, AT_0458)

    rb.BacktestApp._schedule_status_update(app)

    assert runner.broker.position_size == 0
    assert runner.broker.trades[-1].source == "real"
    assert app._session_end_exit_pending is True
    assert events == []
    assert any(ms == 0 for ms, _fn, _args in app.root.calls)

    _flush_zero(app.root)

    assert events[0] == "send"
    assert sent == {"action_type": "exit", "new_close": 1}

    # The night is still unassessed. The first poll after the flags clear
    # is the one that loads bars — after the send, not before it.
    app._session_end_exit_pending = False
    app._trading_guard.fill_pending = False
    rb.BacktestApp._check_regime_poll(app)
    assert events.index("send") < events.index("load")


@pytest.mark.parametrize("mode", ["auto", "semi_auto"])
@pytest.mark.parametrize("flag", ["fill_pending", "session_end"])
def test_pending_flag_defers_until_catch_up(tmp_path, monkeypatch, mode, flag):
    """Inside the close window, either flag skips classify. Once it clears,
    that same window's poll classifies the night."""
    calls = []

    def _provider():
        calls.append("bars")
        return _make_bars()

    runner = _runner(tmp_path, bars_provider=_provider)
    app = _app(runner, mode)
    if flag == "fill_pending":
        app._trading_guard.fill_pending = True
    else:
        app._session_end_exit_pending = True

    _poll(app, AT_0458, monkeypatch)
    assert calls == []
    assert runner._manager._state.last_assessed != NIGHT_KEY

    app._trading_guard.fill_pending = False
    app._session_end_exit_pending = False
    _poll(app, AT_0458, monkeypatch)

    assert calls
    assert runner._manager._state.last_assessed == NIGHT_KEY


def test_stuck_session_end_flag_classifies_after_close(tmp_path, monkeypatch):
    """Flag stays set and no poll lands in 04:59. The first poll after
    05:00 classifies that night and records its P&L."""
    calls = []

    def _provider():
        calls.append("bars")
        return _make_bars()

    runner = _runner(tmp_path, bars_provider=_provider)
    _add_night_trade(runner)
    app = _app(runner, "auto")
    app._session_end_exit_pending = True

    _poll(app, AT_0458, monkeypatch)
    assert calls == []
    assert runner._manager._state.last_assessed != NIGHT_KEY

    _poll(app, AT_0510, monkeypatch)

    assert app._session_end_exit_pending is True
    assert calls
    assert runner._manager._state.last_assessed == NIGHT_KEY
    assert _history_pnl(runner) == str(NIGHT_PNL)


def test_fill_pending_mid_session_matches_an_unflagged_poll(tmp_path, monkeypatch):
    """A fill_pending left up mid-session does not change the poll.
    The day-session catch-up classifies and records the night, as it
    does when the flag is clear."""
    def _one(path, *, pending):
        calls = []

        def _provider():
            calls.append("bars")
            return _make_bars()

        runner = _runner(path, bars_provider=_provider)
        _add_night_trade(runner)
        app = _app(runner, "auto")
        app._trading_guard.fill_pending = pending
        _poll(app, AT_1000, monkeypatch)
        return runner, app, calls

    stuck, stuck_app, stuck_calls = _one(tmp_path / "stuck", pending=True)
    clear, _clear_app, clear_calls = _one(tmp_path / "clear", pending=False)

    assert stuck_app._trading_guard.fill_pending is True
    assert stuck_calls and clear_calls
    assert stuck._manager._state.last_assessed == NIGHT_KEY
    assert stuck._manager._state.last_assessed == clear._manager._state.last_assessed
    assert _history_pnl(stuck) == str(NIGHT_PNL)
    assert _history_pnl(stuck) == _history_pnl(clear)


def test_deferral_uses_the_close_window_helper(tmp_path, monkeypatch):
    """The poll asks ``_session_end_close_due_minutes``. A copied minute
    literal would ignore this stub and still skip the 04:58 poll."""
    calls = []

    def _provider():
        calls.append("bars")
        return _make_bars()

    runner = _runner(tmp_path, bars_provider=_provider)
    app = _app(runner, "auto")
    app._session_end_exit_pending = True
    app._trading_guard.fill_pending = True
    monkeypatch.setattr(rb, "_session_end_close_due_minutes", lambda *_a, **_k: None)

    _poll(app, AT_0458, monkeypatch)

    assert calls
    assert runner._manager._state.last_assessed == NIGHT_KEY


def test_paper_classifies_at_0458_even_with_flags(tmp_path, monkeypatch):
    """A paper bot classifies on the 04:58 poll. The flags do not apply."""
    calls = []

    def _provider():
        calls.append("bars")
        return _make_bars()

    runner = _runner(tmp_path, bars_provider=_provider)
    app = _app(runner, "paper")
    app._trading_guard.fill_pending = True
    app._session_end_exit_pending = True

    _poll(app, AT_0458, monkeypatch)

    assert calls
    assert runner._manager._state.last_assessed == NIGHT_KEY


def test_real_without_flags_classifies_at_0458(tmp_path, monkeypatch):
    """No flag set: a real bot classifies on the 04:58 poll, as on master."""
    calls = []

    def _provider():
        calls.append("bars")
        return _make_bars()

    runner = _runner(tmp_path, bars_provider=_provider)
    app = _app(runner, "auto")
    assert app._session_end_exit_pending is False
    assert app._trading_guard.fill_pending is False

    _poll(app, AT_0458, monkeypatch)

    assert calls
    assert runner._manager._state.last_assessed == NIGHT_KEY
