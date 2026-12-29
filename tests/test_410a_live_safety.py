"""#410a live-safety core: strategy_state fields, reject/timeout, limit cancel.

Strategy knobs are not persisted. A rejected entry does not leave a
phantom sim position. A limit-exit timeout halts even when the cancel
cannot be sent or is not acked.
"""

from __future__ import annotations

import json
import logging
import sys
import types
from datetime import datetime, timedelta

import pytest

import run_backtest as rb
from dynamic_exit_pullback_strategy_v2 import DynamicExitPullbackStrategyV2
from src.backtest.broker import BrokerContext, OrderSide, SimulatedBroker
from src.backtest.strategy import BacktestStrategy
from src.live.com_broker_port import ComBrokerPort
from src.live.discord_notify import DiscordNotifier
from src.live.fill_poller import FillPoller
from src.live.fill_report import RealFillTracker, parse_new_data
from src.live.live_runner import LiveRunner
from src.live.trading_guard import TradingGuard
from src.market_data.data_store import DataStore
from src.market_data.models import Bar
from src.strategy.examples.m1_sma_cross import M1SmaCrossStrategy
from src.strategy.indicators.atr import atr
from tests.test_fill_report import make_row
from tests.test_fill_timeout_restore import SEQ, _make_app

OTHER = "2315600000099"


class _KnobStrategy(BacktestStrategy):
    """Names its knobs in STATE_FIELDS. They are still constructor parameters."""

    kline_type = 0
    kline_minute = 15
    STATE_FIELDS = (
        "side", "trailing_stop_price",
        "sl_offset", "cooldown_bars", "atr_stop_mult", "slow",
    )

    def __init__(self, sl_offset=20, cooldown_bars=6, atr_stop_mult=2.5, slow=8):
        self.sl_offset = sl_offset
        self.cooldown_bars = cooldown_bars
        self.atr_stop_mult = atr_stop_mult
        self.slow = slow
        self.side = None
        self.trailing_stop_price = 0.0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker) -> None:
        pass


class _ShortOnly(BacktestStrategy):
    """No STATE_FIELDS. Changed public simple values are persisted (#549)."""

    def __init__(self, sl_offset=20):
        self.sl_offset = sl_offset
        self.side = None

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker) -> None:
        self.seen_side = self.side


class _OtherStrategy(_KnobStrategy):
    pass


def _open_long(broker, price=41000):
    ctx = BrokerContext(broker)
    ctx.entry("Long", OrderSide.LONG, qty=1)
    broker.on_bar_close(1, price, "2026-12-01 09:00")
    return ctx


def _bars(n=20, close=41000):
    store = DataStore()
    start = datetime(2026, 12, 1, 9, 0)
    last = None
    for i in range(n):
        last = Bar(
            symbol="TMF00",
            dt=start + timedelta(minutes=15 * i),
            open=close,
            high=close + 20,
            low=close - 10,
            close=close,
            volume=1,
            interval=900,
        )
        store.add_bar(last)
    return store, last


def _runner(strategy, tmp_path, name):
    return LiveRunner(
        strategy=strategy,
        symbol="TMF00",
        point_value=10,
        bot_name=name,
        log_dir=str(tmp_path),
    )


# ── 1a. strategy state ──────────────────────────────────────────────


def test_knobs_are_never_saved_or_restored():
    src = _KnobStrategy()
    src.side = OrderSide.LONG
    src.trailing_stop_price = 111.0
    snap = src.get_state()
    for knob in ("sl_offset", "cooldown_bars", "atr_stop_mult", "slow"):
        assert knob not in snap
    assert snap["trailing_stop_price"] == 111.0

    dst = _KnobStrategy(sl_offset=1, cooldown_bars=2, atr_stop_mult=3.0, slow=4)
    dst.restore_state({
        **snap,
        "sl_offset": 99,
        "cooldown_bars": 99,
        "atr_stop_mult": 99,
        "slow": 99,
        "not_a_field": 5,
    })
    assert dst.sl_offset == 1
    assert dst.cooldown_bars == 2
    assert dst.atr_stop_mult == 3.0
    assert dst.slow == 4
    assert dst.side == OrderSide.LONG
    assert dst.trailing_stop_price == 111.0
    assert "not_a_field" not in dst.__dict__

    cross = M1SmaCrossStrategy(fast=3, slow=8)
    assert cross.get_state() == {}
    cross.restore_state({"slow": 21, "fast": 1})
    assert cross.slow == 8
    assert cross.fast == 3

    dep = DynamicExitPullbackStrategyV2(atr_stop_mult=2.5)
    dep.side = OrderSide.LONG
    dep.trailing_stop_price = 50
    assert "atr_stop_mult" not in dep.get_state()
    restored = DynamicExitPullbackStrategyV2(atr_stop_mult=4.0)
    restored.restore_state({**dep.get_state(), "atr_stop_mult": 9, "ema_period": 7})
    assert restored.atr_stop_mult == 4.0
    assert restored.ema_period == 50
    assert restored.side == OrderSide.LONG

    short = _ShortOnly(sl_offset=15)
    short.side = OrderSide.SHORT
    # #549: a no-STATE_FIELDS class saves public simple values that changed
    # since construction. Constructor knobs stay out.
    assert short.get_state() == {
        "side": {"__enum__": "OrderSide", "value": "SHORT"},
    }
    short.restore_state({"side": {"__enum__": "OrderSide", "value": "LONG"}, "sl_offset": 1})
    assert short.side == OrderSide.LONG
    assert short.sl_offset == 15


