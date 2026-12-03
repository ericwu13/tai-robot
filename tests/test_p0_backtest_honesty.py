"""Tests for Workstream 1B — P0 Backtest & Evolution Honesty Fixes.

Covers:
1. Transaction costs & slippage in SimulatedBroker / BacktestEngine
2. Conservative ambiguous-bar exit resolution (stop_first vs limit_first)
3. Session-end force-close parity in BacktestEngine
4. D8 (fill_mode='next_open'), D14 (1-min auto-aggregation), max_bars scaling,
   and realistic cost defaults in evolution pipeline & evaluator
5. Annualized Sharpe/Sortino, directional regime_balance, MC_TRIALS & mean==0 guard
6. Counterfactual RegimeStateMachine replay in regime_pipeline.evaluate_candidate
"""

from __future__ import annotations

import math
from datetime import datetime, timedelta

import pytest

from src.backtest.broker import (
    DEFAULT_MTX_COST_PER_RT_TWD,
    DEFAULT_TMF_COST_PER_RT_TWD,
    DEFAULT_TX_COST_PER_RT_TWD,
    Order,
    OrderSide,
    SimulatedBroker,
    Trade,
    default_cost_for_point_value,
)
from src.backtest.engine import BacktestEngine
from src.backtest.metrics import calculate_metrics, trade_annualization_factor
from src.backtest.strategy import BacktestStrategy
from src.evolution.evaluator import (
    MC_FRAGILE_VARIANCE,
    MC_TRIALS,
    _run_backtest,
    evaluate_deep,
    evaluate_screen,
    monte_carlo_robustness,
)
from src.evolution.fitness import (
    DEFAULT_WEIGHTS,
    MIN_TRADES,
    compute_fitness,
    compute_fitness_from_trades,
    sortino_ratio,
)
from src.evolution.forward_ledger import backtest_trades
from src.evolution.pipeline import (
    run_ab_backtest,
    run_deep_validation,
    run_multifold_validation,
)
from src.evolution.regime_pipeline import (
    RegimeCandidate,
    evaluate_candidate,
)
from src.market_data.models import Bar


# ── Helpers ──────────────────────────────────────────────────────────────────


def _bar(
    dt: datetime,
    o: int,
    h: int,
    lo: int,
    c: int,
    *,
    interval: int = 900,
    symbol: str = "TMF00",
    volume: int = 100,
) -> Bar:
    return Bar(
        symbol=symbol, dt=dt, open=o, high=h, low=lo, close=c,
        volume=volume, interval=interval,
    )


class _EnterOnceHoldStrategy(BacktestStrategy):
    kline_type = 0
    kline_minute = 15

    def __init__(self, side: OrderSide = OrderSide.LONG):
        self._side = side
        self._done = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker) -> None:
        if not self._done and broker.position_size == 0:
            broker.entry("E", self._side)
            self._done = True


class _EnterWithBracketStrategy(BacktestStrategy):
    kline_type = 0
    kline_minute = 15

    def __init__(self, tp: int = 100, sl: int = 50, side: OrderSide = OrderSide.LONG):
        self.tp = tp
        self.sl = sl
        self.side = side
        self._entered = False
        self._ref = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker) -> None:
        if not self._entered and broker.position_size == 0:
            broker.entry("E", self.side)
            self._ref = bar.close
            self._entered = True
        if self._ref > 0:
            if self.side == OrderSide.LONG:
                broker.exit("X", "E", limit=self._ref + self.tp, stop=self._ref - self.sl)
            else:
                broker.exit("X", "E", limit=self._ref - self.tp, stop=self._ref + self.sl)


# ── 1. Transaction Costs & Slippage ──────────────────────────────────────────


