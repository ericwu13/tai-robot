"""SKCOM auth-expiry (code 507/101/1109) detection and once-per-session recovery.

Issue #483. During a live night session SKOrderLib started returning
``[507] 驗證逾時，請重新登入。`` while quote ticks and IsConnectedByID
stayed healthy. These tests pin the detector, the in-memory order gate,
watchdog/heartbeat visibility, and the keep-position restart.
"""

from __future__ import annotations

import json
import os
import queue
import sys
import types
from types import SimpleNamespace

import pytest

import run_backtest as rb
import src.live.main_heartbeat as hb
from scripts.run_portfolio import place_portfolio_net_order, portfolio_fill_poll_query
from src.live import degraded_restart as dr
from src.live.account_monitor import AccountMonitor
from src.live.fill_poller import FillPoller
from src.live.reply_watch import (
    AUTH_EXPIRED_CODES,
    SK_RETURN_CODE_NAMES,
    extract_auth_expired_code,
)
from src.live.tick_watchdog import TickWatchdog
from src.live.trading_guard import TradingGuard
from src.portfolio.models import NetOrderIntent
from src.portfolio.restart import maybe_portfolio_degraded_restart, observe_portfolio
from tests.test_degraded_restart import _poll_driver
from tests.test_deploy_abort_keeps_position import _app as _headless_app
from tests.test_deploy_abort_keeps_position import _runner
from tests.test_portfolio_degraded_restart import SESSION, _Clock, _app, _coord, _driver

OI_ROW = "TF,F1111111,TXFD0,B,1,0,22500.0,15,2,ID"
AUTH_MSG = "507, 驗證逾時，請重新登入。"
AUTH_BRACKET = "[507] 驗證逾時，請重新登入。"
LEAK_ID = "F1111111112222"


def _rights_row():
    vals = ["0"] * 35
    vals[6] = "512000"
    vals[25] = "TWD"
    vals[31] = "308000"
    return ",".join(vals)


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Root:
    def after(self, _ms, _fn, *args):
        return 1

    def after_cancel(self, _token):
        return None


class _Discord:
    enabled = True

    def __init__(self):
        self.notes = []
        self.flushed = []
        self.started = []
        self.skipped = []
        self.order_failed_calls = []

    def notify(self, message, *, priority=False):
        self.notes.append((message, priority))

    def flush(self, timeout_s=5.0):
        self.flushed.append(timeout_s)
        return True

    def order_failed(self, *args, **kwargs):
        self.order_failed_calls.append((args, kwargs))

    def degraded_restart_starting(self, **kwargs):
        self.started.append(kwargs)

    def degraded_restart_skipped(self, **kwargs):
        self.skipped.append(kwargs)

    def degraded_restart_recovered(self, **kwargs):
        pass


def _drain_ui():
    while True:
        try:
            rb._ui_queue.get_nowait()
        except queue.Empty:
            return


def _live_app(*, mode="auto"):
    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app.root = _Root()
    app._trading_mode = mode
    app._trading_guard = TradingGuard()
    app._trading_guard.reset()
    app._fill_poller = FillPoller(app._trading_guard, timeout=10.0)
    app._futures_account = "ACCT"
    app._logged_in = True
    app.login_user_var = _Var("USER1")
    app._account_monitor = AccountMonitor()
    app.real_pos_var = _Var()
    app._update_real_account_display = lambda: True
    app._live_runner = SimpleNamespace(
        symbol="TMF00",
        bot_name="night1",
        bot_dir="",
        broker=SimpleNamespace(
            position_size=1,
            position_side=SimpleNamespace(value="LONG"),
            entry_bar_index=1,
            trades=[],
            note_real_order_sent=lambda *a, **k: True,
        ),
        _auto_save_session=lambda: None,
        strategy=SimpleNamespace(name="Probe"),
    )
    app._live_log_msg = lambda *a, **k: None
    app._log_order_decision = lambda *a, **k: None
    app._position_log = lambda *a, **k: None
    app._reply_poller = None
    app._link_host = SimpleNamespace(
        snapshot=lambda: {
            "quote": "ready",
            "reply": "ready",
            "degraded": False,
            "orders_paused": False,
            "entries_allowed": True,
            "entries_blocked": False,
        },
        machine=SimpleNamespace(reply=None),
    )
    app._last_fresh_tick_at = 1_700_000_100.0
    app._exit_fill_retry_ctx = None
    app._headless = True
    app._auth_expired = False
    app._auth_expired_code = None
    app._warn_disconnect_count = 0
    app._live_tick_active = True
    app._ticks_requested_at = 0
    app._first_tick_after_request_logged = True
    wd = TickWatchdog()
    wd.on_tick()
    app._tick_watchdog = wd
    app._equity_refresh_sent = False
    app._equity_refresh_retry_at = None
    app._equity_refresh_owed = False
    app._equity_refresh_held_alerted = False
    return app


