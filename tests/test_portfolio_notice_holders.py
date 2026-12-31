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
PENDING = "待成交 pending: "
_VOLATILE_STATE = ("updated_at", "git_commit", "started_at", "app_version",
                   "capital_api_version")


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


class _FlipToLong(BacktestStrategy):
    """Short on the first bar, then reverse to long on the next."""

    display_name = "FlipToLong"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.n = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext) -> None:
        self.n += 1
        if self.n == 1 and broker.position_size == 0:
            broker.entry("S", OrderSide.SHORT, qty=1)
        elif self.n == 2 and broker.position_size > 0:
            broker.close("S", tag="rev")
            broker.entry("L", OrderSide.LONG, qty=1)


class _FlipTwoToShort(BacktestStrategy):
    """Two lots long, then reverse to two lots short."""

    display_name = "FlipTwoToShort"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.n = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext) -> None:
        self.n += 1
        if self.n == 1 and broker.position_size == 0:
            broker.entry("L", OrderSide.LONG, qty=2)
        elif self.n == 2 and broker.position_size > 0:
            broker.close("L", tag="rev")
            broker.entry("S", OrderSide.SHORT, qty=2)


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


def _stop_flatten(coord):
    class _App:
        _live_tick_active = True
        _portfolio_stopping = False

    begin_operator_stop(_App(), coord)
    return service_operator_stop(coord, now=1.0, deadline=100.0)


def test_mid_reverse_minute_shows_the_pending_open(tmp_path):
    """After the close half, the account is flat and the new open is waiting."""
    coord, ex, posted = _wired(tmp_path, {"flip": _FlipToLong()}, real=("flip",))
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    _fill(coord, 39000)
    coord.on_1m_bar(_bar(_at(9, 1), 39001), now=_at(9, 1))
    assert coord._pending_order["intent"].reason.endswith("close before reverse")
    pending = PENDING + "`flip` 多 long 1"
    assert _holding(posted[-1][0]) == AFTER + "無 none · " + pending
    _fill(coord, 39001)
    assert coord.current_real_net_qty == 0 and coord._pending_order is None
    assert _holding(posted[-1][0]) == NOW + "無 none · " + pending
    coord.on_1m_bar(_bar(_at(9, 2), 39002), now=_at(9, 2))
    assert _holding(posted[-1][0]) == AFTER + "`flip` 多 long 1"
    _fill(coord, 39002)
    assert _holding(posted[-1][0]) == NOW + "`flip` 多 long 1 @39,002"
    assert len(ex.sent) == 3


def test_mid_reverse_pending_omitted_when_the_plan_is_ambiguous(tmp_path, monkeypatch):
    coord, _, posted = _wired(tmp_path, {"flip": _FlipToLong()}, real=("flip",))
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    _fill(coord, 39000)
    real_add = coord._add_holders

    def _clear_plan(payload, net):
        coord._last_plan = None
        return real_add(payload, net)

    monkeypatch.setattr(coord, "_add_holders", _clear_plan)
    coord.on_1m_bar(_bar(_at(9, 1), 39001), now=_at(9, 1))
    assert _holding(posted[-1][0]) == AFTER + "無 none"
    _fill(coord, 39001)
    assert _holding(posted[-1][0]) == NOW + "無 none"
    assert PENDING not in posted[-1][0] and PENDING not in posted[-2][0]


def test_mid_reverse_half_fill_and_unattributed_close_have_no_line(tmp_path, monkeypatch):
    coord, ex, posted = _wired_lots(
        tmp_path / "half", {"flip": _FlipTwoToShort()}, real=("flip",),
        max_lots=2, max_net=2)
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    assert coord._pending_order["intent"].qty == 2
    coord.note_seq_fill(coord._pending_order["seq"], 39000, qty=2, now=_at(9, 0))
    coord.on_1m_bar(_bar(_at(9, 1), 39001), now=_at(9, 1))
    assert coord._pending_order["intent"].reason.endswith("close before reverse")
    assert coord._pending_order["intent"].qty == 2
    assert coord.note_seq_fill(coord._pending_order["seq"], 39001, qty=1, now=_at(9, 1))
    assert coord.current_real_net_qty == 1
    assert "Holding" not in posted[-1][0]

    coord, _, posted = _wired(tmp_path / "unattr", {"flip": _FlipToLong()}, real=("flip",))
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    _fill(coord, 39000)
    with monkeypatch.context() as patch:
        patch.setattr(coord, "_plan_legs", lambda _intent: 1 / 0)
        coord.on_1m_bar(_bar(_at(9, 1), 39001), now=_at(9, 1))
    _fill(coord, 39001)
    assert "Holding" not in posted[-2][0] and "Holding" not in posted[-1][0]


