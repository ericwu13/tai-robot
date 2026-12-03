"""Comprehensive unit tests for P0 Live Safety fixes (Branch 1).

Covers:
1. Split-row opposing OI summation in AccountMonitor / product_signed_position.
2. CancelOrderBySeqNo on ComBrokerPort + ROD limit timeout cancellation in FillPoller.
3. OnNewData cancel ('C') / OrderErr ('Y') fast-fail in RealFillTracker + FillPoller.
4. LiveRunner.check_tick_exit() take-profit is sent as IOC market, as on master.
5. Strategy runtime state persistence across restart (BacktestStrategy.get_state/restore_state + LiveRunner session save/restore + DEPV2 legacy fallback).
6. Non-destructive multi-regime-bot vote consumption via per-bot ledger.
"""

from __future__ import annotations

import os
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from src.backtest.broker import BrokerContext, OrderSide, SimulatedBroker
from src.backtest.strategy import BacktestStrategy
from src.live.account_monitor import (
    AccountMonitor,
    FUTURES_OI_MARKET,
    product_signed_position,
)
from src.live.com_broker_port import ComBrokerPort
from src.live.fill_poller import FillPoller
from src.live.fill_report import RealFillTracker, parse_new_data
from src.live.live_runner import LiveRunner, LiveState
from src.live.trading_guard import TradingGuard
from src.market_data.models import Bar
from src.news.regime_vote import (
    consume_all_regime_votes,
    read_all_regime_votes,
    write_regime_vote,
)


TZ_TPE = timezone(timedelta(hours=8))


class TestSplitRowOpenInterest:
    def test_opposing_split_bs_rows_net_to_zero(self):
        rows = [
            {"market": "TF", "product": "TM0000", "side": "B", "qty": 1},
            {"market": "TF", "product": "TM0000", "side": "S", "qty": 1},
        ]
        assert product_signed_position(rows, "TM", FUTURES_OI_MARKET) == 0

    def test_multiple_same_side_rows_summed(self):
        rows = [
            {"market": "TF", "product": "TM0000", "side": "B", "qty": 2},
            {"market": "TF", "product": "TM1200", "side": "B", "qty": 1},
            {"market": "TF", "product": "TM0000", "side": "S", "qty": 1},
            {"market": "TO", "product": "TM0000", "side": "S", "qty": 5},  # option ignored
        ]
        m = AccountMonitor()
        for r in rows:
            m.add_position(r)
        assert m.get_signed_position("TM", FUTURES_OI_MARKET) == 2


