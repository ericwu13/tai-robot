"""Issue #94 part 2 — one deadline for the evolution Capital-API KLine fetch.

A weekly run that got ``request_kline`` code 0 and no ``OnKLineComplete``
left ``_evo_fetch_cb`` set and the evolution guard held, so the bot stayed
on 查詢中. These tests drive that fetch on a stub app (same shape as
``tests/test_evolution_issue164.py``). They fail on the pre-fix code,
which has no deadline.

The manual GUI fetch (no evolution callback) is the regression pin: it
arms no timer and still runs the backtest when the chunk completes.
"""

from __future__ import annotations

import types

import pytest

import run_backtest as rb
from src.market_data.kchart_fetcher import KChartFetcher


@pytest.fixture(autouse=True)
def _clear_evolution_guard():
    rb._evolution_guard_clear()
    yield
    rb._evolution_guard_clear()


class _Root:
    def __init__(self):
        self.pending: dict[int, tuple] = {}
        self.calls: list[tuple] = []
        self.cancelled: list[int] = []
        self._next = 1

    def after(self, ms, fn, *args):
        token = self._next
        self._next += 1
        self.calls.append((int(ms), fn, args))
        self.pending[token] = (int(ms), fn, args)
        return token

    def after_cancel(self, token):
        self.cancelled.append(token)
        self.pending.pop(token, None)


def _bind(app):
    """Bind the real fetch methods. Missing names are the pre-fix app."""
    for name in (
        "_fetch_next_chunk",
        "_on_chunk_complete",
        "_consume_evo_fetch_cb",
        "_arm_evo_fetch_deadline",
        "_cancel_evo_fetch_deadline",
        "_on_evo_fetch_timeout",
        "_do_fetch_api",
    ):
        fn = getattr(rb.BacktestApp, name, None)
        if fn is not None:
            setattr(app, name, types.MethodType(fn, app))


def _deadline_ms() -> int:
    assert hasattr(rb, "EVO_FETCH_TIMEOUT_S"), (
        "EVO_FETCH_TIMEOUT_S is not defined; the evo fetch has no deadline")
    return int(rb.EVO_FETCH_TIMEOUT_S * 1000)


