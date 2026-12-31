"""Broker reconciliation for the daily scorecard (issue #537).

Fixtures write the same files the live coordinator and recorder write,
then ``generate_due`` / ``build_scorecard`` read them through the real
loaders. Internal reconcile state is never planted.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import yaml

from src.live.session_store import save_session
from src.scorecard.book import trade_cost
from src.scorecard.build import build_scorecard
from src.scorecard.events import start_recorder
from src.scorecard.generate import generate_due, resolve_runtime_paths, scorecard_paths

TZ = timezone(timedelta(hours=8))
PV = 10
DAY = "2026-12-21"


def _tpe(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def _deal_row(seq: str, price: int, when: str, *, qty: int = 1,
              deal: str = "0000001133", product: str = "TM2701") -> str:
    """OnNewData type-D row. Field [0] empty; seq is SeqNo [47]."""
    date, clock = when.split(" ")
    ymd = date.replace("-", "")
    fields = [""] * 48
    fields[2] = "D"
    fields[3] = "N"
    fields[6] = "BNI10"
    fields[8] = product
    fields[10] = "u1001"
    fields[11] = f"{price}.000000"
    fields[20] = str(qty)
    fields[23] = ymd
    fields[24] = clock
    fields[38] = deal
    fields[47] = seq
    return ",".join(fields)


def _trade(*, side, entry_dt, exit_dt, sim_in, sim_out, real_in, real_out,
           seq_in, seq_out, source="real"):
    sign = 1 if side == "LONG" else -1
    pnl = (sim_out - sim_in) * sign * PV
    return {
        "tag": side.title(), "side": side, "qty": 1,
        "entry_price": sim_in, "exit_price": sim_out,
        "entry_dt": entry_dt, "exit_dt": exit_dt, "pnl": pnl,
        "exit_tag": "Close", "cost": 0,
        "real_entry_price": real_in, "real_exit_price": real_out,
        "real_entry_dt": entry_dt + ":02",
        "real_exit_dt": exit_dt + ":03",
        "real_exit_estimated": False, "source": source,
        "entry_order_seq": seq_in, "exit_order_seq": seq_out,
        "seq_tracked": True, "real_lots": 1,
    }


def _order(seq, cur, tgt, price, when):
    delta = tgt - cur
    fill_time = when if len(when) > 16 else when + ":00"
    return {
        "symbol": "TMF00", "current_net_qty": cur, "target_net_qty": tgt,
        "delta_qty": delta, "buy_sell": "BUY" if delta > 0 else "SELL",
        "qty": abs(delta), "seq_no": seq, "fill_price": price,
        "fill_qty": abs(delta), "fill_time": fill_time, "price_source": "deal",
        "execution_mode": "auto",
        "ts": fill_time.replace(" ", "T") + "+08:00",
    }


def _write_session(live: Path, sid: str, trades: list, *, saved_at: str):
    bot = live / f"TMF00_{sid}"
    bot.mkdir(parents=True, exist_ok=True)
    save_session(str(bot / "session.json"), {
        "strategy": sid, "symbol": "TMF00", "bot_name": sid,
        "point_value": PV, "target_interval": 60, "trading_mode": "paper",
        "saved_at": saved_at,
        "broker": {
            "position_size": 0, "position_side": None,
            "trades": trades, "_cumulative_pnl": sum(t["pnl"] for t in trades),
            "point_value": PV, "cost_enabled": False,
        },
    })


def _rights_payload(realized: int, fee: int, tax: int, *,
                    read_at: str, oi_net: int = 0, float_pnl: int = 0):
    return {
        "realized_pnl": str(realized),
        "fee": str(fee),
        "tax": str(tax),
        "float_pnl": str(float_pnl),
        "equity": "100000",
        "oi_net": oi_net,
        "read_at": read_at,
    }


def _install(tmp_path: Path, *, sleeves, trades, orders, fills,
             rights=None, state_extra=None, dropped=False,
             skip_events=False, skip_rights=False):
    live = tmp_path / "data" / "live"
    state = tmp_path / "data" / "portfolio_state"
    live.mkdir(parents=True)
    state.mkdir(parents=True)
    saved = f"{DAY} 13:45:01"
    state_sleeves = []
    for spec in sleeves:
        sid = spec["sleeve_id"]
        rows = trades.get(sid, [])
        _write_session(live, sid, rows, saved_at=saved)
        state_sleeves.append({
            **spec,
            "trades": spec.get("trades", len(rows)),
            "virtual_position": spec.get("virtual_position", 0),
        })
    payload = {
        "version": 1, "updated_at": f"{DAY}T13:45:01+08:00", "symbol": "TMF00",
        "execution_mode": "auto", "current_real_net_qty": 0,
        "target_net_qty": 0, "guard_halted": False, "guard_paused": False,
        "guard_reason": "", "sleeves": state_sleeves, "stats": {},
        "trading_guard": {"fill_pending": False},
    }
    payload.update(state_extra or {})
    (state / "portfolio_state.json").write_text(json.dumps(payload), encoding="utf-8")
    (state / "net_orders.jsonl").write_text(
        "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in orders),
        encoding="utf-8")
    if not skip_events:
        rec = start_recorder(str(state))
        assert rec is not None
        try:
            rec.enqueue("run_start", {"execution_mode": "auto"})
            for raw in fills:
                rec.enqueue_fill(raw)
            if dropped:
                rec.enqueue("dropped", {"count": 1, "recv_at": f"{DAY}T10:00:00+08:00"})
            if not skip_rights and rights is not None:
                rec.enqueue("rights", rights)
            rec.flush(timeout=2.0)
        finally:
            rec.stop()
    config = tmp_path / "portfolio.yaml"
    config.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": PV,
            "execution_mode": "auto",
            "log_dir": str(live), "state_dir": str(state),
        },
        "sleeves": [
            {"id": s["sleeve_id"], "strategy": s.get("strategy_name") or s["sleeve_id"],
             "mode": "real"}
            for s in sleeves
        ],
    }), encoding="utf-8")
    return {
        "live": live, "state": state, "config": config,
        "runtime": resolve_runtime_paths(str(config)),
    }


def _generate(inst, now=None):
    written = generate_due(inst["runtime"], now=now or _tpe(f"{DAY} 14:00"))
    json_path, _fills = scorecard_paths(inst["runtime"]["log_dir"], DAY)
    doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
    return written, doc


def _one_round_trip():
    seq_in, seq_out = "5370000000001", "5370000000002"
    entry, exit_ = 38645, 38868
    trade = _trade(
        side="LONG", entry_dt=f"{DAY} 09:16", exit_dt=f"{DAY} 12:01",
        sim_in=entry, sim_out=exit_, real_in=entry, real_out=exit_,
        seq_in=seq_in, seq_out=seq_out)
    orders = [
        _order(seq_in, 0, 1, entry, f"{DAY} 09:16:02"),
        _order(seq_out, 1, 0, exit_, f"{DAY} 12:01:03"),
    ]
    fills = [
        _deal_row(seq_in, entry, f"{DAY} 09:16:02", deal="d1"),
        _deal_row(seq_out, exit_, f"{DAY} 12:01:03", deal="d2"),
    ]
    cost = trade_cost(PV, entry, exit_, 1)
    gross = (exit_ - entry) * PV
    fee = 30
    tax = int(cost - fee)
    rights = _rights_payload(
        gross, fee, tax, read_at=f"{DAY}T13:50:00+08:00")
    sleeves = [{"sleeve_id": "depv2", "strategy_name": "DEPV2",
                "execution_mode": "real"}]
    return {
        "sleeves": sleeves,
        "trades": {"depv2": [trade]},
        "orders": orders,
        "fills": fills,
        "rights": rights,
        "cost": cost,
        "gross": gross,
        "net": gross - cost,
        "fee": fee,
        "tax": tax,
        "seq_in": seq_in,
        "seq_out": seq_out,
        "entry": entry,
        "exit": exit_,
    }


def test_matching_day_reconciles(tmp_path):
    fx = _one_round_trip()
    inst = _install(tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
                    orders=fx["orders"], fills=fx["fills"], rights=fx["rights"])
    written, doc = _generate(inst)
    assert DAY in written
    recon = doc["reconciliation"]
    assert recon["status"] == "ok", recon
    assert recon["band_twd"] == 20
    assert recon["mismatches"] == []
    assert recon["checked"]["fees_tax"]["delta"] == 0
    assert recon["checked"]["net_pnl"]["delta"] == 0
    fill = next(r for r in recon["fills"] if r["seq"] == fx["seq_in"])
    assert fill["product"] == "TM2701"
    assert fill["legs"][0]["sleeve"] == "depv2"
    assert fill["broker_new_close"] == "new"
    assert fill["effect"] == "open"


def test_night_session_rights_after_1500_do_not_replace_close_window(tmp_path):
    """note_rights latches on trading_day_key, which rolls at 15:00.

    A later same-calendar-day snapshot is the next night, not this day's
    close. Catch-up / CLI rebuild after 15:00 must keep the 13:50 reading.
    """
    fx = _one_round_trip()
    inst = _install(tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
                    orders=fx["orders"], fills=fx["fills"], rights=fx["rights"])
    rec = start_recorder(str(inst["state"]))
    assert rec is not None
    try:
        rec.enqueue("rights", _rights_payload(
            fx["gross"] + 400, fx["fee"] + 40, fx["tax"],
            read_at=f"{DAY}T15:30:00+08:00"))
        rec.flush(timeout=2.0)
    finally:
        rec.stop()
    written, doc = _generate(inst, now=_tpe(f"{DAY} 16:00"))
    assert DAY in written
    recon = doc["reconciliation"]
    assert recon["status"] == "ok", recon
    assert recon["checked"]["fees_tax"]["delta"] == 0
    assert recon["checked"]["net_pnl"]["delta"] == 0

    # A night-only snapshot is not a close-window reading.
    inst2 = _install(
        tmp_path / "night_only", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"],
        rights=_rights_payload(
            fx["gross"], fx["fee"], fx["tax"],
            read_at=f"{DAY}T15:30:00+08:00"))
    rt = inst2["runtime"]
    doc2, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 16:00"), execution_mode="auto")
    assert doc2["reconciliation"]["status"] == "unavailable"
    assert "missing_rights" in doc2["reconciliation"]["unavailable_reasons"]


def test_fees_and_net_band_20_passes_21_fails(tmp_path):
    fx = _one_round_trip()
    for delta, expect in ((20, "ok"), (21, "mismatch"), (-20, "ok"), (-21, "mismatch")):
        rights = _rights_payload(
            fx["gross"], fx["fee"], fx["tax"] + delta,
            read_at=f"{DAY}T13:50:00+08:00")
        inst = _install(
            tmp_path / f"fee{delta}", sleeves=fx["sleeves"], trades=fx["trades"],
            orders=fx["orders"], fills=fx["fills"], rights=rights)
        _written, doc = _generate(inst)
        recon = doc["reconciliation"]
        assert recon["status"] == expect, (delta, recon)
        if expect == "mismatch":
            assert any(m["layer"] == "fees_tax" for m in recon["mismatches"])

    # Net P&L: shift realized so _net_of moves by ±20 / ±21. Fees stay exact.
    for delta, expect in ((20, "ok"), (21, "mismatch"), (-20, "ok"), (-21, "mismatch")):
        rights = _rights_payload(
            fx["gross"] + delta, fx["fee"], fx["tax"],
            read_at=f"{DAY}T13:50:00+08:00")
        inst = _install(
            tmp_path / f"net{delta}", sleeves=fx["sleeves"], trades=fx["trades"],
            orders=fx["orders"], fills=fx["fills"], rights=rights)
        _written, doc = _generate(inst)
        recon = doc["reconciliation"]
        assert recon["status"] == expect, (delta, recon)
        if expect == "mismatch":
            assert any(m["layer"] == "net_pnl" for m in recon["mismatches"])


def test_missing_extra_foreign_wrong_qty_wrong_price(tmp_path):
    fx = _one_round_trip()

    inst = _install(
        tmp_path / "missing", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"][:1], rights=fx["rights"])
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "mismatch"
    assert any(m["layer"] == "fill" and m["key"] == fx["seq_out"] for m in recon["mismatches"])

    extra_fills = fx["fills"] + [
        _deal_row(fx["seq_in"], fx["entry"], f"{DAY} 09:16:03", deal="d1b")]
    inst = _install(
        tmp_path / "extra", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=extra_fills, rights=fx["rights"])
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "mismatch"
    assert any(m["layer"] == "fill" and m["key"] == fx["seq_in"] for m in recon["mismatches"])

    foreign = fx["fills"] + [
        _deal_row("5370000000999", 38600, f"{DAY} 10:00:00", deal="fx")]
    inst = _install(
        tmp_path / "foreign", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=foreign, rights=fx["rights"])
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "mismatch"
    assert any(m["actual"] == "foreign" for m in recon["mismatches"])

    qty_orders = [
        _order(fx["seq_in"], 0, 1, fx["entry"], f"{DAY} 09:16:02"),
        dict(_order(fx["seq_out"], 1, 0, fx["exit"], f"{DAY} 12:01:03"),
             fill_qty=2, qty=2),
    ]
    inst = _install(
        tmp_path / "qty", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=qty_orders, fills=fx["fills"], rights=fx["rights"])
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "mismatch"
    assert any(m["layer"] == "fill" and m["key"] == fx["seq_out"] for m in recon["mismatches"])

    bad_px = [
        _deal_row(fx["seq_in"], fx["entry"] + 1, f"{DAY} 09:16:02", deal="d1"),
        fx["fills"][1],
    ]
    inst = _install(
        tmp_path / "price", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=bad_px, rights=fx["rights"])
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "mismatch"
    assert any(m["layer"] == "fill" and str(m["key"]).endswith(":price")
               for m in recon["mismatches"])


def test_missing_rights_before_last_fill_open_book_and_coverage_unavailable(tmp_path):
    fx = _one_round_trip()

    inst = _install(
        tmp_path / "norights", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=fx["rights"],
        skip_rights=True)
    # generate_due waits for rights; build_scorecard still runs.
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    assert doc["reconciliation"]["status"] == "unavailable"
    assert "missing_rights" in doc["reconciliation"]["unavailable_reasons"]

    early = _rights_payload(
        fx["gross"], fx["fee"], fx["tax"],
        read_at=f"{DAY}T12:00:00+08:00")
    inst = _install(
        tmp_path / "early", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=early)
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    # 12:00 is before 13:45, so the post-close reading is missing.
    assert doc["reconciliation"]["status"] == "unavailable"

    before_fill = _rights_payload(
        fx["gross"], fx["fee"], fx["tax"],
        read_at=f"{DAY}T13:50:00+08:00")
    late_fills = [
        fx["fills"][0],
        _deal_row(fx["seq_out"], fx["exit"], f"{DAY} 13:55:00", deal="d2"),
    ]
    late_orders = [
        fx["orders"][0],
        _order(fx["seq_out"], 1, 0, fx["exit"], f"{DAY} 13:55:00"),
    ]
    inst = _install(
        tmp_path / "beforefill", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=late_orders, fills=late_fills, rights=before_fill)
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    recon = doc["reconciliation"]
    assert recon["status"] == "unavailable"
    assert (
        "rights_before_last_fill" in recon["unavailable_reasons"]
        or "missing_rights" in recon["unavailable_reasons"]
    )

    open_rights = dict(fx["rights"])
    open_rights["oi_net"] = 1
    inst = _install(
        tmp_path / "open", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=open_rights)
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    assert doc["reconciliation"]["status"] == "unavailable"
    assert "open_book" in doc["reconciliation"]["unavailable_reasons"]
    assert doc["account"]["rights"]["oi_net"] == 1

    inst = _install(
        tmp_path / "dropped", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=fx["rights"],
        dropped=True)
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "unavailable"
    assert "dropped_events" in recon["unavailable_reasons"]

    inst = _install(
        tmp_path / "noevents", sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=fx["rights"],
        skip_events=True)
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    assert doc["reconciliation"]["status"] == "unavailable"


def test_login_replayed_fills_are_not_double_counted(tmp_path):
    fx = _one_round_trip()
    replayed = fx["fills"] + [
        _deal_row(fx["seq_in"], fx["entry"], f"{DAY} 09:16:02", deal="d1"),
        _deal_row(fx["seq_out"], fx["exit"], f"{DAY} 12:01:03", deal="d2"),
    ]
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=replayed, rights=fx["rights"])
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "ok", recon
    assert recon["checked"]["fills"] == 2


def test_netted_pair_reconciles_and_shows_sleeve_legs(tmp_path):
    """#532 option A: opposite sleeves, one net order per change."""
    s_in, l_in, l_out, s_out = (
        "5370000000101", "5370000000102", "5370000000103", "5370000000104")
    short = _trade(
        side="SHORT", entry_dt=f"{DAY} 09:20", exit_dt=f"{DAY} 11:40",
        sim_in=38600, sim_out=38520, real_in=38600, real_out=38520,
        seq_in=s_in, seq_out=s_out)
    long = _trade(
        side="LONG", entry_dt=f"{DAY} 10:05", exit_dt=f"{DAY} 11:10",
        sim_in=38550, sim_out=38580, real_in=38550, real_out=38580,
        seq_in=l_in, seq_out=l_out)
    orders = [
        _order(s_in, 0, -1, 38600, f"{DAY} 09:20:02"),
        _order(l_in, -1, 0, 38550, f"{DAY} 10:05:02"),
        _order(l_out, 0, -1, 38580, f"{DAY} 11:10:02"),
        _order(s_out, -1, 0, 38520, f"{DAY} 11:40:02"),
    ]
    fills = [
        _deal_row(s_in, 38600, f"{DAY} 09:20:02", deal="n1"),
        _deal_row(l_in, 38550, f"{DAY} 10:05:02", deal="n2"),
        _deal_row(l_out, 38580, f"{DAY} 11:10:02", deal="n3"),
        _deal_row(s_out, 38520, f"{DAY} 11:40:02", deal="n4"),
    ]
    # Account FIFO: short 38600 closed at 38550, then short 38580 closed at 38520.
    gross = (38600 - 38550) * PV + (38580 - 38520) * PV
    cost = (trade_cost(PV, 38600, 38550, 1) + trade_cost(PV, 38580, 38520, 1))
    fee = 60
    tax = int(cost - fee)
    rights = _rights_payload(gross, fee, tax, read_at=f"{DAY}T13:50:00+08:00")
    sleeves = [
        {"sleeve_id": "short_s", "strategy_name": "ShortS", "execution_mode": "real"},
        {"sleeve_id": "long_s", "strategy_name": "LongS", "execution_mode": "real"},
    ]
    inst = _install(
        tmp_path, sleeves=sleeves,
        trades={"short_s": [short], "long_s": [long]},
        orders=orders, fills=fills, rights=rights)
    recon = _generate(inst)[1]["reconciliation"]
    assert recon["status"] == "ok", recon
    by_seq = {row["seq"]: row for row in recon["fills"]}
    long_entry = by_seq[l_in]
    assert long_entry["broker_new_close"] == "close"
    assert long_entry["effect"] == "close"
    assert long_entry["netted"] is True
    assert {leg["sleeve"] for leg in long_entry["legs"]} == {"long_s"}
    assert long_entry["legs"][0]["action"] == "entry"
    long_exit = by_seq[l_out]
    assert long_exit["netted"] is True
    assert long_exit["broker_new_close"] == "new"
    assert {leg["sleeve"] for leg in long_exit["legs"]} == {"long_s"}
    assert recon["bridge"]["bridge_net"] == 0


