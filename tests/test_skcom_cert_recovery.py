"""SKCOM 1038 (cert not verified) recovery after a reply reconnect.

Issue #486 Option A. After 群益's 07:30 disconnect the portfolio
reconnected, then every real order returned ``1038 ERROR: Cert Not
Verified``. Startup had logged ``cert verified`` without checking
``ReadCertByID``. These tests pin the in-process re-read, the one
reactive retry per reconnect episode, the #484 restart fallback, and
cancel-path handling. 1038 stays out of ``AUTH_EXPIRED_CODES``.
"""

from __future__ import annotations

import sys
import types
from types import SimpleNamespace

import pytest

import run_backtest as rb
from scripts.run_portfolio import place_portfolio_net_order
from src.live import degraded_restart as dr
from src.live.account_monitor import AccountMonitor
from src.live.fill_poller import FillPoller
from src.live import reply_watch
from src.live.reply_watch import (
    AUTH_EXPIRED_CODES,
    SK_RETURN_CODE_NAMES,
    extract_auth_expired_code,
)
from src.live.tick_watchdog import TickWatchdog
from src.live.trading_guard import TradingGuard
from src.portfolio.models import NetOrderIntent
from tests.test_degraded_restart import _poll_driver
from tests.test_deploy_abort_keeps_position import _app as _headless_app
from tests.test_deploy_abort_keeps_position import _runner
from tests.test_portfolio_degraded_restart import SESSION, _Clock

LOGIN_ID = "TESTUSER"
CERT_MSG = "1038, ERROR: Cert Not Verified"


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
        self.order_failed_calls = []
        self.started = []
        self.skipped = []

    def notify(self, message, *, priority=False):
        self.notes.append((message, priority))

    def flush(self, timeout_s=5.0):
        return True

    def order_failed(self, *args, **kwargs):
        self.order_failed_calls.append((args, kwargs))

    def order_sent(self, *args, **kwargs):
        pass

    def degraded_restart_starting(self, **kwargs):
        self.started.append(kwargs)

    def degraded_restart_skipped(self, **kwargs):
        self.skipped.append(kwargs)

    def degraded_restart_recovered(self, **kwargs):
        pass


def _live_app(*, mode="auto"):
    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app.root = _Root()
    app._trading_mode = mode
    app._trading_guard = TradingGuard()
    app._trading_guard.reset()
    app._fill_poller = FillPoller(app._trading_guard, timeout=10.0)
    app._futures_account = "ACCT"
    app._logged_in = True
    app.login_user_var = _Var(LOGIN_ID)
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
    app._cert_1038_retried = False
    app._cert_1038_reverified = False
    return app


def _install_com(
    monkeypatch,
    *,
    oi=0,
    rights=0,
    order=("SEQ1", 0),
    cert=0,
    cancel=("OK", 0),
    cert_raises=False,
):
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

    def _read_cert(_user):
        if cert_raises:
            raise RuntimeError("cert boom")
        return cert

    monkeypatch.setattr(rb, "skO", SimpleNamespace(
        GetOpenInterestGW=lambda *a: oi,
        GetFutureRights=lambda *a: rights,
        SendFutureOrderCLR=lambda *a: order,
        ReadCertByID=_read_cert,
        SKOrderLib_Initialize=lambda: calls.append("SKOrderLib_Initialize") or 0,
        CancelOrderBySeqNo=lambda *a: cancel,
    ))
    monkeypatch.setattr(rb, "call_com", call_com)
    return calls


