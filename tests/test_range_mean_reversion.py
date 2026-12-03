"""Unit & integration tests for RangeMeanReversionStrategy.

Covers:
1. Canonical family classification (``"mean_reversion"``) and portfolio catalog discovery.
2. Pure-Python / no-``bb.std`` / BacktestStrategy interface compliance.
3. Immediate ``broker.exit("ExitLong"/"ExitShort", ..., stop=..., limit=...)`` pairing
   on both Long and Short range-bound entries, plus ``effective_entry_price()`` re-anchoring.
4. Suppression of entries during strong trends (``ADX >= adx_max``) and shock bars.
5. Time-stop exit after ``max_hold_bars``.
6. Mid-position crash-restart recovery (fresh strategy instance reconstructs stop/limit
   protection via ``broker.effective_entry_price()`` for both Long and Short positions)
   and ``get_state()`` / ``restore_state()`` round-trip.
7. End-to-end execution inside ``PortfolioCoordinator`` (1m bar feed, ``range-bound``
   Mode B regime overlay multiplier, and live tick-level TP/SL flatten).
"""

from __future__ import annotations

import inspect
import math
from datetime import datetime, timedelta

import pytest

from scripts.run_portfolio import build_strategy_catalog
from src.backtest.broker import OrderSide, SimulatedBroker
from src.backtest.engine import BacktestEngine
from src.evolution.family_roster import classify_strategy_family
from src.live.live_runner import LiveRunner
from src.market_data.data_store import DataStore
from src.market_data.models import Bar
from src.portfolio.coordinator import STATE_FILENAME, PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec
from src.strategy.examples import range_mean_reversion as rmr_mod
from src.strategy.examples.range_mean_reversion import RangeMeanReversionStrategy
from src.strategy.indicators.adx import adx
from src.strategy.indicators.bollinger import bollinger_bands
from src.strategy.indicators.rsi import rsi


def _make_bar(
    idx: int,
    open_: int,
    high: int,
    low: int,
    close: int,
    *,
    interval: int = 3600,
    start: datetime = datetime(2026, 1, 5, 9, 0),
    symbol: str = "TMF00",
) -> Bar:
    return Bar(
        symbol=symbol,
        dt=start + timedelta(seconds=idx * interval),
        open=int(open_),
        high=int(high),
        low=int(low),
        close=int(close),
        volume=1000,
        interval=interval,
    )


def _build_range_series_with_oversold_rebound(
    *,
    base: int = 25000,
    amp: int = 50,
    interval: int = 3600,
) -> list[Bar]:
    """Deterministic low-ADX oscillating range ending with an RSI oversold hook-up."""
    bars: list[Bar] = []
    # 72 bars (12 full 6-bar cycles) of symmetric chop -> keeps ADX well below 18
    for i in range(72):
        c = round(base + amp * math.sin(2.0 * math.pi * i / 6.0))
        o = bars[-1].close if bars else c
        hi = max(o, c) + 30
        lo = min(o, c) - 30
        bars.append(_make_bar(i, o, hi, lo, c, interval=interval))

    # Controlled 4-bar dip to push RSI < 35 while keeping ADX < 25 and close <= bb.middle
    dip_offsets = [-45, -50, -55, -50]
    idx = len(bars)
    for d in dip_offsets:
        o = bars[-1].close
        c = o + d
        bars.append(_make_bar(idx, o, max(o, c) + 20, min(o, c) - 20, c, interval=interval))
        idx += 1

    # Rebound candle: hooks RSI back >= 35 while close remains <= bb.middle
    o = bars[-1].close
    c = o + 65
    bars.append(_make_bar(idx, o, c + 15, o - 15, c, interval=interval))
    return bars


