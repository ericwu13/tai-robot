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


@pytest.mark.parametrize("current,target,side", [(2, 1, "SELL"), (-2, -1, "BUY"), (3, 1, "SELL")])
def test_same_side_reduce_is_close_only(current, target, side):
    # 2 (auto) would open the other side if the account holds less than the book.
    delta = target - current
    order = _send(NetOrderIntent(
        symbol="TMF00",
        current_net_qty=current,
        target_net_qty=target,
        delta_qty=delta,
        buy_sell=side,
        qty=abs(delta),
        is_risk_reducing=True,
        price_hint=41000,
    ))
    assert order.sNewClose == 1


def test_new_close_values_by_book_change():
    from scripts.run_portfolio import portfolio_order_new_close

    assert portfolio_order_new_close(0, 1) == 0
    assert portfolio_order_new_close(1, 2) == 0
    assert portfolio_order_new_close(-1, -2) == 0
    assert portfolio_order_new_close(1, 0) == 1
    assert portfolio_order_new_close(-2, 0) == 1
    assert portfolio_order_new_close(2, 1) == 1
    assert portfolio_order_new_close(-3, -1) == 1
    # A cross is never sent by rebalance; it keeps auto.
    assert portfolio_order_new_close(1, -1) == 2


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


# ── live process wiring (#424) ───────────────────────────────────────

def _write_cfg(tmp_path) -> Path:
    cfg = tmp_path / "portfolio.yaml"
    cfg.write_text(
        "portfolio:\n"
        "  symbol: TMF00\n"
        f"  log_dir: \"{(tmp_path / 'live').as_posix()}\"\n"
        f"  state_dir: \"{(tmp_path / 'state').as_posix()}\"\n"
        "sleeves:\n"
        "  - id: s1\n"
        "    strategy: AlwaysLong1m\n"
        "    mode: real\n",
        encoding="utf-8",
    )
    return cfg


class _FakeTcl:
    """Tcl interpreter stand-in. Widget code calls it; nothing needs a display."""

    def __init__(self) -> None:
        self.vars: dict = {}

    def call(self, *args, **kwargs):
        return "1"

    def getboolean(self, value):
        return str(value) in ("1", "true", "True")

    def getint(self, value):
        try:
            return int(value)
        except (TypeError, ValueError):
            return 1

    def getdouble(self, value):
        try:
            return float(value)
        except (TypeError, ValueError):
            return 1.0

    def globalgetvar(self, name):
        return self.vars.get(name, "")

    def globalsetvar(self, name, value):
        self.vars[name] = "" if value is None else value
        return self.vars[name]

    def splitlist(self, raw):
        return ()

    def createcommand(self, *args, **kwargs):
        return "cmd"

    def deletecommand(self, *args, **kwargs):
        return None

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)

        def _call(*_args, **_kwargs):
            return "1"

        return _call


class _TkSched:
    """Virtual ``root.after`` / ``mainloop``. Stops after a few seconds of timer time."""

    LIMIT_MS = 6000

    def __init__(self) -> None:
        self.events: list[tuple] = []
        self.t = 0
        self.seq = 0
        self.stop = False
        self.restart_ms: list[int] = []

    def after(self, ms, fn=None, *args):
        self.seq += 1
        token = self.seq
        if getattr(fn, "__name__", "") == "_restart_tick":
            self.restart_ms.append(int(ms))
        if callable(fn):
            self.events.append((self.t + int(ms or 0), self.seq, fn, args))
        return token

    def cancel(self, token) -> None:
        self.events = [event for event in self.events if event[1] != token]

    def run(self) -> None:
        steps = 0
        while not self.stop and self.events and steps < 20000:
            steps += 1
            self.events.sort()
            when, _seq, fn, args = self.events.pop(0)
            if when > self.LIMIT_MS:
                break
            self.t = when
            fn(*args)


def install_headless_tk(monkeypatch):
    """Replace ``tk.Tk`` with a root that never opens a display.

    Same idea as the ``_Root`` fakes in the headless tests: the app still
    runs ``BacktestApp.__init__`` (and its UI drain) on real widget classes.
    Those classes talk to ``_FakeTcl`` instead of a window server.
    """
    import tkinter as tk

    holder: dict = {}

    class _HeadlessTk(tk.Tk):
        def __init__(self, *args, **kwargs):
            self.tk = _FakeTcl()
            self.children = {}
            self._w = "."
            self.master = None
            self._last_child_ids = None
            self._tclCommands = []
            self._sched = _TkSched()
            holder["sched"] = self._sched
            # StringVar() with no master uses this, the same way Tk.__init__ does.
            tk._default_root = self

        def _root(self):
            return self

        def after(self, ms, fn=None, *args):
            return self._sched.after(ms, fn, *args)

        def after_cancel(self, token):
            self._sched.cancel(token)

        def after_idle(self, fn, *args):
            return self.after(0, fn, *args)

        def mainloop(self, n=0):
            self._sched.run()

        def quit(self):
            self._sched.stop = True

        def destroy(self):
            self._sched.stop = True

        def withdraw(self):
            return None

        def title(self, *args):
            return None

        def geometry(self, *args):
            return None if args else "800x600+0+0"

        def minsize(self, *args):
            return None

        def maxsize(self, *args):
            return None

        def protocol(self, *args, **kwargs):
            return None

        def update(self):
            return None

        def update_idletasks(self):
            return None

        def winfo_fpixels(self, *_args):
            return 96.0

        def winfo_exists(self):
            return 1

        def winfo_screenwidth(self):
            return 1920

        def winfo_screenheight(self):
            return 1080

        def bind(self, *args, **kwargs):
            return ""

        def bind_class(self, *args, **kwargs):
            return ""

        def option_add(self, *args, **kwargs):
            return None

    monkeypatch.setattr(tk, "_default_root", tk._default_root, raising=False)
    monkeypatch.setattr(tk, "Tk", _HeadlessTk)
    return holder


class _ComLib:
    """Stand-in for one SKCOM library. Methods return 0 unless named."""

    def __init__(self, **answers):
        self._answers = answers

    def __getattr__(self, name: str):
        if name.startswith("_"):
            raise AttributeError(name)
        answer = self._answers.get(name, 0)

        def _call(*_args, **_kwargs):
            return answer

        return _call