def _install_com(monkeypatch, *, oi=0, rights=0, order=( "SEQ1", 0)):
    calls = []

    def call_com(name, fn, *args, **kwargs):
        calls.append(name)
        return fn(*args, **kwargs)

    sk_mod = types.ModuleType("comtypes.gen.SKCOMLib")

    class _Order:
        pass

    sk_mod.FUTUREORDER = _Order
    gen = types.ModuleType("comtypes.gen")
    comtypes_mod = types.ModuleType("comtypes")
    comtypes_mod.gen = gen
    monkeypatch.setitem(sys.modules, "comtypes", comtypes_mod)
    monkeypatch.setitem(sys.modules, "comtypes.gen", gen)
    monkeypatch.setitem(sys.modules, "comtypes.gen.SKCOMLib", sk_mod)
    monkeypatch.setattr(rb, "_com_available", True)
    monkeypatch.setattr(rb, "skO", SimpleNamespace(
        GetOpenInterestGW=lambda *a: oi,
        GetFutureRights=lambda *a: rights,
        SendFutureOrderCLR=lambda *a: order,
    ))
    monkeypatch.setattr(rb, "call_com", call_com)
    return calls


def _priority_notes(discord):
    return [msg for msg, prio in discord.notes if prio]


# ── detector ─────────────────────────────────────────────────────────


def test_auth_codes_are_named_and_extracted():
    assert AUTH_EXPIRED_CODES == frozenset({507, 101, 1109})
    assert SK_RETURN_CODE_NAMES[507] == "SK_ERROR_AUTH_TIMEOUT"
    assert 101 in SK_RETURN_CODE_NAMES
    assert SK_RETURN_CODE_NAMES[1109] == "SK_ERROR_THERE_IS_NO_TOKEN"
    for code in (507, 101, 1109):
        assert extract_auth_expired_code(code) == code
        assert extract_auth_expired_code(str(code)) == code
    assert extract_auth_expired_code(AUTH_MSG) == 507
    assert extract_auth_expired_code(AUTH_BRACKET) == 507
    assert extract_auth_expired_code("[101] 登入token異常") == 101
    assert extract_auth_expired_code("1109, 因登入未取得時效token，請重新登入") == 1109


@pytest.mark.parametrize("value", [
    0, 2003, "0", "2003", "001", "001,查無資料", "##", True, False,
    None, OI_ROW, _rights_row(), "970,error", "980,error",
])
def test_extract_ignores_success_markers_bools_and_valid_rows(value):
    assert extract_auth_expired_code(value) is None


# ── UI drain ─────────────────────────────────────────────────────────


def test_ui_drain_open_interest_507_triggers_handler_and_keeps_ignored(monkeypatch):
    seen = []
    app = _live_app()
    real = app._on_auth_expired

    def _spy(source, code, detail=""):
        seen.append((source, code, detail))
        return real(source, code, detail)

    app._on_auth_expired = _spy
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_app", app)
    _drain_ui()
    rb.SKOrderLibEvents().OnOpenInterest(AUTH_MSG)
    app._process_ui_queue()
    assert seen and seen[0][0] == "OnOpenInterest" and seen[0][1] == 507
    assert app._auth_expired is True
    assert app._account_monitor.apply_open_interest(AUTH_MSG) == "ignored"
    _drain_ui()


