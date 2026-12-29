"""Issue #544: real-trade ledger is one row per closed real sleeve trade.

Account-episode trips stay the flat-to-flat book. Fixtures are written
through the same files the loaders read: net_orders.jsonl, sleeve
session.json, and portfolio_state.json. Seqs are synthetic.
"""

from __future__ import annotations

import json

from scripts.dashboard import real_book, real_trips, snapshot
from scripts.monitor.common import TZ_TPE
from src.scorecard import book
from src.utils import sleeve_book
from datetime import datetime

DAY_NOW = datetime(2026, 12, 29, 14, 0, tzinfo=TZ_TPE)
NIGHT_NOW = datetime(2026, 12, 29, 8, 0, tzinfo=TZ_TPE)
PV = 10

DEPV2 = "DynamicExitPullbackStrategyV2"
LONG_ONLY = "BollingerBreakoutATR_LongOnly"
SHORT_ONLY = "BollingerBreakoutATRShortOnly"


def _clear_caches():
    real_book._orders_cache.clear()
    real_book._full_book_cache.clear()
    real_trips._trading_date_memo.clear()
    real_trips._pre_cutover_cache.clear()
    snapshot._stat_cache.clear()
    sleeve_book._STAT_CACHE.clear()
    book._orders_cache.clear()
    book._full_book_cache.clear()
    book._trading_date_memo.clear()
    book._pre_cutover_cache.clear()
    book._stat_cache.clear()


def _order(seq, cur, tgt, price, when, *, source="deal", fill_qty=None,
           reason="bar_close: rebalance"):
    delta = tgt - cur
    return {"symbol": "TMF00", "current_net_qty": cur, "target_net_qty": tgt,
            "delta_qty": delta, "buy_sell": "BUY" if delta > 0 else "SELL",
            "qty": abs(delta), "is_risk_reducing": abs(tgt) < abs(cur),
            "price_hint": price, "reason": reason,
            "ts": when.replace(" ", "T")[:19] + "+08:00",
            "seq_no": seq, "execution_mode": "auto", "fill_price": price,
            "fill_qty": abs(delta) if fill_qty is None else fill_qty,
            "fill_time": when, "price_source": source}


def _trade(side, entry_dt, sim_in, real_in, seq_in, exit_dt, sim_out, real_out,
           seq_out, *, real_lots=1):
    return {"tag": side.title(), "side": side, "qty": 1,
            "entry_price": sim_in, "exit_price": sim_out,
            "entry_dt": entry_dt, "exit_dt": exit_dt, "pnl": 0,
            "real_entry_price": real_in, "real_exit_price": real_out,
            "real_entry_dt": entry_dt, "real_exit_dt": exit_dt,
            "real_exit_estimated": False, "source": "real",
            "entry_order_seq": seq_in, "exit_order_seq": seq_out,
            "real_lots": real_lots, "seq_tracked": True}


def _write_book(tmp_path, *, orders, sleeves, now_state_net=0):
    """data/live/TMF00_<sleeve> + data/portfolio_state, production layout."""
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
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
        "version": 1, "updated_at": "2026-12-29T13:43:01+08:00",
        "symbol": "TMF00", "execution_mode": "auto",
        "current_real_net_qty": now_state_net, "target_net_qty": now_state_net,
        "guard_halted": False, "guard_paused": False, "guard_reason": "",
        "sleeves": state_sleeves, "stats": {},
        "trading_guard": {"fill_pending": False},
        "avg_real_entry_price": 0.0,
    }), encoding="utf-8")
    (state_dir / "net_orders.jsonl").write_text(
        "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in orders),
        encoding="utf-8")
    _clear_caches()
    return live


def _rows_by_strategy(rows):
    return sorted(rows, key=lambda r: (r.get("exit_time") or "", r.get("strategy") or ""))