def _login_app(monkeypatch, *, cert_code=0, logged=None):
    logged = logged if logged is not None else []
    calls = []

    class _Center:
        def SKCenterLib_SetLogPath(self, _path):
            calls.append("SetLogPath")
            return 0

        def SKCenterLib_SetAuthority(self, _flag):
            calls.append("SetAuthority")
            return 0

        def SKCenterLib_LoginSetQuote(self, user, password, flag):
            calls.append("LoginSetQuote")
            return 0

        def SKCenterLib_GetReturnCodeMessage(self, code):
            return str(code)

    class _Quote:
        def SKQuoteLib_EnterMonitorLONG(self):
            calls.append("EnterMonitorLONG")
            return 0

        def SKQuoteLib_IsConnected(self):
            return 1

    class _Reply:
        def SKReplyLib_ConnectByID(self, user):
            calls.append("ConnectByID")
            return 0

        def SKReplyLib_IsConnectedByID(self, user):
            return 1

    class _Order:
        def SKOrderLib_Initialize(self):
            calls.append("SKOrderLib_Initialize")
            return 0

        def ReadCertByID(self, user):
            calls.append("ReadCertByID")
            return cert_code

        def GetUserAccount(self):
            calls.append("GetUserAccount")
            return "ACCT"

    monkeypatch.setattr(rb, "_log", lambda msg: logged.append(str(msg)))
    monkeypatch.setattr(rb, "_log_debug", lambda msg: logged.append(str(msg)))
    monkeypatch.setattr(rb, "skC", _Center())
    monkeypatch.setattr(rb, "skQ", _Quote())
    monkeypatch.setattr(rb, "skR", _Reply())
    monkeypatch.setattr(rb, "skO", _Order())
    monkeypatch.setattr(rb, "_com_available", True)
    monkeypatch.setattr(rb.os, "makedirs", lambda *_a, **_k: None)
    monkeypatch.setattr(
        rb, "call_com",
        lambda name, fn, *args, **kwargs: (calls.append(name), fn(*args, **kwargs))[1],
    )

    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app.root = _Root()
    app._settings = {}
    app._logged_in = False
    app._pending_api_fetch = False
    app.login_status_var = _Var("")
    app.login_user_var = _Var(LOGIN_ID)
    app.login_pass_var = _Var("pw")
    app.set_status = lambda *_a, **_k: None
    app._enable_buttons = lambda: None
    app.btn_login = SimpleNamespace(config=lambda *_a, **_k: None)
    app._adopt_link_machine = lambda: None
    app._start_reply_poller = lambda: None
    app._arm_reply_channel_watch = lambda *_a, **_k: None
    return app, calls, logged


def _intent():
    return NetOrderIntent(
        symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
        buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
    )


class _PortfolioBroker:
    def __init__(self, code=1038, message=CERT_MSG):
        self.orders = 0
        self.code = code
        self.message = message

    def place_order(self, *a):
        self.orders += 1
        return self.message, self.code


# ── detector ─────────────────────────────────────────────────────────


def test_1038_is_named_and_kept_out_of_auth_expired_codes():
    assert getattr(reply_watch, "CERT_NOT_VERIFIED_CODE", None) == 1038
    assert AUTH_EXPIRED_CODES == frozenset({507, 101, 1109})
    assert 1038 not in AUTH_EXPIRED_CODES
    assert SK_RETURN_CODE_NAMES[1038] == "SK_ERROR_CERT_NOT_VERIFIED"
    assert SK_RETURN_CODE_NAMES[2005] == "SK_WARNING_CERT_VERIFIED_ALREADY"
    assert getattr(reply_watch, "CERT_VERIFY_OK_CODES", None) == frozenset({0, 2005})
    succeeded = getattr(reply_watch, "cert_verify_succeeded")
    extract_cert = getattr(reply_watch, "extract_cert_not_verified_code")
    assert succeeded(0) is True
    assert succeeded(2005) is True
    assert succeeded(1038) is False
    assert extract_auth_expired_code(1038) is None
    assert extract_auth_expired_code(CERT_MSG) is None
    assert extract_cert(1038) == 1038
    assert extract_cert("1038") == 1038
    assert extract_cert(CERT_MSG) == 1038
    assert extract_cert("[1038] Cert Not Verified") == 1038
    assert extract_cert(0) is None
    assert extract_cert(507) is None


# ── 1. reconnect reconcile re-reads the cert ─────────────────────────