def test_ui_drain_future_rights_bracket_507_triggers_handler(monkeypatch):
    seen = []
    app = _live_app()
    real = app._on_auth_expired

    def _spy(source, code, detail=""):
        seen.append((source, code, detail))
        return real(source, code, detail)

    app._on_auth_expired = _spy
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_app", app)
    app._persist = None
    _drain_ui()
    rb.SKOrderLibEvents().OnFutureRights(AUTH_BRACKET)
    app._process_ui_queue()
    assert seen and seen[0][0] == "OnFutureRights" and seen[0][1] == 507
    assert app._auth_expired is True
    _drain_ui()


def test_ui_drain_valid_rows_do_not_latch_auth_expired(monkeypatch):
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    _drain_ui()
    rb.SKOrderLibEvents().OnOpenInterest(OI_ROW)
    rb.SKOrderLibEvents().OnFutureRights(_rights_row())
    app._process_ui_queue()
    assert app._auth_expired is False
    _drain_ui()


# ── sync returns, order gate, one alert ──────────────────────────────


def test_query_real_account_507_latches_and_blocks_later_orders(monkeypatch):
    calls = _install_com(monkeypatch, oi=507, rights=507)
    app = _live_app()
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_app", app)
    app._query_real_account()
    assert app._auth_expired is True
    assert app._auth_expired_code == 507
    notes = _priority_notes(discord)
    assert len(notes) == 1
    assert "507" in notes[0]
    assert LEAK_ID not in notes[0]
    before = list(calls)
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    app._retry_force_close(1, "TM0000", 22000, 1, 3, "auth")
    assert calls == before
    app._query_real_account()
    assert len(_priority_notes(discord)) == 1


def test_send_real_order_507_stops_retries_and_alerts_once(monkeypatch):
    calls = _install_com(monkeypatch, order=("507, 驗證逾時，請重新登入。", 507))
    app = _live_app(mode="semi_auto")
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_app", app)
    assert app._send_real_order(1, "TM0000", "exit", 22000, exit_type="force_close") is False
    assert calls.count("SendFutureOrderCLR") == 1
    app._retry_force_close(1, "TM0000", 22000, 1, 3, "507")
    assert calls.count("SendFutureOrderCLR") == 1
    notes = _priority_notes(discord)
    assert len(notes) == 1
    assert LEAK_ID not in "".join(notes)


def test_portfolio_fill_poll_and_net_order_507_block_retries(monkeypatch):
    calls = _install_com(monkeypatch, oi=507, order=("nope", 507))
    app = _live_app()
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_app", app)

    class _Broker:
        def __init__(self):
            self.orders = 0

        def get_open_interest(self, *a):
            calls.append("GetOpenInterestGW")
            return 507

        def place_order(self, *a):
            self.orders += 1
            calls.append("SendFutureOrderCLR")
            return "507, 驗證逾時，請重新登入。", 507

    broker = _Broker()
    gen = portfolio_fill_poll_query(
        app._account_monitor, broker, com_available=True,
        futures_account="ACCT", user_id="USER1",
    )
    assert gen is not None
    assert app._auth_expired is True

    intent = NetOrderIntent(
        symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
        buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
    )

    class _Order:
        pass

    seq = place_portfolio_net_order(
        intent, futures_account="ACCT", user_id="USER1", max_net_lots=3,
        broker=broker, order_factory=_Order, com_available=True,
    )
    assert seq is None
    seq2 = place_portfolio_net_order(
        intent, futures_account="ACCT", user_id="USER1", max_net_lots=3,
        broker=broker, order_factory=_Order, com_available=True,
    )
    assert seq2 is None
    assert broker.orders == 0
    notes = _priority_notes(discord)
    assert len(notes) == 1
    assert LEAK_ID not in notes[0]


def test_other_sync_callers_notice_507(monkeypatch):
    _install_com(monkeypatch, oi=507, rights=507)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    app._on_machine_reconcile()
    assert app._auth_expired is True

    app = _live_app()
    app._trading_guard.fill_pending = True
    app._fill_poller.start("entry", 0, com_available=True, order_seq="SEQ")
    app._poll_fill_confirmation()
    assert app._auth_expired is True

    app = _live_app()
    app._refresh_equity_before_entries()
    assert app._auth_expired is True


# ── watchdog + heartbeat ─────────────────────────────────────────────


