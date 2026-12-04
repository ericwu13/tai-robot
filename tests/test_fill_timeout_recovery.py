"""Issue #421: recover a fill-timeout halt from that order's own late fill.

One rule. A downgrade back to the mode it left, and the guard halt that
same timeout set, happen only when that order's own exact-seq OnNewData
D row arrives while the bot is still in the downgrade and, when the
timeout halted the guard, the bot's own ledger is at the expected
target. A normal (non-halted) timeout is unchanged.

Tests 1 and 2 fail on #417 (02d59b13): a shared-book timeout stays halted.
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone

import run_backtest as rb
from src.backtest.broker import BrokerContext, OrderSide, SimulatedBroker
from src.live.discord_notify import DiscordNotifier
from src.live.fill_report import RealFillTracker
from src.live.position_log import PositionLedger
from tests.test_fill_report import make_deal_row, make_row
from tests.test_fill_timeout_restore import SEQ, _make_app, _timeout

OTHER = "2315623893000"
_TZ = timezone(timedelta(hours=8))
# Friday 04:58, still inside the night close window (closes 05:00).
AT_0458 = datetime(2026, 7, 10, 4, 58, tzinfo=_TZ)


def _capture(monkeypatch):
    sent = []
    note = DiscordNotifier("token", "999", bot_name="B", symbol="TMF00")

    def _send(content, channel_id="", **kwargs):
        sent.append((content, kwargs))

    note._send = _send
    monkeypatch.setattr(rb, "_discord", note)
    return sent


def _prepare(monkeypatch, tmp_path, *, mode="auto"):
    app = _make_app(monkeypatch, mode=mode)
    sent = _capture(monkeypatch)
    app._position_ledger = PositionLedger(str(tmp_path), bot_id="recover")
    app._orders = []
    app._send_real_order = lambda *a, **k: app._orders.append((a, k)) or False

    def _no_clear_halt():
        raise AssertionError("recovery must not call clear_halt()")

    app._trading_guard.clear_halt = _no_clear_halt
    return app, sent


def _own_long(ledger):
    ledger.register_order("prior-entry", "entry", 0, 1, "TM0000")
    rec = ledger.record_fill(
        "prior-entry", 40000, source="deal", oi_generation=1, qty=1)
    assert rec is not None and ledger.position == 1


def _track(app, seq, action, *, side, bar_index=1, price=39626):
    app._fill_tracker.register_order(seq, action, bar_index, price)
    ledger = app._position_ledger
    if ledger is not None:
        ledger.register_order(seq, action, side, 1, "TM0000")


def _shared_timeout(app, action, seq, position):
    app._trading_mode = "auto"
    app._live_runner.trading_mode = "auto"
    app._trading_guard.on_fill_pending(action)
    app._fill_poller.start(
        action, position, com_available=True, order_seq=seq, shared_book=True)
    app._on_fill_timeout()


def _deal(app, seq, price=39626, qty="1"):
    app._on_new_data(make_deal_row(seq=seq, price=f"{int(price)}.000000", qty=str(qty)))


def _open_sim(app, price=40175):
    broker = SimulatedBroker(point_value=10)
    broker.trade_source = "paper"
    BrokerContext(broker).entry("Long", OrderSide.LONG, qty=1)
    broker.on_bar_close(1, price, "2026-12-03 21:00")
    assert broker.position_size == 1 and broker.entry_bar_index == 1
    app._live_runner.broker = broker
    return broker


def _exit_timed_out(monkeypatch, tmp_path):
    app, sent = _prepare(monkeypatch, tmp_path)
    _own_long(app._position_ledger)
    app._trading_guard.on_entry_sent()
    _track(app, SEQ, "exit", side=1)
    _shared_timeout(app, "exit", SEQ, position=1)
    assert app._trading_guard.halted is True
    assert app._trading_guard.real_entry_confirmed is False
    assert app._trading_mode == "semi_auto"
    app._live_runner.broker.trade_source = "paper"
    return app, sent


def _assert_recovered(app, sent, action, seq, own, *, entry_confirmed):
    assert app._trading_mode == "auto"
    assert app._live_runner.trading_mode == "auto"
    assert app._live_runner.broker.trade_source == "real"
    assert app._trading_guard.halted is False
    assert app._trading_guard.halt_reason == ""
    assert app._trading_guard.real_entry_confirmed is entry_confirmed
    assert app._fill_timeout_restore_marker is None
    text = f"{action} seq={seq} own={own} → auto, halt cleared"
    assert ("FILL_TIMEOUT_RECOVERED", text) in app._decisions
    assert any(line == f"FILL TIMEOUT RECOVERED: {text}" for line in app._logs)
    assert any(
        kw.get("priority") is True and "halt cleared" in body and seq in body
        for body, kw in sent)
    assert None in app._saves
    assert app._orders == []


def _assert_refused(app, sent, action, seq, why):
    assert app._trading_guard.halted is True
    assert app._trading_mode == "semi_auto"
    assert app._live_runner.trading_mode == "semi_auto"
    assert ("FILL_TIMEOUT_RECOVERY_REFUSED", f"{action} seq={seq} {why}") in app._decisions
    assert any(line == f"FILL TIMEOUT RECOVERY REFUSED: {why}" for line in app._logs)
    assert any(kw.get("priority") is True and why in body for body, kw in sent)
    assert not any(a == "FILL_TIMEOUT_RECOVERED" for a, _r in app._decisions)
    assert app._orders == []


# 1. Recover on exit (shared book). Fails on #417.


def test_recover_on_shared_book_exit(monkeypatch, tmp_path):
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    _deal(app, SEQ)
    _assert_recovered(app, sent, "exit", SEQ, 0, entry_confirmed=False)
    guard = app._trading_guard
    assert guard.decide("auto", "TRADE_CLOSE", "LONG")[0] == guard.SKIP_EXIT
    assert guard.decide("auto", "ENTRY_FILL", "LONG")[0] == guard.SEND_ENTRY
    assert app._position_ledger.position == 0


# 2. Recover on entry (shared book). Fails on #417.


def test_recover_on_shared_book_entry(monkeypatch, tmp_path):
    app, sent = _prepare(monkeypatch, tmp_path)
    _track(app, SEQ, "entry", side=0, price=40175)
    broker = _open_sim(app, 40175)
    before = app._position_ledger.position
    _shared_timeout(app, "entry", SEQ, position=0)
    assert app._trading_guard.halted is True
    assert app._trading_mode == "semi_auto"
    broker.trade_source = "paper"
    _deal(app, SEQ, price=40175)
    _assert_recovered(app, sent, "entry", SEQ, before + 1, entry_confirmed=True)
    assert app._position_ledger.position == before + 1
    assert broker.real_entry_price == 40175
    assert app._trading_guard.decide("auto", "TRADE_CLOSE", "LONG")[0] == (
        app._trading_guard.SEND_EXIT)


# 3. Qty mismatch stays halted.


def test_qty_mismatch_stays_halted(monkeypatch, tmp_path):
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    _deal(app, SEQ, qty="2")
    _assert_refused(app, sent, "exit", SEQ, "qty != 1")


# 4. Target mismatch, or the ledger missing, stays halted.


def test_target_mismatch_or_missing_ledger_stays_halted(monkeypatch, tmp_path):
    app, sent = _prepare(monkeypatch, tmp_path)
    _track(app, SEQ, "exit", side=1)
    _shared_timeout(app, "exit", SEQ, position=0)
    _deal(app, SEQ)
    assert app._position_ledger.position == -1
    _assert_refused(app, sent, "exit", SEQ, "own position is not the target")

    missing, sent_missing = _prepare(monkeypatch, tmp_path / "missing")
    _own_long(missing._position_ledger)
    _track(missing, SEQ, "exit", side=1)
    _shared_timeout(missing, "exit", SEQ, position=1)
    missing._position_ledger = None
    _deal(missing, SEQ)
    _assert_refused(
        missing, sent_missing, "exit", SEQ, "own fill did not move the ledger")


# 5. A different halt reason stays halted. The overwrite is the only plant.


def test_other_halt_reason_stays_halted(monkeypatch, tmp_path):
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    app._trading_guard.halt_reason = "a different halt"
    _deal(app, SEQ)
    _assert_refused(app, sent, "exit", SEQ, "halt is not this timeout")
    assert app._trading_guard.halt_reason == "a different halt"


# 6. A foreign seq does not change the armed marker.


def test_foreign_seq_keeps_the_marker(monkeypatch, tmp_path):
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    marker = app._fill_timeout_restore_marker
    assert marker is not None
    app._fill_tracker.register_order(OTHER, "exit", 1, 39600)
    _deal(app, OTHER, price=39600)
    assert app._fill_timeout_restore_marker is marker
    assert app._trading_guard.halted is True
    assert app._trading_mode == "semi_auto"
    assert not any(
        a in ("FILL_TIMEOUT_RECOVERED", "FILL_TIMEOUT_RECOVERY_REFUSED")
        for a, _r in app._decisions)
    assert app._position_ledger.position == 1
    # A second timeout clears the marker instead of aiming it at the new seq.
    app._trading_mode = "auto"
    _shared_timeout(app, "exit", OTHER, position=1)
    assert app._fill_timeout_restore_marker is None
    assert app._orders == []
    assert not any("halt cleared" in body for body, _kw in sent)


# 7. Restart: the marker is memory only, so the new process does not recover.


def test_restart_means_no_recovery(monkeypatch, tmp_path):
    first, _sent = _exit_timed_out(monkeypatch, tmp_path)
    assert first._trading_guard.halted is True
    restarted, sent = _prepare(monkeypatch, tmp_path / "restart", mode="semi_auto")
    restarted._fill_timeout_restore_marker = None
    restarted._trading_guard.reset()
    restarted._trading_mode = "semi_auto"
    restarted._live_runner.trading_mode = "semi_auto"
    _own_long(restarted._position_ledger)
    _track(restarted, SEQ, "exit", side=1)
    _deal(restarted, SEQ)
    assert restarted._trading_mode == "semi_auto"
    assert restarted._live_runner.trading_mode == "semi_auto"
    assert restarted._trading_guard.halted is False
    assert restarted._fill_timeout_restore_marker is None
    assert not any(a == "FILL_TIMEOUT_RECOVERED" for a, _r in restarted._decisions)
    assert restarted._orders == []
    assert not any("halt cleared" in body for body, _kw in sent)


# 8. Entry while the sim is flat, or the real price is rejected, stays halted.


def test_entry_sim_flat_or_price_rejected_stays_halted(monkeypatch, tmp_path):
    flat, sent_flat = _prepare(monkeypatch, tmp_path / "flat")
    _track(flat, SEQ, "entry", side=0, price=40175)
    broker = SimulatedBroker(point_value=10)
    broker.trade_source = "paper"
    flat._live_runner.broker = broker
    assert broker.position_size == 0
    _shared_timeout(flat, "entry", SEQ, position=0)
    _deal(flat, SEQ, price=40175)
    assert broker.real_entry_price == 0
    _assert_refused(flat, sent_flat, "entry", SEQ, "sim is flat")

    rejected, sent_rejected = _prepare(monkeypatch, tmp_path / "rejected")
    _track(rejected, SEQ, "entry", side=0, bar_index=99, price=40175)
    broker = _open_sim(rejected, 40175)
    _shared_timeout(rejected, "entry", SEQ, position=0)
    _deal(rejected, SEQ, price=40175)
    assert broker.position_size == 1
    assert broker.real_entry_price == 0
    _assert_refused(
        rejected, sent_rejected, "entry", SEQ, "real entry price was not accepted")


def _hand_fill(ledger, seq, action, side, *, price=39600):
    """A fill the operator did by hand, on this bot's own ledger."""
    ledger.register_order(seq, action, side, 1, "TM0000")
    rec = ledger.record_fill(
        seq, price, source="deal", oi_generation=1, qty=1)
    assert rec is not None
    return rec


