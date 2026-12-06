"""Portfolio link gate, quote-stuck recovery, STOP unlink, and debug log."""

from __future__ import annotations

from datetime import datetime
from types import SimpleNamespace

import pytest

import run_backtest as rb
from scripts.run_portfolio import (
    arm_portfolio_debug_log,
    clear_stale_portfolio_stop,
    maybe_clear_portfolio_quote_stuck,
    mirror_link_entries_blocked,
    pause_portfolio_feed,
    portfolio_quote_stuck_resubscribe,
    resubscribe_portfolio_ticks,
)
from src.backtest.broker import OrderSide
from src.live.quote_stuck_recovery import QuoteStuckRecovery
from src.live.trading_guard import TradingGuard
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import PortfolioRiskConfig, SleeveSpec
from tests.test_portfolio_coordinator import _AlwaysLong1m
from src.live.live_runner import LiveRunner


def _host(allowed: bool):
    host = SimpleNamespace(
        allowed=allowed,
        machine=SimpleNamespace(degraded=not allowed, reply=None),
    )
    host.entries_allowed = lambda: host.allowed
    return host


def _gate_app(mode: str, *, allowed: bool, owed: bool = False):
    coord = SimpleNamespace(guard=TradingGuard())
    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app._trading_mode = mode
    app._trading_guard = TradingGuard()
    app._portfolio_coord = coord
    app._link_host = _host(allowed)
    app._equity_refresh_owed = owed
    app._equity_query_was_blocked = False
    app._equity_refresh_sent = False
    app._link_gate_latched = False
    app._reply_poller = None
    app._logged_in = False
    app.set_status = lambda *_a, **_k: None
    app._set_conn_dot = lambda *_a, **_k: None
    app._reply_machine = lambda: app._link_host.machine

    def _apply():
        rb.BacktestApp._apply_link_gate(app)
        mirror_link_entries_blocked(app)

    app._apply_link_gate = _apply
    return app, coord


def test_link_degraded_blocks_entry_and_paper_release_clears_it(tmp_path):
    app, coord = _gate_app("paper", allowed=False)
    app._apply_link_gate()
    assert app._trading_guard.link_entries_blocked is True
    assert coord.guard.link_entries_blocked is True

    runner = LiveRunner(
        strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name="s",
    )
    live = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, enable_regime_overlay=False,
        ),
        specs=[SleeveSpec("s", "AlwaysLong1m", execution_mode="real")],
        sleeves={"s": runner},
        state_dir=tmp_path / "state",
        execution_mode="paper",
    )
    live.guard.link_entries_blocked = True
    runner.broker.position_size = 1
    runner.broker.position_side = OrderSide.LONG
    when = datetime(2026, 12, 3, 10, 0)
    assert live.rebalance(now=when, price_hint=41000) is None
    assert any("link down" in msg for msg in live.alerts)

    live.current_real_net_qty = 1
    runner.broker.position_size = 0
    runner.broker.position_side = None
    exit_intent = live.rebalance(now=when, price_hint=41000)
    assert exit_intent is not None and exit_intent.is_risk_reducing
    assert exit_intent.buy_sell == "SELL"

    app._link_host.allowed = True
    app._link_host.machine.degraded = False
    app._equity_refresh_owed = True
    app._apply_link_gate()
    assert app._equity_refresh_owed is False
    assert app._trading_guard.link_entries_blocked is False
    assert coord.guard.link_entries_blocked is False

    auto, auto_coord = _gate_app("auto", allowed=True, owed=True)
    auto._apply_link_gate()
    assert auto._equity_refresh_owed is True
    assert auto_coord.guard.link_entries_blocked is True


def test_fresh_tick_clears_stuck_degraded_and_reopens_entries(monkeypatch):
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)
    monkeypatch.setattr(rb, "_log_debug", lambda *_a, **_k: None)
    recovery = QuoteStuckRecovery()
    recovery._awaiting_ticks = True
    recovery._attempted_key = "2026-12-03|DAY"

    class _Machine:
        degraded = True
        degraded_reason = "stuck"
        reply = None

        def clear_stuck_after_ticks(self):
            self.degraded = False
            self.degraded_reason = ""
            return "RECOVERED: ticks resumed after quote resubscribe"

    machine = _Machine()
    host = SimpleNamespace(machine=machine)
    host.entries_allowed = lambda: not machine.degraded
    coord = SimpleNamespace(guard=TradingGuard())
    coord.guard.link_entries_blocked = True
    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app._quote_stuck = recovery
    app._link_host = host
    app._trading_mode = "paper"
    app._trading_guard = TradingGuard()
    app._trading_guard.link_entries_blocked = True
    app._portfolio_coord = coord
    app._equity_refresh_owed = False
    app._equity_query_was_blocked = False
    app._link_gate_latched = True
    app._reply_poller = None
    app._quote_connected = False
    app._disconnect_cleanup_done = True
    app.set_status = lambda *_a, **_k: None
    app._set_conn_dot = lambda *_a, **_k: None
    app._reply_machine = lambda: machine
    app._publish_link_heartbeat = lambda: None

    def _apply():
        rb.BacktestApp._apply_link_gate(app)
        mirror_link_entries_blocked(app)

    app._apply_link_gate = _apply
    app._clear_quote_stuck_if_ticks_resumed = (
        lambda: rb.BacktestApp._clear_quote_stuck_if_ticks_resumed(app))
    app._repaint_after_quote_restore = (
        lambda: rb.BacktestApp._repaint_after_quote_restore(app))
    app._set_quote_connected = (
        lambda value, caller: rb.BacktestApp._set_quote_connected(app, value, caller))

    maybe_clear_portfolio_quote_stuck(app, is_history=True, tick_age=1)
    assert machine.degraded is True
    maybe_clear_portfolio_quote_stuck(app, is_history=False, tick_age=10_000)
    assert machine.degraded is True
    maybe_clear_portfolio_quote_stuck(app, is_history=False, tick_age=1)
    assert machine.degraded is False
    assert coord.guard.link_entries_blocked is False
    assert app._trading_guard.link_entries_blocked is False