def test_unattributed_reversal_fill_is_attribution_mismatch(tmp_path):
    s_in, l_in, l_out, s_out = (
        "5370000000201", "5370000000202", "5370000000203", "5370000000204")
    # #532-style netted pair, but the short exit never received its seq.
    short = _trade(
        side="SHORT", entry_dt=f"{DAY} 09:20", exit_dt=f"{DAY} 11:40",
        sim_in=38600, sim_out=38520, real_in=38600, real_out=0,
        seq_in=s_in, seq_out="")
    long = _trade(
        side="LONG", entry_dt=f"{DAY} 10:05", exit_dt=f"{DAY} 11:10",
        sim_in=38550, sim_out=38580, real_in=38550, real_out=38580,
        seq_in=l_in, seq_out=l_out)
    orders = [
        _order(s_in, 0, -1, 38600, f"{DAY} 09:20:02"),
        _order(l_in, -1, 0, 38550, f"{DAY} 10:05:02"),
        _order(l_out, 0, -1, 38580, f"{DAY} 11:10:02"),
        _order(s_out, -1, 0, 38520, f"{DAY} 11:40:02"),
    ]
    fills = [
        _deal_row(s_in, 38600, f"{DAY} 09:20:02", deal="u1"),
        _deal_row(l_in, 38550, f"{DAY} 10:05:02", deal="u2"),
        _deal_row(l_out, 38580, f"{DAY} 11:10:02", deal="u3"),
        _deal_row(s_out, 38520, f"{DAY} 11:40:02", deal="u4"),
    ]
    gross = (38600 - 38550) * PV + (38580 - 38520) * PV
    cost = trade_cost(PV, 38600, 38550, 1) + trade_cost(PV, 38580, 38520, 1)
    rights = _rights_payload(gross, 60, int(cost - 60),
                             read_at=f"{DAY}T13:50:00+08:00")
    sleeves = [
        {"sleeve_id": "short_s", "strategy_name": "ShortS", "execution_mode": "real"},
        {"sleeve_id": "long_s", "strategy_name": "LongS", "execution_mode": "real"},
    ]
    inst = _install(
        tmp_path, sleeves=sleeves,
        trades={"short_s": [short], "long_s": [long]},
        orders=orders, fills=fills, rights=rights)
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    recon = doc["reconciliation"]
    assert recon["status"] == "mismatch", recon
    assert any(m["layer"] == "attribution" for m in recon["mismatches"])
    # The reversal fill itself still matches the booking; the gap is attribution.
    assert not any(m["layer"] == "fill" and m["key"] == l_in for m in recon["mismatches"])