# E2. Hand flatten during an entry halt, then the late entry fill.
# The ledger is not own_before + 1, so the target check refuses.


def test_hand_flatten_during_entry_halt_misses_the_target(monkeypatch, tmp_path):
    app, sent = _prepare(monkeypatch, tmp_path)
    _track(app, SEQ, "entry", side=0, price=40175)
    broker = _open_sim(app, 40175)
    _shared_timeout(app, "entry", SEQ, position=0)
    assert app._position_ledger.position == 0
    assert app._trading_guard.halted is True
    _hand_fill(app._position_ledger, "manual-flat", "exit", 1, price=40100)
    assert app._position_ledger.position == -1
    broker.trade_source = "paper"
    _deal(app, SEQ, price=40175)
    assert app._position_ledger.position == 0
    assert broker.position_size == 1
    assert broker.real_entry_price == 40175
    _assert_refused(app, sent, "entry", SEQ, "own position is not the target")
    assert app._trading_guard.real_entry_confirmed is False


# H7b. A hand close during an exit halt, then that exit's late fill,
# must not leave auto short one lot. #417 stays halted.


def test_manual_close_during_exit_halt_does_not_go_auto_short(monkeypatch, tmp_path):
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    assert app._position_ledger.position == 1
    _hand_fill(app._position_ledger, "manual-close", "exit", 1)
    assert app._position_ledger.position == 0
    _deal(app, SEQ)
    assert app._position_ledger.position == -1
    _assert_refused(app, sent, "exit", SEQ, "own position is not the target")
    assert app._trading_mode != "auto"
    assert app._trading_guard.real_entry_confirmed is False