def _build_range_series_with_overbought_rejection(
    *,
    base: int = 25000,
    amp: int = 50,
    interval: int = 3600,
) -> list[Bar]:
    """Deterministic low-ADX oscillating range ending with an RSI overbought hook-down."""
    bars: list[Bar] = []
    for i in range(72):
        c = round(base - amp * math.sin(2.0 * math.pi * i / 6.0))
        o = bars[-1].close if bars else c
        hi = max(o, c) + 30
        lo = min(o, c) - 30
        bars.append(_make_bar(i, o, hi, lo, c, interval=interval))

    # Exact mirror of the oversold dip -> pushes RSI > 65 while keeping ADX < 25
    rally_offsets = [45, 50, 55, 50]
    idx = len(bars)
    for d in rally_offsets:
        o = bars[-1].close
        c = o + d
        bars.append(_make_bar(idx, o, max(o, c) + 20, min(o, c) - 20, c, interval=interval))
        idx += 1

    # Pullback candle: hooks RSI back <= 65 while close remains >= bb.middle
    o = bars[-1].close
    c = o - 65
    bars.append(_make_bar(idx, o, o + 15, c - 15, c, interval=interval))
    return bars


def _build_strong_trend_series(*, direction: int = 1, n: int = 90) -> list[Bar]:
    """Steady monotonic trend (ADX >> 35) with small counter-trend pullbacks."""
    bars: list[Bar] = []
    price = 25000
    for i in range(n):
        # Occasional brief pullback inside an overwhelming trend
        if i in (62, 63, 75, 76):
            delta = -direction * 40
        else:
            delta = direction * 75
        o = price
        c = price + delta
        hi = max(o, c) + 15
        lo = min(o, c) - 15
        bars.append(_make_bar(i, o, hi, lo, c))
        price = c
    return bars


class TestClassificationAndDiscovery:
    def test_classifies_as_mean_reversion(self):
        assert RangeMeanReversionStrategy.display_name == "RangeMeanReversion"
        assert classify_strategy_family(RangeMeanReversionStrategy) == "mean_reversion"
        assert classify_strategy_family("RangeMeanReversion") == "mean_reversion"
        assert classify_strategy_family("RangeMeanReversionStrategy") == "mean_reversion"

    def test_discovered_by_portfolio_catalog(self):
        catalog = build_strategy_catalog()
        assert "RangeMeanReversionStrategy" in catalog
        assert "RangeMeanReversion" in catalog
        assert catalog["RangeMeanReversionStrategy"] is RangeMeanReversionStrategy
        assert catalog["RangeMeanReversion"] is RangeMeanReversionStrategy

    def test_conventions_pure_python_and_no_bb_std(self):
        strat = RangeMeanReversionStrategy(adx_max=22.0, sl_atr_mult=2.0, kline_minute=15)
        assert strat.kline_type == 0
        assert strat.kline_minute == 15
        assert strat.adx_max == 22.0
        assert strat.sl_atr_mult == 2.0
        assert strat.required_bars() >= 30

        src = inspect.getsource(rmr_mod)
        assert "bb.std" not in src
        assert "import numpy" not in src
        assert "import pandas" not in src