class TestTransactionCosts:
    def test_default_cost_constants_and_helper(self):
        assert DEFAULT_TMF_COST_PER_RT_TWD == 70.0
        assert DEFAULT_MTX_COST_PER_RT_TWD == 175.0
        assert DEFAULT_TX_COST_PER_RT_TWD == 350.0

        assert default_cost_for_point_value(0) == 0.0
        assert default_cost_for_point_value(-10) == 0.0
        assert default_cost_for_point_value(10) == 70.0
        assert default_cost_for_point_value(5) == 70.0
        assert default_cost_for_point_value(50) == 175.0
        assert default_cost_for_point_value(25) == 175.0
        assert default_cost_for_point_value(200) == 350.0
        assert default_cost_for_point_value(500) == 350.0

        mid = default_cost_for_point_value(125)
        assert 175.0 < mid < 350.0
        assert mid == pytest.approx(262.5)

    def test_broker_default_cost_is_zero(self):
        broker = SimulatedBroker(point_value=10)
        assert broker.cost_per_rt_twd == 0.0
        broker.queue_entry(Order(tag="L", side=OrderSide.LONG, qty=1))
        broker.on_bar_close(0, 20000)
        broker.force_close(1, 20100)
        assert broker.trades[0].pnl == 1000
        assert broker.trades[0].cost == 0.0

    def test_broker_deducts_cost_per_lot_on_long_and_short(self):
        broker = SimulatedBroker(point_value=10, cost_per_rt_twd=70.0)
        # 2-lot LONG: gross +2000, cost 140 → net +1860
        broker.queue_entry(Order(tag="L", side=OrderSide.LONG, qty=2))
        broker.on_bar_close(0, 20000)
        broker.force_close(1, 20100)
        t1 = broker.trades[0]
        assert t1.cost == 140.0
        assert t1.pnl == 1860
        assert broker.equity_curve[0] == 1860

        # 1-lot SHORT: gross -500, cost 70 → net -570
        broker.queue_entry(Order(tag="S", side=OrderSide.SHORT, qty=1))
        broker.on_bar_close(2, 20100)
        broker.force_close(3, 20150)
        t2 = broker.trades[1]
        assert t2.cost == 70.0
        assert t2.pnl == -570
        assert broker.equity_curve[1] == 1860 - 570

    def test_fractional_cost_preserved_exactly(self):
        broker = SimulatedBroker(point_value=10, cost_per_rt_twd=35.5)
        broker.queue_entry(Order(tag="L", side=OrderSide.LONG, qty=1))
        broker.on_bar_close(0, 20000)
        broker.force_close(1, 20010)
        assert broker.trades[0].cost == 35.5
        assert broker.trades[0].pnl == pytest.approx(64.5)

    def test_cost_serialization_roundtrip_and_backward_compat(self):
        broker = SimulatedBroker(point_value=10, cost_per_rt_twd=70.0)
        broker.queue_entry(Order(tag="L", side=OrderSide.LONG, qty=1))
        broker.on_bar_close(0, 20000)
        broker.force_close(1, 20100)

        data = broker.to_dict()
        assert data["cost_per_rt_twd"] == 70.0
        assert data["trades"][0]["cost"] == 70.0

        restored = SimulatedBroker.from_dict(data)
        assert restored.cost_per_rt_twd == 70.0
        assert restored.trades[0].cost == 70.0
        assert restored.trades[0].pnl == 930

        # Legacy dict without cost keys loads cleanly as 0.0
        del data["cost_per_rt_twd"]
        del data["trades"][0]["cost"]
        legacy = SimulatedBroker.from_dict(data)
        assert legacy.cost_per_rt_twd == 0.0
        assert legacy.trades[0].cost == 0.0

    def test_engine_wires_cost_per_rt_twd(self):
        bars = [
            _bar(datetime(2026, 6, 1, 9, 0), 20000, 20010, 19990, 20000),
            _bar(datetime(2026, 6, 1, 9, 15), 20000, 20110, 19995, 20100),
        ]
        gross = BacktestEngine(_EnterOnceHoldStrategy(), point_value=10).run(bars)
        net = BacktestEngine(
            _EnterOnceHoldStrategy(), point_value=10, cost_per_rt_twd=70.0
        ).run(bars)
        assert gross.metrics.total_pnl == 1000
        assert net.metrics.total_pnl == 930
        assert net.trades[0].cost == 70.0


# ── 2. Conservative Ambiguous-Bar Exit Resolution ────────────────────────────