def test_real_portfolio_app_boots_past_login_in_paper_and_auto(tmp_path, monkeypatch):
    """The real ``_PortfolioSkcomApp`` drains the UI queue inside ``super().__init__``.

    Only the COM libraries are faked. The first account-reply pass has to
    run on that constructor drain, not after it returns.
    """
    import queue
    import traceback

    import run_backtest as rb
    import scripts.run_portfolio as rp
    import src.live.headless_app as ha
    from src.live.discord_notify import DiscordNotifier

    _no_signals(monkeypatch)
    logs: list[str] = []
    monkeypatch.setattr(rb, "_log", lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(rb, "_safe_log", lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(rb, "_log_debug", lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(rb, "_discord", None)
    monkeypatch.setattr(rb, "_load_settings", lambda: {
        "user_id": "U1",
        "password": "secret",
        "discord_bot_token": "token",
        "discord_channel_id": "1",
    })
    monkeypatch.setenv("TAI_USER_ID", "U1")
    monkeypatch.setenv("TAI_PASSWORD", "secret")
    posts: list[str] = []
    monkeypatch.setattr(DiscordNotifier, "_deliver",
                        lambda self, content, target: posts.append(content) or True)
    from src.live import account_monitor as am
    monkeypatch.setattr(am, "_last_oi_query_mono", None)

    order = _ComLib()

    def _open_interest(*_args, **_kwargs):
        rb._ui_queue.put(("open_interest", "001,查無資料"))
        rb._ui_queue.put(("open_interest", "##"))
        return 0

    order.GetOpenInterestGW = _open_interest

    def _future_rights(*_args, **_kwargs):
        # The full account net is past the app's default daily loss limit.
        row = ["0"] * 40
        row[0], row[6], row[11] = "100000", "79000", "-21000"
        rb._ui_queue.put(("future_rights", ",".join(row)))
        return 0

    order.GetFutureRights = _future_rights

    def _init_com() -> None:
        rb._com_available = True
        rb._com_released = False
        rb.skC = _ComLib()
        rb.skQ = _ComLib(SKQuoteLib_IsConnected=1)
        rb.skR = _ComLib()
        rb.skO = order

    monkeypatch.setattr(rb, "_init_com", _init_com)
    monkeypatch.setattr(rb, "register_com_events", lambda: None)

    drains: list[bool] = []
    real_apply = rp.apply_portfolio_account_replies

    def _spy(app, symbol, clock):
        frames = traceback.extract_stack()
        drains.append(any(
            fr.name == "__init__" and fr.filename.endswith("run_backtest.py")
            for fr in frames
        ))
        assert hasattr(app, "_portfolio_loop_errors")
        assert hasattr(app, "_portfolio_coord")
        assert hasattr(app, "_portfolio_fill_tracker")
        assert hasattr(app, "_portfolio_stopping")
        return real_apply(app, symbol, clock)

    monkeypatch.setattr(rp, "apply_portfolio_account_replies", _spy)
    install_headless_tk(monkeypatch)

    built: list[str] = []
    seen_modes: list[str] = []
    real_boot = ha._boot

    def _boot(policy, need_com, app_cls=None):
        app, code = real_boot(policy, need_com, app_cls=app_cls)
        if app is not None:
            built.append(type(app).__name__)
            seen_modes.append(app._trading_mode)
        return app, code

    monkeypatch.setattr(ha, "_boot", _boot)

    saved_com = (
        rb._com_available, rb._com_released, rb.skC, rb.skQ, rb.skR, rb.skO, rb._discord,
    )

    def _prime_queue() -> None:
        while True:
            try:
                rb._ui_queue.get_nowait()
            except queue.Empty:
                break
        rb._ui_queue.put(("conn", "ready"))
        rb._ui_queue.put(("account", "TF,0001,,123456"))

    cfg = tmp_path / "portfolio.yaml"
    cfg.write_text(
        "portfolio:\n"
        "  symbol: TMF00\n"
        f"  log_dir: \"{(tmp_path / 'live').as_posix()}\"\n"
        f"  state_dir: \"{(tmp_path / 'state').as_posix()}\"\n"
        "sleeves:\n"
        "  - id: s1\n"
        "    strategy: M1SmaCrossStrategy\n"
        "    mode: real\n",
        encoding="utf-8",
    )
    try:
        for mode in ("paper", "auto"):
            _prime_queue()
            drains.clear()
            built.clear()
            seen_modes.clear()
            logs.clear()
            rb._discord = None
            code = rp._run_live_single_skcom(cfg, mode, login_timeout_s=8)
            text = "\n".join(logs)
            assert code == 0, text
            assert built == ["_PortfolioSkcomApp"]
            assert seen_modes == [mode]
            assert drains and drains[0] is True
            assert "登入成功" in text
            assert "Subscribed single SKCOM" in text
            # Only the coordinator judges the daily loss limit (its text says 今日損益).
            assert mode == "paper" or "帳戶資料 Account: equity=79000" in text
            assert not [p for p in posts if "淨損益: -21,000" in p]
    finally:
        while True:
            try:
                rb._ui_queue.get_nowait()
            except queue.Empty:
                break
        (
            rb._com_available, rb._com_released, rb.skC, rb.skQ, rb.skR, rb.skO, rb._discord,
        ) = saved_com


def _pin_portfolio_boot_clock(monkeypatch) -> None:
    """Keep paper-restart boot on the test bar's DAY session.

    ``_start_portfolio`` calls ``flatten_session_end_after_resume()``
    with no ``now``. That reads ``coordinator._now_tpe``, which uses
    ``datetime.now``. Inside 04:58–05:00 or 13:43–13:45 TPE the restored
    LONG is flattened before the snapshot.
    """
    import src.portfolio.coordinator as coordinator

    pinned = datetime(2026, 12, 3, 9, 5)

    def _now_tpe(now=None):
        moment = pinned if now is None else now
        tz = coordinator._TZ_TPE
        if moment.tzinfo is None:
            return moment.replace(tzinfo=tz)
        return moment.astimezone(tz)

    monkeypatch.setattr(coordinator, "_now_tpe", _now_tpe)


def test_paper_child_start_keeps_long_and_schedules_restart(tmp_path, monkeypatch):
    """Paper ``_wait_account`` starts with no OpenInterest read.

    The child must come back LONG x1, and the recovered alert must say
    kept. ``_start_portfolio`` must schedule ``_restart_tick``; without
    that line this boot never records the callback.
    """
    import queue

    import run_backtest as rb
    import src.portfolio.restart as pr
    from scripts.run_portfolio import build_coordinator_from_config
    from src.live.degraded_restart import save_auto_restart
    from src.live.discord_notify import DiscordNotifier
    from src.portfolio.restart import RESTART_POLL_MS

    _no_signals(monkeypatch)
    _pin_portfolio_boot_clock(monkeypatch)
    strategies = tmp_path / "strategies"
    strategies.mkdir()
    (strategies / "always_long.py").write_text(
        "from src.backtest.strategy import BacktestStrategy\n"
        "from src.backtest.broker import OrderSide\n"
        "class AlwaysLong1m(BacktestStrategy):\n"
        "    display_name = 'AlwaysLong1m'\n"
        "    kline_type = 0\n"
        "    kline_minute = 1\n"
        "    def required_bars(self):\n"
        "        return 1\n"
        "    def on_bar(self, bar, data_store, broker):\n"
        "        if broker.position_size == 0:\n"
        "            broker.entry('Long', OrderSide.LONG, qty=1)\n",
        encoding="utf-8",
    )
    cfg = tmp_path / "portfolio.yaml"
    cfg.write_text(
        "portfolio:\n"
        "  symbol: TMF00\n"
        f"  log_dir: \"{(tmp_path / 'live').as_posix()}\"\n"
        f"  state_dir: \"{(tmp_path / 'state').as_posix()}\"\n"
        f"  strategies_dir: \"{strategies.as_posix()}\"\n"
        "sleeves:\n"
        "  - id: s1\n"
        "    strategy: AlwaysLong1m\n"
        "    mode: real\n",
        encoding="utf-8",
    )
    parent = build_coordinator_from_config(cfg, mode_override="paper")
    parent.start_all()
    opened = datetime(2026, 12, 3, 9, 0)
    assert parent.on_1m_bar(
        Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
    ) is not None
    assert parent.current_real_net_qty == 1
    assert parent.sleeves["s1"].broker.position_size == 1
    parent.stop_all(keep_position=True)
    save_auto_restart(str(parent.state_dir), "2026-12-03|DAY")

    snap: dict = {}
    real_live = pr.on_portfolio_ticks_live

    def _live(app, symbol):
        coord = app._portfolio_coord
        runner = coord.sleeves["s1"]
        side = runner.broker.position_side
        snap["net"] = int(coord.current_real_net_qty)
        snap["qty"] = int(runner.broker.position_size)
        snap["side"] = getattr(side, "value", side)
        return real_live(app, symbol)

    monkeypatch.setattr(pr, "on_portfolio_ticks_live", _live)
    recovered: list[str] = []
    real_recovered = DiscordNotifier.degraded_restart_recovered

    def _recovered(self, *, strategy, position, mode, session_key):
        recovered.append(position)
        return real_recovered(
            self, strategy=strategy, position=position, mode=mode,
            session_key=session_key)

    monkeypatch.setattr(DiscordNotifier, "degraded_restart_recovered", _recovered)
    monkeypatch.setattr(DiscordNotifier, "_deliver", lambda self, content, target: True)
    tk_holder = install_headless_tk(monkeypatch)
    monkeypatch.setattr(rb, "_discord", None)
    monkeypatch.setattr(rb, "_log", lambda msg: None)
    monkeypatch.setattr(rb, "_safe_log", lambda msg: None)
    monkeypatch.setattr(rb, "_log_debug", lambda msg: None)
    monkeypatch.setattr(rb, "_load_settings", lambda: {
        "user_id": "U1",
        "password": "secret",
        "discord_bot_token": "token",
        "discord_channel_id": "1",
    })
    monkeypatch.setenv("TAI_USER_ID", "U1")
    monkeypatch.setenv("TAI_PASSWORD", "secret")
    order = _ComLib()

    def _open_interest(*_a, **_k):
        rb._ui_queue.put(("open_interest", "001,查無資料"))
        rb._ui_queue.put(("open_interest", "##"))
        return 0

    order.GetOpenInterestGW = _open_interest

    def _init_com() -> None:
        rb._com_available = True
        rb._com_released = False
        rb.skC = _ComLib()
        rb.skQ = _ComLib(SKQuoteLib_IsConnected=1)
        rb.skR = _ComLib()
        rb.skO = order

    monkeypatch.setattr(rb, "_init_com", _init_com)
    monkeypatch.setattr(rb, "register_com_events", lambda: None)
    saved_com = (
        rb._com_available, rb._com_released, rb.skC, rb.skQ, rb.skR, rb.skO, rb._discord,
    )
    while True:
        try:
            rb._ui_queue.get_nowait()
        except queue.Empty:
            break
    rb._ui_queue.put(("conn", "ready"))
    rb._ui_queue.put(("account", "TF,0001,,123456"))
    import scripts.run_portfolio as rp
    try:
        code = rp._run_live_single_skcom(cfg, "paper", login_timeout_s=8)
    finally:
        while True:
            try:
                rb._ui_queue.get_nowait()
            except queue.Empty:
                break
        (
            rb._com_available, rb._com_released, rb.skC, rb.skQ, rb.skR, rb.skO, rb._discord,
        ) = saved_com
    assert code == 0
    assert snap == {"net": 1, "qty": 1, "side": "LONG"}
    assert recovered == ["real LONG x1 kept"]
    # Start schedules the poll, and the poll schedules the next one.
    # Either line removed leaves this list short.
    scheduled = tk_holder["sched"].restart_ms
    assert scheduled[:2] == [RESTART_POLL_MS, RESTART_POLL_MS]


def test_live_run_boots_com_and_exits_no_com_without_it(tmp_path, monkeypatch):
    import run_backtest as rb
    from scripts.run_portfolio import _run_live_single_skcom
    from src.live.headless import EXIT_NO_COM

    calls: list[str] = []
    monkeypatch.setattr(rb, "_mark_process_booted", lambda: calls.append("booted"))
    monkeypatch.setattr(rb, "_init_com", lambda: calls.append("init_com"))
    monkeypatch.setattr(rb, "_com_available", False)
    monkeypatch.setattr(rb, "register_com_events", lambda: calls.append("events"))
    assert _run_live_single_skcom(_write_cfg(tmp_path), "paper") == EXIT_NO_COM
    assert calls == ["booted", "init_com"]


def test_boot_registers_com_events_before_the_portfolio_app(monkeypatch):
    import run_backtest as rb
    import src.live.headless_app as ha
    from src.live.headless import EXIT_OK, HeadlessPolicy

    calls: list[str] = []

    def _init() -> None:
        calls.append("init_com")
        monkeypatch.setattr(rb, "_com_available", True)

    class _Root:
        pass

    class _App:
        def __init__(self, root, policy) -> None:
            calls.append("app")
            self.root = root
            self.policy = policy

    monkeypatch.setattr(rb, "_mark_process_booted", lambda: calls.append("booted"))
    monkeypatch.setattr(rb, "_init_com", _init)
    monkeypatch.setattr(rb, "register_com_events", lambda: calls.append("events"))
    monkeypatch.setattr(ha.tk, "Tk", lambda: calls.append("tk") or _Root())
    policy = HeadlessPolicy(allow_existing_position=False)
    app, code = ha._boot(policy, need_com=True, app_cls=_App)
    assert code == EXIT_OK
    assert isinstance(app, _App) and app.policy is policy
    assert calls == ["booted", "init_com", "events", "tk", "app"]
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    body = text[text.find("def _run_live_single_skcom"):]
    assert "app_cls=_PortfolioSkcomApp" in body
    assert "tk.Tk()" not in body
    assert "_teardown(app)" in body


def _sleeve_coord(tmp_path, name: str = "s1") -> PortfolioCoordinator:
    runner = LiveRunner(
        strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name=name,
    )
    return PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(symbol="TMF00", enable_regime_overlay=False),
        specs=[SleeveSpec(name, "AlwaysLong1m", execution_mode="real")],
        sleeves={name: runner},
        state_dir=tmp_path / "portfolio",
        execution_mode="paper",
    )


def test_refused_start_leaves_the_other_process_sleeve_files(tmp_path, monkeypatch):
    from scripts.run_portfolio import begin_portfolio, end_portfolio

    coord = _sleeve_coord(tmp_path)
    runner = coord.sleeves["s1"]
    os.makedirs(runner.bot_dir, exist_ok=True)
    lock = Path(runner._lock_path)
    session = Path(runner._session_path)
    lock.write_text("616161", encoding="utf-8")
    session.write_text('{"held": "by the running process"}', encoding="utf-8")
    monkeypatch.setattr(
        LiveRunner, "_pid_alive", staticmethod(lambda pid: int(pid) == 616161),
    )
    lifecycle = {"started": False}
    refusal = begin_portfolio(coord, lifecycle)
    assert "616161" in refusal
    assert lifecycle["started"] is False
    end_portfolio(coord, lifecycle)
    assert lock.read_text(encoding="utf-8") == "616161"
    assert session.read_text(encoding="utf-8") == '{"held": "by the running process"}'
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    start = text[text.find("def _start_portfolio"):]
    assert "begin_portfolio(" in start[:900]
    assert "EXIT_DEPLOY_REFUSED" in start[:900]


def test_exit_before_start_does_not_overwrite_sleeve_sessions(tmp_path):
    from scripts.run_portfolio import begin_portfolio, end_portfolio

    coord = _sleeve_coord(tmp_path)
    runner = coord.sleeves["s1"]
    os.makedirs(runner.bot_dir, exist_ok=True)
    session = Path(runner._session_path)
    session.write_text('{"saved": "last run"}', encoding="utf-8")
    # Login failed: start_all never ran.
    end_portfolio(coord, {"started": False})
    assert session.read_text(encoding="utf-8") == '{"saved": "last run"}'
    assert not os.path.isfile(runner._lock_path)

    lifecycle = {"started": False}
    assert begin_portfolio(coord, lifecycle) == ""
    assert lifecycle["started"] is True
    assert os.path.isfile(runner._lock_path)
    end_portfolio(coord, lifecycle)
    assert not os.path.isfile(runner._lock_path)


def test_portfolio_builds_the_notifier_from_settings_and_flushes(monkeypatch):
    import run_backtest as rb
    from scripts.run_portfolio import (
        flush_portfolio_discord, open_portfolio_discord, portfolio_discord_alert,
    )
    from src.live.discord_notify import FLUSH_EXIT_TIMEOUT_S, DiscordNotifier

    monkeypatch.setattr(rb, "_discord", None)
    monkeypatch.setattr(rb, "_load_settings", lambda: {
        "discord_bot_token": "tok", "discord_channel_id": "123",
    })
    notifier = open_portfolio_discord("TMF00")
    assert isinstance(notifier, DiscordNotifier)
    assert notifier.enabled is True
    assert rb._discord is notifier
    # A second call (the per-bot path's "already installed") keeps it.
    assert open_portfolio_discord("TMF00") is notifier

    class _Fake:
        enabled = True

        def __init__(self) -> None:
            self.sent: list[tuple[str, bool]] = []
            self.flushed: list[float] = []

        def notify(self, message: str, *, priority: bool = False) -> None:
            self.sent.append((message, priority))

        def flush(self, timeout_s: float = 5.0) -> bool:
            self.flushed.append(timeout_s)
            return True

    fake = _Fake()
    monkeypatch.setattr(rb, "_discord", fake)
    portfolio_discord_alert(rb._discord, "[PORTFOLIO] HALT", priority=True)
    assert fake.sent == [("[PORTFOLIO] HALT", True)]
    assert flush_portfolio_discord() is True
    assert fake.flushed == [FLUSH_EXIT_TIMEOUT_S]


def test_no_discord_settings_leaves_alerts_off(monkeypatch):
    import run_backtest as rb
    from scripts.run_portfolio import flush_portfolio_discord, open_portfolio_discord

    monkeypatch.setattr(rb, "_discord", None)
    monkeypatch.setattr(rb, "_load_settings", lambda: {})
    assert open_portfolio_discord("TMF00") is None
    assert flush_portfolio_discord() is True


def _cfg_coord(cfg):
    from scripts.run_portfolio import build_coordinator_from_config

    return build_coordinator_from_config(
        cfg, mode_override="auto", strategy_catalog={"AlwaysLong1m": _AlwaysLong1m},
        net_broker_executor=lambda intent: "SEQ",
    )


def _halted_cfg(tmp_path) -> Path:
    """Saved net 0, broker OI +1 at start: a persisted position_unknown halt."""
    cfg = _write_cfg(tmp_path)
    coord = _cfg_coord(cfg)
    assert coord.start_all(broker_net_qty=1, oi_known=True) == "halted"
    coord.stop_all(keep_position=True)
    assert _cfg_coord(cfg).guard.halted is True
    return cfg


def _sleeve_position(path: Path) -> tuple:
    raw = json.loads(path.read_text(encoding="utf-8"))
    broker = raw.get("broker") or {}
    return broker.get("position_size"), broker.get("position_side")


def test_halted_restart_does_not_rewrite_sleeve_session(tmp_path):
    """A halted resume must not feed or save sleeves that were not restored."""
    from scripts.run_portfolio import build_coordinator_from_config, clear_portfolio_halt

    cfg = _write_cfg(tmp_path)

    def _coord(mode, sent=None):
        def _exec(intent):
            if sent is not None:
                sent.append((intent.buy_sell, intent.qty))
            return "SEQ"

        return build_coordinator_from_config(
            cfg, mode_override=mode,
            strategy_catalog={"AlwaysLong1m": _AlwaysLong1m},
            net_broker_executor=_exec,
        )

    coord = _coord("paper")
    coord.start_all()
    opened = datetime(2026, 12, 3, 9, 0)
    assert coord.on_1m_bar(
        Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
    ) is not None
    assert coord.current_real_net_qty == 1
    assert coord.sleeves["s1"].broker.position_size == 1
    coord.stop_all(keep_position=True)
    session = Path(coord.sleeves["s1"]._session_path)
    saved = session.read_bytes()
    assert _sleeve_position(session) == (1, "LONG")

    state = tmp_path / "state" / "portfolio_state.json"
    raw = json.loads(state.read_text(encoding="utf-8"))
    raw["guard_halted"] = True
    raw["guard_reason"] = "position_unknown: kept for clear-halt"
    state.write_text(json.dumps(raw), encoding="utf-8")

    halted = _coord("auto")
    assert halted.guard.halted is True
    assert halted.start_all(broker_net_qty=1, oi_known=True) == "halted"
    later = datetime(2026, 12, 3, 9, 1)
    assert halted.on_1m_bar(
        Bar("TMF00", later, 41005, 41015, 41000, 41010, 40, 60), now=later,
    ) is None
    halted.stop_all(keep_position=True)
    assert session.read_bytes() == saved

    assert clear_portfolio_halt(str(cfg), 1)[0] == 0
    assert session.read_bytes() == saved

    sent: list[tuple] = []
    resumed = _coord("auto", sent)
    assert resumed.start_all(broker_net_qty=1, oi_known=True) == "resumed"
    assert _sleeve_position(session) == (1, "LONG")
    assert resumed.sleeves["s1"].broker.position_size == 1
    nxt = datetime(2026, 12, 3, 9, 2)
    assert resumed.on_1m_bar(
        Bar("TMF00", nxt, 41010, 41020, 41000, 41012, 40, 60), now=nxt,
    ) is None
    assert sent == []
    resumed.stop_all(keep_position=True)
    assert _sleeve_position(session) == (1, "LONG")

    sent2: list[tuple] = []
    again = _coord("auto", sent2)
    assert again.start_all(broker_net_qty=1, oi_known=True) == "resumed"
    third = datetime(2026, 12, 3, 9, 3)
    assert again.on_1m_bar(
        Bar("TMF00", third, 41012, 41022, 41005, 41015, 40, 60), now=third,
    ) is None
    assert sent2 == []
    again.stop_all(keep_position=True)
    assert _sleeve_position(session) == (1, "LONG")


def test_clear_halt_is_offline_logged_and_rechecked_at_start(tmp_path, capsys):
    import json as _json

    from scripts.run_portfolio import HALT_CLEAR_LOG, main
    from src.portfolio.coordinator import STATE_FILENAME

    cfg = _halted_cfg(tmp_path)
    state = tmp_path / "state" / STATE_FILENAME
    log = tmp_path / "state" / HALT_CLEAR_LOG
    lock = tmp_path / "live" / "TMF00_s1" / ".lock"

    # A live process holds the sleeve: refused, nothing written.
    lock.write_text(str(os.getpid()), encoding="utf-8")
    before = state.read_text(encoding="utf-8")
    assert main(["--config", str(cfg), "--clear-halt", "--confirm-net", "1"]) == 1
    assert "locked by live pid" in capsys.readouterr().err
    assert state.read_text(encoding="utf-8") == before and not log.exists()
    lock.unlink()

    with pytest.raises(SystemExit) as no_net:
        main(["--config", str(cfg), "--clear-halt"])
    assert no_net.value.code == 2
    assert main(["--config", str(cfg), "--clear-halt", "--confirm-net", "9"]) == 1
    assert "max_net_lots" in capsys.readouterr().err
    assert not log.exists()

    assert main(["--config", str(cfg), "--clear-halt", "--confirm-net", "1"]) == 0
    assert "halt cleared" in capsys.readouterr().out
    rows = [_json.loads(x) for x in log.read_text(encoding="utf-8").splitlines()]
    assert len(rows) == 1
    assert rows[0]["halt_reason"].startswith("position_unknown")
    assert rows[0]["saved_net"] == 0 and rows[0]["confirmed_net"] == 1
    assert rows[0]["user"] and rows[0]["cleared_at"]
    raw = _json.loads(state.read_text(encoding="utf-8"))
    assert raw["guard_halted"] is False and raw["current_real_net_qty"] == 1

    # Nothing left to clear: refused, no second log row.
    assert main(["--config", str(cfg), "--clear-halt", "--confirm-net", "1"]) == 1
    assert len(log.read_text(encoding="utf-8").splitlines()) == 1

    coord = _cfg_coord(cfg)
    assert coord.guard.halted is False
    assert coord.start_all(broker_net_qty=1, oi_known=True) == "resumed"
    assert coord.current_real_net_qty == 1
    coord.stop_all(keep_position=True)


def test_clear_halt_with_a_wrong_net_halts_again_at_start(tmp_path):
    from scripts.run_portfolio import clear_portfolio_halt

    cfg = _halted_cfg(tmp_path)
    code, _msg = clear_portfolio_halt(cfg, 0)
    assert code == 0
    coord = _cfg_coord(cfg)
    assert coord.start_all(broker_net_qty=1, oi_known=True) == "halted"
    assert coord.guard.halted is True
    coord.stop_all(keep_position=True)


@pytest.mark.parametrize("confirm,avg_after", [(-1, 0.0), (1, 41000.0)])
def test_clear_halt_drops_the_saved_avg_entry_when_the_net_changes(
        tmp_path, confirm, avg_after):
    from scripts.run_portfolio import clear_portfolio_halt
    from src.portfolio.coordinator import STATE_FILENAME

    cfg = _halted_cfg(tmp_path)
    state = tmp_path / "state" / STATE_FILENAME
    raw = json.loads(state.read_text(encoding="utf-8"))
    raw["current_real_net_qty"] = 1
    raw["avg_real_entry_price"] = 41000.0
    raw.setdefault("stats", {})["avg_real_entry_price"] = 41000
    state.write_text(json.dumps(raw), encoding="utf-8")

    code, msg = clear_portfolio_halt(cfg, confirm)
    assert code == 0
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["avg_real_entry_price"] == avg_after
    assert ("average entry was dropped" in msg) is (avg_after == 0.0)
    coord = _cfg_coord(cfg)
    assert coord.start_all(broker_net_qty=confirm, oi_known=True) == "resumed"
    assert coord._avg_real_entry_price == avg_after
    coord.stop_all(keep_position=True)


def _two_sleeve_coord(tmp_path, executor=None) -> PortfolioCoordinator:
    sleeves = {
        name: LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name=name,
        )
        for name in ("alpha", "beta")
    }
    return PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", enable_regime_overlay=False, daily_loss_limit_ntd=5000,
        ),
        specs=[SleeveSpec(n, "AlwaysLong1m", execution_mode="real") for n in sleeves],
        sleeves=sleeves,
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=executor or (lambda intent: "SEQ"),
    )