@pytest.mark.parametrize("cert_code", [0, 2005])
def test_reconnect_reconcile_reads_cert_not_initialize(monkeypatch, cert_code):
    """Simulated 3002 recovery lands on ``_on_machine_reconcile``."""
    calls = _install_com(monkeypatch, cert=cert_code)
    app = _live_app()
    logs = []
    monkeypatch.setattr(rb, "_log", logs.append)
    monkeypatch.setattr(rb, "_log_debug", logs.append)
    app._cert_1038_retried = True
    app._cert_1038_reverified = True
    app._on_machine_reconcile()
    assert "ReadCertByID" in calls
    assert "SKOrderLib_Initialize" not in calls
    assert calls.count("ReadCertByID") == 1
    assert app._cert_1038_retried is False
    assert app._cert_1038_reverified is False
    text = "\n".join(str(line) for line in logs)
    assert str(cert_code) in text
    assert LOGIN_ID not in text
    assert "cert verified" in text.lower() or "ReadCertByID" in text


def test_reconnect_reconcile_logs_failed_cert_code(monkeypatch):
    calls = _install_com(monkeypatch, cert=1038)
    app = _live_app()
    logs = []
    monkeypatch.setattr(rb, "_log", logs.append)
    app._on_machine_reconcile()
    assert "ReadCertByID" in calls
    assert "SKOrderLib_Initialize" not in calls
    text = "\n".join(str(line) for line in logs)
    assert "1038" in text
    assert "cert verified" not in text.lower()
    assert LOGIN_ID not in text
    assert app._auth_expired is False


# ── 2. startup logs the actual ReadCertByID code ─────────────────────


@pytest.mark.parametrize("cert_code,ok", [(0, True), (2005, True), (1038, False)])
def test_startup_login_logs_read_cert_return_code(monkeypatch, cert_code, ok):
    app, calls, logged = _login_app(monkeypatch, cert_code=cert_code)
    app._do_login(LOGIN_ID, "pw")
    assert "ReadCertByID" in calls
    text = "\n".join(logged)
    cert_lines = [line for line in logged if "ReadCertByID" in line]
    assert cert_lines, text
    assert any(str(cert_code) in line for line in cert_lines)
    assert LOGIN_ID not in text
    if ok:
        assert "cert verified" in text
    else:
        assert "cert verified" not in text


# ── 3 / 4. one reactive ReadCertByID, no immediate resend ────────────


def test_portfolio_1038_reads_cert_once_and_does_not_resend(monkeypatch):
    calls = _install_com(monkeypatch, cert=0)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    broker = _PortfolioBroker()
    seq = place_portfolio_net_order(
        _intent(), futures_account="ACCT", user_id=LOGIN_ID, max_net_lots=3,
        broker=broker, order_factory=type("O", (), {}), com_available=True,
    )
    assert seq is None
    assert broker.orders == 1
    assert calls.count("ReadCertByID") == 1
    assert "SKOrderLib_Initialize" not in calls
    assert app._auth_expired is False


def test_single_bot_1038_reads_cert_once_and_does_not_resend(monkeypatch):
    calls = _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=2005)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("SendFutureOrderCLR") == 1
    assert calls.count("ReadCertByID") == 1
    assert "SKOrderLib_Initialize" not in calls
    assert app._auth_expired is False


# ── 5. failed re-verify or second 1038 latches #484 restart ──────────


def test_failed_reactive_read_cert_latches_auth_expired(monkeypatch):
    calls = _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=1038)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("ReadCertByID") == 1
    assert calls.count("SendFutureOrderCLR") == 1
    assert app._auth_expired is True
    assert app._auth_expired_code == 1038


def test_reactive_read_cert_exception_latches_auth_expired(monkeypatch):
    calls = _install_com(
        monkeypatch, order=(CERT_MSG, 1038), cert_raises=True)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    assert app._send_real_order(1, "TM0000", "exit", 22000) is False
    assert calls.count("SendFutureOrderCLR") == 1
    assert app._auth_expired is True
    assert app._auth_expired_code == 1038