def test_dec_29_day_two_sleeve_rows_match_the_account_episode(tmp_path):
    orders = [
        _order("D2916", 0, 1, 38645, "2026-12-29 09:16:00"),
        _order("D2946", 1, 2, 38725, "2026-12-29 09:46:01"),
        _order("D1201", 2, 1, 38868, "2026-12-29 12:01:01"),
        _order("D1342", 1, 0, 39095, "2026-12-29 13:42:59",
               reason="session_end: flatten"),
    ]
    live = _write_book(tmp_path, orders=orders, sleeves=[
        ("depv2", DEPV2, [_trade(
            "LONG", "2026-12-29 09:16:00", 38645, 38645, "D2916",
            "2026-12-29 12:01:01", 38868, 38868, "D1201")]),
        ("long_only", LONG_ONLY, [_trade(
            "LONG", "2026-12-29 09:46:01", 38725, 38725, "D2946",
            "2026-12-29 13:42:59", 39095, 39095, "D1342")]),
    ])
    got = real_book.real_book(DAY_NOW, str(live))
    assert len(got["trips"]) == 1
    episode = got["trips"][0]
    assert episode["lots"] == 2
    assert episode["gross_pnl"] == 5930
    assert episode["net_pnl"] == 5838
    assert DEPV2 in episode["strategy"] and LONG_ONLY in episode["strategy"]

    rows = _rows_by_strategy(got["sleeve_trips"])
    assert len(rows) == 2
    dep, long_ = rows
    assert dep["strategy"] == DEPV2
    assert (dep["entry_price"], dep["exit_price"]) == (38645, 38868)
    assert dep["gross_pnl"] == 2230 and dep["net_pnl"] == 2184
    assert long_["strategy"] == LONG_ONLY
    assert (long_["entry_price"], long_["exit_price"]) == (38725, 39095)
    assert long_["gross_pnl"] == 3700 and long_["net_pnl"] == 3654
    assert long_["net_pnl"] == episode["net_pnl"] - dep["net_pnl"]
    assert dep["gross_pnl"] + long_["gross_pnl"] == episode["gross_pnl"] == 5930
    assert dep["net_pnl"] + long_["net_pnl"] == episode["net_pnl"] == 5838
    assert "," not in dep["strategy"] and "," not in long_["strategy"]
    assert got["bridge"]["session"]["bridge_net"] == 0
    assert got["bridge"]["trading_day"]["bridge_net"] == 0
    assert got["today"]["gross_pnl"] == 5930 and got["today"]["net_pnl"] == 5838
    assert got["period"]["gross_pnl"] == 5930 and got["period"]["net_pnl"] == 5838


def test_dec_28_night_sleeve_rows_sum_to_the_three_account_episodes(tmp_path):
    orders = [
        _order("N1601", 0, -1, 37644, "2026-12-28 16:01:00"),
        _order("N2146", -1, 0, 37961, "2026-12-28 21:46:04"),
        _order("N2246", 0, -1, 38005, "2026-12-28 22:46:04"),
        _order("N2301", -1, 0, 38047, "2026-12-28 23:01:01"),
        _order("N2315", 0, 1, 38342, "2026-12-28 23:15:04"),
        _order("N0458", 1, 0, 38628, "2026-12-29 04:58:00"),
    ]
    live = _write_book(tmp_path, orders=orders, sleeves=[
        ("short_only", SHORT_ONLY, [_trade(
            "SHORT", "2026-12-28 16:01:00", 37644, 37644, "N1601",
            "2026-12-28 23:15:04", 38342, 38342, "N2315")]),
        ("depv2", DEPV2, [
            _trade("LONG", "2026-12-28 21:46:04", 37961, 37961, "N2146",
                   "2026-12-28 22:46:04", 38005, 38005, "N2246"),
            _trade("LONG", "2026-12-28 23:01:01", 38047, 38047, "N2301",
                   "2026-12-29 04:58:00", 38628, 38628, "N0458"),
        ]),
    ])
    got = real_book.real_book(NIGHT_NOW, str(live))
    episodes = list(reversed(got["trips"]))
    assert len(episodes) == 3
    assert [e["gross_pnl"] for e in episodes] == [-3170, -420, 2860]
    account_net = round(sum(e["net_pnl"] for e in episodes), 2)
    assert account_net == -868

    rows = _rows_by_strategy(got["sleeve_trips"])
    assert [(r["strategy"], r["side"], r["entry_price"], r["exit_price"], r["net_pnl"])
            for r in rows] == [
        (DEPV2, "LONG", 37961, 38005, 394),
        (SHORT_ONLY, "SHORT", 37644, 38342, -7026),
        (DEPV2, "LONG", 38047, 38628, 5764),
    ]
    overnight = [r for r in rows if r["entry_price"] == 38047][0]
    assert overnight["strategy"] == DEPV2
    assert SHORT_ONLY not in overnight["strategy"]
    assert round(sum(r["net_pnl"] for r in rows), 2) == account_net == -868
    assert got["bridge"]["session"]["account_net"] == -868
    assert got["bridge"]["session"]["strategy_net"] == -868
    assert got["bridge"]["session"]["bridge_net"] == 0
    assert got["bridge"]["trading_day"]["bridge_net"] == 0
    # The 23:15 → 04:58 account row still joins the two sleeves' exits.
    last = episodes[2]
    assert last["side"] == "LONG" and last["gross_pnl"] == 2860
    assert SHORT_ONLY in last["strategy"] and DEPV2 in last["strategy"]


