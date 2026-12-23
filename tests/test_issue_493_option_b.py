"""Issue #493 Option B: fleet real P&L from real_trips, broker-filled lot allocation.

Each test is written to fail on master ``b17af86`` (v2.19.46) and pass
with the Option B fix. Shared 12/22 11:45 replay: two short sleeves,
``max_net_lots=1``, one broker lot filled.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime
from pathlib import Path

import pytest

from scripts.dashboard import pnl_history, real_book, real_trips, server, snapshot
from scripts.monitor.common import TZ_TPE
from src.backtest.broker import BrokerContext, OrderSide, SimulatedBroker
from src.backtest.strategy import BacktestStrategy
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig
from tests.test_portfolio_sleeve_records import (
    _at,
    _bar,
    _coord,
    _recorder,
    _session,
    _ShortOnce,
    _ShortOnceB,
    _trades,
)

PV = 10
DAY = datetime(2026, 12, 22)
FILL_PX = 39310
EXIT_PX = 38898


def _day_at(hour: int, minute: int, second: int = 0) -> datetime:
    return DAY.replace(hour=hour, minute=minute, second=second)


def _risk(*, max_net: int = 2, max_lots_gross: int = 6) -> PortfolioRiskConfig:
    return PortfolioRiskConfig(
        symbol="TMF00", point_value=PV, max_net_lots=max_net,
        max_gross_lots=max_lots_gross, max_same_strategy_lots=4,
        enable_regime_overlay=False,
    )


class _ShortZeta(_ShortOnce):
    display_name = "ShortZeta"


class _ShortAlpha(_ShortOnce):
    display_name = "ShortAlpha"


class _ShortTwoLots(BacktestStrategy):
    display_name = "ShortTwoLots"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.done = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.done:
            broker.entry("ShortEntry", OrderSide.SHORT, qty=2)
            self.done = True


class _LongOnce(_ShortOnce):
    display_name = "LongOnce"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.done:
            broker.entry("LongEntry", OrderSide.LONG, qty=1)
            self.done = True


class _ShortTwoHold(_ShortTwoLots):
    display_name = "ShortTwoHold"


class _ExitShortNextBar(_ShortOnce):
    """Short on the first bar, flatten on the next."""

    display_name = "ExitShortNextBar"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.done:
            broker.entry("ShortEntry", OrderSide.SHORT, qty=1)
            self.done = True
            return
        if broker.position_size > 0:
            broker.close("ShortEntry", "flat")


class _LongOnSecondBar(BacktestStrategy):
    display_name = "LongOnSecondBar"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.bars = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        self.bars += 1
        if self.bars >= 2 and broker.position_size == 0:
            broker.entry("LongEntry", OrderSide.LONG, qty=1)


class _HoldShortTwo(_ShortTwoLots):
    display_name = "HoldShortTwo"


class _FlipToLong(_ShortOnce):
    """Short on the first bar, then reverse to long on the next."""

    display_name = "FlipToLong"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.done:
            broker.entry("ShortEntry", OrderSide.SHORT, qty=1)
            self.done = True
            return
        if broker.position_size > 0 and not getattr(self, "flipped", False):
            broker.close("ShortEntry", "reverse")
            broker.entry("LongEntry", OrderSide.LONG, qty=1)
            self.flipped = True


def _lots(runner) -> int | None:
    broker = runner.broker
    if int(broker.position_size or 0) > 0:
        lots = getattr(broker, "real_lots", None)
        return None if lots is None else int(lots)
    trades = broker.trades
    if not trades:
        saved = _session(runner).get("broker") or {}
        if saved.get("position_size"):
            return saved.get("real_lots")
        rows = saved.get("trades") or []
        return None if not rows else rows[-1].get("real_lots")
    return getattr(trades[-1], "real_lots", None)


def _open_or_trade(runner) -> dict:
    saved = _session(runner).get("broker") or {}
    if int(saved.get("position_size") or 0) > 0:
        return saved
    trades = saved.get("trades") or []
    return trades[-1] if trades else saved


def _shared_shorts(tmp_path, *, first="zeta", second="alpha", max_net=1):
    sent: list[NetOrderIntent] = []
    strategies = {first: _ShortZeta(), second: _ShortAlpha()}
    coord = _coord(
        tmp_path, strategies, real=(first, second), executor=_recorder(sent),
        risk=_risk(max_net=max_net),
    )
    coord.start_all()
    coord.on_1m_bar(_bar(_day_at(11, 45), 39392), now=_day_at(11, 45))
    return coord, sent


# ── 1. 12/22 11:45 replay ──────────────────────────────────────────────

def test_1222_capped_shared_entry_allocates_yaml_order(tmp_path):
    """12/22 11:45: two shorts, max_net_lots=1, filled 1 → [1, 0] in yaml order."""
    coord, sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=1)
    assert (sent[-1].buy_sell, sent[-1].qty) == ("SELL", 1)
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, FILL_PX, qty=1, now=_day_at(11, 46),
                               fill_dt="20261222 11:46:02")

    first, second = coord.sleeves["zeta"], coord.sleeves["alpha"]
    assert _lots(first) == 1 and _lots(second) == 0
    assert first.broker.real_entry_price == FILL_PX
    assert first.broker.entry_order_seq == seq
    saved_first = _session(first)["broker"]
    assert saved_first.get("real_lots") == 1
    saved_second = _session(second)["broker"]
    assert saved_second.get("real_lots") == 0
    assert saved_second.get("source", saved_second.get("trade_source", "")) in ("", "paper")
    assert not saved_second.get("entry_order_seq")
    assert second.broker.real_entry_price == 0
    from scripts.dashboard import real_pnl
    paper = {
        "source": "paper", "real_lots": 0, "entry_order_seq": "",
        "exit_order_seq": "", "qty": 1, "side": "SHORT",
        "entry_price": 39392, "exit_price": 39392, "pnl": 0,
        "real_entry_price": 0, "real_exit_price": 0, "seq_tracked": True,
    }
    assert real_pnl.classify(paper, PV)["status"] == ""


# ── 2. 2-lot shared entry in yaml order ────────────────────────────────

def test_two_lot_shared_entry_follows_portfolio_yaml_order(tmp_path):
    """Yaml order zeta then alpha, not alphabetical: filled 2 → [1, 1], both real."""
    coord, sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=2)
    assert (sent[-1].buy_sell, sent[-1].qty) == ("SELL", 2)
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, FILL_PX, qty=2, now=_day_at(11, 46),
                               fill_dt="20261222 11:46:02")
    assert [_lots(coord.sleeves[s]) for s in ("zeta", "alpha")] == [1, 1]
    for sid in ("zeta", "alpha"):
        broker = coord.sleeves[sid].broker
        assert broker.real_entry_price == FILL_PX, sid
        assert broker.entry_order_seq == seq, sid
        assert _session(coord.sleeves[sid])["broker"]["real_lots"] == 1


# ── 3. Partial fill + cancel ───────────────────────────────────────────

def test_partial_fill_then_cancel_allocates_only_filled_qty(tmp_path):
    """ordered=2, filled=1, remainder cancelled: sum(real_lots) == 1."""
    coord, sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=2)
    assert sent[-1].qty == 2
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, FILL_PX, qty=1, now=_day_at(11, 46))
    assert coord.note_order_rejected(seq, now=_day_at(11, 46))
    lots = [_lots(coord.sleeves[s]) or 0 for s in ("zeta", "alpha")]
    assert sum(lots) == 1
    assert lots == [1, 0]
    assert coord.sleeves["zeta"].broker.real_entry_price == FILL_PX
    assert coord.sleeves["alpha"].broker.real_entry_price == 0
    assert not coord.sleeves["alpha"].broker.entry_order_seq


# ── 4. Exit after capped entry ─────────────────────────────────────────

def test_exit_after_capped_entry_goes_to_the_real_holder(tmp_path):
    coord, sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=1)
    entry_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(entry_seq, FILL_PX, qty=1, now=_day_at(11, 46),
                               fill_dt="20261222 11:46:02")
    coord.on_1m_bar(_bar(_day_at(13, 43), 38942), now=_day_at(13, 43))
    assert sent[-1].buy_sell == "BUY" and sent[-1].qty == 1
    exit_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43),
                               fill_dt="20261222 13:43:04")

    real_trade = _trades(coord.sleeves["zeta"])[-1]
    paper_trade = _trades(coord.sleeves["alpha"])[-1]
    assert real_trade["real_lots"] == 1
    assert real_trade["source"] == "real"
    assert real_trade["real_entry_price"] == FILL_PX
    assert real_trade["real_exit_price"] == EXIT_PX
    assert real_trade["exit_order_seq"] == exit_seq
    assert paper_trade["real_lots"] == 0
    assert paper_trade["source"] == "paper"
    assert not paper_trade.get("entry_order_seq")
    assert not paper_trade.get("exit_order_seq")
    assert paper_trade["real_entry_price"] == 0
    assert paper_trade["real_exit_price"] == 0
    from scripts.dashboard import real_pnl
    assert real_pnl.classify(real_trade, PV)["status"] == "real"
    assert real_pnl.classify(paper_trade, PV)["status"] == ""


# ── 5. Exit partial fill ───────────────────────────────────────────────

def test_exit_partial_fill_allocates_only_filled_qty(tmp_path):
    """Two real holders, exit filled=1: total allocated exit lots == 1."""
    coord, sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=2)
    entry_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(entry_seq, FILL_PX, qty=2, now=_day_at(11, 46))
    coord.on_1m_bar(_bar(_day_at(13, 43), 38942), now=_day_at(13, 43))
    assert sent[-1].qty == 2
    exit_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43))
    assert coord.note_order_rejected(exit_seq, now=_day_at(13, 43))

    allocated = 0
    holders = 0
    for sid in ("zeta", "alpha"):
        trade = _trades(coord.sleeves[sid])[-1]
        lots = int(trade.get("real_lots") or 0)
        if lots > 0 and trade.get("real_exit_price") == EXIT_PX:
            allocated += lots
            holders += 1
        elif lots == 0:
            assert trade["source"] == "paper"
            assert not trade.get("exit_order_seq")
    assert allocated == 1
    assert holders == 1
    # Yaml order: zeta held a real lot and is first among real holders.
    assert _trades(coord.sleeves["zeta"])[-1]["real_exit_price"] == EXIT_PX


def test_two_deal_exit_keeps_both_one_lot_holders_real(tmp_path):
    """2 sleeves × 1 lot, exit filled 1+1: both stay real with seq."""
    coord, sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=2)
    entry_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(entry_seq, FILL_PX, qty=2, now=_day_at(11, 46))
    coord.on_1m_bar(_bar(_day_at(13, 43), 38942), now=_day_at(13, 43))
    assert sent[-1].qty == 2
    exit_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43),
                               fill_dt="20261222 13:43:04")
    assert coord.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43),
                               fill_dt="20261222 13:43:05")
    allocated = 0
    for sid in ("zeta", "alpha"):
        trade = _trades(coord.sleeves[sid])[-1]
        assert trade["real_lots"] == 1, sid
        assert trade["source"] == "real", sid
        assert trade["exit_order_seq"] == exit_seq, sid
        allocated += int(trade["real_lots"])
    assert allocated == 2


def test_two_deal_exit_keeps_one_sleeve_two_real_lots(tmp_path):
    """1 sleeve × 2 lots, exit filled 1+1: the sleeve keeps real_lots == 2."""
    sent: list[NetOrderIntent] = []
    coord = _coord(
        tmp_path, {"zeta": _ShortTwoHold()}, real=("zeta",),
        executor=_recorder(sent), risk=_risk(max_net=2),
    )
    coord.specs[0].max_lots = 2
    coord.start_all()
    coord.on_1m_bar(_bar(_day_at(11, 45)), now=_day_at(11, 45))
    assert sent[-1].qty == 2
    entry_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(entry_seq, FILL_PX, qty=2, now=_day_at(11, 46))
    assert coord.sleeves["zeta"].broker.real_lots == 2
    coord.on_1m_bar(_bar(_day_at(13, 43), 38942), now=_day_at(13, 43))
    assert sent[-1].qty == 2
    exit_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43))
    assert coord.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43))
    trade = _trades(coord.sleeves["zeta"])[-1]
    assert trade["real_lots"] == 2
    assert trade["source"] == "real"
    assert trade["exit_order_seq"] == exit_seq


def test_same_order_exit_and_entry_share_filled_lots(tmp_path):
    """c SHORT 2, a exits SHORT 1, b enters LONG 1: net -3 → -1, BUY 2."""
    sent: list[NetOrderIntent] = []
    coord = _coord(
        tmp_path,
        {"c": _HoldShortTwo(), "a": _ExitShortNextBar(), "b": _LongOnSecondBar()},
        real=("c", "a", "b"), executor=_recorder(sent),
        risk=_risk(max_net=3, max_lots_gross=6),
    )
    coord.specs[0].max_lots = 2
    coord.start_all()
    coord.on_1m_bar(_bar(_day_at(11, 45)), now=_day_at(11, 45))
    assert sent[-1].buy_sell == "SELL" and sent[-1].qty == 3
    assert coord.note_seq_fill(coord._pending_order["seq"], FILL_PX, qty=3,
                               now=_day_at(11, 45))
    coord.on_1m_bar(_bar(_day_at(11, 46), 39205), now=_day_at(11, 46))
    assert sent[-1].buy_sell == "BUY" and sent[-1].qty == 2
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, 39205, qty=2, now=_day_at(11, 46),
                               fill_dt="20261222 11:46:02")
    exit_trade = _trades(coord.sleeves["a"])[-1]
    assert exit_trade["real_lots"] == 1
    assert exit_trade["source"] == "real"
    assert coord.sleeves["b"].broker.real_lots == 1
    assert coord.sleeves["b"].broker.real_entry_price == 39205
    allocated = int(exit_trade["real_lots"]) + int(coord.sleeves["b"].broker.real_lots)
    assert allocated == 2


def test_single_sleeve_two_lot_entry_partial_fill(tmp_path):
    """want=2, filled=1: the sleeve gets the one filled lot."""
    sent: list[NetOrderIntent] = []
    coord = _coord(
        tmp_path, {"zeta": _ShortTwoHold()}, real=("zeta",),
        executor=_recorder(sent), risk=_risk(max_net=2),
    )
    coord.specs[0].max_lots = 2
    coord.start_all()
    coord.on_1m_bar(_bar(_day_at(11, 45)), now=_day_at(11, 45))
    assert sent[-1].qty == 2
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, FILL_PX, qty=1, now=_day_at(11, 46))
    assert coord.note_order_rejected(seq, now=_day_at(11, 46))
    assert coord.sleeves["zeta"].broker.real_lots == 1
    assert coord.sleeves["zeta"].broker.real_entry_price == FILL_PX


# ── 6. Restart persistence + legacy fallback ───────────────────────────

def test_restart_persists_real_lots_and_legacy_falls_back(tmp_path):
    coord, _sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=1)
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, FILL_PX, qty=1, now=_day_at(11, 46),
                               fill_dt="20261222 11:46:02")
    assert _session(coord.sleeves["zeta"])["broker"]["real_lots"] == 1
    assert _session(coord.sleeves["alpha"])["broker"]["real_lots"] == 0
    coord.stop_all(keep_position=True, now=_day_at(12, 0))

    sent2: list[NetOrderIntent] = []
    again = _coord(
        tmp_path, {"zeta": _ShortZeta(), "alpha": _ShortAlpha()},
        real=("zeta", "alpha"), executor=_recorder(sent2),
        risk=_risk(max_net=1),
    )
    assert again.start_all(broker_net_qty=-1, oi_known=True, now=_day_at(12, 1)) == "resumed"
    assert again.sleeves["zeta"].broker.real_lots == 1
    assert again.sleeves["alpha"].broker.real_lots == 0

    again.on_1m_bar(_bar(_day_at(13, 43), 38942), now=_day_at(13, 43))
    exit_seq = again._pending_order["seq"]
    assert again.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43),
                               fill_dt="20261222 13:43:04")
    real_trade = _trades(again.sleeves["zeta"])[-1]
    paper_trade = _trades(again.sleeves["alpha"])[-1]
    assert real_trade["real_lots"] == 1 and real_trade["real_exit_price"] == EXIT_PX
    assert paper_trade["real_lots"] == 0 and paper_trade["source"] == "paper"
    again.stop_all(keep_position=True, now=_day_at(13, 50))

    # Closed trade round-trip already asserted via session.json above.
    assert _session(again.sleeves["zeta"])["broker"]["trades"][-1]["real_lots"] == 1

    # Legacy open position: no real_lots field, master restore still works.
    legacy_dir = tmp_path / "legacy"
    legacy_dir.mkdir()
    sent3: list[NetOrderIntent] = []
    legacy = _coord(
        legacy_dir, {"short": _ShortOnce()}, real=("short",),
        executor=_recorder(sent3), risk=_risk(max_net=1),
    )
    runner = legacy.sleeves["short"]
    broker = runner.broker
    broker.position_size = 1
    broker.position_side = OrderSide.SHORT
    broker.entry_price = 39392
    broker.entry_tag = "ShortEntry"
    broker.entry_bar_index = 5
    broker._entry_dt = "2026-12-22 11:45"
    broker.entry_order_seq = "2315627400999"
    broker.real_entry_price = 39310
    broker.real_entry_dt = "2026-12-22 11:46:02"
    runner._auto_save_session()
    saved = json.loads(Path(runner._session_path).read_text(encoding="utf-8"))
    saved["broker"].pop("real_lots", None)
    Path(runner._session_path).write_text(json.dumps(saved), encoding="utf-8")
    from src.portfolio.coordinator import STATE_FILENAME, _atomic_write_json
    _atomic_write_json(legacy_dir / "portfolio" / STATE_FILENAME, {
        "current_real_net_qty": -1,
        "avg_real_entry_price": 39310.0,
        "symbol": "TMF00",
        "sleeves": [{"sleeve_id": "short", "virtual_position": -1}],
    })
    restored = _coord(
        legacy_dir, {"short": _ShortOnce()}, real=("short",),
        executor=_recorder([]), risk=_risk(max_net=1),
    )
    assert restored.start_all(broker_net_qty=-1, oi_known=True, now=_day_at(12, 1)) == "resumed"
    assert getattr(restored.sleeves["short"].broker, "real_lots", None) in (None, 1)
    restored.on_1m_bar(_bar(_day_at(13, 43), 38942), now=_day_at(13, 43))
    exit_seq = restored._pending_order["seq"]
    assert restored.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43))
    trade = _trades(restored.sleeves["short"])[-1]
    assert trade["real_exit_price"] == EXIT_PX
    from scripts.dashboard import real_pnl
    classified = real_pnl.classify(trade, PV)
    assert classified["status"] in ("real", "estimated")
    # Absent real_lots: classify uses qty (master), not a zero-lot paper skip.
    assert classified["real_pnl"] == (39310 - EXIT_PX) * PV


# ── 7. Reversal / net-zero / multi-lot ─────────────────────────────────

def test_reversal_net_zero_and_multi_lot_allocation(tmp_path):
    # Netted to zero: long + short, no broker order, 0 real lots.
    sent: list[NetOrderIntent] = []
    coord = _coord(
        tmp_path / "net0", {"short": _ShortOnce(), "long": _LongOnce()},
        real=("short", "long"), executor=_recorder(sent), risk=_risk(max_net=2),
    )
    coord.start_all()
    coord.on_1m_bar(_bar(_day_at(11, 45)), now=_day_at(11, 45))
    assert sent == []
    assert coord.current_real_net_qty == 0
    for sid in ("short", "long"):
        broker = coord.sleeves[sid].broker
        assert int(getattr(broker, "real_lots", 0) or 0) == 0
        assert broker.real_entry_price == 0

    # Multi-lot sleeve: yaml first requests 2, second requests 1, filled 2.
    sent2: list[NetOrderIntent] = []
    multi = _coord(
        tmp_path / "multi",
        {"zeta": _ShortTwoLots(), "alpha": _ShortAlpha()},
        real=("zeta", "alpha"), executor=_recorder(sent2),
        risk=_risk(max_net=2, max_lots_gross=6),
    )
    multi.specs[0].max_lots = 2
    multi.start_all()
    multi.on_1m_bar(_bar(_day_at(11, 45)), now=_day_at(11, 45))
    assert sent2[-1].qty == 2
    seq = multi._pending_order["seq"]
    assert multi.note_seq_fill(seq, FILL_PX, qty=2, now=_day_at(11, 46))
    assert multi.sleeves["zeta"].broker.position_size == 2
    assert _lots(multi.sleeves["zeta"]) == 2
    assert _lots(multi.sleeves["alpha"]) == 0
    assert multi.sleeves["zeta"].broker.real_entry_price == FILL_PX
    assert multi.sleeves["alpha"].broker.real_entry_price == 0

    # Reversal: close first, then open the other way. Close lots go to the
    # real holder; the new long is a fresh entry allocation.
    sent3: list[NetOrderIntent] = []
    flip = _coord(
        tmp_path / "flip", {"flip": _FlipToLong()},
        real=("flip",), executor=_recorder(sent3), risk=_risk(max_net=1),
    )
    flip.start_all()
    flip.on_1m_bar(_bar(_day_at(11, 45)), now=_day_at(11, 45))
    seq = flip._pending_order["seq"]
    assert flip.note_seq_fill(seq, FILL_PX, qty=1, now=_day_at(11, 46))
    flip.on_1m_bar(_bar(_day_at(11, 47), 39300), now=_day_at(11, 47))
    assert sent3[-1].reason.endswith("close before reverse") or sent3[-1].is_risk_reducing
    close_seq = flip._pending_order["seq"]
    assert flip.note_seq_fill(close_seq, 39290, qty=1, now=_day_at(11, 47))
    closed = _trades(flip.sleeves["flip"])[-1]
    assert closed["real_lots"] == 1
    assert closed["real_exit_price"] == 39290
    flip.on_1m_bar(_bar(_day_at(11, 48), 39280), now=_day_at(11, 48))
    if flip._pending_order is not None:
        open_seq = flip._pending_order["seq"]
        assert flip.note_seq_fill(open_seq, 39280, qty=1, now=_day_at(11, 48))
    assert flip.sleeves["flip"].broker.position_side == OrderSide.LONG
    assert _lots(flip.sleeves["flip"]) == 1
    assert flip.sleeves["flip"].broker.real_entry_price == 39280


# ── 8. Top tile ────────────────────────────────────────────────────────

def _index_html() -> str:
    return open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()


def _method_body(name: str) -> str:
    html = _index_html()
    m = re.search(rf"\n  {name}\(", html)
    assert m, f"{name}() not found in index.html"
    start = html.find("{", m.start())
    depth = 0
    for i in range(start, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                return html[start + 1:i]
    raise AssertionError(f"{name}() body did not close")


def test_top_tile_uses_portfolio_period_gross_pnl_when_book_available():
    body = _method_body("renderFleet")
    helper = ""
    html = _index_html()
    if re.search(r"\n  fleetRealPnl\(", html):
        helper = _method_body("fleetRealPnl")
    combined = body + helper
    assert "this.book" in combined and "available" in combined
    assert "period" in combined and "gross_pnl" in combined
    # Fallback remains for single-bot installs.
    assert "bots.reduce" in combined or "pnl_total" in combined

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    assert helper, "fleetRealPnl() missing — tile still sums per-sleeve real P&L"
    prog = (
        "const page = { book: null, fleetRealPnl: function(bots) {"
        + helper +
        "} };\n"
        "const bots = [{real: {pnl_total: 112510, trades: 2}},"
        " {real: {pnl_total: 5270, trades: 1}}];\n"
        "page.book = {available: true, period: {gross_pnl: 107240}};\n"
        "const withBook = page.fleetRealPnl(bots);\n"
        "page.book = {available: false};\n"
        "const fallback = page.fleetRealPnl(bots);\n"
        "page.book = null;\n"
        "const none = page.fleetRealPnl(bots);\n"
        "console.log(JSON.stringify({withBook, fallback, none}));\n"
    )
    run = subprocess.run([node, "-e", prog], capture_output=True, text=True,
                         encoding="utf-8", timeout=20)
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got["withBook"] == 107240
    assert got["fallback"] == 112510 + 5270
    assert got["none"] == 112510 + 5270


# ── 9. /pnl-history/fleet from real_trips ──────────────────────────────

def _order(seq, cur, tgt, price, when, *, fill_qty=None):
    delta = tgt - cur
    return {"symbol": "TMF00", "current_net_qty": cur, "target_net_qty": tgt,
            "delta_qty": delta, "buy_sell": "BUY" if delta > 0 else "SELL",
            "qty": abs(delta), "is_risk_reducing": abs(tgt) < abs(cur),
            "price_hint": price, "reason": "bar_close: rebalance",
            "ts": when.replace(" ", "T")[:16] + ":00+08:00",
            "seq_no": seq, "execution_mode": "auto", "fill_price": price,
            "fill_qty": abs(delta) if fill_qty is None else fill_qty,
            "fill_time": when, "price_source": "deal",
            "realized_net_pnl_twd": 0.0}


def _write_portfolio_fleet(tmp_path, *, sleeve_real_pnl: int, orders, friday=False):
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
    # Two sleeves each carrying the same real trip — summing them double-counts.
    for sid, pnl in (("zeta", sleeve_real_pnl), ("alpha", sleeve_real_pnl)):
        d = live / f"TMF00_{sid}"
        d.mkdir()
        exit_dt = "2026-11-06 20:30" if friday else "2026-11-05 16:00"
        trade = {
            "side": "SHORT", "qty": 1, "entry_price": 45000, "exit_price": 44900,
            "entry_dt": "2026-11-05 15:10", "exit_dt": exit_dt, "pnl": 1000,
            "source": "real", "real_entry_price": 45000, "real_exit_price": 44900,
            "entry_order_seq": "S1", "exit_order_seq": "S2", "seq_tracked": True,
        }
        (d / "session.json").write_text(json.dumps({
            "strategy": sid, "symbol": "TMF00", "bot_name": sid, "point_value": PV,
            "target_interval": 60, "trading_mode": "auto",
            "broker": {"trades": [trade], "position_size": 0, "point_value": PV},
        }), encoding="utf-8")
        (d / "heartbeat.json").write_text(json.dumps({
            "ts": datetime(2026, 11, 6, 21, 0, tzinfo=TZ_TPE).timestamp(),
            "pid": 1, "inflight_com_call": None}), encoding="utf-8")
    state_dir = tmp_path / "data" / "portfolio_state"
    state_dir.mkdir(parents=True)
    (state_dir / "portfolio_state.json").write_text(json.dumps({
        "version": 1, "symbol": "TMF00", "execution_mode": "auto",
        "current_real_net_qty": 0, "target_net_qty": 0,
        "sleeves": [
            {"sleeve_id": "zeta", "strategy_name": "ShortZeta",
             "execution_mode": "real", "virtual_position": 0, "trades": 1},
            {"sleeve_id": "alpha", "strategy_name": "ShortAlpha",
             "execution_mode": "real", "virtual_position": 0, "trades": 1},
        ],
    }), encoding="utf-8")
    (state_dir / "net_orders.jsonl").write_text(
        "".join(json.dumps(o) + "\n" for o in orders), encoding="utf-8")
    return live


def test_fleet_pnl_history_uses_real_trips_session_of_exit_time(tmp_path):
    # Friday night short 45000 → 44900: gross +1000. Session label is the
    # Friday night-open date (2026-11-06), not Monday's TAIFEX trading date.
    orders = [
        _order("S1", 0, -1, 45000, "2026-11-06 20:30:00"),
        _order("S2", -1, 0, 44900, "2026-11-06 21:00:00"),
    ]
    live = _write_portfolio_fleet(tmp_path, sleeve_real_pnl=1000, orders=orders,
                                  friday=True)
    now = datetime(2026, 11, 6, 21, 30, tzinfo=TZ_TPE)
    book = real_book.real_book(now, str(live))
    assert book["available"] is True
    trips = [t for t in book["trips"] if t.get("gross_pnl") is not None]
    assert trips, book
    trip_pnl = sum(t["gross_pnl"] for t in trips)
    session_of = pnl_history._SessionOf()
    expected_session = session_of(trips[0]["exit_time"])
    assert expected_session == "2026-11-06"
    assert real_trips.taifex_trading_date(
        snapshot.parse_tpe(trips[0]["exit_time"])) != expected_session

    pts = pnl_history.fleet_history(now, str(live), pid_alive_fn=lambda _pid: False)
    assert pts, pts
    keys = {"session", "sim_cumulative", "real_cumulative", "real_est_cumulative",
            "sim_pnl", "real_pnl", "real_est_pnl", "trades", "real", "estimated",
            "unreliable", "missing", "is_current"}
    assert keys <= set(pts[-1])
    by_session = {p["session"]: p for p in pts}
    assert expected_session in by_session
    point = by_session[expected_session]
    # Account-wide trip, not the doubled sleeve sum (2000).
    assert point["real_pnl"] == trip_pnl == 1000
    assert point["real_cumulative"] == 1000
    # sim_* still comes from sleeve session.json.
    assert point["sim_pnl"] == 2000
    # A Monday TAIFEX label must not own this Friday-night trip.
    assert "2026-11-09" not in by_session or by_session["2026-11-09"]["real_pnl"] == 0


def test_fleet_pnl_history_puts_estimated_trips_on_real_est_only(tmp_path):
    orders = [
        _order("S1", 0, -1, 45000, "2026-11-05 16:00:00"),
        _order("S2", -1, 0, 44900, "2026-11-05 16:30:00"),
    ]
    # Keep a fill price but mark the exit as an estimate so the trip is
    # estimated. Zeroing fill_price recovers the sleeve-leg deal and stays real.
    orders[1]["price_source"] = "estimate"
    live = _write_portfolio_fleet(tmp_path, sleeve_real_pnl=1000, orders=orders)
    now = datetime(2026, 11, 5, 17, 0, tzinfo=TZ_TPE)
    book = real_book.real_book(now, str(live))
    pts = pnl_history.fleet_history(now, str(live), pid_alive_fn=lambda _pid: False)
    assert pts
    point = pts[-1]
    estimated = [t for t in book["trips"]
                 if t.get("gross_pnl") is not None and t.get("estimated")]
    assert estimated, book["trips"]
    assert point["real_pnl"] == 0
    assert point["real_est_pnl"] == sum(t["gross_pnl"] for t in estimated)
    assert point["real_est_pnl"] != 2000


# ── 10. real_pnl.classify × real_lots ──────────────────────────────────

def _classified_trade(**extra):
    t = {
        "side": "SHORT", "qty": 1, "entry_price": 45000, "exit_price": 44900,
        "pnl": 1000, "entry_dt": "2026-10-20 09:00:00",
        "exit_dt": "2026-10-20 13:43:00", "real_entry_price": 44980,
        "real_exit_price": 44921, "real_entry_dt": "2026-10-20 09:00:02",
        "real_exit_dt": "2026-10-20 13:43:03", "source": "real",
        "entry_order_seq": "2315627400001", "exit_order_seq": "2315627400002",
        "seq_tracked": True,
    }
    t.update(extra)
    return t


def test_classify_real_lots_zero_one_two_and_absent():
    from scripts.dashboard import real_pnl

    zero = real_pnl.classify(_classified_trade(real_lots=0, source="paper",
                                               entry_order_seq="",
                                               exit_order_seq=""), PV)
    assert zero["status"] == ""
    assert zero["real_pnl"] is None

    one = real_pnl.classify(_classified_trade(real_lots=1), PV)
    assert one["status"] == "real"
    assert one["real_pnl"] == (44980 - 44921) * 1 * PV

    two = real_pnl.classify(_classified_trade(real_lots=2, qty=2, pnl=2000), PV)
    assert two["status"] == "real"
    assert two["real_pnl"] == (44980 - 44921) * 2 * PV

    absent = _classified_trade(qty=2, pnl=2000)
    absent.pop("real_lots", None)
    legacy = real_pnl.classify(absent, PV)
    assert legacy["status"] == "real"
    assert legacy["real_pnl"] == (44980 - 44921) * 2 * PV

    leftover_seq = real_pnl.classify(
        _classified_trade(real_lots=0, source="paper"), PV)
    assert leftover_seq["status"] == ""

    assert real_pnl.is_real_order(_classified_trade(real_lots=0)) is False
    mixed = real_pnl.classify(_classified_trade(qty=2, real_lots=1, pnl=2000), PV)
    assert mixed["status"] == "real"
    assert mixed["real_pnl"] == (44980 - 44921) * 1 * PV


# ── 11. effective_entry_price stop parity ──────────────────────────────

def test_effective_entry_price_stop_parity_on_shared_legs(tmp_path):
    coord, _sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=1)
    seq = coord._pending_order["seq"]
    before = {sid: coord.sleeves[sid].broker.effective_entry_price()
              for sid in ("zeta", "alpha")}
    assert before["zeta"] == before["alpha"] == 39392
    assert coord.note_seq_fill(seq, FILL_PX, qty=1, now=_day_at(11, 46),
                               fill_dt="20261222 11:46:02")
    allocated = coord.sleeves["zeta"].broker
    capped = coord.sleeves["alpha"].broker
    # Master stop reference on a shared fill is the broker deal price.
    assert allocated.effective_entry_price() == FILL_PX
    assert capped.effective_entry_price() == FILL_PX
    # Allocated leg now carries the broker fill as real_entry_price; the
    # capped leg keeps the stop reference without becoming a real P&L row.
    assert allocated.real_entry_price == FILL_PX
    assert allocated.real_lots == 1
    assert capped.real_lots == 0
    assert capped.real_entry_price == 0
    assert capped.net_fill_price == FILL_PX


# ── portfolio daily report real P&L line, once per session ─────────────

def test_portfolio_daily_report_real_pnl_line_once_per_session(tmp_path):
    from scripts.run_portfolio import (
        bind_portfolio_daily_reports,
        portfolio_reports_dir,
    )

    class _Discord:
        enabled = True

        def __init__(self):
            self.notes: list[str] = []
            self.posts: list = []

        def notify(self, msg, priority=False):
            self.notes.append(msg)

        def daily_report(self, report, bot_name=""):
            self.posts.append((bot_name, report))

    coord, _sent = _shared_shorts(tmp_path, first="zeta", second="alpha", max_net=1)
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, FILL_PX, qty=1, now=_day_at(11, 46),
                               fill_dt="20261222 11:46:02")
    coord.on_1m_bar(_bar(_day_at(13, 43), 38942), now=_day_at(13, 43))
    exit_seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(exit_seq, EXIT_PX, qty=1, now=_day_at(13, 43),
                               fill_dt="20261222 13:43:04")

    discord = _Discord()
    logs: list[str] = []
    for runner in coord.sleeves.values():
        runner.reports_dir = portfolio_reports_dir(tmp_path / "live")
    bind_portfolio_daily_reports(coord, notifier=lambda: discord, log=logs.append)
    coord._discord_notify = discord.notify

    coord.maybe_session_end_reports(now=_day_at(13, 43, 20))
    coord.maybe_session_end_reports(now=_day_at(13, 44, 20))

    real_lines = [n for n in discord.notes + logs
                  if "gross" in n.lower() or "實單" in n or "real p&l" in n.lower()
                  or "Real P&L" in n]
    # Also accept a dedicated helper if the coordinator posts via on_status.
    status_hits = real_lines
    if not status_hits:
        # The report helper may live on run_portfolio; call it if present.
        import scripts.run_portfolio as rp
        poster = getattr(rp, "post_portfolio_real_pnl_report", None)
        assert poster is not None, "portfolio real P&L line is not posted"
        poster(coord, notifier=discord, log=logs.append, now=_day_at(13, 43, 20))
        poster(coord, notifier=discord, log=logs.append, now=_day_at(13, 44, 20))
        status_hits = [n for n in discord.notes + logs
                       if "gross" in n.lower() or "實單" in n or "Real P&L" in n]
    assert status_hits, (discord.notes, logs, discord.posts)
    assert len(status_hits) == 1
    line = status_hits[0]
    assert "today" in line.lower() or "今日" in line
    assert "period" in line.lower() or "累計" in line
    # Sleeve daily reports stay per sleeve; the real P&L line is not repeated there.
    sleeve_reports = [name for name, _ in discord.posts]
    assert sleeve_reports.count("zeta") <= 1
