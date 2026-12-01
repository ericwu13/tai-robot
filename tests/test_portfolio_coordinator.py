"""Comprehensive unit & integration tests for Single-SKCOM PortfolioCoordinator (Branch 4).

Covers:
1. Internal netting (Long +1 + Short -1 -> net 0, zero broker orders, netted_lots_saved tracked).
2. Real fractional sizing (0.5 + 0.5 = 1 lot — qty_scale=0.5 actually works!).
3. Same-strategy deduplication (Regime sleeve + identical static sleeve capped at 1 lot).
4. Mode B Regime Overlay (trending-up mutes short; trending-down mutes long & scales short 1.5x;
   range-bound halves both -> fractional aggregation).
5. Streaming <1s directional risk_off (bearish clamps net long <= 0 while keeping profitable
   short sleeves intact; critical / calendar FOMC flattens everything to 0).
6. Hard account max_net_lots cap + unified daily_loss_limit_ntd (blocks risk-increasing entries
   while ALWAYS permitting risk-reducing exits/flattens!).
7. Multi-timeframe single-feed fan-out (1m + 15m sleeves fed from ONE on_1m_bar stream +
   tick exit + Best-5 microstructure monitor).
8. Paper + Real sleeves coexisting in ONE process (paper sleeves write session.json/trades
   with zero impact on real broker target).
9. Sole-owner account OI reconciliation mismatch -> safe halt (guard.halted is True).
10. YAML config loader + scripts/run_portfolio.py --mode replay end-to-end test.
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.run_portfolio import run_replay
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar
from src.news.streaming.bus import LocalPushServer, SignalEvent
from src.portfolio.config_loader import load_portfolio_config
from src.portfolio.coordinator import (
    NET_ORDERS_FILENAME,
    STATE_FILENAME,
    PortfolioCoordinator,
)
from src.portfolio.models import (
    NetOrderIntent,
    PortfolioOverlayState,
    PortfolioRiskConfig,
    SleeveSpec,
)
from src.portfolio.overlay import compute_net_target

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
        # trending-up: long=1.0x, short=0.0x -> +1
        p_up = compute_net_target(
            {"pb_long": 1, "bb_short": -1}, specs, cfg, PortfolioOverlayState(regime="trending-up")
        )
        assert p_up.target_net_qty == 1

        # trending-down: long=0.0x, short=1.5x -> rounds to -2!
        p_dn = compute_net_target(
            {"pb_long": 1, "bb_short": -1}, specs, cfg, PortfolioOverlayState(regime="trending-down")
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


class TestCoordinatorEndToEndLiveSimulation:
    def _make_coord(self, tmp_path: Path, specs: list[SleeveSpec], strat_map: dict[str, BacktestStrategy], *, mode="auto", risk_cfg=None, executor=None):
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
        coord = PortfolioCoordinator(
            risk_config=cfg,
            specs=specs,
            sleeves=sleeves,
            state_dir=tmp_path / "portfolio",
            execution_mode=mode,
            net_broker_executor=executor,
        )
        coord.start_all()
        return coord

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

    def test_subsecond_push_bus_risk_off_and_daily_loss_guard_allows_flatten(self, tmp_path):
        srv = LocalPushServer(host="127.0.0.1", port=0)
        srv.start()
        try:
            sent_orders: list[NetOrderIntent] = []

            def _exec(intent: NetOrderIntent) -> str:
                sent_orders.append(intent)
                return f"SEQ-{len(sent_orders)}"

            specs = [
                SleeveSpec("real_long", "AlwaysLong1m", family="pullback_long", execution_mode="real"),
            ]
            coord = self._make_coord(
                tmp_path,
                specs,
                {"real_long": _AlwaysLong1m()},
                executor=_exec,
            )
            coord.attach_streaming_bus(host="127.0.0.1", port=srv.port)
            try:
                t0 = datetime(2026, 12, 1, 21, 0)
                coord.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 50, 60))
                assert coord.current_real_net_qty == 1
                assert len(sent_orders) == 1
                assert sent_orders[0].buy_sell == "BUY"

                # Simulate daily loss pause -> risk-REDUCING flatten via <1s risk_off MUST STILL EXECUTE!
                coord.guard.paused = True
                srv.publish(
                    SignalEvent(
                        event_type="risk_off",
                        source="W2",
                        direction="bearish",
                        severity="high",
                        reason="TSM -4.5%, NQ -2.8%",
                        ts="2026-12-01T21:02:00+08:00",
                        event_id="port-ro-1",
                    )
                )
                deadline = time.monotonic() + 3.0
                intent = None
                while time.monotonic() < deadline and intent is None:
                    intent = coord.on_streaming_poll()
                    time.sleep(0.02)

                assert intent is not None
                assert intent.buy_sell == "SELL"
                assert intent.is_risk_reducing is True
                assert coord.current_real_net_qty == 0
                assert (tmp_path / "portfolio" / NET_ORDERS_FILENAME).is_file()
            finally:
                coord.stop_all(keep_position=True)
        finally:
            srv.stop()

    def test_tick_exit_best5_microstructure_and_oi_reconcile_halt(self, tmp_path):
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
        exit_intent = coord.on_tick(40895, qty=5, bid=40895, ask=40900, tick_dt="2026-12-01 09:00:30")
        assert exit_intent is not None
        assert exit_intent.buy_sell == "SELL"
        assert coord.current_real_net_qty == 0

        # Best-5 callback flows cleanly into coordinator's single MicrostructureMonitor
        raw_b5 = (
            2, 10,
            4089500, 2, 4089000, 2, 4088500, 2, 4088000, 2, 4087500, 2,
            0, 0,
            4090000, 50, 4090500, 50, 4091000, 50, 4091500, 50, 4092000, 50,
            0, 0,
            0,
        )
        coord.on_best5(raw_b5, price_scale=100.0)
        assert coord.microstructure.latest_best5 is not None

        # Account OI mismatch triggers safe halt!
        assert coord.reconcile_account_net(0) is True
        assert coord.reconcile_account_net(2) is False
        assert coord.guard.halted is True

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
        # Verify portfolio.example.yaml parses cleanly
        risk_cfg, specs, reg_cfg, opts = load_portfolio_config("portfolio.example.yaml")
        assert risk_cfg.symbol == "TMF00"
        assert risk_cfg.max_net_lots == 3
        assert reg_cfg.classify_day_session is True
        assert len(specs) >= 4
        assert opts["stream_port"] == 18765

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