class TestCancelOrderAndRejectFastFail:
    def test_com_broker_port_cancel_order_by_seq(self):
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

    def test_fill_poller_cancels_resting_rod_limit_on_timeout(self):
        cancelled = []
        guard = TradingGuard()
        guard.on_entry_sent()
        guard.on_fill_pending("exit")
        poller = FillPoller(guard, cancel_order_fn=lambda seq: cancelled.append(seq))
        poller.start(
            "exit",
            current_position=1,
            com_available=True,
            order_seq="2315618298422",
            is_limit_order=True,
        )
        result = poller.timeout()
        assert cancelled == ["2315618298422"]
        assert result.position_unknown is True
        assert result.restorable is False
        assert guard.halted is True
        assert guard.real_entry_confirmed is False
        assert guard.decide("auto", "ENTRY_FILL", "LONG")[0] == guard.BLOCK_HALTED

    def test_single_book_rod_exit_timeout_does_not_mark_flat(self):
        """A cancelled take-profit is not a fill. The guard stays halted."""
        seq = "2315618298422"
        guard = TradingGuard()
        guard.on_entry_sent()
        guard.on_fill_pending("exit")
        poller = FillPoller(guard, cancel_order_fn=lambda _seq: None)
        poller.start(
            "exit", current_position=1, com_available=True,
            order_seq=seq, is_limit_order=True,
        )
        result = poller.timeout()
        assert result.position_unknown is True
        assert guard.halted is True
        assert guard.real_entry_confirmed is False
        assert guard.fill_pending is False
        assert guard.decide("auto", "ENTRY_FILL", "LONG")[0] == guard.BLOCK_HALTED
        assert guard.decide("semi_auto", "TRADE_CLOSE", "LONG")[0] == guard.BLOCK_HALTED
        assert guard.decide("semi_auto", "FORCE_CLOSE", "LONG")[0] == guard.SKIP_EXIT
        frozen = (
            guard.halted, guard.real_entry_confirmed, guard.halt_reason,
            guard.fill_pending, poller.active,
        )
        assert poller.on_order_rejected(seq, "type=C err=N") is None
        assert (
            guard.halted, guard.real_entry_confirmed, guard.halt_reason,
            guard.fill_pending, poller.active,
        ) == frozen

    def test_limit_exit_without_a_cancel_still_assumes_closed(self):
        """No cancel was sent, so the resting order can still fill."""
        guard = TradingGuard()
        guard.on_entry_sent()
        guard.on_fill_pending("exit")
        poller = FillPoller(guard)
        poller.start(
            "exit", current_position=1, com_available=True,
            order_seq="2315618298422", is_limit_order=True,
        )
        result = poller.timeout()
        assert result.position_unknown is False
        assert guard.halted is False
        assert guard.real_entry_confirmed is False

    def test_fill_poller_does_not_cancel_ioc_market_on_timeout(self):
        cancelled = []
        guard = TradingGuard()
        guard.on_fill_pending("entry")
        poller = FillPoller(guard, cancel_order_fn=lambda seq: cancelled.append(seq))
        poller.start(
            "entry",
            current_position=0,
            com_available=True,
            order_seq="2315618298423",
            is_limit_order=False,
        )
        poller.timeout()
        assert cancelled == []

    def test_real_fill_tracker_and_poller_entry_cancel_fast_fail(self):
        guard = TradingGuard()
        guard.on_fill_pending("entry")
        poller = FillPoller(guard)
        poller.start("entry", current_position=0, com_available=True, order_seq="2315600000001")

        rejected_events = []
        tracker = RealFillTracker(on_order_rejected=lambda r: rejected_events.append(r))
        tracker.register_order("2315600000001", "entry", 10, 40000)

        # Build a 26-field OnNewData Type='C' (cancelled IOC) row
        fields = [""] * 26
        fields[0] = "2315600000001"
        fields[2] = "C"
        fields[3] = "N"
        fields[8] = "TM0000"
        fields[23] = "20261201"
        fields[24] = "09:01:02"
        raw = ",".join(fields)

        assert parse_new_data(raw).is_cancel_or_error is True
        fill = tracker.on_new_data(raw)
        assert fill is None
        assert len(rejected_events) == 1
        assert rejected_events[0].seq_no == "2315600000001"
        assert tracker.rejection_for("2315600000001") is not None

        res = poller.on_order_rejected("2315600000001", "type=C err=N")
        assert res is not None
        assert poller.active is False
        assert guard.fill_pending is False
        # Crucial: cancelled entry must NOT mark real_entry_confirmed=True!
        assert guard.real_entry_confirmed is False

    def test_exit_cancel_sets_position_unknown(self):
        guard = TradingGuard()
        guard.on_entry_sent()
        guard.on_fill_pending("exit")
        poller = FillPoller(guard)
        poller.start("exit", current_position=1, com_available=True, order_seq="2315600000002")

        res = poller.on_order_rejected("2315600000002", "type=N err=Y")
        assert res is not None
        assert res.position_unknown is True
        assert guard.real_entry_confirmed is False
        assert guard.halted is True


