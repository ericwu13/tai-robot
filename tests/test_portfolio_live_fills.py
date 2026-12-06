"""Live fill confirmation for the portfolio coordinator.

An accepted order does not move the net book. A seq-matched deal or a
fresh OpenInterest read does. A C reject leaves the net unchanged.
"""

from __future__ import annotations

import json
import os
from datetime import datetime

import pytest

import ast
from pathlib import Path

from scripts.run_portfolio import (
    advance_portfolio_fill_poll,
    auto_start_block_reason,
    bind_portfolio_rejection,
    deal_row_floor_gen,
    feed_strategy_on_tick,
    handle_portfolio_new_data,
    place_portfolio_net_order,
    portfolio_fill_poll_query,
    portfolio_live_tick,
    portfolio_order_prefix,
    raise_order_send_floor,
    reconcile_fresh_open_interest,
    release_portfolio_fill_wait,
)
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.account_monitor import AccountMonitor
from src.live.fill_poller import FillPoller
from src.live.fill_report import RealFillTracker
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec

SEQ = "2315600000099"


class _AlwaysLong1m(BacktestStrategy):
    display_name = "AlwaysLong1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


def _coord(tmp_path, executor):
    runner = LiveRunner(
        strategy=_AlwaysLong1m(),
        symbol="TMF00",
        point_value=10,
        log_dir=str(tmp_path / "live"),
        bot_name="sleeve",
    )
    spec = SleeveSpec(
        "sleeve", "AlwaysLong1m", family="pullback_long", execution_mode="real",
    )
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2,
            enable_regime_overlay=False,
        ),
        specs=[spec],
        sleeves={"sleeve": runner},
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=executor,
    )
    coord.start_all()
    return coord


def _bar(minute: int = 0) -> Bar:
    return Bar(
        "TMF00", datetime(2026, 12, 1, 9, minute),
        41000, 41010, 40990, 41005, 50, 60,
    )


def _deal_row(seq: str, price: str = "41005.000000", *, qty: str = "1",
              deal: str = "") -> str:
    fields = [""] * 48
    fields[2] = "D"
    fields[3] = "N"
    fields[8] = "TM0000"
    fields[11] = price
    fields[20] = qty
    fields[23] = "20261201"
    fields[24] = "09:01:02"
    fields[38] = deal
    fields[47] = seq
    return ",".join(fields)


def _cancel_row(seq: str) -> str:
    fields = [""] * 26
    fields[0] = seq
    fields[2] = "C"
    fields[3] = "N"
    fields[8] = "TM0000"
    fields[23] = "20261201"
    fields[24] = "09:01:02"
    return ",".join(fields)


def test_accept_does_not_move_net_until_seq_fill_and_blocks_adds(tmp_path):
    calls: list[NetOrderIntent] = []

    def _exec(intent: NetOrderIntent) -> str:
        calls.append(intent)
        return SEQ

    coord = _coord(tmp_path, _exec)
    intent = coord.on_1m_bar(_bar())
    assert intent is not None
    assert intent.buy_sell == "BUY"
    assert coord.current_real_net_qty == 0
    assert coord.guard.fill_pending is True
    assert len(calls) == 1

    # Still the same long target. Another buy would increase risk from the
    # unconfirmed book, so it stays blocked.
    assert coord.rebalance(price_hint=41000, now=_bar().dt) is None
    assert len(calls) == 1
    assert coord.current_real_net_qty == 0

    poller = FillPoller(coord.guard)
    tracker = RealFillTracker()
    poller.start("entry", 0, com_available=True, order_seq=SEQ)
    tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")
    handle_portfolio_new_data(coord, tracker, poller, _deal_row(SEQ))

    assert coord.current_real_net_qty == 1
    assert coord.guard.fill_pending is False
    assert coord._pending_order is None