def test_split_fill_keeps_each_sleeve_price_not_the_order_average(tmp_path):
    orders = [
        _order("P1", 0, 2, 40000, "2026-12-29 10:00:00", fill_qty=1),
        _order("P1", 0, 2, 40100, "2026-12-29 10:00:04", fill_qty=1),
        _order("P2", 2, 1, 40200, "2026-12-29 10:30:00"),
        _order("P3", 1, 0, 40300, "2026-12-29 11:00:00"),
    ]
    live = _write_book(tmp_path, orders=orders, sleeves=[
        ("alpha", "AlphaLong", [_trade(
            "LONG", "2026-12-29 10:00:00", 40000, 40000, "P1",
            "2026-12-29 10:30:00", 40200, 40200, "P2")]),
        ("beta", "BetaLong", [_trade(
            "LONG", "2026-12-29 10:00:04", 40100, 40100, "P1",
            "2026-12-29 11:00:00", 40300, 40300, "P3")]),
    ])
    got = real_book.real_book(DAY_NOW, str(live))
    assert got["trips"][0]["lots"] == 2
    assert got["trips"][0]["entry_price"] == 40050
    rows = {r["strategy"]: r for r in got["sleeve_trips"]}
    assert rows["AlphaLong"]["entry_price"] == 40000
    assert rows["BetaLong"]["entry_price"] == 40100
    assert rows["AlphaLong"]["entry_price"] != 40050
    assert rows["BetaLong"]["exit_price"] == 40300


def test_netted_shared_orders_use_each_sleeve_seq_and_bridge_the_gap(tmp_path):
    # Same shape as the 12/09 hedge day: DEPV2's long entry closes
    # ShortOnly's short at the account, then DEPV2's exit reopens it.
    orders = [
        _order("S0946", 0, -1, 38531, "2026-12-09 09:46:05"),
        _order("S1001", -1, 0, 38886, "2026-12-09 10:01:03"),
        _order("S1046", 0, -1, 38530, "2026-12-09 10:46:02"),
        _order("S1343", -1, 0, 38630, "2026-12-09 13:43:01"),
    ]
    live = _write_book(tmp_path, orders=orders, sleeves=[
        ("short_only", "ShortOnly", [_trade(
            "SHORT", "2026-12-09 09:46:05", 38531, 38531, "S0946",
            "2026-12-09 13:43:01", 38630, 38630, "S1343")]),
        ("depv2", "DEPV2", [_trade(
            "LONG", "2026-12-09 10:01:03", 38886, 38886, "S1001",
            "2026-12-09 10:46:02", 38530, 38530, "S1046")]),
    ])
    now = datetime(2026, 12, 9, 14, 0, tzinfo=TZ_TPE)
    got = real_book.real_book(now, str(live))
    assert [r["strategy"] for r in reversed(got["trips"])] == [
        "ShortOnly, DEPV2", "DEPV2, ShortOnly"]
    rows = {r["strategy"]: r for r in got["sleeve_trips"]}
    assert set(rows) == {"ShortOnly", "DEPV2"}
    assert (rows["ShortOnly"]["entry_price"], rows["ShortOnly"]["exit_price"]) == (
        38531, 38630)
    assert (rows["DEPV2"]["entry_price"], rows["DEPV2"]["exit_price"]) == (
        38886, 38530)
    assert rows["ShortOnly"]["strategy"] == "ShortOnly"
    assert rows["DEPV2"]["strategy"] == "DEPV2"
    account_net = round(sum(t["net_pnl"] for t in got["trips"]), 2)
    strategy_net = round(sum(t["net_pnl"] for t in got["sleeve_trips"]), 2)
    assert got["bridge"]["trading_day"]["account_net"] == account_net
    assert got["bridge"]["trading_day"]["strategy_net"] == strategy_net
    assert got["bridge"]["trading_day"]["bridge_net"] == round(
        account_net - strategy_net, 2)