class _StopApp:
    _live_tick_active = True
    _portfolio_stopping = False


def _locks(coord) -> list[bool]:
    return [os.path.isfile(r._lock_path) for r in coord.sleeves.values()]


def test_stop_keeps_sleeve_locks_until_the_flatten_fills(tmp_path):
    from scripts.run_portfolio import (
        begin_operator_stop, begin_portfolio, finish_operator_stop, service_operator_stop,
    )
    from src.live.live_runner import LiveState

    sent: list[NetOrderIntent] = []

    def _exec(intent):
        sent.append(intent)
        return "SEQ-FLAT"

    coord = _two_sleeve_coord(tmp_path, _exec)
    assert begin_portfolio(coord, {"started": False}) == ""
    coord.current_real_net_qty = 1
    coord._last_price = 41000
    app = _StopApp()
    begin_operator_stop(app, coord)
    assert app._live_tick_active is False and app._portfolio_stopping is True
    assert coord._suppress_orders is True
    assert _locks(coord) == [True, True]
    assert service_operator_stop(coord, now=90.0, deadline=100.0) == "wait"
    assert [(i.buy_sell, i.qty, i.target_net_qty) for i in sent] == [("SELL", 1, 0)]
    # Flatten in flight: the dirs are still ours, the sleeves still running.
    assert _locks(coord) == [True, True]
    assert all(r.state != LiveState.STOPPED for r in coord.sleeves.values())
    assert coord.note_seq_fill("SEQ-FLAT", 40990) is True
    assert service_operator_stop(coord, now=91.0, deadline=100.0) == "done"
    assert _locks(coord) == [True, True]
    finish_operator_stop(coord)
    assert _locks(coord) == [False, False]
    assert all(r.state == LiveState.STOPPED for r in coord.sleeves.values())
    assert len(sent) == 1


