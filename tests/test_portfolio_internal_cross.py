"""Two real sleeves that offset each other are announced on Discord.

One sleeve closes a short while another opens one on the same bar: the net
target does not move, so no order is sent. Order notices follow orders, so
neither sleeve was announced, and the second one's exit later appeared
without an entry.

Real ``LiveRunner`` sleeves, the real coordinator and the real notice text.
"""

from __future__ import annotations

from dataclasses import replace

import pytest

import src.portfolio.coordinator as coordinator
from scripts.run_portfolio import bind_portfolio_order_notices
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.portfolio.sleeve_fills import LegBook, moves_between
from tests.test_portfolio_discord_parity import _wired
from tests.test_portfolio_sleeve_records import _at, _bar, _coord, _recorder


class _Plan(BacktestStrategy):
    """Acts on its n-th bar: ``{1: "short", 3: "exit"}``."""

    kline_type = 0
    kline_minute = 1

    def __init__(self, plan=None):
        self.plan, self.n = dict(plan or {}), 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext) -> None:
        self.n += 1
        act = self.plan.get(self.n, "")
        if act == "exit" and broker.position_size > 0:
            broker.close("T", tag="X")
        elif act in ("long", "short"):
            broker.entry("T", OrderSide.LONG if act == "long" else OrderSide.SHORT, qty=1)


class LongA(_Plan):
    pass


class ShortB(_Plan):
    pass


class ShortC(_Plan):
    pass


ALL = ("A", "ShortB", "C")
TITLE = "策略轉手 Internal Cross"


def _build(tmp_path, a=None, b=None, c=None, real=ALL, **kw):
    # "A" and "C" differ from their class names, "ShortB" does not.
    return _wired(tmp_path, {"A": LongA(a), "ShortB": ShortB(b), "C": ShortC(c)}, real=real, **kw)


def _go(coord, minutes, price=39000):
    for m in minutes:
        coord.on_1m_bar(_bar(_at(9, m), price + m), now=_at(9, m))


def _fill(coord, price=39000):
    assert coord.note_seq_fill(coord._pending_order["seq"], price, qty=1, now=_at(9, 30))


def _crosses(posted):
    return [text for text, _ in posted if TITLE in text]


def _moves(text):
    """The sleeve rows, without the line that lists who holds what."""
    return "\n".join(line for line in text.splitlines() if line.startswith("•"))


def test_one_sleeve_leaves_while_another_enters(tmp_path):
    coord, ex, posted = _build(tmp_path, b={3: "short"}, c={1: "short", 3: "exit"})
    _go(coord, [0])
    _fill(coord)
    _go(coord, [1])
    before = len(posted)
    _go(coord, [2, 3, 4, 5])

    assert len(ex.sent) == 1                       # C's entry only
    assert len(posted) == before + 1               # told once, then quiet
    text, priority = posted[-1]
    assert priority is True
    assert text.splitlines() == [
        f"🔄 **{TITLE}** (沒有另外送單 no separate order)",
        "• `C` (ShortC) 出場 exit | 方向: **BUY** | 數量 Qty: 1 | 模擬價: 39,002",
        "• `ShortB` 進場 entry | 方向: **SELL** | 數量 Qty: 1 | 模擬價: 39,002",
        "商品: `TMF00` | 淨部位 Net: -1 → -1 | 帳上轉手價 Booked at: 39,000",
        "目前持有 Holding now: `ShortB` 空 short 1 @39,000",
    ]


def test_a_pair_that_never_needs_an_order_is_told_twice(tmp_path):
    """Long and short from flat, both closed at the session end."""
    coord, ex, posted = _build(tmp_path, a={1: "long"}, c={1: "short"})
    _go(coord, [0, 1])
    coord.on_1m_bar(_bar(_at(13, 43), 39100), now=_at(13, 43))
    coord.on_streaming_poll(now=_at(13, 43))
    assert ex.sent == []
    entry, leave = _crosses(posted)
    assert len(posted) == 2
    assert entry.count("進場 entry") == 2 and leave.count("出場 exit") == 2
    assert "Net: +0 → +0\n" in entry and "Net: +0 → +0\n" in leave
    assert entry.endswith("目前持有 Holding now: `A` 多 long 1 · `C` 空 short 1")
    assert leave.endswith("目前持有 Holding now: 無 none")


def test_an_order_that_leaves_a_sleeve_out(tmp_path):
    """A and C leave, B enters: the SELL 1 names A and B. C is told too."""
    coord, ex, posted = _build(
        tmp_path, a={1: "long", 3: "exit"}, b={3: "short"}, c={1: "short", 3: "exit"})
    _go(coord, [0, 1])
    before = len(posted)
    _go(coord, [2])
    assert [(i.buy_sell, i.qty) for i in ex.sent] == [("SELL", 1)]
    sent, cross = [text for text, _ in posted[before:]]
    assert "`A`" in sent and "`ShortB`" in sent and "`C`" not in sent
    assert "`C` (ShortC) 出場 exit" in _moves(cross)
    assert "`A`" not in _moves(cross) and "`ShortB`" not in _moves(cross)
    assert cross.endswith("成交後持有 Holding after: `ShortB` 空 short 1")
    assert f"委託編號: `{coord._pending_order['seq']}`" in cross
    assert cross.count("Net: +0 → -1") == 1