def test_no_state_fields_keeps_master_restart(tmp_path):
    """A no-STATE_FIELDS class persists implicit stop_points across restart.

    Unchanged undeclared attributes stay out of the snapshot. A missing,
    empty, or null strategy_state leaves the instance unchanged.
    """

    class _NoStateShort(BacktestStrategy):
        kline_type = 0
        kline_minute = 15

        def __init__(self):
            self.stop_points = None
            self.note = "undeclared"

        def required_bars(self) -> int:
            return 1

        def on_bar(self, bar, data_store, broker) -> None:
            if broker.position_size == 0:
                self.stop_points = 40
                broker.entry("Short", OrderSide.SHORT, qty=1)

    src = _NoStateShort()
    runner = _runner(src, tmp_path, "nostate")
    bar = Bar(
        symbol="TMF00", dt=datetime(2026, 12, 1, 10, 0),
        open=40000, high=40020, low=39980, close=40000,
        volume=1, interval=900,
    )
    src.on_bar(bar, runner.data_store, runner.broker.context)
    runner.broker.on_bar_close(1, 40000, "2026-12-01 10:00")
    assert src.stop_points == 40
    assert runner.broker.position_size == 1
    assert src.get_state() == {"stop_points": 40}
    assert "note" not in src.get_state()
    session = runner._base_session_data()
    assert session["strategy_state"] == {"stop_points": 40}
    assert session["strategy_state_class"] == type(src).__qualname__

    fresh = _NoStateShort()
    restarted = _runner(fresh, tmp_path, "nostate-new")
    restarted.restore_session(session)
    assert fresh.stop_points == 40
    assert fresh.note == "undeclared"

    for name, blob in (("missing", "absent"), ("empty", {}), ("null", None)):
        held = _NoStateShort()
        held.stop_points = 7
        again = _runner(held, tmp_path, f"nostate-{name}")
        payload = dict(session)
        if blob == "absent":
            payload.pop("strategy_state", None)
            payload.pop("strategy_state_class", None)
        else:
            payload["strategy_state"] = blob
        again.restore_session(payload)
        assert held.stop_points == 7
        assert held.get_state() == {"stop_points": 7}


def test_depv2_round_trip_and_unknown_key_ignored(tmp_path):
    src = DynamicExitPullbackStrategyV2(atr_stop_mult=3.0)
    runner = _runner(src, tmp_path, "round")
    _open_long(runner.broker)
    src.side = OrderSide.LONG
    src.trailing_stop_price = 40820.5
    session = json.loads(json.dumps(runner._base_session_data()))
    session["strategy_state"]["mystery"] = 123
    assert session["strategy_state_class"] == "DynamicExitPullbackStrategyV2"
    assert "atr_stop_mult" not in session["strategy_state"]

    dst = DynamicExitPullbackStrategyV2(atr_stop_mult=2.0)
    restored = _runner(dst, tmp_path, "round2")
    restored.restore_session(session)
    assert dst.side == OrderSide.LONG
    assert dst.trailing_stop_price == 40820.5
    assert dst.atr_stop_mult == 2.0
    assert "mystery" not in dst.__dict__