@pytest.mark.parametrize("seq", ["SEQ-FLAT", None])
def test_stop_releases_locks_at_the_deadline_without_a_second_flatten(tmp_path, seq):
    import json as _json

    from scripts.run_portfolio import (
        begin_operator_stop, begin_portfolio, finish_operator_stop, service_operator_stop,
    )
    from src.portfolio.coordinator import STATE_FILENAME

    sent: list[NetOrderIntent] = []

    def _exec(intent):
        sent.append(intent)
        return seq

    coord = _two_sleeve_coord(tmp_path, _exec)
    assert begin_portfolio(coord, {"started": False}) == ""
    coord.current_real_net_qty = 1
    coord._last_price = 41000
    begin_operator_stop(_StopApp(), coord)
    assert service_operator_stop(coord, now=90.0, deadline=100.0) == "wait"
    assert _locks(coord) == [True, True]
    assert service_operator_stop(coord, now=100.0, deadline=100.0) == "expired"
    finish_operator_stop(coord)
    # One flatten attempt, sent or declined. Locks go only now.
    assert len(sent) == 1
    assert _locks(coord) == [False, False]
    raw = _json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
    assert raw["current_real_net_qty"] == 1
    if seq is not None:
        assert raw["pending_target_net"] == 0


def test_halted_stop_sends_nothing_and_still_stops_the_sleeves(tmp_path):
    from scripts.run_portfolio import (
        begin_operator_stop, begin_portfolio, finish_operator_stop, service_operator_stop,
    )

    sent: list[NetOrderIntent] = []
    coord = _two_sleeve_coord(tmp_path, lambda intent: sent.append(intent) or "SEQ")
    assert begin_portfolio(coord, {"started": False}) == ""
    coord.current_real_net_qty = 1
    coord.guard.on_position_unknown("test halt")
    begin_operator_stop(_StopApp(), coord)
    assert service_operator_stop(coord, now=1.0, deadline=100.0) == "done"
    finish_operator_stop(coord)
    assert sent == []
    assert _locks(coord) == [False, False]


def test_live_stop_flattens_before_it_stops_the_sleeves():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    fast = text[text.find("def _fast_tick"):text.find("def _slow_tick")]
    assert "coord.stop_all(" not in fast
    assert fast.find("begin_operator_stop(app, coord)") < fast.find(
        "step_operator_stop(") < fast.find("finish_operator_stop(coord)") < fast.find(
        'driver.finish(EXIT_OK, "stopped by STOP file or signal")')
    slow = text[text.find("def _slow_tick"):]
    assert 'stop_wait["active"]' in slow[:300]
    assert slow.find('stop_wait["active"]') < slow.find("coord.on_regime_poll()")
    recon = text[text.find("def _on_reconnected"):]
    assert "not self._portfolio_stopping" in recon[:400]
    assert recon.find("not self._portfolio_stopping") < recon.find(
        "self._resubscribe_ticks()")


def test_every_sleeve_dir_gets_a_live_heartbeat_the_dashboard_reads(tmp_path):
    import json as _json
    from datetime import timezone

    from scripts.dashboard.snapshot import bot_state
    from scripts.monitor.check_bots import classify_heartbeat
    from scripts.run_portfolio import (
        PortfolioHeartbeat, begin_portfolio, portfolio_link_state, portfolio_loss_state,
    )
    from src.live import main_heartbeat as hb

    coord = _two_sleeve_coord(tmp_path)
    assert begin_portfolio(coord, {"started": False}) == ""
    dirs = [r.bot_dir for r in coord.sleeves.values()]
    alerts: list[str] = []
    beat = PortfolioHeartbeat(dirs + [dirs[0]], alert_fn=alerts.append)
    assert beat.dirs == dirs
    try:
        beat.start()
        assert beat.active is True
        # One watchdog for the process, on the first sleeve.
        assert hb._watchdog is not None and hb._watchdog.bot_dir == dirs[0]
        coord.current_real_net_qty = 1

        class _Host:
            def snapshot(self):
                return {"quote": "UP", "reply": "UP", "degraded": False,
                        "entries_blocked": False}

        class _App:
            _link_host = _Host()

        hb.set_link_state(portfolio_link_state(_App(), coord, "auto"))
        hb.set_loss_state(portfolio_loss_state(coord))
        beat.tick()
        now = datetime.now(timezone.utc)
        for d in dirs:
            data = _json.loads(Path(d, "heartbeat.json").read_text(encoding="utf-8"))
            assert data["pid"] == os.getpid()
            assert data["link"]["mode"] == "REAL"
            assert data["link"]["position_open"] is True
            assert data["loss_limit"] == 5000
            assert bot_state(now, d)["state"] == "RUNNING"
            state, _detail = classify_heartbeat(
                now, data, lambda pid: True, os.getpid(), has_lock=True)
            assert state == "ALIVE"
        # A stalled loop reads HUNG in every sleeve dir, not only the first.
        later = datetime.fromtimestamp(time_now() + 200, tz=timezone.utc)
        for d in dirs:
            data = _json.loads(Path(d, "heartbeat.json").read_text(encoding="utf-8"))
            assert classify_heartbeat(
                later, data, lambda pid: True, os.getpid(), has_lock=True)[0] == "HUNG"
    finally:
        beat.stop()
    assert beat.active is False
    for d in dirs:
        assert not os.path.isfile(os.path.join(d, "heartbeat.json"))
    assert alerts == []


def time_now() -> float:
    import time
    return time.time()


def test_live_run_starts_heartbeat_after_the_locks_and_stops_it_on_exit():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    start = text[text.find("def _start_portfolio"):]
    assert start.find("begin_portfolio(") < start.find("heartbeat.start()") < start.find(
        "app.subscribe_portfolio_ticks()")
    body = text[text.find("def _run_live_single_skcom"):text.find("\ndef main(")]
    exit_at = body.find("root.mainloop()")
    assert body.find("end_portfolio(coord, lifecycle)", exit_at) < body.find(
        "heartbeat.stop()", exit_at) < body.find("_teardown(app)", exit_at)
    assert "def _publish_link_heartbeat(self)" in body
    assert "PortfolioHeartbeat(" in body and "alert_fn=_hang_alert" in body


def test_live_run_opens_discord_after_boot_and_flushes_on_exit():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    body = text[text.find("def _run_live_single_skcom"):text.find("\ndef main(")]
    boot = body.find("app_cls=_PortfolioSkcomApp")
    opened = body.find("open_portfolio_discord(risk_cfg.symbol)")
    assert 0 < boot < opened
    exit_at = body.find("root.mainloop()")
    assert body.find("flush_portfolio_discord()", exit_at) > body.find("_teardown(app)", exit_at)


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


def test_open_interest_at_the_target_after_a_timeout_stays_halted(tmp_path):
    """OI reaching the target is not the order's own deal row. The halt stays."""
    coord, _poller, _tracker, calls = _timed_out(tmp_path, current=0, target=1)
    assert coord.reconcile_account_net(1, reply_gen=5) is True
    assert coord.current_real_net_qty == 1
    assert coord._pending_order is None
    assert coord.guard.halted is True
    assert not any("RECOVERED" in msg for msg, _p in calls)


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


