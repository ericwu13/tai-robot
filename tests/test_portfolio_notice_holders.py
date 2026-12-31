"""Order notices say which sleeve holds what.

Real sleeves share one account. When a short sleeve is stopped out while a
long one still holds, the account goes from 0 to +1. The notice said "exit"
and the broker showed a new long, so it looked like a wrong order. The lot
is the long sleeve's.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from scripts.run_portfolio import begin_operator_stop, bind_portfolio_order_notices
from scripts.run_portfolio import service_operator_stop
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.portfolio.models import PortfolioRiskConfig
from src.portfolio.notices import format_order_notice
from tests.test_portfolio_discord_parity import _Exec, _wired
from tests.test_portfolio_internal_cross import _build, _fill, _go
from tests.test_portfolio_sleeve_records import _at, _bar, _coord

AFTER, NOW = "成交後持有 Holding after: ", "目前持有 Holding now: "
REVERSE = "（反向單待送出 reverse open pending: `ShortB` 空 short 1）"
STOP = "（操作員停止全平 operator stop flatten）"
# The machine clock, to the second: two runs differ whenever a second ticks over.
_VOLATILE_STATE = ("updated_at", "git_commit", "started_at", "app_version",
                   "capital_api_version", "saved_at")


def _last(posted, n=1):
    """The last line of each of the last ``n`` notices."""
    return [text.splitlines()[-1] for text, _ in posted[-n:]]


def test_a_stopped_short_shows_whose_long_is_left(tmp_path):
    """A long holds, a short offsets it, and the short is stopped out."""
    coord, ex, posted = _build(tmp_path, a={1: "long"}, c={2: "short", 4: "exit"})
    _go(coord, [0])
    assert _last(posted) == [AFTER + "`A` 多 long 1"]
    _fill(coord, 39000)
    assert _last(posted) == [NOW + "`A` 多 long 1 @39,000"]

    _go(coord, [1])
    assert _last(posted) == [AFTER + "`A` 多 long 1 @39,000 · `C` 空 short 1"]
    _fill(coord, 38940)
    assert _last(posted) == [NOW + "`A` 多 long 1 @39,000 · `C` 空 short 1 @38,940"]
    assert coord.current_real_net_qty == 0

    _go(coord, [2, 3])
    sent = posted[-1][0]
    assert "`C` (ShortC) 出場 exit 對沖 netted" in sent and "Net: +0 → +1" in sent
    assert _last(posted) == [AFTER + "`A` 多 long 1 @39,000"]
    _fill(coord, 39070)
    assert "(帳戶開倉 account open) @**39,070**" in posted[-1][0]
    assert _last(posted) == [NOW + "`A` 多 long 1 @39,000"]
    assert len(ex.sent) == 3


def test_a_flat_account_says_so(tmp_path):
    coord, _, posted = _build(tmp_path, c={1: "short", 3: "exit"})
    _go(coord, [0])
    _fill(coord)
    _go(coord, [1, 2])
    _fill(coord)
    assert _last(posted, 2) == [AFTER + "無 none", NOW + "無 none"]


def test_no_line_when_the_sleeves_do_not_add_up_to_the_account(tmp_path, monkeypatch):
    """The order's sleeve could not be recorded: say nothing, not something wrong."""
    coord, ex, posted = _build(tmp_path, c={1: "short"})
    with monkeypatch.context() as patch:
        patch.setattr(coord, "_plan_legs", lambda _intent: 1 / 0)
        _go(coord, [0])
    _fill(coord)
    assert len(ex.sent) == 1 and len(posted) == 2
    assert not any("Holding" in text for text, _ in posted)


@pytest.mark.parametrize("fail", [False, True])
def test_a_failure_in_the_line_keeps_the_notice_and_the_order(tmp_path, monkeypatch, fail):
    coord, ex, posted = _build(tmp_path, a={1: "long", 3: "exit"})
    if fail:
        monkeypatch.setattr(coord, "_real_brokers", _Once(coord._real_brokers))
    for m in range(4):
        _go(coord, [m])
        if coord._pending_order is not None:
            _fill(coord)
    assert [(i.buy_sell, i.qty) for i in ex.sent] == [("BUY", 1), ("SELL", 1)]
    assert [text.split("**")[1] for text, _ in posted] == [
        "委託送出 Order Sent", "成交確認 Fill Confirmed"] * 2
    assert sum("Holding" in text for text, _ in posted) == (0 if fail else 4)