def test_class_mismatch_skips(tmp_path, caplog):
    src = _KnobStrategy()
    src.side = OrderSide.LONG
    src.trailing_stop_price = 40000.0
    runner = _runner(src, tmp_path, "class-a")
    _open_long(runner.broker)
    session = runner._base_session_data()

    dst = _OtherStrategy()
    other = _runner(dst, tmp_path, "class-b")
    with caplog.at_level(logging.WARNING, logger="src.live.live_runner"):
        other.restore_session(session)
    assert "strategy state skipped: class mismatch" in caplog.text
    assert dst.side is None
    assert dst.trailing_stop_price == 0.0


def test_side_mismatch_skips(tmp_path):
    src = _KnobStrategy()
    src.side = OrderSide.LONG
    src.trailing_stop_price = 40000.0
    runner = _runner(src, tmp_path, "side-a")
    _open_long(runner.broker)
    session = runner._base_session_data()
    session["strategy_state"]["side"] = {"__enum__": "OrderSide", "value": "SHORT"}

    dst = _KnobStrategy()
    other = _runner(dst, tmp_path, "side-b")
    other.restore_session(session)
    assert dst.side is None
    assert dst.trailing_stop_price == 0.0


def test_flat_broker_leaves_side_none_on_first_bar(tmp_path):
    src = _KnobStrategy()
    src.side = OrderSide.LONG
    src.trailing_stop_price = 40000.0
    runner = _runner(src, tmp_path, "flat-a")
    session = runner._base_session_data()
    assert runner.broker.position_size == 0
    assert "side" in session["strategy_state"]

    dst = _KnobStrategy()
    restored = _runner(dst, tmp_path, "flat-b")
    restored.restore_session(session)
    bar = Bar(
        symbol="TMF00", dt=datetime(2026, 12, 1, 10, 0),
        open=41000, high=41020, low=40990, close=41000,
        volume=1, interval=900,
    )
    seen = []

    def _on_bar(bar, data_store, broker):
        seen.append(dst.side)

    dst.on_bar = _on_bar
    dst.on_bar(bar, restored.data_store, restored.broker.context)
    assert seen == [None]
    assert dst.side is None


def test_depv2_context_rebuilds_stop_without_position_side():
    """BrokerContext has no position_side. A legacy resume must not raise."""
    broker = SimulatedBroker(point_value=10)
    _open_long(broker, 41000)
    assert not hasattr(broker.context, "position_side")
    store, bar = _bars()
    strat = DynamicExitPullbackStrategyV2()
    assert strat.side is None
    assert strat.trailing_stop_price == 0
    strat.on_bar(bar, store, broker.context)
    highs = store.get_highs()
    expected = 41000 - atr(highs, store.get_lows(), store.get_closes(), strat.atr_period) * strat.atr_stop_mult
    assert strat.side == OrderSide.LONG
    assert strat.trailing_stop_price == pytest.approx(expected)
    assert broker.position_size == 1


def test_replaced_strategy_instance_receives_state_before_on_bar(tmp_path):
    """Regime restore swaps the strategy after LiveRunner.restore_session.

    The blob is applied again to the instance that will actually trade.
    """
    src = DynamicExitPullbackStrategyV2()
    runner = _runner(src, tmp_path, "swap-a")
    _open_long(runner.broker, 41000)
    src.side = OrderSide.LONG
    src.trailing_stop_price = 40820.0
    session = runner._base_session_data()

    class _SwapRunner(LiveRunner):
        def restore_session(self, session_data):
            n = super().restore_session(session_data)
            self.strategy = DynamicExitPullbackStrategyV2(atr_stop_mult=2.5)
            return n

    dst = DynamicExitPullbackStrategyV2(atr_stop_mult=9.0)
    swapped = _SwapRunner(
        strategy=dst, symbol="TMF00", point_value=10,
        bot_name="swap-b", log_dir=str(tmp_path),
    )
    swapped.restore_session(session)
    assert swapped.strategy is not dst
    assert swapped.strategy.side is None
    assert swapped.strategy.trailing_stop_price == 0
    swapped._apply_strategy_state_blob(final=True)
    assert swapped.strategy.side == OrderSide.LONG
    assert swapped.strategy.trailing_stop_price == 40820.0
    assert swapped.strategy.atr_stop_mult == 2.5


