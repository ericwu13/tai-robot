"""Comprehensive unit & integration tests for Single-SKCOM PortfolioCoordinator (Branch 4).

Covers:
1. Internal netting (Long +1 + Short -1 -> net 0, zero broker orders, netted_lots_saved tracked).
2. Real fractional sizing (0.5 + 0.5 = 1 lot — qty_scale=0.5 actually works!).
3. Same-strategy deduplication (Regime sleeve + identical static sleeve capped at 1 lot).
4. Mode B Regime Overlay (trending-up mutes short; trending-down mutes long & scales short 1.5x;
   range-bound halves both -> fractional aggregation).
5. File risk_off (signal.json: bearish clamps net long <= 0 while keeping profitable
   short sleeves intact; critical / calendar FOMC flattens everything to 0).
6. Hard account max_net_lots cap + unified daily_loss_limit_ntd (blocks risk-increasing entries
   while ALWAYS permitting risk-reducing exits/flattens!).
7. Multi-timeframe single-feed fan-out (1m + 15m sleeves fed from ONE on_1m_bar stream +
   tick exit).
8. Paper + Real sleeves coexisting in ONE process (paper sleeves write session.json/trades
   with zero impact on real broker target).
9. Sole-owner account OI reconciliation mismatch -> safe halt (guard.halted is True).
10. YAML config loader + scripts/run_portfolio.py --mode replay end-to-end test.
"""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.run_portfolio import (
    build_coordinator_from_config,
    main as portfolio_main,
    observe_portfolio_broker_loss,
    real_mode_ack_error,
    run_replay,
    service_operator_stop,
)
from src.backtest.broker import BrokerContext, Order, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.account_monitor import AccountMonitor
from src.live.live_runner import LiveRunner
from src.live.loss_baseline import DailyLossBaseline
from src.market_data.models import Bar
from src.news.signal_file import SignalLedger
from src.portfolio.config_loader import load_portfolio_config
from src.regime.state_machine import RegimeConfig
from src.portfolio.coordinator import (
    NET_ORDERS_FILENAME,
    STATE_FILENAME,
    PortfolioCoordinator,
    PortfolioStartRefused,
    session_end_flatten_due,
)
from src.portfolio.models import (
    HARD_ZERO_REGIME_MULTIPLIERS,
    NetOrderIntent,
    PortfolioOverlayState,
    PortfolioRiskConfig,
    SleeveSpec,
)
from src.portfolio.overlay import (
    compute_causal_inv_vol_multipliers,
    compute_net_target,
    session_from_dt,
    update_drawdown_throttle,
)

TZ_TPE = timezone(timedelta(hours=8))


class _AlwaysLong1m(BacktestStrategy):
    display_name = "AlwaysLong1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


class _ShortAt1344(BacktestStrategy):
    """Enters short only on the 13:44 bar, after the day flatten has latched."""

    display_name = "ShortAt1344"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if bar.dt.hour == 13 and bar.dt.minute == 44 and broker.position_size == 0:
            broker.entry("Short", OrderSide.SHORT, qty=1)


class _AlwaysShort1m(BacktestStrategy):
    display_name = "AlwaysShort1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Short", OrderSide.SHORT, qty=1)


class _ExitOnDrop1m(BacktestStrategy):
    display_name = "ExitOnDrop1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.close >= 41000:
            broker.entry("Long", OrderSide.LONG, qty=1)
            broker.exit("SL", "Long", stop=40900)
        elif broker.position_size > 0 and bar.close < 40950:
            broker.close("Long", "SignalExit")


class _HoldOnce(BacktestStrategy):
    """Enters once, then stays flat until allow_entry is set again."""

    display_name = "HoldOnce"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.allow_entry = True

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and self.allow_entry:
            broker.entry("Long", OrderSide.LONG, qty=1)
            self.allow_entry = False


class _Swing15mLong(BacktestStrategy):
    display_name = "Swing15mLong"
    kline_type = 0
    kline_minute = 15

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long15", OrderSide.LONG, qty=1)


class TestPureOverlayAndNettingMath:
    def test_max_net_lots_one_clamps_both_directions(self):
        cfg = PortfolioRiskConfig(
            max_net_lots=1, max_gross_lots=6, max_same_strategy_lots=2,
            enable_regime_overlay=False,
        )
        specs = [
            SleeveSpec("a", "LongA", family="pullback_long", execution_mode="real"),
            SleeveSpec("b", "LongB", family="mtf_trend", execution_mode="real"),
        ]
        long = compute_net_target({"a": 1, "b": 1}, specs, cfg, PortfolioOverlayState())
        assert long.target_net_qty == 1
        assert long.clamped_by_max_net is True
        assert "max_net_cap=1" in long.reason
        short_specs = [
            SleeveSpec("a", "ShortA", family="breakout_short", execution_mode="real"),
            SleeveSpec("b", "ShortB", family="mtf_trend", execution_mode="real"),
        ]
        short = compute_net_target(
            {"a": -1, "b": -1}, short_specs, cfg, PortfolioOverlayState(),
        )
        assert short.target_net_qty == -1
        assert short.clamped_by_max_net is True
        one = compute_net_target({"a": 1, "b": 0}, specs, cfg, PortfolioOverlayState())
        assert one.target_net_qty == 1
        assert one.clamped_by_max_net is False

    def test_internal_netting_cancels_opposing_sleeves_at_zero_cost(self):
        cfg = PortfolioRiskConfig(max_net_lots=3, enable_regime_overlay=False)
        specs = [
            SleeveSpec("long_1", "DynamicExitPullbackStrategyV2", family="pullback_long", execution_mode="real"),
            SleeveSpec("short_1", "BollingerBreakoutATRShortOnly", family="breakout_short", execution_mode="real"),
        ]
        plan = compute_net_target({"long_1": 1, "short_1": -1}, specs, cfg, PortfolioOverlayState())
        assert plan.target_net_qty == 0
        assert plan.netted_lots_saved == pytest.approx(1.0)
        assert plan.gross_real_lots == pytest.approx(2.0)

    def test_fractional_weights_sum_before_rounding(self):
        cfg = PortfolioRiskConfig(max_net_lots=3, enable_regime_overlay=True)
        specs = [
            SleeveSpec("pb_1", "PullbackA", family="pullback_long", execution_mode="real", base_weight=1.0),
            SleeveSpec("mtf_1", "MTFMacdBB", family="mtf_trend", execution_mode="real", base_weight=1.0),
        ]
        # In range-bound, each gets 0.5x -> 0.5 + 0.5 = 1.0 net lot (instead of 1 + 1 = 2)!
        ov = PortfolioOverlayState(regime="range-bound")
        plan = compute_net_target({"pb_1": 1, "mtf_1": 1}, specs, cfg, ov)
        assert plan.post_overlay_sum == pytest.approx(1.0)
        assert plan.target_net_qty == 1

    def test_same_strategy_dedup_prevents_regime_plus_static_double_count(self):
        cfg = PortfolioRiskConfig(max_net_lots=3, max_same_strategy_lots=1, enable_regime_overlay=False)
        specs = [
            SleeveSpec("static_dep", "DynamicExitPullbackStrategyV2", family="pullback_long", execution_mode="real"),
            SleeveSpec("regime_bot", "RegimeSwitcher", family="pullback_long", execution_mode="real", role="regime_sleeve"),
        ]
        # Regime sleeve currently deployed the exact same DynamicExitPullbackStrategyV2!
        plan = compute_net_target(
            {"static_dep": 1, "regime_bot": 1},
            specs,
            cfg,
            PortfolioOverlayState(),
            active_strategy_by_sleeve={
                "static_dep": "DynamicExitPullbackStrategyV2",
                "regime_bot": "DynamicExitPullbackStrategyV2",
            },
        )
        assert plan.target_net_qty == 1
        assert plan.deduped_lots_saved == pytest.approx(1.0)

    def test_mode_b_regime_overlay_and_directional_streaming_risk_gate(self):
        cfg = PortfolioRiskConfig(max_net_lots=3, enable_regime_overlay=True, enable_streaming_risk_gate=True)
        specs = [
            SleeveSpec("pb_long", "DynamicExitPullbackStrategyV2", family="pullback_long", execution_mode="real"),
            SleeveSpec("bb_short", "BollingerBreakoutATRShortOnly", family="breakout_short", execution_mode="real"),
        ]
        # Default S6 Asymmetric Soft-Tilt: BOTH Long and Short stay alive simultaneously!
        # trending-up: long=1.0x, short=0.5x -> +1.0 - 0.5 = +0.5 -> rounds to +1 (netted 0.5!)
        p_up = compute_net_target(
            {"pb_long": 1, "bb_short": -1}, specs, cfg, PortfolioOverlayState(regime="trending-up")
        )
        assert p_up.post_overlay_sum == pytest.approx(0.5)
        assert p_up.netted_lots_saved == pytest.approx(0.5)
        assert p_up.target_net_qty == 1

        # Even in trending-up, when long is flat, short hedge still fires (-0.5 -> -1) with zero manual switch!
        p_up_short_only = compute_net_target(
            {"pb_long": 0, "bb_short": -1}, specs, cfg, PortfolioOverlayState(regime="trending-up")
        )
        assert p_up_short_only.target_net_qty == -1

        # trending-down: soft-tilt long=0.25x, short=1.5x -> +0.25 - 1.5 = -1.25 -> -1; short-only -> -1.5 -> -2
        p_dn_soft = compute_net_target(
            {"pb_long": 1, "bb_short": -1}, specs, cfg, PortfolioOverlayState(regime="trending-down")
        )
        assert p_dn_soft.post_overlay_sum == pytest.approx(-1.25)
        assert p_dn_soft.target_net_qty == -1

        # Optional S5 Hard-Zero multipliers mute counter-trend completely -> -1.5 -> -2
        cfg_hard = PortfolioRiskConfig(
            max_net_lots=3,
            enable_regime_overlay=True,
            regime_multipliers=HARD_ZERO_REGIME_MULTIPLIERS,
        )
        p_dn = compute_net_target(
            {"pb_long": 1, "bb_short": -1}, specs, cfg_hard, PortfolioOverlayState(regime="trending-down")
        )
        assert p_dn.post_overlay_sum == pytest.approx(-1.5)
        assert p_dn.target_net_qty == -2

        # Bearish streaming risk_off during trending-up: clamps net LONG to 0!
        p_ro_long = compute_net_target(
            {"pb_long": 1, "bb_short": 0},
            specs,
            cfg,
            PortfolioOverlayState(regime="trending-up", risk_off_direction="bearish", risk_off_source="W2"),
        )
        assert p_ro_long.target_net_qty == 0
        assert p_ro_long.clamped_by_risk_gate is True

        # Bearish streaming risk_off during trending-down: KEEPS profitable SHORT (-2) intact!
        p_ro_short = compute_net_target(
            {"pb_long": 0, "bb_short": -1},
            specs,
            cfg,
            PortfolioOverlayState(regime="trending-down", risk_off_direction="bearish", risk_off_source="W2"),
        )
        assert p_ro_short.target_net_qty == -2
        assert p_ro_short.clamped_by_risk_gate is False

        # Calendar FOMC sit-out flattens everything to 0!
        p_cal = compute_net_target(
            {"pb_long": 0, "bb_short": -1},
            specs,
            cfg,
            PortfolioOverlayState(regime="trending-down", calendar_sit_out=True, calendar_event_name="FOMC"),
        )
        assert p_cal.target_net_qty == 0
        assert p_cal.clamped_by_risk_gate is True

    def test_sleeve_session_gate_day_vs_night(self):
        cfg = PortfolioRiskConfig(max_net_lots=3, enable_regime_overlay=False)
        specs = [
            SleeveSpec(
                "night_long", "DEPV3Evo1", family="pullback_long", execution_mode="real",
                allowed_sessions=("NIGHT",),
            ),
            SleeveSpec(
                "all_short", "BbandSmaShortV3", family="short_other", execution_mode="real",
                allowed_sessions=("DAY", "NIGHT"),
            ),
        ]
        assert session_from_dt(datetime(2026, 12, 1, 10, 0)) == "DAY"
        assert session_from_dt(datetime(2026, 12, 1, 21, 0)) == "NIGHT"

        # During DAY: night_long is gated out -> only all_short (-1) executes!
        p_day = compute_net_target(
            {"night_long": 1, "all_short": -1}, specs, cfg, PortfolioOverlayState(), current_session="DAY"
        )
        assert p_day.target_net_qty == -1
        c_night = [c for c in p_day.contributions if c.sleeve_id == "night_long"][0]
        assert c_night.session_gated is True
        assert c_night.effective_weight == 0.0

        # During NIGHT: both are active -> +1 and -1 net internally to 0!
        p_ngt = compute_net_target(
            {"night_long": 1, "all_short": -1}, specs, cfg, PortfolioOverlayState(), current_session="NIGHT"
        )
        assert p_ngt.target_net_qty == 0
        assert p_ngt.netted_lots_saved == pytest.approx(1.0)

    def test_closed_clock_gates_single_session_and_keeps_dual(self):
        cfg = PortfolioRiskConfig(max_net_lots=3, enable_regime_overlay=False)
        night = [
            SleeveSpec(
                "night_long", "DEPV3Evo1", family="pullback_long",
                execution_mode="real", allowed_sessions=("NIGHT",),
            ),
        ]
        dual = [
            SleeveSpec(
                "all_short", "BbandSmaShortV3", family="short_other",
                execution_mode="real", allowed_sessions=("DAY", "NIGHT"),
            ),
        ]
        # Weekday afternoon gap, post-night gap, and Saturday morning.
        closed = (
            datetime(2026, 12, 3, 14, 50),
            datetime(2026, 12, 3, 5, 30),
            datetime(2026, 12, 5, 10, 0),
        )
        open_dual = compute_net_target(
            {"all_short": 1}, dual, cfg, PortfolioOverlayState(), current_session="NIGHT",
        )
        for moment in closed:
            label = session_from_dt(moment)
            assert label == ""
            p_night = compute_net_target(
                {"night_long": 1}, night, cfg, PortfolioOverlayState(), current_session=label,
            )
            assert p_night.target_net_qty == 0
            assert p_night.contributions[0].session_gated is True
            p_dual = compute_net_target(
                {"all_short": 1}, dual, cfg, PortfolioOverlayState(), current_session=label,
            )
            assert p_dual.target_net_qty == open_dual.target_net_qty == 1
            assert p_dual.contributions[0].session_gated is False

    def test_wednesday_afternoon_catchup_is_tuesday_night(self, tmp_path):
        spec = SleeveSpec("s", "AlwaysLong1m", family="pullback_long", execution_mode="real")
        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="s",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, max_net_lots=2,
                enable_regime_overlay=False,
            ),
            specs=[spec],
            sleeves={"s": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="paper",
            regime_config=RegimeConfig(enabled=True),
        )
        coord.start_all()
        seen: dict[str, tuple[str, str]] = {}

        def _capture(open_date, slot, vote_directions=None, vote_sources=None):
            seen["session"] = (open_date, slot)
            return None

        coord.regime_manager.classify_session = _capture
        coord.on_regime_poll(now=datetime(2026, 12, 2, 14, 30))
        assert seen["session"] == ("2026-12-01", "NIGHT")

    def test_causal_inverse_vol_risk_parity(self):
        # Strictly causal: low-vol sleeve gets higher weight, high-vol gets lower weight; future date ignored!
        daily = {
            "low_vol": {
                "2026-11-01": 500, "2026-11-02": -500, "2026-11-03": 600,
                "2026-11-04": -400, "2026-11-05": 500, "2026-11-06": -500,
                "2026-11-10": 999_999,  # future date relative to as_of_date -> MUST BE IGNORED
            },
            "high_vol": {
                "2026-11-01": 4000, "2026-11-02": -4000, "2026-11-03": 4200,
                "2026-11-04": -3800, "2026-11-05": 4000, "2026-11-06": -4000,
            },
        }
        mults = compute_causal_inv_vol_multipliers(
            daily, ["low_vol", "high_vol"], as_of_date="2026-11-07", lookback_days=20
        )
        assert mults["low_vol"] > mults["high_vol"]
        assert (mults["low_vol"] + mults["high_vol"]) / 2.0 == pytest.approx(1.0, abs=0.01)

        # Verify compute_net_target applies inv_vol_multipliers
        cfg = PortfolioRiskConfig(max_net_lots=5, enable_regime_overlay=False, enable_inv_vol_weights=True)
        specs = [
            SleeveSpec("low_vol", "ShortV3", execution_mode="real", base_weight=1.0),
            SleeveSpec("high_vol", "BBATR", execution_mode="real", base_weight=1.0),
        ]
        ov = PortfolioOverlayState(inv_vol_multipliers=mults)
        plan = compute_net_target({"low_vol": 1, "high_vol": -1}, specs, cfg, ov)
        # low_vol (+1 * ~1.67) + high_vol (-1 * ~0.33) -> net positive!
        assert plan.post_overlay_sum > 0.5
        assert plan.target_net_qty >= 1

    def test_staircase_drawdown_throttle_hysteresis_and_persistence(self, tmp_path):
        cfg = PortfolioRiskConfig(
            max_net_lots=4,
            enable_regime_overlay=False,
            dd_throttle_enabled=True,
            dd_throttle_l1_twd=15_000.0,
            dd_throttle_l1_mult=0.5,
            dd_throttle_l2_twd=30_000.0,
            dd_throttle_l2_mult=0.25,
            dd_throttle_recovery_ratio=0.5,
        )
        ov = PortfolioOverlayState(equity_peak_twd=50_000.0, cumulative_realized_pnl_twd=50_000.0)
        assert update_drawdown_throttle(ov, cfg) == pytest.approx(1.0)

        # Drawdown hits 16k (>= L1 15k) -> throttles to 0.5x
        ov.cumulative_realized_pnl_twd = 34_000.0
        assert update_drawdown_throttle(ov, cfg) == pytest.approx(0.5)

        # Partial bounce to DD=10k (> 0.5*15k=7.5k) -> hysteresis keeps 0.5x!
        ov.cumulative_realized_pnl_twd = 40_000.0
        assert update_drawdown_throttle(ov, cfg) == pytest.approx(0.5)

        # Deeper drop to DD=32k (>= L2 30k) -> throttles to 0.25x
        ov.cumulative_realized_pnl_twd = 18_000.0
        assert update_drawdown_throttle(ov, cfg) == pytest.approx(0.25)

        # Apply to compute_net_target: 4 distinct sleeves (4.0 lots) * 0.25x = 1.0 net lot!
        specs = [
            SleeveSpec("s1", "StratA", execution_mode="real", base_weight=1.0),
            SleeveSpec("s2", "StratB", execution_mode="real", base_weight=1.0),
            SleeveSpec("s3", "StratC", execution_mode="real", base_weight=1.0),
            SleeveSpec("s4", "StratD", execution_mode="real", base_weight=1.0),
        ]
        p_thr = compute_net_target({"s1": 1, "s2": 1, "s3": 1, "s4": 1}, specs, cfg, ov)
        assert p_thr.post_overlay_sum == pytest.approx(1.0)
        assert p_thr.target_net_qty == 1

        # Recovery to DD=5k (<= 0.5*15k) -> restores 1.0x!
        ov.cumulative_realized_pnl_twd = 45_000.0
        assert update_drawdown_throttle(ov, cfg) == pytest.approx(1.0)

        # Verify coordinator persists & restores drawdown state across restarts!
        state_dir = tmp_path / "port_dd"
        r1 = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="s_dd",
        )
        c1 = PortfolioCoordinator(
            risk_config=cfg,
            specs=[SleeveSpec("s_dd", "AlwaysLong1m", execution_mode="real")],
            sleeves={"s_dd": r1},
            state_dir=state_dir,
            execution_mode="paper",
        )
        c1.overlay.equity_peak_twd = 40_000.0
        c1.overlay.cumulative_realized_pnl_twd = 20_000.0
        update_drawdown_throttle(c1.overlay, cfg)
        assert c1.overlay.dd_throttle_mult == pytest.approx(0.5)
        c1.persist_state()

        # New instance loading same state_dir MUST remember the 0.5x throttle!
        c2 = PortfolioCoordinator(
            risk_config=cfg,
            specs=[SleeveSpec("s_dd", "AlwaysLong1m", execution_mode="real")],
            sleeves={"s_dd": r1},
            state_dir=state_dir,
            execution_mode="paper",
        )
        assert c2.overlay.equity_peak_twd == pytest.approx(40_000.0)
        assert c2.overlay.current_drawdown_twd == pytest.approx(20_000.0)
        assert c2.overlay.dd_throttle_mult == pytest.approx(0.5)