def test_watchdog_and_heartbeat_show_auth_expired_while_ticks_are_fresh(
        tmp_path, monkeypatch):
    logs = []
    monkeypatch.setattr(rb, "_log_debug", logs.append)
    app = _live_app()
    app._auth_expired = True
    app._auth_expired_code = 507
    app._check_tick_watchdog()
    text = "\n".join(logs)
    assert "[WATCHDOG] check:" in text
    assert "elapsed=0m" in text
    assert "auth_expired=True" in text
    assert "code=507" in text

    bot_dir = str(tmp_path / "bot")
    os.makedirs(bot_dir)
    writer = hb.HeartbeatWriter(bot_dir)
    hb._writer = writer
    try:
        app._publish_link_heartbeat()
        hb.tick()
        payload = json.loads((tmp_path / "bot" / "heartbeat.json").read_text())
        link = payload["link"]
        assert link["auth_expired"] is True
        assert link["auth_expired_code"] == 507
        assert link["reply"] == "ready"
    finally:
        hb._writer = None
        try:
            writer.delete()
        except Exception:
            pass


# ── Layer 2 restart ──────────────────────────────────────────────────


def _auth_policy():
    clock = _Clock()
    return clock, clock.policy()


def test_single_bot_policy_restarts_on_auth_expired_despite_fresh_ticks(tmp_path):
    clock, policy = _auth_policy()
    app = _app_view_auth(fresh=clock.now)
    decision = policy.observe_app(app, bot_dir=str(tmp_path))
    assert isinstance(decision, dr.RestartDecision)
    assert decision.session_key == SESSION
    assert decision.reason == "auth_expired_507"


def test_single_bot_policy_defers_fill_pending_and_skips_near_close(tmp_path):
    clock, policy = _auth_policy()
    pending = _app_view_auth(fresh=clock.now, fill_pending=True)
    assert isinstance(policy.observe_app(pending, bot_dir=str(tmp_path)), dr.Defer)
    clock.mins = dr.MIN_MINUTES_LEFT_FOR_RESTART
    flat = _app_view_auth(fresh=clock.now, position_size=0)
    skipped = policy.observe_app(flat, bot_dir=str(tmp_path))
    assert isinstance(skipped, dr.AlertOnly)
    assert skipped.reason == "near_close_flat"


def test_auth_expired_near_close_restarts_only_when_holding(tmp_path):
    """mins_left=5 is inside MIN_MINUTES_LEFT_FOR_RESTART.

    An open book still restarts so the child can flatten. A flat book
    skips and the caller fail-closes.
    """
    clock, policy = _auth_policy()
    clock.mins = 5
    holding = _app_view_auth(fresh=clock.now, position_size=1)
    decision = policy.observe_app(holding, bot_dir=str(tmp_path / "held"))
    assert isinstance(decision, dr.RestartDecision)
    assert decision.reason == "auth_expired_507"

    flat = _app_view_auth(fresh=clock.now, position_size=0)
    skipped = policy.observe_app(flat, bot_dir=str(tmp_path / "flat"))
    assert isinstance(skipped, dr.AlertOnly)
    assert skipped.reason == "near_close_flat"

    clock.mins = 0
    still_open = _app_view_auth(fresh=clock.now, position_size=1)
    closed = policy.observe_app(still_open, bot_dir=str(tmp_path / "closed"))
    assert isinstance(closed, dr.Noop)
    assert closed.reason == "market_closed"
    assert dr.auth_restart_refused(closed) is False


def test_non_auth_degraded_restart_still_skips_near_close(tmp_path):
    clock, policy = _auth_policy()
    clock.mins = 5
    app = _app_view_auth(fresh=0.0, position_size=1)
    app._auth_expired = False
    app._link_host = SimpleNamespace(snapshot=lambda: {"degraded": True})
    skipped = policy.observe_app(app, bot_dir=str(tmp_path))
    assert isinstance(skipped, dr.Noop)
    assert skipped.reason == "closed_or_near_close"