# ── #424 review: start, watchdog, alerts, STOP ──


class _AfterRoot:
    """``root.after`` that records each call."""

    def __init__(self) -> None:
        self.calls: list[tuple[int, object]] = []
        self.cancelled: list[str] = []

    def after(self, ms, fn=None, *args):
        self.calls.append((int(ms), fn))
        return f"after#{len(self.calls)}"

    def after_cancel(self, after_id) -> None:
        self.cancelled.append(after_id)

    def quit(self) -> None:
        pass


def _oi_row(product: str = "TM0000", side: str = "B", qty: int = 1) -> str:
    # OnOpenInterest: market, account, product, side, qty, daytrade, avg, fee, tax, ...
    return f"TF,F000001,{product},{side},{qty},0,41000,0,0,0"


class _OiBroker:
    """GetOpenInterestGW: replies are queued for the query that asked."""

    def __init__(self, app, rows, codes=None) -> None:
        self.app = app
        self.rows = list(rows)
        self.codes = list(codes or [])
        self.oi_calls = 0
        self.rights_calls = 0

    def get_open_interest(self, user_id, account, currency):
        self.oi_calls += 1
        code = self.codes.pop(0) if self.codes else 0
        if code == 0:
            gen = self.app._account_monitor.oi_query_generation
            for row in self.rows + ["##"]:
                self.app._ui_rows.append((gen, row))
        return code

    def get_future_rights(self, user_id, account, currency):
        self.rights_calls += 1
        return 0


class _BookApp:
    """The base account query and poll, on a real AccountMonitor."""

    def __init__(self) -> None:
        import run_backtest as rb

        self._account_monitor = AccountMonitor()
        self.root = _AfterRoot()
        self._real_account_poll_id = None
        self._logged_in = True
        self._futures_account = "F000001"
        self.login_user_var = type("V", (), {"get": staticmethod(lambda: "user")})()
        self._portfolio_reconcile = False
        self._ui_rows: list[tuple[int, str]] = []
        cls = rb.BacktestApp
        self._query_real_account = cls._query_real_account.__get__(self)
        self._start_account_polling = cls._start_account_polling.__get__(self)
        self._stop_account_polling = cls._stop_account_polling.__get__(self)
        self._wait_oi_snapshot_blocking = cls._wait_oi_snapshot_blocking.__get__(self)

    def _position_log(self, *args, **kwargs) -> None:
        pass

    def _account_query_blocked(self) -> bool:
        return False

    def _process_ui_queue(self) -> None:
        # OnOpenInterest replies, each tagged with the query it answers.
        while self._ui_rows:
            gen, row = self._ui_rows.pop(0)
            self._account_monitor.apply_open_interest(row, generation=gen)


def _book_app(monkeypatch, rows, codes=None, sleeps=None, app=None):
    import run_backtest as rb
    from src.live import account_monitor as am

    app = app if app is not None else _BookApp()
    broker = _OiBroker(app, rows, codes)
    monkeypatch.setattr(rb, "_com_available", True)
    monkeypatch.setattr(rb, "skO", object())
    monkeypatch.setattr(rb, "_broker", broker)
    monkeypatch.setattr(rb, "_log", lambda msg: None)
    # The process-wide 5s OpenInterest clock: no stamp, no real sleep.
    monkeypatch.setattr(am, "_last_oi_query_mono", None)
    monkeypatch.setattr(am, "_oi_sleep", (sleeps if sleeps is not None else []).append)
    return app, broker


def _saved_net_coord(tmp_path, saved_net: int) -> PortfolioCoordinator:
    state = tmp_path / "portfolio"
    state.mkdir(parents=True, exist_ok=True)
    (state / "portfolio_state.json").write_text(json.dumps(
        {"current_real_net_qty": saved_net, "guard_halted": False}), encoding="utf-8")
    runner = LiveRunner(
        strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name="sleeve",
    )
    return PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2, enable_regime_overlay=False),
        specs=[SleeveSpec("sleeve", "AlwaysLong1m", family="pullback_long",
                          execution_mode="real")],
        sleeves={"sleeve": runner}, state_dir=state, execution_mode="auto",
        net_broker_executor=lambda intent: "S1",
    )


@pytest.mark.parametrize("saved_net,broker_rows,broker_net,expect", [
    # A restart holding +1 resumes. It used to halt (broker read as 0).
    (1, [_oi_row()], 1, ("resumed", False, 1)),
    # Broker +1 against a saved 0 halts. It used to resume as flat.
    (0, [_oi_row()], 1, ("halted", True, 0)),
    (0, ["001,no data"], 0, ("resumed", False, 0)),
])
def test_auto_start_reads_the_broker_net_before_the_first_account_poll(
        tmp_path, monkeypatch, saved_net, broker_rows, broker_net, expect):
    from scripts.run_portfolio import ACCOUNT_POLL_MS, start_auto_after_book

    app, broker = _book_app(monkeypatch, broker_rows)
    coord = _saved_net_coord(tmp_path, saved_net)
    seen: list[int] = []
    results: list[str] = []

    def _start(net: int) -> None:
        # The book in hand when start_all runs: no second query yet.
        assert broker.oi_calls == 1
        seen.append(net)
        results.append(coord.start_all(broker_net_qty=net, oi_known=True))

    start_auto_after_book(app, "TMF00", refuse=pytest.fail, start=_start)
    assert seen == [broker_net]
    assert (results[0], coord.guard.halted, coord.current_real_net_qty) == expect
    assert app._portfolio_reconcile is True
    # The first poll is one period out, under the id the base cancels.
    assert app.root.calls == [(ACCOUNT_POLL_MS, app._start_account_polling)]
    assert app._real_account_poll_id == "after#1"
    assert broker.oi_calls == 1
    app.root.calls[0][1]()
    assert broker.oi_calls == 2
    assert app.root.calls[-1] == (30_000, app._start_account_polling)
    app._stop_account_polling()
    assert app.root.cancelled[-1] == "after#2"
    coord.stop_all(keep_position=True)


def test_auto_start_without_an_open_interest_reply_is_refused(monkeypatch):
    import run_backtest as rb
    from scripts.run_portfolio import start_auto_after_book

    app, broker = _book_app(monkeypatch, [])
    broker.get_open_interest = lambda *a: 0  # accepted, but no reply comes
    monkeypatch.setattr(rb, "OI_SNAPSHOT_TIMEOUT_S", 0.0)
    refused: list[str] = []
    start_auto_after_book(app, "TMF00", refuse=refused.append, start=pytest.fail)
    assert refused and "not received" in refused[0]
    assert app.root.calls == [] and app._portfolio_reconcile is False


def test_pre_start_open_interest_1019_retries_once_after_the_gap(monkeypatch):
    from scripts.run_portfolio import start_auto_after_book
    from src.live import account_monitor as am

    sleeps: list[float] = []
    app, broker = _book_app(monkeypatch, [_oi_row()], codes=[1019, 0], sleeps=sleeps)
    # A reconcile query 2s ago: the first query waits out the other 3s.
    monkeypatch.setattr(am, "_oi_monotonic", lambda: 102.0)
    monkeypatch.setattr(am, "_last_oi_query_mono", 100.0)
    started: list[int] = []
    start_auto_after_book(app, "TMF00", refuse=pytest.fail, start=started.append)
    assert sleeps == [3.0, am.OI_QUERY_MIN_INTERVAL_S]
    assert broker.oi_calls == 2 and broker.rights_calls == 1
    assert started == [1]


def test_pre_start_open_interest_rejected_twice_refuses_auto(monkeypatch):
    from scripts.run_portfolio import start_auto_after_book

    sleeps: list[float] = []
    app, broker = _book_app(monkeypatch, [_oi_row()], codes=[1019, 1019], sleeps=sleeps)
    refused: list[str] = []
    start_auto_after_book(app, "TMF00", refuse=refused.append, start=pytest.fail)
    assert len(refused) == 1
    assert "code=1019" in refused[0] and "UNKNOWN" in refused[0]
    assert broker.oi_calls == 2 and sleeps == [5.0]
    assert broker.rights_calls == 0
    assert app.root.calls == [] and app._portfolio_reconcile is False


def _rights_reply(net: int) -> dict:
    return {"realized_pnl": str(net), "realized_cost": "0", "tax": "0",
            "float_pnl": "0", "valid": True}


class _ReplyBookApp(_BookApp):
    """The portfolio UI pass on top of the base one: rights, loss, reconcile."""

    def __init__(self, coord, tmp_path) -> None:
        from src.live.loss_baseline import DailyLossBaseline

        super().__init__()
        self._portfolio_coord = coord
        self._portfolio_book_taken = False
        self._portfolio_fill_poller = None
        self._portfolio_loss_baseline = DailyLossBaseline(
            str(tmp_path / "loss_baseline.json"), "acct")
        self._portfolio_rights_seen = -1
        self._rights: list[dict] = []

    def _process_ui_queue(self) -> None:
        from scripts.run_portfolio import apply_portfolio_account_replies

        super()._process_ui_queue()
        while self._rights:
            self._account_monitor.update_rights(self._rights.pop(0))
        apply_portfolio_account_replies(
            self, "TMF00", lambda: datetime(2026, 12, 7, 10, 0))


def _reply_book(tmp_path, monkeypatch):
    """Saved +1 at 41000, broker +1, FutureRights answered in the same pass."""
    coord = _saved_net_coord(tmp_path, 1)
    state = tmp_path / "portfolio" / "portfolio_state.json"
    raw = json.loads(state.read_text(encoding="utf-8"))
    raw["avg_real_entry_price"] = 41000.0
    state.write_text(json.dumps(raw), encoding="utf-8")
    app, broker = _book_app(monkeypatch, [_oi_row()], app=_ReplyBookApp(coord, tmp_path))
    broker.get_future_rights = lambda *a: app._rights.append(_rights_reply(-15_000)) or 0
    return coord, app, state