def test_a_cross_behind_a_pending_order_waits_for_its_fill(tmp_path):
    coord, ex, posted = _build(tmp_path, a={2: "long"}, b={1: "short"}, c={2: "short"})
    _go(coord, [0, 1, 2])                          # B's order is still unfilled
    assert _crosses(posted) == []
    _fill(coord)
    _go(coord, [3, 4, 5])
    assert len(ex.sent) == 1
    (cross,) = _crosses(posted)
    assert "`A`" in _moves(cross) and "`C`" in _moves(cross) and "`ShortB`" not in _moves(cross)


def test_a_sleeve_alone_gets_no_cross(tmp_path):
    coord, _, posted = _build(tmp_path, c={1: "short", 3: "exit"})
    for m in range(5):
        _go(coord, [m])
        if coord._pending_order is not None:
            _fill(coord)
    assert len(posted) == 4 and _crosses(posted) == []   # sent and filled, twice


@pytest.mark.parametrize("case", ["paper sleeve", "paper portfolio", "history replay"])
def test_nothing_is_told_when_nothing_real_moved(tmp_path, case):
    coord, ex, posted = _build(
        tmp_path, a={1: "long"}, c={1: "short"}, real=("A",) if case == "paper sleeve" else ALL)
    if case == "paper portfolio":
        coord.execution_mode = "paper"
    if case == "history replay":
        coord.set_suppress_strategy(True)
    _go(coord, [0, 1, 2])
    assert _crosses(posted) == []


def test_a_restored_position_is_not_told_as_new(tmp_path):
    coord, _, posted = _build(tmp_path, a={1: "long"}, c={1: "short"})
    _go(coord, [0, 1])
    assert len(_crosses(posted)) == 1
    coord.stop_all(keep_position=True, now=_at(9, 2))
    again: list = []
    fresh = _coord(tmp_path, {"A": LongA(), "ShortB": ShortB(), "C": ShortC()},
                   real=ALL, executor=_recorder([]))
    bind_portfolio_order_notices(fresh, lambda text, priority=False: again.append((text, priority)))
    assert fresh.start_all(broker_net_qty=0, oi_known=True, now=_at(9, 3)) == "resumed"
    _go(fresh, [5, 6, 7])
    assert again == []


def test_a_sleeve_that_the_lot_cap_keeps_out_is_no_cross(tmp_path):
    coord, ex, posted = _build(tmp_path, b={3: "short", 6: "exit"}, c={1: "short"})
    coord.risk_cfg = replace(coord.risk_cfg, max_net_lots=1)
    _go(coord, [0])
    _fill(coord)
    _go(coord, range(1, 8))
    assert len(ex.sent) == 1 and coord.current_real_net_qty == -1
    assert _crosses(posted) == []


def test_an_order_that_was_not_attributed_is_not_called_a_cross(tmp_path, monkeypatch):
    """The order went out, but its sleeve could not be recorded."""
    coord, ex, posted = _build(tmp_path, c={1: "short"})
    with monkeypatch.context() as patch:
        patch.setattr(coord, "_plan_legs", lambda _intent: 1 / 0)
        _go(coord, [0])
    _fill(coord)
    _go(coord, [1, 2])
    assert len(ex.sent) == 1 and coord.current_real_net_qty == -1
    assert _crosses(posted) == []


@pytest.mark.parametrize("broken", ["helper", "callback", "log"])
def test_a_failure_in_the_notice_changes_no_order_or_record(tmp_path, monkeypatch, broken):
    def boom(*_a, **_k):
        raise RuntimeError("bug in the notice")

    def run(folder, fail):
        coord, ex, _ = _build(folder, a={1: "long", 3: "exit"}, b={3: "short", 6: "exit"},
                              c={1: "short", 3: "exit"})
        with monkeypatch.context() as patch:
            if fail and broken == "helper":
                patch.setattr(coordinator, "moves_between", boom)
            if fail and broken == "callback":
                coord._order_notify = boom
            if fail and broken == "log":
                coord.on("on_status", boom)
            for m in range(8):
                _go(coord, [m])
                if coord._pending_order is not None:
                    _fill(coord)
        return (
            [(i.buy_sell, i.qty, i.current_net_qty, i.target_net_qty) for i in ex.sent],
            coord.current_real_net_qty, coord._leg_book.positions, coord._leg_book.weights,
            [(t.entry_order_seq, t.exit_order_seq, t.real_entry_price, t.real_exit_price,
              t.real_lots, t.source) for r in coord.sleeves.values() for t in r.broker.trades],
        )

    good = run(tmp_path / "good", False)
    assert len(good[0]) == 2 and run(tmp_path / "bad", True) == good


def test_leaving_and_entering_again_is_two_moves():
    """Same position before and after, another entry id."""
    class _Trade:
        entry_bar_index, entry_dt, exit_bar_index, exit_price = 3, "09:03", 7, 38900
        exit_handoff_price = 0

    class _Broker:
        trades, entry_price = [_Trade()], 38950

    rows = moves_between(
        {"C": _Broker()},
        LegBook({"C": -1}, {"C": (3, "09:03")}, {"C": -1}),
        LegBook({"C": -1}, {"C": (7, "09:07")}, {"C": -1}))
    assert [(r["action"], r["side"], r["qty"], r["price"]) for r in rows] == [
        ("exit", "BUY", 1, 38900), ("entry", "SELL", 1, 38950)]