def test_legacy_session_rebuilds_the_stop(tmp_path):
    src = DynamicExitPullbackStrategyV2()
    runner = _runner(src, tmp_path, "legacy-a")
    _open_long(runner.broker, 41000)
    session = runner._base_session_data()
    session.pop("strategy_state", None)
    session.pop("strategy_state_class", None)

    dst = DynamicExitPullbackStrategyV2()
    restored = _runner(dst, tmp_path, "legacy-b")
    restored.restore_session(session)
    assert dst.side is None
    assert dst.trailing_stop_price == 0
    store, bar = _bars()
    dst.on_bar(bar, store, restored.broker.context)
    assert dst.side == OrderSide.LONG
    assert dst.trailing_stop_price > 0


# ── 1b / 1c. rejection, timeout, cancel ─────────────────────────────


def _install_beep(monkeypatch):
    beeps = []
    mod = types.ModuleType("winsound")
    mod.MB_ICONHAND = 16

    def _beep(kind):
        beeps.append(kind)

    mod.MessageBeep = _beep
    monkeypatch.setitem(sys.modules, "winsound", mod)
    return beeps


def _arm_discord(app):
    unknown = []
    alerts = []

    def _unknown(action, timeout_s, seq, **kwargs):
        unknown.append((action, timeout_s, seq, kwargs.get("kind", "")))

    app._discord_spy.fill_timeout_position_unknown = _unknown
    app._discord_spy.notify = lambda message, priority=False: alerts.append(message)
    return unknown, alerts


def _notice_text(action, timeout_s, seq, kind=""):
    notifier = DiscordNotifier("token", "1", bot_name="b", symbol="TMF00")
    sent = []
    notifier._send = lambda content, channel_id="", **kwargs: sent.append(content)
    extra = {"kind": kind} if kind else {}
    notifier.fill_timeout_position_unknown(action, timeout_s, seq, **extra)
    return sent[0]


def _rejection(seq, action, typ, err):
    from src.live.fill_report import TrackedRejection
    return TrackedRejection(
        seq_no=seq, action_type=action, row_type=typ, order_err=err,
        bar_index=1, sim_price=40000,
    )


@pytest.mark.parametrize("typ,err", [("C", "N"), ("D", "Y")])
def test_exit_cancel_matches_timeout_discord_and_beep(monkeypatch, typ, err):
    beeps = _install_beep(monkeypatch)
    timeout_app = _make_app(monkeypatch)
    unknown, _alerts = _arm_discord(timeout_app)
    cancelled = []
    timeout_app._fill_poller = FillPoller(
        timeout_app._trading_guard,
        cancel_order_fn=lambda seq: cancelled.append(seq) or True,
    )
    guard = timeout_app._trading_guard
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    timeout_app._fill_poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=True)
    timeout_app._on_fill_timeout()
    assert cancelled == [SEQ]
    assert unknown == [("exit", 10.0, SEQ, "limit_exit")]
    assert beeps == [16]
    assert any(a == "FILL_TIMEOUT_POSITION_UNKNOWN" and SEQ in r
               for a, r in timeout_app._decisions)
    assert guard.halted is True

    reject_app = _make_app(monkeypatch)
    reject_unknown, _reject_alerts = _arm_discord(reject_app)
    reject_beeps = _install_beep(monkeypatch)
    rguard = reject_app._trading_guard
    rguard.on_entry_sent()
    rguard.on_fill_pending("exit")
    reject_app._fill_poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=False)
    reject_app._fill_tracker = RealFillTracker(
        on_order_rejected=reject_app._on_real_order_rejected)
    reject_app._fill_tracker.register_order(SEQ, "exit", 1, 40000)
    row = parse_new_data(make_row(seq=SEQ, typ=typ, err=err, price="0", qty="0"))
    assert row.is_cancel_or_error is True
    reject_app._on_new_data(make_row(seq=SEQ, typ=typ, err=err, price="0", qty="0"))
    assert reject_unknown == [("exit", 0.0, SEQ, "rejected_exit")]
    assert reject_beeps == [16]
    assert any(a == "REAL_ORDER_REJECTED_POSITION_UNKNOWN" and SEQ in r
               for a, r in reject_app._decisions)
    assert rguard.halted is True
    assert rguard.real_entry_confirmed is False
    assert reject_app._trading_mode == "semi_auto"


