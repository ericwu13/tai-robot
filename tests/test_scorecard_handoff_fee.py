"""Scorecard fee on a same-side handoff matches the sleeve ledger (#555).

The Dec 31 fixture is built through the real PortfolioCoordinator and
session.json, then the scorecard is written by ``generate_day``. A
handoff side (marker ``handoff``, empty order seq) carries no fee, so
each sleeve's scorecard net equals its ``sleeve_trips`` net.

``LiveRunner`` stamps ``exit_dt`` from the wall clock (PR #564). The
fixture freezes ``live_runner.datetime`` to each bar so the handoff
exit stays on 2026-12-31. Scorecard and ledger ``now`` are then frozen
at 14:59 and 15:13 TPE on that day and on another date.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from scripts.dashboard import real_book
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.session_store import load_session
from src.scorecard.book import trade_cost
from src.scorecard.events import start_recorder
from src.scorecard.generate import generate_day, resolve_runtime_paths, scorecard_paths
from tests.test_issue_555_same_side_handoff import (
    ENTRY_PX,
    EXIT_PX,
    HANDOFF,
    _ShortOnly,
    _V3Short,
    _clear_caches,
    _coord,
    _flatten,
    _handoff_bar,
    _open_v3,
    _recorder,
)

TZ = timezone(timedelta(hours=8))
DAY = "2026-12-31"
PV = 10
WALL_CLOCKS = (
    datetime(2026, 12, 31, 14, 59, tzinfo=TZ),
    datetime(2026, 12, 31, 15, 13, tzinfo=TZ),
    datetime(2026, 12, 22, 14, 59, tzinfo=TZ),
    datetime(2026, 12, 22, 15, 13, tzinfo=TZ),
)


def _freeze_live_clock(monkeypatch, clock: dict) -> None:
    """Pin LiveRunner trade stamps to the fixture bar, not the wall clock."""
    real = datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            stamp = clock["t"]
            if tz is None:
                return stamp.replace(tzinfo=None)
            if stamp.tzinfo is None:
                return stamp.replace(tzinfo=tz)
            return stamp.astimezone(tz)

    monkeypatch.setattr("src.live.live_runner.datetime", _Frozen)


def _write_runtime(tmp_path: Path, sleeves: list[dict]) -> dict:
    state = tmp_path / "portfolio"
    rec = start_recorder(str(state))
    assert rec is not None
    try:
        rec.enqueue("rights", {
            "realized_pnl": "1714", "fee": "30", "tax": "16",
            "float_pnl": "0", "equity": "100000", "oi_net": 0,
            "read_at": f"{DAY}T13:50:00+08:00",
        })
        rec.flush(timeout=2.0)
    finally:
        rec.stop()
    config = tmp_path / "portfolio.yaml"
    config.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": PV, "execution_mode": "auto",
            "log_dir": str(tmp_path / "live"),
            "state_dir": str(state),
        },
        "sleeves": sleeves,
    }), encoding="utf-8")
    return resolve_runtime_paths(str(config))


def _scorecard(runtime: dict, now: datetime) -> dict:
    doc = generate_day(runtime, DAY, now=now, overwrite=True)
    assert doc is not None
    json_path, _fills = scorecard_paths(runtime["log_dir"], DAY)
    written = json.loads(Path(json_path).read_text(encoding="utf-8"))
    assert written["sleeves"] == doc["sleeves"]
    return written


def _ledger(tmp_path: Path, now: datetime) -> dict:
    _clear_caches()
    return real_book.real_book(now, str(tmp_path / "live"))


def _sleeve_nets(doc: dict) -> dict[str, int]:
    out = {}
    for row in doc["sleeves"]:
        real = row["real"]
        assert real["net"] is not None
        out[row["sleeve_id"]] = int(real["net"])
    return out


def _ledger_nets(book: dict) -> dict[str, int]:
    by_strategy = {}
    for row in book["sleeve_trips"]:
        assert row["missing"] is False and row["unattributed"] is False
        by_strategy[row["strategy"]] = int(row["net_pnl"])
    return by_strategy


def _build_handoff(tmp_path: Path, monkeypatch):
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

    v3 = load_session(coord.sleeves["v3"]._session_path)["broker"]["trades"][-1]
    short = load_session(coord.sleeves["short"]._session_path)["broker"]["trades"][-1]
    assert v3["exit_handoff"] == HANDOFF and v3["exit_order_seq"] == ""
    assert v3["exit_handoff_price"] == ENTRY_PX
    assert short["entry_handoff"] == HANDOFF and short["entry_order_seq"] == ""
    assert short["entry_handoff_price"] == ENTRY_PX
    assert short["real_exit_price"] == EXIT_PX
    runtime = _write_runtime(tmp_path, [
        {"id": "v3", "strategy": "2.11BbandSmaShortV3", "mode": "real"},
        {"id": "short", "strategy": "BollingerBreakoutATRShortOnly", "mode": "real"},
    ])
    return runtime


class _RoundTripShort(BacktestStrategy):
    display_name = "RoundTripShort"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.entered = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.entered:
            broker.entry("RT", OrderSide.SHORT, qty=1)
            self.entered = True
        elif broker.position_size > 0 and bar.dt >= datetime(2026, 12, 31, 4, 58):
            broker.close("RT", tag="X")


def _build_plain(tmp_path: Path, monkeypatch):
    clock = {"t": datetime(2026, 12, 31, 0, 0)}
    _freeze_live_clock(monkeypatch, clock)
    sent = []
    coord = _coord(
        tmp_path, {"plain": _RoundTripShort()},
        real=("plain",), executor=_recorder(sent),
    )
    clock["t"] = datetime(2026, 12, 31, 0, 0)
    _open_v3(coord, sent)
    clock["t"] = datetime(2026, 12, 31, 4, 58)
    _flatten(coord, sent)
    coord.persist_state(now=datetime(2026, 12, 31, 4, 58, tzinfo=TZ))
    trade = load_session(coord.sleeves["plain"]._session_path)["broker"]["trades"][-1]
    assert not trade.get("entry_handoff") and not trade.get("exit_handoff")
    runtime = _write_runtime(tmp_path, [
        {"id": "plain", "strategy": "RoundTripShort", "mode": "real"},
    ])
    return runtime, trade


@pytest.mark.parametrize("now", WALL_CLOCKS, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_handoff_scorecard_net_matches_ledger_with_no_fee_on_handoff_sides(
        tmp_path, monkeypatch, now):
    runtime = _build_handoff(tmp_path, monkeypatch)
    doc = _scorecard(runtime, now)
    book = _ledger(tmp_path, now)

    score_nets = _sleeve_nets(doc)
    ledger = _ledger_nets(book)
    assert score_nets["v3"] == ledger["2.11BbandSmaShortV3"]
    assert score_nets["short"] == ledger["BollingerBreakoutATRShortOnly"]
    assert sum(score_nets.values()) == sum(ledger.values())

    v3 = next(row for row in doc["sleeves"] if row["sleeve_id"] == "v3")
    short = next(row for row in doc["sleeves"] if row["sleeve_id"] == "short")
    v3_trip = next(r for r in book["sleeve_trips"]
                   if r["strategy"] == "2.11BbandSmaShortV3")
    short_trip = next(r for r in book["sleeve_trips"]
                      if r["strategy"] == "BollingerBreakoutATRShortOnly")

    # One broker fill each: V3 entry @38655, ShortOnly exit @38479.
    v3_fee = trade_cost(PV, ENTRY_PX, ENTRY_PX, 1, charge_entry=True, charge_exit=False)
    short_fee = trade_cost(PV, ENTRY_PX, EXIT_PX, 1, charge_entry=False, charge_exit=True)
    both_sides = trade_cost(PV, ENTRY_PX, EXIT_PX, 1)
    assert v3_fee != both_sides and short_fee != both_sides
    assert v3["real"]["cost"] == v3_fee
    assert short["real"]["cost"] == short_fee
    assert v3["real"]["cost"] == v3_trip["gross_pnl"] - v3_trip["net_pnl"]
    assert short["real"]["cost"] == short_trip["gross_pnl"] - short_trip["net_pnl"]
    assert v3["real"]["net"] == v3["real"]["gross"] - v3["real"]["cost"]
    assert short["real"]["net"] == short["real"]["gross"] - short["real"]["cost"]
    assert v3["real"]["gross"] == 0
    assert short["real"]["gross"] == (ENTRY_PX - EXIT_PX) * PV


@pytest.mark.parametrize("now", WALL_CLOCKS, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_non_handoff_scorecard_matches_master_both_sides(tmp_path, monkeypatch, now):
    runtime, trade = _build_plain(tmp_path, monkeypatch)
    doc = _scorecard(runtime, now)
    book = _ledger(tmp_path, now)
    row = doc["sleeves"][0]
    trip = book["sleeve_trips"][0]
    master_cost = trade_cost(PV, trade["real_entry_price"], trade["real_exit_price"], 1)
    assert row["real"]["cost"] == master_cost
    assert row["real"]["net"] == trip["net_pnl"]
    assert row["real"]["gross"] == trip["gross_pnl"]
    assert row["sim"]["cost"] == trade_cost(
        PV, trade["entry_price"], trade["exit_price"], 1)
    assert row["real"]["net"] == row["real"]["gross"] - row["real"]["cost"]