def test_single_bot_budget_spent_fail_closed_halts_without_second_spawn(
        tmp_path, monkeypatch):
    runner = _runner(tmp_path, "auto")
    app, _discord = _headless_app(monkeypatch, runner, "auto")
    driver = _poll_driver(tmp_path, app, monkeypatch, mode="auto", size=1, confirmed=True)
    app._auth_expired = True
    app._auth_expired_code = 507
    app._last_fresh_tick_at = 1_700_000_100.0
    app._link_host = SimpleNamespace(snapshot=lambda: {"degraded": False})
    for _ in range(3):
        dr.save_auto_restart(driver.bot_dir, SESSION, old_pid=1)
    driver._restart_policy = _Clock().policy()
    driver._poll_once()
    assert driver._pending_restart_cmd is None
    assert app._trading_guard.halted is True
    cmd = driver._pending_restart_cmd or []
    joined = " ".join(cmd)
    assert "--clear-halt" not in joined
    assert "--allow-unknown-position" not in joined
    assert "--confirm-net" not in joined


def test_auth_restart_keeps_real_lot_after_sim_close_before_failed_exit(
        tmp_path, monkeypatch):
    """A 507 on the real exit leaves the sim book flat and the real lot open.

    The keep-position restart must still pass --allow-existing-position and
    save the sim position open, or the headless child refuses the lot.
    """
    from src.live.session_store import load_session

    runner = _runner(tmp_path, "auto")
    runner.broker.force_close(
        max(int(getattr(runner.broker, "_bar_index", 0) or 0), 1),
        22510, "2026-02-20 09:02")
    assert runner.broker.position_size == 0
    assert runner.broker.trades
    assert runner.broker.trades[-1].exit_order_seq == ""
    app, _discord = _headless_app(monkeypatch, runner, "auto")
    driver = _poll_driver(tmp_path, app, monkeypatch, mode="auto", size=0, confirmed=True)
    app._auth_expired = True
    app._auth_expired_code = 507
    app._last_fresh_tick_at = 1_700_000_100.0
    app._link_host = SimpleNamespace(snapshot=lambda: {"degraded": False, "reply": "ready"})
    driver._restart_policy = _Clock().policy()
    driver._poll_once()
    cmd = driver._pending_restart_cmd
    assert cmd is not None
    assert "--allow-existing-position" in cmd
    assert "--allow-unknown-position" not in cmd
    saved = load_session(runner._session_path)
    assert saved is not None
    assert int((saved.get("broker") or {}).get("position_size") or 0) > 0
    assert (saved.get("broker") or {}).get("position_side") == "LONG"


def test_auth_restart_near_close_keeps_unfilled_real_exit(tmp_path, monkeypatch):
    runner = _runner(tmp_path, "auto")
    runner.broker.force_close(
        max(int(getattr(runner.broker, "_bar_index", 0) or 0), 1),
        22510, "2026-02-20 09:02")
    app, _discord = _headless_app(monkeypatch, runner, "auto")
    driver = _poll_driver(tmp_path, app, monkeypatch, mode="auto", size=0, confirmed=True)
    app._auth_expired = True
    app._auth_expired_code = 507
    clock = _Clock()
    clock.mins = 5
    driver._restart_policy = clock.policy()
    driver._poll_once()
    assert driver._pending_restart_cmd is not None
    assert "--allow-existing-position" in driver._pending_restart_cmd
    assert app._trading_guard.halted is False


def test_headless_auth_restart_keeps_position_and_omits_halt_bypass_flags(
        tmp_path, monkeypatch):
    runner = _runner(tmp_path, "auto")
    app, _discord = _headless_app(monkeypatch, runner, "auto")
    driver = _poll_driver(tmp_path, app, monkeypatch, mode="auto", size=1, confirmed=True)
    app._auth_expired = True
    app._auth_expired_code = 507
    app._last_fresh_tick_at = 1_700_000_100.0
    app._link_host = SimpleNamespace(snapshot=lambda: {"degraded": False, "reply": "ready"})
    driver._restart_policy = _Clock().policy()
    driver._poll_once()
    assert driver._pending_restart_cmd is not None
    joined = " ".join(driver._pending_restart_cmd)
    assert "--resume" in joined
    assert "--clear-halt" not in joined
    assert "--allow-unknown-position" not in joined
    assert "--confirm-net" not in joined
    assert app._trading_guard.halted is False
    saved = json.loads(open(dr.auto_restart_path(driver.bot_dir), encoding="utf-8").read())
    assert saved["session_key"]