class TestCoordinatorEndToEndLiveSimulation:
    def _make_coord(self, tmp_path: Path, specs: list[SleeveSpec], strat_map: dict[str, BacktestStrategy], *, mode="auto", risk_cfg=None, executor=None, book_fill: bool = True):
        cfg = risk_cfg or PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2, daily_loss_limit_ntd=5000,
            enable_regime_overlay=False,
        )
        sleeves = {}
        for sp in specs:
            sleeves[sp.sleeve_id] = LiveRunner(
                strategy=strat_map[sp.sleeve_id],
                symbol="TMF00",
                point_value=10,
                log_dir=str(tmp_path / "live"),
                bot_name=sp.sleeve_id,
            )
        holder: dict = {}

        def _exec(intent: NetOrderIntent):
            if executor is None:
                return None
            seq = executor(intent)
            # book_fill False keeps the accept pending. The book moves only
            # on note_seq_fill / a fresh OpenInterest read.
            if seq is not None and mode == "auto" and book_fill:
                holder["coord"].acknowledge_simulated_fill()
            return seq

        coord = PortfolioCoordinator(
            risk_config=cfg,
            specs=specs,
            sleeves=sleeves,
            state_dir=tmp_path / "portfolio",
            execution_mode=mode,
            net_broker_executor=_exec if executor is not None else None,
        )
        holder["coord"] = coord
        coord.start_all()
        return coord

    def test_closed_gap_rebalance_sends_no_order(self, tmp_path):
        cases = (
            ("night_0500", ("NIGHT",), datetime(2026, 12, 2, 21, 0), datetime(2026, 12, 3, 5, 0, 30)),
            ("night_sat", ("NIGHT",), datetime(2026, 12, 2, 21, 0), datetime(2026, 12, 5, 10, 0)),
            ("day_1350", ("DAY",), datetime(2026, 12, 3, 9, 0), datetime(2026, 12, 3, 13, 50)),
        )
        for name, allowed, opened, closed in cases:
            sent: list[NetOrderIntent] = []

            def _exec(intent: NetOrderIntent, sent=sent) -> str:
                sent.append(intent)
                return f"SEQ-{len(sent)}"

            spec = SleeveSpec(
                "s", "AlwaysLong1m", family="pullback_long",
                execution_mode="real", allowed_sessions=allowed,
            )
            coord = self._make_coord(
                tmp_path / name, [spec], {"s": _AlwaysLong1m()}, executor=_exec,
            )
            coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60))
            assert coord.current_real_net_qty == 1, name
            assert len(sent) == 1, name
            assert sent[0].buy_sell == "BUY"
            assert coord.rebalance(now=closed, price_hint=41000) is None
            assert len(sent) == 1, name
            assert coord.current_real_net_qty == 1, name

    def test_single_feed_nets_opposing_sleeves_and_isolates_paper_sleeves(self, tmp_path):
        sent_orders: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent_orders.append(intent)
            return f"SEQ-{len(sent_orders)}"

        specs = [
            SleeveSpec("real_long", "AlwaysLong1m", family="pullback_long", execution_mode="real"),
            SleeveSpec("real_short", "AlwaysShort1m", family="breakout_short", execution_mode="real"),
            SleeveSpec("paper_long", "AlwaysLong1m", family="other", execution_mode="paper"),
        ]
        coord = self._make_coord(
            tmp_path,
            specs,
            {"real_long": _AlwaysLong1m(), "real_short": _AlwaysShort1m(), "paper_long": _AlwaysLong1m()},
            executor=_exec,
        )

        # Feed 2 bars: real_long goes +1, real_short goes -1, paper_long goes +1
        # Real net target = +1 + (-1) = 0 (paper_long ignored!) -> ZERO real broker orders sent!
        t0 = datetime(2026, 12, 1, 9, 0)
        for i in range(2):
            coord.on_1m_bar(Bar("TMF00", t0 + timedelta(minutes=i), 41000, 41010, 40990, 41005, 50, 60))

        assert len(sent_orders) == 0
        assert coord.current_real_net_qty == 0
        snap = coord.snapshot()
        assert snap.stats["cumulative_netted_lots_saved"] >= 1.0
        assert (tmp_path / "portfolio" / STATE_FILENAME).is_file()
        # Paper sleeve still has its own independent virtual position (+1) for dashboard/evo!
        paper_row = next(s for s in snap.sleeves if s["sleeve_id"] == "paper_long")
        assert paper_row["virtual_position"] == 1

    def test_signal_file_risk_off_and_daily_loss_guard_allows_flatten(self, tmp_path):
        """risk_off arrives through read_signal (signal.json), not a push bus."""
        sent_orders: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent_orders.append(intent)
            return f"SEQ-{len(sent_orders)}"

        signal_path = tmp_path / "signal.json"
        signal_path.write_text(
            json.dumps({
                "version": 1,
                "signal_id": "port-ro-1",
                "issued_at": "2026-12-01T21:02:00+08:00",
                "action": "risk_off",
                "severity": "high",
                "source": "W2",
                "reason": "TSM -4.5%, NQ -2.8%",
                "direction": "bearish",
            }),
            encoding="utf-8",
        )
        specs = [
            SleeveSpec("real_long", "AlwaysLong1m", family="pullback_long", execution_mode="real"),
        ]
        coord = self._make_coord(
            tmp_path,
            specs,
            {"real_long": _AlwaysLong1m()},
            executor=_exec,
            risk_cfg=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, max_net_lots=2,
                daily_loss_limit_ntd=5000,
                enable_regime_overlay=False,
                enable_streaming_risk_gate=True,
            ),
        )
        coord._signal_path = str(signal_path)
        coord._signal_ledger = SignalLedger(
            str(tmp_path / "portfolio" / "portfolio_signal_ledger.json")
        )
        t0 = datetime(2026, 12, 1, 21, 0, tzinfo=TZ_TPE)
        coord.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 50, 60), now=t0)
        assert coord.current_real_net_qty == 1
        assert sent_orders[0].buy_sell == "BUY"

        coord.guard.paused = True
        intent = coord.on_streaming_poll(now=datetime(2026, 12, 1, 21, 2, tzinfo=TZ_TPE))
        assert intent is not None
        assert intent.buy_sell == "SELL"
        assert intent.is_risk_reducing is True
        assert coord.current_real_net_qty == 0
        assert coord.overlay.risk_off_direction == "bearish"
        assert (tmp_path / "portfolio" / NET_ORDERS_FILENAME).is_file()

    def test_tick_exit_oi_reconcile_halt(self, tmp_path):
        sent_orders: list[NetOrderIntent] = []
        specs = [
            SleeveSpec("s_exit", "ExitOnDrop1m", family="pullback_long", execution_mode="real"),
            SleeveSpec("s_15m", "Swing15mLong", family="breakout_long", execution_mode="real"),
        ]
        coord = self._make_coord(
            tmp_path,
            specs,
            {"s_exit": _ExitOnDrop1m(), "s_15m": _Swing15mLong()},
            executor=lambda it: (sent_orders.append(it), f"SEQ-{len(sent_orders)}")[1],
        )
        t0 = datetime(2026, 12, 1, 9, 0)
        # Bar 1: s_exit enters Long +1 with SL=40900; s_15m still accumulating 15m bar
        coord.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41005, 50, 60))
        assert coord.current_real_net_qty == 1

        # Tick hits SL=40900 -> triggers tick exit and net flatten to 0 immediately!
        exit_intent = coord.on_tick(
            40895, qty=5, bid=40895, ask=40900, tick_dt="2026-12-01 09:00:30",
            now=datetime(2026, 12, 1, 9, 0, 30),
        )
        assert exit_intent is not None
        assert exit_intent.buy_sell == "SELL"
        assert coord.current_real_net_qty == 0

        # Account OI mismatch triggers safe halt!
        assert coord.reconcile_account_net(0) is True
        assert coord.reconcile_account_net(2) is False
        assert coord.guard.halted is True

    def test_tick_exit_with_empty_tick_dt_still_sends_the_exit(self, tmp_path):
        """#597: an empty tick_dt must still flatten on that tick, as master does."""
        sent_orders: list[NetOrderIntent] = []
        specs = [
            SleeveSpec("s_exit", "ExitOnDrop1m", family="pullback_long",
                       execution_mode="real"),
        ]
        coord = self._make_coord(
            tmp_path, specs, {"s_exit": _ExitOnDrop1m()},
            executor=lambda it: (sent_orders.append(it), f"SEQ-{len(sent_orders)}")[1],
        )
        t0 = datetime(2026, 12, 1, 9, 0)
        coord.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41005, 50, 60), now=t0)
        assert coord.current_real_net_qty == 1
        sent_orders.clear()

        exit_intent = coord.on_tick(
            40895, qty=5, bid=40895, ask=40900, tick_dt="",
            now=datetime(2026, 12, 1, 9, 0, 30),
        )
        assert exit_intent is not None
        assert exit_intent.buy_sell == "SELL"
        assert coord.sleeves["s_exit"].broker.position_size == 0
        assert coord.current_real_net_qty == 0

    def test_history_catchup_suppress_strategy_blocks_stale_orders(self, tmp_path):
        sent_orders: list[NetOrderIntent] = []
        specs = [
            SleeveSpec("real_long", "AlwaysLong1m", family="pullback_long", execution_mode="real"),
        ]
        coord = self._make_coord(
            tmp_path,
            specs,
            {"real_long": _AlwaysLong1m()},
            executor=lambda it: (sent_orders.append(it), f"SEQ-{len(sent_orders)}")[1],
        )
        # During SKCOM history tick replay, warmup bars accumulate with ZERO orders fired
        coord.set_suppress_strategy(True)
        t0 = datetime(2026, 12, 1, 9, 0)
        for i in range(3):
            res = coord.on_1m_bar(Bar("TMF00", t0 + timedelta(minutes=i), 41000, 41010, 40990, 41005, 50, 60))
            assert res is None
        assert len(sent_orders) == 0
        assert coord.current_real_net_qty == 0
        assert len(coord._bars_1m) == 3

        # Once fresh live ticks arrive, suppress clears and normal trading resumes
        coord.set_suppress_strategy(False)
        live_intent = coord.on_1m_bar(Bar("TMF00", t0 + timedelta(minutes=3), 41005, 41015, 41000, 41010, 50, 60))
        assert live_intent is not None
        assert live_intent.buy_sell == "BUY"
        assert coord.current_real_net_qty == 1
        assert len(sent_orders) == 1