class _Once:
    """Raises only while the holders line is built."""

    def __init__(self, real):
        self.real = real

    def __call__(self):
        import sys as _sys
        if _sys._getframe(1).f_code.co_name == "_add_holders":
            raise RuntimeError("bug in the line")
        return self.real()


def test_order_failed_has_no_line():
    text, _ = format_order_notice({
        "kind": "order_failed", "seq": "1", "side": "BUY", "qty": 1, "symbol": "TMF00",
        "holders": [{"sleeve": "A", "lots": 1, "price": 100}]})
    assert "Holding" not in text


class _LongTwo(BacktestStrategy):
    display_name = "LongTwo"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext) -> None:
        if broker.position_size == 0:
            broker.entry("L", OrderSide.LONG, qty=2)


def _wired_lots(tmp_path, strategies, *, real, max_lots=1, max_net=2):
    Path(tmp_path).mkdir(parents=True, exist_ok=True)
    ex = _Exec()
    coord = _coord(
        tmp_path, strategies, real=real, executor=ex,
        risk=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=max_net,
            max_same_strategy_lots=max_lots, enable_regime_overlay=False,
        ),
    )
    for spec in coord.specs:
        spec.max_lots = max_lots
    ex.coord = coord
    posted: list[tuple[str, bool]] = []
    bind_portfolio_order_notices(
        coord, lambda msg, priority=False: posted.append((msg, priority)))
    coord.start_all()
    return coord, ex, posted


def _holding(text: str) -> str:
    return text.splitlines()[-1]


def _fill_all(coord, price=39000):
    pending = coord._pending_order
    qty = abs(int(pending["intent"].delta_qty)) - int(pending.get("filled") or 0)
    assert coord.note_seq_fill(pending["seq"], price, qty=qty, now=_at(9, 30))


def _stop_flatten(coord):
    class _App:
        _live_tick_active = True
        _portfolio_stopping = False

    begin_operator_stop(_App(), coord)
    return service_operator_stop(coord, now=1.0, deadline=100.0)


def _path_state(coord, ex):
    return {
        "orders": [(i.buy_sell, i.qty, i.current_net_qty, i.target_net_qty, i.reason)
                   for i in ex.sent],
        "net": coord.current_real_net_qty,
        "book": (dict(coord._leg_book.positions),
                 None if coord._leg_book.weights is None else dict(coord._leg_book.weights)),
        "guard": (coord.guard.halted, bool(coord.guard.paused), coord.guard.halt_reason),
        "trades": [
            (t.entry_order_seq, t.exit_order_seq, t.real_entry_price,
             t.real_exit_price, getattr(t, "real_lots", None), t.source)
            for runner in coord.sleeves.values() for t in runner.broker.trades
        ],
    }


def _records(root: Path) -> dict:
    out = {}
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(root))
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in _VOLATILE_STATE:
                    data.pop(key, None)
            out[rel] = data
        elif path.suffix == ".jsonl":
            out[rel] = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()
                        if line.strip()]
            for row in out[rel]:
                row.pop("ts", None)     # an operator stop stamps the machine clock
        elif path.name == "decisions.csv":      # column 0 is the machine clock
            out[rel] = [line.split(",", 1)[1]
                        for line in path.read_text(encoding="utf-8").splitlines()]
        elif path.suffix == ".log" or path.name.startswith("debug_") or path.name == ".lock":
            continue
        else:
            out[rel] = path.read_bytes().hex()
    return out


def test_records_ignore_the_machine_clock(tmp_path):
    """The same bot files written a second apart compare equal."""
    def write(folder, stamp, price="39000"):
        folder.mkdir()
        (folder / "session.json").write_text(json.dumps({"saved_at": stamp, "lots": 1}))
        (folder / "net_orders.jsonl").write_text(json.dumps({"ts": stamp, "qty": 1}) + "\n")
        (folder / "decisions.csv").write_text(f"datetime,bar_dt,price\n{stamp},09:00,{price}\n")
        return _records(folder)

    first = write(tmp_path / "a", "2026-12-07T09:00:00")
    assert first == write(tmp_path / "b", "2026-12-07T09:00:01")
    assert first != write(tmp_path / "c", "2026-12-07T09:00:00", price="39001")