def test_handoff_side_without_fill_is_attribution_not_broker_mismatch(tmp_path):
    """#555: same-side handoff has no broker fill; still report the sleeve side."""
    seq_in, seq_out = "5370000000301", "5370000000302"
    first = _trade(
        side="SHORT", entry_dt=f"{DAY} 00:01", exit_dt=f"{DAY} 01:01",
        sim_in=38655, sim_out=38465, real_in=38655, real_out=0,
        seq_in=seq_in, seq_out="")
    second = _trade(
        side="SHORT", entry_dt=f"{DAY} 01:01", exit_dt=f"{DAY} 04:58",
        sim_in=38463, sim_out=38479, real_in=0, real_out=38479,
        seq_in="", seq_out=seq_out)
    # Night of 2026-12-20 belongs to trading day 2026-12-21.
    first["entry_dt"] = "2026-12-21 00:01"
    first["exit_dt"] = "2026-12-21 01:01"
    first["real_entry_dt"] = "2026-12-21 00:01:02"
    first["real_exit_dt"] = "2026-12-21 01:01:00"
    second["entry_dt"] = "2026-12-21 01:01"
    second["exit_dt"] = "2026-12-21 04:58"
    second["real_entry_dt"] = ""
    second["real_exit_dt"] = "2026-12-21 04:58:03"
    orders = [
        _order(seq_in, 0, -1, 38655, "2026-12-21 00:01:03"),
        _order(seq_out, -1, 0, 38479, "2026-12-21 04:58:00"),
    ]
    fills = [
        _deal_row(seq_in, 38655, "2026-12-21 00:01:03", deal="h1"),
        _deal_row(seq_out, 38479, "2026-12-21 04:58:00", deal="h2"),
    ]
    gross = (38655 - 38479) * PV
    cost = trade_cost(PV, 38655, 38479, 1)
    rights = _rights_payload(gross, 30, int(cost - 30),
                             read_at=f"{DAY}T13:50:00+08:00")
    sleeves = [
        {"sleeve_id": "v3", "strategy_name": "V3", "execution_mode": "real"},
        {"sleeve_id": "short_only", "strategy_name": "ShortOnly",
         "execution_mode": "real"},
    ]
    inst = _install(
        tmp_path, sleeves=sleeves,
        trades={"v3": [first], "short_only": [second]},
        orders=orders, fills=fills, rights=rights)
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    recon = doc["reconciliation"]
    assert recon["status"] == "mismatch", recon
    assert recon["mismatches"]
    assert all(m["layer"] == "attribution" for m in recon["mismatches"])
    assert not any(m["layer"] == "fill" for m in recon["mismatches"])