def _app(monkeypatch):
    root = _Root()
    calls: list[bool] = []
    logs: list[str] = []
    backtests: list[int] = []
    app = types.SimpleNamespace(
        root=root,
        _fetcher=KChartFetcher(),
        _evo_fetch_cb=None,
        _evo_fetch_timer_id=None,
        _evo_fetch_token=0,
        _evo_fetch_req_token=None,
        _evo_fetch_poisoned=False,
        _live_warmup_mode=False,
        _live_polling=False,
        _quote_connected=True,
        _data_source="",
        statuses=[],
        backtests=backtests,
    )
    app.set_status = lambda msg, level="info": app.statuses.append((msg, level))
    app._enable_buttons = lambda: None
    app._disable_buttons = lambda: None
    app._run_backtest = lambda: backtests.append(1)

    def cb(ok):
        calls.append(bool(ok))
        if ok is False:
            rb._evolution_end(rb._evolution_run_key(app))

    app.cb = cb
    _bind(app)
    monkeypatch.setattr(rb, "_log", lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(rb, "_app", app, raising=False)
    return app, calls, logs


def _hold_kline(monkeypatch, result):
    def request_kline(*_args, **_kwargs):
        if isinstance(result, Exception):
            raise result
        return result

    monkeypatch.setattr(rb._broker, "request_kline", request_kline)


def _start_evo_fetch(app, monkeypatch, result=0):
    """One-chunk evolution fetch. ``result`` is the request_kline code or an error."""
    chunks = app._fetcher.start_api_fetch("TX00", 0, 60, "20260101", "20260102")
    assert len(chunks) == 1
    app._evo_fetch_cb = app.cb
    _hold_kline(monkeypatch, result)
    app._fetch_next_chunk()


def _fire(root: _Root, token: int) -> int:
    delay, fn, args = root.pending.pop(token)
    fn(*args)
    return delay


def test_deadline_fires_cb_false_once_and_releases_guard(monkeypatch):
    """No completion: at the deadline cb(False) once, the slot is clear, the guard is free."""
    app, calls, logs = _app(monkeypatch)
    key = rb._evolution_run_key(app)
    assert rb._evolution_try_begin(key) is True
    _start_evo_fetch(app, monkeypatch, 0)

    assert len(app.root.pending) == 1
    timer_id = app._evo_fetch_timer_id
    assert timer_id in app.root.pending
    delay = _fire(app.root, timer_id)
    assert delay == _deadline_ms()

    assert calls == [False]
    assert app._evo_fetch_cb is None
    assert app._fetcher._chunks == []
    assert any("1/1" in line and ("逾時" in line or "timeout" in line.lower())
               for line in logs)
    assert rb._evolution_try_begin(key) is True


def test_late_completion_after_timeout_does_not_run_backtest(monkeypatch):
    """A completion after the deadline is stale: no second cb and no backtest.

    Removing the stale-token drop in ``_on_chunk_complete`` runs
    ``_run_backtest`` here (the callback was already consumed).
    """
    app, calls, _logs = _app(monkeypatch)
    _start_evo_fetch(app, monkeypatch, 0)
    _fire(app.root, app._evo_fetch_timer_id)
    assert calls == [False]

    rb.SKQuoteLibEvents().OnKLineComplete(0)
    completion = [
        token for token, (ms, _fn, _args) in app.root.pending.items() if ms == 100
    ]
    assert len(completion) == 1
    _fire(app.root, completion[0])

    assert calls == [False]
    assert app.backtests == []


def test_completion_before_deadline_cancels_timer_and_cb_true_once(monkeypatch):
    app, calls, _logs = _app(monkeypatch)
    _start_evo_fetch(app, monkeypatch, 0)
    timer_id = app._evo_fetch_timer_id
    assert timer_id in app.root.pending
    assert app.root.pending[timer_id][0] == _deadline_ms()

    rb.SKQuoteLibEvents().OnKLineComplete(0)
    completion = [
        token for token, (ms, _fn, _args) in app.root.pending.items() if ms == 100
    ]
    assert len(completion) == 1
    _fire(app.root, completion[0])

    assert calls == [True]
    assert app._evo_fetch_cb is None
    assert app._evo_fetch_timer_id is None
    assert timer_id not in app.root.pending
    assert timer_id in app.root.cancelled
    assert app.backtests == []


def test_exception_calls_cb_false_once_and_cancels_timer(monkeypatch):
    app, calls, _logs = _app(monkeypatch)
    _start_evo_fetch(app, monkeypatch, RuntimeError("kline down"))

    assert calls == [False]
    assert app._evo_fetch_cb is None
    assert app._evo_fetch_timer_id is None
    assert any(ms == _deadline_ms() for ms, _fn, _args in app.root.calls)
    assert app.root.pending == {}
    assert app.root.cancelled
    assert app.backtests == []


def test_manual_gui_fetch_arms_no_timer(monkeypatch):
    """No evolution callback: no deadline, and the chunk complete still backtests."""
    app, _calls, _logs = _app(monkeypatch)
    app.symbol_var = types.SimpleNamespace(get=lambda: "TX00")
    app.strategy_var = types.SimpleNamespace(
        get=lambda: "1分K均線交叉 1m SMA Cross")
    app.start_var = types.SimpleNamespace(get=lambda: "20260101")
    app.end_var = types.SimpleNamespace(get=lambda: "20260102")
    _hold_kline(monkeypatch, 0)

    app._do_fetch_api()

    assert app._evo_fetch_cb is None
    assert app._evo_fetch_timer_id is None
    assert app.root.calls == []
    assert app.backtests == []

    rb.SKQuoteLibEvents().OnKLineComplete(0)
    completion = [
        token for token, (ms, _fn, _args) in app.root.pending.items() if ms == 100
    ]
    assert completion
    _fire(app.root, completion[0])

    assert app.backtests == [1]
    assert app._evo_fetch_timer_id is None
    # The only after() is the existing 100 ms complete callback.
    assert [ms for ms, _fn, _args in app.root.calls] == [100]


def _deliver_late_kline(app, bar: str) -> None:
    rb.SKQuoteLibEvents().OnNotifyKLineData("TX00", bar)
    rb.SKQuoteLibEvents().OnKLineComplete(0)
    late = [
        token for token, (ms, _fn, _args) in app.root.pending.items() if ms == 100
    ]
    for token in late:
        _fire(app.root, token)


def test_poison_rejects_the_next_evo_fetch_without_request_kline(monkeypatch):
    """Timeout, late KLine events, then a new evolution fetch.

    Removing the poison check in ``_fetch_next_chunk`` calls
    ``request_kline`` here and does not fail the new fetch with cb(False).
    """
    app, calls, _logs = _app(monkeypatch)
    requested: list[int] = []

    def request_kline(*_args, **_kwargs):
        requested.append(1)
        return 0

    monkeypatch.setattr(rb._broker, "request_kline", request_kline)
    app._fetcher.start_api_fetch("TX00", 0, 60, "20260101", "20260102")
    app._evo_fetch_cb = app.cb
    app._fetch_next_chunk()
    assert requested == [1]
    _fire(app.root, app._evo_fetch_timer_id)
    assert calls == [False]
    assert app._evo_fetch_poisoned is True

    stale = "12/02/2026 09:00, 1, 2, 1, 1, 1"
    _deliver_late_kline(app, stale)
    assert stale not in app._fetcher.kline_data
    assert calls == [False]
    assert app.backtests == []

    key = rb._evolution_run_key(app)
    assert rb._evolution_try_begin(key) is True
    requested.clear()
    calls.clear()
    app._fetcher.start_api_fetch("TX00", 0, 60, "20260101", "20260102")
    app._evo_fetch_cb = app.cb
    app._fetch_next_chunk()

    assert calls == [False]
    assert requested == []
    assert stale not in app._fetcher.kline_data
    assert app.backtests == []
    assert app._evo_fetch_cb is None
    assert rb._evolution_try_begin(key) is True


def test_late_event_after_poison_alone_does_not_callback_or_backtest(monkeypatch):
    app, calls, _logs = _app(monkeypatch)
    _start_evo_fetch(app, monkeypatch, 0)
    _fire(app.root, app._evo_fetch_timer_id)
    assert calls == [False]
    assert app._evo_fetch_poisoned is True

    _deliver_late_kline(app, "12/02/2026 09:00, 9, 9, 9, 9, 9")

    assert calls == [False]
    assert app.backtests == []
    assert app._evo_fetch_cb is None