def test_c_reject_leaves_net_unchanged(tmp_path):
    def _exec(intent: NetOrderIntent) -> str:
        return SEQ

    coord = _coord(tmp_path, _exec)
    assert coord.on_1m_bar(_bar()) is not None
    assert coord.current_real_net_qty == 0

    poller = FillPoller(coord.guard)
    tracker = RealFillTracker()
    bind_portfolio_rejection(coord, tracker, poller)
    tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")
    poller.start("entry", 0, com_available=True, order_seq=SEQ)
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))

    assert coord.current_real_net_qty == 0
    assert coord._pending_order is None
    assert coord.guard.fill_pending is False
    assert coord.guard.halted is False
    assert coord.guard.real_entry_confirmed is False


def _error_row(seq: str) -> str:
    fields = [""] * 26
    fields[0] = seq
    fields[2] = "N"
    fields[3] = "Y"
    return ",".join(fields)


def test_second_reject_row_after_the_order_cleared_does_not_halt(tmp_path, caplog):
    from src.live.fill_report import TrackedRejection

    coord = _coord(tmp_path, lambda intent: SEQ)
    assert coord.on_1m_bar(_bar()) is not None
    poller = FillPoller(coord.guard)
    tracker = RealFillTracker()
    bind_portfolio_rejection(coord, tracker, poller)
    tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")
    poller.start("entry", 0, com_available=True, order_seq=SEQ)
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    assert coord._pending_order is None
    assert coord.guard.halted is False
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    handle_portfolio_new_data(coord, tracker, poller, _error_row(SEQ))
    assert coord.guard.halted is False
    # The callback itself, for an order that is no longer pending.
    with caplog.at_level("WARNING", logger="tai_robot.run_portfolio"):
        tracker._on_order_rejected(TrackedRejection(
            seq_no=SEQ, action_type="entry", row_type="C", order_err="N",
            bar_index=0, sim_price=41005,
        ))
    assert coord.guard.halted is False
    assert coord.current_real_net_qty == 0
    assert "not pending" in caplog.text


@pytest.mark.parametrize("action,released", [
    ("entry", True), ("exit", True), ("exit", False),
])
def test_reject_after_open_interest_booked_the_order_does_not_halt(
        tmp_path, action, released):
    coord = _coord(tmp_path, lambda intent: SEQ)
    current, target = (0, 1) if action == "entry" else (1, 0)
    coord.current_real_net_qty = current
    coord._arm_pending(SEQ, NetOrderIntent(
        symbol="TMF00", current_net_qty=current, target_net_qty=target,
        delta_qty=target - current, buy_sell="BUY" if target > current else "SELL",
        qty=1, is_risk_reducing=action == "exit", price_hint=41005,
    ), _bar().dt)
    poller = FillPoller(coord.guard)
    tracker = RealFillTracker()
    bind_portfolio_rejection(coord, tracker, poller)
    tracker.register_order(SEQ, action, 0, 41005, product="TM0000")
    poller.start(action, current, com_available=True, order_seq=SEQ)
    started = poller._start_time
    assert coord.reconcile_account_net(target, reply_gen=5) is True
    assert coord._pending_order is None
    if released:
        # What _process_ui_queue does right after the OpenInterest confirm.
        assert release_portfolio_fill_wait(coord, poller, was_pending=True) is True
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    assert coord.guard.halted is False
    assert coord.current_real_net_qty == target
    assert poller.active is False
    outcome, _ = advance_portfolio_fill_poll(
        coord, poller, now=started + poller.FILL_POLL_TIMEOUT + 1)
    assert outcome == "idle"
    assert coord.guard.halted is False