class TestAmbiguousBarPolicy:
    def test_stop_first_fills_stop_on_ambiguous_long_bar(self):
        broker = SimulatedBroker(point_value=200, ambiguous_bar_policy="stop_first")
        broker.queue_entry(Order(tag="L", side=OrderSide.LONG, qty=1))
        broker.on_bar_close(0, 20000)
        broker.queue_exit(Order(tag="X", side=OrderSide.LONG, from_entry="L",
                                limit=20200, stop=19900))
        # Open between stop and limit; bar hits BOTH low<=19900 and high>=20200
        broker.check_exits(1, open_=19950, high=20300, low=19800, close=20100)
        assert broker.trades[0].exit_price == 19900
        assert broker.last_exit_type == "stop"

    def test_stop_first_fills_stop_on_ambiguous_short_bar(self):
        broker = SimulatedBroker(point_value=200, ambiguous_bar_policy="stop_first")
        broker.queue_entry(Order(tag="S", side=OrderSide.SHORT, qty=1))
        broker.on_bar_close(0, 20000)
        broker.queue_exit(Order(tag="X", side=OrderSide.SHORT, from_entry="S",
                                limit=19800, stop=20100))
        # Open between limit and stop; bar hits BOTH high>=20100 and low<=19800
        broker.check_exits(1, open_=20000, high=20200, low=19700, close=19900)
        assert broker.trades[0].exit_price == 20100
        assert broker.last_exit_type == "stop"

    def test_stop_first_allows_limit_when_bar_gaps_past_limit_at_open(self):
        # LONG gap-up past limit at open
        broker_l = SimulatedBroker(point_value=200, ambiguous_bar_policy="stop_first")
        broker_l.queue_entry(Order(tag="L", side=OrderSide.LONG, qty=1))
        broker_l.on_bar_close(0, 20000)
        broker_l.queue_exit(Order(tag="X", side=OrderSide.LONG, from_entry="L",
                                  limit=20200, stop=19900))
        broker_l.check_exits(1, open_=20250, high=20300, low=19800, close=19850)
        assert broker_l.trades[0].exit_price == 20250
        assert broker_l.last_exit_type == "limit"

        # SHORT gap-down past limit at open
        broker_s = SimulatedBroker(point_value=200, ambiguous_bar_policy="stop_first")
        broker_s.queue_entry(Order(tag="S", side=OrderSide.SHORT, qty=1))
        broker_s.on_bar_close(0, 20000)
        broker_s.queue_exit(Order(tag="X", side=OrderSide.SHORT, from_entry="S",
                                  limit=19800, stop=20100))
        broker_s.check_exits(1, open_=19750, high=20200, low=19700, close=20150)
        assert broker_s.trades[0].exit_price == 19750
        assert broker_s.last_exit_type == "limit"

    def test_limit_first_policy_still_available(self):
        broker = SimulatedBroker(point_value=200, ambiguous_bar_policy="limit_first")
        broker.queue_entry(Order(tag="L", side=OrderSide.LONG, qty=1))
        broker.on_bar_close(0, 20000)
        broker.queue_exit(Order(tag="X", side=OrderSide.LONG, from_entry="L",
                                limit=20200, stop=19900))
        broker.check_exits(1, open_=19950, high=20300, low=19800, close=20100)
        assert broker.trades[0].exit_price == 20200
        assert broker.last_exit_type == "limit"

    def test_invalid_policy_raises_value_error(self):
        with pytest.raises(ValueError, match="ambiguous_bar_policy"):
            SimulatedBroker(ambiguous_bar_policy="coin_flip")

    def test_engine_default_stays_limit_first_callers_pass_stop_first(self):
        bars = [
            _bar(datetime(2026, 6, 1, 9, 0), 20000, 20010, 19990, 20000),
            # Ambiguous bar: open=20000, hits BOTH TP=20100 and SL=19950
            _bar(datetime(2026, 6, 1, 9, 15), 20000, 20150, 19900, 20050),
        ]
        # Master's engine default: limit fills when the open is between the levels.
        res_default = BacktestEngine(
            _EnterWithBracketStrategy(tp=100, sl=50),
            point_value=10, fill_mode="next_open",
        ).run(bars)
        assert res_default.trades[0].exit_price == 20100

        res_stop = BacktestEngine(
            _EnterWithBracketStrategy(tp=100, sl=50),
            point_value=10, fill_mode="next_open", ambiguous_bar_policy="stop_first",
        ).run(bars)
        assert res_stop.trades[0].exit_price == 19950

        ab = run_ab_backtest(_EnterWithBracketStrategy, bars, point_value=10, name="t")
        assert ab.error == ""
        assert ab.result.trades[0].exit_price == 19950

        ledger = backtest_trades(_EnterWithBracketStrategy, bars, 10)
        assert ledger[0].exit_price == 19950

    def test_policy_roundtrips_through_to_dict_from_dict(self):
        b = SimulatedBroker(point_value=10, ambiguous_bar_policy="stop_first")
        restored = SimulatedBroker.from_dict(b.to_dict())
        assert restored.ambiguous_bar_policy == "stop_first"


# ── 3. Session-End Force-Close Parity ────────────────────────────────────────