def test_price_correction_refreshes_the_holding_price(tmp_path):
    coord, ex, posted = _build(tmp_path, a={1: "long"})
    _go(coord, [0])
    seq = coord._pending_order["seq"]
    assert coord.reconcile_account_net(1, now=_at(9, 30)) is True
    assert _holding(posted[-1][0]) == NOW + "`A` 多 long 1 @39,000"
    assert "(est.)" in posted[-1][0]
    assert coord.note_late_deal(seq, 39050, qty=1, now=_at(9, 31)) is True
    text = posted[-1][0]
    assert text.startswith("🔁 **成交價更正 Fill Price Correction**")
    assert "@**39,050**" in text and "原估 est. was 39,000" in text
    assert _holding(text) == NOW + "`A` 多 long 1 @39,050"
    assert coord.sleeves["A"].broker.real_entry_price == 39050
    assert len(ex.sent) == 1


def test_price_correction_half_fill_and_unattributed_have_no_line(tmp_path):
    coord, _, posted = _wired_lots(
        tmp_path / "half", {"two": _LongTwo()}, real=("two",), max_lots=2, max_net=2)
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, 39000, qty=1, now=_at(9, 0))
    assert coord.current_real_net_qty == 1
    assert "Holding" not in posted[-1][0]
    assert coord.note_late_deal(seq, 39050, qty=1, now=_at(9, 1)) is False

    coord, _, posted = _build(tmp_path / "unattr", a={1: "long"})
    _go(coord, [0])
    seq = coord._pending_order["seq"]
    coord._leg_book.weights = None
    coord._leg_book.positions = {}
    assert coord.reconcile_account_net(1, now=_at(9, 30)) is True
    assert "Holding" not in posted[-1][0]
    assert coord.note_late_deal(seq, 39050, qty=1, now=_at(9, 31)) is True
    assert posted[-1][0].startswith("🔁 **成交價更正 Fill Price Correction**")
    assert "Holding" not in posted[-1][0]


def test_operator_stop_flatten_notice_shows_none_after(tmp_path):
    coord, ex, posted = _build(tmp_path, a={1: "long"})
    _go(coord, [0])
    _fill(coord, 39000)
    assert _stop_flatten(coord) == "wait"
    sent = posted[-1][0]
    assert "coordinator_stop_flatten" in sent
    assert _holding(sent) == AFTER + "無 none"
    _fill(coord, 39010)
    filled = posted[-1][0]
    assert filled.startswith("✅ **成交確認 Fill Confirmed**")
    assert _holding(filled) == NOW + "無 none"
    assert coord.current_real_net_qty == 0
    assert len(ex.sent) == 2


def test_operator_stop_half_fill_and_unattributed_have_no_line(tmp_path):
    coord, _, posted = _wired_lots(
        tmp_path / "half", {"two": _LongTwo()}, real=("two",), max_lots=2, max_net=2)
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    coord.note_seq_fill(coord._pending_order["seq"], 39000, qty=2, now=_at(9, 0))
    assert coord.current_real_net_qty == 2
    assert _stop_flatten(coord) == "wait"
    assert coord._pending_order["intent"].qty == 2
    assert coord.note_seq_fill(coord._pending_order["seq"], 39010, qty=1, now=_at(9, 40))
    assert coord.current_real_net_qty == 1
    assert "Holding" not in posted[-1][0]

    coord, _, posted = _build(tmp_path / "unattr", a={1: "long"})
    _go(coord, [0])
    _fill(coord, 39000)
    coord._leg_book.weights = None
    coord._leg_book.positions = {"A": 2}
    assert _stop_flatten(coord) == "wait"
    assert "coordinator_stop_flatten" in posted[-1][0]
    assert "Holding" not in posted[-1][0]
    _fill(coord, 39010)
    assert "Holding" not in posted[-1][0]