def test_a_rights_reply_in_the_pre_start_wait_keeps_the_saved_net(tmp_path, monkeypatch):
    from scripts.run_portfolio import start_auto_after_book

    coord, app, state = _reply_book(tmp_path, monkeypatch)
    results: list[str] = []

    def _start(net: int) -> None:
        # The wait applied the rights reply. It used to persist net 0 here.
        assert app._account_monitor.rights_seq == 1
        assert json.loads(state.read_text(encoding="utf-8"))["current_real_net_qty"] == 1
        results.append(coord.start_all(broker_net_qty=net, oi_known=True))
        app._portfolio_book_taken = True  # _start_portfolio, after begin_portfolio

    start_auto_after_book(app, "TMF00", refuse=pytest.fail, start=_start)
    assert results == ["resumed"] and coord.guard.halted is False
    assert (coord.current_real_net_qty, coord._avg_real_entry_price) == (1, 41000.0)
    # The first pass after the start observes the early reply.
    app._process_ui_queue()
    saved = json.loads(state.read_text(encoding="utf-8"))
    assert saved["broker_loss_today"] == -15_000
    assert (saved["current_real_net_qty"], saved["avg_real_entry_price"]) == (1, 41000.0)
    assert coord.guard.halted is False
    coord.stop_all(keep_position=True)


def test_a_refused_start_applies_no_account_reply(tmp_path, monkeypatch):
    from scripts.run_portfolio import start_auto_after_book

    coord, app, state = _reply_book(tmp_path, monkeypatch)
    before = state.read_text(encoding="utf-8")
    # begin_portfolio refused (a live sleeve lock): the book was not taken.
    start_auto_after_book(app, "TMF00", refuse=pytest.fail, start=lambda net: None)
    # A UI pass before the quit, with a fresh OpenInterest reply.
    gen = app._account_monitor.begin_oi_query()
    app._ui_rows += [(gen, _oi_row()), (gen, "##")]
    app._process_ui_queue()
    # It used to halt on +1 vs 0 and save net 0 over the saved +1.
    assert state.read_text(encoding="utf-8") == before
    assert coord.guard.halted is False


def test_live_start_takes_the_book_before_account_replies_apply():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    start = text[text.find("def _start_portfolio"):text.find("def _start_auto_after_book")]
    taken = start.find("app._portfolio_book_taken = True")
    assert start.find("if refusal:") < taken < start.find("subscribe_portfolio_ticks()")
    ui = text.find("def _process_ui_queue")
    assert "apply_portfolio_account_replies," in text[ui:ui + 400]


def test_live_auto_start_goes_through_the_one_read_helper():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    body = text[text.find("def _start_auto_after_book"):text.find("def _wait_account")]
    assert "start_auto_after_book(" in body
    assert "_start_account_polling()" not in body
    start = text[text.find("def _start_portfolio"):text.find("def _start_auto_after_book")]
    assert "portfolio_broker_net(" not in start


class _Clock:
    """``time.time`` and live_runner's Taipei clock, moved by hand."""

    def __init__(self, monkeypatch, start: datetime) -> None:
        import time as _time

        from src.live import live_runner as lr

        self.t = start.replace(tzinfo=lr._TZ_TAIPEI).timestamp()
        monkeypatch.setattr(_time, "time", lambda: self.t)
        monkeypatch.setattr(
            lr, "_taipei_now", lambda: datetime.fromtimestamp(self.t, tz=lr._TZ_TAIPEI))

    def advance(self, seconds: float) -> None:
        self.t += seconds


class _TickBroker:
    def __init__(self, codes=None) -> None:
        self.codes = list(codes or [])
        self.requests: list[str] = []

    def request_stock_list(self, market) -> None:
        pass

    def request_ticks(self, page, symbol):
        self.requests.append(symbol)
        return (self.codes.pop(0) if self.codes else 0, 1)

    def is_quote_connected(self) -> int:
        return 1


class _FeedCoord:
    def __init__(self) -> None:
        self.suppressed: list[bool] = []

    def set_suppress_strategy(self, value: bool) -> None:
        self.suppressed.append(value)


class _FeedApp:
    """The base ``_check_tick_watchdog`` with the portfolio resubscribe."""

    def __init__(self, coord=None) -> None:
        import run_backtest as rb
        from src.live.connection_monitor import ConnectionMonitor
        from src.live.tick_watchdog import TickWatchdog
        from src.market_data.bar_builder import BarBuilder

        self._portfolio_coord = coord if coord is not None else _FeedCoord()
        self._portfolio_stopping = False
        self._portfolio_book_taken = True  # after _start_portfolio took the book
        self._portfolio_history_done = True
        self._portfolio_bar_builder = BarBuilder("TMF00", interval=60)
        self._portfolio_tick_com_symbol = "TX00"
        self._quote_connected = True
        self._live_tick_active = False
        self._tick_watchdog = TickWatchdog()
        self._ticks_requested_at = 0.0
        self._first_tick_after_request_logged = False
        self._warn_disconnect_count = 0
        self._conn_monitor = ConnectionMonitor()
        self._link_host = None
        self.root = _AfterRoot()
        self.drains = 0
        self.disconnects = 0
        cls = rb.BacktestApp
        self._check_tick_watchdog = cls._check_tick_watchdog.__get__(self)
        self._quote_down_if_resubscribe_disconnected = (
            cls._quote_down_if_resubscribe_disconnected.__get__(self))

    def _resubscribe_ticks(self, _retry: int = 0):
        from scripts.run_portfolio import resubscribe_portfolio_ticks

        return resubscribe_portfolio_ticks(self, "TMF00", _retry)

    def _drain_tick_queue(self) -> None:
        self.drains += 1

    def _on_disconnected(self, *, from_event: bool = False) -> None:
        self.disconnects += 1

    def _live_log_msg(self, msg, tag="status") -> None:
        pass


def _feed_app(monkeypatch, start: datetime, codes=None, coord=None):
    import run_backtest as rb

    clock = _Clock(monkeypatch, start)
    broker = _TickBroker(codes)
    monkeypatch.setattr(rb, "_com_available", True)
    monkeypatch.setattr(rb, "_broker", broker)
    monkeypatch.setattr(rb, "_log", lambda msg: None)
    monkeypatch.setattr(rb, "_log_debug", lambda msg: None)
    return _FeedApp(coord), clock, broker


def _watchdog_step(app, errors=None):
    from scripts.run_portfolio import (
        TICK_WATCHDOG_MS, check_portfolio_tick_watchdog, portfolio_loop,
    )

    return portfolio_loop(
        "tick watchdog", lambda: check_portfolio_tick_watchdog(app),
        every_ms=TICK_WATCHDOG_MS, after=app.root.after, alive=lambda: True,
        on_error=lambda name, exc: (errors if errors is not None else []).append(exc),
    )


def test_silent_feed_resubscribes_then_reconnects_without_resetting_the_clock(monkeypatch):
    from scripts.run_portfolio import TICK_WATCHDOG_MS, request_portfolio_ticks

    app, clock, broker = _feed_app(monkeypatch, datetime(2026, 12, 7, 10, 0))
    wd = app._tick_watchdog
    assert request_portfolio_ticks(app, "TMF00", first=True) == 0
    started = wd.last_tick_time
    assert started == clock.t and wd.active is True
    assert wd.order_symbol == "TM0000"
    assert app.drains == 1
    step = _watchdog_step(app)
    # RequestTicks keeps answering 0, but no tick ever arrives.
    for _ in range(21):
        clock.advance(30)
        step()
    # The start, then a resubscribe at 5.5 and 8.5 min (3 min cooldown).
    assert len(broker.requests) == 3
    assert wd.last_tick_time == started
    assert app.disconnects == 1       # 10 min: the reconnect
    assert app.drains == 1            # no second drain loop
    assert app.root.calls == [(TICK_WATCHDOG_MS, step)] * 21


def test_new_session_resubscribes_and_advances_the_clock(monkeypatch):
    from scripts.run_portfolio import request_portfolio_ticks

    app, clock, broker = _feed_app(monkeypatch, datetime(2026, 12, 7, 13, 40))
    assert request_portfolio_ticks(app, "TMF00", first=True) == 0
    clock.advance(80 * 60 + 30)  # 15:00:30, the night open
    _watchdog_step(app)()
    assert broker.requests == ["TX00", "TX00"]
    assert app._tick_watchdog.last_tick_time == clock.t
    assert app.disconnects == 0


def test_stop_sends_no_resubscribe_and_the_watchdog_loop_survives_a_raise(monkeypatch):
    from scripts.run_portfolio import request_portfolio_ticks, resubscribe_portfolio_ticks

    app, clock, broker = _feed_app(monkeypatch, datetime(2026, 12, 7, 10, 0))
    assert request_portfolio_ticks(app, "TMF00", first=True) == 0
    app._portfolio_stopping = True
    assert resubscribe_portfolio_ticks(app, "TMF00") is None
    assert broker.requests == ["TX00"]
    calls: list[int] = []
    app._check_tick_watchdog = lambda: calls.append(1)
    step = _watchdog_step(app)
    step()
    assert calls == [] and len(app.root.calls) == 1

    app._portfolio_stopping = False
    errors: list[Exception] = []

    def _boom() -> None:
        raise RuntimeError("watchdog bug")

    app._check_tick_watchdog = _boom
    step = _watchdog_step(app, errors)
    step()
    step()
    assert [str(e) for e in errors] == ["watchdog bug", "watchdog bug"]
    assert len(app.root.calls) == 3


def test_a_rejected_resubscribe_retries_on_the_monitor_ladder(monkeypatch):
    from scripts.run_portfolio import request_portfolio_ticks, resubscribe_portfolio_ticks

    app, clock, broker = _feed_app(monkeypatch, datetime(2026, 12, 7, 10, 0), codes=[0, 3021])
    assert request_portfolio_ticks(app, "TMF00", first=True) == 0
    assert resubscribe_portfolio_ticks(app, "TMF00") == 3021
    delay, retry = app.root.calls[-1]
    assert delay == app._conn_monitor.RESUBSCRIBE_RETRY_DELAY_S * 1000
    assert retry() == 0
    assert len(broker.requests) == 3