class TestPortfolioYamlAndReplayCLI:
    def test_load_example_yaml_and_run_replay_cli(self, tmp_path):
        # Verify portfolio.example.yaml parses cleanly & resolves every built-in strategy
        risk_cfg, specs, reg_cfg, opts = load_portfolio_config("portfolio.example.yaml")
        assert risk_cfg.symbol == "TMF00"
        assert risk_cfg.max_net_lots == 3
        assert risk_cfg.enable_inv_vol_weights is False
        assert risk_cfg.dd_throttle_enabled is False
        assert risk_cfg.enable_regime_overlay is False
        assert risk_cfg.enable_streaming_risk_gate is False
        assert reg_cfg.enabled is False
        assert len(specs) >= 4
        assert opts["stream_enabled"] is False
        assert "stream_port" not in opts
        assert "stream_host" not in opts
        # Ensure built-in strategy catalog resolves every sleeve in portfolio.example.yaml!
        ex_tmp = tmp_path / "example_copy.yaml"
        ex_tmp.write_text(
            Path("portfolio.example.yaml").read_text(encoding="utf-8").replace(
                "data/live", (tmp_path / "ex_live").as_posix()
            ),
            encoding="utf-8",
        )
        ex_coord = build_coordinator_from_config(ex_tmp, mode_override="paper")
        assert set(ex_coord.sleeves.keys()) == {s.sleeve_id for s in specs}
        dep_spec = [s for s in specs if s.sleeve_id == "dep_v2_night_long"][0]
        assert dep_spec.allowed_sessions == ("NIGHT",)

        # Write a small portfolio.yaml + 1m CSV and run scripts/run_portfolio.py replay
        cfg_path = tmp_path / "portfolio.yaml"
        cfg_path.write_text(
            f"""\
portfolio:
  symbol: TMF00
  point_value: 10
  execution_mode: paper
  log_dir: "{(tmp_path / 'live').as_posix()}"
  state_dir: "{(tmp_path / 'port_state').as_posix()}"
risk:
  max_net_lots: 3
  max_same_strategy_lots: 1
  cost_per_rt_twd: 70.0
regime_overlay:
  enabled: false
streaming:
  enabled: false
sleeves:
  - id: s_long
    strategy: AlwaysLong1m
    family: pullback_long
    mode: real
    weight: 1.0
  - id: s_short
    strategy: AlwaysShort1m
    family: breakout_short
    mode: real
    weight: 1.0
""",
            encoding="utf-8",
        )
        csv_path = tmp_path / "bars_1m.csv"
        t0 = datetime(2026, 12, 1, 9, 0)
        rows = ["datetime,open,high,low,close,volume"]
        for i in range(20):
            dt = (t0 + timedelta(minutes=i)).strftime("%Y-%m-%d %H:%M")
            p = 41000 + i * 5
            rows.append(f"{dt},{p},{p+10},{p-5},{p+5},100")
        csv_path.write_text("\n".join(rows) + "\n", encoding="utf-8")

        summary = run_replay(
            cfg_path,
            csv_path,
            strategy_catalog={"AlwaysLong1m": _AlwaysLong1m, "AlwaysShort1m": _AlwaysShort1m},
        )
        assert summary["stats"]["bars_processed"] == 20
        # Opposing AlwaysLong1m (+1) and AlwaysShort1m (-1) net to 0 on every bar!
        assert summary["stats"]["net_orders_emitted"] == 0
        assert summary["stats"]["cumulative_netted_lots_saved"] >= 19.0


def _rights(net: int) -> dict:
    return {
        "realized_pnl": str(net),
        "realized_cost": "0",
        "tax": "0",
        "float_pnl": "0",
        "valid": True,
    }


def _fresh_coord(tmp_path: Path, bot_name: str = "fresh"):
    runner = LiveRunner(
        strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name=bot_name,
    )
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, enable_regime_overlay=False,
        ),
        specs=[SleeveSpec(bot_name, "AlwaysLong1m", execution_mode="real")],
        sleeves={bot_name: runner},
        state_dir=tmp_path / "portfolio",
        execution_mode="paper",
    )
    return coord, runner