MANUAL = "2315623893001"


def test_late_exit_then_manual_close_stays_halted(monkeypatch, tmp_path):
    """The timed-out exit's D row arrives before the hand close fills.

    CLOSE sends through ``_send_real_order``, which registers that seq
    on the fill tracker and the position ledger. Both fills come back
    through ``_on_new_data``. The bot must not end in auto short one lot.
    """
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    _track(app, MANUAL, "exit", side=1, price=39600)
    _deal(app, SEQ)
    _deal(app, MANUAL, price=39600)
    assert app._position_ledger.position == -1
    assert app._trading_mode == "semi_auto"
    assert app._live_runner.trading_mode == "semi_auto"
    assert app._trading_guard.halted is True
    assert app._trading_guard.real_entry_confirmed is False
    assert ("FILL_TIMEOUT_RECOVERY_REFUSED",
            f"exit seq={SEQ} another own order is in flight") in app._decisions
    assert any(
        kw.get("priority") is True and "another own order is in flight" in body
        for body, kw in sent)
    assert not any(a == "FILL_TIMEOUT_RECOVERED" for a, _r in app._decisions)
    assert app._orders == []


def test_real_entry_confirmed_only_after_clear_succeeds(monkeypatch, tmp_path):
    """The flag is not set when clear_halt_for_reason returns False."""
    app, sent = _prepare(monkeypatch, tmp_path)
    _track(app, SEQ, "entry", side=0, price=40175)
    _open_sim(app, 40175)
    _shared_timeout(app, "entry", SEQ, position=0)
    guard = app._trading_guard
    assert guard.real_entry_confirmed is False
    real = type(guard).clear_halt_for_reason

    def _clear(reason):
        return real(guard, reason)

    guard.halt_reason = "a different halt"
    guard.clear_halt_for_reason = _clear
    _deal(app, SEQ, price=40175)
    assert guard.real_entry_confirmed is False
    _assert_refused(app, sent, "entry", SEQ, "halt is not this timeout")