def test_second_1038_after_successful_reverify_latches(monkeypatch):
    calls = _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=0)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert app._auth_expired is False
    assert calls.count("ReadCertByID") == 1
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("ReadCertByID") == 1
    assert calls.count("SendFutureOrderCLR") == 2
    assert app._auth_expired is True
    assert app._auth_expired_code == 1038


def test_1038_latch_restarts_open_book_near_close_and_skips_flat(
        tmp_path, monkeypatch):
    clock = _Clock()
    clock.mins = 5
    policy = clock.policy()
    _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=1038)

    holding_runner = _runner(tmp_path / "held", "auto")
    holding, _discord = _headless_app(
        monkeypatch, holding_runner, "auto")
    holding.login_user_var = _Var(LOGIN_ID)
    holding._futures_account = "ACCT"
    holding._logged_in = True
    holding._account_monitor = AccountMonitor()
    holding._live_log_msg = lambda *a, **k: None
    holding_driver = _poll_driver(
        tmp_path / "held", holding, monkeypatch, mode="auto", size=1,
        confirmed=True)
    holding._send_real_order = rb.BacktestApp._send_real_order.__get__(
        holding, rb.BacktestApp)
    assert holding._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert holding._auth_expired is True
    assert holding._auth_expired_code == 1038
    holding._last_fresh_tick_at = 1_700_000_100.0
    holding._link_host = SimpleNamespace(
        snapshot=lambda: {"degraded": False, "reply": "ready"})
    holding_driver._restart_policy = policy
    holding_driver._poll_once()
    assert holding_driver._pending_restart_cmd is not None
    assert holding._trading_guard.halted is False

    flat_runner = _runner(tmp_path / "flat", "auto")
    flat_runner.broker.position_size = 0
    flat_runner.broker.position_side = None
    flat, _discord = _headless_app(monkeypatch, flat_runner, "auto")
    flat.login_user_var = _Var(LOGIN_ID)
    flat._futures_account = "ACCT"
    flat._logged_in = True
    flat._account_monitor = AccountMonitor()
    flat._live_log_msg = lambda *a, **k: None
    flat_driver = _poll_driver(
        tmp_path / "flat", flat, monkeypatch, mode="auto", size=0,
        confirmed=False)
    flat._send_real_order = rb.BacktestApp._send_real_order.__get__(
        flat, rb.BacktestApp)
    assert flat._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert flat._auth_expired is True
    flat._last_fresh_tick_at = 1_700_000_100.0
    flat._link_host = SimpleNamespace(
        snapshot=lambda: {"degraded": False, "reply": "ready"})
    flat_driver._restart_policy = clock.policy()
    flat_driver._poll_once()
    assert flat_driver._pending_restart_cmd is None
    assert flat._trading_guard.halted is True


def test_1038_policy_near_close_matches_484(tmp_path, monkeypatch):
    _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=0)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert app._auth_expired is True
    assert app._auth_expired_code == 1038

    clock = _Clock()
    clock.mins = 5
    policy = clock.policy()
    holding = SimpleNamespace(
        _auth_expired=app._auth_expired,
        _auth_expired_code=app._auth_expired_code,
        _link_host=SimpleNamespace(snapshot=lambda: {"degraded": False}),
        _last_fresh_tick_at=clock.now,
        _trading_mode="auto",
        _trading_guard=SimpleNamespace(
            fill_pending=False, real_entry_confirmed=True, halted=False),
        _fill_poller=SimpleNamespace(active=False),
        _exit_fill_retry_ctx=None,
        _live_runner=SimpleNamespace(
            symbol="TMF00",
            broker=SimpleNamespace(
                position_size=1, position_side=SimpleNamespace(value="LONG")),
        ),
        _tick_watchdog=SimpleNamespace(order_symbol="TM0000"),
        _portfolio_coord=None,
    )
    decision = policy.observe_app(holding, bot_dir=str(tmp_path / "held"))
    assert isinstance(decision, dr.RestartDecision)

    holding._live_runner.broker.position_size = 0
    holding._live_runner.broker.position_side = None
    skipped = policy.observe_app(holding, bot_dir=str(tmp_path / "flat"))
    assert isinstance(skipped, dr.AlertOnly)
    assert skipped.reason == "near_close_flat"
    assert SESSION