class TestMustFixes:
    def test_one_process_owns_all_sleeves(self, tmp_path):
        specs = [
            SleeveSpec("a", "AlwaysLong1m", execution_mode="real"),
            SleeveSpec("b", "AlwaysShort1m", execution_mode="real"),
        ]
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, specs,
            {"a": _AlwaysLong1m(), "b": _AlwaysShort1m()},
            mode="paper",
        )
        assert set(coord.sleeves) == {"a", "b"}
        for runner in coord.sleeves.values():
            assert int(Path(runner._lock_path).read_text()) == os.getpid()

    def test_default_config_sizes_one_lot(self, tmp_path):
        cfg = tmp_path / "portfolio.yaml"
        cfg.write_text(
            "portfolio:\n  symbol: TMF00\n  point_value: 10\n"
            "sleeves:\n  - id: s\n    strategy: AlwaysLong1m\n    mode: real\n    weight: 1.0\n",
            encoding="utf-8",
        )
        risk, specs, reg, _opts = load_portfolio_config(cfg)
        assert risk.enable_regime_overlay is False
        assert risk.enable_inv_vol_weights is False
        assert risk.dd_throttle_enabled is False
        assert risk.enable_streaming_risk_gate is False
        assert reg.enabled is False
        plan = compute_net_target(
            {"s": 1}, specs, risk, PortfolioOverlayState(), current_session="DAY",
        )
        assert plan.target_net_qty == 1
        assert plan.contributions[0].effective_weight == pytest.approx(1.0)

    def test_restart_after_15000_then_6000_more_pauses(self, tmp_path):
        now = datetime(2026, 12, 3, 10, 0, tzinfo=TZ_TPE)

        def _make():
            runner = LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(tmp_path / "live"), bot_name="loss",
            )
            return PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, daily_loss_limit_ntd=20_000,
                    enable_regime_overlay=False,
                ),
                specs=[SleeveSpec("loss", "AlwaysLong1m", execution_mode="real")],
                sleeves={"loss": runner},
                state_dir=tmp_path / "portfolio",
                execution_mode="auto",
            )

        c1 = _make()
        c1.current_real_net_qty = 1
        c1._avg_real_entry_price = 41000
        c1._update_simulated_net_pnl(-1, 1, now)
        assert c1.guard.paused is False
        mon = AccountMonitor()
        mon.update_rights(_rights(-15_000))
        baseline = DailyLossBaseline(str(tmp_path / "lb.json"), "acct")
        assert observe_portfolio_broker_loss(c1, mon, baseline, now) == -15_000
        assert c1.guard.paused is False
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["trading_guard"] == c1.guard.to_dict()
        assert raw["broker_loss_today"] == -15_000

        c2 = _make()
        assert c2.guard._last_net_pnl == -15_000
        assert c2.guard.paused is False
        mon2 = AccountMonitor()
        mon2.update_rights(_rights(-21_000))
        assert observe_portfolio_broker_loss(
            c2, mon2, DailyLossBaseline(str(tmp_path / "lb2.json"), "acct"), now,
        ) == -21_000
        assert c2.guard.paused is True
        c3 = _make()
        assert c3.guard.paused is True
        assert c3.guard._last_net_pnl == -21_000

    def test_same_day_loss_survives_init_and_a_repersist(self, tmp_path):
        day = "2026-12-03"

        def _make():
            runner = LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(tmp_path / "live"), bot_name="loss",
            )
            return PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, daily_loss_limit_ntd=20_000,
                    enable_regime_overlay=False,
                ),
                specs=[SleeveSpec("loss", "AlwaysLong1m", execution_mode="real")],
                sleeves={"loss": runner},
                state_dir=tmp_path / "portfolio",
                execution_mode="auto",
            )

        first = _make()
        assert first.note_broker_loss(-20_001, day_key=day) is True
        assert first.guard.paused is True
        second = _make()
        assert second.guard.paused is True
        assert second.guard._pause_day_key == day
        assert second.guard._last_net_pnl == -20_001
        assert second._broker_loss_today == -20_001
        assert second._broker_loss_day_key == day
        second.persist_state()
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["broker_loss_today"] == -20_001
        assert raw["broker_loss_day_key"] == day
        assert raw["guard_paused"] is True

    def test_night_bar_does_not_lift_a_loss_pause_before_rights(self, tmp_path):
        """A 15:00 bar is not a rights reading.

        Real mode rolls only in ``note_broker_loss`` -> ``update_pnl``
        (``trading_guard.py`` 315-337, ``run_backtest.py`` 13919-13937).
        Paper rolls only in the other branch (``run_backtest.py``
        13964-13969): ``roll_day``, and a still-bad figure does not pause.
        """
        from src.live.trading_guard import trading_day_key

        day = datetime(2026, 12, 3, 10, 0)
        night0 = datetime(2026, 12, 3, 15, 0)
        key = trading_day_key(day)
        nxt = trading_day_key(night0)
        assert key == "2026-12-02" and nxt == "2026-12-03"

        def _make(mode: str, name: str):
            sent: list[NetOrderIntent] = []

            def _exec(intent: NetOrderIntent) -> str:
                sent.append(intent)
                return "SEQ"

            runner = LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(tmp_path / "live" / name), bot_name=name,
            )
            coord = PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, daily_loss_limit_ntd=20_000,
                    enable_regime_overlay=False,
                ),
                specs=[SleeveSpec(name, "AlwaysLong1m", execution_mode="real")],
                sleeves={name: runner},
                state_dir=tmp_path / "portfolio" / name,
                execution_mode=mode,
                net_broker_executor=_exec if mode == "auto" else None,
            )
            return coord, sent

        def _bars(coord, sent):
            for minute in (0, 1, 2):
                when = datetime(2026, 12, 3, 15, minute)
                assert coord.on_1m_bar(
                    Bar("TMF00", when, 41000, 41010, 40990, 41005, 40, 60),
                    now=when,
                ) is None
            assert coord.guard.paused is True
            assert sent == []
            assert coord._broker_loss_today == -20_001
            assert coord._broker_loss_day_key == key

        auto, _auto_sent = _make("auto", "real")
        assert auto.note_broker_loss(-20_001, day_key=key) is True
        child, sent = _make("auto", "real-child")
        child = PortfolioCoordinator(
            risk_config=auto.risk_cfg,
            specs=[SleeveSpec("real-child", "AlwaysLong1m", execution_mode="real")],
            sleeves={"real-child": LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(tmp_path / "live" / "real-child"), bot_name="real-child",
            )},
            state_dir=auto.state_dir,
            execution_mode="auto",
            net_broker_executor=lambda intent: sent.append(intent) or "SEQ",
        )
        assert child.guard.paused is True
        assert child._broker_loss_today == -20_001
        child.start_all()
        _bars(child, sent)
        raw = json.loads((auto.state_dir / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["broker_loss_today"] == -20_001
        assert raw["broker_loss_day_key"] == key
        assert child.note_broker_loss(-1_000, day_key=nxt) is False
        assert child.guard.paused is False
        child.stop_all(keep_position=True)

    def test_paper_restore_keeps_the_loss_figure_but_not_the_pause(self, tmp_path):
        """Paper does not rebuild a pause from a saved loss.

        Master pauses on a reading only for semi_auto/auto
        (``run_backtest.py`` 13919-13937). Paper is ``roll_day`` only
        (13964-13969): a next-day reading still past the limit does not
        re-pause, and a pause carried in from a real mode ends on the
        new key.
        """
        from src.live.trading_guard import trading_day_key

        when = datetime(2026, 12, 3, 10, 0)
        key = trading_day_key(when)
        state = tmp_path / "portfolio"

        def _make(mode: str, name: str) -> PortfolioCoordinator:
            return PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, daily_loss_limit_ntd=20_000,
                    enable_regime_overlay=False,
                ),
                specs=[SleeveSpec(name, "AlwaysLong1m", execution_mode="real")],
                sleeves={name: LiveRunner(
                    strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                    log_dir=str(tmp_path / "live" / name), bot_name=name,
                )},
                state_dir=state,
                execution_mode=mode,
            )

        seed = _make("auto", "seed")
        assert seed.note_broker_loss(-20_001, day_key=key) is True
        paper = _make("paper", "paper")
        assert paper.guard.paused is False
        assert paper._broker_loss_today == -20_001
        assert paper._broker_loss_day_key == key
        paper.start_all()
        opened = paper.on_1m_bar(
            Bar("TMF00", when, 41000, 41010, 40990, 41005, 50, 60), now=when,
        )
        assert opened is not None and opened.buy_sell == "BUY"
        nxt = trading_day_key(datetime(2026, 12, 3, 15, 0))
        assert key == "2026-12-02" and nxt == "2026-12-03"
        # Still past the limit. Master paper does not re-pause.
        assert paper.note_broker_loss(-20_001, day_key=nxt) is False
        assert paper.guard.paused is False
        # A carried pause (real mode, then paper) ends on the new key.
        # Dropping roll_day leaves it set. The figure does not start another.
        assert paper.guard.update_pnl(-20_001, day_key=key) is True
        assert paper.guard.paused is True
        assert paper.note_broker_loss(-20_001, day_key=nxt) is False
        assert paper.guard.paused is False
        auto = _make("auto", "auto")
        assert auto.guard.paused is True
        assert auto._broker_loss_today == -20_001
        auto.start_all()
        later = datetime(2026, 12, 3, 10, 1)
        assert auto.on_1m_bar(
            Bar("TMF00", later, 41000, 41010, 40990, 41005, 40, 60), now=later,
        ) is None
        paper.stop_all(keep_position=True)
        auto.stop_all(keep_position=True)

    def _bare(self, tmp_path, mode: str) -> PortfolioCoordinator:
        return PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[],
            sleeves={},
            state_dir=tmp_path / "portfolio",
            execution_mode=mode,
        )

    def test_unknown_execution_mode_raises(self, tmp_path):
        with pytest.raises(ValueError, match="unknown execution_mode"):
            self._bare(tmp_path, "real")

    def test_semi_auto_execution_mode_is_refused(self, tmp_path):
        with pytest.raises(ValueError, match="semi_auto.*refused|refused.*semi_auto"):
            self._bare(tmp_path, "semi_auto")

    def test_pending_target_net_survives_init(self, tmp_path):
        box: dict = {}

        def _exec(intent: NetOrderIntent) -> str:
            if intent.reason == "coordinator_stop_flatten":
                return "SEQ-FLAT"
            box["coord"].acknowledge_simulated_fill()
            return "SEQ-IN"

        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="pend",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("pend", "AlwaysLong1m", execution_mode="real")],
            sleeves={"pend": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=_exec,
        )
        box["coord"] = coord
        coord.start_all()
        opened = datetime(2026, 12, 3, 9, 0)
        opened_intent = coord.on_1m_bar(
            Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
        )
        assert opened_intent is not None and coord.current_real_net_qty == 1
        assert service_operator_stop(coord, now=0.0, deadline=100.0) == "wait"
        assert service_operator_stop(coord, now=100.0, deadline=100.0) == "expired"
        saved = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert saved["pending_target_net"] == 0
        fresh = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("pend", "AlwaysLong1m", execution_mode="real")],
            sleeves={"pend": LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(tmp_path / "live"), bot_name="pend2",
            )},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
        )
        assert fresh._pending_target_net == 0
        coord.stop_all(keep_position=True)

    def test_restart_with_one_lot_resumes_stops_mismatch_halts(self, tmp_path):
        log_dir = str(tmp_path / "live")

        def _make():
            runner = LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=log_dir, bot_name="held",
            )
            spec = SleeveSpec("held", "AlwaysLong1m", execution_mode="real")
            coord = PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, enable_regime_overlay=False,
                ),
                specs=[spec],
                sleeves={"held": runner},
                state_dir=tmp_path / "portfolio",
                execution_mode="paper",
            )
            return coord, runner

        coord, runner = _make()
        coord.start_all()
        broker = runner.broker
        broker.position_size = 1
        broker.position_side = OrderSide.LONG
        broker.entry_price = 41000
        broker.entry_tag = "Long"
        broker.entry_bar_index = 2
        broker.queue_exit(Order(
            tag="SL", side=OrderSide.LONG, qty=0, stop=40900, from_entry="Long",
        ))
        coord.current_real_net_qty = 1
        coord.stop_all(keep_position=True)
        assert coord.current_real_net_qty == 1

        resumed, runner2 = _make()
        assert resumed.start_all(broker_net_qty=1, oi_known=True) == "resumed"
        assert resumed.current_real_net_qty == 1
        assert resumed.guard.halted is False
        assert runner2.broker.position_size == 1
        assert 40900 in [o.stop for o in runner2.broker._pending_exits]

        mismatched, runner3 = _make()
        calls: list = []
        mismatched.execution_mode = "auto"
        mismatched._executor = lambda intent: calls.append(intent) or "SEQ"
        assert mismatched.start_all(broker_net_qty=0, oi_known=True) == "halted"
        assert mismatched.guard.halted is True
        assert "position_unknown" in mismatched.guard.halt_reason
        assert mismatched.alerts
        assert runner3.broker.position_size == 0
        assert calls == []
        assert mismatched.current_real_net_qty == 1

        resumed.stop_all(keep_position=False)
        assert resumed.current_real_net_qty == 0

    def test_inv_vol_refresh_sees_restored_sleeve_trades(self, tmp_path):
        from src.backtest.broker import Trade

        coord, runner = _fresh_coord(tmp_path, bot_name="iv")
        coord.start_all()
        runner.broker.trades.append(Trade(
            tag="Long", side=OrderSide.LONG, qty=1, entry_price=41000,
            exit_price=41100, entry_bar_index=1, exit_bar_index=2, pnl=1000,
            entry_dt="2026-12-02T10:00:00", exit_dt="2026-12-02T10:30:00",
        ))
        runner.broker.position_size = 1
        runner.broker.position_side = OrderSide.LONG
        runner.broker.entry_price = 41000
        runner.broker.entry_tag = "Long"
        coord.current_real_net_qty = 1
        coord.stop_all(keep_position=True)

        fresh, runner2 = _fresh_coord(tmp_path, bot_name="iv")
        seen: list[int] = []
        fresh.refresh_inv_vol_weights = (
            lambda **_kw: seen.append(len(runner2.broker.trades)) or {}
        )
        assert fresh.start_all(broker_net_qty=1, oi_known=True) == "resumed"
        assert seen == [1]
        assert fresh._prev_sleeve_positions["iv"] == 1
        fresh._collect_sleeve_positions()
        assert fresh._stats["gross_sleeve_transitions"] == 0

    def test_reconnect_replay_bars_are_dropped(self, tmp_path):
        coord, _runner = _fresh_coord(tmp_path, bot_name="replay")
        coord.start_all()
        rolls: list[str] = []
        real_roll = coord.guard.roll_day
        coord.guard.roll_day = lambda key: rolls.append(key) or real_roll(key)

        def _b(dt: datetime) -> Bar:
            return Bar("TMF00", dt, 41000, 41010, 40990, 41005, 50, 60)

        night = [datetime(2026, 12, 3, 15, 0), datetime(2026, 12, 3, 15, 1)]
        coord.on_1m_bar(_b(datetime(2026, 12, 3, 13, 40)))
        for dt in night:
            coord.on_1m_bar(_b(dt))
        assert rolls == []
        day_key = coord._last_trading_day
        # The replay after a reconnect: an older day bar and the same night bars.
        assert coord.on_1m_bar(_b(datetime(2026, 12, 3, 13, 40))) is None
        for dt in night:
            assert coord.on_1m_bar(_b(dt)) is None
        assert [b.dt for b in coord._bars_1m] == [datetime(2026, 12, 3, 13, 40), *night]
        assert coord._stats["bars_processed"] == 3
        assert coord._last_trading_day == day_key
        assert rolls == []
        coord.on_1m_bar(_b(datetime(2026, 12, 3, 15, 2)))
        assert len(coord._bars_1m) == 4

    def _open_one_lot_and_stop(self, tmp_path, name: str, price: int = 41000):
        coord, _runner = _fresh_coord(tmp_path, bot_name=name)
        coord.start_all()
        when = datetime(2026, 12, 3, 10, 0)
        coord._commit_book(NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=price,
        ), "SEQ-OPEN", when, fill_price=price)
        assert coord._avg_real_entry_price == price
        coord.stop_all(keep_position=True, now=when)
        return coord

    def test_resume_restores_avg_entry_so_a_close_books_real_pnl(self, tmp_path):
        self._open_one_lot_and_stop(tmp_path, "avg")
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["avg_real_entry_price"] == 41000
        fresh, _runner = _fresh_coord(tmp_path, bot_name="avg")
        assert fresh.start_all(broker_net_qty=1, oi_known=True) == "resumed"
        assert fresh._avg_real_entry_price == 41000
        fresh._update_simulated_net_pnl(-1, 41100, datetime(2026, 12, 3, 10, 5))
        expected = 100 * 10 - fresh.risk_cfg.cost_per_rt_twd
        assert fresh.overlay.cumulative_realized_pnl_twd == pytest.approx(expected)
        assert fresh._realized_net_pnl_twd == pytest.approx(expected)

    def test_resume_reads_the_older_snapshot_avg(self, tmp_path):
        self._open_one_lot_and_stop(tmp_path, "old")
        path = tmp_path / "portfolio" / STATE_FILENAME
        raw = json.loads(path.read_text(encoding="utf-8"))
        del raw["avg_real_entry_price"]
        assert raw["stats"]["avg_real_entry_price"] == 41000
        path.write_text(json.dumps(raw), encoding="utf-8")
        fresh, _runner = _fresh_coord(tmp_path, bot_name="old")
        assert fresh.start_all(broker_net_qty=1, oi_known=True) == "resumed"
        assert fresh._avg_real_entry_price == 41000

    def test_open_book_with_unknown_avg_realizes_nothing(self, tmp_path):
        # Resumed at the STOP target, not the saved net: no average is known.
        coord, _runner = _fresh_coord(tmp_path, bot_name="unknown")
        coord._pending_target_net = 1
        coord.persist_state(now=datetime(2026, 12, 3, 10, 0))
        fresh, _other = _fresh_coord(tmp_path, bot_name="unknown2")
        assert fresh.start_all(broker_net_qty=1, oi_known=True) == "resumed"
        assert fresh.current_real_net_qty == 1
        assert fresh._avg_real_entry_price == 0.0
        when = datetime(2026, 12, 3, 10, 5)
        # Adding to an unknown average keeps it unknown.
        fresh._update_simulated_net_pnl(1, 41000, when)
        fresh.current_real_net_qty = 2
        assert fresh._avg_real_entry_price == 0.0
        fresh._update_simulated_net_pnl(-2, 41100, when)
        assert fresh.overlay.cumulative_realized_pnl_twd == 0.0
        assert fresh._realized_net_pnl_twd == 0.0
        assert fresh.overlay.dd_throttle_mult == 1.0
        # The next open from flat has a known average again.
        fresh.current_real_net_qty = 0
        fresh._update_simulated_net_pnl(1, 41200, when)
        assert fresh._avg_real_entry_price == 41200

    def test_session_end_0458_sends_flatten(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ-FLATTEN"

        spec = SleeveSpec("s", "AlwaysLong1m", family="pullback_long", execution_mode="real")
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, [spec], {"s": _AlwaysLong1m()}, executor=_exec,
        )
        opened = datetime(2026, 12, 3, 4, 50)
        coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert coord.current_real_net_qty == 1
        sent.clear()
        late = datetime(2026, 12, 3, 4, 58)
        intent = coord.on_1m_bar(Bar("TMF00", late, 41005, 41010, 40990, 41000, 40, 60), now=late)
        assert intent is not None
        assert intent.buy_sell == "SELL"
        assert intent.target_net_qty == 0
        assert intent.is_risk_reducing is True
        assert intent.reason.startswith("session_end")

    def test_halt_blocks_sleeve_exit_and_session_end_until_stop_or_person(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ"

        spec = SleeveSpec("s", "ExitOnDrop1m", family="pullback_long", execution_mode="real")
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, [spec], {"s": _ExitOnDrop1m()}, executor=_exec,
        )
        opened = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert coord.current_real_net_qty == 1
        sent.clear()
        # Broker was closed by hand. Book is still +1.
        assert coord.reconcile_account_net(0) is False
        assert coord.guard.halted is True
        runner = coord.sleeves["s"]
        assert runner.broker.position_size == 1

        assert coord.on_tick(40000, qty=2, tick_dt="2026-12-03 09:10:00", now=datetime(2026, 12, 3, 9, 10)) is None
        assert runner.broker.position_size == 1
        assert sent == []
        day_close = datetime(2026, 12, 3, 13, 43)
        assert coord.on_1m_bar(
            Bar("TMF00", day_close, 41000, 41010, 40990, 41005, 40, 60), now=day_close,
        ) is None
        assert sent == []
        assert runner.broker.position_size == 1
        # Broker +2 is a different mismatch. Still no order.
        assert coord.reconcile_account_net(2, reply_gen=50) is False
        assert coord.rebalance(price_hint=41000, now=datetime(2026, 12, 3, 13, 20)) is None
        assert sent == []
        assert coord.alerts

        coord.guard.clear_halt()
        exited = coord.on_tick(40000, qty=2, tick_dt="2026-12-03 13:20:05", now=datetime(2026, 12, 3, 13, 20, 5))
        assert exited is not None and exited.buy_sell == "SELL"
        assert coord.guard.halted is False

        spec2 = SleeveSpec("s2", "ExitOnDrop1m", family="pullback_long", execution_mode="real")
        stopped = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path / "stop", [spec2], {"s2": _ExitOnDrop1m()}, executor=_exec,
        )
        stopped.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert stopped.current_real_net_qty == 1
        sent.clear()
        stopped.guard.on_position_unknown("operator stop while unknown")
        assert stopped.rebalance(price_hint=41000, now=datetime(2026, 12, 3, 10, 0)) is None
        assert sent == []
        stopped.stop_all(keep_position=False)
        assert sent == []
        assert stopped.current_real_net_qty == 1
        assert any("UNCONFIRMED" in msg for msg in stopped.alerts)

    def test_halted_session_end_leaves_position_and_alerts_once(self, tmp_path):
        def _case(broker: int, name: str) -> None:
            sent: list[NetOrderIntent] = []
            notes: list[str] = []

            def _exec(intent: NetOrderIntent) -> str:
                sent.append(intent)
                return "SEQ"

            spec = SleeveSpec("s", "AlwaysLong1m", family="pullback_long", execution_mode="real")
            coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
                tmp_path / name, [spec], {"s": _AlwaysLong1m()}, executor=_exec,
            )
            coord._discord_notify = notes.append
            opened = datetime(2026, 12, 3, 9, 0)
            coord.on_1m_bar(
                Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
            )
            assert coord.current_real_net_qty == 1
            assert coord.reconcile_account_net(broker) is False
            sent.clear()
            assert len(notes) == 1
            assert "unconfirmed" in notes[0].lower()
            close = datetime(2026, 12, 3, 13, 43)
            assert coord.on_1m_bar(
                Bar("TMF00", close, 41000, 41010, 40990, 41005, 40, 60), now=close,
            ) is None
            assert sent == []
            assert coord.sleeves["s"].broker.position_size == 1
            # Halt alert, then one loud notice that the session-end close did not run.
            assert len(notes) == 2
            assert "SESSION-END CLOSE DID NOT RUN" in notes[1]
            assert sum("unconfirmed" in msg.lower() for msg in coord.alerts) == 1

        _case(0, "flat")
        _case(2, "plus2")

    def test_risk_off_in_gap_survives_1500_until_its_own_age(self, tmp_path):
        signal = tmp_path / "signal.json"
        signal.write_text(json.dumps({
            "version": 1,
            "signal_id": "gap-ro",
            "issued_at": "2026-12-03T14:50:00+08:00",
            "action": "risk_off",
            "severity": "high",
            "source": "W2",
            "reason": "afternoon gap",
            "direction": "bearish",
        }), encoding="utf-8")
        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="gap",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
                enable_streaming_risk_gate=True,
            ),
            specs=[SleeveSpec("gap", "AlwaysLong1m", execution_mode="real")],
            sleeves={"gap": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="paper",
            signal_path=str(signal),
            max_signal_age_sec=900,
        )
        at_gap = datetime(2026, 12, 3, 14, 50, tzinfo=TZ_TPE)
        coord.on_streaming_poll(now=at_gap)
        assert coord.overlay.risk_off_direction == "bearish"
        opened = datetime(2026, 12, 3, 15, 0, tzinfo=TZ_TPE)
        coord.on_1m_bar(
            Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
        )
        assert coord.overlay.risk_off_direction == "bearish"
        coord.persist_state(now=opened)
        restarted = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
                enable_streaming_risk_gate=True,
            ),
            specs=[SleeveSpec("gap2", "AlwaysLong1m", execution_mode="real")],
            sleeves={"gap2": LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(tmp_path / "live2"), bot_name="gap2",
            )},
            state_dir=tmp_path / "portfolio",
            execution_mode="paper",
            signal_path=str(signal),
            max_signal_age_sec=900,
        )
        assert restarted.overlay.risk_off_direction == "bearish"
        later = datetime(2026, 12, 3, 15, 6, tzinfo=TZ_TPE)
        coord.on_streaming_poll(now=later)
        assert coord.overlay.risk_off_direction == ""

    def test_start_all_refuses_live_sleeve_lock(self, tmp_path, monkeypatch):
        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="locked",
        )
        other = tmp_path / "foreign"
        other.mkdir()
        spec = SleeveSpec("locked", "AlwaysLong1m", execution_mode="real", bot_dir=str(other))
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(symbol="TMF00", enable_regime_overlay=False),
            specs=[spec],
            sleeves={"locked": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="paper",
        )
        lock = Path(runner._lock_path)
        lock.write_text("424242", encoding="utf-8")
        (other / ".lock").write_text("424242", encoding="utf-8")
        monkeypatch.setattr(
            LiveRunner, "_pid_alive", staticmethod(lambda pid: int(pid) == 424242),
        )
        with pytest.raises(PortfolioStartRefused):
            coord.start_all()
        assert lock.read_text(encoding="utf-8").strip() == "424242"
        assert (other / ".lock").read_text(encoding="utf-8").strip() == "424242"

    def test_auto_mode_requires_real_ack(self, capsys):
        from scripts.dashboard.control import REAL_ACK

        assert real_mode_ack_error("paper", "") == ""
        assert real_mode_ack_error("auto", "") != ""
        assert real_mode_ack_error("auto", "auto") != ""
        assert real_mode_ack_error("auto", REAL_ACK) == ""
        assert REAL_ACK == "實單"
        assert portfolio_main(["--mode", "auto", "--config", "missing.yaml"]) == 2
        err = capsys.readouterr().err
        assert "實單" in err

    def test_session_end_flatten_flats_sleeves_and_next_open_needs_a_signal(self, tmp_path):
        sent: list[NetOrderIntent] = []
        strat = _HoldOnce()

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ"

        spec = SleeveSpec("s", "HoldOnce", family="pullback_long", execution_mode="real")
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, [spec], {"s": strat}, executor=_exec,
        )
        opened = datetime(2026, 12, 3, 4, 50)
        coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert coord.current_real_net_qty == 1
        assert coord.sleeves["s"].broker.position_size == 1
        sent.clear()

        late = datetime(2026, 12, 3, 4, 58)
        intent = coord.on_1m_bar(Bar("TMF00", late, 41005, 41010, 40990, 41000, 40, 60), now=late)
        assert intent is not None and intent.reason.startswith("session_end")
        assert intent.target_net_qty == 0
        assert coord.current_real_net_qty == 0
        assert coord.sleeves["s"].broker.position_size == 0
        sent.clear()

        nxt = datetime(2026, 12, 3, 8, 45)
        assert coord.on_1m_bar(
            Bar("TMF00", nxt, 41000, 41010, 40990, 41005, 40, 60), now=nxt,
        ) is None
        assert sent == []
        assert coord.sleeves["s"].broker.position_size == 0

        strat.allow_entry = True
        signaled = datetime(2026, 12, 3, 8, 46)
        buy = coord.on_1m_bar(
            Bar("TMF00", signaled, 41005, 41015, 41000, 41010, 40, 60), now=signaled,
        )
        assert buy is not None and buy.buy_sell == "BUY"

    def test_entry_after_flatten_latch_does_not_sell_at_night_open(self, tmp_path):
        from scripts.run_portfolio import portfolio_order_new_close

        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ"

        spec = SleeveSpec(
            "s", "ShortAt1344", family="breakout_short", execution_mode="real",
        )
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, [spec], {"s": _ShortAt1344()}, executor=_exec,
        )
        late = datetime(2026, 12, 3, 13, 43)
        coord.on_1m_bar(Bar("TMF00", late, 41000, 41010, 40990, 41000, 40, 60), now=late)
        assert coord._session_end_flattened_key
        assert coord.sleeves["s"].broker.position_size == 0
        sent.clear()

        bar_1344 = datetime(2026, 12, 3, 13, 44)
        coord.on_1m_bar(
            Bar("TMF00", bar_1344, 41000, 41010, 40990, 40995, 40, 60), now=bar_1344,
        )
        runner = coord.sleeves["s"]
        assert bar_1344 in runner._seen_1m_dts
        assert runner.broker.position_size == 0
        assert sent == []

        night = datetime(2026, 12, 3, 15, 0)
        assert coord.on_1m_bar(
            Bar("TMF00", night, 40995, 41005, 40990, 41000, 40, 60), now=night,
        ) is None
        assert sent == []
        assert not any(
            i.buy_sell == "SELL" and i.qty == 1
            and portfolio_order_new_close(i.current_net_qty, i.target_net_qty) == 0
            for i in sent
        )

    def test_flatten_window_tick_and_stream_send_only_the_flatten(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ"

        specs = [
            SleeveSpec("a", "ExitOnDrop1m", family="pullback_long", execution_mode="real"),
            SleeveSpec("b", "ExitOnDrop1m", family="pullback_long", execution_mode="real"),
        ]
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, specs,
            {"a": _ExitOnDrop1m(), "b": _ExitOnDrop1m()},
            executor=_exec,
            risk_cfg=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, max_net_lots=2,
                max_same_strategy_lots=2,
                enable_regime_overlay=False, enable_streaming_risk_gate=True,
            ),
        )
        opened = datetime(2026, 12, 3, 4, 50)
        coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert coord.current_real_net_qty == 2
        sent.clear()

        moment = datetime(2026, 12, 3, 4, 59)
        tick = coord.on_tick(40000, qty=3, tick_dt="2026-12-03 04:59:10", now=moment)
        assert tick is not None
        assert tick.reason.startswith("session_end")
        assert tick.target_net_qty == 0
        assert tick.qty == 2
        assert all(r.broker.position_size == 0 for r in coord.sleeves.values())
        assert coord.on_tick(40000, qty=3, tick_dt="2026-12-03 04:59:20", now=moment) is None
        signal = tmp_path / "signal.json"
        signal.write_text(json.dumps({
            "version": 1,
            "signal_id": "win-1",
            "issued_at": "2026-12-03T04:59:00+08:00",
            "action": "risk_off",
            "severity": "high",
            "source": "W2",
            "reason": "window",
            "direction": "bearish",
        }), encoding="utf-8")
        coord._signal_path = str(signal)
        coord._signal_ledger = SignalLedger(str(tmp_path / "portfolio" / "ledger.json"))
        coord._max_signal_age_sec = 900
        assert coord.on_streaming_poll(now=moment.replace(tzinfo=TZ_TPE)) is None
        assert len(sent) == 1 and sent[0].reason.startswith("session_end")
        assert sent[0].buy_sell == "SELL"

    def test_stop_waits_for_flatten_fill_then_restart_resumes(self, tmp_path):
        def _exec(intent: NetOrderIntent) -> str:
            return "SEQ-STOP"

        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="stop",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("stop", "AlwaysLong1m", execution_mode="real")],
            sleeves={"stop": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=_exec,
        )
        coord.start_all()
        coord.current_real_net_qty = 1
        coord._last_price = 41000
        coord.stop_all(keep_position=False)
        assert coord._pending_order is not None
        assert coord.current_real_net_qty == 1
        deadline = 100.0
        assert service_operator_stop(coord, now=90.0, deadline=deadline) == "wait"
        seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(seq, 41000) is True
        assert coord.current_real_net_qty == 0
        assert coord.guard.fill_pending is False
        assert service_operator_stop(coord, now=91.0, deadline=deadline) == "done"
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["current_real_net_qty"] == 0
        assert raw["trading_guard"]["fill_pending"] is False
        assert "pending_target_net" not in raw
        text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
        assert "service_operator_stop" in text
        assert "FillPoller.FILL_POLL_TIMEOUT" in text
        stop_at = text.find("def _fast_tick")
        finish_at = text.find('driver.finish(EXIT_OK, "stopped by STOP file or signal")', stop_at)
        assert text.find("service_operator_stop", stop_at) < finish_at

        nxt, _runner = _fresh_coord(tmp_path)
        assert nxt.start_all(broker_net_qty=0, oi_known=True) == "resumed"
        assert nxt.current_real_net_qty == 0
        assert nxt.guard.halted is False

    def test_stop_timeout_resume_accepts_saved_or_target_only(self, tmp_path):
        def _exec(intent: NetOrderIntent) -> str:
            return "SEQ-STOP"

        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="bound",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("bound", "AlwaysLong1m", execution_mode="real")],
            sleeves={"bound": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=_exec,
        )
        coord.start_all()
        coord.current_real_net_qty = 1
        coord._last_price = 41000
        coord.stop_all(keep_position=False)
        assert service_operator_stop(coord, now=10.0, deadline=10.0) == "expired"
        blob = (tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8")
        raw = json.loads(blob)
        assert raw["current_real_net_qty"] == 1
        assert raw["pending_target_net"] == 0

        for broker, expect in ((0, "resumed"), (1, "resumed"), (2, "halted"), (-3, "halted")):
            case = tmp_path / f"case{broker}"
            port = case / "portfolio"
            port.mkdir(parents=True)
            (port / STATE_FILENAME).write_text(blob, encoding="utf-8")
            sleeve = LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(case / "live"), bot_name="bound",
            )
            restarted = PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, enable_regime_overlay=False,
                ),
                specs=[SleeveSpec("bound", "AlwaysLong1m", execution_mode="real")],
                sleeves={"bound": sleeve},
                state_dir=port,
                execution_mode="auto",
            )
            assert restarted.start_all(broker_net_qty=broker, oi_known=True) == expect
            if expect == "resumed":
                assert restarted.current_real_net_qty == broker
                assert restarted.guard.halted is False
            else:
                assert restarted.guard.halted is True
                assert "position_unknown" in restarted.guard.halt_reason

    def test_stop_entry_in_flight_flattens_after_the_fill(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ-FLAT"

        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="inflight",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("inflight", "AlwaysLong1m", execution_mode="real")],
            sleeves={"inflight": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=_exec,
        )
        coord.start_all()
        coord._last_price = 41000
        entry = NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
        )
        coord._arm_pending("SEQ-ENTRY", entry, datetime(2026, 12, 3, 9, 5))
        assert coord.current_real_net_qty == 0
        coord.stop_all(keep_position=False)
        assert sent == []
        assert coord._pending_order is not None
        deadline = 100.0
        assert service_operator_stop(coord, now=90.0, deadline=deadline) == "wait"
        assert coord.note_seq_fill("SEQ-ENTRY", 41000) is True
        assert coord.current_real_net_qty == 1
        assert coord._pending_order is None
        assert service_operator_stop(coord, now=91.0, deadline=deadline) == "wait"
        assert len(sent) == 1
        assert sent[0].buy_sell == "SELL"
        assert sent[0].qty == 1
        assert sent[0].target_net_qty == 0
        assert coord._pending_order is not None
        assert coord.note_seq_fill("SEQ-FLAT", 40990) is True
        assert coord.current_real_net_qty == 0
        assert service_operator_stop(coord, now=92.0, deadline=deadline) == "done"
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["current_real_net_qty"] == 0
        assert "pending_target_net" not in raw
        text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
        assert "flatten_for_operator_stop" in text
        stop_at = text.find("def _fast_tick")
        assert text.find("FillPoller.FILL_POLL_TIMEOUT", stop_at) < text.find(
            'driver.finish(EXIT_OK, "stopped by STOP file or signal")', stop_at,
        )

    def test_stop_entry_timeout_saves_zero_or_one_for_restart(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ-FLAT"

        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="unknown",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("unknown", "AlwaysLong1m", execution_mode="real")],
            sleeves={"unknown": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=_exec,
        )
        coord.start_all()
        coord._last_price = 41000
        entry = NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
        )
        coord._arm_pending("SEQ-ENTRY", entry, datetime(2026, 12, 3, 9, 5))
        coord.stop_all(keep_position=False)
        assert service_operator_stop(coord, now=10.0, deadline=10.0) == "expired"
        assert sent == []
        blob = (tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8")
        raw = json.loads(blob)
        assert raw["current_real_net_qty"] == 0
        assert raw["pending_target_net"] == 1

        for broker, expect in ((0, "resumed"), (1, "resumed"), (2, "halted"), (-1, "halted")):
            case = tmp_path / f"case{broker}"
            port = case / "portfolio"
            port.mkdir(parents=True)
            (port / STATE_FILENAME).write_text(blob, encoding="utf-8")
            sleeve = LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(case / "live"), bot_name="unknown",
            )
            restarted = PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, enable_regime_overlay=False,
                ),
                specs=[SleeveSpec("unknown", "AlwaysLong1m", execution_mode="real")],
                sleeves={"unknown": sleeve},
                state_dir=port,
                execution_mode="auto",
            )
            assert restarted.start_all(broker_net_qty=broker, oi_known=True) == expect
            if expect == "resumed":
                assert restarted.current_real_net_qty == broker
                assert restarted.guard.halted is False
            else:
                assert restarted.guard.halted is True
                assert "position_unknown" in restarted.guard.halt_reason

    def _auto_stop_coord(self, tmp_path, executor, *, name: str):
        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name=name,
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec(name, "AlwaysLong1m", execution_mode="real")],
            sleeves={name: runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="auto",
            net_broker_executor=executor,
        )
        coord.start_all()
        coord._last_price = 41000
        return coord

    def test_stop_while_halted_sends_nothing_and_alerts(self, tmp_path):
        sent: list[NetOrderIntent] = []
        notes: list[str] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ-FLAT"

        coord = self._auto_stop_coord(tmp_path, _exec, name="haltstop")
        coord._discord_notify = notes.append
        coord.current_real_net_qty = 1
        coord.guard.on_position_unknown("position_unknown")
        assert len(coord.alerts) == 1
        assert "UNCONFIRMED" in coord.alerts[-1]
        assert notes == [coord.alerts[-1]]
        coord.stop_all(keep_position=False)
        assert sent == []
        assert service_operator_stop(coord, now=1.0, deadline=11.0) == "done"
        assert coord.current_real_net_qty == 1
        assert len(coord.alerts) == 1
        assert len(notes) == 1
        text = Path("src/portfolio/coordinator.py").read_text(encoding="utf-8")
        stop_at = text.find("def stop_all")
        nxt = text.find("\n    def ", stop_at + 1)
        body = text[stop_at:nxt]
        assert "and not self.guard.halted" in body

    def test_stop_entry_fill_then_flatten_then_finish(self, tmp_path):
        sent: list[NetOrderIntent] = []
        steps: list[str] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            steps.append(f"sent {intent.buy_sell} {intent.qty}")
            return "SEQ-FLAT"

        coord = self._auto_stop_coord(tmp_path, _exec, name="order")
        entry = NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
        )
        coord._arm_pending("SEQ-ENTRY", entry, datetime(2026, 12, 3, 9, 5))
        deadline = 100.0
        coord.stop_all(keep_position=False)
        assert sent == []
        assert service_operator_stop(coord, now=90.0, deadline=deadline) == "wait"
        steps.append("wait")
        assert coord.note_seq_fill("SEQ-ENTRY", 41000) is True
        steps.append("entry filled")
        assert coord.current_real_net_qty == 1
        assert service_operator_stop(coord, now=91.0, deadline=deadline) == "wait"
        steps.append("flatten armed")
        assert len(sent) == 1 and sent[0].buy_sell == "SELL" and sent[0].qty == 1
        assert coord.note_seq_fill("SEQ-FLAT", 40990) is True
        steps.append("flatten filled")
        assert coord.current_real_net_qty == 0
        assert service_operator_stop(coord, now=92.0, deadline=deadline) == "done"
        steps.append("finish")
        assert steps == [
            "wait",
            "entry filled",
            "sent SELL 1",
            "flatten armed",
            "flatten filled",
            "finish",
        ]
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["current_real_net_qty"] == 0
        loop = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
        stop_at = loop.find("def _fast_tick")
        finish_at = loop.find('driver.finish(EXIT_OK, "stopped by STOP file or signal")', stop_at)
        assert loop.find("service_operator_stop", stop_at) < finish_at
        assert "FillPoller.FILL_POLL_TIMEOUT" in loop[stop_at:finish_at]

    def test_stop_entry_fill_while_halted_does_not_flatten(self, tmp_path):
        sent: list[NetOrderIntent] = []
        notes: list[str] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ-FLAT"

        coord = self._auto_stop_coord(tmp_path, _exec, name="haltfill")
        coord._discord_notify = notes.append
        entry = NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
        )
        coord._arm_pending("SEQ-ENTRY", entry, datetime(2026, 12, 3, 9, 5))
        coord.guard.on_position_unknown("position_unknown")
        coord.stop_all(keep_position=False)
        deadline = 100.0
        assert service_operator_stop(coord, now=90.0, deadline=deadline) == "wait"
        assert coord.note_seq_fill("SEQ-ENTRY", 41000) is True
        assert coord.current_real_net_qty == 1
        assert service_operator_stop(coord, now=91.0, deadline=deadline) == "done"
        assert sent == []
        assert notes
        assert "unconfirmed" in notes[0].lower()
        assert coord.guard.halted is True

    def test_stop_entry_timeout_saves_target_for_restart(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ-FLAT"

        coord = self._auto_stop_coord(tmp_path, _exec, name="timeout")
        entry = NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
        )
        coord._arm_pending("SEQ-ENTRY", entry, datetime(2026, 12, 3, 9, 5))
        coord.stop_all(keep_position=False)
        assert service_operator_stop(coord, now=10.0, deadline=10.0) == "expired"
        assert sent == []
        blob = (tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8")
        raw = json.loads(blob)
        assert raw["current_real_net_qty"] == 0
        assert raw["pending_target_net"] == 1
        assert raw["trading_guard"]["fill_pending"] is True

        for broker, expect in ((0, "resumed"), (1, "resumed"), (2, "halted"), (-1, "halted")):
            case = tmp_path / f"b3-{broker}"
            port = case / "portfolio"
            port.mkdir(parents=True)
            (port / STATE_FILENAME).write_text(blob, encoding="utf-8")
            sleeve = LiveRunner(
                strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
                log_dir=str(case / "live"), bot_name="timeout",
            )
            restarted = PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(
                    symbol="TMF00", point_value=10, enable_regime_overlay=False,
                ),
                specs=[SleeveSpec("timeout", "AlwaysLong1m", execution_mode="real")],
                sleeves={"timeout": sleeve},
                state_dir=port,
                execution_mode="auto",
            )
            assert restarted.start_all(broker_net_qty=broker, oi_known=True) == expect
            if expect == "resumed":
                assert restarted.current_real_net_qty == broker
                assert restarted.guard.halted is False
            else:
                assert restarted.guard.halted is True

        # The flatten itself is sent, then the same bound expires before it confirms.
        flat = self._auto_stop_coord(tmp_path / "flat", _exec, name="timeout")
        flat._arm_pending("SEQ-ENTRY", entry, datetime(2026, 12, 3, 9, 5))
        flat.stop_all(keep_position=False)
        assert service_operator_stop(flat, now=90.0, deadline=100.0) == "wait"
        assert flat.note_seq_fill("SEQ-ENTRY", 41000) is True
        assert service_operator_stop(flat, now=91.0, deadline=100.0) == "wait"
        assert service_operator_stop(flat, now=100.0, deadline=100.0) == "expired"
        flat_blob = (tmp_path / "flat" / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8")
        flat_raw = json.loads(flat_blob)
        assert flat_raw["current_real_net_qty"] == 1
        assert flat_raw["pending_target_net"] == 0
        assert flat_raw["trading_guard"]["fill_pending"] is True
        case = tmp_path / "flat-restart"
        port = case / "portfolio"
        port.mkdir(parents=True)
        (port / STATE_FILENAME).write_text(flat_blob, encoding="utf-8")
        sleeve = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(case / "live"), bot_name="timeout",
        )
        restarted = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("timeout", "AlwaysLong1m", execution_mode="real")],
            sleeves={"timeout": sleeve},
            state_dir=port,
            execution_mode="auto",
        )
        assert restarted.start_all(broker_net_qty=0, oi_known=True) == "resumed"
        assert restarted.current_real_net_qty == 0

    def test_unconfirmed_stop_flatten_expires_at_the_deadline(self, tmp_path):
        def _exec(intent: NetOrderIntent) -> str:
            return "SEQ-FLAT"

        coord = self._auto_stop_coord(tmp_path, _exec, name="deadline")
        coord.current_real_net_qty = 1
        assert service_operator_stop(coord, now=90.0, deadline=100.0) == "wait"
        assert coord._pending_order is not None
        assert coord._operator_stop_flatten_sent is True
        assert service_operator_stop(coord, now=99.0, deadline=100.0) == "wait"
        assert service_operator_stop(coord, now=100.0, deadline=100.0) == "expired"
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["current_real_net_qty"] == 1
        assert raw["pending_target_net"] == 0
        assert raw["trading_guard"]["fill_pending"] is True

    def test_restore_without_pending_order_clears_fill_pending(self, tmp_path):
        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="gate",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("gate", "AlwaysLong1m", execution_mode="real")],
            sleeves={"gate": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="paper",
        )
        coord.guard.on_fill_pending("exit")
        coord.persist_state()
        saved = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert saved["trading_guard"]["fill_pending"] is True

        restored, runner2 = _fresh_coord(tmp_path, bot_name="gate")
        assert restored._pending_order is None
        assert restored.guard.fill_pending is False
        restored.start_all()
        moment = datetime(2026, 12, 3, 9, 0)
        intent = restored.on_1m_bar(
            Bar("TMF00", moment, 41000, 41010, 40990, 41005, 50, 60), now=moment,
        )
        assert intent is not None and intent.buy_sell == "BUY"
        assert runner2.broker.position_size == 1

    def test_restart_stop_exit_is_not_blocked_and_a_block_alerts(self, tmp_path):
        runner = LiveRunner(
            strategy=_ExitOnDrop1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="stopx",
        )
        coord = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, max_net_lots=2,
                enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("stopx", "ExitOnDrop1m", execution_mode="real")],
            sleeves={"stopx": runner},
            state_dir=tmp_path / "portfolio",
            execution_mode="paper",
        )
        coord.start_all()
        opened = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert coord.current_real_net_qty == 1
        assert runner.broker._pending_exits
        coord.guard.on_fill_pending("exit")
        coord.persist_state()
        coord.stop_all(keep_position=True)

        runner2 = LiveRunner(
            strategy=_ExitOnDrop1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="stopx",
        )
        restored = PortfolioCoordinator(
            risk_config=PortfolioRiskConfig(
                symbol="TMF00", point_value=10, max_net_lots=2,
                enable_regime_overlay=False,
            ),
            specs=[SleeveSpec("stopx", "ExitOnDrop1m", execution_mode="real")],
            sleeves={"stopx": runner2},
            state_dir=tmp_path / "portfolio",
            execution_mode="paper",
        )
        assert restored.guard.fill_pending is False
        assert restored.start_all(broker_net_qty=1, oi_known=True) == "resumed"
        assert runner2.broker.position_size == 1
        tick = restored.on_tick(
            40000, qty=2, tick_dt="2026-12-03 09:10:00", now=datetime(2026, 12, 3, 9, 10),
        )
        assert tick is not None and tick.buy_sell == "SELL"
        restored.guard.on_position_unknown("still unknown")
        before = len(restored.alerts)
        assert restored.on_tick(
            40000, qty=2, tick_dt="2026-12-03 09:11:00", now=datetime(2026, 12, 3, 9, 11),
        ) is None
        assert len(restored.alerts) > before

    def test_session_end_poll_flattens_when_the_bar_was_missed(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ"

        spec = SleeveSpec("s", "AlwaysLong1m", family="pullback_long", execution_mode="real")
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, [spec], {"s": _AlwaysLong1m()}, executor=_exec,
        )
        opened = datetime(2026, 12, 3, 4, 50)
        coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert coord.current_real_net_qty == 1
        sent.clear()
        polled = coord.on_regime_poll(now=datetime(2026, 12, 3, 4, 58))
        assert polled is not None and polled.target_net_qty == 0
        assert polled.buy_sell == "SELL"
        assert coord.sleeves["s"].broker.position_size == 0
        text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
        slow = text.find("def _slow_tick")
        assert slow != -1 and "on_regime_poll" in text[slow:slow + 400]

    def test_session_end_marker_is_per_session_and_settlement_buffer(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ"

        spec = SleeveSpec("s", "AlwaysLong1m", family="pullback_long", execution_mode="real")
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, [spec], {"s": _AlwaysLong1m()}, executor=_exec,
        )
        night = datetime(2026, 12, 3, 4, 50)
        coord.on_1m_bar(Bar("TMF00", night, 41000, 41010, 40990, 41005, 50, 60), now=night)
        sent.clear()
        at_night = datetime(2026, 12, 3, 4, 58)
        night_flat = coord.on_1m_bar(
            Bar("TMF00", at_night, 41005, 41010, 40990, 41000, 40, 60), now=at_night,
        )
        assert night_flat is not None and night_flat.target_net_qty == 0
        # 04:59:10 is still inside the night window. No second rebalance, no BUY.
        assert coord.on_tick(
            41000, qty=1, tick_dt="2026-12-03 04:59:10", now=datetime(2026, 12, 3, 4, 59, 10),
        ) is None
        day_open = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(Bar("TMF00", day_open, 41000, 41010, 40990, 41005, 40, 60), now=day_open)
        assert coord.current_real_net_qty == 1
        sent.clear()
        at_day = datetime(2026, 12, 3, 13, 43)
        day_flat = coord.on_1m_bar(
            Bar("TMF00", at_day, 41005, 41010, 40990, 41000, 40, 60), now=at_day,
        )
        assert day_flat is not None and day_flat.target_net_qty == 0
        assert day_flat.buy_sell == "SELL"
        assert session_end_flatten_due(datetime(2026, 12, 3, 13, 25), "TMF00") is None

        spec2 = SleeveSpec("s2", "AlwaysLong1m", family="pullback_long", execution_mode="real")
        settle = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path / "settle", [spec2], {"s2": _AlwaysLong1m()}, executor=_exec,
        )
        sent.clear()
        settle_open = datetime(2026, 12, 16, 9, 0)
        settle.on_1m_bar(
            Bar("TMF00", settle_open, 41000, 41010, 40990, 41005, 40, 60), now=settle_open,
        )
        assert settle.current_real_net_qty == 1
        sent.clear()
        at_settle = datetime(2026, 12, 16, 13, 25)
        assert session_end_flatten_due(at_settle, "TMF00") is not None
        fired = settle.on_1m_bar(
            Bar("TMF00", at_settle, 41005, 41010, 40990, 41000, 40, 60), now=at_settle,
        )
        assert fired is not None and fired.target_net_qty == 0
        assert settle.sleeves["s2"].broker.position_size == 0

    def test_start_all_refuses_a_foreign_bot_lock(self, tmp_path, monkeypatch):
        runner = LiveRunner(
            strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
            log_dir=str(tmp_path / "live"), bot_name="sleeve",
        )
        foreign = tmp_path / "live" / "TMF00_DEPV2"
        foreign.mkdir(parents=True)
        (foreign / ".lock").write_text("515151", encoding="utf-8")
        short_only = tmp_path / "live" / "TMF00_ShortOnly"
        short_only.mkdir()
        (short_only / ".lock").write_text("515151", encoding="utf-8")

        def _coord(mode: str) -> PortfolioCoordinator:
            return PortfolioCoordinator(
                risk_config=PortfolioRiskConfig(symbol="TMF00", enable_regime_overlay=False),
                specs=[SleeveSpec("sleeve", "AlwaysLong1m", execution_mode="real")],
                sleeves={"sleeve": runner},
                state_dir=tmp_path / "portfolio",
                execution_mode=mode,
            )

        monkeypatch.setattr(
            LiveRunner, "_pid_alive", staticmethod(lambda pid: int(pid) == 515151),
        )
        with pytest.raises(PortfolioStartRefused, match="DEPV2|ShortOnly"):
            _coord("auto").start_all()
        assert (foreign / ".lock").read_text(encoding="utf-8").strip() == "515151"
        # Paper sends no order: it runs beside the per-bot fleet, and only
        # its own sleeve dirs are checked.
        paper = _coord("paper")
        assert paper.start_all() == "started"
        assert (foreign / ".lock").read_text(encoding="utf-8").strip() == "515151"
        assert (short_only / ".lock").read_text(encoding="utf-8").strip() == "515151"
        paper.stop_all(keep_position=True)

    def test_crash_exit_keeps_position_and_loss_wire_is_in_the_ui_poll(self, tmp_path):
        sent: list[NetOrderIntent] = []

        def _exec(intent: NetOrderIntent) -> str:
            sent.append(intent)
            return "SEQ"

        spec = SleeveSpec("s", "AlwaysLong1m", family="pullback_long", execution_mode="real")
        coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
            tmp_path, [spec], {"s": _AlwaysLong1m()}, executor=_exec,
        )
        opened = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened)
        assert coord.current_real_net_qty == 1
        sent.clear()
        coord.stop_all(keep_position=True)
        assert coord.current_real_net_qty == 1
        assert sent == []
        text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
        end = text.find("def end_portfolio")
        assert "coord.stop_all(keep_position=True)" in text[end:end + 600]
        live = text.find("def _run_live_single_skcom")
        exit_at = text.find("root.mainloop()", live)
        assert "end_portfolio(coord, lifecycle)" in text[exit_at:exit_at + 400]
        ui = text.find("def _process_ui_queue")
        observe = text.find("def apply_portfolio_account_replies")
        assert observe != -1 and "apply_portfolio_account_replies," in text[ui:ui + 400]
        assert "observe_portfolio_broker_loss(" in text[observe:observe + 1500]