class TestRangeEntryAndImmediateBracketExits:
    def test_enters_long_in_range_with_immediate_exit_bracket(self):
        bars = _build_range_series_with_oversold_rebound()
        closes = [b.close for b in bars]
        highs = [b.high for b in bars]
        lows = [b.low for b in bars]

        # Sanity-check fixture actually produces the intended low-ADX RSI hook-up
        assert adx(highs, lows, closes, 14) < 25.0
        assert rsi(closes[:-1], 14) < 35.0 <= rsi(closes, 14)
        bb = bollinger_bands(closes, 20, 2.0)
        assert bars[-1].close <= bb.middle

        ds = DataStore(max_bars=500)
        broker = SimulatedBroker(point_value=10, fill_mode="next_open")
        ctx = broker.context
        strat = RangeMeanReversionStrategy()

        for b in bars[:-1]:
            ds.add_bar(b)
        # Feed final signal bar cleanly from flat state
        signal_bar = bars[-1]
        ds.add_bar(signal_bar)
        strat.on_bar(signal_bar, ds, ctx)

        assert len(broker._pending_entries) == 1
        entry = broker._pending_entries[0]
        assert entry.tag == "Long"
        assert entry.side == OrderSide.LONG

        assert len(broker._pending_exits) == 1
        ex = broker._pending_exits[0]
        assert ex.tag == "ExitLong"
        assert ex.from_entry == "Long"
        assert ex.stop is not None and ex.limit is not None
        assert 0 < ex.stop < signal_bar.close < ex.limit

        # Fill on next bar open at a different price -> bracket re-anchors to effective_entry_price()
        fill_open = signal_bar.close + 30
        next_bar = _make_bar(len(bars), fill_open, fill_open + 20, fill_open - 20, fill_open + 5)
        ds.add_bar(next_bar)
        broker.on_bar_open(len(bars), next_bar.open)
        assert broker.position_size == 1
        assert broker.effective_entry_price() == fill_open

        prev_stop = ex.stop
        strat.on_bar(next_bar, ds, ctx)
        updated_exit = broker._pending_exits[0]
        assert updated_exit.tag == "ExitLong"
        assert updated_exit.from_entry == "Long"
        assert updated_exit.stop > prev_stop  # shifted upward with higher actual fill
        assert updated_exit.stop < fill_open < updated_exit.limit

    def test_enters_short_in_range_with_immediate_exit_bracket(self):
        bars = _build_range_series_with_overbought_rejection()
        closes = [b.close for b in bars]
        highs = [b.high for b in bars]
        lows = [b.low for b in bars]

        assert adx(highs, lows, closes, 14) < 25.0
        assert rsi(closes[:-1], 14) > 65.0 >= rsi(closes, 14)
        bb = bollinger_bands(closes, 20, 2.0)
        assert bars[-1].close >= bb.middle

        ds = DataStore(max_bars=500)
        broker = SimulatedBroker(point_value=10, fill_mode="next_open")
        ctx = broker.context
        strat = RangeMeanReversionStrategy()

        for b in bars[:-1]:
            ds.add_bar(b)
        signal_bar = bars[-1]
        ds.add_bar(signal_bar)
        strat.on_bar(signal_bar, ds, ctx)

        assert len(broker._pending_entries) == 1
        entry = broker._pending_entries[0]
        assert entry.tag == "Short"
        assert entry.side == OrderSide.SHORT

        assert len(broker._pending_exits) == 1
        ex = broker._pending_exits[0]
        assert ex.tag == "ExitShort"
        assert ex.from_entry == "Short"
        assert ex.stop is not None and ex.limit is not None
        assert 0 < ex.limit < signal_bar.close < ex.stop

    def test_time_stop_closes_stagnant_position(self):
        bars = _build_range_series_with_oversold_rebound()
        # Append 10 flat bars inside bracket so neither SL nor TP triggers
        anchor = bars[-1].close
        for k in range(10):
            bars.append(_make_bar(len(bars), anchor, anchor + 10, anchor - 10, anchor))

        strat = RangeMeanReversionStrategy(max_hold_bars=5, sl_atr_mult=3.0)
        eng = BacktestEngine(
            strat,
            point_value=10,
            fill_mode="next_open",
            cost_per_rt_twd=70.0,
            ambiguous_bar_policy="stop_first",
        )
        res = eng.run(bars)
        assert any(t.exit_tag == "TimeStop" for t in res.trades)