def test_quote_stuck_resubscribe_uses_the_portfolio_feed(monkeypatch):
    calls: list[int] = []
    recovery = QuoteStuckRecovery()
    app = SimpleNamespace(
        _live_runner=None,
        _portfolio_coord=object(),
        _link_host=SimpleNamespace(machine=SimpleNamespace(
            degraded=True, degraded_reason="stuck", last_quote_is_connected=1,
        )),
        _quote_stuck=recovery,
        _resubscribe_ticks=lambda retry=0: calls.append(retry) or 0,
    )
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)
    monkeypatch.setattr(rb, "_log_debug", lambda *_a, **_k: None)
    monkeypatch.setattr(rb, "_taipei_now", lambda: datetime(2026, 12, 3, 10, 0))
    portfolio_quote_stuck_resubscribe(app)
    assert calls == [0]
    assert app._live_runner is None


def test_disconnect_pauses_feed_and_resubscribe_resumes(monkeypatch):
    logged: list[str] = []
    monkeypatch.setattr(rb, "_log", lambda msg: logged.append(str(msg)))
    monkeypatch.setattr(rb, "_com_available", True)
    monkeypatch.setattr(rb, "_broker", SimpleNamespace(
        request_ticks=lambda *_a, **_k: 0,
        request_stock_list=lambda *_a, **_k: None,
    ))
    app = SimpleNamespace(
        _portfolio_coord=SimpleNamespace(set_suppress_strategy=lambda _v: None),
        _quote_connected=True,
        _portfolio_history_done=True,
        _portfolio_bar_builder=SimpleNamespace(
            current_bar=None, reset_stale_tracking=lambda: None),
        _portfolio_held_bar=None,
        _portfolio_tick_com_symbol="TX00",
        _ticks_requested_at=0,
        _first_tick_after_request_logged=True,
        _live_tick_active=True,
        _portfolio_stopping=False,
        _portfolio_book_taken=True,
        _tick_watchdog=SimpleNamespace(
            on_resubscribe=lambda: None, set_grace=lambda _n: None, active=False),
        _conn_monitor=SimpleNamespace(should_retry_resubscribe=lambda _r: None),
        _drain_tick_queue=lambda: None,
        root=SimpleNamespace(after=lambda *_a, **_k: None),
    )
    pause_portfolio_feed(app)
    assert app._live_tick_active is False
    assert any("pausing tick feed" in line for line in logged)
    assert resubscribe_portfolio_ticks(app, "TMF00") == 0
    assert app._live_tick_active is True


def test_stale_stop_is_removed_with_a_warning(tmp_path):
    logged: list[str] = []
    stop = tmp_path / "STOP"
    stop.write_text("stale\n", encoding="utf-8")
    clear_stale_portfolio_stop(tmp_path, logged.append)
    assert not stop.exists()
    assert any("stale STOP" in line for line in logged)
    clear_stale_portfolio_stop(tmp_path, logged.append)
    assert len(logged) == 1


def test_debug_log_failure_does_not_abort(monkeypatch, tmp_path):
    def _boom(*_a, **_k):
        raise OSError("no")

    monkeypatch.setattr(rb, "attach_app_log_handlers", _boom)
    monkeypatch.setattr(rb, "_open_debug_log", _boom)
    monkeypatch.setattr(rb, "enable_reconnect_faulthandler", _boom)
    notes: list[str] = []
    monkeypatch.setattr(rb, "_log", notes.append)
    arm_portfolio_debug_log(tmp_path)
    assert len(notes) == 3
    assert all("not armed" in line for line in notes)


def test_debug_log_opens_under_the_state_dir(monkeypatch, tmp_path):
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)
    monkeypatch.setattr(rb, "_log_debug", lambda *_a, **_k: None)
    calls: list[str] = []
    real = rb.enable_reconnect_faulthandler

    def _arm(path):
        calls.append(path)
        return real(path)

    monkeypatch.setattr(rb, "enable_reconnect_faulthandler", _arm)
    try:
        arm_portfolio_debug_log(tmp_path)
        logs = list(tmp_path.glob("debug_*.log"))
        assert len(logs) == 1
        assert "Session started" in logs[0].read_text(encoding="utf-8")
        assert calls == [str(tmp_path)]
    finally:
        rb._close_debug_log()