@pytest.mark.parametrize("typ,err", [("C", "N"), ("N", "Y")])
def test_entry_cancel_downgrades_without_halt_and_flattens_sim(monkeypatch, typ, err):
    _install_beep(monkeypatch)
    app = _make_app(monkeypatch)
    _unknown, alerts = _arm_discord(app)
    broker = SimulatedBroker(point_value=10)
    ctx = _open_long(broker, 40000)
    ctx.exit("SL", "Long", stop=39000)
    broker.entry_order_seq = SEQ
    assert broker.position_size == 1
    assert broker._pending_exits
    app._live_runner.broker = broker
    app._trading_guard.on_fill_pending("entry")
    app._fill_poller.start("entry", 0, com_available=True, order_seq=SEQ)
    app._fill_tracker = RealFillTracker(on_order_rejected=app._on_real_order_rejected)
    app._fill_tracker.register_order(SEQ, "entry", 1, 40000)
    app._on_new_data(make_row(seq=SEQ, typ=typ, err=err, price="0", qty="0"))

    assert app._trading_mode == "semi_auto"
    assert app._live_runner.trading_mode == "semi_auto"
    assert alerts and SEQ in alerts[0]
    assert any(a == "REAL_ORDER_REJECTED" and SEQ in r for a, r in app._decisions)
    assert app._trading_guard.halted is False
    assert app._trading_guard.real_entry_confirmed is False
    assert broker.position_size == 0
    assert broker.position_side is None
    assert broker.trades == []
    assert broker._pending_exits == []
    assert _unknown == []


def test_foreign_seq_row_is_ignored(caplog):
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    poller = FillPoller(guard)
    poller.start("exit", 1, com_available=True, order_seq=SEQ)
    with caplog.at_level(logging.WARNING, logger="src.live.fill_poller"):
        assert poller.on_order_rejected(OTHER, "type=C err=N") is None
    assert OTHER in caplog.text
    assert poller.active is True
    assert guard.halted is False
    assert guard.fill_pending is True
    assert guard.real_entry_confirmed is True


def test_late_cancel_row_is_a_no_op():
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    poller = FillPoller(guard, cancel_order_fn=lambda _seq: True)
    poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=True)
    first = poller.timeout()
    assert first.position_unknown is True
    frozen = (
        guard.halted, guard.halt_reason, guard.real_entry_confirmed,
        guard.fill_pending, poller.active,
    )
    assert poller.on_order_rejected(SEQ, "type=C err=N") is None
    assert (
        guard.halted, guard.halt_reason, guard.real_entry_confirmed,
        guard.fill_pending, poller.active,
    ) == frozen


def test_limit_exit_without_cancel_fn_halts_and_alerts(monkeypatch):
    beeps = _install_beep(monkeypatch)
    app = _make_app(monkeypatch)
    unknown, _alerts = _arm_discord(app)
    guard = app._trading_guard
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    app._fill_poller = FillPoller(guard, cancel_order_fn=None)
    app._fill_poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=True)
    app._on_fill_timeout()
    assert guard.halted is True
    assert guard.real_entry_confirmed is False
    assert app._fill_poller.active is False
    assert unknown == [("exit", 10.0, SEQ, "limit_exit_no_send")]
    assert beeps == [16]
    assert any(a == "FILL_TIMEOUT_POSITION_UNKNOWN" and SEQ in r
               for a, r in app._decisions)
    assert guard.decide("auto", "ENTRY_FILL", "LONG")[0] == guard.BLOCK_HALTED


@pytest.mark.parametrize("ack", [("ok", 0), True])
def test_limit_exit_cancel_ack_does_not_clear_halt_or_flatten(ack):
    """Code 0 / True only means the cancel request was accepted."""
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    broker = SimulatedBroker(point_value=10)
    ctx = _open_long(broker, 40000)
    ctx.exit("TP", "Long", limit=41000)
    book = (
        broker.position_size, broker.position_side, broker.entry_price,
        len(broker.trades), len(broker._pending_exits),
    )
    poller = FillPoller(guard, cancel_order_fn=lambda _seq: ack)
    poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=True)
    result = poller.timeout()
    assert result.position_unknown is True
    assert result.unknown_kind == "limit_exit"
    assert result.message == (
        f"成交超時 Fill timeout: limit exit seq={SEQ} "
        f"cancel sent but not confirmed after 10s. "
        f"持倉未知，實單已停止 Position UNKNOWN, real orders halted. "
        f"請人工核對 Check the account by hand."
    )
    assert "cancelled" not in result.message
    assert guard.halted is True
    assert guard.decide("auto", "ENTRY_FILL", "LONG")[0] == guard.BLOCK_HALTED
    assert (
        broker.position_size, broker.position_side, broker.entry_price,
        len(broker.trades), len(broker._pending_exits),
    ) == book
    reason = guard.halt_reason
    assert poller.on_order_rejected(SEQ, "type=C err=N") is None
    assert guard.halted is True
    assert guard.halt_reason == reason
    assert guard.real_entry_confirmed is False
    assert (
        broker.position_size, broker.position_side, broker.entry_price,
        len(broker.trades), len(broker._pending_exits),
    ) == book


