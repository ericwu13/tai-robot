"""Issue #587: a capped paper sleeve leg that kept its order seqs.

On 2026-12-22 11:45 TPE, ``max_net_cap=1`` filled one lot for two short
sleeves. ShortOnly received the real lot (seqs 2315629959702 /
2315630010224, 39383 → 38856, net +5,224). BollingerBreakoutATR's leg of
the same order is ``source: "paper"`` with real prices 0, both seqs, and
``real_lots: null``. Master counted that paper leg as a second real
+5,224 row, so ``summarize_bridge`` showed bridge −5,224.

The fixture writes the same files the loaders read and runs
``build_sleeve_trips`` / ``summarize_bridge``.
"""

from __future__ import annotations

import json
import os
from datetime import datetime

from scripts.monitor.common import TZ_TPE
from src.scorecard import book

NOW = datetime(2026, 12, 22, 14, 0, tzinfo=TZ_TPE)
PV = 10
SEQ_IN = "2315629959702"
SEQ_OUT = "2315630010224"
ENTRY_PX = 39383
EXIT_PX = 38856
ENTRY_DT = "2026-12-22 11:45:00"
EXIT_DT = "2026-12-22 13:43:00"
SHORT_ONLY = "BollingerBreakoutATRShortOnly"
BB_ATR = "BollingerBreakoutATR"
NET = 5224  # (39383 - 38856) * 10 - 46 fee/tax


def _master_is_real_order(trade: dict) -> bool:
    """``is_real_order`` as of master f608eaa, before this change."""
    lots = trade.get("real_lots")
    if lots is not None and lots != "":
        try:
            if int(lots) <= 0:
                return False
        except (TypeError, ValueError):
            pass
    if str(trade.get("source") or "") == "real":
        return True
    if (str(trade.get("entry_order_seq") or "").strip()
            or str(trade.get("exit_order_seq") or "").strip()):
        return True
    if trade.get("seq_tracked") is True:
        return False
    return bool(book._int(trade.get("real_entry_price"))
                or book._int(trade.get("real_exit_price")))


def _clear_caches():
    book._orders_cache.clear()
    book._full_book_cache.clear()
    book._trading_date_memo.clear()
    book._pre_cutover_cache.clear()
    book._stat_cache.clear()


def _order(seq, cur, tgt, price, when):
    delta = tgt - cur
    return {
        "symbol": "TMF00", "current_net_qty": cur, "target_net_qty": tgt,
        "delta_qty": delta, "buy_sell": "BUY" if delta > 0 else "SELL",
        "qty": abs(delta), "is_risk_reducing": abs(tgt) < abs(cur),
        "price_hint": price, "reason": "bar_close: rebalance",
        "ts": when.replace(" ", "T")[:19] + "+08:00",
        "seq_no": seq, "execution_mode": "auto", "fill_price": price,
        "fill_qty": abs(delta), "fill_time": when, "price_source": "deal",
    }


def _short_real():
    return {
        "tag": "Short", "side": "SHORT", "qty": 1,
        "entry_price": ENTRY_PX, "exit_price": EXIT_PX,
        "entry_dt": ENTRY_DT, "exit_dt": EXIT_DT, "pnl": 0,
        "real_entry_price": ENTRY_PX, "real_exit_price": EXIT_PX,
        "real_entry_dt": ENTRY_DT, "real_exit_dt": EXIT_DT,
        "real_exit_estimated": False, "source": "real",
        "entry_order_seq": SEQ_IN, "exit_order_seq": SEQ_OUT,
        "real_lots": 1, "seq_tracked": True,
    }


def _short_paper_capped():
    return {
        "tag": "Short", "side": "SHORT", "qty": 1,
        "entry_price": ENTRY_PX, "exit_price": EXIT_PX,
        "entry_dt": ENTRY_DT, "exit_dt": EXIT_DT, "pnl": 0,
        "real_entry_price": 0, "real_exit_price": 0,
        "real_entry_dt": "", "real_exit_dt": "",
        "real_exit_estimated": False, "source": "paper",
        "entry_order_seq": SEQ_IN, "exit_order_seq": SEQ_OUT,
        "real_lots": None, "seq_tracked": True,
    }