def test_clear_halt_for_reason_false_stays_halted(monkeypatch, tmp_path):
    """Every other check passes. A different halt reason makes the clear return False."""
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    guard = app._trading_guard
    timeout_reason = app._fill_timeout_restore_marker.halt_reason
    seen = []
    real = type(guard).clear_halt_for_reason

    def _clear(reason):
        seen.append(reason)
        return real(guard, reason)

    guard.halt_reason = "a different halt"
    guard.clear_halt_for_reason = _clear
    _deal(app, SEQ)
    assert seen == [timeout_reason]
    _assert_refused(app, sent, "exit", SEQ, "halt is not this timeout")
    assert guard.halted is True
    assert guard.halt_reason == "a different halt"
    assert guard.real_entry_confirmed is False


def test_stale_real_entry_price_is_not_accepted(monkeypatch, tmp_path):
    """try_set returns False and a leftover price must not lift the halt."""
    app, sent = _prepare(monkeypatch, tmp_path)
    _track(app, SEQ, "entry", side=0, price=40175)
    broker = _open_sim(app, 40175)
    broker.real_entry_price = 39999
    _shared_timeout(app, "entry", SEQ, position=0)
    broker.trade_source = "paper"
    _deal(app, SEQ, price=40175)
    assert broker.real_entry_price == 39999
    assert app._position_ledger.position == 1
    assert broker.position_size == 1
    _assert_refused(app, sent, "entry", SEQ, "real entry price was not accepted")
    assert app._trading_guard.real_entry_confirmed is False


# 9. A rejected exit never arms, so a later D row does not recover.