def test_reconnect_mid_bar_keeps_the_full_replayed_bar(tmp_path, monkeypatch):
    from scripts.run_portfolio import (
        emit_portfolio_bar, request_portfolio_ticks, resubscribe_portfolio_ticks,
    )
    from src.market_data.models import Tick

    coord = _coord(tmp_path, lambda intent: None)
    app, _clock, _broker = _feed_app(
        monkeypatch, datetime(2026, 12, 7, 10, 4), coord=coord)
    assert request_portfolio_ticks(app, "TMF00", first=True) == 0

    def tick(h, m, s, px):
        return Tick(symbol="TMF00", dt=datetime(2026, 12, 7, h, m, s), price=px,
                    qty=1, bid=px - 1, ask=px + 1, simulate=False)

    def feed(t):
        # The tail of _on_com_tick: the builder is read on every tick.
        bar = app._portfolio_bar_builder.on_tick(t)
        if bar is not None:
            emit_portfolio_bar(app, coord, bar)

    # The feed drops with one tick of the 10:05 bar built.
    for t in (tick(10, 4, 10, 100), tick(10, 4, 50, 101), tick(10, 5, 5, 102)):
        feed(t)
    assert app._portfolio_bar_builder.current_bar is not None
    assert resubscribe_portfolio_ticks(app, "TMF00") == 0
    # RequestTicks replays the session from its start.
    for t in (tick(10, 4, 10, 100), tick(10, 4, 50, 101), tick(10, 5, 5, 102),
              tick(10, 5, 30, 150), tick(10, 5, 59, 90), tick(10, 6, 1, 110),
              tick(10, 7, 0, 111)):
        feed(t)
    bars = {b.dt.strftime("%H:%M"): (b.open, b.high, b.low, b.close, b.volume)
            for b in coord._bars_1m}
    assert bars["10:04"] == (100, 101, 100, 101, 2)
    assert bars["10:05"] == (102, 150, 90, 90, 3)
    assert bars["10:06"] == (110, 110, 110, 110, 1)
    # The held partial 10:05 copy is not fed as a second bar.
    assert [b.dt.strftime("%H:%M") for b in coord._bars_1m] == ["10:04", "10:05", "10:06"]
    assert app._portfolio_held_bar is None
    coord.stop_all(keep_position=True)


def test_closed_gap_reconnect_keeps_the_sessions_last_bar(tmp_path, monkeypatch):
    """Review: a resubscribe in the 13:45-15:00 gap must not lose the 13:44 bar."""
    from scripts.run_portfolio import (
        emit_portfolio_bar, request_portfolio_ticks, resubscribe_portfolio_ticks,
    )
    from src.market_data.models import Tick

    coord = _coord(tmp_path, lambda intent: None)
    app, _clock, _broker = _feed_app(
        monkeypatch, datetime(2026, 12, 7, 13, 43), coord=coord)
    assert request_portfolio_ticks(app, "TMF00", first=True) == 0

    def tick(h, m, s, px):
        return Tick(symbol="TMF00", dt=datetime(2026, 12, 7, h, m, s), price=px,
                    qty=1, bid=px - 1, ask=px + 1, simulate=False)

    def feed(t):
        bar = app._portfolio_bar_builder.on_tick(t)
        if bar is not None:
            emit_portfolio_bar(app, coord, bar)

    for t in (tick(13, 43, 10, 100), tick(13, 44, 5, 101), tick(13, 44, 40, 103)):
        feed(t)
    # Closed gap: the 13:44 bar is still held when the feed is resubscribed.
    assert resubscribe_portfolio_ticks(app, "TMF00") == 0
    # The night replay starts at 15:00 and does not cover 13:44.
    for t in (tick(15, 0, 5, 120), tick(15, 1, 0, 121)):
        feed(t)
    bars = {b.dt.strftime("%H:%M"): (b.open, b.high, b.low, b.close, b.volume)
            for b in coord._bars_1m}
    assert list(bars) == ["13:43", "13:44", "15:00"]
    assert bars["13:44"] == (101, 103, 101, 103, 2)
    coord.stop_all(keep_position=True)


def test_resubscribe_before_the_book_is_taken_sends_nothing(monkeypatch):
    """Review: login's first quote-ready reconnect must not subscribe before start_all."""
    from scripts.run_portfolio import resubscribe_portfolio_ticks

    app, _clock, broker = _feed_app(monkeypatch, datetime(2026, 12, 7, 8, 40))
    app._portfolio_book_taken = False
    assert resubscribe_portfolio_ticks(app, "TMF00") is None
    assert broker.requests == [] and app.drains == 0 and app._live_tick_active is False
    app._portfolio_book_taken = True
    assert resubscribe_portfolio_ticks(app, "TMF00") == 0


def test_live_app_overrides_resubscribe_and_runs_the_watchdog_loop():
    import inspect

    import run_backtest as rb

    base = inspect.signature(rb.BacktestApp._resubscribe_ticks)
    assert list(base.parameters) == ["self", "_retry"]
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    body = text[text.find("def _run_live_single_skcom"):text.find("\ndef main(")]
    over = body[body.find("def _resubscribe_ticks(self, _retry: int = 0):"):]
    assert over and "return resubscribe_portfolio_ticks(self, risk_cfg.symbol, _retry)" in over[:300]
    start = body[body.find("def _start_portfolio"):body.find("def _start_auto_after_book")]
    assert start.find("app.subscribe_portfolio_ticks()") < start.find(
        "check_portfolio_tick_watchdog(app)")
    assert "every_ms=TICK_WATCHDOG_MS" in start


class _Notifier:
    enabled = True

    def __init__(self) -> None:
        self.events: list[tuple] = []

    def notify(self, message: str, *, priority: bool = False) -> None:
        self.events.append(("sent", message, priority))

    def flush(self, timeout_s: float = 5.0) -> bool:
        self.events.append(("flush", timeout_s))
        return True


class _LoopRoot(_AfterRoot):
    """Runs ``after`` callbacks in order until ``quit``."""

    def __init__(self) -> None:
        super().__init__()
        self.quit_called = False

    def quit(self) -> None:
        self.quit_called = True

    def mainloop(self) -> None:
        i = 0
        while not self.quit_called and i < len(self.calls):
            _ms, fn = self.calls[i]
            i += 1
            fn()


class _LoginApp:
    def __init__(self) -> None:
        self.root = _LoopRoot()
        self._settings: dict = {}
        self._live_tick_active = False

    def send_portfolio_net_order(self, intent):
        return None


def _no_signals(monkeypatch) -> None:
    import signal

    monkeypatch.setattr(signal, "signal", lambda *args: None)


def test_every_non_ok_exit_sends_one_priority_alert(monkeypatch):
    import run_backtest as rb
    from scripts.run_portfolio import portfolio_driver
    from src.live.headless import EXIT_DEPLOY_REFUSED, EXIT_LOGIN, EXIT_OK

    _no_signals(monkeypatch)
    monkeypatch.delenv("TAI_USER_ID", raising=False)
    monkeypatch.delenv("TAI_PASSWORD", raising=False)
    monkeypatch.setattr(rb, "_log", lambda msg: None)
    note = _Notifier()
    monkeypatch.setattr(rb, "_discord", note)

    driver = portfolio_driver(_LoginApp())
    driver.login(5, pytest.fail)  # the base login path: no credentials
    assert driver.exit_code == EXIT_LOGIN
    driver.finish(EXIT_DEPLOY_REFUSED, "second finish is ignored")
    assert [(e[2], "EXIT 2" in e[1] and "no credentials" in e[1]) for e in note.events] == [
        (True, True)]

    for reason in ("portfolio start refused: s1 is locked by live pid 616161",
                   "OpenInterest snapshot not received — refusing auto start",
                   "SKCOM RequestTicks subscription failed"):
        note.events.clear()
        driver = portfolio_driver(_LoginApp())
        driver.finish(EXIT_DEPLOY_REFUSED, reason)
        assert note.events == [(
            "sent",
            f"[PORTFOLIO] EXIT 4: {reason} | 🛑 程式異常結束，請檢查投資組合 abnormal exit",
            True)]

    note.events.clear()
    driver = portfolio_driver(_LoginApp())
    driver.finish(EXIT_OK, "stopped by STOP file or signal")
    assert note.events == []


def _live_cfg_run(tmp_path, monkeypatch, mode: str, discord):
    import run_backtest as rb
    import scripts.run_portfolio as rp
    import src.live.headless_app as ha

    _no_signals(monkeypatch)
    monkeypatch.delenv("TAI_USER_ID", raising=False)
    monkeypatch.delenv("TAI_PASSWORD", raising=False)
    logs: list[str] = []
    monkeypatch.setattr(rb, "_log", logs.append)
    monkeypatch.setattr(rb, "_safe_log", logs.append)
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_load_settings", lambda: {})
    app = _LoginApp()
    monkeypatch.setattr(ha, "_boot", lambda policy, need_com, app_cls=None: (app, 0))
    built: list[str] = []

    def _catalog(strategies_dir=""):
        built.append("catalog")
        return {"AlwaysLong1m": _AlwaysLong1m}

    monkeypatch.setattr(rp, "build_strategy_catalog", _catalog)
    code = rp._run_live_single_skcom(_write_cfg(tmp_path), mode, login_timeout_s=1)
    return code, logs, built


@pytest.mark.parametrize("mode", ["paper", "auto"])
def test_login_failure_alerts_then_flushes_on_exit(tmp_path, monkeypatch, mode):
    from src.live.headless import EXIT_LOGIN

    note = _Notifier()
    code, _logs, _built = _live_cfg_run(tmp_path, monkeypatch, mode, note)
    assert code == EXIT_LOGIN
    assert note.events[0][0] == "sent" and note.events[0][2] is True
    assert "EXIT 2" in note.events[0][1] and "no credentials" in note.events[0][1]
    assert note.events[-1][0] == "flush"


def test_auto_refuses_to_start_without_discord_paper_does_not(tmp_path, monkeypatch, capsys):
    from scripts.run_portfolio import auto_discord_error
    from src.live.headless import EXIT_LOGIN, EXIT_USAGE

    assert auto_discord_error("paper", None) == ""
    assert auto_discord_error("auto", _Notifier()) == ""
    off = _Notifier()
    off.enabled = False
    assert "Discord" in auto_discord_error("auto", off)
    assert "discord_bot_token" in auto_discord_error("auto", None)

    code, logs, built = _live_cfg_run(tmp_path, monkeypatch, "auto", None)
    assert code == EXIT_USAGE
    assert built == []  # refused before the coordinator or any login
    assert "--mode auto refused" in capsys.readouterr().err
    assert any("--mode auto refused" in line for line in logs)

    (tmp_path / "paper").mkdir()
    code, _logs, built = _live_cfg_run(tmp_path / "paper", monkeypatch, "paper", None)
    assert code == EXIT_LOGIN and built == ["catalog"]


