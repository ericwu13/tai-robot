"""Scorecard reconcile counts a marked handoff side as attributed (#575).

The Dec 31 fixture is built through the real PortfolioCoordinator and
``session.json``, then ``build_scorecard`` reads those files through
``book.read_session``. Internal reconcile results are never planted.

``LiveRunner`` stamps ``exit_dt`` at the bar end (PR #564). The fixture
freezes ``live_runner.datetime`` to each bar so the handoff exit stays
on trading day 2026-12-31. Scorecard ``now`` is then frozen before
15:00 TPE, after 15:00 TPE, and on another date.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from src.live.session_store import load_session, save_session
from src.scorecard import book
from src.scorecard.book import classify, trade_cost
from src.scorecard.build import build_scorecard
from src.scorecard.events import start_recorder
from src.scorecard.generate import resolve_runtime_paths
from src.scorecard.reconcile import _unattributed_sides
from tests.test_dashboard_real_pnl import PV as CLASSIFY_PV
from tests.test_dashboard_real_pnl import trade as classify_trade
from tests.test_issue_555_same_side_handoff import (
    ENTRY_PX,
    EXIT_PX,
    HANDOFF,
    _ShortOnly,
    _V3Short,
    _coord,
    _flatten,
    _handoff_bar,
    _open_v3,
    _recorder,
)
from tests.test_scorecard_handoff_fee import _freeze_live_clock
from tests.test_scorecard_reconcile import (
    DAY as RECON_DAY,
    PV,
    _deal_row,
    _install,
    _one_round_trip,
    _order,
    _rights_payload,
    _tpe,
    _trade,
)

TZ = timezone(timedelta(hours=8))
DAY = "2026-12-31"
WALL_CLOCKS = (
    datetime(2026, 12, 31, 14, 59, tzinfo=TZ),
    datetime(2026, 12, 31, 15, 13, tzinfo=TZ),
    datetime(2026, 12, 22, 14, 59, tzinfo=TZ),
)


def _freeze_datetime_now(monkeypatch, when: datetime) -> None:
    """Pin ``datetime.now`` so a wall-clock read cannot move the trading day."""
    real = datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            stamp = when
            if tz is None:
                return stamp.replace(tzinfo=None)
            if stamp.tzinfo is None:
                return stamp.replace(tzinfo=tz)
            return stamp.astimezone(tz)

    monkeypatch.setattr("datetime.datetime", _Frozen)
    monkeypatch.setattr("src.scorecard.reconcile.datetime", _Frozen)
    monkeypatch.setattr("src.scorecard.build.datetime", _Frozen)
    monkeypatch.setattr("src.scorecard.generate.datetime", _Frozen)


def _write_runtime(tmp_path: Path) -> dict:
    state = tmp_path / "portfolio"
    rec = start_recorder(str(state))
    assert rec is not None
    try:
        rec.enqueue("run_start", {"execution_mode": "auto"})
        rec.enqueue_fill(_deal_row(
            "2315627400001", ENTRY_PX, f"{DAY} 00:01:00", deal="d1"))
        rec.enqueue_fill(_deal_row(
            "2315627400002", EXIT_PX, f"{DAY} 04:58:00", deal="d2"))
        cost = trade_cost(10, ENTRY_PX, EXIT_PX, 1)
        rec.enqueue("rights", {
            "realized_pnl": "1760", "fee": "30", "tax": str(int(cost - 30)),
            "float_pnl": "0", "equity": "100000", "oi_net": 0,
            "read_at": f"{DAY}T13:50:00+08:00",
        })
        rec.flush(timeout=2.0)
    finally:
        rec.stop()
    config = tmp_path / "portfolio.yaml"
    config.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": 10, "execution_mode": "auto",
            "log_dir": str(tmp_path / "live"),
            "state_dir": str(state),
        },
        "sleeves": [
            {"id": "v3", "strategy": "2.11BbandSmaShortV3", "mode": "real"},
            {"id": "short", "strategy": "BollingerBreakoutATRShortOnly",
             "mode": "real"},
        ],
    }), encoding="utf-8")
    return resolve_runtime_paths(str(config))


def _build_dec31(tmp_path: Path, monkeypatch, mutate=None):
    clock = {"t": datetime(2026, 12, 31, 0, 0)}
    _freeze_live_clock(monkeypatch, clock)
    sent = []
    coord = _coord(
        tmp_path, {"v3": _V3Short(), "short": _ShortOnly()},
        real=("v3", "short"), executor=_recorder(sent),
    )
    clock["t"] = datetime(2026, 12, 31, 0, 0)
    _open_v3(coord, sent)
    clock["t"] = datetime(2026, 12, 31, 1, 1)
    _handoff_bar(coord, sent)
    clock["t"] = datetime(2026, 12, 31, 4, 58)
    _flatten(coord, sent)
    coord.persist_state(now=datetime(2026, 12, 31, 4, 58, tzinfo=TZ))
    if mutate is not None:
        mutate(coord)
    runtime = _write_runtime(tmp_path)
    return coord, runtime


def _session_trade(coord, sid: str) -> dict:
    return load_session(coord.sleeves[sid]._session_path)["broker"]["trades"][-1]


def _save_trade(coord, sid: str, trade: dict) -> None:
    path = coord.sleeves[sid]._session_path
    data = load_session(path)
    data["broker"]["trades"][-1] = trade
    save_session(path, data)


def _assert_dec31_stamps(coord) -> tuple[dict, dict]:
    v3 = _session_trade(coord, "v3")
    short = _session_trade(coord, "short")
    # #564: V3's 01:01 bar close is stamped at the bar end.
    assert v3["exit_dt"] == "2026-12-31 01:02:00"
    assert short["entry_dt"] == "2026-12-31 01:02:00"
    assert short["exit_dt"] == "2026-12-31 04:58"
    assert short["real_exit_dt"] == "2026-12-31 04:58:00"
    v3_when = v3.get("real_exit_dt") or v3["exit_dt"]
    short_when = short.get("real_exit_dt") or short["exit_dt"]
    assert book.taifex_trading_date(
        datetime.strptime(v3_when[:16], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    ) == DAY
    assert book.taifex_trading_date(
        datetime.strptime(short_when[:16], "%Y-%m-%d %H:%M").replace(tzinfo=TZ)
    ) == DAY
    return v3, short


def _scorecard(runtime: dict, now: datetime) -> dict:
    doc, _fills = build_scorecard(
        trading_day=DAY, log_dir=runtime["log_dir"],
        state_dir=runtime["state_dir"], symbol=runtime["symbol"],
        point_value=runtime["point_value"], sleeves=runtime["sleeves"],
        config_path=runtime["config_path"], now=now, execution_mode="auto")
    return doc


def _state(runtime: dict) -> dict:
    return json.loads(
        Path(runtime["state_dir"], "portfolio_state.json").read_text(
            encoding="utf-8"))


def _strip_markers(coord) -> None:
    v3 = _session_trade(coord, "v3")
    v3["exit_handoff"] = ""
    v3["exit_handoff_price"] = 0
    _save_trade(coord, "v3", v3)
    short = _session_trade(coord, "short")
    short["entry_handoff"] = ""
    short["entry_handoff_price"] = 0
    _save_trade(coord, "short", short)


def _zero_handoff_prices(coord) -> None:
    v3 = _session_trade(coord, "v3")
    assert v3["exit_handoff"] == HANDOFF
    v3["exit_handoff_price"] = 0
    _save_trade(coord, "v3", v3)
    short = _session_trade(coord, "short")
    assert short["entry_handoff"] == HANDOFF
    short["entry_handoff_price"] = 0
    _save_trade(coord, "short", short)


def test_side_price_reports_handoff_source_only_when_marked_and_priced():
    marked_exit = {
        "exit_order_seq": "", "real_exit_price": 0,
        "exit_handoff": HANDOFF, "exit_handoff_price": ENTRY_PX,
    }
    assert book.side_price(marked_exit, "exit") == (ENTRY_PX, "handoff")

    unmarked_priced = {
        "exit_order_seq": "", "real_exit_price": 38868,
        "exit_handoff": "", "exit_handoff_price": 0,
    }
    # Classify still sees the recorded real price; source stays "real"
    # so reconcile does not treat a bare price > 0 as attributed.
    assert book.side_price(unmarked_priced, "exit") == (38868, "real")

    marked_zero = {
        "exit_order_seq": "", "real_exit_price": 0,
        "exit_handoff": HANDOFF, "exit_handoff_price": 0,
    }
    assert book.side_price(marked_zero, "exit") == (0, "real")

    sequenced = {
        "exit_order_seq": "2315627400002", "real_exit_price": EXIT_PX,
        "exit_handoff": HANDOFF, "exit_handoff_price": ENTRY_PX,
    }
    assert book.side_price(sequenced, "exit") == (EXIT_PX, "real")


@pytest.mark.parametrize("now", WALL_CLOCKS, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_dec31_marked_handoff_reconcile_has_no_unattributed_sides_and_zero_bridge(
        tmp_path, monkeypatch, now):
    _freeze_datetime_now(monkeypatch, now)
    coord, runtime = _build_dec31(tmp_path, monkeypatch)
    v3, short = _assert_dec31_stamps(coord)
    assert v3["exit_handoff"] == HANDOFF and v3["exit_order_seq"] == ""
    assert v3["exit_handoff_price"] == ENTRY_PX
    assert short["entry_handoff"] == HANDOFF and short["entry_order_seq"] == ""
    assert short["entry_handoff_price"] == ENTRY_PX
    assert short["exit_order_seq"]
    assert short["real_exit_price"] == EXIT_PX

    sides = _unattributed_sides(runtime["log_dir"], _state(runtime), DAY)
    assert sides == []

    recon = _scorecard(runtime, now)["reconciliation"]
    assert recon["status"] == "ok", recon
    assert recon["mismatches"] == []
    assert recon["bridge"]["trading_day"] == DAY
    assert recon["bridge"]["bridge_net"] == 0
    assert not any(m["layer"] == "attribution" for m in recon["mismatches"])


@pytest.mark.parametrize("now", WALL_CLOCKS, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_dec31_same_trades_without_markers_stay_unattributed(
        tmp_path, monkeypatch, now):
    _freeze_datetime_now(monkeypatch, now)
    coord, runtime = _build_dec31(tmp_path, monkeypatch, mutate=_strip_markers)
    _assert_dec31_stamps(coord)
    sides = _unattributed_sides(runtime["log_dir"], _state(runtime), DAY)
    assert sides == [
        {"sleeve": "v3", "action": "exit", "seq": "", "price": 0, "handoff": True},
        {"sleeve": "short", "action": "entry", "seq": "", "price": 0, "handoff": True},
    ]
    recon = _scorecard(runtime, now)["reconciliation"]
    assert recon["status"] == "mismatch", recon
    keys = {m["key"] for m in recon["mismatches"] if m["layer"] == "attribution"}
    assert "v3:exit" in keys
    assert "short:entry" in keys


@pytest.mark.parametrize("now", WALL_CLOCKS, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_unmarked_no_seq_side_with_real_price_stays_unattributed(
        tmp_path, monkeypatch, now):
    """Master reports an empty seq even when ``real_*_price`` is > 0."""
    _freeze_datetime_now(monkeypatch, now)
    fx = _one_round_trip()
    trade = dict(fx["trades"]["depv2"][0])
    trade["exit_order_seq"] = ""
    trade["real_exit_price"] = fx["exit"]
    assert trade["real_exit_price"] > 0
    assert not trade.get("exit_handoff")
    inst = _install(
        tmp_path, sleeves=fx["sleeves"], trades={"depv2": [trade]},
        orders=fx["orders"], fills=fx["fills"], rights=fx["rights"])
    rt = inst["runtime"]
    state = json.loads((inst["state"] / "portfolio_state.json").read_text())
    sides = _unattributed_sides(str(inst["live"]), state, RECON_DAY)
    assert sides == [{
        "sleeve": "depv2", "action": "exit", "seq": "",
        "price": fx["exit"], "handoff": True,
    }]
    doc, _ = build_scorecard(
        trading_day=RECON_DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=now.replace(year=2026, month=12, day=21) if now.day != 21 else now,
        execution_mode="auto")
    recon = doc["reconciliation"]
    assert recon["status"] == "mismatch", recon
    assert any(m["layer"] == "attribution" and m["key"] == "depv2:exit"
               for m in recon["mismatches"])


@pytest.mark.parametrize("now", WALL_CLOCKS, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_marked_handoff_with_zero_price_stays_unattributed(
        tmp_path, monkeypatch, now):
    _freeze_datetime_now(monkeypatch, now)
    coord, runtime = _build_dec31(
        tmp_path, monkeypatch, mutate=_zero_handoff_prices)
    _assert_dec31_stamps(coord)
    sides = _unattributed_sides(runtime["log_dir"], _state(runtime), DAY)
    assert sides == [
        {"sleeve": "v3", "action": "exit", "seq": "", "price": 0, "handoff": True},
        {"sleeve": "short", "action": "entry", "seq": "", "price": 0, "handoff": True},
    ]
    recon = _scorecard(runtime, now)["reconciliation"]
    assert recon["status"] == "mismatch", recon
    keys = {m["key"] for m in recon["mismatches"] if m["layer"] == "attribution"}
    assert "v3:exit" in keys
    assert "short:entry" in keys


# classify() dumps captured from origin/master (b0c1a07) with json.dumps(sort_keys=True).
_CLASSIFY_SAMPLES = {
    "clean": classify_trade(
        side="SHORT", entry=45000, exit_=44900, real_entry=44980, real_exit=44921,
        real_entry_dt="2026-10-20 09:00:02", real_exit_dt="2026-10-20 13:43:03"),
    "long": classify_trade(
        side="LONG", entry=45000, exit_=45100, real_entry=45010, real_exit=45090),
    "pre92_legacy": classify_trade(
        exit_dt="2026-06-27 04:58:00", real_exit_dt="2026-06-27 04:58:38",
        entry_dt="2026-06-26 15:01:00", real_entry_dt="2026-06-26 15:01:02",
        entry=45100, exit_=45012, real_entry=45104, real_exit=45811, source=""),
    "pre92_confirmed": classify_trade(
        exit_dt="2026-06-27 04:58:00", real_exit_dt="2026-06-27 04:58:38",
        entry_dt="2026-06-26 15:01:00", real_entry_dt="2026-06-26 15:01:02",
        entry=45100, exit_=45012, real_entry=45104, real_exit=45811, source="real"),
    "pre92_entry_post_exit": classify_trade(
        entry_dt="2026-07-25 21:00:00", real_entry_dt="2026-07-25 21:00:02",
        exit_dt="2026-07-27 09:00:00", real_exit_dt="2026-07-27 09:00:03",
        entry=45000, exit_=44900, real_entry=45300, real_exit=44910),
    "implausible_confirmed": classify_trade(
        side="LONG", entry=46572, exit_=46600, real_entry=46570, real_exit=200,
        source="real"),
    "absurd": classify_trade(
        side="LONG", entry=46572, exit_=46600, real_entry=46570, real_exit=200),
    "slippage": classify_trade(
        side="SHORT", entry=45000, exit_=44900, real_entry=45000, real_exit=45200),
    "one_fill": classify_trade(
        side="SHORT", entry=45000, exit_=44900, real_entry=44990, real_exit=0),
    "paper_with_exit": classify_trade(
        source="paper", side="SHORT", entry=45000, exit_=44900, real_exit=44950),
    "paper": classify_trade(source="paper"),
    "unknown_side": classify_trade(side="", real_entry=45000, real_exit=44950),
    "missing_exit": classify_trade(real_entry=45000),
    "pre_source": classify_trade(source="", real_entry=45001, real_exit=44899),
    "pre_source_empty": classify_trade(source=""),
    "missing_both": classify_trade(source="real"),
    "fallback_time": classify_trade(
        real_entry=45001, real_exit=44899, real_entry_dt="", real_exit_dt="",
        exit_dt="2026-07-10 04:58:00", entry_dt="2026-07-09 15:00:00", source=""),
    "book_short": classify_trade(
        side="SHORT", entry=45000, exit_=44900, real_entry=44980,
        real_exit=44921, real_entry_dt="2026-10-20 09:00:02",
        real_exit_dt="2026-10-20 13:43:03"),
    "book_paper": classify_trade(source="paper"),
    "book_real_empty": classify_trade(source="real"),
    "book_legacy_price": classify_trade(
        real_entry=45000, real_exit=45811, source=""),
    "unmarked_empty_seq": {
        "side": "SHORT", "qty": 1, "entry_price": 38655, "exit_price": 38479,
        "pnl": 1760, "entry_dt": "2026-12-31 00:01:00",
        "exit_dt": "2026-12-31 04:58:00",
        "real_entry_price": 38655, "real_exit_price": 38479,
        "real_entry_dt": "2026-12-31 00:01:02",
        "real_exit_dt": "2026-12-31 04:58:02",
        "source": "real", "entry_order_seq": "", "exit_order_seq": "",
        "seq_tracked": True, "real_lots": 1,
    },
    "marked_v3": {
        "side": "SHORT", "qty": 1, "entry_price": 38655, "exit_price": 38465,
        "pnl": 1900, "entry_dt": "2026-12-31 00:01:00",
        "exit_dt": "2026-12-31 01:02:00",
        "real_entry_price": 38655, "real_exit_price": 0,
        "real_entry_dt": "2026-12-31 00:01:02", "real_exit_dt": "",
        "source": "real", "entry_order_seq": "2315627400001",
        "exit_order_seq": "", "seq_tracked": True, "real_lots": 1,
        "exit_handoff": "handoff", "exit_handoff_price": 38655,
    },
    "marked_short": {
        "side": "SHORT", "qty": 1, "entry_price": 38465, "exit_price": 38479,
        "pnl": -140, "entry_dt": "2026-12-31 01:02:00",
        "exit_dt": "2026-12-31 04:58",
        "real_entry_price": 0, "real_exit_price": 38479,
        "real_entry_dt": "", "real_exit_dt": "2026-12-31 04:58:02",
        "source": "real", "entry_order_seq": "",
        "exit_order_seq": "2315627400002",
        "seq_tracked": True, "real_lots": 1,
        "entry_handoff": "handoff", "entry_handoff_price": 38655,
    },
    "marked_zero": {
        "side": "SHORT", "qty": 1, "entry_price": 38655, "exit_price": 38465,
        "pnl": 1900, "entry_dt": "2026-12-31 00:01:00",
        "exit_dt": "2026-12-31 01:02:00",
        "real_entry_price": 38655, "real_exit_price": 0,
        "real_entry_dt": "2026-12-31 00:01:02", "real_exit_dt": "",
        "source": "real", "entry_order_seq": "2315627400001",
        "exit_order_seq": "", "seq_tracked": True, "real_lots": 1,
        "exit_handoff": "handoff", "exit_handoff_price": 0,
    },
}

_CLASSIFY_MASTER = {
    "absurd": '{"real_net": null, "real_pnl": null, "reason": "exit: implausible fill price 200 (sim 46600)", "slippage": null, "status": "unreliable"}',
    "book_legacy_price": '{"real_net": null, "real_pnl": null, "reason": "exit: implausible fill price 45811 (sim 44900)", "slippage": null, "status": "unreliable"}',
    "book_paper": '{"real_net": null, "real_pnl": null, "reason": "", "slippage": null, "status": ""}',
    "book_real_empty": '{"real_net": null, "real_pnl": null, "reason": "no recorded fill price", "slippage": null, "status": "missing"}',
    "book_short": '{"real_net": 542, "real_pnl": 590, "reason": "", "slippage": -410, "status": "real"}',
    "clean": '{"real_net": 542, "real_pnl": 590, "reason": "", "slippage": -410, "status": "real"}',
    "fallback_time": '{"real_net": null, "real_pnl": null, "reason": "entry: recorded before #92 (2026-07-26); exit: recorded before #92 (2026-07-26)", "slippage": null, "status": "unreliable"}',
    "implausible_confirmed": '{"real_net": null, "real_pnl": null, "reason": "exit: implausible fill price 200 (sim 46600)", "slippage": null, "status": "unreliable"}',
    "long": '{"real_net": 752, "real_pnl": 800, "reason": "", "slippage": -200, "status": "real"}',
    "marked_short": '{"real_net": 1737, "real_pnl": 1760, "reason": "", "slippage": 1900, "status": "real"}',
    "marked_v3": '{"real_net": -23, "real_pnl": 0, "reason": "", "slippage": -1900, "status": "real"}',
    "marked_zero": '{"real_net": 1877, "real_pnl": 1900, "reason": "exit fill not recorded (the position may still be open); sim price used", "slippage": 0, "status": "estimated"}',
    "missing_both": '{"real_net": null, "real_pnl": null, "reason": "no recorded fill price", "slippage": null, "status": "missing"}',
    "missing_exit": '{"real_net": 952, "real_pnl": 1000, "reason": "exit fill not recorded (the position may still be open); sim price used", "slippage": 0, "status": "estimated"}',
    "one_fill": '{"real_net": 852, "real_pnl": 900, "reason": "exit fill not recorded (the position may still be open); sim price used", "slippage": -100, "status": "estimated"}',
    "paper": '{"real_net": null, "real_pnl": null, "reason": "", "slippage": null, "status": ""}',
    "paper_with_exit": '{"real_net": 452, "real_pnl": 500, "reason": "entry fill not recorded; sim price used", "slippage": -500, "status": "estimated"}',
    "pre92_confirmed": '{"real_net": 832, "real_pnl": 880, "reason": "entry and exit price recorded before #92 (2026-07-26); sim price used", "slippage": 0, "status": "estimated"}',
    "pre92_entry_post_exit": '{"real_net": 852, "real_pnl": 900, "reason": "entry price recorded before #92 (2026-07-26); sim price used", "slippage": -100, "status": "estimated"}',
    "pre92_legacy": '{"real_net": null, "real_pnl": null, "reason": "entry: recorded before #92 (2026-07-26); exit: recorded before #92 (2026-07-26)", "slippage": null, "status": "unreliable"}',
    "pre_source": '{"real_net": 972, "real_pnl": 1020, "reason": "", "slippage": 20, "status": "real"}',
    "pre_source_empty": '{"real_net": null, "real_pnl": null, "reason": "", "slippage": null, "status": ""}',
    "slippage": '{"real_net": -2048, "real_pnl": -2000, "reason": "", "slippage": -3000, "status": "real"}',
    "unknown_side": '{"real_net": null, "real_pnl": null, "reason": "unknown side (none)", "slippage": null, "status": "unreliable"}',
    "unmarked_empty_seq": '{"real_net": 1714, "real_pnl": 1760, "reason": "", "slippage": 0, "status": "real"}',
}


def test_classify_output_byte_equal_to_master_on_existing_fixtures():
    assert set(_CLASSIFY_SAMPLES) == set(_CLASSIFY_MASTER)
    for name, row in _CLASSIFY_SAMPLES.items():
        got = json.dumps(classify(row, CLASSIFY_PV), sort_keys=True)
        assert got == _CLASSIFY_MASTER[name], name


def _recon_round_trip(tmp_path):
    fx = _one_round_trip()
    inst = _install(tmp_path, sleeves=fx["sleeves"], trades=fx["trades"],
                    orders=fx["orders"], fills=fx["fills"], rights=fx["rights"])
    rt = inst["runtime"]
    doc, _ = build_scorecard(
        trading_day=RECON_DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{RECON_DAY} 14:00"), execution_mode="auto")
    return doc["reconciliation"]


def _recon_netted(tmp_path):
    s_in, l_in, l_out, s_out = (
        "5370000000101", "5370000000102", "5370000000103", "5370000000104")
    short = _trade(
        side="SHORT", entry_dt=f"{RECON_DAY} 09:20", exit_dt=f"{RECON_DAY} 11:40",
        sim_in=38600, sim_out=38520, real_in=38600, real_out=38520,
        seq_in=s_in, seq_out=s_out)
    long = _trade(
        side="LONG", entry_dt=f"{RECON_DAY} 10:05", exit_dt=f"{RECON_DAY} 11:10",
        sim_in=38550, sim_out=38580, real_in=38550, real_out=38580,
        seq_in=l_in, seq_out=l_out)
    orders = [
        _order(s_in, 0, -1, 38600, f"{RECON_DAY} 09:20:02"),
        _order(l_in, -1, 0, 38550, f"{RECON_DAY} 10:05:02"),
        _order(l_out, 0, -1, 38580, f"{RECON_DAY} 11:10:02"),
        _order(s_out, -1, 0, 38520, f"{RECON_DAY} 11:40:02"),
    ]
    fills = [
        _deal_row(s_in, 38600, f"{RECON_DAY} 09:20:02", deal="n1"),
        _deal_row(l_in, 38550, f"{RECON_DAY} 10:05:02", deal="n2"),
        _deal_row(l_out, 38580, f"{RECON_DAY} 11:10:02", deal="n3"),
        _deal_row(s_out, 38520, f"{RECON_DAY} 11:40:02", deal="n4"),
    ]
    gross = (38600 - 38550) * PV + (38580 - 38520) * PV
    cost = trade_cost(PV, 38600, 38550, 1) + trade_cost(PV, 38580, 38520, 1)
    rights = _rights_payload(gross, 60, int(cost - 60),
                             read_at=f"{RECON_DAY}T13:50:00+08:00")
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
        trading_day=RECON_DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{RECON_DAY} 14:00"), execution_mode="auto")
    return doc["reconciliation"]


def _recon_unmarked_handoff(tmp_path):
    seq_in, seq_out = "5370000000301", "5370000000302"
    first = _trade(
        side="SHORT", entry_dt=f"{RECON_DAY} 00:01", exit_dt=f"{RECON_DAY} 01:01",
        sim_in=38655, sim_out=38465, real_in=38655, real_out=0,
        seq_in=seq_in, seq_out="")
    second = _trade(
        side="SHORT", entry_dt=f"{RECON_DAY} 01:01", exit_dt=f"{RECON_DAY} 04:58",
        sim_in=38463, sim_out=38479, real_in=0, real_out=38479,
        seq_in="", seq_out=seq_out)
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
                             read_at=f"{RECON_DAY}T13:50:00+08:00")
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
        trading_day=RECON_DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{RECON_DAY} 14:00"), execution_mode="auto")
    return doc["reconciliation"]


def _recon_reversal(tmp_path):
    s_in, l_in, l_out, s_out = (
        "5370000000201", "5370000000202", "5370000000203", "5370000000204")
    short = _trade(
        side="SHORT", entry_dt=f"{RECON_DAY} 09:20", exit_dt=f"{RECON_DAY} 11:40",
        sim_in=38600, sim_out=38520, real_in=38600, real_out=0,
        seq_in=s_in, seq_out="")
    long = _trade(
        side="LONG", entry_dt=f"{RECON_DAY} 10:05", exit_dt=f"{RECON_DAY} 11:10",
        sim_in=38550, sim_out=38580, real_in=38550, real_out=38580,
        seq_in=l_in, seq_out=l_out)
    orders = [
        _order(s_in, 0, -1, 38600, f"{RECON_DAY} 09:20:02"),
        _order(l_in, -1, 0, 38550, f"{RECON_DAY} 10:05:02"),
        _order(l_out, 0, -1, 38580, f"{RECON_DAY} 11:10:02"),
        _order(s_out, -1, 0, 38520, f"{RECON_DAY} 11:40:02"),
    ]
    fills = [
        _deal_row(s_in, 38600, f"{RECON_DAY} 09:20:02", deal="u1"),
        _deal_row(l_in, 38550, f"{RECON_DAY} 10:05:02", deal="u2"),
        _deal_row(l_out, 38580, f"{RECON_DAY} 11:10:02", deal="u3"),
        _deal_row(s_out, 38520, f"{RECON_DAY} 11:40:02", deal="u4"),
    ]
    gross = (38600 - 38550) * PV + (38580 - 38520) * PV
    cost = trade_cost(PV, 38600, 38550, 1) + trade_cost(PV, 38580, 38520, 1)
    rights = _rights_payload(gross, 60, int(cost - 60),
                             read_at=f"{RECON_DAY}T13:50:00+08:00")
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
        trading_day=RECON_DAY, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=_tpe(f"{RECON_DAY} 14:00"), execution_mode="auto")
    return doc["reconciliation"]


_RECON_MASTER = {
    "round_trip": '{"band_twd": 20, "bridge": {"account_gross": 2230, "account_net": 2184, "bridge_net": 0, "strategy_gross": 2230, "strategy_net": 2184, "trading_day": "2026-12-21"}, "checked": {"bookings": 2, "bridge": {"account_gross": 2230, "account_net": 2184, "bridge_net": 0, "strategy_gross": 2230, "strategy_net": 2184, "trading_day": "2026-12-21"}, "fees_tax": {"delta": 0, "rights": 46, "scorecard": 46}, "fills": 2, "net_pnl": {"delta": 0, "rights": 2184, "scorecard": 2184}, "position": {"broker": 0, "coordinator": 0}}, "fills": [{"broker_new_close": "new", "deal_no": "d1", "deal_ts": "20261221 09:16:02", "effect": "open", "legs": [{"action": "entry", "lots": 1, "side": "LONG", "sleeve": "depv2"}], "netted": false, "price": 38645, "product": "TM2701", "qty": 1, "sNewClose": 0, "seq": "5370000000001"}, {"broker_new_close": "close", "deal_no": "d2", "deal_ts": "20261221 12:01:03", "effect": "close", "legs": [{"action": "exit", "lots": 1, "side": "LONG", "sleeve": "depv2"}], "netted": false, "price": 38868, "product": "TM2701", "qty": 1, "sNewClose": 1, "seq": "5370000000002"}], "mismatches": [], "status": "ok", "unavailable_reasons": []}',
    "netted": '{"band_twd": 20, "bridge": {"account_gross": 1100, "account_net": 1008, "bridge_net": 0, "strategy_gross": 1100, "strategy_net": 1008, "trading_day": "2026-12-21"}, "checked": {"bookings": 4, "bridge": {"account_gross": 1100, "account_net": 1008, "bridge_net": 0, "strategy_gross": 1100, "strategy_net": 1008, "trading_day": "2026-12-21"}, "fees_tax": {"delta": 0, "rights": 92, "scorecard": 92}, "fills": 4, "net_pnl": {"delta": 0, "rights": 1008, "scorecard": 1008}, "position": {"broker": 0, "coordinator": 0}}, "fills": [{"broker_new_close": "new", "deal_no": "n1", "deal_ts": "20261221 09:20:02", "effect": "open", "legs": [{"action": "entry", "lots": 1, "side": "SHORT", "sleeve": "short_s"}], "netted": false, "price": 38600, "product": "TM2701", "qty": 1, "sNewClose": 0, "seq": "5370000000101"}, {"broker_new_close": "close", "deal_no": "n2", "deal_ts": "20261221 10:05:02", "effect": "close", "legs": [{"action": "entry", "lots": 1, "side": "LONG", "sleeve": "long_s"}], "netted": true, "price": 38550, "product": "TM2701", "qty": 1, "sNewClose": 1, "seq": "5370000000102"}, {"broker_new_close": "new", "deal_no": "n3", "deal_ts": "20261221 11:10:02", "effect": "open", "legs": [{"action": "exit", "lots": 1, "side": "LONG", "sleeve": "long_s"}], "netted": true, "price": 38580, "product": "TM2701", "qty": 1, "sNewClose": 0, "seq": "5370000000103"}, {"broker_new_close": "close", "deal_no": "n4", "deal_ts": "20261221 11:40:02", "effect": "close", "legs": [{"action": "exit", "lots": 1, "side": "SHORT", "sleeve": "short_s"}], "netted": false, "price": 38520, "product": "TM2701", "qty": 1, "sNewClose": 1, "seq": "5370000000104"}], "mismatches": [], "status": "ok", "unavailable_reasons": []}',
    "unmarked_handoff": '{"band_twd": 20, "bridge": {"account_gross": 1760, "account_net": 1714, "bridge_net": 1714, "strategy_gross": 0, "strategy_net": 0, "trading_day": "2026-12-21"}, "checked": {"bookings": 2, "bridge": {"account_gross": 1760, "account_net": 1714, "bridge_net": 1714, "strategy_gross": 0, "strategy_net": 0, "trading_day": "2026-12-21"}, "fees_tax": {"delta": 0, "rights": 46, "scorecard": 46}, "fills": 2, "net_pnl": {"delta": 0, "rights": 1714, "scorecard": 1714}, "position": {"broker": 0, "coordinator": 0}}, "fills": [{"broker_new_close": "new", "deal_no": "h1", "deal_ts": "20261221 00:01:03", "effect": "open", "legs": [{"action": "entry", "lots": 1, "side": "SHORT", "sleeve": "v3"}], "netted": false, "price": 38655, "product": "TM2701", "qty": 1, "sNewClose": 0, "seq": "5370000000301"}, {"broker_new_close": "close", "deal_no": "h2", "deal_ts": "20261221 04:58:00", "effect": "close", "legs": [{"action": "exit", "lots": 1, "side": "SHORT", "sleeve": "short_only"}], "netted": false, "price": 38479, "product": "TM2701", "qty": 1, "sNewClose": 1, "seq": "5370000000302"}], "mismatches": [{"actual": "unattributed", "delta": null, "expected": "attributed", "key": "v3:exit", "layer": "attribution"}, {"actual": "unattributed", "delta": null, "expected": "attributed", "key": "short_only:entry", "layer": "attribution"}, {"actual": "unattributed", "delta": null, "expected": "attributed", "key": "ShortOnly:2026-12-21 04:58:03", "layer": "attribution"}, {"actual": "unattributed", "delta": null, "expected": "attributed", "key": "V3:2026-12-21 01:01:00", "layer": "attribution"}], "status": "mismatch", "unavailable_reasons": []}',
    "reversal": '{"band_twd": 20, "bridge": {"account_gross": 1100, "account_net": 1008, "bridge_net": 754, "strategy_gross": 300, "strategy_net": 254, "trading_day": "2026-12-21"}, "checked": {"bookings": 4, "bridge": {"account_gross": 1100, "account_net": 1008, "bridge_net": 754, "strategy_gross": 300, "strategy_net": 254, "trading_day": "2026-12-21"}, "fees_tax": {"delta": 0, "rights": 92, "scorecard": 92}, "fills": 4, "net_pnl": {"delta": 0, "rights": 1008, "scorecard": 1008}, "position": {"broker": 0, "coordinator": 0}}, "fills": [{"broker_new_close": "new", "deal_no": "u1", "deal_ts": "20261221 09:20:02", "effect": "open", "legs": [{"action": "entry", "lots": 1, "side": "SHORT", "sleeve": "short_s"}], "netted": false, "price": 38600, "product": "TM2701", "qty": 1, "sNewClose": 0, "seq": "5370000000201"}, {"broker_new_close": "close", "deal_no": "u2", "deal_ts": "20261221 10:05:02", "effect": "close", "legs": [{"action": "entry", "lots": 1, "side": "LONG", "sleeve": "long_s"}], "netted": true, "price": 38550, "product": "TM2701", "qty": 1, "sNewClose": 1, "seq": "5370000000202"}, {"broker_new_close": "new", "deal_no": "u3", "deal_ts": "20261221 11:10:02", "effect": "open", "legs": [{"action": "exit", "lots": 1, "side": "LONG", "sleeve": "long_s"}], "netted": true, "price": 38580, "product": "TM2701", "qty": 1, "sNewClose": 0, "seq": "5370000000203"}, {"broker_new_close": "close", "deal_no": "u4", "deal_ts": "20261221 11:40:02", "effect": "close", "legs": [], "netted": false, "price": 38520, "product": "TM2701", "qty": 1, "sNewClose": 1, "seq": "5370000000204"}], "mismatches": [{"actual": 0, "delta": -1, "expected": 1, "key": "5370000000204", "layer": "lots"}, {"actual": "none", "delta": null, "expected": "sleeve", "key": "5370000000204", "layer": "attribution"}, {"actual": "unattributed", "delta": null, "expected": "attributed", "key": "short_s:exit", "layer": "attribution"}, {"actual": "unattributed", "delta": null, "expected": "attributed", "key": "ShortS:2026-12-21 11:40:03", "layer": "attribution"}], "status": "mismatch", "unavailable_reasons": []}',
}


def test_existing_reconcile_outputs_byte_equal_to_master(tmp_path):
    builders = {
        "round_trip": _recon_round_trip,
        "netted": _recon_netted,
        "unmarked_handoff": _recon_unmarked_handoff,
        "reversal": _recon_reversal,
    }
    for name, builder in builders.items():
        got = json.dumps(builder(tmp_path / name), sort_keys=True)
        assert got == _RECON_MASTER[name], name