def test_reconcile_uses_fresh_poll_and_ignores_replies_older_than_fill(tmp_path):
    def _exec(intent: NetOrderIntent) -> str:
        return SEQ

    coord = _coord(tmp_path, _exec)
    coord.on_1m_bar(_bar())
    assert coord.current_real_net_qty == 0

    unread = AccountMonitor()
    assert reconcile_fresh_open_interest(coord, unread, "TMF00") is None
    assert coord.guard.halted is False
    assert coord.current_real_net_qty == 0

    stale = AccountMonitor()
    stale.begin_oi_query()
    stale.set_flat()
    coord.note_oi_floor(stale.oi_query_generation)
    assert reconcile_fresh_open_interest(coord, stale, "TMF00") is None
    assert coord.current_real_net_qty == 0

    fresh = AccountMonitor()
    fresh.begin_oi_query()
    fresh.add_position({
        "product": "TMFK6", "qty": 1, "side": "B", "market": "TF",
    })
    assert reconcile_fresh_open_interest(coord, fresh, "TMF00") is True
    assert coord.current_real_net_qty == 1
    assert coord.guard.fill_pending is False

    # The snapshot that confirmed the fill, and anything older, is not a
    # reason to halt when a later read has not arrived yet.
    assert coord.reconcile_account_net(0, reply_gen=fresh.oi_query_generation) is None
    assert coord.reconcile_account_net(0, reply_gen=stale.oi_query_generation) is None
    assert coord.guard.halted is False
    assert coord.current_real_net_qty == 1

    assert coord.reconcile_account_net(0, reply_gen=fresh.oi_query_generation + 1) is False
    assert coord.guard.halted is True


def test_oi_confirm_stops_fill_poll_before_timeout(tmp_path):
    def _exec(intent: NetOrderIntent) -> str:
        return SEQ

    coord = _coord(tmp_path, _exec)
    assert coord.on_1m_bar(_bar()) is not None
    assert coord.current_real_net_qty == 0

    poller = FillPoller(coord.guard)
    poller.start("entry", 0, com_available=True, order_seq=SEQ)
    started = poller._start_time
    tracker = RealFillTracker()
    tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")

    stale = AccountMonitor()
    stale.begin_oi_query()
    stale.set_flat()
    coord.note_oi_floor(stale.oi_query_generation)
    fresh = AccountMonitor()
    fresh.begin_oi_query()
    fresh.add_position({
        "market": "TF", "product": "TM0000", "side": "B", "qty": 1,
    })
    was_pending = coord._pending_order is not None
    assert reconcile_fresh_open_interest(coord, fresh, "TMF00") is True
    assert coord.current_real_net_qty == 1
    assert release_portfolio_fill_wait(coord, poller, was_pending=was_pending) is True
    assert poller.active is False

    outcome, _delay = advance_portfolio_fill_poll(
        coord, poller, now=started + poller.FILL_POLL_TIMEOUT + 1,
    )
    assert outcome == "idle"
    assert coord.guard.halted is False

    handle_portfolio_new_data(coord, tracker, poller, _deal_row(SEQ))
    assert coord.current_real_net_qty == 1
    assert coord.guard.halted is False
    assert coord.guard.fill_pending is False


def test_same_generation_as_floor_does_not_confirm_pending(tmp_path):
    def _exec(intent: NetOrderIntent) -> str:
        return SEQ

    coord = _coord(tmp_path, _exec)
    assert coord.on_1m_bar(_bar()) is not None
    assert coord.current_real_net_qty == 0
    book = AccountMonitor()
    book.begin_oi_query()
    book.add_position({
        "market": "TF", "product": "TM0000", "side": "B", "qty": 1,
    })
    coord.note_oi_floor(book.oi_query_generation)
    assert reconcile_fresh_open_interest(coord, book, "TMF00") is None
    assert coord.current_real_net_qty == 0
    assert coord._pending_order is not None


def test_history_flag_still_feeds_strategy_after_live_transition():
    assert feed_strategy_on_tick(True, True) is True
    assert feed_strategy_on_tick(True, False) is True
    assert feed_strategy_on_tick(False, True) is False