@pytest.mark.parametrize("case", ["declined", "expired", "halted", "flat"])
def test_stop_exit_with_an_unconfirmed_book_alerts(tmp_path, monkeypatch, caplog, case):
    import logging

    import run_backtest as rb
    from scripts.run_portfolio import (
        begin_operator_stop, begin_portfolio, finish_operator_stop, service_operator_stop,
    )

    seq = {"declined": None, "expired": "SEQ-FLAT", "halted": "SEQ", "flat": "SEQ-FLAT"}[case]
    coord = _two_sleeve_coord(tmp_path, lambda intent: seq)
    assert begin_portfolio(coord, {"started": False}) == ""
    alerts: list[tuple[str, bool]] = []
    coord._discord_notify = lambda msg, priority=False: alerts.append((msg, priority))
    logs: list[str] = []
    monkeypatch.setattr(rb, "_log", logs.append)
    coord.current_real_net_qty = 1
    coord._last_price = 41000
    if case == "halted":
        coord.guard.on_position_unknown("position_unknown: test")
        alerts.clear()
    begin_operator_stop(_StopApp(), coord)
    first = service_operator_stop(coord, now=90.0, deadline=100.0)
    if case == "flat":
        assert first == "wait"
        assert coord.note_seq_fill("SEQ-FLAT", 40990) is True
        assert service_operator_stop(coord, now=91.0, deadline=100.0) == "done"
    elif case == "halted":
        assert first == "done"
    else:
        assert service_operator_stop(coord, now=100.0, deadline=100.0) == "expired"
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="tai_robot.run_portfolio"):
        finish_operator_stop(coord)
    assert not [r for r in caplog.records if r.name == "tai_robot.run_portfolio"]
    if case == "flat":
        assert alerts == [] and not [x for x in logs if "UNCONFIRMED" in x]
        return
    assert len(alerts) == 1 and alerts[0][1] is True
    msg = alerts[0][0]
    assert "STOP" in msg and "UNCONFIRMED" in msg and "book +1" in msg
    assert msg in logs
    if case == "expired":
        assert "seq=SEQ-FLAT to +0 not confirmed" in msg
    if case == "halted":
        assert "HALTED: position_unknown: test" in msg


@pytest.mark.parametrize("fills", [True, False])
def test_flatten_sent_at_the_stop_deadline_gets_its_own_wait(tmp_path, fills):
    import json as _json

    from scripts.run_portfolio import (
        begin_operator_stop, begin_portfolio, service_operator_stop, step_operator_stop,
    )
    from src.portfolio.coordinator import STATE_FILENAME

    sent: list[NetOrderIntent] = []
    coord = _two_sleeve_coord(tmp_path, lambda intent: sent.append(intent) or "SEQ-FLAT")
    assert begin_portfolio(coord, {"started": False}) == ""
    begin_operator_stop(_StopApp(), coord)
    # The entry in flight at STOP time settled in the last tick before
    # the deadline: +1 booked, no order pending.
    coord.current_real_net_qty = 1
    coord._last_price = 41000
    stop_wait = {"deadline": 100.0, "seen_seq": "SEQ-ENTRY"}
    assert step_operator_stop(coord, stop_wait, now=100.1, timeout=30.0) == "wait"
    assert [(i.buy_sell, i.target_net_qty) for i in sent] == [("SELL", 0)]
    assert stop_wait == {"deadline": 130.1, "seen_seq": "SEQ-FLAT"}
    assert step_operator_stop(coord, stop_wait, now=120.0, timeout=30.0) == "wait"
    assert stop_wait["deadline"] == 130.1
    if fills:
        assert coord.note_seq_fill("SEQ-FLAT", 40990) is True
        assert step_operator_stop(coord, stop_wait, now=121.0, timeout=30.0) == "done"
        assert coord.current_real_net_qty == 0
    else:
        assert step_operator_stop(coord, stop_wait, now=130.1, timeout=30.0) == "expired"
        raw = _json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["pending_target_net"] == 0
    assert len(sent) == 1
    # service_operator_stop itself: a send returns "wait" before any deadline check.
    coord2 = _two_sleeve_coord(tmp_path / "b", lambda intent: "SEQ-2")
    assert begin_portfolio(coord2, {"started": False}) == ""
    begin_operator_stop(_StopApp(), coord2)
    coord2.current_real_net_qty = -1
    coord2._last_price = 41000
    assert service_operator_stop(coord2, now=500.0, deadline=100.0) == "wait"
    assert coord2._pending_order["seq"] == "SEQ-2"
    coord.stop_all(keep_position=True)
    coord2.stop_all(keep_position=True)


def _raise_here(exc: Exception) -> None:
    raise exc


def test_loop_errors_log_every_raise_and_alert_once_per_distinct_error():
    from scripts.run_portfolio import PortfolioLoopErrors

    logs: list[str] = []
    debug: list[str] = []
    alerts: list[str] = []
    errors = PortfolioLoopErrors(logs.append, debug.append, alerts.append)
    for _ in range(3):
        try:
            _raise_here(KeyError("sleeve"))
        except KeyError as exc:
            errors("fast tick", exc)
    assert len(alerts) == 1 and len(logs) == 1 and len(debug) == 2
    assert "fast tick raised at test_portfolio_live_fills.py:" in alerts[0]
    assert "KeyError" in alerts[0] and "Traceback" in logs[0]
    try:
        _raise_here(ValueError("bad price"))
    except ValueError as exc:
        errors("fast tick", exc)
    try:
        _raise_here(KeyError("sleeve"))
    except KeyError as exc:
        errors("regime poll", exc)
    assert len(alerts) == 3

    def _alert_down(msg):
        raise RuntimeError("discord down")

    broken = PortfolioLoopErrors(logs.append, debug.append, _alert_down)
    try:
        _raise_here(KeyError("x"))
    except KeyError as exc:
        broken("tick path", exc)
    assert "loop error alert failed" in logs[-1]


def test_a_raising_loop_body_is_rescheduled_until_finish():
    from scripts.run_portfolio import PortfolioLoopErrors, portfolio_loop

    root = _AfterRoot()
    alerts: list[str] = []
    errors = PortfolioLoopErrors(lambda m: None, lambda m: None, alerts.append)
    state = {"exit": None, "runs": 0}

    def _body():
        state["runs"] += 1
        if state["runs"] == 3:
            state["exit"] = 0  # driver.finish inside the body
            return
        raise RuntimeError("on_streaming_poll bug")

    step = portfolio_loop("fast tick", _body, every_ms=250, after=root.after,
                          alive=lambda: state["exit"] is None, on_error=errors)
    step()
    step()
    assert root.calls == [(250, step), (250, step)]
    assert len(alerts) == 1
    step()
    assert len(root.calls) == 2  # nothing after finish
    step()
    assert state["runs"] == 3


def test_a_raise_in_the_tick_path_does_not_end_the_drain(monkeypatch):
    import queue

    import run_backtest as rb
    from scripts.run_portfolio import PortfolioLoopErrors, run_portfolio_guarded

    monkeypatch.setattr(rb, "_tick_queue", queue.Queue())
    alerts: list[str] = []
    seen: list[int] = []

    class _DrainApp:
        _live_tick_active = True
        root = _AfterRoot()
        _drain_tick_queue = rb.BacktestApp._drain_tick_queue
        _portfolio_loop_errors = PortfolioLoopErrors(
            lambda m: None, lambda m: None, alerts.append)

        def _portfolio_on_com_tick(self, *args):
            seen.append(args[5])
            if args[5] == 2:
                raise ZeroDivisionError("bar math")

        def _on_com_tick(self, *args):
            run_portfolio_guarded(
                "tick path", self._portfolio_on_com_tick, self._portfolio_loop_errors, *args)

    for close in (1, 2, 3):
        rb._tick_queue.put((20261207, 100000, 0, close, close, close, 1, 0, False))
    app = _DrainApp()
    app._drain_tick_queue()
    assert seen == [1, 2, 3]
    assert len(alerts) == 1 and "tick path" in alerts[0]
    assert app.root.calls and app.root.calls[-1][1] == app._drain_tick_queue


def test_live_loops_run_through_the_guard():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    body = text[text.find("def _run_live_single_skcom"):text.find("\ndef main(")]
    assert "loop_errors = PortfolioLoopErrors(" in body
    assert "app._portfolio_loop_errors = loop_errors" in body
    assert '"fast tick", _fast_tick,' in body and '"regime poll", _slow_tick,' in body
    assert body.count("on_error=loop_errors") == 3
    assert "root.after(250, fast_loop)" in body and "root.after(30_000, slow_loop)" in body
    fast = body[body.find("def _fast_tick"):body.find("def _slow_tick")]
    assert "root.after(" not in fast
    tick = body[body.find("def _on_com_tick"):body.find("def _portfolio_on_com_tick")]
    assert "run_portfolio_guarded(" in tick and "self._portfolio_loop_errors" in tick


def test_portfolio_logs_the_raw_new_data_row_masked(monkeypatch):
    import run_backtest as rb
    from scripts.run_portfolio import log_portfolio_new_data

    logs: list[str] = []
    monkeypatch.setattr(rb, "_log", logs.append)
    row = _deal_row(SEQ, deal="0000012345").replace(",TM0000,", ",TM0000,F1234567,", 1)
    log_portfolio_new_data(row, "F1234567")
    assert len(logs) == 1 and logs[0].startswith("回報 OnNewData: ")
    assert "F1234567" not in logs[0]
    fields = logs[0][len("回報 OnNewData: "):].split(",")
    assert "0000012345" in fields and SEQ in fields and "41005.000000" in fields
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    over = text[text.find("def _on_new_data(self, raw: str)"):]
    assert over.find("return super()._on_new_data(raw)") < over.find(
        "log_portfolio_new_data(raw, self._futures_account)") < over.find(
        "handle_portfolio_new_data(")


def test_live_run_uses_the_alerting_driver():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    body = text[text.find("def _run_live_single_skcom"):text.find("\ndef main(")]
    assert "driver = portfolio_driver(app)" in body
    assert "_Driver(app)" not in body
    assert body.find("auto_discord_error(mode_override, discord)") < body.find(
        "build_coordinator_from_config(")


def test_ui_queue_hook_and_stop_file_ordering():
    """Review: a raise in the account-reply hook must not end the base UI drain,
    and the STOP file is deleted only after the stop has begun."""
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    body = text[text.find("def _run_live_single_skcom"):text.find("\ndef main(")]
    hook = body[body.find("def _process_ui_queue(self)"):]
    hook = hook[:hook.find("def _cancel_portfolio_fill_poll")]
    assert "run_portfolio_guarded(" in hook and '"account replies"' in hook
    fast = body[body.find("def _fast_tick"):]
    assert fast.find("begin_operator_stop(app, coord)") < fast.find("stop_file.unlink()")