class TestSessionEndForceClose:
    def test_day_session_close_flattens_when_enabled(self):
        # 15-min bars spanning day close (13:30 covers 13:30-13:45) into night (15:00)
        bars = [
            _bar(datetime(2026, 6, 1, 13, 0), 20000, 20010, 19990, 20000, interval=900),
            _bar(datetime(2026, 6, 1, 13, 15), 20000, 20020, 19995, 20015, interval=900),
            _bar(datetime(2026, 6, 1, 13, 30), 20015, 20030, 20010, 20025, interval=900),  # last day bar
            _bar(datetime(2026, 6, 1, 15, 0), 20300, 20320, 20290, 20310, interval=900),   # night gap
        ]
        # Default (session_force_close=False): rides the 13:45->15:00 gap
        res_off = BacktestEngine(
            _EnterOnceHoldStrategy(), point_value=10, fill_mode="next_open",
        ).run(bars)
        assert len(res_off.trades) == 1
        assert res_off.trades[0].exit_bar_index == 3
        assert res_off.trades[0].exit_price == 20310

        # Enabled (session_force_close=True): force-closes at bar 2 (13:30 close)
        res_on = BacktestEngine(
            _EnterOnceHoldStrategy(), point_value=10, fill_mode="next_open",
            session_force_close=True,
        ).run(bars)
        assert len(res_on.trades) == 1
        assert res_on.trades[0].exit_bar_index == 2
        assert res_on.trades[0].exit_price == 20025
        assert res_on.trades[0].exit_tag == "force_close"

    def test_night_session_close_flattens_on_0400_h1_bar(self):
        class _H1Hold(_EnterOnceHoldStrategy):
            kline_minute = 60

        bars = [
            _bar(datetime(2026, 6, 2, 2, 0), 20000, 20010, 19990, 20000, interval=3600),
            _bar(datetime(2026, 6, 2, 3, 0), 20010, 20020, 20000, 20015, interval=3600),
            _bar(datetime(2026, 6, 2, 4, 0), 20015, 20025, 20010, 20020, interval=3600),  # last night bar
            _bar(datetime(2026, 6, 2, 8, 45), 19700, 19720, 19690, 19710, interval=3600), # next day open
        ]
        res = BacktestEngine(
            _H1Hold(), point_value=10, fill_mode="next_open",
            session_force_close=True,
        ).run(bars)
        assert len(res.trades) == 1
        assert res.trades[0].exit_bar_index == 2
        assert res.trades[0].exit_price == 20020
        assert res.trades[0].exit_tag == "force_close"

    def test_strategy_explicit_close_on_last_bar_keeps_own_tag(self):
        class _CloseOnSecondBar(BacktestStrategy):
            kline_type = 0
            kline_minute = 15

            def required_bars(self):
                return 1

            def on_bar(self, bar, data_store, broker):
                if len(data_store) == 1:
                    broker.entry("L", OrderSide.LONG)
                elif broker.position_size > 0:
                    broker.close("L", tag="strat_exit")

        bars = [
            _bar(datetime(2026, 6, 1, 13, 15), 20000, 20010, 19990, 20000, interval=900),
            _bar(datetime(2026, 6, 1, 13, 30), 20005, 20020, 20000, 20015, interval=900),
        ]
        res = BacktestEngine(
            _CloseOnSecondBar(), point_value=10, fill_mode="next_open",
            session_force_close=True,
        ).run(bars)
        assert len(res.trades) == 1
        assert res.trades[0].exit_tag == "strat_exit"

    def test_daily_strategy_not_flattened_intraday(self):
        class _DailyHold(BacktestStrategy):
            kline_type = 4
            kline_minute = 1

            def __init__(self):
                self._done = False

            def required_bars(self):
                return 1

            def on_bar(self, bar, data_store, broker):
                if not self._done:
                    broker.entry("L", OrderSide.LONG)
                    self._done = True

        bars = [
            _bar(datetime(2026, 6, 1, 0, 0), 20000, 20050, 19950, 20020, interval=86400),
            _bar(datetime(2026, 6, 2, 0, 0), 20020, 20100, 20000, 20080, interval=86400),
            _bar(datetime(2026, 6, 3, 0, 0), 20080, 20150, 20050, 20120, interval=86400),
        ]
        res = BacktestEngine(
            _DailyHold(), point_value=10, fill_mode="next_open",
            session_force_close=True,
        ).run(bars)
        assert len(res.trades) == 1
        assert res.trades[0].exit_bar_index == 2  # held to end of data


# ── 4. D8 (next_open), D14 (1m aggregation), max_bars & cost in Evolution ───


