"""Position-log NET_UPDATE answers for coordinator fills (issue #535).

Fill lines stay unanswered until the first accepted OpenInterest reply
after the newest fill. ``read_records`` merges that answer by order_seq;
``replay_position`` still follows the fill lines only.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from scripts.run_portfolio import apply_portfolio_account_replies, handle_portfolio_new_data
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.account_monitor import AccountMonitor
from src.live.fill_poller import FillPoller
from src.live.fill_report import RealFillTracker
from src.live.live_runner import LiveRunner
from src.live.position_log import is_mismatch, read_records, replay_position
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import PortfolioRiskConfig, SleeveSpec

T0 = datetime(2026, 12, 29, 9, 0)


class _AlwaysLong1m(BacktestStrategy):
    display_name = "AlwaysLong1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


class _ArmedLong1m(_AlwaysLong1m):
    display_name = "ArmedLong1m"
    armed = False

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if self.armed and broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


class _LongThenExit1m(_AlwaysLong1m):
    display_name = "LongThenExit1m"
    close_now = False

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if self.close_now and broker.position_size > 0:
            broker.close("Long")
            return
        if broker.position_size == 0 and not self.close_now:
            broker.entry("Long", OrderSide.LONG, qty=1)


def _bar(minute: int, close: int = 41005) -> Bar:
    return Bar(
        "TMF00", datetime(2026, 12, 29, 9, minute),
        close, close + 10, close - 10, close, 50, 60,
    )


def _deal_row(seq: str, price: str, deal: str) -> str:
    fields = [""] * 48
    fields[2] = "D"
    fields[3] = "N"
    fields[8] = "TM0000"
    fields[11] = price
    fields[20] = "1"
    fields[23] = "20261229"
    fields[24] = "09:01:02"
    fields[38] = deal
    fields[47] = seq
    return ",".join(fields)


def _coord(tmp_path, executor, strategies):
    sleeves = {}
    specs = []
    for sid, strat in strategies:
        runner = LiveRunner(
            strategy=strat,
            symbol="TMF00",
            point_value=10,
            log_dir=str(tmp_path / "live"),
            bot_name=sid,
        )
        sleeves[sid] = runner
        specs.append(SleeveSpec(
            sid, type(strat).__name__, family="pullback_long",
            execution_mode="real",
        ))
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2,
            enable_regime_overlay=False,
        ),
        specs=specs,
        sleeves=sleeves,
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=executor,
    )
    coord.start_all()
    return coord


class _App:
    def __init__(self, coord, monitor):
        self._portfolio_coord = coord
        self._portfolio_book_taken = True
        self._account_monitor = monitor
        self._portfolio_reconcile = True
        self._portfolio_fill_poller = None
        self._portfolio_loss_baseline = None
        self._portfolio_rights_seen = -1

    def _cancel_portfolio_fill_poll(self):
        return None


def _oi(monitor: AccountMonitor, net: int) -> None:
    monitor.begin_oi_query()
    if net == 0:
        monitor.set_flat()
        return
    monitor.add_position({
        "market": "TF",
        "product": "TM0000",
        "side": "B" if net > 0 else "S",
        "qty": abs(int(net)),
    })


def _apply(coord, monitor) -> None:
    apply_portfolio_account_replies(
        _App(coord, monitor), "TMF00", lambda: datetime(2026, 12, 29, 10, 0))


def _fill(coord, seq: str, price: str, deal: str, action: str, current: int) -> None:
    poller = FillPoller(coord.guard)
    tracker = RealFillTracker()
    poller.start(action, current, com_available=True, order_seq=seq)
    tracker.register_order(
        seq, action, 0, int(float(price)), product="TM0000",
        side="B" if action == "entry" else "S",
    )
    handle_portfolio_new_data(coord, tracker, poller, _deal_row(seq, price, deal))


def _log(tmp_path: Path) -> Path:
    return tmp_path / "portfolio" / "position_log.jsonl"


def test_read_records_merges_net_update_by_order_seq(tmp_path):
    """Reader contract: a NET_UPDATE answers the fill with the same order_seq."""
    path = tmp_path / "position_log.jsonl"
    fill = {
        "ts": "2026-12-29T09:01:02+08:00", "bot_id": "portfolio", "account": "",
        "product": "TM0000", "order_seq": "s1", "side": "BUY", "qty": 1,
        "fill_price": 38645, "price_source": "deal", "action": "ENTRY",
        "net_position_after": None, "net_status": "unanswered",
        "bot_position_after": 1,
    }
    net = {
        "event": "NET_UPDATE", "ts": "2026-12-29T09:01:10+08:00",
        "bot_id": "portfolio", "account": "", "product": "TM0000",
        "order_seq": "s1", "side": "BUY", "qty": 1, "fill_price": 38645,
        "price_source": "deal", "action": "ENTRY",
        "net_position_after": 1, "net_status": "answered",
        "bot_position_after": 1,
    }
    path.write_text(json.dumps(fill) + "\n" + json.dumps(net) + "\n", encoding="utf-8")
    rows = read_records(str(path))
    assert len(rows) == 1
    assert rows[0]["order_seq"] == "s1"
    assert rows[0]["net_position_after"] == 1
    assert rows[0]["net_status"] == "answered"
    assert rows[0]["bot_position_after"] == 1
    replayed = replay_position(str(tmp_path))
    assert replayed is not None and replayed[0] == 1


def test_dec29_three_fills_each_answered_by_open_interest(tmp_path):
    seqs = iter(["2315600001001", "2315600001002", "2315600001003"])
    calls = []

    def executor(intent):
        seq = next(seqs)
        calls.append((intent.buy_sell, intent.qty, seq))
        return seq

    first = _LongThenExit1m()
    second = _ArmedLong1m()
    coord = _coord(tmp_path, executor, [("a", first), ("b", second)])
    monitor = AccountMonitor()

    coord.on_1m_bar(_bar(0, 38645), now=_bar(0).dt)
    coord.on_1m_bar(_bar(1, 38645), now=_bar(1).dt)
    assert coord._pending_order is not None
    _fill(coord, "2315600001001", "38645.000000", "d1", "entry", 0)
    assert coord.current_real_net_qty == 1
    _oi(monitor, 1)
    _apply(coord, monitor)

    second.armed = True
    coord.on_1m_bar(_bar(2, 38725), now=_bar(2).dt)
    coord.on_1m_bar(_bar(3, 38725), now=_bar(3).dt)
    assert coord._pending_order is not None
    _fill(coord, "2315600001002", "38725.000000", "d2", "entry", 1)
    assert coord.current_real_net_qty == 2
    _oi(monitor, 2)
    _apply(coord, monitor)

    first.close_now = True
    coord.on_1m_bar(_bar(4, 38868), now=_bar(4).dt)
    coord.on_1m_bar(_bar(5, 38868), now=_bar(5).dt)
    assert coord._pending_order is not None
    _fill(coord, "2315600001003", "38868.000000", "d3", "exit", 2)
    assert coord.current_real_net_qty == 1
    _oi(monitor, 1)
    _apply(coord, monitor)

    rows = read_records(str(_log(tmp_path)))
    assert [r["fill_price"] for r in rows] == [38645, 38725, 38868]
    assert [r["net_position_after"] for r in rows] == [1, 2, 1]
    assert [r["net_status"] for r in rows] == ["answered", "answered", "answered"]
    assert not any(is_mismatch(r) for r in rows)
    replayed = replay_position(str(tmp_path / "portfolio"))
    assert replayed is not None and replayed[0] == 1
    raw = _log(tmp_path).read_text(encoding="utf-8").splitlines()
    fills = [line for line in raw if "NET_UPDATE" not in line]
    assert all('"net_status":"unanswered"' in line for line in fills)
    assert all('"account":""' in line for line in raw)


def test_stale_or_rejected_reply_writes_nothing(tmp_path):
    coord = _coord(tmp_path, lambda _i: "2315600002001", [("a", _AlwaysLong1m())])
    coord.on_1m_bar(_bar(0), now=_bar(0).dt)
    coord.on_1m_bar(_bar(1), now=_bar(1).dt)
    _fill(coord, "2315600002001", "41005.000000", "d1", "entry", 0)
    before = _log(tmp_path).read_text(encoding="utf-8")

    unread = AccountMonitor()
    _apply(coord, unread)
    stale = AccountMonitor()
    stale.begin_oi_query()
    stale.set_flat()
    coord.note_oi_floor(stale.oi_query_generation)
    _apply(coord, stale)
    assert _log(tmp_path).read_text(encoding="utf-8") == before
    rows = read_records(str(_log(tmp_path)))
    assert rows[0]["net_status"] == "unanswered"
    assert rows[0]["net_position_after"] is None


def test_repeated_reply_writes_nothing_more(tmp_path):
    coord = _coord(tmp_path, lambda _i: "2315600003001", [("a", _AlwaysLong1m())])
    coord.on_1m_bar(_bar(0), now=_bar(0).dt)
    coord.on_1m_bar(_bar(1), now=_bar(1).dt)
    _fill(coord, "2315600003001", "41005.000000", "d1", "entry", 0)
    monitor = AccountMonitor()
    _oi(monitor, 1)
    _apply(coord, monitor)
    once = _log(tmp_path).read_text(encoding="utf-8")
    _oi(monitor, 1)
    _apply(coord, monitor)
    assert _log(tmp_path).read_text(encoding="utf-8") == once
    assert once.count("NET_UPDATE") == 1


def test_mismatch_records_broker_net_and_still_halts(tmp_path):
    coord = _coord(tmp_path, lambda _i: "2315600004001", [("a", _AlwaysLong1m())])
    coord.on_1m_bar(_bar(0), now=_bar(0).dt)
    coord.on_1m_bar(_bar(1), now=_bar(1).dt)
    _fill(coord, "2315600004001", "41005.000000", "d1", "entry", 0)
    assert coord.current_real_net_qty == 1
    monitor = AccountMonitor()
    _oi(monitor, 0)
    _apply(coord, monitor)
    assert coord.guard.halted is True
    rows = read_records(str(_log(tmp_path)))
    assert rows[0]["net_position_after"] == 0
    assert rows[0]["net_status"] == "answered"
    assert is_mismatch(rows[0])


def test_two_fills_before_one_reply_answer_only_the_later(tmp_path):
    seqs = iter(["2315600005001", "2315600005002"])
    first = _AlwaysLong1m()
    second = _ArmedLong1m()
    coord = _coord(tmp_path, lambda _i: next(seqs), [("a", first), ("b", second)])
    coord.on_1m_bar(_bar(0), now=_bar(0).dt)
    coord.on_1m_bar(_bar(1), now=_bar(1).dt)
    _fill(coord, "2315600005001", "41005.000000", "d1", "entry", 0)
    second.armed = True
    coord.on_1m_bar(_bar(2), now=_bar(2).dt)
    coord.on_1m_bar(_bar(3), now=_bar(3).dt)
    _fill(coord, "2315600005002", "41006.000000", "d2", "entry", 1)
    monitor = AccountMonitor()
    _oi(monitor, 2)
    _apply(coord, monitor)
    rows = read_records(str(_log(tmp_path)))
    assert len(rows) == 2
    assert rows[0]["net_status"] == "unanswered"
    assert rows[0]["net_position_after"] is None
    assert rows[1]["net_status"] == "answered"
    assert rows[1]["net_position_after"] == 2


def test_failing_net_update_leaves_orders_and_guard_unchanged(tmp_path, monkeypatch, caplog):
    calls = []

    def executor(intent):
        calls.append((intent.buy_sell, intent.qty))
        return "2315600006001"

    coord = _coord(tmp_path, executor, [("a", _AlwaysLong1m())])
    coord.on_1m_bar(_bar(0), now=_bar(0).dt)
    coord.on_1m_bar(_bar(1), now=_bar(1).dt)
    _fill(coord, "2315600006001", "41005.000000", "d1", "entry", 0)
    before_calls = list(calls)
    before_guard = (coord.guard.halted, coord.guard.paused, coord.guard.fill_pending,
                    coord.current_real_net_qty)

    real_open = open

    def spy(path, *args, **kwargs):
        fh = real_open(path, *args, **kwargs)
        mode = args[0] if args else kwargs.get("mode", "r")
        if str(path).endswith("position_log.jsonl") and "a" in str(mode):
            orig = fh.write

            def write(text):
                if "NET_UPDATE" in str(text):
                    raise OSError("disk full")
                return orig(text)

            fh.write = write
        return fh

    monkeypatch.setattr("builtins.open", spy)
    monitor = AccountMonitor()
    _oi(monitor, 1)
    _apply(coord, monitor)
    _apply(coord, monitor)
    assert calls == before_calls
    assert (coord.guard.halted, coord.guard.paused, coord.guard.fill_pending,
            coord.current_real_net_qty) == before_guard
    warnings = [r for r in caplog.records if "position log net failed" in r.getMessage()]
    assert len(warnings) == 1