class TestRegimeAndVolatilityGuards:
    def test_suppresses_entries_during_strong_uptrend_and_downtrend(self):
        for direction in (1, -1):
            bars = _build_strong_trend_series(direction=direction, n=90)
            highs = [b.high for b in bars]
            lows = [b.low for b in bars]
            closes = [b.close for b in bars]
            assert adx(highs, lows, closes, 14) > 35.0

            strat = RangeMeanReversionStrategy(adx_max=25.0)
            eng = BacktestEngine(
                strat,
                point_value=10,
                fill_mode="next_open",
                cost_per_rt_twd=70.0,
                ambiguous_bar_policy="stop_first",
            )
            res = eng.run(bars)
            assert len(res.trades) == 0

    def test_suppresses_entry_on_shock_bar(self):
        bars = _build_range_series_with_oversold_rebound()
        # Replace signal bar with an abnormally wide crash-knife candle (> 3x ATR)
        last = bars[-1]
        shock_bar = _make_bar(
            len(bars) - 1,
            last.open,
            last.close + 400,
            last.open - 400,
            last.close,
        )
        ds = DataStore(max_bars=500)
        for b in bars[:-1]:
            ds.add_bar(b)
        ds.add_bar(shock_bar)

        broker = SimulatedBroker(point_value=10, fill_mode="next_open")
        strat = RangeMeanReversionStrategy(max_bar_atr_mult=3.0)
        strat.on_bar(shock_bar, ds, broker.context)
        assert broker._pending_entries == []

    def test_suppresses_entry_when_bb_width_exceeds_cap(self):
        bars = _build_range_series_with_oversold_rebound()
        ds = DataStore(max_bars=500)
        for b in bars:
            ds.add_bar(b)

        broker = SimulatedBroker(point_value=10, fill_mode="next_open")
        # Very tight BB width cap (0.1%) blocks the entry even though ADX/RSI pass
        strat = RangeMeanReversionStrategy(max_bb_width_pct=0.001)
        strat.on_bar(bars[-1], ds, broker.context)
        assert broker._pending_entries == []

    def test_same_bar_exit_resets_state_and_enforces_cooldown(self):
        bars = _build_range_series_with_oversold_rebound()
        ds = DataStore(max_bars=500)
        for b in bars[:-1]:
            ds.add_bar(b)

        broker = SimulatedBroker(point_value=10, fill_mode="next_open")
        strat = RangeMeanReversionStrategy(cooldown_bars=2)
        ds.add_bar(bars[-1])
        strat.on_bar(bars[-1], ds, broker.context)
        assert len(broker._pending_entries) == 1
        assert len(broker._pending_exits) == 1
        stop_px = broker._pending_exits[0].stop

        # Next bar opens, fills Long, and immediately hits stop intra-bar
        fill_bar = _make_bar(len(bars), bars[-1].close, bars[-1].close + 5, stop_px - 10, stop_px - 5)
        ds.add_bar(fill_bar)
        broker.on_bar_open(len(bars), fill_bar.open)
        broker.check_exits(len(bars), fill_bar.open, fill_bar.high, fill_bar.low, fill_bar.close)
        assert broker.position_size == 0
        assert len(broker.trades) == 1

        strat.on_bar(fill_bar, ds, broker.context)
        assert strat._position_side is None
        assert strat._stop_price == 0
        assert strat._cooldown_elapsed == 0


class TestMidPositionRestartRecovery:
    @pytest.mark.parametrize("side,entry_tag,expected_exit_tag", [
        (OrderSide.LONG, "Long", "ExitLong"),
        (OrderSide.SHORT, "Short", "ExitShort"),
    ])
    def test_fresh_instance_reconstructs_bracket_from_effective_entry_price(
        self,
        side: OrderSide,
        entry_tag: str,
        expected_exit_tag: str,
    ):
        bars = _build_range_series_with_oversold_rebound()
        ds = DataStore(max_bars=500)
        for b in bars:
            ds.add_bar(b)

        # Simulate broker restored mid-position after crash with NO pending exits
        # and a confirmed real exchange fill price different from simulated entry.
        broker = SimulatedBroker(point_value=10, fill_mode="on_close")
        broker.position_size = 1
        broker.position_side = side
        broker.entry_tag = entry_tag
        broker.entry_price = bars[-1].close
        broker.entry_bar_index = len(bars) - 2
        real_fill = bars[-1].close + (25 if side == OrderSide.LONG else -25)
        assert broker.try_set_real_entry_price(real_fill, broker.entry_bar_index)
        assert broker.effective_entry_price() == real_fill
        assert broker._pending_exits == []

        # Brand-new strategy instance (zero in-memory state from prior process)
        fresh = RangeMeanReversionStrategy(sl_atr_mult=1.5, min_tp_atr_mult=1.0)
        fresh.on_bar(bars[-1], ds, broker.context)

        # Must immediately reconstruct protective stop + target anchored to real_fill
        assert len(broker._pending_exits) == 1
        ex = broker._pending_exits[0]
        assert ex.tag == expected_exit_tag
        assert ex.from_entry == entry_tag
        assert ex.stop is not None and ex.limit is not None
        if side == OrderSide.LONG:
            assert 0 < ex.stop < real_fill < ex.limit
        else:
            assert 0 < ex.limit < real_fill < ex.stop

    def test_get_state_and_restore_state_round_trip(self):
        s1 = RangeMeanReversionStrategy(cooldown_bars=2)
        s1._position_side = OrderSide.SHORT
        s1._entry_price = 25100
        s1._signal_atr = 90.0
        s1._stop_price = 25235
        s1._target_price = 24800
        s1._bars_held = 7
        s1._was_in_position = True
        s1._cooldown_elapsed = 0

        saved = s1.get_state()
        assert "cooldown_bars" not in saved

        # Restore into new instance configured with different static cooldown_bars
        s2 = RangeMeanReversionStrategy(cooldown_bars=5)
        s2.restore_state(saved)
        assert s2.cooldown_bars == 5  # static config preserved
        assert s2._position_side == OrderSide.SHORT
        assert s2._entry_price == 25100
        assert s2._signal_atr == pytest.approx(90.0)
        assert s2._stop_price == 25235
        assert s2._target_price == 24800
        assert s2._bars_held == 7
        assert s2._was_in_position is True
        assert s2._cooldown_elapsed == 0