def test_single_book_rod_timeout_halts_bot_and_late_cancel_is_inert(monkeypatch):
    """App path: cancel the ROD, halt, and ignore our own later C row."""
    from tests.test_fill_report import make_row
    from tests.test_fill_timeout_restore import SEQ, _make_app

    app = _make_app(monkeypatch)
    cancelled = []
    app._fill_poller = FillPoller(
        app._trading_guard, cancel_order_fn=lambda seq: cancelled.append(seq))
    unknown = []
    app._discord_spy.fill_timeout_position_unknown = (
        lambda action, timeout_s, seq: unknown.append((action, timeout_s, seq)))
    app._fill_tracker.set_on_order_rejected(app._on_real_order_rejected)
    app._fill_tracker.register_order(SEQ, "exit", bar_index=1, sim_price=40000)

    guard = app._trading_guard
    guard.on_entry_sent()
    guard.on_fill_pending("exit")
    app._fill_poller.start(
        "exit", 1, com_available=True, order_seq=SEQ, is_limit_order=True)
    app._on_fill_timeout()

    assert cancelled == [SEQ]
    assert guard.halted is True
    assert guard.real_entry_confirmed is False
    assert app._trading_mode == "semi_auto"
    assert app._live_runner.trading_mode == "semi_auto"
    assert app._fill_timeout_restore_marker is None
    assert any(a == "FILL_TIMEOUT_POSITION_UNKNOWN" and SEQ in r
               for a, r in app._decisions)
    assert not any(a == "FILL_TIMEOUT_DOWNGRADE" for a, _r in app._decisions)
    assert unknown == [("exit", 10.0, SEQ)]
    assert guard.decide("auto", "ENTRY_FILL", "LONG")[0] == guard.BLOCK_HALTED

    frozen = (
        app._trading_mode,
        app._live_runner.trading_mode,
        guard.halted,
        guard.real_entry_confirmed,
        guard.halt_reason,
        guard.fill_pending,
        app.trading_mode_var.get(),
        app._fill_poller.active,
    )
    app._on_new_data(make_row(seq=SEQ, typ="C", err="N"))
    assert (
        app._trading_mode,
        app._live_runner.trading_mode,
        guard.halted,
        guard.real_entry_confirmed,
        guard.halt_reason,
        guard.fill_pending,
        app.trading_mode_var.get(),
        app._fill_poller.active,
    ) == frozen


class _DummyStatefulStrategy(BacktestStrategy):
    kline_type = 0
    kline_minute = 15

    def __init__(self, **kwargs):
        self.ema_period = kwargs.get("ema_period", 50)
        self.atr_stop_mult = kwargs.get("atr_stop_mult", 2.5)
        self.side = None
        self.trailing_stop_price = 0.0
        self.stop_loss_price = 0.0

    def required_bars(self) -> int:
        return 10

    def on_bar(self, bar, data_store, broker) -> None:
        pass