def _live_long(tmp_path, sent: list, *, name: str = "s"):
    """Auto coordinator whose accept does not book the fill."""

    def _exec(intent: NetOrderIntent) -> str:
        sent.append(intent)
        return f"SEQ-{len(sent)}"

    spec = SleeveSpec(name, "AlwaysLong1m", family="pullback_long", execution_mode="real")
    return TestCoordinatorEndToEndLiveSimulation()._make_coord(
        tmp_path, [spec], {name: _AlwaysLong1m()}, executor=_exec, book_fill=False,
    )


def _fill_entry(coord, when: datetime) -> None:
    seq = coord._pending_order["seq"]
    assert coord.note_seq_fill(seq, 41000, now=when) is True
    assert coord.current_real_net_qty == 1


class TestSessionEndLatchAndReversal:
    def test_live_reject_halts_session_flatten_and_does_not_resend(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from src.live.fill_report import RealFillTracker
        from scripts.run_portfolio import bind_portfolio_rejection

        sent: list[NetOrderIntent] = []
        notes: list[str] = []
        coord = _live_long(tmp_path, sent)
        coord._discord_notify = notes.append
        opened = datetime(2026, 12, 3, 9, 0)
        assert coord.on_1m_bar(
            Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
        ) is not None
        _fill_entry(coord, opened)
        sent.clear()
        close = datetime(2026, 12, 3, 13, 43)
        first = coord.on_1m_bar(
            Bar("TMF00", close, 41000, 41010, 40990, 41005, 40, 60), now=close,
        )
        assert first is not None and first.buy_sell == "SELL" and first.qty == 1
        seq = coord._pending_order["seq"]
        poller = FillPoller(coord.guard)
        tracker = RealFillTracker()
        bind_portfolio_rejection(coord, tracker, poller)
        tracker.register_order(seq, "exit", 0, 41000, qty=1)
        assert poller.start("exit", 1, order_seq=seq).type == "start_polling"
        fields = [""] * 25
        fields[0] = seq
        fields[2] = "C"
        assert tracker.on_new_data(",".join(fields)) is None
        assert coord.guard.halted is True
        assert coord.on_regime_poll(now=datetime(2026, 12, 3, 13, 44)) is None
        assert len(sent) == 1
        assert notes
        assert "unconfirmed" in notes[0].lower()

    def test_session_close_timeout_halts_and_does_not_resend(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from scripts.run_portfolio import advance_portfolio_fill_poll

        sent: list[NetOrderIntent] = []
        calls: list[tuple[str, bool]] = []

        def _note(msg: str, priority: bool = False) -> None:
            calls.append((msg, priority))

        coord = _live_long(tmp_path, sent)
        coord._discord_notify = _note
        opened = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(
            Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
        )
        _fill_entry(coord, opened)
        sent.clear()
        close = datetime(2026, 12, 3, 13, 43)
        first = coord.on_regime_poll(now=close)
        assert first is not None and first.target_net_qty == 0 and first.qty == 1
        seq = coord._pending_order["seq"]
        poller = FillPoller(coord.guard, timeout=10)
        assert poller.start("exit", 1, order_seq=seq).type == "start_polling"
        poller._start_time = 0
        assert advance_portfolio_fill_poll(coord, poller, now=10)[0] == "timeout"
        assert coord.guard.halted is True
        assert coord._session_end_flattened_key == ""
        for minute in (43, 44):
            assert coord.on_tick(
                41000, qty=1, tick_dt=f"2026-12-03 13:{minute}:10",
                now=datetime(2026, 12, 3, 13, minute, 10),
            ) is None
        assert len(sent) == 1
        assert len(calls) == 2
        text, priority = calls[0]
        reason = coord.guard.halt_reason
        assert priority is True
        assert reason in text
        assert "book +1" in text
        assert "unconfirmed" in text.lower()
        assert "assumed filled" not in text.lower()
        skip, skip_pri = calls[1]
        assert skip_pri is True
        assert "SESSION-END CLOSE DID NOT RUN" in skip
        assert "book +1" in skip
        raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert raw["guard_halted"] is True
        assert raw["guard_reason"] == reason
        restarted, _runner = _fresh_coord(tmp_path, bot_name="again")
        assert restarted.guard.halted is True
        assert restarted.guard.halt_reason == reason
        assert restarted.current_real_net_qty == 1
        again: list[tuple[str, bool]] = []

        def _again(msg: str, priority: bool = False) -> None:
            again.append((msg, priority))

        restarted._discord_notify = _again
        assert restarted.start_all(broker_net_qty=1, oi_known=True) == "halted"
        assert restarted.guard.halted is True
        assert len(again) == 1
        still, still_pri = again[0]
        assert still_pri is True
        assert "still halted" in still.lower()
        assert reason in still
        assert "book +1" in still
        assert "unconfirmed" in still.lower()
        assert restarted.on_tick(
            41000, qty=1, tick_dt="2026-12-03 13:44:20",
            now=datetime(2026, 12, 3, 13, 44, 20),
        ) is None
        # Restart drops the in-memory session key, so the skip alert may send once more.
        assert len(again) == 2
        assert "still halted" in again[0][0].lower()
        assert again[1][1] is True
        assert "SESSION-END CLOSE DID NOT RUN" in again[1][0]
        kept = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert kept["current_real_net_qty"] == 1
        assert kept["guard_halted"] is True

    def test_session_close_timeout_late_fill_books_once(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from scripts.run_portfolio import advance_portfolio_fill_poll

        sent: list[NetOrderIntent] = []
        coord = _live_long(tmp_path, sent)
        opened = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(
            Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
        )
        _fill_entry(coord, opened)
        sent.clear()
        close = datetime(2026, 12, 3, 13, 43)
        assert coord.on_regime_poll(now=close) is not None
        seq = coord._pending_order["seq"]
        poller = FillPoller(coord.guard, timeout=10)
        poller.start("exit", 1, order_seq=seq)
        poller._start_time = 0
        assert advance_portfolio_fill_poll(coord, poller, now=10)[0] == "timeout"
        assert coord.on_regime_poll(now=datetime(2026, 12, 3, 13, 44)) is None
        assert len(sent) == 1
        assert coord.note_seq_fill(seq, 40990, now=close) is True
        assert coord.current_real_net_qty == 0
        assert coord.note_seq_fill(seq, 40990, now=close) is False
        assert coord.current_real_net_qty == 0
        assert coord.on_regime_poll(now=close) is None
        assert len(sent) == 1

    def test_session_close_late_fill_and_flat_oi_lift_the_halt_once(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from scripts.run_portfolio import advance_portfolio_fill_poll

        sent: list[NetOrderIntent] = []
        coord = _live_long(tmp_path, sent)
        opened = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(
            Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
        )
        _fill_entry(coord, opened)
        sent.clear()
        close = datetime(2026, 12, 3, 13, 43)
        assert coord.on_regime_poll(now=close) is not None
        seq = coord._pending_order["seq"]
        poller = FillPoller(coord.guard, timeout=10)
        poller.start("exit", 1, order_seq=seq)
        poller._start_time = 0
        assert advance_portfolio_fill_poll(coord, poller, now=10)[0] == "timeout"
        assert coord.guard.halted is True
        assert coord.note_seq_fill(seq, 40990, oi_gen=6, now=close) is True
        assert coord.guard.halted is True
        assert coord.reconcile_account_net(0, reply_gen=7, now=close) is True
        assert coord.guard.halted is False
        assert any("RECOVERED" in msg for msg in coord.alerts)
        late = datetime(2026, 12, 3, 13, 44)
        assert coord.on_regime_poll(now=late) is None
        assert coord.on_1m_bar(
            Bar("TMF00", late, 41000, 41010, 40990, 41005, 40, 60), now=late,
        ) is None
        assert len(sent) == 1
        assert coord._session_end_flattened_key != ""

    def _one_halt_alert(self, coord) -> None:
        calls: list[tuple[str, bool]] = []

        def _note(msg: str, priority: bool = False) -> None:
            calls.append((msg, priority))

        coord._discord_notify = _note
        return calls

    def test_sleeve_exit_timeout_alerts_once(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from scripts.run_portfolio import advance_portfolio_fill_poll

        coord, _runner = _fresh_coord(tmp_path)
        calls = self._one_halt_alert(coord)
        when = datetime(2026, 12, 3, 10, 0)
        coord.current_real_net_qty = 1
        intent = NetOrderIntent(
            symbol="TMF00", current_net_qty=1, target_net_qty=0, delta_qty=-1,
            buy_sell="SELL", qty=1, is_risk_reducing=True, price_hint=41000,
            reason="tick_exit: stop",
        )
        coord._arm_pending("SEQ-X", intent, when)
        poller = FillPoller(coord.guard, timeout=10)
        poller.start("exit", 1, order_seq="SEQ-X")
        poller._start_time = 0
        assert advance_portfolio_fill_poll(coord, poller, now=10)[0] == "timeout"
        assert coord.guard.halted is True
        assert len(calls) == 1
        text, priority = calls[0]
        assert priority is True
        assert coord.guard.halt_reason in text
        assert "book +1" in text
        assert "unconfirmed" in text.lower()
        assert coord.on_tick(41000, now=when) is None
        assert len(calls) == 1

    def test_entry_timeout_alerts_once(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from scripts.run_portfolio import advance_portfolio_fill_poll

        coord, _runner = _fresh_coord(tmp_path)
        calls = self._one_halt_alert(coord)
        when = datetime(2026, 12, 3, 10, 0)
        intent = NetOrderIntent(
            symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
            buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=41000,
            reason="rebalance: entry",
        )
        coord._arm_pending("SEQ-N", intent, when)
        poller = FillPoller(coord.guard, timeout=10)
        poller.start("entry", 0, order_seq="SEQ-N")
        poller._start_time = 0
        assert advance_portfolio_fill_poll(coord, poller, now=10)[0] == "timeout"
        assert len(calls) == 1
        text, priority = calls[0]
        assert priority is True
        assert coord.guard.halt_reason in text
        assert "book +0" in text
        assert "unconfirmed" in text.lower()

    def test_oi_mismatch_alerts_once(self, tmp_path):
        coord, _runner = _fresh_coord(tmp_path)
        calls = self._one_halt_alert(coord)
        coord.current_real_net_qty = 1
        assert coord.reconcile_account_net(4) is False
        assert len(calls) == 1
        text, priority = calls[0]
        assert priority is True
        assert coord.guard.halt_reason in text
        assert "book +1" in text
        assert "unconfirmed" in text.lower()
        assert coord.reconcile_account_net(4) is False
        assert len(calls) == 1

    def test_mid_session_exit_reject_alerts_immediately(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from src.live.fill_report import RealFillTracker
        from scripts.run_portfolio import bind_portfolio_rejection

        coord, _runner = _fresh_coord(tmp_path)
        calls: list[tuple[str, bool]] = []
        coord._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
        when = datetime(2026, 12, 3, 10, 0)
        coord.current_real_net_qty = 1
        intent = NetOrderIntent(
            symbol="TMF00", current_net_qty=1, target_net_qty=0, delta_qty=-1,
            buy_sell="SELL", qty=1, is_risk_reducing=True, price_hint=41000,
            reason="tick_exit: stop",
        )
        coord._arm_pending("SEQ-REJ", intent, when)
        poller = FillPoller(coord.guard)
        tracker = RealFillTracker()
        bind_portfolio_rejection(coord, tracker, poller)
        tracker.register_order("SEQ-REJ", "exit", 0, 41000, qty=1)
        assert poller.start("exit", 1, order_seq="SEQ-REJ").type == "start_polling"
        fields = [""] * 25
        fields[0] = "SEQ-REJ"
        fields[2] = "C"
        assert tracker.on_new_data(",".join(fields)) is None
        assert coord.guard.halted is True
        assert len(calls) == 1
        assert calls[0][1] is True
        assert "unconfirmed" in calls[0][0].lower()
        assert coord.rebalance(now=when, price_hint=41000) is None

    def test_untracked_reject_halts_instead_of_clearing(self, tmp_path):
        from src.live.fill_poller import FillPoller
        from src.live.fill_report import RealFillTracker
        from scripts.run_portfolio import bind_portfolio_rejection

        coord, _runner = _fresh_coord(tmp_path)
        calls: list[tuple[str, bool]] = []
        coord._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
        when = datetime(2026, 12, 3, 10, 0)
        coord.current_real_net_qty = 1
        intent = NetOrderIntent(
            symbol="TMF00", current_net_qty=1, target_net_qty=0, delta_qty=-1,
            buy_sell="SELL", qty=1, is_risk_reducing=True, price_hint=41000,
            reason="tick_exit: stop",
        )
        coord._arm_pending("SEQ-MISS", intent, when)
        tracker = RealFillTracker()
        poller = FillPoller(coord.guard)
        bind_portfolio_rejection(coord, tracker, poller)
        tracker.register_order("SEQ-MISS", "exit", 0, 41000, qty=1)
        fields = [""] * 25
        fields[0] = "SEQ-MISS"
        fields[2] = "C"
        tracker.on_new_data(",".join(fields))
        assert coord.guard.halted is True
        assert coord._pending_order is not None
        assert len(calls) == 1
        assert calls[0][1] is True
        assert coord.rebalance(now=when, price_hint=41000) is None

    def test_daily_loss_pause_alerts_once(self, tmp_path):
        coord, _runner = _fresh_coord(tmp_path)
        coord.execution_mode = "auto"
        calls: list[tuple[str, bool]] = []
        coord._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
        coord.note_broker_loss(-20_001, day_key="2026-12-03")
        assert coord.guard.paused is True
        assert len(calls) == 1
        text, priority = calls[0]
        assert priority is True
        assert "Daily Loss Limit" in text
        coord.note_broker_loss(-20_500, day_key="2026-12-03")
        assert len(calls) == 1

    def test_priority_is_passed_to_the_real_notifier(self):
        from scripts.run_portfolio import portfolio_discord_alert

        class _Notifier:
            enabled = True

            def __init__(self) -> None:
                self.calls: list[tuple[str, bool]] = []

            def notify(self, message: str, *, priority: bool = False) -> None:
                self.calls.append((message, priority))

        disc = _Notifier()
        portfolio_discord_alert(disc, "halt line", priority=True)
        assert disc.calls == [("halt line", True)]

    def test_short_book_still_halted_keeps_the_sign(self, tmp_path):
        coord, _runner = _fresh_coord(tmp_path, bot_name="short")
        when = datetime(2026, 12, 3, 10, 0)
        coord.current_real_net_qty = -1
        coord.guard.on_position_unknown("position_unknown: short book")
        coord.persist_state(now=when)
        fresh, _other = _fresh_coord(tmp_path, bot_name="short2")
        calls: list[tuple[str, bool]] = []
        fresh._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
        assert fresh.guard.halted is True
        assert fresh.current_real_net_qty == -1
        assert fresh.start_all(broker_net_qty=-1, oi_known=True) == "halted"
        assert len(calls) == 1
        text, priority = calls[0]
        assert priority is True
        assert "still halted" in text.lower()
        assert "book -1" in text
        kept = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert kept["current_real_net_qty"] == -1

    def test_resume_mismatch_alert_shows_persisted_net(self, tmp_path):
        coord, _runner = _fresh_coord(tmp_path, bot_name="keep")
        when = datetime(2026, 12, 3, 10, 0)
        coord.current_real_net_qty = 2
        coord.persist_state(now=when)
        fresh, _other = _fresh_coord(tmp_path, bot_name="keep2")
        calls: list[tuple[str, bool]] = []
        fresh._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
        assert fresh.start_all(broker_net_qty=0, oi_known=True) == "halted"
        assert len(calls) == 1
        text, priority = calls[0]
        assert priority is True
        assert "persisted net +2" in text
        assert "book +2" in text
        kept = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
        assert kept["current_real_net_qty"] == 2

    def test_failed_alert_retries_on_the_next_tick(self, tmp_path):
        coord, _runner = _fresh_coord(tmp_path, bot_name="retry")

        def _down(msg: str, priority: bool = False) -> None:
            raise RuntimeError("discord down")

        coord._discord_notify = _down
        coord.guard.on_position_unknown("position_unknown: retry")
        calls: list[tuple[str, bool]] = []
        coord._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
        assert coord.on_tick(
            41000, qty=1, tick_dt="2026-12-03 10:01:00",
            now=datetime(2026, 12, 3, 10, 1),
        ) is None
        assert len(calls) == 1
        assert calls[0][1] is True
        assert coord.on_tick(
            41000, qty=1, tick_dt="2026-12-03 10:02:00",
            now=datetime(2026, 12, 3, 10, 2),
        ) is None
        assert len(calls) == 1

    def test_stop_declined_with_open_book_is_only_a_log(self, tmp_path, caplog):
        import logging
        coord, _runner = _fresh_coord(tmp_path, bot_name="stoplog")
        coord.current_real_net_qty = 1
        coord.guard.on_position_unknown("position_unknown: stop")
        with caplog.at_level(logging.WARNING):
            coord.stop_all(keep_position=False)
        assert coord.current_real_net_qty == 1
        assert any("STOP declined" in rec.message for rec in caplog.records)

    def test_clear_halt_allows_the_same_reason_to_alert_again(self, tmp_path):
        coord, _runner = _fresh_coord(tmp_path, bot_name="episode")
        calls: list[tuple[str, bool]] = []
        coord._discord_notify = lambda msg, priority=False: calls.append((msg, priority))
        coord.guard.on_position_unknown("position_unknown: again")
        assert len(calls) == 1
        coord.guard.clear_halt()
        coord.guard.on_position_unknown("position_unknown: again")
        assert len(calls) == 2

    def test_halted_session_end_does_not_retry(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _live_long(tmp_path, sent)
        opened = datetime(2026, 12, 3, 9, 0)
        coord.on_1m_bar(
            Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
        )
        _fill_entry(coord, opened)
        sent.clear()
        coord.guard.on_position_unknown("position_unknown")
        close = datetime(2026, 12, 3, 13, 43)
        assert coord.on_regime_poll(now=close) is None
        assert coord.on_regime_poll(now=datetime(2026, 12, 3, 13, 44)) is None
        assert sent == []
        assert sum("unconfirmed" in msg.lower() for msg in coord.alerts) == 1

    def test_halted_ticks_write_state_at_most_once(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _live_long(tmp_path, sent)
        coord.guard.on_position_unknown("position_unknown")
        coord.persist_state(now=datetime(2026, 12, 3, 10, 0))
        writes = {"n": 0}
        real = coord.persist_state

        def _count(*args, **kwargs):
            writes["n"] += 1
            return real(*args, **kwargs)

        coord.persist_state = _count
        for minute in range(5):
            assert coord.on_tick(
                41000, qty=1, tick_dt=f"2026-12-03 10:0{minute}:00",
                now=datetime(2026, 12, 3, 10, minute),
            ) is None
        assert writes["n"] <= 1
        assert sent == []

    def test_reversal_closes_before_it_opens(self, tmp_path):
        from scripts.run_portfolio import portfolio_order_new_close

        def _case(book: int, side: OrderSide, name: str) -> None:
            sent: list[NetOrderIntent] = []

            def _exec(intent: NetOrderIntent) -> str:
                sent.append(intent)
                return f"SEQ-{name}-{len(sent)}"

            spec = SleeveSpec(name, "leg", family="pullback_long", execution_mode="real")
            strat = _AlwaysLong1m() if side == OrderSide.LONG else _AlwaysShort1m()
            coord = TestCoordinatorEndToEndLiveSimulation()._make_coord(
                tmp_path / name, [spec], {name: strat}, executor=_exec, book_fill=False,
            )
            runner = coord.sleeves[name]
            runner.broker.position_size = 1
            runner.broker.position_side = side
            coord.current_real_net_qty = book
            moment = datetime(2026, 12, 3, 10, 0)
            first = coord.rebalance(now=moment, price_hint=41000)
            assert first is not None
            assert first.qty == 1 and first.target_net_qty == 0
            assert abs(first.delta_qty) == 1
            assert portfolio_order_new_close(book, 0) == 1
            assert all(order.qty != 2 for order in sent)
            assert coord.rebalance(now=moment, price_hint=41000) is None
            assert len(sent) == 1
            assert coord.note_order_rejected(coord._pending_order["seq"], now=moment) is True
            retry = coord.rebalance(now=moment, price_hint=41000)
            assert retry is not None and retry.target_net_qty == 0
            assert all(order.target_net_qty == 0 for order in sent)
            assert coord.note_seq_fill(coord._pending_order["seq"], 41000, now=moment) is True
            assert coord.current_real_net_qty == 0
            opened = coord.rebalance(now=datetime(2026, 12, 3, 10, 1), price_hint=41000)
            assert opened is not None and opened.qty == 1
            assert opened.target_net_qty == (1 if side == OrderSide.LONG else -1)
            assert portfolio_order_new_close(0, opened.target_net_qty) == 0
            assert all(order.qty != 2 for order in sent)

        _case(1, OrderSide.SHORT, "to_short")
        _case(-1, OrderSide.LONG, "to_long")