def test_tm0000_open_interest_reconciles_as_plus_one(tmp_path):
    coord = _coord(tmp_path, lambda intent: None)
    coord.current_real_net_qty = 1
    book = AccountMonitor()
    book.begin_oi_query()
    book.add_position({
        "market": "TF", "product": "TM0000", "side": "B", "qty": 1,
    })
    assert portfolio_order_prefix("TMF00") == "TM"
    assert reconcile_fresh_open_interest(coord, book, "TMF00") is True
    assert coord.guard.halted is False
    assert coord.current_real_net_qty == 1


def test_portfolio_tick_drops_stale_and_closed_and_scales_tmf():
    dropped, prices = portfolio_live_tick(
        tick_age_seconds=121,
        is_history=False,
        history_done=True,
        dt=datetime(2026, 12, 3, 21, 0),
        close=4_100_500,
        bid=4_100_400,
        ask=4_100_600,
        symbol="TMF00",
    )
    assert dropped == "drop"
    assert prices is None

    closed, prices = portfolio_live_tick(
        tick_age_seconds=1,
        is_history=False,
        history_done=True,
        dt=datetime(2026, 12, 3, 14, 50),
        close=4_100_500,
        bid=4_100_400,
        ask=4_100_600,
        symbol="TMF00",
    )
    assert prices is None
    assert closed != "drop"

    verdict, prices = portfolio_live_tick(
        tick_age_seconds=1,
        is_history=False,
        history_done=True,
        dt=datetime(2026, 12, 3, 21, 0),
        close=4_100_500,
        bid=4_100_400,
        ask=4_100_600,
        symbol="TMF00",
    )
    assert verdict == "keep"
    assert prices == (41005, 41004, 41006)


def test_start_all_lock_is_released_on_stop(tmp_path):
    coord = _coord(tmp_path, lambda intent: "SEQ")
    lock = coord.sleeves["sleeve"]._lock_path
    assert os.path.isfile(lock)
    coord.stop_all(keep_position=True)
    assert not os.path.isfile(lock)


def test_auto_start_refused_only_when_the_snapshot_is_missing():
    held = AccountMonitor()
    held.begin_oi_query()
    held.add_position({
        "product": "TMFK6", "qty": 1, "side": "B", "market": "TF",
    })
    # A held book is resume-or-halt, not a start refuse.
    assert auto_start_block_reason(held, "TMF00") == ""

    flat = AccountMonitor()
    flat.begin_oi_query()
    flat.set_flat()
    assert auto_start_block_reason(flat, "TMF00") == ""

    unknown = AccountMonitor()
    assert "not received" in auto_start_block_reason(unknown, "TMF00")


def test_late_seq_fill_does_not_clear_halt(tmp_path):
    def _exec(intent: NetOrderIntent) -> str:
        return SEQ

    coord = _coord(tmp_path, _exec)
    assert coord.on_1m_bar(_bar()) is not None
    seq = coord._pending_order["seq"]
    assert coord.reconcile_account_net(3, reply_gen=9) is False
    assert coord.guard.halted is True
    assert coord.note_seq_fill(seq, 41005, qty=1, oi_gen=9) is True
    assert coord.guard.halted is True
    assert coord.guard.halt_reason