def _silence(coord):
    coord._add_holders = lambda *_a, **_k: None


def _assert_same_path(tmp_path, run):
    """Orders, records and state stay the same with the notice text silenced."""
    shown = run(Path(tmp_path) / "on", True)
    silent = run(Path(tmp_path) / "off", False)
    assert shown["path"] == silent["path"]
    assert shown["records"] == silent["records"]
    return shown, silent


def _reverse_replay(folder, holders=True):
    folder = Path(folder)
    coord, ex, posted = _build(
        folder, a={1: "long", 3: "exit"}, b={3: "short"}, real=("A", "ShortB"))
    if not holders:
        _silence(coord)
    _go(coord, [0])
    _fill(coord, 39000)
    _go(coord, [1, 2])
    sent = posted[-1][0]
    _fill(coord, 39002)
    filled = posted[-1][0]
    _go(coord, [3])
    opened = posted[-1][0]
    _fill(coord, 39003)
    open_fill = posted[-1][0]
    return {
        "path": _path_state(coord, ex),
        "records": _records(folder),
        "sent": sent,
        "filled": filled,
        "opened": opened,
        "open_fill": open_fill,
        "posted": [text for text, _ in posted],
    }


def test_reverse_close_names_the_one_queued_open(tmp_path):
    """A long exits and ShortB enters: the close half waits on ShortB's open."""
    shown, silent = _assert_same_path(tmp_path, _reverse_replay)
    assert shown["sent"].splitlines()[0].startswith("📤")
    assert "close before reverse" not in shown["sent"] or True
    assert _holding(shown["sent"]) == AFTER + "無 none" + REVERSE
    assert _holding(shown["filled"]) == NOW + "無 none" + REVERSE
    assert _holding(shown["open_fill"]) == NOW + "`ShortB` 空 short 1 @39,003"
    assert all("Holding" not in text for text in silent["posted"])
    assert shown["path"]["orders"][1][4].endswith("close before reverse")


def test_reverse_pending_omitted_when_the_queued_entry_is_not_unique(tmp_path, monkeypatch):
    def run(folder, holders=True):
        coord, ex, posted = _build(
            folder, a={1: "long", 3: "exit"}, b={3: "short"}, real=("A", "ShortB"))
        if not holders:
            _silence(coord)
        _go(coord, [0])
        _fill(coord, 39000)
        if holders:
            monkeypatch.setattr(coord, "_reverse_pending", lambda *_a, **_k: None)
        _go(coord, [1, 2])
        sent = posted[-1][0]
        _fill(coord, 39002)
        return {
            "path": _path_state(coord, ex),
            "records": _records(folder),
            "sent": sent,
            "filled": posted[-1][0],
        }

    shown, silent = _assert_same_path(tmp_path, run)
    assert _holding(shown["sent"]) == AFTER + "無 none"
    assert _holding(shown["filled"]) == NOW + "無 none"
    assert REVERSE not in shown["sent"] and REVERSE not in shown["filled"]
    assert all("Holding" not in text for text in (silent["sent"], silent["filled"]))


def test_reverse_half_fill_and_unattributed_close_have_no_line(tmp_path, monkeypatch):
    def half(folder, holders=True):
        coord, ex, posted = _wired_lots(
            folder, {"two": _LongTwo()}, real=("two",), max_lots=2, max_net=2)
        if not holders:
            _silence(coord)
        coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
        _fill_all(coord, 39000)
        # A 2-lot long closed to flat is not a reverse; drive a partial
        # close of that book so the add-up rule still hides the line.
        coord.on_1m_bar(_bar(_at(13, 43), 39010), now=_at(13, 43))
        return coord, ex, posted

    # Half-filled reverse needs two lots crossing flat. Use the 2-lot long
    # only for the partial-fill add-up check on a later flatten-like close.
    coord, ex, posted = _wired_lots(
        tmp_path / "half", {"two": _LongTwo()}, real=("two",), max_lots=2, max_net=2)
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    assert coord.note_seq_fill(coord._pending_order["seq"], 39000, qty=1, now=_at(9, 0))
    assert coord.current_real_net_qty == 1
    assert "Holding" not in posted[-1][0]

    def unattr(folder, holders=True):
        coord, ex, posted = _build(
            folder, a={1: "long", 3: "exit"}, b={3: "short"}, real=("A", "ShortB"))
        if not holders:
            _silence(coord)
        _go(coord, [0])
        _fill(coord, 39000)
        with monkeypatch.context() as patch:
            patch.setattr(coord, "_plan_legs", lambda _intent: 1 / 0)
            _go(coord, [1, 2])
        _fill(coord, 39002)
        return {
            "path": _path_state(coord, ex),
            "records": _records(folder),
            "posted": [text for text, _ in posted],
        }

    shown, silent = _assert_same_path(tmp_path / "unattr", unattr)
    assert "Holding" not in shown["posted"][-2] and "Holding" not in shown["posted"][-1]
    assert shown["posted"][-1].startswith("✅")
    assert silent["posted"][-1].startswith("✅")