# ── 6. one reactive retry per reconnect episode ──────────────────────


def test_reactive_read_cert_once_per_reconnect_episode(monkeypatch):
    calls = _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=0)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)

    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("ReadCertByID") == 1
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("ReadCertByID") == 1
    assert app._auth_expired is True

    app._auth_expired = False
    app._auth_expired_code = None
    app._on_machine_reconcile()
    assert calls.count("ReadCertByID") == 2
    assert app._cert_1038_retried is False

    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("ReadCertByID") == 3
    assert app._auth_expired is False


# ── 7. cancel failures are not silent ────────────────────────────────


@pytest.mark.parametrize("code,msg", [
    (507, "507, 驗證逾時，請重新登入。"),
    (1038, CERT_MSG),
])
def test_cancel_order_routes_auth_and_cert_codes(monkeypatch, code, msg):
    calls = _install_com(monkeypatch, cancel=(msg, code), cert=0)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    assert app._cancel_resting_order_by_seq("SEQ1") is False
    assert "CancelOrderBySeqNo" in calls
    if code == 507:
        assert app._auth_expired is True
        assert app._auth_expired_code == 507
        assert "ReadCertByID" not in calls
    else:
        assert calls.count("ReadCertByID") == 1
        assert app._auth_expired is False
        assert app._cancel_resting_order_by_seq("SEQ1") is False
        assert calls.count("ReadCertByID") == 1
        assert app._auth_expired is True
        assert app._auth_expired_code == 1038


# ── 8. 1038 recovery still requires a successful Order.log sign ───────


def test_1038_recovery_sign_failure_does_not_log_recovered(tmp_path, monkeypatch):
    """ReadCertByID 0/2005 is not recovery when Order.log shows a failed sign."""
    import os
    from src.live import skcom_sign_log

    day = "20261223"
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    monkeypatch.setattr(skcom_sign_log, "capital_log_dir", lambda: log_dir)
    monkeypatch.setattr(skcom_sign_log, "log_day", lambda now=None: day)

    calls = _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=0)
    app = _live_app()
    logs = []
    discord = _Discord()
    monkeypatch.setattr(rb, "_log", logs.append)
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_app", app)

    original = rb.skO.ReadCertByID

    def _read_cert(user):
        path = os.path.join(log_dir, f"{day}_Order.log")
        with open(path, "ab") as fh:
            fh.write("OrderSendSign result JSON data error\n".encode("cp950"))
        return original(user)

    rb.skO.ReadCertByID = _read_cert

    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("SendFutureOrderCLR") == 1
    text = "\n".join(str(line) for line in logs)
    assert "1038 recovered" not in text
    assert app._cert_1038_retried is True
    assert app._cert_1038_reverified is False
    assert app._auth_expired is False
    assert app._cert_sign_failed is True
    notes = [msg for msg, priority in discord.notes if priority]
    assert notes
    assert LOGIN_ID not in text

    # Subsequent 1038 keeps master's restart latch.
    assert app._send_real_order(1, "TM0000", "exit", 22000) is False
    assert app._auth_expired is True
    assert app._auth_expired_code == 1038


def test_1038_read_cert_failure_keeps_master_path(monkeypatch):
    calls = _install_com(monkeypatch, order=(CERT_MSG, 1038), cert=1038)
    app = _live_app()
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    logs = []
    monkeypatch.setattr(rb, "_log", logs.append)
    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert calls.count("ReadCertByID") == 1
    assert app._auth_expired is True
    assert app._auth_expired_code == 1038
    assert getattr(app, "_cert_sign_failed", False) is False
    assert "1038 recovered" not in "\n".join(str(line) for line in logs)