class TestPortfolioCoordinatorEndToEnd:
    def test_runs_cleanly_inside_portfolio_coordinator_with_range_overlay_and_tick_exit(
        self, tmp_path
    ):
        sent_orders: list[NetOrderIntent] = []
        holder: dict = {}

        def _exec(intent: NetOrderIntent) -> str:
            sent_orders.append(intent)
            holder["coord"].acknowledge_simulated_fill()
            return f"SEQ-{len(sent_orders)}"

        # Use 1m bars for fast deterministic end-to-end sleeve execution in coordinator
        strat = RangeMeanReversionStrategy(kline_minute=1)
        runner = LiveRunner(
            strategy=strat,
            symbol="TMF00",
            point_value=10,
            log_dir=str(tmp_path / "live"),
            bot_name="range_mr",
            strategy_display_name=strat.display_name,
        )
        spec = SleeveSpec(
            sleeve_id="range_mr",
            strategy_name="RangeMeanReversion",
            symbol="TMF00",
            family="",  # auto-inferred via classify_strategy_family
            execution_mode="real",
            base_weight=1.0,
            max_lots=1,
        )
        cfg = PortfolioRiskConfig(
            symbol="TMF00",
            point_value=10,
            max_net_lots=2,
            enable_regime_overlay=True,
            enable_inv_vol_weights=False,
        )
        coord = PortfolioCoordinator(
            risk_config=cfg,
            specs=[spec],
            sleeves={"range_mr": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=_exec,
        )
        holder["coord"] = coord
        coord.start_all()
        coord.set_regime("range-bound", source="test")

        bars_1m = _build_range_series_with_oversold_rebound(interval=60)
        for b in bars_1m:
            coord.on_1m_bar(b, now=b.dt)

        # Should have entered Long with mean_reversion 1.25x range-bound weight -> +1 net lot
        assert runner.broker.position_size == 1
        assert runner.broker.position_side == OrderSide.LONG
        assert coord.current_real_net_qty == 1
        assert len(sent_orders) >= 1
        assert sent_orders[-1].buy_sell == "BUY"

        # Verify overlay classified sleeve as mean_reversion with 1.25x range-bound multiplier
        contrib = coord._last_plan.contributions[0]
        assert contrib.family == "mean_reversion"
        assert contrib.regime_mult == pytest.approx(1.25)

        # Verify immediate tick-level exit works via the armed broker.exit(stop=..., limit=...)
        armed = runner.broker._pending_exits[0]
        assert armed.tag == "ExitLong"
        assert armed.limit is not None
        exit_intent = coord.on_tick(
            int(armed.limit) + 5,
            qty=2,
            bid=int(armed.limit) + 4,
            ask=int(armed.limit) + 5,
            tick_dt="2026-01-05 11:00:10",
            now=bars_1m[-1].dt + timedelta(seconds=10),
        )
        assert exit_intent is not None
        assert exit_intent.buy_sell == "SELL"
        assert coord.current_real_net_qty == 0
        assert runner.broker.position_size == 0

        snap = coord.stop_all(keep_position=False, now=bars_1m[-1].dt + timedelta(minutes=1))
        assert (tmp_path / "portfolio" / STATE_FILENAME).is_file()
        assert snap.current_real_net_qty == 0
        assert snap.sleeves[0]["trades"] >= 1