class TestEvolutionD8D14AndCost:
    def test_d8_run_ab_backtest_defaults_to_next_open(self):
        bars = [
            _bar(datetime(2026, 6, 1, 9, 0), 20000, 20010, 19990, 20005, interval=900),
            _bar(datetime(2026, 6, 1, 9, 15), 20040, 20060, 20030, 20050, interval=900),
            _bar(datetime(2026, 6, 1, 9, 30), 20050, 20070, 20040, 20060, interval=900),
        ]
        ab = run_ab_backtest(_EnterOnceHoldStrategy, bars, point_value=10, name="d8")
        assert ab.error == ""
        t = ab.result.trades[0]
        # next_open: signal on bar 0 (close=20005) fills at bar 1 open (20040)
        assert t.entry_bar_index == 1
        assert t.entry_price == 20040
        # Default cost applied for pv=10 (TMF = 70 TWD)
        assert t.cost == DEFAULT_TMF_COST_PER_RT_TWD
        assert t.pnl == (20060 - 20040) * 10 - 70

        # Explicit fill_mode="on_close" and cost_per_rt_twd=0.0 overrides work
        ab_legacy = run_ab_backtest(
            _EnterOnceHoldStrategy, bars, point_value=10, name="legacy",
            fill_mode="on_close", cost_per_rt_twd=0.0,
        )
        t_leg = ab_legacy.result.trades[0]
        assert t_leg.entry_bar_index == 0
        assert t_leg.entry_price == 20005
        assert t_leg.cost == 0.0
        assert t_leg.pnl == (20060 - 20005) * 10

    def test_d8_evaluator_defaults_to_next_open_and_realistic_cost(self):
        bars = [
            _bar(datetime(2026, 6, 1, 9, 0), 20000, 20010, 19990, 20005, interval=900),
            _bar(datetime(2026, 6, 1, 9, 15), 20040, 20060, 20030, 20050, interval=900),
        ]
        res = _run_backtest(_EnterOnceHoldStrategy, bars, point_value=200)
        assert res.trades[0].entry_price == 20040
        assert res.trades[0].entry_bar_index == 1
        assert res.trades[0].cost == DEFAULT_TX_COST_PER_RT_TWD

    def test_d14_single_tf_auto_aggregates_1m_bars_in_pipeline_and_evaluator(self):
        class _Counting15m(BacktestStrategy):
            kline_type = 0
            kline_minute = 15
            seen_intervals: list[int] = []

            def required_bars(self):
                return 1

            def on_bar(self, bar, data_store, broker):
                type(self).seen_intervals.append(bar.interval)

        # 60 consecutive 1-min bars starting at 08:45 → 4 exact 15-min bars
        start = datetime(2026, 6, 1, 8, 45)
        bars_1m = [
            _bar(start + timedelta(minutes=i), 20000 + i, 20005 + i, 19995 + i, 20001 + i, interval=60)
            for i in range(60)
        ]

        _Counting15m.seen_intervals = []
        ab = run_ab_backtest(_Counting15m, bars_1m, point_value=10, name="agg")
        assert ab.error == ""
        assert ab.result.bars_processed == 4
        assert _Counting15m.seen_intervals == [900, 900, 900, 900]

        _Counting15m.seen_intervals = []
        res_ev = _run_backtest(_Counting15m, bars_1m, point_value=10)
        assert res_ev.bars_processed == 4
        assert _Counting15m.seen_intervals == [900, 900, 900, 900]

    def test_d14_does_not_double_aggregate_native_or_mtf_strategies(self):
        class _Mtf30m(BacktestStrategy):
            kline_type = 0
            kline_minute = 30
            htf_intervals = [3600]

            def required_bars(self):
                return 1

            def on_bar(self, bar, data_store, broker):
                pass

        # 90 1-min bars → 3 exact 30-min bars (engine._prepare_bars handles MTF)
        start = datetime(2026, 6, 1, 8, 45)
        bars_1m = [
            _bar(start + timedelta(minutes=i), 20000, 20010, 19990, 20005, interval=60)
            for i in range(90)
        ]
        ab = run_ab_backtest(_Mtf30m, bars_1m, point_value=10, name="mtf")
        assert ab.error == ""
        assert ab.result.bars_processed == 3

        # Already-native 15-min bars for a 15-min strategy pass through intact
        bars_15m = [
            _bar(start + timedelta(minutes=15 * i), 20000, 20010, 19990, 20005, interval=900)
            for i in range(10)
        ]
        ab_nat = run_ab_backtest(_EnterOnceHoldStrategy, bars_15m, point_value=10, name="nat")
        assert ab_nat.error == ""
        assert ab_nat.result.bars_processed == 10

    def test_run_ab_backtest_scales_max_bars_past_5000(self):
        class _Len1m(BacktestStrategy):
            kline_type = 0
            kline_minute = 1
            max_seen = 0

            def required_bars(self):
                return 1

            def on_bar(self, bar, data_store, broker):
                type(self).max_seen = max(type(self).max_seen, len(data_store))

        start = datetime(2026, 6, 1, 8, 45)
        bars = [
            _bar(start + timedelta(minutes=i), 20000, 20005, 19995, 20001, interval=60)
            for i in range(5200)
        ]
        _Len1m.max_seen = 0
        ab = run_ab_backtest(_Len1m, bars, point_value=10, name="big")
        assert ab.error == ""
        assert _Len1m.max_seen == 5200