def test_line_builder_error_keeps_reverse_correction_and_stop_notices(
        tmp_path, monkeypatch):
    def _run(folder, fail):
        folder = Path(folder)
        coord, ex, posted = _wired(folder / "rev", {"flip": _FlipToLong()}, real=("flip",))
        if fail:
            monkeypatch.setattr(coord, "_real_brokers", _Once(coord._real_brokers))
        coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
        _fill(coord, 39000)
        coord.on_1m_bar(_bar(_at(9, 1), 39001), now=_at(9, 1))
        _fill(coord, 39001)
        coord.on_1m_bar(_bar(_at(9, 2), 39002), now=_at(9, 2))
        _fill(coord, 39002)

        coord2, ex2, posted2 = _build(folder / "corr", a={1: "long"})
        if fail:
            monkeypatch.setattr(coord2, "_real_brokers", _Once(coord2._real_brokers))
        _go(coord2, [0])
        seq = coord2._pending_order["seq"]
        coord2.reconcile_account_net(1, now=_at(9, 30))
        coord2.note_late_deal(seq, 39050, qty=1, now=_at(9, 31))

        coord3, ex3, posted3 = _build(folder / "stop", a={1: "long"})
        if fail:
            monkeypatch.setattr(coord3, "_real_brokers", _Once(coord3._real_brokers))
        _go(coord3, [0])
        _fill(coord3, 39000)
        _stop_flatten(coord3)
        _fill(coord3, 39010)
        return {
            "orders": [
                [(i.buy_sell, i.qty, i.target_net_qty) for i in group]
                for group in (ex.sent, ex2.sent, ex3.sent)
            ],
            "nets": [coord.current_real_net_qty, coord2.current_real_net_qty,
                     coord3.current_real_net_qty],
            "kinds": [
                [text.split("**")[1] for text, _ in group]
                for group in (posted, posted2, posted3)
            ],
            "holding": [
                next(text for text, _ in posted if "close before reverse" in text
                     or "帳戶平倉 account close" in text),
                posted2[-1][0], posted3[-1][0], posted3[-2][0],
            ],
            "records": _records(folder),
        }

    good = _run(tmp_path / "good", False)
    bad = _run(tmp_path / "bad", True)
    assert good["orders"] == bad["orders"]
    assert good["nets"] == bad["nets"]
    assert good["kinds"] == bad["kinds"]
    assert good["records"] == bad["records"]
    assert PENDING in good["holding"][0]
    assert good["holding"][1].startswith("🔁 **成交價更正 Fill Price Correction**")
    assert "Holding" in good["holding"][1]
    assert "coordinator_stop_flatten" in good["holding"][3]
    assert "Holding" in good["holding"][2] and "Holding" in good["holding"][3]
    assert all("Holding" not in text for text in bad["holding"])
    assert bad["holding"][1].startswith("🔁 **成交價更正 Fill Price Correction**")
    assert any("Fill Price Correction" in k for k in good["kinds"][1])
    assert any("Fill Confirmed" in k for k in good["kinds"][2])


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
        elif path.suffix == ".log" or path.name.startswith("debug_") or path.name == ".lock":
            continue
        else:
            out[rel] = path.read_bytes().hex()
    return out


def scenario_artifacts(tmp_path, *, holders: bool):
    """Orders, records and state files for reverse, correction and STOP."""
    tmp_path = Path(tmp_path)
    tmp_path.mkdir(parents=True, exist_ok=True)

    def _maybe_silence(coord):
        if not holders and hasattr(coord, "_add_holders"):
            coord._add_holders = lambda *_a, **_k: None

    coord, ex, posted = _wired(tmp_path / "rev", {"flip": _FlipToLong()}, real=("flip",))
    _maybe_silence(coord)
    coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0))
    _fill(coord, 39000)
    coord.on_1m_bar(_bar(_at(9, 1), 39001), now=_at(9, 1))
    _fill(coord, 39001)
    coord.on_1m_bar(_bar(_at(9, 2), 39002), now=_at(9, 2))
    _fill(coord, 39002)

    coord2, ex2, _posted2 = _build(tmp_path / "corr", a={1: "long"})
    _maybe_silence(coord2)
    _go(coord2, [0])
    seq = coord2._pending_order["seq"]
    coord2.reconcile_account_net(1, now=_at(9, 30))
    coord2.note_late_deal(seq, 39050, qty=1, now=_at(9, 31))

    coord3, ex3, _posted3 = _build(tmp_path / "stop", a={1: "long"})
    _maybe_silence(coord3)
    _go(coord3, [0])
    _fill(coord3, 39000)
    _stop_flatten(coord3)
    _fill(coord3, 39010)

    return {
        "orders": [
            [(i.buy_sell, i.qty, i.current_net_qty, i.target_net_qty, i.reason)
             for i in group]
            for group in (ex.sent, ex2.sent, ex3.sent)
        ],
        "nets": [coord.current_real_net_qty, coord2.current_real_net_qty,
                 coord3.current_real_net_qty],
        "trades": [
            [(t.entry_order_seq, t.exit_order_seq, t.real_entry_price,
              t.real_exit_price, getattr(t, "real_lots", None), t.source)
             for runner in c.sleeves.values() for t in runner.broker.trades]
            for c in (coord, coord2, coord3)
        ],
        "books": [
            (dict(c._leg_book.positions),
             None if c._leg_book.weights is None else dict(c._leg_book.weights),
             c.guard.halted, bool(c.guard.paused), c.guard.halt_reason)
            for c in (coord, coord2, coord3)
        ],
        "records": _records(tmp_path),
        "holding": sum("Holding" in text for text, _ in posted),
    }