def test_portfolio_restarts_on_auth_expired_despite_fresh_ticks(tmp_path, monkeypatch):
    coord, _runner = _coord(tmp_path)
    coord.start_all()
    app = _app("auto")
    app._auth_expired = True
    app._auth_expired_code = 507
    app._last_fresh_tick_at = 1_700_000_100.0
    app._link_host = SimpleNamespace(snapshot=lambda: {"degraded": False})
    policy = _Clock().policy()
    app._restart_policy = policy
    decision = observe_portfolio(policy, app, coord, str(coord.state_dir))
    assert isinstance(decision, dr.RestartDecision)
    assert decision.reason == "auth_expired_507"
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    driver = _driver()
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto"])
    assert app._pending_restart_cmd is not None
    joined = " ".join(app._pending_restart_cmd)
    assert "--clear-halt" not in joined
    assert "--allow-unknown-position" not in joined
    assert "--confirm-net" not in joined
    assert coord.guard.halted is False
    coord.stop_all(keep_position=True)


def test_portfolio_auth_restart_defers_fill_and_fail_closes_when_budget_spent(
        tmp_path, monkeypatch):
    coord, _runner = _coord(tmp_path)
    coord.start_all()
    app = _app("auto")
    app._auth_expired = True
    app._auth_expired_code = 507
    app._last_fresh_tick_at = 1_700_000_100.0
    app._link_host = SimpleNamespace(snapshot=lambda: {"degraded": False})
    policy = _Clock().policy()
    coord.guard.fill_pending = True
    assert isinstance(
        observe_portfolio(policy, app, coord, str(coord.state_dir)), dr.Defer)
    coord.guard.fill_pending = False

    clock = _Clock()
    clock.mins = 5
    near = clock.policy()
    app._portfolio_coord = coord
    coord.current_real_net_qty = 0
    skipped = observe_portfolio(near, app, coord, str(coord.state_dir))
    assert isinstance(skipped, dr.AlertOnly)
    assert skipped.reason == "near_close_flat"

    coord.current_real_net_qty = 1
    held = observe_portfolio(near, app, coord, str(coord.state_dir))
    assert isinstance(held, dr.RestartDecision)
    assert held.reason == "auth_expired_507"
    coord.current_real_net_qty = 0

    for _ in range(3):
        dr.save_auto_restart(str(coord.state_dir), SESSION, old_pid=1)
    app._restart_policy = _Clock().policy()
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    driver = _driver()
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto"])
    assert app._pending_restart_cmd is None
    assert driver.exit_code is None
    assert coord.guard.halted is True
    state = json.loads(
        (coord.state_dir / "portfolio_state.json").read_text(encoding="utf-8"))
    assert state["guard_halted"] is True
    coord.stop_all(keep_position=True)


def _app_view_auth(*, fresh, fill_pending=False, position_size=0):
    side = SimpleNamespace(value="LONG") if position_size else None
    return SimpleNamespace(
        _auth_expired=True,
        _auth_expired_code=507,
        _link_host=SimpleNamespace(snapshot=lambda: {"degraded": False}),
        _last_fresh_tick_at=fresh,
        _trading_mode="auto",
        _trading_guard=SimpleNamespace(
            fill_pending=fill_pending, real_entry_confirmed=True, halted=False),
        _fill_poller=SimpleNamespace(active=False),
        _exit_fill_retry_ctx=None,
        _live_runner=SimpleNamespace(
            symbol="TMF00",
            broker=SimpleNamespace(position_size=position_size, position_side=side),
        ),
        _tick_watchdog=SimpleNamespace(order_symbol="TM0000"),
        _portfolio_coord=None,
    )