def _write_1222(tmp_path):
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
    sleeves = [
        ("short_only", SHORT_ONLY, [_short_real()]),
        ("bb_atr", BB_ATR, [_short_paper_capped()]),
    ]
    state_sleeves = []
    for sid, strategy, trades in sleeves:
        d = live / f"TMF00_{sid}"
        d.mkdir(parents=True)
        (d / "session.json").write_text(json.dumps({
            "strategy": strategy, "symbol": "TMF00", "bot_name": sid,
            "point_value": PV, "target_interval": 60, "trading_mode": "auto",
            "broker": {"position_size": 0, "position_side": None,
                       "trades": trades, "point_value": PV},
        }), encoding="utf-8")
        state_sleeves.append({
            "sleeve_id": sid, "strategy_name": strategy,
            "execution_mode": "real", "virtual_position": 0,
            "trades": len(trades),
        })
    state_dir = tmp_path / "data" / "portfolio_state"
    state_dir.mkdir(parents=True)
    (state_dir / "portfolio_state.json").write_text(json.dumps({
        "version": 1, "updated_at": "2026-12-22T13:43:01+08:00",
        "symbol": "TMF00", "execution_mode": "auto",
        "current_real_net_qty": 0, "target_net_qty": 0,
        "guard_halted": False, "guard_paused": False, "guard_reason": "",
        "sleeves": state_sleeves, "stats": {},
        "trading_guard": {"fill_pending": False},
        "avg_real_entry_price": 0.0,
        "max_net_cap": 1,
    }), encoding="utf-8")
    orders = [
        _order(SEQ_IN, 0, -1, ENTRY_PX, ENTRY_DT),
        _order(SEQ_OUT, -1, 0, EXIT_PX, EXIT_DT),
    ]
    (state_dir / "net_orders.jsonl").write_text(
        "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in orders),
        encoding="utf-8")
    _clear_caches()
    return live


def _ledger(live, now=NOW):
    """Account trips, sleeve trips and bridge via the production helpers."""
    status, path, state = book.find_state(str(live))
    assert status == "ok" and state is not None
    orders_path = os.path.join(os.path.dirname(path), book.ORDERS_NAME)
    orders = book.group_orders(book.read_orders(orders_path))
    legs = book.leg_index(str(live), state)
    pv = book.point_value_for("TMF00")
    cost = book.cost_per_rt_twd(str(live))
    names = {row["sleeve_id"]: row["strategy_name"] for row in state["sleeves"]}
    settled = [
        book.settle_order_price(order, legs.get(order.get("seq") or "", []))
        for order in orders
    ]
    coord, _open = book.pair_coordinator_trips(
        settled, point_value=pv, cost_rt=cost, legs=legs,
        sleeve_strategies=names)
    boundary = book.coordinator_boundary(orders)
    pre, _meta = book.pre_cutover_trips(
        str(live), orders, point_value=pv, cost_rt=cost, boundary=boundary)
    account = pre + coord
    sleeve = book.build_sleeve_trips(
        str(live), orders, pre, boundary=boundary, point_value=pv,
        cost_rt=cost, sleeve_strategies=names)
    bridge = book.summarize_bridge(account, sleeve, now)
    return account, sleeve, bridge


def test_1222_capped_paper_leg_bridge_is_zero(tmp_path, monkeypatch):
    """Master counts the paper leg from its seqs: strategy net 10,448,
    account net 5,224, bridge −5,224. The paper / no-real_lots / price-0
    rule drops that leg, so the bridge is 0.
    """
    live = _write_1222(tmp_path)
    paper = _short_paper_capped()
    assert _master_is_real_order(paper) is True
    assert book.is_real_order(paper) is False
    assert book.is_real_order(_short_real()) is True

    monkeypatch.setattr(book, "is_real_order", _master_is_real_order)
    _clear_caches()
    _account, master_sleeve, master_bridge = _ledger(live)
    day = next(row for row in master_bridge["days"]
               if row["trading_day"] == "2026-12-22")
    assert len(master_sleeve) == 2
    assert day["account_net"] == NET
    assert day["strategy_net"] == NET * 2
    assert day["bridge_net"] == -NET

    monkeypatch.undo()
    _clear_caches()
    account, sleeve, bridge = _ledger(live)
    day = next(row for row in bridge["days"] if row["trading_day"] == "2026-12-22")
    assert [row["strategy"] for row in sleeve] == [SHORT_ONLY]
    assert sleeve[0]["entry_price"] == ENTRY_PX
    assert sleeve[0]["exit_price"] == EXIT_PX
    assert sleeve[0]["net_pnl"] == NET
    assert day["account_net"] == NET
    assert day["strategy_net"] == NET
    assert day["bridge_net"] == 0
    assert bridge["period"]["bridge_net"] == 0
    assert len(account) == 1
    assert account[0]["net_pnl"] == NET