def test_missing_broker_fill_is_unattributed_not_a_guessed_price(tmp_path):
    orders = [
        _order("M1", 0, 1, 40000, "2026-12-29 10:00:00"),
        _order("M2", 1, 0, 0, "2026-12-29 11:00:00", fill_qty=0),
    ]
    live = _write_book(tmp_path, orders=orders, sleeves=[
        ("depv2", DEPV2, [_trade(
            "LONG", "2026-12-29 10:00:00", 40000, 40000, "M1",
            "2026-12-29 11:00:00", 40100, 40100, "M2")]),
    ])
    got = real_book.real_book(DAY_NOW, str(live))
    row = got["sleeve_trips"][0]
    assert row["strategy"] == DEPV2
    assert row["entry_price"] == 40000
    assert row["exit_price"] is None
    assert row["unattributed"] is True
    assert row["missing"] is True
    assert row["gross_pnl"] is None and row["net_pnl"] is None
    # The session still recorded 40100; that price is not invented onto the row.
    assert row["exit_price"] != 40100


def test_internal_net_zero_paper_close_is_omitted_from_real_sleeve_rows(tmp_path):
    # Two sleeves offset with no broker order: real_lots 0, paper, seqs cleared.
    orders = [
        _order("Z1", 0, 1, 39000, "2026-12-29 09:00:00"),
        _order("Z2", 1, 0, 39010, "2026-12-29 09:30:00"),
    ]
    paper = _trade(
        "SHORT", "2026-12-29 10:00:00", 39100, 0, "",
        "2026-12-29 10:30:00", 39050, 0, "", real_lots=0)
    paper["source"] = "paper"
    live = _write_book(tmp_path, orders=orders, sleeves=[
        ("depv2", DEPV2, [_trade(
            "LONG", "2026-12-29 09:00:00", 39000, 39000, "Z1",
            "2026-12-29 09:30:00", 39010, 39010, "Z2")]),
        ("short_only", SHORT_ONLY, [paper]),
    ])
    got = real_book.real_book(DAY_NOW, str(live))
    assert [r["strategy"] for r in got["sleeve_trips"]] == [DEPV2]
    assert all(r["strategy"] != SHORT_ONLY for r in got["sleeve_trips"])


def test_account_episode_totals_stay_on_the_existing_book_fields(tmp_path):
    orders = [
        _order("D2916", 0, 1, 38645, "2026-12-29 09:16:00"),
        _order("D2946", 1, 2, 38725, "2026-12-29 09:46:01"),
        _order("D1201", 2, 1, 38868, "2026-12-29 12:01:01"),
        _order("D1342", 1, 0, 39095, "2026-12-29 13:42:59"),
    ]
    live = _write_book(tmp_path, orders=orders, sleeves=[
        ("depv2", DEPV2, [_trade(
            "LONG", "2026-12-29 09:16:00", 38645, 38645, "D2916",
            "2026-12-29 12:01:01", 38868, 38868, "D1201")]),
        ("long_only", LONG_ONLY, [_trade(
            "LONG", "2026-12-29 09:46:01", 38725, 38725, "D2946",
            "2026-12-29 13:42:59", 39095, 39095, "D1342")]),
    ])
    got = real_book.real_book(DAY_NOW, str(live))
    shim = book.real_book(DAY_NOW, str(live))
    for key in ("trips", "today", "session", "days", "period", "open_episode"):
        assert got[key] == shim[key]
    assert got["today"]["trades"] == 1
    assert got["period"]["trades"] == 1