def test_auth_expiry_while_market_closed_waits_instead_of_halting(
        tmp_path, monkeypatch):
    runner = _runner(tmp_path, "auto")
    app, _discord = _headless_app(monkeypatch, runner, "auto")
    driver = _poll_driver(tmp_path, app, monkeypatch, mode="auto", size=1, confirmed=True)
    app._auth_expired = True
    app._auth_expired_code = 507
    app._last_fresh_tick_at = 1_700_000_100.0
    driver._restart_policy = dr.DegradedRestartPolicy(
        now=lambda: 1_700_000_000.0,
        session_for_fn=lambda _dt: None,
        minutes_left_fn=lambda _symbol=None: None,
    )
    driver._poll_once()
    assert driver._pending_restart_cmd is None
    assert app._trading_guard.halted is False
    assert getattr(app, "_auth_expired_halted", False) is False
    assert app._trading_guard.real_entry_confirmed is True

    driver._restart_policy = dr.DegradedRestartPolicy(
        now=lambda: 1_700_000_000.0,
        session_for_fn=lambda _dt: SESSION,
        minutes_left_fn=lambda _symbol=None: 100,
    )
    driver._poll_once()
    assert driver._pending_restart_cmd is not None
    assert "--allow-existing-position" in driver._pending_restart_cmd
    assert "--clear-halt" not in driver._pending_restart_cmd


def test_single_bot_resume_flattens_inside_session_end_window_without_new_bar(
        tmp_path, monkeypatch):
    from datetime import datetime
    from src.backtest.broker import OrderSide
    from src.live.live_runner import LiveRunner
    from tests.test_issue_235 import FlatStrategy, _kline

    runner = LiveRunner(FlatStrategy(), "TX00", point_value=200, log_dir=str(tmp_path))
    runner.feed_warmup_bars([
        _kline("2026-11-04 08:45"),
        _kline("2026-11-04 09:00"),
    ])
    runner.broker.position_size = 1
    runner.broker.position_side = OrderSide.LONG
    runner.broker.entry_price = 22500
    runner.broker.entry_bar_index = max(runner._bar_index - 1, 0)
    decisions = []

    def _on_decision(decision):
        decisions.append(decision)
        if decision.get("action") == "FORCE_CLOSE":
            app._handle_semi_auto_order(decision)

    runner.on("on_decision", _on_decision)
    bars_before = len(runner._aggregated_bars)

    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app._live_runner = runner
    app._trading_mode = "auto"
    app._trading_guard = TradingGuard()
    app._trading_guard.reset()
    app._trading_guard.real_entry_confirmed = True
    app._SESSION_END_CLOSE_MINUTES = 2
    app._SETTLEMENT_END_CLOSE_MINUTES = 5
    app._session_end_exit_pending = False
    app._live_log_msg = lambda *a, **k: None
    app._get_latest_price = lambda: (22510, "test")
    sent = []
    app._handle_semi_auto_order = lambda decision: sent.append(decision)
    monkeypatch.setattr(rb, "minutes_until_session_close", lambda *_a, **_k: 1)
    monkeypatch.setattr(rb, "_taipei_now", lambda: datetime(2026, 11, 4, 13, 44))

    hook = getattr(app, "_flatten_session_end_after_resume", None)
    assert callable(hook)
    hook()
    assert len(runner._aggregated_bars) == bars_before
    assert runner.broker.position_size == 0
    assert any(d["action"] == "FORCE_CLOSE" for d in decisions)
    assert sent and sent[0]["action"] == "FORCE_CLOSE"

    runner.broker.position_size = 1
    runner.broker.position_side = OrderSide.LONG
    app._trading_guard.halted = True
    app._trading_guard.halt_reason = "auth_expired"
    sent.clear()
    decisions.clear()
    hook()
    assert runner.broker.position_size == 1
    assert sent == []


def test_portfolio_resume_flattens_inside_session_end_window_without_new_bar(
        tmp_path):
    from datetime import datetime
    from src.backtest.broker import OrderSide

    sent = []
    coord, runner = _coord(tmp_path, lambda intent: sent.append(intent) or "SEQ")
    coord.start_all()
    runner.feed_warmup_bars([
        "12/03/2026 04:50,41000,41010,40990,41005,50",
        "12/03/2026 04:51,41005,41010,40990,41000,40",
    ])
    runner.broker.position_size = 1
    runner.broker.position_side = OrderSide.LONG
    runner.broker.entry_price = 41000
    coord.current_real_net_qty = 1
    late = datetime(2026, 12, 3, 4, 58)
    hook = getattr(coord, "flatten_session_end_after_resume", None)
    assert callable(hook)
    intent = hook(now=late)
    assert intent is not None
    assert intent.reason.startswith("session_end")
    assert intent.target_net_qty == 0
    assert sent and sent[0].target_net_qty == 0

    coord.guard.halted = True
    coord.guard.halt_reason = "auth_expired"
    coord.current_real_net_qty = 1
    runner.broker.position_size = 1
    sent.clear()
    assert hook(now=late) is None
    assert sent == []
    coord.stop_all(keep_position=True)