def test_rights_at_134459_alone_is_unavailable(tmp_path):
    fx = _one_round_trip()
    rights = _rights_payload(
        fx["gross"], fx["fee"], fx["tax"],
        read_at=f"{DAY}T13:44:59+08:00")
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=rights)
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    assert doc["reconciliation"]["status"] == "unavailable"
    assert "missing_rights" in doc["reconciliation"]["unavailable_reasons"]


def test_multiset_price_mismatch(tmp_path):
    seq = "5370000000401"
    trade = _trade(
        side="LONG", entry_dt=f"{DAY} 09:16", exit_dt=f"{DAY} 12:01",
        sim_in=38645, sim_out=38645, real_in=38645, real_out=38645,
        seq_in=seq, seq_out="5370000000402")
    trade["qty"] = 2
    trade["real_lots"] = 2
    orders = [
        dict(_order(seq, 0, 2, 38645, f"{DAY} 09:16:02"), qty=2, fill_qty=1),
        dict(_order(seq, 0, 2, 38646, f"{DAY} 09:16:03"), qty=2, fill_qty=1,
             delta_qty=2, buy_sell="BUY"),
        _order("5370000000402", 2, 0, 38645, f"{DAY} 12:01:03"),
    ]
    # Second partial keeps the same from/to so group_orders joins the seq.
    orders[1]["current_net_qty"] = 0
    orders[1]["target_net_qty"] = 2
    fills = [
        _deal_row(seq, 38645, f"{DAY} 09:16:02", deal="m1", qty=1),
        _deal_row(seq, 38645, f"{DAY} 09:16:03", deal="m2", qty=1),
        _deal_row("5370000000402", 38645, f"{DAY} 12:01:03", deal="m3", qty=2),
    ]
    orders[2]["qty"] = 2
    orders[2]["fill_qty"] = 2
    gross = 0
    cost = trade_cost(PV, 38645, 38645, 2)
    rights = _rights_payload(gross, 60, int(cost - 60),
                             read_at=f"{DAY}T13:50:00+08:00")
    sleeves = [{"sleeve_id": "depv2", "strategy_name": "DEPV2",
                "execution_mode": "real"}]
    inst = _install(
        tmp_path, sleeves=sleeves, trades={"depv2": [trade]},
        orders=orders, fills=fills, rights=rights)
    recon = build_scorecard(
        trading_day=DAY, log_dir=inst["runtime"]["log_dir"],
        state_dir=inst["runtime"]["state_dir"],
        symbol="TMF00", point_value=PV, sleeves=inst["runtime"]["sleeves"],
        config_path=inst["runtime"]["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")[0]["reconciliation"]
    assert recon["status"] == "mismatch", recon
    assert any(m["layer"] == "fill" and str(m["key"]).endswith(":price")
               for m in recon["mismatches"])


def test_catch_up_after_night_entry_still_ok(tmp_path):
    fx = _one_round_trip()
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"] + [
            _order("5370000000501", 0, 1, 38900, f"{DAY} 15:30:00"),
        ],
        fills=fx["fills"], rights=fx["rights"],
        state_extra={"current_real_net_qty": 1})
    rec = start_recorder(str(inst["state"]))
    assert rec is not None
    try:
        rec.enqueue_fill(_deal_row(
            "5370000000501", 38900, f"{DAY} 15:30:00", deal="n1"))
        rec.flush(timeout=2.0)
    finally:
        rec.stop()
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 16:00"), execution_mode="auto")
    recon = doc["reconciliation"]
    assert recon["status"] == "ok", recon
    assert recon["checked"]["position"]["coordinator"] == 0
    assert recon["checked"]["position"]["broker"] == 0


