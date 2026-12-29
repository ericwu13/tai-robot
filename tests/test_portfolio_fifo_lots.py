"""Account fills book FIFO so a partial close leaves the remaining lots' average (#540).

Dec 29 TPE: BUY 1 @38645, BUY 1 @38725, SELL 1 @38868. The remaining lot
is 38725 on the broker. Realized P&L uses the consumed (oldest) lot.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar
from src.portfolio.coordinator import STATE_FILENAME, PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec

DAY = datetime(2026, 12, 29)
PV = 10
COST_RT = 70.0
FIRST = 38645
SECOND = 38725
EXIT = 38868
AVG_BOTH = 38685.0
REALIZED_FIRST_LOT = (EXIT - FIRST) * PV - COST_RT  # 2160


def _at(hour: int, minute: int) -> datetime:
    return DAY.replace(hour=hour, minute=minute)


def _bar(dt: datetime, close: int) -> Bar:
    return Bar("TMF00", dt, close, close + 10, close - 10, close, 50, 60)


class _Plan(BacktestStrategy):
    kline_type = 0
    kline_minute = 1

    def __init__(self, plan: dict[int, str]) -> None:
        self.plan = plan
        self.n = 0
        self._entry_tag = ""

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        self.n += 1
        act = self.plan.get(self.n)
        if act == "long" and broker.position_size == 0:
            self._entry_tag = "L"
            broker.entry("L", OrderSide.LONG, qty=1)
        elif act == "short" and broker.position_size == 0:
            self._entry_tag = "S"
            broker.entry("S", OrderSide.SHORT, qty=1)
        elif act == "exit" and broker.position_size > 0:
            broker.close(self._entry_tag or "L", tag="X")


class _PlanA(_Plan):
    display_name = "PlanA"


class _PlanB(_Plan):
    display_name = "PlanB"


class _PlanC(_Plan):
    display_name = "PlanC"


def _runner(tmp_path: Path, name: str, strategy: BacktestStrategy) -> LiveRunner:
    return LiveRunner(
        strategy=strategy, symbol="TMF00", point_value=PV,
        log_dir=str(tmp_path / "live"), bot_name=name,
    )


def _recorder(sent: list):
    def _exec(intent: NetOrderIntent) -> str:
        sent.append(intent)
        return f"540{len(sent):010d}"
    return _exec


def _coord(tmp_path: Path, strategies: dict, *, sent: list | None = None,
           max_net_lots: int = 3, start: bool = True) -> PortfolioCoordinator:
    sleeves = {sid: _runner(tmp_path, sid, s) for sid, s in strategies.items()}
    specs = [
        SleeveSpec(sid, type(s).__name__, family="pullback_long", execution_mode="real")
        for sid, s in strategies.items()
    ]
    holder = sent if sent is not None else []
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=PV, max_net_lots=max_net_lots,
            cost_per_rt_twd=COST_RT, enable_regime_overlay=False,
            dd_throttle_enabled=False,
        ),
        specs=specs,
        sleeves=sleeves,
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=_recorder(holder),
    )
    if start:
        coord.start_all()
    return coord


def _fill_pending(coord: PortfolioCoordinator, price: int, when: datetime) -> str:
    pending = coord._pending_order
    assert pending is not None
    seq = pending["seq"]
    assert coord.note_seq_fill(seq, price, qty=abs(int(pending["delta"])), now=when)
    return seq


def _saved(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))


def _open_two_longs(tmp_path: Path, *, first_exit: bool = True, sent: list | None = None):
    """Sleeve A long on bar 1, sleeve B long on bar 2. Optionally A or B exits on bar 3."""
    a_plan = {1: "long", 3: "exit"} if first_exit else {1: "long"}
    b_plan = {2: "long"} if first_exit else {2: "long", 3: "exit"}
    coord = _coord(tmp_path, {"a": _PlanA(a_plan), "b": _PlanB(b_plan)}, sent=sent)
    t1, t2, t3 = _at(9, 16), _at(9, 46), _at(12, 1)
    coord.on_1m_bar(_bar(t1, FIRST), now=t1)
    _fill_pending(coord, FIRST, t1)
    coord.on_1m_bar(_bar(t2, SECOND), now=t2)
    _fill_pending(coord, SECOND, t2)
    return coord, t3


class TestDec29FifoPartialClose:
    def test_partial_close_leaves_the_newer_lot_average(self, tmp_path):
        coord, t3 = _open_two_longs(tmp_path)
        assert coord.current_real_net_qty == 2
        assert coord._avg_real_entry_price == pytest.approx(AVG_BOTH)

        coord.on_1m_bar(_bar(t3, EXIT), now=t3)
        _fill_pending(coord, EXIT, t3)

        assert coord.current_real_net_qty == 1
        assert coord._avg_real_entry_price == pytest.approx(float(SECOND))
        saved = _saved(tmp_path)
        assert saved["avg_real_entry_price"] == pytest.approx(float(SECOND))
        assert saved["stats"]["avg_real_entry_price"] == pytest.approx(float(SECOND))
        assert coord._realized_net_pnl_twd == pytest.approx(REALIZED_FIRST_LOT)
        assert coord.overlay.cumulative_realized_pnl_twd == pytest.approx(REALIZED_FIRST_LOT)
        assert coord.sleeves["a"].broker.position_size == 0
        assert coord.sleeves["b"].broker.real_entry_price == SECOND

    def test_second_sleeve_exit_still_consumes_the_oldest_account_lot(self, tmp_path):
        coord, t3 = _open_two_longs(tmp_path, first_exit=False)
        entry_b = coord.sleeves["b"].broker.real_entry_price
        assert entry_b == SECOND

        coord.on_1m_bar(_bar(t3, EXIT), now=t3)
        _fill_pending(coord, EXIT, t3)

        assert coord.current_real_net_qty == 1
        assert coord._avg_real_entry_price == pytest.approx(float(SECOND))
        assert _saved(tmp_path)["avg_real_entry_price"] == pytest.approx(float(SECOND))
        # Account FIFO does not rewrite the sleeve that stayed open.
        assert coord.sleeves["a"].broker.real_entry_price == FIRST
        trade_b = coord.sleeves["b"].broker.trades[-1]
        assert trade_b.real_entry_price == SECOND

    def test_closing_the_whole_book_matches_master_total_realized(self, tmp_path):
        coord = _coord(
            tmp_path,
            {"a": _PlanA({1: "long", 3: "exit"}), "b": _PlanB({2: "long", 4: "exit"})},
        )
        t1, t2, t3, t4 = _at(9, 16), _at(9, 46), _at(12, 1), _at(12, 30)
        coord.on_1m_bar(_bar(t1, FIRST), now=t1)
        _fill_pending(coord, FIRST, t1)
        coord.on_1m_bar(_bar(t2, SECOND), now=t2)
        _fill_pending(coord, SECOND, t2)
        coord.on_1m_bar(_bar(t3, EXIT), now=t3)
        _fill_pending(coord, EXIT, t3)
        coord.on_1m_bar(_bar(t4, EXIT), now=t4)
        _fill_pending(coord, EXIT, t4)

        assert coord.current_real_net_qty == 0
        assert coord._avg_real_entry_price == 0.0
        # Average-cost and FIFO consume the same two lots once the book is flat.
        master_total = (
            (EXIT - AVG_BOTH) * PV - COST_RT
            + (EXIT - AVG_BOTH) * PV - COST_RT
        )
        fifo_total = (
            (EXIT - FIRST) * PV - COST_RT
            + (EXIT - SECOND) * PV - COST_RT
        )
        assert master_total == pytest.approx(fifo_total)
        assert coord._realized_net_pnl_twd == pytest.approx(fifo_total)

    def test_reduce_spanning_two_lots_consumes_oldest_first(self, tmp_path):
        third = 38800
        coord = _coord(
            tmp_path,
            {
                "a": _PlanA({1: "long"}),
                "b": _PlanB({2: "long"}),
                "c": _PlanC({3: "long"}),
            },
        )
        t1, t2, t3, t4 = _at(9, 16), _at(9, 46), _at(10, 16), _at(12, 1)
        coord.on_1m_bar(_bar(t1, FIRST), now=t1)
        _fill_pending(coord, FIRST, t1)
        coord.on_1m_bar(_bar(t2, SECOND), now=t2)
        _fill_pending(coord, SECOND, t2)
        coord.on_1m_bar(_bar(t3, third), now=t3)
        _fill_pending(coord, third, t3)
        assert coord.current_real_net_qty == 3

        coord.sleeves["a"].strategy.plan[4] = "exit"
        coord.sleeves["b"].strategy.plan[4] = "exit"
        coord.on_1m_bar(_bar(t4, EXIT), now=t4)
        pending = coord._pending_order
        assert pending is not None and abs(int(pending["delta"])) == 2
        _fill_pending(coord, EXIT, t4)

        assert coord.current_real_net_qty == 1
        assert coord._avg_real_entry_price == pytest.approx(float(third))
        expected = (
            (EXIT - FIRST) * PV - COST_RT
            + (EXIT - SECOND) * PV - COST_RT
        )
        assert coord._realized_net_pnl_twd == pytest.approx(expected)

    def test_short_book_partial_close_mirrors_fifo(self, tmp_path):
        cover = 38500
        coord = _coord(
            tmp_path,
            {"a": _PlanA({1: "short", 3: "exit"}), "b": _PlanB({2: "short"})},
        )
        t1, t2, t3 = _at(9, 16), _at(9, 46), _at(12, 1)
        coord.on_1m_bar(_bar(t1, SECOND), now=t1)
        _fill_pending(coord, SECOND, t1)
        coord.on_1m_bar(_bar(t2, FIRST), now=t2)
        _fill_pending(coord, FIRST, t2)
        assert coord.current_real_net_qty == -2
        assert coord._avg_real_entry_price == pytest.approx(AVG_BOTH)

        coord.on_1m_bar(_bar(t3, cover), now=t3)
        _fill_pending(coord, cover, t3)

        assert coord.current_real_net_qty == -1
        # Oldest short is SECOND (38725); remaining lot is FIRST (38645).
        assert coord._avg_real_entry_price == pytest.approx(float(FIRST))
        expected = (SECOND - cover) * PV - COST_RT
        assert coord._realized_net_pnl_twd == pytest.approx(expected)

    def test_flip_opens_the_remainder_at_the_fill_price(self, tmp_path):
        coord = _coord(tmp_path, {"a": _PlanA({1: "long"})})
        t1, t2 = _at(9, 16), _at(12, 1)
        coord.on_1m_bar(_bar(t1, FIRST), now=t1)
        _fill_pending(coord, FIRST, t1)
        flip = 38800
        coord._commit_book(NetOrderIntent(
            symbol="TMF00", current_net_qty=1, target_net_qty=-1, delta_qty=-2,
            buy_sell="SELL", qty=2, is_risk_reducing=False, price_hint=flip,
        ), "SEQ-FLIP", t2, fill_price=flip)
        assert coord.current_real_net_qty == -1
        assert coord._avg_real_entry_price == pytest.approx(float(flip))
        expected = (flip - FIRST) * PV - COST_RT
        assert coord._realized_net_pnl_twd == pytest.approx(expected)


class TestLateDealFifoReplay:
    def _two_entries_then_partial(self, tmp_path, *, late_which: str, hint: int):
        coord = _coord(
            tmp_path,
            {"a": _PlanA({1: "long", 3: "exit"}), "b": _PlanB({2: "long"})},
        )
        t1, t2, t3 = _at(9, 16), _at(9, 46), _at(12, 1)
        coord.on_1m_bar(_bar(t1, hint if late_which == "first" else FIRST), now=t1)
        seq1 = coord._pending_order["seq"]
        if late_which == "first":
            assert coord.reconcile_account_net(1, now=t1) is True
            assert coord.note_late_deal(seq1, FIRST, qty=1, now=t1)
        else:
            _fill_pending(coord, FIRST, t1)

        coord.on_1m_bar(_bar(t2, hint if late_which == "second" else SECOND), now=t2)
        seq2 = coord._pending_order["seq"]
        if late_which == "second":
            assert coord.reconcile_account_net(2, now=t2) is True
            assert coord.note_late_deal(seq2, SECOND, qty=1, now=t2)
        else:
            _fill_pending(coord, SECOND, t2)

        coord.on_1m_bar(_bar(t3, EXIT), now=t3)
        _fill_pending(coord, EXIT, t3)
        return coord

    def test_late_first_entry_matches_on_time_price(self, tmp_path):
        on_time, _ = _open_two_longs(tmp_path / "ontime")
        t3 = _at(12, 1)
        on_time.on_1m_bar(_bar(t3, EXIT), now=t3)
        _fill_pending(on_time, EXIT, t3)

        late = self._two_entries_then_partial(tmp_path / "late", late_which="first", hint=38600)
        assert late._avg_real_entry_price == pytest.approx(on_time._avg_real_entry_price)
        assert late._realized_net_pnl_twd == pytest.approx(on_time._realized_net_pnl_twd)
        assert late._avg_real_entry_price == pytest.approx(float(SECOND))
        assert late._realized_net_pnl_twd == pytest.approx(REALIZED_FIRST_LOT)

    def test_late_second_entry_matches_on_time_price(self, tmp_path):
        on_time, t3 = _open_two_longs(tmp_path / "ontime")
        on_time.on_1m_bar(_bar(t3, EXIT), now=t3)
        _fill_pending(on_time, EXIT, t3)

        late = self._two_entries_then_partial(tmp_path / "late", late_which="second", hint=38700)
        assert late._avg_real_entry_price == pytest.approx(on_time._avg_real_entry_price)
        assert late._realized_net_pnl_twd == pytest.approx(on_time._realized_net_pnl_twd)


class TestMasterParity:
    def test_unknown_average_realizes_nothing(self, tmp_path):
        coord = _coord(tmp_path, {"a": _PlanA({1: "long"})})
        coord._pending_target_net = 1
        coord.persist_state(now=_at(9, 16))
        coord.stop_all(keep_position=True, now=_at(9, 16))
        fresh = _coord(tmp_path, {"a": _PlanA({})}, start=False)
        assert fresh.start_all(broker_net_qty=1, oi_known=True) == "resumed"
        assert fresh.current_real_net_qty == 1
        assert fresh._avg_real_entry_price == 0.0
        when = _at(10, 5)
        fresh._update_simulated_net_pnl(1, FIRST, when)
        fresh.current_real_net_qty = 2
        assert fresh._avg_real_entry_price == 0.0
        fresh._update_simulated_net_pnl(-2, EXIT, when)
        assert fresh.overlay.cumulative_realized_pnl_twd == 0.0
        assert fresh._realized_net_pnl_twd == 0.0

    def test_resume_mid_position_with_no_later_add_matches_master(self, tmp_path):
        coord, _ = _open_two_longs(tmp_path)
        when = _at(9, 50)
        coord.stop_all(keep_position=True, now=when)
        saved = _saved(tmp_path)
        assert saved["current_real_net_qty"] == 2
        assert saved["avg_real_entry_price"] == pytest.approx(AVG_BOTH)

        fresh = _coord(tmp_path, {"a": _PlanA({}), "b": _PlanB({})}, start=False)
        assert fresh.start_all(broker_net_qty=2, oi_known=True) == "resumed"
        assert fresh._avg_real_entry_price == pytest.approx(AVG_BOTH)
        # One saved block: a partial close realizes against that average, as master.
        fresh._update_simulated_net_pnl(-1, EXIT, _at(12, 1))
        expected = (EXIT - AVG_BOTH) * PV - COST_RT
        assert fresh._realized_net_pnl_twd == pytest.approx(expected)
        assert fresh._avg_real_entry_price == pytest.approx(AVG_BOTH)

    def test_dd_throttle_off_sends_the_same_fixture_orders(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord, t3 = _open_two_longs(tmp_path, sent=sent)
        coord.on_1m_bar(_bar(t3, EXIT), now=t3)
        _fill_pending(coord, EXIT, t3)
        assert coord.risk_cfg.dd_throttle_enabled is False
        assert [(i.buy_sell, i.qty, i.target_net_qty) for i in sent] == [
            ("BUY", 1, 1),
            ("BUY", 1, 2),
            ("SELL", 1, 1),
        ]
        assert coord.overlay.dd_throttle_mult == 1.0