class TestStrategyStatePersistenceAndTickExitMetadata:
    def test_get_and_restore_strategy_state_round_trip(self):
        s1 = _DummyStatefulStrategy(ema_period=60, atr_stop_mult=3.0)
        s1.side = OrderSide.LONG
        s1.trailing_stop_price = 41250.5
        s1.stop_loss_price = 41000.0
        snap = s1.get_state()

        # Config knobs excluded; runtime stop/side included
        assert "ema_period" not in snap
        assert "atr_stop_mult" not in snap
        assert snap["trailing_stop_price"] == 41250.5
        assert snap["stop_loss_price"] == 41000.0

        s2 = _DummyStatefulStrategy(ema_period=80, atr_stop_mult=2.0)
        s2.restore_state(snap)
        assert s2.side == OrderSide.LONG
        assert s2.trailing_stop_price == 41250.5
        assert s2.stop_loss_price == 41000.0
        # Config knobs untouched on restored instance
        assert s2.ema_period == 80
        assert s2.atr_stop_mult == 2.0

    def test_live_runner_persists_and_restores_strategy_state(self, tmp_path):
        strat1 = _DummyStatefulStrategy()
        runner1 = LiveRunner(
            strategy=strat1,
            symbol="TMF00",
            point_value=10,
            bot_name="test_persist",
            log_dir=str(tmp_path),
        )
        # Simulate open long position with active trailing stop
        BrokerContext(runner1.broker).entry("Long", OrderSide.LONG, qty=1)
        runner1.broker.on_bar_close(1, 41050, "2026-12-01 09:00")
        strat1.side = OrderSide.LONG
        strat1.trailing_stop_price = 40820.0
        session_data = runner1._base_session_data()
        assert "strategy_state" in session_data

        strat2 = _DummyStatefulStrategy()
        runner2 = LiveRunner(
            strategy=strat2,
            symbol="TMF00",
            point_value=10,
            bot_name="test_persist",
            log_dir=str(tmp_path),
        )
        runner2.restore_session(session_data)
        assert strat2.side == OrderSide.LONG
        assert strat2.trailing_stop_price == 40820.0

    def test_tick_take_profit_is_sent_as_ioc_market(self, tmp_path, monkeypatch):
        """A tick take-profit carries no limit metadata, so the real order is IOC market."""
        import run_backtest as rb
        from tests.test_fill_timeout_restore import (
            SEQ, _install_order_com, _make_app)

        strat = _DummyStatefulStrategy()
        runner = LiveRunner(
            strategy=strat,
            symbol="TMF00",
            point_value=10,
            bot_name="test_tick_tp",
            log_dir=str(tmp_path),
        )
        runner.state = LiveState.RUNNING
        decisions = []
        runner.on("on_decision", lambda d: decisions.append(d))

        ctx = BrokerContext(runner.broker)
        ctx.entry("Long", OrderSide.LONG, qty=1)
        runner.broker.on_bar_close(1, 41000, "2026-12-01 09:00")
        ctx.exit("TP_SL", "Long", limit=41200, stop=40800)
        runner._bar_index = 2

        res = runner.check_tick_exit(41205, tick_dt="2026-12-01 09:05:00")
        assert res is not None
        assert res["price"] == 41200
        close_decs = [d for d in decisions if d["action"] == "TRADE_CLOSE"]
        assert len(close_decs) == 1
        assert "exit_type" not in close_decs[0]
        assert "exit_limit" not in close_decs[0]

        app = _make_app(monkeypatch)
        _install_order_com(monkeypatch)
        monkeypatch.setattr(rb, "_com_available", True)
        monkeypatch.setattr(rb, "skO", object())
        orders = []
        monkeypatch.setattr(
            rb._broker, "place_order",
            lambda _user, order, _async: orders.append(order) or (SEQ, 0))
        app._futures_account = "ACCT"
        app._trading_mode = "auto"
        app._get_signed_position = lambda: 1
        dec = close_decs[0]
        assert app._send_real_order(
            1, "TM0000", "exit", dec["price"],
            exit_type=dec.get("exit_type", ""),
            exit_limit=dec.get("exit_limit"),
        ) is True
        assert len(orders) == 1
        assert orders[0].sTradeType == 1
        assert orders[0].bstrPrice == "M"
        assert app._fill_poller._is_limit_order is False


class TestMultiRegimeBotVoteLedger:
    def test_two_regime_bots_both_read_shared_votes_without_deleting(self, tmp_path):
        base_vote = tmp_path / "regime_vote.json"
        now = datetime(2026, 12, 1, 4, 58, tzinfo=TZ_TPE)
        write_regime_vote(
            base_vote,
            direction="trending-down",
            source="W3",
            expires_after_session="2026-11-30|NIGHT",
            now=now,
        )
        write_regime_vote(
            base_vote,
            direction="trending-down",
            source="W4",
            expires_after_session="2026-11-30|NIGHT",
            now=now,
        )

        ledger_a = tmp_path / "bot_a" / "regime_vote_ledger.json"
        ledger_b = tmp_path / "bot_b" / "regime_vote_ledger.json"

        # Bot A reads & marks consumed in its own ledger
        votes_a = read_all_regime_votes(base_vote, "2026-11-30|NIGHT", ledger_path=ledger_a)
        assert {v.source for v in votes_a} == {"W3", "W4"}
        consume_all_regime_votes(base_vote, ledger_path=ledger_a, consumed_votes=votes_a)

        # Shared vote files MUST still exist on disk
        assert (tmp_path / "regime_vote_w3.json").exists()
        assert (tmp_path / "regime_vote_w4.json").exists()

        # Bot A sees 0 on second read (deduped by its own ledger)
        assert read_all_regime_votes(base_vote, "2026-11-30|NIGHT", ledger_path=ledger_a) == []

        # Bot B reads the exact same votes cleanly!
        votes_b = read_all_regime_votes(base_vote, "2026-11-30|NIGHT", ledger_path=ledger_b)
        assert {v.source for v in votes_b} == {"W3", "W4"}
        consume_all_regime_votes(base_vote, ledger_path=ledger_b, consumed_votes=votes_b)
        assert read_all_regime_votes(base_vote, "2026-11-30|NIGHT", ledger_path=ledger_b) == []