def test_empty_symbol_does_not_crash(tmp_path):
    fx = _one_round_trip()
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"], rights=fx["rights"])
    state_path = inst["state"] / "portfolio_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["symbol"] = ""
    state_path.write_text(json.dumps(state), encoding="utf-8")
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{DAY} 14:00"), execution_mode="auto")
    recon = doc["reconciliation"]
    assert recon["status"] == "mismatch"
    assert "reconcile_error" not in (recon.get("unavailable_reasons") or [])
    assert recon["mismatches"]
    assert all(m["layer"] in ("lots", "attribution") for m in recon["mismatches"])


class _RightsMonitor:
    def __init__(self, oi_net=0):
        self.rights = {
            "realized_pnl": "0", "realized_cost": "0", "tax": "0",
            "float_pnl": "0", "equity": "100000",
        }
        self.oi_net = oi_net

    def get_signed_position(self, prefix):
        if self.oi_net is None:
            raise RuntimeError("oi unknown")
        return self.oi_net


def _quiet_runtime(tmp_path: Path):
    live = tmp_path / "data" / "live"
    state = tmp_path / "data" / "portfolio_state"
    live.mkdir(parents=True)
    state.mkdir(parents=True)
    _write_session(live, "depv2", [], saved_at="2026-12-21 13:45:01")
    _write_state_quiet(state)
    (state / "net_orders.jsonl").write_text("", encoding="utf-8")
    config = tmp_path / "portfolio.yaml"
    config.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": PV, "execution_mode": "auto",
            "log_dir": str(live), "state_dir": str(state),
        },
        "sleeves": [{"id": "depv2", "strategy": "DEPV2", "mode": "real"}],
    }), encoding="utf-8")
    return live, state, resolve_runtime_paths(str(config))