def test_rejected_exit_never_arms(monkeypatch, tmp_path):
    app, sent = _prepare(monkeypatch, tmp_path)
    _own_long(app._position_ledger)
    app._trading_guard.on_entry_sent()
    app._fill_tracker = RealFillTracker(on_order_rejected=app._on_real_order_rejected)
    _track(app, SEQ, "exit", side=1)
    app._trading_guard.on_fill_pending("exit")
    app._fill_poller.start("exit", 1, com_available=True, order_seq=SEQ)
    app._on_new_data(make_row(seq=SEQ, typ="C", err="N", price="0", qty="0"))
    assert app._fill_timeout_restore_marker is None
    assert app._trading_guard.halted is True
    assert app._trading_mode == "semi_auto"
    _deal(app, SEQ)
    assert app._trading_mode == "semi_auto"
    assert app._trading_guard.halted is True
    assert app._trading_guard.real_entry_confirmed is False
    assert not any(a == "FILL_TIMEOUT_RECOVERED" for a, _r in app._decisions)
    assert app._orders == []
    assert not any("halt cleared" in body for body, _kw in sent)

    resumed, _s = _prepare(monkeypatch, tmp_path / "resumed")
    resumed._trading_guard.on_fill_pending("exit")
    resumed._fill_poller.start(
        "exit", 1, com_available=True, order_seq=SEQ,
        shared_book=True, resumed=True)
    resumed._on_fill_timeout()
    assert resumed._fill_timeout_restore_marker is None
    assert resumed._trading_guard.halted is True

    blank, _b = _prepare(monkeypatch, tmp_path / "blank")
    blank._trading_guard.on_fill_pending("exit")
    blank._fill_poller.start(
        "exit", 1, com_available=True, order_seq="   ", shared_book=True)
    blank._on_fill_timeout()
    assert blank._fill_timeout_restore_marker is None
    assert blank._trading_guard.halted is True


# 10. A normal timeout does not gain qty or ledger checks.


def test_normal_timeout_unchanged(monkeypatch):
    app = _make_app(monkeypatch)
    app._orders = []
    app._send_real_order = lambda *a, **k: app._orders.append((a, k)) or False
    assert getattr(app, "_position_ledger", None) is None
    _timeout(app, "exit", SEQ)
    assert app._trading_guard.halted is False
    marker = app._fill_timeout_restore_marker
    assert marker is not None
    if isinstance(marker, tuple):
        assert marker == (SEQ, "exit")
    else:
        assert marker.halted_by_timeout is False
        assert (marker.seq, marker.action) == (SEQ, "exit")
    app._live_runner.broker.trade_source = "paper"
    app._fill_tracker.register_order(SEQ, "exit", 1, 39626)
    _deal(app, SEQ, qty="2")
    assert app._trading_mode == "auto"
    assert app._live_runner.trading_mode == "auto"
    assert app._live_runner.broker.trade_source == "real"
    assert ("FILL_TIMEOUT_RESTORED", f"exit seq={SEQ} deal row → auto") in app._decisions
    assert not any(a == "FILL_TIMEOUT_RECOVERY_REFUSED" for a, _r in app._decisions)
    assert app._trading_guard.halted is False
    assert app._orders == []


# 11. Session-end exit still recovers. Re-entry before the close is the
# same window a fill that beat the timeout already has. No new block.


def test_session_end_exit_recovers(monkeypatch, tmp_path):
    monkeypatch.setattr(rb, "_taipei_now", lambda: AT_0458)
    monkeypatch.setattr("src.live.live_runner._taipei_now", lambda: AT_0458)
    app, sent = _exit_timed_out(monkeypatch, tmp_path)
    mins = rb._session_end_close_due_minutes(
        app._live_runner,
        app._SESSION_END_CLOSE_MINUTES,
        app._SETTLEMENT_END_CLOSE_MINUTES,
    )
    assert mins is not None and mins <= app._SESSION_END_CLOSE_MINUTES
    _deal(app, SEQ)
    _assert_recovered(app, sent, "exit", SEQ, 0, entry_confirmed=False)
    still = rb._session_end_close_due_minutes(
        app._live_runner,
        app._SESSION_END_CLOSE_MINUTES,
        app._SETTLEMENT_END_CLOSE_MINUTES,
    )
    assert still is not None
    # Documented P3: auto is back inside the close window, so a strategy
    # signal can send a new entry. Same as a bot that filled before timeout.
    assert app._trading_guard.decide("auto", "ENTRY_FILL", "LONG")[0] == (
        app._trading_guard.SEND_ENTRY)