def test_partial_fill_books_qty_then_exit(tmp_path):
    sent: list[NetOrderIntent] = []

    def _exec(intent: NetOrderIntent) -> str:
        sent.append(intent)
        return SEQ

    coord = _coord(tmp_path, _exec)
    intent = NetOrderIntent(
        symbol="TMF00",
        current_net_qty=0,
        target_net_qty=2,
        delta_qty=2,
        buy_sell="BUY",
        qty=2,
        is_risk_reducing=False,
        price_hint=41005,
    )
    coord._arm_pending(SEQ, intent, _bar().dt)
    assert coord.note_seq_fill(SEQ, 41005, qty=1, oi_gen=4) is True
    assert coord.current_real_net_qty == 1
    assert coord._pending_order is not None
    assert coord._pending_order["filled"] == 1
    assert coord._last_book_change_gen == 4
    assert coord.reconcile_account_net(2, reply_gen=4) is None
    assert coord.current_real_net_qty == 1
    assert coord.guard.halted is False
    # Remainder is still pending: a halt-or-partial exception must not send the exit.
    assert coord.rebalance(price_hint=41000, now=datetime(2026, 12, 1, 9, 5)) is None
    assert sent == []
    assert coord.reconcile_account_net(2, reply_gen=5) is True
    assert coord._pending_order is None
    assert coord.current_real_net_qty == 2
    exit_intent = coord.rebalance(price_hint=41000, now=datetime(2026, 12, 1, 9, 6))
    assert exit_intent is not None
    assert exit_intent.buy_sell == "SELL"
    assert exit_intent.is_risk_reducing is True
    assert coord.guard.halted is False


def _two_lot(tmp_path, *, current: int, target: int):
    """Coordinator with one armed 2-lot order, its poller and tracker."""
    coord = _coord(tmp_path, lambda intent: SEQ)
    coord.current_real_net_qty = current
    delta = target - current
    action = "exit" if abs(target) < abs(current) else "entry"
    intent = NetOrderIntent(
        symbol="TMF00", current_net_qty=current, target_net_qty=target,
        delta_qty=delta, buy_sell="BUY" if delta > 0 else "SELL", qty=abs(delta),
        is_risk_reducing=action == "exit", price_hint=41005,
    )
    coord._arm_pending(SEQ, intent, _bar().dt)
    poller = FillPoller(coord.guard)
    tracker = RealFillTracker()
    bind_portfolio_rejection(coord, tracker, poller)
    tracker.register_order(SEQ, action, 0, 41005, qty=abs(delta))
    poller.start(action, current, com_available=True, order_seq=SEQ)
    return coord, poller, tracker


@pytest.mark.parametrize("current,target,booked", [(0, 2, 1), (2, 0, 1), (0, -2, -1)])
def test_partial_fill_then_ioc_cancel_books_the_fill_and_does_not_halt(
        tmp_path, current, target, booked):
    coord, poller, tracker = _two_lot(tmp_path, current=current, target=target)
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"), oi_gen=3)
    assert coord.current_real_net_qty == booked
    assert coord._pending_order is not None
    assert poller.active is True
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    assert coord._pending_order is None
    assert coord.current_real_net_qty == booked
    assert coord.guard.halted is False
    assert coord.guard.fill_pending is False
    assert poller.active is False
    assert release_portfolio_fill_wait(coord, poller, was_pending=True) is True
    outcome, _ = advance_portfolio_fill_poll(
        coord, poller, now=poller._start_time + poller.FILL_POLL_TIMEOUT + 1)
    assert outcome == "idle"
    assert coord.guard.halted is False
    assert coord.reconcile_account_net(booked, reply_gen=4) is True
    assert coord.guard.halted is False


def test_two_deal_rows_fill_a_two_lot_order_and_a_replay_is_ignored(tmp_path):
    coord, poller, tracker = _two_lot(tmp_path, current=0, target=2)
    first = _deal_row(SEQ, deal="0000000001")
    handle_portfolio_new_data(coord, tracker, poller, first)
    assert coord.current_real_net_qty == 1 and poller.active is True
    handle_portfolio_new_data(coord, tracker, poller, _deal_row(SEQ, deal="0000000002"))
    assert coord.current_real_net_qty == 2
    assert coord._pending_order is None
    assert poller.active is False
    handle_portfolio_new_data(coord, tracker, poller, first)
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    assert coord.current_real_net_qty == 2
    assert coord.guard.halted is False