def _write_state_quiet(state: Path, *, net=0):
    state.mkdir(parents=True, exist_ok=True)
    (state / "portfolio_state.json").write_text(json.dumps({
        "version": 1, "updated_at": "2026-12-21T13:45:01+08:00",
        "symbol": "TMF00", "execution_mode": "auto",
        "current_real_net_qty": net, "target_net_qty": 0,
        "guard_halted": False, "guard_paused": False, "guard_reason": "",
        "sleeves": [{"sleeve_id": "depv2", "strategy_name": "DEPV2",
                     "execution_mode": "real", "virtual_position": 0, "trades": 0}],
        "stats": {}, "trading_guard": {"fill_pending": False},
    }), encoding="utf-8")


def _drive_snapshot(rec, monitor, when: datetime):
    from scripts.run_portfolio import _record_rights_snapshot

    class _Coord:
        _exec_events = rec

    _record_rights_snapshot(None, _Coord(), monitor, "TMF00", when)
    rec.flush(timeout=2.0)


def _close_window_reads(state: Path, day: str) -> list[dict]:
    from src.scorecard.build import load_exec_events
    events, status, _ = load_exec_events(str(state))
    assert status == "ok"
    out = []
    for event in events or []:
        if event.get("event") != "rights":
            continue
        stamp = str(event.get("read_at") or "")
        if not stamp.startswith(day):
            continue
        clock = stamp[11:19]
        if "13:45:00" <= clock < "15:00:00":
            out.append(event)
    return out