def _row(**kw):
    base = {
        "side": "SHORT", "qty": 1, "entry_price": 45000, "exit_price": 44900,
        "pnl": 1000, "entry_dt": "2026-11-02 09:00:00",
        "exit_dt": "2026-11-02 13:43:00", "real_entry_price": 0,
        "real_exit_price": 0, "source": "paper", "seq_tracked": True,
        "entry_order_seq": "2315600000001", "exit_order_seq": "2315600000002",
    }
    base.update(kw)
    return base


def test_paper_without_real_lots_and_price_zero_is_not_real():
    missing = _row()
    missing.pop("real_lots", None)
    assert book.is_real_order(missing) is False
    assert book.is_real_order(_row(real_lots=None)) is False
    no_seqs = _row(real_lots=None, entry_order_seq="", exit_order_seq="")
    assert book.is_real_order(no_seqs) is False
    assert _master_is_real_order(no_seqs) is False


def test_paper_without_real_lots_and_a_real_price_is_real():
    entry = _row(real_lots=None, real_entry_price=44980)
    exit_ = _row(real_entry_price=0, real_exit_price=44921)
    exit_.pop("real_lots", None)
    assert book.is_real_order(entry) is True
    assert book.is_real_order(exit_) is True
    assert book.is_real_order(entry) is _master_is_real_order(entry)
    assert book.is_real_order(exit_) is _master_is_real_order(exit_)


def test_paper_with_real_lots_set_keeps_master():
    zero = _row(real_lots=0)
    one = _row(real_lots=1)
    assert book.is_real_order(zero) is False
    assert book.is_real_order(one) is True
    assert book.is_real_order(zero) is _master_is_real_order(zero)
    assert book.is_real_order(one) is _master_is_real_order(one)


def test_non_paper_with_seqs_keeps_master():
    real = _row(source="real", real_lots=None)
    empty = _row(source="", real_lots=None)
    assert book.is_real_order(real) is True
    assert book.is_real_order(empty) is True
    assert book.is_real_order(real) is _master_is_real_order(real)
    assert book.is_real_order(empty) is _master_is_real_order(empty)


def test_handoff_marked_rows_keep_master():
    """A paper row whose only price is a handoff price keeps master.

    Master does not treat a handoff price as a recorded real fill, so a
    marked row with empty seqs stays out; a marked row that still carries
    a seq stays in, same as master.
    """
    only_handoff = _row(
        real_lots=None, entry_order_seq="", exit_order_seq="",
        entry_handoff="handoff", entry_handoff_price=ENTRY_PX,
        real_entry_price=0, real_exit_price=0)
    marked_with_seq = _row(
        real_lots=None, real_entry_price=0, real_exit_price=0,
        exit_handoff="handoff", exit_handoff_price=ENTRY_PX,
        exit_order_seq="")
    real_handoff = {
        "side": "SHORT", "qty": 1, "entry_price": 38655, "exit_price": 38465,
        "pnl": 1900, "entry_dt": "2026-12-31 00:01:00",
        "exit_dt": "2026-12-31 01:02:00",
        "real_entry_price": 38655, "real_exit_price": 0,
        "source": "real", "entry_order_seq": "2315627400001",
        "exit_order_seq": "", "seq_tracked": True, "real_lots": 1,
        "exit_handoff": "handoff", "exit_handoff_price": 38655,
    }
    for row in (only_handoff, marked_with_seq, real_handoff):
        assert book.is_real_order(row) is _master_is_real_order(row)
    assert book.is_real_order(only_handoff) is False
    assert book.is_real_order(marked_with_seq) is True
    assert book.side_price(only_handoff, "entry") == (ENTRY_PX, "handoff")
    assert book.side_price(real_handoff, "exit") == (38655, "handoff")