def test_open_interest_at_a_partial_fill_waits_for_the_order_rows(tmp_path):
    coord, poller, tracker = _two_lot(tmp_path, current=0, target=2)
    assert coord.reconcile_account_net(1, reply_gen=5) is None
    assert coord.guard.halted is False
    assert coord.current_real_net_qty == 0
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"), oi_gen=5)
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    assert coord.reconcile_account_net(1, reply_gen=6) is True
    assert coord.current_real_net_qty == 1
    # Outside the book..target range is still a mismatch.
    coord2, _p, _t = _two_lot(tmp_path / "b", current=0, target=2)
    assert coord2.reconcile_account_net(3, reply_gen=5) is False
    assert coord2.guard.halted is True


def test_fill_poll_begins_a_new_oi_generation():
    mon = AccountMonitor()
    mon.begin_oi_query()
    mon.add_position({
        "product": "TM0000", "qty": 1, "side": "B", "market": "TF",
    })
    before = mon.oi_query_generation
    seen: dict = {}

    class _Broker:
        def get_open_interest(self, user, account, flag):
            seen["snapshot"] = mon.oi_snapshot_received
            seen["rows"] = len(mon.positions)
            seen["gen"] = mon.oi_query_generation

    gen = portfolio_fill_poll_query(
        mon, _Broker(), com_available=True, futures_account="TF123", user_id="u",
    )
    assert gen is not None and gen != before
    assert seen["snapshot"] is False
    assert seen["rows"] == 0
    assert seen["gen"] == gen


def test_send_and_own_fill_raise_the_book_floor(tmp_path):
    def _exec(intent: NetOrderIntent) -> str:
        return SEQ

    coord = _coord(tmp_path, _exec)
    mon = AccountMonitor()
    mon.begin_oi_query()
    send_gen = raise_order_send_floor(coord, mon)
    assert deal_row_floor_gen(mon) == send_gen
    assert send_gen == mon.oi_query_generation
    assert coord.oi_reply_confirms(send_gen) is False
    assert coord.oi_reply_confirms(send_gen + 1) is True

    assert coord.on_1m_bar(_bar()) is not None
    assert coord.current_real_net_qty == 0
    # A reply at the send floor must not confirm the still-pending order.
    assert coord.reconcile_account_net(1, reply_gen=send_gen) is None
    assert coord.current_real_net_qty == 0

    fill_gen = send_gen + 3
    tracker = RealFillTracker()
    tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B", qty=1)
    handle_portfolio_new_data(
        coord, tracker, None, _deal_row(SEQ), oi_gen=fill_gen,
    )
    assert coord.current_real_net_qty == 1
    assert coord._last_book_change_gen == fill_gen
    assert coord.reconcile_account_net(0, reply_gen=fill_gen) is None
    assert coord.guard.halted is False


def test_live_wiring_passes_is_history_and_floor_helpers():
    def _calls(path: str):
        tree = ast.parse(Path(path).read_text(encoding="utf-8"))
        found = []
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            name = func.attr if isinstance(func, ast.Attribute) else getattr(func, "id", "")
            args = []
            for arg in node.args:
                if isinstance(arg, ast.Name):
                    args.append(arg.id)
                elif isinstance(arg, ast.Attribute):
                    args.append(arg.attr)
            found.append((name, tuple(args)))
        return found

    run_calls = _calls("scripts/run_portfolio.py")
    assert any(name == "portfolio_fill_poll_query" for name, _args in run_calls)
    assert any(name == "raise_order_send_floor" for name, _args in run_calls)
    assert any(name == "deal_row_floor_gen" for name, _args in run_calls)
    assert any(name == "note_book_change" for name, _args in run_calls)
    assert any(
        name == "feed_strategy_on_tick" and "is_history" in args
        for name, args in run_calls
    )
    coord_calls = _calls("src/portfolio/coordinator.py")
    assert any(name == "note_book_change" for name, _args in coord_calls)
    assert any(name == "oi_reply_confirms" for name, _args in coord_calls)
    # Both compare sites use the one method.
    assert sum(1 for name, _args in coord_calls if name == "oi_reply_confirms") >= 2