def test_position_unknown_alert_text():
    shared = _notice_text("exit", 10.0, SEQ)
    limit = _notice_text("exit", 10.0, SEQ, kind="limit_exit")
    rejected = _notice_text("exit", 0.0, SEQ, kind="rejected_exit")
    assert (
        "🛑 **持倉未知 Position Unknown** (exit, 10s, seq `2315623892999`)\n"
        "帳戶有其他部位，無本機器人成交回報，實單已停止 "
        "Another position is on this product and this order has no "
        "own fill row. Real orders halted — check the account."
    ) in shared
    assert (
        "🛑 **持倉未知 Position Unknown** (exit, 10s, seq `2315623892999`)\n"
        "取消要求已送出但未確認 Cancel request was sent but not confirmed. "
        "持倉未知，實單已停止 Position UNKNOWN, real orders halted."
    ) in limit
    assert (
        "🛑 **持倉未知 Position Unknown** (exit, seq `2315623892999`)\n"
        "出場委託被拒或取消，成交未確認 Exit order was rejected or "
        "cancelled; the fill is not confirmed. "
        "持倉未知，實單已停止 Position UNKNOWN, real orders halted."
    ) in rejected
    assert "0s" not in rejected
    assert "Another position is on this product" not in limit
    assert "Another position is on this product" not in rejected


def test_limit_exit_cancel_not_acked_still_halts():
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    calls = []

    def _cancel(seq):
        calls.append(seq)
        return ("rejected", -1)

    poller = FillPoller(guard, cancel_order_fn=_cancel)
    poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=True)
    result = poller.timeout()
    assert calls == [SEQ]
    assert result.position_unknown is True
    assert "not confirmed" in result.message
    assert guard.halted is True
    assert guard.real_entry_confirmed is False


def test_limit_exit_without_seq_halts_without_calling_cancel():
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    calls = []
    poller = FillPoller(guard, cancel_order_fn=lambda seq: calls.append(seq) or True)
    poller.start("exit", 1, com_available=True, order_seq="", is_limit_order=True)
    result = poller.timeout()
    assert calls == []
    assert result.position_unknown is True
    assert guard.halted is True


def test_ioc_exit_timeout_does_not_cancel_or_halt():
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    calls = []
    poller = FillPoller(guard, cancel_order_fn=lambda seq: calls.append(seq) or True)
    poller.start("exit", 1, com_available=True, order_seq=SEQ, is_limit_order=False)
    result = poller.timeout()
    assert calls == []
    assert result.position_unknown is False
    assert guard.halted is False
    assert guard.real_entry_confirmed is False


def test_resumed_rod_exit_cancels_then_halts(monkeypatch):
    """A resumed ROD exit keeps its seq and limit flag and is not assumed filled."""
    from tests.test_issue_168_restore_fidelity import (
        _enable_fill_com, _resume_guard_app)

    app = _resume_guard_app(position_size=1)
    broker = SimulatedBroker(point_value=10)
    ctx = _open_long(broker, 40000)
    ctx.exit("TP", "Long", limit=41000)
    app._live_runner.broker = broker
    cancelled = []
    exits = []
    app._fill_poller._cancel_order_fn = lambda seq: cancelled.append(seq) or True
    app._trading_guard.on_exit_sent = lambda: exits.append("exit")
    _enable_fill_com(monkeypatch)
    app._trading_guard.restore_inflight({
        "fill_pending": True,
        "fill_pending_type": "exit",
        "order_seq": SEQ,
        "is_limit_order": True,
    })
    app._arm_resumed_fill_poll(
        {"kept_inflight": True}, real_ok=True, real_reason="match")
    poller = app._fill_poller
    assert poller.active is True
    assert poller._resumed is True
    assert poller._order_seq == SEQ
    assert poller._is_limit_order is True
    book = (
        broker.position_size, broker.position_side, broker.entry_price,
        len(broker.trades), len(broker._pending_exits),
    )
    result = poller.timeout()
    assert cancelled == [SEQ]
    assert result.position_unknown is True
    assert result.unknown_kind == "limit_exit"
    assert app._trading_guard.halted is True
    assert exits == []
    assert (
        broker.position_size, broker.position_side, broker.entry_price,
        len(broker.trades), len(broker._pending_exits),
    ) == book