def test_three_trading_days_record_close_window_and_write_ok(tmp_path):
    """One process, no restart, across 15:00 latch rolls."""
    live, state, runtime = _quiet_runtime(tmp_path)
    rec = start_recorder(str(state))
    assert rec is not None
    monitor = _RightsMonitor(0)
    try:
        rec.enqueue("run_start", {"execution_mode": "auto"})
        for day in ("2026-12-21", "2026-12-22", "2026-12-23"):
            _drive_snapshot(rec, monitor, _tpe(f"{day} 13:50"))
            written = generate_due(runtime, now=_tpe(f"{day} 14:00"))
            assert day in written, (day, written)
            assert _close_window_reads(state, day), day
            json_path, _ = scorecard_paths(str(live), day)
            doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
            assert doc["reconciliation"]["status"] == "ok", doc["reconciliation"]
            _drive_snapshot(rec, monitor, _tpe(f"{day} 15:30"))
    finally:
        rec.stop()


def test_nonflat_or_unknown_oi_still_writes_scorecard(tmp_path):
    live, state, runtime = _quiet_runtime(tmp_path)
    rec = start_recorder(str(state))
    assert rec is not None
    try:
        rec.enqueue("run_start", {"execution_mode": "auto"})
        _drive_snapshot(rec, _RightsMonitor(1), _tpe("2026-12-21 13:50"))
        written = generate_due(runtime, now=_tpe("2026-12-21 14:00"))
        assert "2026-12-21" in written
        doc = json.loads(Path(scorecard_paths(str(live), "2026-12-21")[0]).read_text())
        assert doc["reconciliation"]["status"] == "unavailable"

        live2, state2, runtime2 = _quiet_runtime(tmp_path / "unknown")
        rec2 = start_recorder(str(state2))
        assert rec2 is not None
        try:
            rec2.enqueue("run_start", {"execution_mode": "auto"})
            _drive_snapshot(rec2, _RightsMonitor(None), _tpe("2026-12-21 13:50"))
            written2 = generate_due(runtime2, now=_tpe("2026-12-21 14:00"))
            assert "2026-12-21" in written2
            doc2 = json.loads(Path(scorecard_paths(str(live2), "2026-12-21")[0]).read_text())
            assert doc2["reconciliation"]["status"] == "unavailable"
        finally:
            rec2.stop()
    finally:
        rec.stop()