class _Order:
    def __init__(self) -> None:
        self.bstrFullAccount = ""
        self.bstrStockNo = ""
        self.sBuySell = 0
        self.sTradeType = 0
        self.bstrPrice = ""
        self.sDayTrade = 0
        self.nQty = 0
        self.sNewClose = 0
        self.sReserved = 0


class _Broker:
    def __init__(self) -> None:
        self.order = None

    def place_order(self, user, order, flag):
        self.order = order
        self.user = user
        return "SEQ-SENT", 0


def _intent() -> NetOrderIntent:
    return NetOrderIntent(
        symbol="TMF00",
        current_net_qty=0,
        target_net_qty=1,
        delta_qty=1,
        buy_sell="BUY",
        qty=1,
        is_risk_reducing=False,
        price_hint=41000,
    )


def _send(intent: NetOrderIntent):
    broker = _Broker()
    seq = place_portfolio_net_order(
        intent,
        futures_account="TF123",
        user_id="user-1",
        max_net_lots=3,
        broker=broker,
        order_factory=_Order,
        com_available=True,
    )
    assert seq == "SEQ-SENT"
    return broker.order


def test_target_zero_order_is_close_only():
    order = _send(NetOrderIntent(
        symbol="TMF00",
        current_net_qty=1,
        target_net_qty=0,
        delta_qty=-1,
        buy_sell="SELL",
        qty=1,
        is_risk_reducing=True,
        price_hint=41000,
    ))
    assert order.sNewClose == 1


def test_opening_order_is_new():
    order = _send(_intent())
    assert order.sNewClose == 0


def test_auto_mode_resolves_symbol_and_sends():
    broker = _Broker()
    tracker = RealFillTracker()
    from src.live.trading_guard import TradingGuard
    poller = FillPoller(TradingGuard())
    seq = place_portfolio_net_order(
        _intent(),
        futures_account="TF123",
        user_id="user-1",
        max_net_lots=3,
        broker=broker,
        order_factory=_Order,
        com_available=True,
        tracker=tracker,
        poller=poller,
    )
    assert seq == "SEQ-SENT"
    assert broker.order.bstrStockNo == "TM0000"
    assert broker.order.sBuySell == 0
    assert broker.order.nQty == 1
    assert broker.user == "user-1"
    assert poller.active is True
    assert poller.action_type == "entry"


def test_symbol_resolution_error_is_not_swallowed(monkeypatch):
    import run_backtest as rb

    def _missing(symbol: str) -> str:
        raise AttributeError(symbol)

    monkeypatch.setattr(rb, "resolve_order_symbol", _missing)
    with pytest.raises(AttributeError):
        place_portfolio_net_order(
            _intent(),
            futures_account="TF123",
            user_id="user-1",
            max_net_lots=3,
            broker=_Broker(),
            order_factory=_Order,
            com_available=True,
        )


# ── #421: a fill-timeout halt lifts on the order's own late fill ──


def _timed_out(tmp_path, *, current: int, target: int, filled_first: bool = False):
    """Armed order whose fill poll timed out and halted."""
    coord = _coord(tmp_path, lambda intent: SEQ)
    calls: list[tuple[str, bool]] = []
    coord._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
    coord.current_real_net_qty = current
    delta = target - current
    action = "exit" if abs(target) < abs(current) else "entry"
    coord._arm_pending(SEQ, NetOrderIntent(
        symbol="TMF00", current_net_qty=current, target_net_qty=target,
        delta_qty=delta, buy_sell="BUY" if delta > 0 else "SELL", qty=abs(delta),
        is_risk_reducing=action == "exit", price_hint=41005,
        reason="rebalance: test",
    ), _bar().dt)
    poller = FillPoller(coord.guard, timeout=10)
    tracker = RealFillTracker()
    bind_portfolio_rejection(coord, tracker, poller)
    tracker.register_order(SEQ, action, 0, 41005, qty=abs(delta))
    poller.start(action, current, com_available=True, order_seq=SEQ)
    if filled_first:
        handle_portfolio_new_data(
            coord, tracker, poller, _deal_row(SEQ, deal="0000000001"), oi_gen=3)
    poller._start_time = 0
    assert advance_portfolio_fill_poll(coord, poller, now=10)[0] == "timeout"
    assert coord.guard.halted is True
    return coord, poller, tracker, calls