def test_orders_records_and_state_match_without_the_holding_line(tmp_path):
    """Notice text only: orders, records and state files stay the same."""
    with_line = scenario_artifacts(tmp_path / "on", holders=True)
    silent = scenario_artifacts(tmp_path / "off", holders=False)
    for key in ("orders", "nets", "trades", "books", "records"):
        assert with_line[key] == silent[key]
    assert with_line["holding"] > 0
    assert silent["holding"] == 0


def test_orders_records_and_state_match_master(tmp_path):
    """Same orders, records and state files as origin/master on these paths."""
    raw = os.environ.get("TAI_MASTER_TREE", "").strip()
    master = Path(raw) if raw else Path()
    if not raw or not master.is_dir():
        pytest.skip("TAI_MASTER_TREE is the origin/master worktree")
    env = os.environ.copy()
    env["PYTHONPATH"] = str(master)
    # Master's tree has no scenario_artifacts helper. Drive the same
    # reverse / correction / STOP path with helpers master already has.
    proc = subprocess.run(
        [sys.executable, "-c", r"""
import json, sys
from pathlib import Path
master, out = sys.argv[1], Path(sys.argv[2])
sys.path.insert(0, master)
from scripts.run_portfolio import begin_operator_stop, bind_portfolio_order_notices, service_operator_stop
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from tests.test_portfolio_discord_parity import _wired
from tests.test_portfolio_internal_cross import _build, _fill, _go
from tests.test_portfolio_sleeve_records import _at, _bar

class _FlipToLong(BacktestStrategy):
    display_name = "FlipToLong"
    kline_type = 0
    kline_minute = 1
    def __init__(self):
        self.n = 0
    def required_bars(self):
        return 1
    def on_bar(self, bar, data_store, broker: BrokerContext):
        self.n += 1
        if self.n == 1 and broker.position_size == 0:
            broker.entry("S", OrderSide.SHORT, qty=1)
        elif self.n == 2 and broker.position_size > 0:
            broker.close("S", tag="rev")
            broker.entry("L", OrderSide.LONG, qty=1)

class App:
    _live_tick_active = True
    _portfolio_stopping = False

def records(root):
    volatile = ("updated_at", "git_commit", "started_at", "app_version", "capital_api_version")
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
        elif path.suffix == ".log" or path.name.startswith("debug_") or path.name == ".lock":
            continue
        else:
            got[rel] = path.read_bytes().hex()
    return got

out.mkdir(parents=True, exist_ok=True)
coord, ex, posted = _wired(out / "rev", {"flip": _FlipToLong()}, real=("flip",))
coord.on_1m_bar(_bar(_at(9, 0), 39000), now=_at(9, 0)); _fill(coord, 39000)
coord.on_1m_bar(_bar(_at(9, 1), 39001), now=_at(9, 1)); _fill(coord, 39001)
coord.on_1m_bar(_bar(_at(9, 2), 39002), now=_at(9, 2)); _fill(coord, 39002)
coord2, ex2, _ = _build(out / "corr", a={1: "long"})
_go(coord2, [0]); seq = coord2._pending_order["seq"]
coord2.reconcile_account_net(1, now=_at(9, 30))
coord2.note_late_deal(seq, 39050, qty=1, now=_at(9, 31))
coord3, ex3, _ = _build(out / "stop", a={1: "long"})
_go(coord3, [0]); _fill(coord3, 39000)
begin_operator_stop(App(), coord3)
service_operator_stop(coord3, now=1.0, deadline=100.0)
_fill(coord3, 39010)
art = {
    "orders": [[(i.buy_sell, i.qty, i.current_net_qty, i.target_net_qty, i.reason) for i in g] for g in (ex.sent, ex2.sent, ex3.sent)],
    "nets": [coord.current_real_net_qty, coord2.current_real_net_qty, coord3.current_real_net_qty],
    "trades": [[(t.entry_order_seq, t.exit_order_seq, t.real_entry_price, t.real_exit_price, getattr(t, "real_lots", None), t.source) for r in c.sleeves.values() for t in r.broker.trades] for c in (coord, coord2, coord3)],
    "books": [(dict(c._leg_book.positions), None if c._leg_book.weights is None else dict(c._leg_book.weights), c.guard.halted, bool(c.guard.paused), c.guard.halt_reason) for c in (coord, coord2, coord3)],
    "records": records(out),
}
print(json.dumps(art, default=str))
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
