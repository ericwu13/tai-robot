"""SKCOM Order.log signing gate and token-renewal watch (issue #495 Option A).

Trust signing only when the Order.log lines appended after ReadCertByID
end with ``OrderSendSign result: 驗章成功``. A failed sign turns on an
entries-only gate. Missing or unreadable logs keep master behaviour.
Exits are never blocked.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

import pytest

import run_backtest as rb
from scripts.run_portfolio import place_portfolio_net_order
from src.live.degraded_restart import holding_open_position
from src.live.fill_poller import FillPoller
from src.live.tick_watchdog import TickWatchdog
from src.live.trading_guard import TradingGuard
from src.portfolio.models import NetOrderIntent
from tests.test_portfolio_live_fills import _Broker, _Order
from tests.test_skcom_cert_recovery import (
    LOGIN_ID,
    _Discord,
    _Var,
    _install_com,
    _live_app,
    _login_app,
)

DAY = "20261223"
SIGN_OK = "OrderSendSign result: 驗章成功"
SIGN_JSON_ERROR = "OrderSendSign result JSON data error"
SIGN_WRONG = "OrderSendSign result: 簽章成功"


def _sign_log():
    from src.live import skcom_sign_log
    return skcom_sign_log


def _write_cp950(path, text: str) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "ab") as fh:
        fh.write(text.encode("cp950"))


def _order_path(log_dir: str, day: str = DAY) -> str:
    return os.path.join(log_dir, f"{day}_Order.log")


def _center_path(log_dir: str, day: str = DAY) -> str:
    return os.path.join(log_dir, f"{day}_Center.log")


class _AfterRoot:
    def __init__(self):
        self.pending = []

    def after(self, ms, fn, *args):
        self.pending.append((ms, fn, args))
        return len(self.pending)

    def after_cancel(self, _token):
        return None

    def run_sign_rereads(self):
        kept = []
        ran = 0
        for ms, fn, args in self.pending:
            if ms == 500:
                fn(*args)
                ran += 1
            else:
                kept.append((ms, fn, args))
        self.pending = kept
        return ran


def _patch_logs(monkeypatch, log_dir: str, day: str = DAY) -> None:
    mod = _sign_log()
    monkeypatch.setattr(mod, "capital_log_dir", lambda: log_dir)
    monkeypatch.setattr(mod, "log_day", lambda now=None: day)
    monkeypatch.setattr(rb, "_skcom_sign_log_dir", lambda: log_dir, raising=False)


def _ready_live_app(*, mode="semi_auto"):
    app = _live_app(mode=mode)
    app._fill_tracker = SimpleNamespace(register_order=lambda *_a, **_k: None)
    app._active_strategy_name = lambda: "Probe"
    app._get_signed_position = lambda: 0
    app._shared_book_reason = lambda: ""
    return app


def _login_with_sign(monkeypatch, log_dir, appended: str | None, *,
                     cert_code=0, root=None):
    app, calls, logged = _login_app(monkeypatch, cert_code=cert_code)
    if root is not None:
        app.root = root
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    _patch_logs(monkeypatch, log_dir)

    order_cls = type(rb.skO)

    class _OrderWithLog(order_cls):
        def ReadCertByID(self, user):
            if appended is not None:
                _write_cp950(_order_path(log_dir), appended)
            return super().ReadCertByID(user)

    monkeypatch.setattr(rb, "skO", _OrderWithLog())
    return app, calls, logged, discord


def _priority_notes(discord: _Discord) -> list[str]:
    return [msg for msg, priority in discord.notes if priority]


def _intent(*, current: int, target: int, reducing: bool, reason: str = ""):
    delta = target - current
    return NetOrderIntent(
        symbol="TMF00",
        current_net_qty=current,
        target_net_qty=target,
        delta_qty=delta,
        buy_sell="BUY" if delta > 0 else "SELL",
        qty=abs(delta),
        is_risk_reducing=reducing,
        price_hint=41000,
        reason=reason,
    )


# ── helper: offsets, complete lines, sign_result ─────────────────────


def test_capital_log_dir_matches_project_root():
    from src.paths import project_root
    assert _sign_log().capital_log_dir() == os.path.join(
        project_root(), "CapitalLog_Backtest")


def test_snapshot_offsets_missing_file_is_zero(tmp_path):
    order_off, center_off = _sign_log().snapshot_offsets(str(tmp_path), DAY)
    assert order_off == 0
    assert center_off == 0


def test_read_appended_keeps_partial_line_for_next_read(tmp_path):
    path = str(tmp_path / "partial_Order.log")
    first = "OrderSendSign result: 驗章成功\npartial-without-newline"
    _write_cp950(path, first)
    lines, offset = _sign_log().read_appended(path, 0)
    assert lines == [SIGN_OK]
    with open(path, "ab") as fh:
        fh.write(" still-partial".encode("cp950"))
        fh.write("\n".encode("cp950"))
    lines2, offset2 = _sign_log().read_appended(path, offset)
    assert lines2 == ["partial-without-newline still-partial"]
    assert offset2 > offset


def test_read_appended_resets_when_file_shrinks(tmp_path):
    path = str(tmp_path / "shrink_Order.log")
    _write_cp950(path, SIGN_OK + "\n" + SIGN_JSON_ERROR + "\n")
    _lines, offset = _sign_log().read_appended(path, 0)
    os.remove(path)
    _write_cp950(path, SIGN_OK + "\n")
    lines, new_offset = _sign_log().read_appended(path, offset)
    assert lines == [SIGN_OK]
    assert new_offset == os.path.getsize(path)


def test_sign_result_ok_failed_unknown_and_last_outcome_wins():
    sign_result = _sign_log().sign_result
    assert sign_result([SIGN_OK]) == "ok"
    assert sign_result(["14:57:50 " + SIGN_OK]) == "ok"
    assert sign_result([SIGN_JSON_ERROR]) == "failed"
    assert sign_result([SIGN_WRONG]) == "failed"
    assert sign_result(["no sign here"]) == "unknown"
    assert sign_result([SIGN_JSON_ERROR, SIGN_OK]) == "ok"
    assert sign_result([SIGN_OK, SIGN_JSON_ERROR]) == "failed"
    assert sign_result([SIGN_OK, "OrderSendSign result: 驗章失敗"]) == "failed"


# ── 1. startup JSON data error ───────────────────────────────────────


def test_startup_sign_json_error_blocks_entries_and_alerts(tmp_path, monkeypatch):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    app, _calls, logged, discord = _login_with_sign(
        monkeypatch, log_dir, SIGN_JSON_ERROR + "\n")
    app._do_login(LOGIN_ID, "pw")
    text = "\n".join(logged)
    assert "cert verified" not in text
    assert "signing failed (Order.log)" in text
    assert app._cert_sign_failed is True
    assert getattr(app, "_auth_expired", False) is False
    notes = _priority_notes(discord)
    assert len(notes) == 1
    assert "signing failed" in notes[0]
    assert "open real position:" in notes[0]
    assert LOGIN_ID not in text
    assert LOGIN_ID not in notes[0]


def test_startup_sign_fail_alert_waits_until_discord_exists(tmp_path, monkeypatch):
    """Headless login verifies the cert before deploy installs Discord."""
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    app, _calls, logged, _discord = _login_with_sign(
        monkeypatch, log_dir, SIGN_JSON_ERROR + "\n")
    monkeypatch.setattr(rb, "_discord", None)
    app._live_runner = None
    app._do_login(LOGIN_ID, "pw")
    assert app._cert_sign_failed is True
    assert getattr(app, "_cert_sign_failed_alerted", False) is False
    assert rb._discord is None
    assert "signing failed (Order.log)" in "\n".join(logged)
    assert "open real position:" not in "\n".join(logged)

    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    app._live_runner = SimpleNamespace(
        broker=SimpleNamespace(position_size=1),
    )
    app._portfolio_coord = None
    app._trading_guard = TradingGuard()
    app._fill_poller = FillPoller(app._trading_guard, timeout=10.0)
    assert holding_open_position(app) is True

    app._flush_cert_sign_failed_alert()
    notes = _priority_notes(discord)
    assert len(notes) == 1
    assert "signing failed" in notes[0]
    assert "open real position: yes" in notes[0]
    assert app._cert_sign_failed_alerted is True

    app._check_skcom_sign_health()
    app._flush_cert_sign_failed_alert()
    app._activate_cert_sign_gate("startup")
    assert len(_priority_notes(discord)) == 1


# ── 2. startup 驗章成功 ──────────────────────────────────────────────


def test_startup_sign_ok_keeps_master_logs_and_no_gate(tmp_path, monkeypatch):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    app, _calls, logged, discord = _login_with_sign(
        monkeypatch, log_dir, SIGN_OK + "\n")
    app._do_login(LOGIN_ID, "pw")
    text = "\n".join(logged)
    assert "cert verified" in text
    assert getattr(app, "_cert_sign_failed", False) is False
    assert _priority_notes(discord) == []
    assert app._last_sign_result == "ok"


# ── 3. missing log dir / non-Windows ─────────────────────────────────


def test_missing_log_dir_keeps_master_behavior(tmp_path, monkeypatch):
    missing = str(tmp_path / "no_such_CapitalLog_Backtest")
    app, _calls, logged, discord = _login_with_sign(
        monkeypatch, missing, None)
    app._do_login(LOGIN_ID, "pw")
    text = "\n".join(logged)
    assert "cert verified" in text
    assert getattr(app, "_cert_sign_failed", False) is False
    assert _priority_notes(discord) == []


def test_non_windows_without_logs_keeps_master_behavior(monkeypatch):
    app, _calls, logged = _login_app(monkeypatch, cert_code=0)
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(sys, "platform", "linux")
    app._do_login(LOGIN_ID, "pw")
    text = "\n".join(logged)
    assert "cert verified" in text
    assert getattr(app, "_cert_sign_failed", False) is False
    assert _priority_notes(discord) == []


# ── 4. pre-offset failure lines ignored ──────────────────────────────


def test_pre_offset_failure_lines_are_ignored(tmp_path, monkeypatch):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    _write_cp950(_order_path(log_dir), SIGN_JSON_ERROR + "\n")
    app, _calls, logged, discord = _login_with_sign(
        monkeypatch, log_dir, SIGN_OK + "\n")
    app._do_login(LOGIN_ID, "pw")
    text = "\n".join(logged)
    assert "cert verified" in text
    assert getattr(app, "_cert_sign_failed", False) is False
    assert _priority_notes(discord) == []


# ── 5. late-flushed result via after(500) ────────────────────────────


def test_late_flushed_sign_failure_picked_up_by_after(tmp_path, monkeypatch):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    # File exists, but the sign line is flushed only after ReadCertByID.
    open(_order_path(log_dir), "ab").close()
    root = _AfterRoot()
    app, _calls, logged, discord = _login_with_sign(
        monkeypatch, log_dir, None, root=root)
    app._do_login(LOGIN_ID, "pw")
    assert getattr(app, "_cert_sign_failed", False) is False
    assert "cert verified" not in "\n".join(logged)
    _write_cp950(_order_path(log_dir), SIGN_JSON_ERROR + "\n")
    assert root.run_sign_rereads() >= 1
    assert app._cert_sign_failed is True
    assert getattr(app, "_auth_expired", False) is False
    notes = _priority_notes(discord)
    assert len(notes) == 1
    text = "\n".join(logged)
    assert "signing failed (Order.log)" in text
    assert "cert verified" not in text


def test_stale_after_callback_does_not_clobber_newer_verify(tmp_path, monkeypatch):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    open(_order_path(log_dir), "ab").close()
    root = _AfterRoot()
    _install_com(monkeypatch, cert=0)
    app = _ready_live_app()
    app.root = root
    logs = []
    monkeypatch.setattr(rb, "_log", logs.append)
    monkeypatch.setattr(rb, "_discord", _Discord())
    _patch_logs(monkeypatch, log_dir)

    reads = {"n": 0}

    def _read_cert(_user):
        reads["n"] += 1
        if reads["n"] == 1:
            return 0
        _write_cp950(_order_path(log_dir), SIGN_OK + "\n")
        return 0

    monkeypatch.setattr(rb, "skO", SimpleNamespace(
        ReadCertByID=_read_cert,
        SKOrderLib_Initialize=lambda: 0,
        GetOpenInterestGW=lambda *a: 0,
        GetFutureRights=lambda *a: 0,
        SendFutureOrderCLR=lambda *a: ("SEQ1", 0),
        CancelOrderBySeqNo=lambda *a: ("OK", 0),
    ))
    monkeypatch.setattr(
        rb, "call_com",
        lambda name, fn, *args, **kwargs: fn(*args, **kwargs),
    )

    assert app._verify_order_cert("startup", LOGIN_ID) is True
    stale = [(ms, fn, args) for ms, fn, args in root.pending if ms == 500]
    assert stale
    assert app._verify_order_cert("reconnect", LOGIN_ID) is True
    assert app._last_sign_result == "ok"
    _write_cp950(_order_path(log_dir), SIGN_JSON_ERROR + "\n")
    for _ms, fn, args in stale:
        fn(*args)
    assert getattr(app, "_cert_sign_failed", False) is False
    assert app._last_sign_result == "ok"


# ── 7. single-bot entries blocked, exits pass ────────────────────────


def test_single_bot_gate_blocks_entry_and_allows_exits(monkeypatch):
    calls = _install_com(monkeypatch, order=("SEQ1", 0), cert=0)
    app = _ready_live_app()
    app._cert_sign_failed = True
    decisions = []
    app._log_order_decision = lambda kind, reason: decisions.append((kind, reason))
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_app", app)
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)

    assert app._send_real_order(0, "TM0000", "entry", 22000, new_close=0) is False
    assert "SendFutureOrderCLR" not in calls
    assert ("REAL_ORDER_BLOCKED", "SKCOM signing failed") in decisions

    assert app._send_real_order(1, "TM0000", "exit", 22000) is True
    assert app._send_real_order(
        1, "TM0000", "exit", 22000, exit_type="force_close") is True
    assert app._send_real_order(
        1, "TM0000", "exit", 22000, new_close=1) is True
    assert calls.count("SendFutureOrderCLR") == 3
    assert getattr(app, "_auth_expired", False) is False


# ── 8 / 9. portfolio gate ────────────────────────────────────────────


def _portfolio_send(app, intent, broker, notes):
    return place_portfolio_net_order(
        intent, futures_account="ACCT", user_id=LOGIN_ID, max_net_lots=3,
        broker=broker, order_factory=_Order, com_available=True,
        on_decline=lambda key, detail: notes.append((key, detail)),
    )


def test_portfolio_gate_declines_entries_and_scale_in(monkeypatch):
    app = _ready_live_app()
    app._cert_sign_failed = True
    monkeypatch.setattr(rb, "_app", app)
    logs = []
    monkeypatch.setattr(rb, "_log", logs.append)
    broker = _Broker()
    notes = []

    seq = _portfolio_send(app, _intent(current=0, target=1, reducing=False),
                          broker, notes)
    assert seq is None
    assert broker.order is None
    assert notes[-1][0] == "cert_sign_failed"
    assert any("SKCOM signing failed" in line for line in logs)

    notes.clear()
    seq = _portfolio_send(app, _intent(current=1, target=2, reducing=False),
                          broker, notes)
    assert seq is None
    assert broker.order is None
    assert notes[-1][0] == "cert_sign_failed"


def test_portfolio_gate_allows_reduce_flatten_reverse_and_stop(monkeypatch):
    app = _ready_live_app()
    app._cert_sign_failed = True
    monkeypatch.setattr(rb, "_app", app)
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)

    cases = [
        _intent(current=2, target=1, reducing=True),
        _intent(current=1, target=0, reducing=True),
        _intent(current=1, target=0, reducing=True,
                reason="bar: close before reverse"),
        _intent(current=-2, target=0, reducing=True,
                reason="coordinator_stop_flatten"),
    ]
    for intent in cases:
        broker = _Broker()
        notes = []
        seq = _portfolio_send(app, intent, broker, notes)
        assert seq == "SEQ-SENT", intent
        assert broker.order is not None
        assert notes == []


def test_portfolio_reversal_sends_close_then_blocks_open(monkeypatch):
    app = _ready_live_app()
    app._cert_sign_failed = True
    monkeypatch.setattr(rb, "_app", app)
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)

    close = _intent(current=1, target=0, reducing=True,
                    reason="bar: close before reverse")
    broker = _Broker()
    notes = []
    assert _portfolio_send(app, close, broker, notes) == "SEQ-SENT"
    assert broker.order is not None

    open_leg = _intent(current=0, target=-1, reducing=False)
    broker2 = _Broker()
    notes2 = []
    assert _portfolio_send(app, open_leg, broker2, notes2) is None
    assert broker2.order is None
    assert notes2[-1][0] == "cert_sign_failed"


# ── 10. re-check rate limit and recovery ─────────────────────────────


def test_sign_recheck_rate_limited_and_ok_clears_gate(tmp_path, monkeypatch):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    calls = _install_com(monkeypatch, cert=0)
    app = _ready_live_app()
    discord = _Discord()
    logs = []
    monkeypatch.setattr(rb, "_log", logs.append)
    monkeypatch.setattr(rb, "_log_debug", logs.append)
    monkeypatch.setattr(rb, "_discord", discord)
    _patch_logs(monkeypatch, log_dir)

    clock = {"t": 1_000.0}
    monkeypatch.setattr(rb.time, "monotonic", lambda: clock["t"])

    app._cert_sign_failed = True
    app._cert_sign_failed_alerted = True
    app._token_renewal_failed_alerted = True
    app._last_sign_recheck_mono = clock["t"]

    reads = {"n": 0}
    original = rb.skO.ReadCertByID

    def _read_cert(user):
        reads["n"] += 1
        _write_cp950(_order_path(log_dir), SIGN_OK + "\n")
        return original(user)

    rb.skO.ReadCertByID = _read_cert

    app._check_skcom_sign_health()
    assert reads["n"] == 0
    clock["t"] += 299
    app._check_skcom_sign_health()
    assert reads["n"] == 0
    clock["t"] += 2
    app._check_skcom_sign_health()
    assert reads["n"] == 1
    assert app._cert_sign_failed is False
    notes = [msg for msg, _p in discord.notes]
    recoveries = [msg for msg in notes if "signing recovered" in msg]
    assert len(recoveries) == 1
    app._check_skcom_sign_health()
    recoveries = [msg for msg, _p in discord.notes if "signing recovered" in msg]
    assert len(recoveries) == 1
    assert calls.count("ReadCertByID") >= 1


# ── 11. token-renewal watch ──────────────────────────────────────────


def test_token_watch_alerts_once_clears_on_ok_and_rolls_date(tmp_path, monkeypatch):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    day = {"d": DAY}
    mod = _sign_log()
    monkeypatch.setattr(mod, "capital_log_dir", lambda: log_dir)
    monkeypatch.setattr(mod, "log_day", lambda now=None: day["d"])

    _install_com(monkeypatch, cert=0)
    app = _ready_live_app()
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)
    monkeypatch.setattr(rb, "_log_debug", lambda *_a, **_k: None)

    historical = "AutoUpdate Token Failed historical\n"
    _write_cp950(_center_path(log_dir), historical)
    app._check_skcom_sign_health()
    assert _priority_notes(discord) == []

    _write_cp950(_center_path(log_dir), "AutoUpdate Token Failed\n")
    _write_cp950(_center_path(log_dir), "AutoUpdate Token Failed again\n")
    app._check_skcom_sign_health()
    notes = _priority_notes(discord)
    assert len(notes) == 1
    app._check_skcom_sign_health()
    assert len(_priority_notes(discord)) == 1

    original = rb.skO.ReadCertByID

    def _read_cert_ok(user):
        _write_cp950(_order_path(log_dir, day["d"]), SIGN_OK + "\n")
        return original(user)

    rb.skO.ReadCertByID = _read_cert_ok
    app.login_user_var = _Var(LOGIN_ID)
    assert app._verify_order_cert("sign_recheck", LOGIN_ID) is True
    assert app._last_sign_result == "ok"

    _write_cp950(
        _order_path(log_dir),
        "RequestPasswordUpdateToken result JSON data error\n",
    )
    app._check_skcom_sign_health()
    assert len(_priority_notes(discord)) == 2

    # Date rollover: finish the old day's tail, then read the new day from 0.
    _write_cp950(_center_path(log_dir, DAY), "AutoUpdate Token Failed old-tail\n")
    day["d"] = "20261224"
    _write_cp950(_center_path(log_dir, "20261224"), "AutoUpdate Token Failed new-day\n")
    # Clear latch with an ok sign so the new failure can alert once.
    app._verify_order_cert("reconnect", LOGIN_ID)
    assert app._last_sign_result == "ok"
    before = len(_priority_notes(discord))
    app._check_skcom_sign_health()
    assert len(_priority_notes(discord)) == before + 1


# ── 12. priority alert names the open real position ──────────────────


@pytest.mark.parametrize("held,label", [(True, "yes"), (False, "no")])
def test_priority_alert_includes_open_real_position(tmp_path, monkeypatch, held, label):
    log_dir = str(tmp_path / "CapitalLog_Backtest")
    os.makedirs(log_dir)
    app, _calls, logged, discord = _login_with_sign(
        monkeypatch, log_dir, SIGN_JSON_ERROR + "\n")
    app._live_runner = SimpleNamespace(
        broker=SimpleNamespace(position_size=1 if held else 0),
    )
    app._portfolio_coord = None
    app._trading_guard = TradingGuard()
    app._fill_poller = FillPoller(app._trading_guard, timeout=10.0)
    assert holding_open_position(app) is held
    app._do_login(LOGIN_ID, "pw")
    notes = _priority_notes(discord)
    assert len(notes) == 1
    assert f"open real position: {label}" in notes[0]
    assert LOGIN_ID not in notes[0]
    assert "cert verified" not in "\n".join(logged)


def test_watchdog_calls_sign_health_without_raising(monkeypatch):
    app = _ready_live_app()
    app._tick_watchdog = TickWatchdog()
    app._tick_watchdog.on_tick()
    app._live_tick_active = False
    called = []
    app._check_skcom_sign_health = lambda: called.append(1)
    monkeypatch.setattr(rb, "_log_debug", lambda *_a, **_k: None)
    app._check_tick_watchdog()
    assert called == [1]