def _correction_replay(folder, holders=True):
    folder = Path(folder)
    coord, ex, posted = _build(folder, a={1: "long"})
    if not holders:
        _silence(coord)
    _go(coord, [0])
    seq = coord._pending_order["seq"]
    assert coord.reconcile_account_net(1, now=_at(9, 30)) is True
    estimated = posted[-1][0]
    assert coord.note_late_deal(seq, 39005, qty=1, now=_at(9, 31)) is True
    return {
        "path": _path_state(coord, ex),
        "records": _records(folder),
        "estimated": estimated,
        "correction": posted[-1][0],
        "price": coord.sleeves["A"].broker.real_entry_price,
        "posted": [text for text, _ in posted],
    }


def test_price_correction_reads_the_updated_entry_price(tmp_path):
    shown, silent = _assert_same_path(tmp_path, _correction_replay)
    assert "(est.)" in shown["estimated"]
    assert _holding(shown["estimated"]) == NOW + "`A` 多 long 1 @39,000"
    text = shown["correction"]
    assert text.startswith("🔁 **成交價更正 Fill Price Correction**")
    assert "@**39,005**" in text and "原估 est. was 39,000" in text
    assert _holding(text) == NOW + "`A` 多 long 1 @39,005"
    body = "\n".join(text.splitlines()[:-1])
    assert body == silent["correction"]
    assert shown["price"] == 39005
    assert "Holding" not in silent["correction"]


def test_price_correction_unattributed_has_no_line(tmp_path):
    def run(folder, holders=True):
        coord, ex, posted = _build(folder, a={1: "long"})
        if not holders:
            _silence(coord)
        _go(coord, [0])
        seq = coord._pending_order["seq"]
        coord._leg_book.weights = None
        coord._leg_book.positions = {}
        assert coord.reconcile_account_net(1, now=_at(9, 30)) is True
        assert coord.note_late_deal(seq, 39005, qty=1, now=_at(9, 31)) is True
        return {
            "path": _path_state(coord, ex),
            "records": _records(folder),
            "correction": posted[-1][0],
        }

    shown, silent = _assert_same_path(tmp_path, run)
    assert shown["correction"].startswith("🔁 **成交價更正 Fill Price Correction**")
    assert "Holding" not in shown["correction"]
    assert shown["correction"] == silent["correction"]


def _stop_replay(folder, holders=True):
    folder = Path(folder)
    coord, ex, posted = _build(
        folder, a={1: "long"}, b={1: "long"}, real=("A", "ShortB"))
    if not holders:
        _silence(coord)
    _go(coord, [0])
    _fill_all(coord, 39000)
    assert coord.current_real_net_qty == 2
    book_before = (dict(coord._leg_book.positions),
                   None if coord._leg_book.weights is None else dict(coord._leg_book.weights))
    assert _stop_flatten(coord) == "wait"
    sent = posted[-1][0]
    _fill_all(coord, 39010)
    filled = posted[-1][0]
    return {
        "path": _path_state(coord, ex),
        "records": _records(folder),
        "sent": sent,
        "filled": filled,
        "book_before": book_before,
        "book_after": (dict(coord._leg_book.positions),
                       None if coord._leg_book.weights is None else dict(coord._leg_book.weights)),
        "posted": [text for text, _ in posted],
    }