@pytest.mark.parametrize("current,target", [(0, 1), (1, 0), (0, -1)])
def test_own_late_fill_then_matching_open_interest_lifts_the_timeout_halt(
        tmp_path, current, target):
    coord, poller, tracker, calls = _timed_out(tmp_path, current=current, target=target)
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"), oi_gen=7)
    assert coord.current_real_net_qty == target
    assert coord._pending_order is None
    # The fill alone does not lift it: OpenInterest must agree first.
    assert coord.guard.halted is True
    assert coord.reconcile_account_net(target, reply_gen=7) is None
    assert coord.guard.halted is True
    assert coord.reconcile_account_net(target, reply_gen=8) is True
    assert coord.guard.halted is False
    assert any("RECOVERED" in msg and priority for msg, priority in calls)
    state = tmp_path / "portfolio" / "portfolio_state.json"
    assert json.loads(state.read_text(encoding="utf-8"))["guard_halted"] is False


def test_open_interest_at_the_target_after_a_timeout_lifts_the_halt(tmp_path):
    coord, _poller, _tracker, calls = _timed_out(tmp_path, current=0, target=1)
    assert coord.reconcile_account_net(1, reply_gen=5) is True
    assert coord.current_real_net_qty == 1
    assert coord.guard.halted is False
    assert any("RECOVERED" in msg for msg, _p in calls)


def test_partial_fill_then_cancel_after_a_timeout_lifts_the_halt(tmp_path):
    coord, poller, tracker, _calls = _timed_out(
        tmp_path, current=0, target=2, filled_first=True)
    assert coord.current_real_net_qty == 1
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    assert coord._pending_order is None
    assert coord.guard.halted is True
    assert coord.reconcile_account_net(1, reply_gen=4) is True
    assert coord.guard.halted is False


def test_late_fill_after_a_hand_close_stays_halted(tmp_path):
    coord, poller, tracker, _calls = _timed_out(tmp_path, current=0, target=1)
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"), oi_gen=7)
    # The operator closed the lot by hand after the halt alert.
    assert coord.reconcile_account_net(0, reply_gen=8) is False
    assert coord.guard.halted is True
    reason = coord.guard.halt_reason
    assert "mismatch" in reason
    assert coord.reconcile_account_net(1, reply_gen=9) is True
    assert coord.guard.halted is True
    assert coord.guard.halt_reason == reason


def test_zero_fill_reject_after_a_timeout_stays_halted(tmp_path):
    coord, poller, tracker, _calls = _timed_out(tmp_path, current=0, target=1)
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))
    assert coord.reconcile_account_net(0, reply_gen=8) in (True, None)
    assert coord.guard.halted is True


def test_a_halt_that_was_already_set_is_not_lifted_by_the_late_fill(tmp_path):
    coord = _coord(tmp_path, lambda intent: SEQ)
    assert coord.on_1m_bar(_bar()) is not None
    poller = FillPoller(coord.guard, timeout=10)
    tracker = RealFillTracker()
    tracker.register_order(SEQ, "entry", 0, 41005)
    poller.start("entry", 0, com_available=True, order_seq=SEQ)
    coord.guard.on_position_unknown("position_unknown: operator check")
    poller._start_time = 0
    assert advance_portfolio_fill_poll(coord, poller, now=10)[0] == "timeout"
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"), oi_gen=7)
    assert coord.current_real_net_qty == 1
    assert coord.reconcile_account_net(1, reply_gen=8) is True
    assert coord.guard.halted is True