# ── 5. Annualized Sharpe/Sortino, Directional regime_balance, MC_TRIALS ──────


def _dated_trade(
    entry: int,
    exit_: int,
    dt: datetime,
    *,
    side: OrderSide = OrderSide.LONG,
    pv: int = 10,
    idx: int = 0,
) -> Trade:
    pnl = (exit_ - entry) * pv if side == OrderSide.LONG else (entry - exit_) * pv
    return Trade(
        tag="T", side=side, qty=1,
        entry_price=entry, exit_price=exit_,
        entry_bar_index=idx, exit_bar_index=idx + 1,
        pnl=pnl,
        entry_dt=dt.strftime("%Y-%m-%d %H:%M:%S"),
        exit_dt=(dt + timedelta(hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
    )


class TestAnnualizedSharpeAndSortino:
    def test_sharpe_and_sortino_are_time_span_invariant(self):
        # Same per-trade return pattern repeated at identical frequency over
        # 1 year (100 trades) vs 2 years (200 trades) must produce the SAME
        # annualized Sharpe and Sortino (pre-fix inflated by sqrt(2)).
        pattern = [100, -40, 80, -30, 120]  # points
        start = datetime(2024, 1, 1, 9, 0)

        trades_1y = [
            _dated_trade(20000, 20000 + pattern[i % len(pattern)],
                         start + timedelta(days=3.6525 * i), idx=i)
            for i in range(100)
        ]
        trades_2y = [
            _dated_trade(20000, 20000 + pattern[i % len(pattern)],
                         start + timedelta(days=3.6525 * i), idx=i)
            for i in range(200)
        ]

        m1 = calculate_metrics(trades_1y, [0] * len(trades_1y), initial_balance=100_000)
        m2 = calculate_metrics(trades_2y, [0] * len(trades_2y), initial_balance=100_000)
        assert m1.sharpe_ratio == pytest.approx(m2.sharpe_ratio, rel=0.03)

        f1 = compute_fitness_from_trades(trades_1y)
        f2 = compute_fitness_from_trades(trades_2y)
        assert f1.sharpe == pytest.approx(f2.sharpe, rel=0.03)
        assert f1.sortino == pytest.approx(f2.sortino, rel=0.03)

    def test_intraday_burst_annualization_is_capped(self):
        start = datetime(2026, 6, 1, 9, 0)
        trades = [
            _dated_trade(20000, 20000 + (50 if i % 2 == 0 else -20),
                         start + timedelta(minutes=i), idx=i)
            for i in range(50)
        ]
        ann = trade_annualization_factor(trades)
        assert ann <= math.sqrt(252.0 * 24.0) + 1e-9

    def test_sortino_all_equal_losers_is_negative(self):
        s = sortino_ratio([-100.0, -100.0, -100.0, -100.0], years=1.0)
        assert s < 0.0


class TestDirectionalRegimeBalance:
    def _regime_only_weights(self) -> dict[str, float]:
        return {k: (1.0 if k == "regime_balance" else 0.0) for k in DEFAULT_WEIGHTS}

    def test_long_only_evaluates_bull_and_sideways_not_impossible_bear(self):
        # 20 bull winners (+2.0% move) + 15 sideways winners (+0.4% move) + 5 bear losers (-1.5%)
        start = datetime(2025, 1, 1, 9, 0)
        trades: list[Trade] = []
        for i in range(20):
            trades.append(_dated_trade(20000, 20400, start + timedelta(days=i * 3), side=OrderSide.LONG, idx=i))
        for i in range(15):
            trades.append(_dated_trade(20000, 20080, start + timedelta(days=60 + i * 3), side=OrderSide.LONG, idx=20 + i))
        for i in range(5):
            trades.append(_dated_trade(20000, 19700, start + timedelta(days=120 + i * 3), side=OrderSide.LONG, idx=35 + i))

        fit = compute_fitness_from_trades(trades, weights=self._regime_only_weights())
        assert fit.regime_bull == 1.0
        assert fit.regime_sideways == 1.0
        assert fit.regime_bear == 0.0  # structurally impossible for LONG under price-delta
        # Post-fix: long-only uses min(bull, sideways) = 1.0 instead of 0.0!
        assert fit.composite == pytest.approx(1.0)

    def test_short_only_evaluates_bear_and_sideways_not_impossible_bull(self):
        start = datetime(2025, 1, 1, 9, 0)
        trades: list[Trade] = []
        for i in range(20):
            # -2.0% move → bear winner for SHORT
            trades.append(_dated_trade(20000, 19600, start + timedelta(days=i * 3), side=OrderSide.SHORT, idx=i))
        for i in range(15):
            # -0.4% move → sideways winner for SHORT
            trades.append(_dated_trade(20000, 19920, start + timedelta(days=60 + i * 3), side=OrderSide.SHORT, idx=20 + i))
        for i in range(5):
            # +1.5% move → bull loser for SHORT
            trades.append(_dated_trade(20000, 20300, start + timedelta(days=120 + i * 3), side=OrderSide.SHORT, idx=35 + i))

        fit = compute_fitness_from_trades(trades, weights=self._regime_only_weights())
        assert fit.regime_bear == 1.0
        assert fit.regime_sideways == 1.0
        assert fit.regime_bull == 0.0
        # Post-fix: short-only uses min(bear, sideways) = 1.0 instead of 0.0!
        assert fit.composite == pytest.approx(1.0)

    def test_long_only_bull_only_still_penalized_when_sideways_is_zero(self):
        start = datetime(2025, 1, 1, 9, 0)
        trades = [
            _dated_trade(20000, 20400, start + timedelta(days=i * 3), side=OrderSide.LONG, idx=i)
            for i in range(MIN_TRADES)
        ]
        fit = compute_fitness_from_trades(trades, weights=self._regime_only_weights())
        assert fit.regime_bull == 1.0
        assert fit.regime_sideways == 0.0
        assert fit.composite == 0.0

    def test_two_way_strategy_still_checks_all_three_regimes(self):
        start = datetime(2025, 1, 1, 9, 0)
        # Mix LONG + SHORT, wins in bull and sideways, 0 in bear
        trades = [
            _dated_trade(20000, 20400, start + timedelta(days=i * 2), side=OrderSide.LONG, idx=i)
            for i in range(20)
        ] + [
            _dated_trade(20000, 19920, start + timedelta(days=50 + i * 2), side=OrderSide.SHORT, idx=20 + i)
            for i in range(15)
        ]
        fit = compute_fitness_from_trades(trades, weights=self._regime_only_weights())
        assert fit.regime_bull == 1.0
        assert fit.regime_sideways == 1.0
        assert fit.regime_bear == 0.0
        assert fit.composite == 0.0  # two-way must handle all 3 regimes

    def test_dict_trades_preserve_side_for_directional_balance(self):
        start = datetime(2025, 1, 1, 9, 0)
        dicts = [
            {
                "side": "LONG",
                "entry_price": 20000,
                "exit_price": 20400 if i < 20 else 20080,
                "pnl": (400 if i < 20 else 80) * 10,
                "entry_dt": (start + timedelta(days=i * 3)).strftime("%Y-%m-%d %H:%M:%S"),
                "exit_dt": (start + timedelta(days=i * 3, hours=1)).strftime("%Y-%m-%d %H:%M:%S"),
                "entry_bar_index": i,
                "exit_bar_index": i + 1,
            }
            for i in range(35)
        ]
        fit = compute_fitness_from_trades(dicts, weights=self._regime_only_weights())
        assert fit.composite == pytest.approx(1.0)


class TestMonteCarloHonesty:
    def test_mc_trials_default_is_15(self):
        assert MC_TRIALS == 15

    def test_all_zero_or_crashing_trials_flagged_fragile_not_zero_cv(self):
        class _AlwaysCrash(BacktestStrategy):
            kline_type = 0
            kline_minute = 15

            def __init__(self, period=20):
                self.period = period

            def required_bars(self):
                return 1

            def on_bar(self, bar, data_store, broker):
                raise RuntimeError("boom on every bar")

        bars = [
            _bar(datetime(2026, 6, 1, 9, 0) + timedelta(minutes=15 * i),
                 20000, 20010, 19990, 20005, interval=900)
            for i in range(10)
        ]
        mean, cv = monte_carlo_robustness(_AlwaysCrash, bars, point_value=10, trials=5, seed=7)
        assert mean == 0.0
        assert cv > MC_FRAGILE_VARIANCE  # must NOT return 0.0 ("ultra-robust")
        assert math.isfinite(cv)


# ── 6. Broken regime_pipeline.evaluate_candidate ─────────────────────────────


def _metric_report(
    date_str: str,
    *,
    adx: float,
    plus_di: float,
    minus_di: float,
    pnl: float,
    side: str = "LONG",
    atr_ratio: float = 1.0,
    ema_slope: float = 10.0,
    recorded_regime: str = "unknown",
) -> dict:
    return {
        "date": date_str,
        "market_regime": {
            "adx": adx,
            "plus_di": plus_di,
            "minus_di": minus_di,
            "atr_ratio": atr_ratio,
            "ema_slope": ema_slope,
        },
        "regime_switching": {
            "effective_regime": recorded_regime,
        },
        "trades": [{"pnl": pnl, "side": side}],
    }


class TestRegimeEvaluateCandidateCounterfactual:
    def test_distinct_adx_enter_candidates_produce_distinct_fitness(self):
        # 5 noisy moderate-ADX sessions (adx=22) that LOST money, followed by
        # 6 strong-trend sessions (adx=28) that WON money.
        reports = [
            _metric_report(f"2026-07-{i + 1:02d}", adx=22.0, plus_di=28.0,
                           minus_di=14.0, pnl=-5000.0, side="LONG")
            for i in range(5)
        ] + [
            _metric_report(f"2026-07-{i + 6:02d}", adx=28.0, plus_di=32.0,
                           minus_di=12.0, pnl=10000.0, side="LONG")
            for i in range(6)
        ]
        # Loose threshold enters on noisy adx=22 losers
        loose = RegimeCandidate(adx_enter=20.0, adx_strong=26.0, confirm_sessions=1)
        # Tighter threshold skips adx=22 losers and enters on adx=28 winners
        selective = RegimeCandidate(adx_enter=25.0, adx_strong=30.0, confirm_sessions=1)
        # Too-strict threshold never enters at all (adx never > 31)
        never_enters = RegimeCandidate(adx_enter=31.0, adx_strong=36.0, confirm_sessions=2)

        f_loose = evaluate_candidate(loose, reports)
        f_selective = evaluate_candidate(selective, reports)
        f_never = evaluate_candidate(never_enters, reports)

        assert f_selective > f_loose > 0.0
        assert f_never == 0.0
        assert len({round(f_loose, 6), round(f_selective, 6), round(f_never, 6)}) == 3
        # Input reports must not be mutated
        assert all(r["regime_switching"]["effective_regime"] == "unknown" for r in reports)

    def test_confirm_sessions_and_adx_strong_affect_fitness(self):
        # Single-session false breakout (adx=27, loses -8000) then range-bound (adx=15),
        # then sustained 4-session trend (adx=27, wins +8000 each).
        reports = [
            _metric_report("2026-07-01", adx=27.0, plus_di=30.0, minus_di=12.0, pnl=-8000.0),
            _metric_report("2026-07-02", adx=15.0, plus_di=18.0, minus_di=17.0, pnl=0.0),
            _metric_report("2026-07-03", adx=27.0, plus_di=30.0, minus_di=12.0, pnl=8000.0),
            _metric_report("2026-07-04", adx=27.0, plus_di=30.0, minus_di=12.0, pnl=8000.0),
            _metric_report("2026-07-05", adx=27.0, plus_di=30.0, minus_di=12.0, pnl=8000.0),
            _metric_report("2026-07-06", adx=27.0, plus_di=30.0, minus_di=12.0, pnl=8000.0),
        ]
        # confirm=1 triggers immediately on the false breakout day 1
        fast = RegimeCandidate(adx_enter=25.0, adx_strong=35.0, confirm_sessions=1)
        # confirm=2 filters out the single-day false breakout and catches days 4-6
        confirmed = RegimeCandidate(adx_enter=25.0, adx_strong=35.0, confirm_sessions=2)
        # adx_strong=26 fast-tracks adx=27 even with confirm_sessions=2 (behaves like fast)
        fast_track = RegimeCandidate(adx_enter=25.0, adx_strong=26.0, confirm_sessions=2)

        f_fast = evaluate_candidate(fast, reports)
        f_confirmed = evaluate_candidate(confirmed, reports)
        f_fast_track = evaluate_candidate(fast_track, reports)

        assert f_confirmed > f_fast
        assert f_confirmed > f_fast_track
        assert f_fast_track != pytest.approx(f_confirmed)

    def test_opposite_side_trade_is_penalized(self):
        # Indicators predict trending-up (LONG), but recorded SHORT trades WON +10000
        # (meaning market actually dropped — predicting LONG was WRONG).
        reports = [
            _metric_report(f"2026-07-{i + 1:02d}", adx=32.0, plus_di=35.0,
                           minus_di=10.0, pnl=10000.0, side="SHORT")
            for i in range(4)
        ]
        cand = RegimeCandidate(adx_enter=25.0, adx_strong=30.0, confirm_sessions=1)
        assert evaluate_candidate(cand, reports) == 0.0

    def test_legacy_reports_without_metrics_fall_back_to_recorded_labels(self):
        reports = [
            {"regime_switching": {"effective_regime": "trending-up"}, "trades": [{"pnl": 5000}]},
            {"regime_switching": {"effective_regime": "trending-up"}, "trades": [{"pnl": 5000}]},
        ]
        cand = RegimeCandidate(adx_enter=30.0, adx_strong=38.0, confirm_sessions=3)
        score = evaluate_candidate(cand, reports)
        assert score > 0.6