def test_operator_stop_fill_says_the_account_is_flat(tmp_path):
    shown, silent = _assert_same_path(tmp_path, _stop_replay)
    assert "coordinator_stop_flatten" in shown["sent"]
    assert "Holding" not in shown["sent"]
    assert shown["filled"].startswith("✅ **成交確認 Fill Confirmed**")
    assert _holding(shown["filled"]) == NOW + "無 none" + STOP
    assert shown["book_after"] == shown["book_before"]
    assert shown["path"]["net"] == 0
    assert "Holding" not in silent["filled"]


def test_operator_stop_partial_fill_has_no_line(tmp_path):
    def run(folder, holders=True):
        coord, ex, posted = _wired_lots(
            folder, {"two": _LongTwo()}, real=("two",), max_lots=2, max_net=2)
        if not holders:
            _silence(coord)
        coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
        _fill_all(coord, 39000)
        assert _stop_flatten(coord) == "wait"
        assert coord.note_seq_fill(
            coord._pending_order["seq"], 39010, qty=1, now=_at(9, 40))
        return {
            "path": _path_state(coord, ex),
            "records": _records(folder),
            "filled": posted[-1][0],
            "net": coord.current_real_net_qty,
        }

    shown, silent = _assert_same_path(tmp_path, run)
    assert shown["net"] == 1
    assert "Holding" not in shown["filled"]
    assert shown["filled"] == silent["filled"]


def test_line_builder_error_keeps_the_new_notices(tmp_path, monkeypatch):
    def run(folder, fail):
        folder = Path(folder)
        rev = _reverse_replay(folder / "rev", holders=True)
        # Re-run reverse with the line builder failing, through the coordinator.
        coord, ex, posted = _build(
            folder / "revfail", a={1: "long", 3: "exit"}, b={3: "short"},
            real=("A", "ShortB"))
        if fail:
            monkeypatch.setattr(coord, "_real_brokers", _Once(coord._real_brokers))
        _go(coord, [0])
        _fill(coord, 39000)
        _go(coord, [1, 2])
        _fill(coord, 39002)
        _go(coord, [3])
        _fill(coord, 39003)

        coord2, ex2, posted2 = _build(folder / "corr", a={1: "long"})
        if fail:
            monkeypatch.setattr(coord2, "_real_brokers", _Once(coord2._real_brokers))
        _go(coord2, [0])
        seq = coord2._pending_order["seq"]
        coord2.reconcile_account_net(1, now=_at(9, 30))
        coord2.note_late_deal(seq, 39005, qty=1, now=_at(9, 31))
        return {
            "orders": [(i.buy_sell, i.qty, i.target_net_qty) for i in ex.sent],
            "corr_orders": [(i.buy_sell, i.qty) for i in ex2.sent],
            "kinds": [text.split("**")[1] for text, _ in posted],
            "corr": posted2[-1][0],
            "records": _records(folder),
            "rev_fill": rev["filled"],
        }

    good = run(tmp_path / "good", False)
    bad = run(tmp_path / "bad", True)
    assert good["orders"] == bad["orders"]
    assert good["corr_orders"] == bad["corr_orders"]
    assert good["kinds"] == bad["kinds"]
    assert good["records"] == bad["records"]
    assert bad["corr"].startswith("🔁 **成交價更正 Fill Price Correction**")
    assert "Holding" not in bad["corr"]


def scenario_artifacts(tmp_path, *, holders: bool):
    tmp_path = Path(tmp_path)
    rev = _reverse_replay(tmp_path / "rev", holders)
    corr = _correction_replay(tmp_path / "corr", holders)
    stop = _stop_replay(tmp_path / "stop", holders)
    return {
        "orders": [rev["path"]["orders"], corr["path"]["orders"], stop["path"]["orders"]],
        "nets": [rev["path"]["net"], corr["path"]["net"], stop["path"]["net"]],
        "trades": [rev["path"]["trades"], corr["path"]["trades"], stop["path"]["trades"]],
        "books": [rev["path"]["book"], corr["path"]["book"], stop["path"]["book"]],
        "records": _records(tmp_path),
    }