def test_blank_poller_seq_ignores_foreign_cancel(caplog):
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    poller = FillPoller(guard)
    poller.start(
        "exit", 1, com_available=True, order_seq="", is_limit_order=True)
    assert poller.active is True
    with caplog.at_level(logging.WARNING, logger="src.live.fill_poller"):
        assert poller.on_order_rejected(OTHER, "type=C err=N") is None
    assert OTHER in caplog.text
    assert poller.active is True
    assert guard.halted is False
    assert guard.fill_pending is True
    assert guard.real_entry_confirmed is True


def test_restore_state_failure_is_not_retried(tmp_path, caplog):
    class _Boom(BacktestStrategy):
        kline_type = 0
        kline_minute = 15
        STATE_FIELDS = ("side",)

        def __init__(self):
            self.side = None

        def required_bars(self) -> int:
            return 1

        def on_bar(self, bar, data_store, broker) -> None:
            pass

        def restore_state(self, state):
            raise RuntimeError("boom")

    src = _Boom()
    src.side = OrderSide.LONG
    runner = _runner(src, tmp_path, "boom-save")
    _open_long(runner.broker)
    session = runner._base_session_data()
    fresh = _Boom()
    restored = _runner(fresh, tmp_path, "boom-load")
    with caplog.at_level(logging.ERROR, logger="src.live.live_runner"):
        restored.restore_session(session)
        first = caplog.text.count("Strategy state restore failed")
        restored._apply_strategy_state_blob(final=True)
        second = caplog.text.count("Strategy state restore failed")
    assert first == 1
    assert second == 1
    assert fresh.side is None


def test_old_inflight_snapshot_without_seq_keys():
    guard = TradingGuard()
    guard.on_fill_pending("exit")
    guard.order_seq = SEQ
    guard.is_limit_order = True
    saved = guard.to_dict()
    assert saved["order_seq"] == SEQ
    assert saved["is_limit_order"] is True

    old = {"fill_pending": True, "fill_pending_type": "exit"}
    guard.restore_inflight(old)
    assert guard.order_seq == ""
    assert guard.is_limit_order is False
    assert guard.fill_pending is True
    assert guard.fill_pending_type == "exit"


def test_no_cancel_attempted_text():
    guard = TradingGuard()
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    poller = FillPoller(guard, cancel_order_fn=None)
    poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=True)
    result = poller.timeout()
    assert result.unknown_kind == "limit_exit_no_send"
    text = _notice_text("exit", result.timeout_seconds, SEQ, kind=result.unknown_kind)
    assert (
        "🛑 **持倉未知 Position Unknown** (exit, 10s, seq `2315623892999`)\n"
        "無法送出取消 No cancel could be sent. "
        "持倉未知，實單已停止 Position UNKNOWN, real orders halted."
    ) in text
    assert "Cancel request was sent" not in text
    assert "Another position is on this product" not in text

    blank = TradingGuard()
    blank.on_entry_sent()
    blank.on_fill_pending("exit")
    poller = FillPoller(blank, cancel_order_fn=lambda seq: True)
    poller.start(
        "exit", 1, com_available=True, order_seq="", is_limit_order=True)
    blank_result = poller.timeout()
    assert blank_result.unknown_kind == "limit_exit_no_send"
    assert blank.halted is True


def test_cancel_order_by_seq_argument_order():
    """CancelOrderBySeqNo(user_id, async, account, seq)."""
    calls = []

    class FakeSKO:
        def CancelOrderBySeqNo(self, uid, async_order, acct, seq):
            calls.append((uid, async_order, acct, seq))
            return ("OK", 0)

    port = ComBrokerPort(
        call=lambda _n, fn, *a: fn(*a),
        libs=lambda: (None, None, None, FakeSKO()),
        credentials=lambda: ("", ""),
        on_subscribe=lambda: None,
        on_reconcile=lambda: None,
        on_release=lambda: None,
    )
    msg, code = port.cancel_order_by_seq("U1", "F0200001234567", "2315618285807")
    assert code == 0
    assert msg == "OK"
    assert calls == [("U1", False, "F0200001234567", "2315618285807")]