def test_portfolio_auth_expiry_while_market_closed_waits_then_restarts(
        tmp_path, monkeypatch):
    coord, _runner_obj = _coord(tmp_path)
    coord.start_all()
    coord.current_real_net_qty = 1
    app = _app("auto")
    app._auth_expired = True
    app._auth_expired_code = 507
    app._portfolio_coord = coord
    app._last_fresh_tick_at = 1_700_000_100.0
    app._link_host = SimpleNamespace(snapshot=lambda: {"degraded": False})
    app._restart_policy = dr.DegradedRestartPolicy(
        now=lambda: 1_700_000_000.0,
        session_for_fn=lambda _dt: None,
        minutes_left_fn=lambda _symbol=None: None,
    )
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    driver = _driver()
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto"])
    assert app._pending_restart_cmd is None
    assert coord.guard.halted is False
    state_path = coord.state_dir / "portfolio_state.json"
    if state_path.exists():
        state = json.loads(state_path.read_text(encoding="utf-8"))
        assert state.get("guard_halted") is not True

    app._restart_policy = dr.DegradedRestartPolicy(
        now=lambda: 1_700_000_000.0,
        session_for_fn=lambda _dt: SESSION,
        minutes_left_fn=lambda _symbol=None: 100,
    )
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto"])
    assert app._pending_restart_cmd is not None
    assert coord.guard.halted is False
    coord.stop_all(keep_position=True)


def test_halted_single_bot_alerts_restart_skipped_once(tmp_path, monkeypatch):
    runner = _runner(tmp_path, "auto")
    app, _discord = _headless_app(monkeypatch, runner, "auto")
    driver = _poll_driver(tmp_path, app, monkeypatch, mode="auto", size=1, confirmed=True)
    app._auth_expired = True
    app._auth_expired_code = 507
    app._auth_expired_halted = True
    app._trading_guard.halted = True
    app._trading_guard.halt_reason = "auth_expired"
    driver._restart_policy = dr.DegradedRestartPolicy(
        now=lambda: 1_700_000_000.0,
        session_for_fn=lambda _dt: SESSION,
        minutes_left_fn=lambda _symbol=None: 100,
    )
    driver._maybe_degraded_restart()
    driver._maybe_degraded_restart()
    assert driver._pending_restart_cmd is None
    halted_skips = [
        note for note in driver._discord.skipped if note.get("reason") == "halted"]
    assert len(halted_skips) == 1


def test_single_bot_already_restarted_halts_and_does_not_spawn_next_session(
        tmp_path, monkeypatch):
    runner = _runner(tmp_path, "auto")
    app, _discord = _headless_app(monkeypatch, runner, "auto")
    driver = _poll_driver(tmp_path, app, monkeypatch, mode="auto", size=1, confirmed=True)
    app._auth_expired = True
    app._auth_expired_code = 507
    for _ in range(3):
        dr.save_auto_restart(driver.bot_dir, SESSION, old_pid=1)
    driver._restart_policy = dr.DegradedRestartPolicy(
        now=lambda: 1_700_000_000.0,
        session_for_fn=lambda _dt: SESSION,
        minutes_left_fn=lambda _symbol=None: 100,
    )
    driver._poll_once()
    assert driver._pending_restart_cmd is None
    assert app._trading_guard.halted is True
    assert getattr(app, "_auth_expired_halted", False) is True

    driver.exit_code = None
    driver._pending_restart_cmd = None
    driver._restart_policy = dr.DegradedRestartPolicy(
        now=lambda: 1_700_000_000.0,
        session_for_fn=lambda _dt: "2026-11-19|NIGHT",
        minutes_left_fn=lambda _symbol=None: 100,
    )
    driver._poll_once()
    driver._poll_once()
    assert driver._pending_restart_cmd is None
    assert app._trading_guard.halted is True
    halted_skips = [
        note for note in driver._discord.skipped if note.get("reason") == "halted"]
    assert len(halted_skips) == 1