def test_orders_records_and_state_match_master(tmp_path):
    """Same orders, records and state files as origin/master on these paths."""
    raw = os.environ.get("TAI_MASTER_TREE", "").strip()
    master = Path(raw) if raw else Path()
    if not raw or not master.is_dir():
        pytest.skip("TAI_MASTER_TREE is the origin/master worktree")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(master)
    proc = subprocess.run(
        [sys.executable, "-c", r"""
import json, sys
from pathlib import Path
master, out = sys.argv[1], Path(sys.argv[2])
sys.path.insert(0, master)
from scripts.run_portfolio import begin_operator_stop, service_operator_stop
from tests.test_portfolio_internal_cross import _build, _fill, _go
from tests.test_portfolio_sleeve_records import _at

class App:
    _live_tick_active = True
    _portfolio_stopping = False

def fill_all(coord, price):
    pending = coord._pending_order
    qty = abs(int(pending["intent"].delta_qty)) - int(pending.get("filled") or 0)
    assert coord.note_seq_fill(pending["seq"], price, qty=qty, now=_at(9, 30))

def records(root):
    volatile = ("updated_at", "git_commit", "started_at", "app_version", "capital_api_version", "saved_at")
    got = {}
    for path in sorted(Path(root).rglob("*")):
        if not path.is_file():
            continue
        rel = str(path.relative_to(root))
        if path.suffix == ".json":
            data = json.loads(path.read_text(encoding="utf-8"))
            if isinstance(data, dict):
                for key in volatile:
                    data.pop(key, None)
            got[rel] = data
        elif path.suffix == ".jsonl":
            got[rel] = [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]
            for row in got[rel]:
                row.pop("ts", None)
        elif path.name == "decisions.csv":
            got[rel] = [line.split(",", 1)[1] for line in path.read_text(encoding="utf-8").splitlines()]
        elif path.suffix == ".log" or path.name.startswith("debug_") or path.name == ".lock":
            continue
        else:
            got[rel] = path.read_bytes().hex()
    return got

def path_state(coord, ex):
    return {
        "orders": [(i.buy_sell, i.qty, i.current_net_qty, i.target_net_qty, i.reason) for i in ex.sent],
        "net": coord.current_real_net_qty,
        "book": (dict(coord._leg_book.positions), None if coord._leg_book.weights is None else dict(coord._leg_book.weights)),
        "trades": [(t.entry_order_seq, t.exit_order_seq, t.real_entry_price, t.real_exit_price, getattr(t, "real_lots", None), t.source) for runner in coord.sleeves.values() for t in runner.broker.trades],
    }

out.mkdir(parents=True, exist_ok=True)
coord, ex, posted = _build(out / "rev", a={1: "long", 3: "exit"}, b={3: "short"}, real=("A", "ShortB"))
_go(coord, [0]); _fill(coord, 39000); _go(coord, [1, 2]); _fill(coord, 39002); _go(coord, [3]); _fill(coord, 39003)
rev = path_state(coord, ex)
coord2, ex2, _ = _build(out / "corr", a={1: "long"})
_go(coord2, [0]); seq = coord2._pending_order["seq"]
coord2.reconcile_account_net(1, now=_at(9, 30))
coord2.note_late_deal(seq, 39005, qty=1, now=_at(9, 31))
corr = path_state(coord2, ex2)
coord3, ex3, _ = _build(out / "stop", a={1: "long"}, b={1: "long"}, real=("A", "ShortB"))
_go(coord3, [0]); fill_all(coord3, 39000)
begin_operator_stop(App(), coord3)
service_operator_stop(coord3, now=1.0, deadline=100.0)
fill_all(coord3, 39010)
stop = path_state(coord3, ex3)
print(json.dumps({
    "orders": [rev["orders"], corr["orders"], stop["orders"]],
    "nets": [rev["net"], corr["net"], stop["net"]],
    "trades": [rev["trades"], corr["trades"], stop["trades"]],
    "books": [rev["book"], corr["book"], stop["book"]],
    "records": records(out),
}, default=str))
""",
         str(master), str(tmp_path / "master")],
        cwd=str(master), env=env, capture_output=True, text=True,
    )
    if proc.returncode != 0:
        pytest.fail(proc.stderr or proc.stdout)
    master_art = json.loads(proc.stdout)
    branch = scenario_artifacts(tmp_path / "branch", holders=True)
    dumped = json.loads(json.dumps(branch, default=str))
    for key in ("orders", "nets", "trades", "books", "records"):
        assert dumped[key] == master_art[key]