def test_restart_mid_afternoon_records_close_window_again(tmp_path):
    live, state, runtime = _quiet_runtime(tmp_path)
    rec = start_recorder(str(state))
    assert rec is not None
    monitor = _RightsMonitor(0)
    try:
        rec.enqueue("run_start", {"execution_mode": "auto"})
        _drive_snapshot(rec, monitor, _tpe("2026-12-21 13:50"))
    finally:
        rec.stop()
    rec = start_recorder(str(state))
    assert rec is not None
    try:
        _drive_snapshot(rec, monitor, _tpe("2026-12-21 14:10"))
        written = generate_due(runtime, now=_tpe("2026-12-21 14:20"))
        assert "2026-12-21" in written
        reads = _close_window_reads(state, "2026-12-21")
        assert len(reads) >= 2
        doc = json.loads(Path(scorecard_paths(str(live), "2026-12-21")[0]).read_text())
        assert doc["reconciliation"]["status"] == "ok", doc["reconciliation"]
    finally:
        rec.stop()


def test_empty_ledger_nonzero_live_net_is_unavailable(tmp_path):
    live, state, runtime = _quiet_runtime(tmp_path)
    _write_state_quiet(state, net=1)
    rec = start_recorder(str(state))
    assert rec is not None
    try:
        rec.enqueue("run_start", {"execution_mode": "auto"})
        _drive_snapshot(rec, _RightsMonitor(0), _tpe("2026-12-21 13:50"))
        written = generate_due(runtime, now=_tpe("2026-12-21 14:00"))
        assert "2026-12-21" in written
        doc = json.loads(Path(scorecard_paths(str(live), "2026-12-21")[0]).read_text())
        assert doc["reconciliation"]["status"] == "unavailable"
        assert "close_net_unknown" in doc["reconciliation"]["unavailable_reasons"]
    finally:
        rec.stop()


def test_generate_writes_when_close_reading_oi_net_is_open(tmp_path):
    live, state, runtime = _quiet_runtime(tmp_path)
    _write_state_quiet(state, net=1)
    rec = start_recorder(str(state))
    assert rec is not None
    try:
        rec.enqueue("run_start", {"execution_mode": "auto"})
        _drive_snapshot(rec, _RightsMonitor(1), _tpe("2026-12-21 13:50"))
        written = generate_due(runtime, now=_tpe("2026-12-21 14:00"))
        assert "2026-12-21" in written
        doc = json.loads(Path(scorecard_paths(str(live), "2026-12-21")[0]).read_text())
        assert doc["status"] == "incomplete"
        assert "open_book" in doc["incomplete_reasons"]
        assert doc["account"]["rights"]["oi_net"] == 1
        assert doc["reconciliation"]["status"] == "unavailable"
    finally:
        rec.stop()


def test_latched_open_oi_stays_unavailable_after_flatten(tmp_path):
    live, state, runtime = _quiet_runtime(tmp_path)
    rec = start_recorder(str(state))
    assert rec is not None
    monitor = _RightsMonitor(1)
    try:
        rec.enqueue("run_start", {"execution_mode": "auto"})
        _drive_snapshot(rec, monitor, _tpe("2026-12-21 13:50"))
        monitor.oi_net = 0
        _drive_snapshot(rec, monitor, _tpe("2026-12-21 14:10"))
        written = generate_due(runtime, now=_tpe("2026-12-21 14:20"))
        assert "2026-12-21" in written
        reads = _close_window_reads(state, "2026-12-21")
        assert reads
        assert all(r.get("oi_net") == 1 for r in reads)
        doc = json.loads(Path(scorecard_paths(str(live), "2026-12-21")[0]).read_text())
        assert doc["account"]["rights"]["oi_net"] == 1
        assert doc["reconciliation"]["status"] == "unavailable"
        assert "open_book" in doc["reconciliation"]["unavailable_reasons"]
    finally:
        rec.stop()


def test_night_only_1530_reading_still_writes_scorecard(tmp_path):
    fx = _one_round_trip()
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
        orders=fx["orders"], fills=fx["fills"],
        rights=_rights_payload(
            fx["gross"], fx["fee"], fx["tax"],
            read_at=f"{DAY}T15:30:00+08:00"))
    written, doc = _generate(inst, now=_tpe(f"{DAY} 16:00"))
    assert DAY in written
    assert doc["reconciliation"]["status"] == "unavailable"
    assert "missing_rights" in doc["reconciliation"]["unavailable_reasons"]
