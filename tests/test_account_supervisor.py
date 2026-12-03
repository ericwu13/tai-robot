"""Comprehensive unit & integration tests for Stage-3 AccountRiskSupervisor.

Covers:
1. Multi-coordinator registration (tmf_taiex + mgc_gold), aggregate margin &
   realized + unrealized P&L calculation, JSON snapshot & atomic persistence,
   unregister & validation.
2. Margin utilization cap blocking risk-increasing entries across coordinators
   (including projected post-trade margin & concurrent TOCTOU guard via
   wrap_executor) while ALWAYS allowing risk-reducing exits, and clean pause
   restoration without overwriting coordinator halts or local pauses.
3. Broker maintenance margin rate thresholds: warning (<150% blocks entries)
   and critical (<110% triggers emergency flatten on non-halted coordinators)
   with non-destructive preservation of streaming risk_off.
4. Aggregate daily loss limit across two coordinators (neither breaching its
   own individual limit, combined realized + unrealized breaching global cap).
5. Global account drawdown throttle (5% -> 0.5x, 10% -> 0.25x) with recovery
   hysteresis propagating across coordinators without loosening stricter local
   throttles.
6. Global Kill Switch flattening all non-halted coordinators, persisting active
   Kill Switch & equity high-water mark across restarts, explicit
   reset_kill_switch(), flatten_all=False mode, and stop_all().
"""

from __future__ import annotations

import json
import threading
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec
from src.portfolio.supervisor import (
    SUPERVISOR_STATE_FILENAME,
    AccountRiskConfig,
    AccountRiskSupervisor,
    AccountSnapshot,
    CoordinatorRegistration,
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


class _AlwaysShort1m(BacktestStrategy):
    display_name = "AlwaysShort1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Short", OrderSide.SHORT, qty=1)


def _make_coordinator(
    tmp_path: Path,
    name: str,
    *,
    symbol: str,
    point_value: int,
    max_net_lots: int = 5,
    daily_loss_limit_ntd: int = 20_000,
    mode: str = "auto",
    strategy: BacktestStrategy | None = None,
    base_weight: float = 1.0,
    enable_streaming_risk_gate: bool = True,
    executor=None,
) -> tuple[PortfolioCoordinator, list[NetOrderIntent]]:
    sent: list[NetOrderIntent] = []

    def _default_exec(intent: NetOrderIntent) -> str:
        sent.append(intent)
        return f"{name}-SEQ-{len(sent)}"

    strat = strategy or _AlwaysLong1m()
    sid = f"{name}_s1"
    spec = SleeveSpec(
        sleeve_id=sid,
        strategy_name=strat.display_name,
        symbol=symbol,
        family="pullback_long",
        execution_mode="real",
        base_weight=base_weight,
        max_lots=max_net_lots,
    )
    runner = LiveRunner(
        strategy=strat,
        symbol=symbol,
        point_value=point_value,
        log_dir=str(tmp_path / f"live_{name}"),
        bot_name=sid,
    )
    cfg = PortfolioRiskConfig(
        symbol=symbol,
        point_value=point_value,
        max_net_lots=max_net_lots,
        max_gross_lots=max_net_lots * 2,
        max_same_strategy_lots=max_net_lots,
        daily_loss_limit_ntd=daily_loss_limit_ntd,
        enable_regime_overlay=False,
        enable_inv_vol_weights=False,
        enable_streaming_risk_gate=enable_streaming_risk_gate,
    )
    holder: dict = {}

    def _exec(intent: NetOrderIntent):
        seq = (executor if executor is not None else _default_exec)(intent)
        if seq is not None and mode == "auto":
            holder["coord"].acknowledge_simulated_fill()
        return seq

    coord = PortfolioCoordinator(
        risk_config=cfg,
        specs=[spec],
        sleeves={sid: runner},
        state_dir=tmp_path / f"state_{name}",
        execution_mode=mode,
        net_broker_executor=_exec,
    )
    holder["coord"] = coord
    coord.start_all()
    return coord, sent


def _make_intent(
    symbol: str,
    current_net_qty: int,
    target_net_qty: int,
    *,
    is_risk_reducing: bool | None = None,
) -> NetOrderIntent:
    delta = target_net_qty - current_net_qty
    assert delta != 0
    if is_risk_reducing is None:
        if target_net_qty == 0:
            reducing = current_net_qty != 0
        elif (current_net_qty > 0 and target_net_qty > 0) or (
            current_net_qty < 0 and target_net_qty < 0
        ):
            reducing = abs(target_net_qty) < abs(current_net_qty)
        else:
            reducing = False
    else:
        reducing = is_risk_reducing
    return NetOrderIntent(
        symbol=symbol,
        current_net_qty=current_net_qty,
        target_net_qty=target_net_qty,
        delta_qty=delta,
        buy_sell="BUY" if delta > 0 else "SELL",
        qty=abs(delta),
        is_risk_reducing=reducing,
    )


class TestRegistrationAndAggregation:
    def test_multi_coordinator_margin_and_pnl_aggregation_and_persistence(
        self, tmp_path: Path
    ):
        tmf, _ = _make_coordinator(
            tmp_path, "tmf", symbol="TMF00", point_value=10, base_weight=2.0
        )
        mgc, _ = _make_coordinator(
            tmp_path,
            "mgc",
            symbol="MGC",
            point_value=320,
            strategy=_AlwaysShort1m(),
            base_weight=1.0,
        )

        sup_cfg = AccountRiskConfig(
            account_id="acct-multi-01",
            account_equity_twd=500_000.0,
            max_total_margin_ratio=0.50,
            state_dir=str(tmp_path / "sup"),
        )
        sup = AccountRiskSupervisor(sup_cfg)
        reg_tmf = sup.register(
            "tmf_taiex", tmf, margin_per_lot_twd=18_500.0, asset_class="equity_index"
        )
        reg_mgc = sup.register(
            "mgc_gold", mgc, margin_per_lot_twd=50_000.0, asset_class="metals"
        )
        assert isinstance(reg_tmf, CoordinatorRegistration)
        assert isinstance(reg_mgc, CoordinatorRegistration)
        assert set(sup.registrations.keys()) == {"tmf_taiex", "mgc_gold"}

        # Feed bars: TMF enters +2 @ 41000, then moves to 41050 (+1,000 unrealized)
        # MGC enters -1 @ 2650, then moves to 2660 (-3,200 unrealized)
        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ_TPE)
        tmf.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 10, 60))
        tmf.on_1m_bar(
            Bar("TMF00", t0 + timedelta(minutes=1), 41000, 41060, 41000, 41050, 10, 60)
        )
        mgc.on_1m_bar(Bar("MGC", t0, 2650, 2655, 2645, 2650, 10, 60))
        mgc.on_1m_bar(
            Bar("MGC", t0 + timedelta(minutes=1), 2650, 2662, 2648, 2660, 10, 60)
        )

        assert tmf.current_real_net_qty == 2
        assert mgc.current_real_net_qty == -1

        # Add realized P&L on TMF (+5,000) and MGC (-1,500)
        tmf._realized_net_pnl_twd = 5_000.0
        tmf.overlay.cumulative_realized_pnl_twd = 12_000.0
        mgc._realized_net_pnl_twd = -1_500.0
        mgc.overlay.cumulative_realized_pnl_twd = -4_000.0

        snap = sup.evaluate(now=t0 + timedelta(minutes=2))
        assert isinstance(snap, AccountSnapshot)
        # Used margin: 2 * 18_500 + 1 * 50_000 = 87_000
        assert snap.used_margin_twd == pytest.approx(87_000.0)
        assert snap.margin_utilization == pytest.approx(87_000.0 / 500_000.0)
        # Daily PnL: (5000 + 1000) + (-1500 - 3200) = +1300
        assert snap.aggregate_daily_pnl_twd == pytest.approx(1_300.0)
        # Cum PnL: (12000 + 1000) + (-4000 - 3200) = +5800
        assert snap.aggregate_cum_pnl_twd == pytest.approx(5_800.0)
        assert snap.entries_blocked is False
        assert snap.kill_switch_active is False
        assert len(snap.coordinators) == 2

        # Atomic JSON persistence check & strict JSON serialization
        state_file = tmp_path / "sup" / SUPERVISOR_STATE_FILENAME
        assert state_file.is_file()
        persisted = json.loads(state_file.read_text(encoding="utf-8"))
        assert persisted["account_id"] == "acct-multi-01"
        assert persisted["used_margin_twd"] == pytest.approx(87_000.0)
        assert persisted["maint_rate_pct"] is None
        assert len(persisted["coordinators"]) == 2
        assert json.loads(json.dumps(snap.to_dict())) == persisted

        # Unregister removes coordinator cleanly
        removed = sup.unregister("mgc_gold")
        assert removed is not None and removed.coordinator_id == "mgc_gold"
        snap2 = sup.evaluate(now=t0 + timedelta(minutes=3))
        assert snap2.used_margin_twd == pytest.approx(37_000.0)
        assert len(snap2.coordinators) == 1

    def test_validation_and_unknown_coordinator_fail_closed(self, tmp_path: Path):
        tmf, _ = _make_coordinator(tmp_path, "tmf", symbol="TMF00", point_value=10)
        sup = AccountRiskSupervisor(AccountRiskConfig(state_dir=str(tmp_path / "sup")))
        with pytest.raises(ValueError):
            sup.register("", tmf, margin_per_lot_twd=18_500.0)
        with pytest.raises(ValueError):
            sup.register("tmf", tmf, margin_per_lot_twd=-100.0)

        ok, reason = sup.check_order_allowed("missing", _make_intent("TMF00", 0, 1))
        assert ok is False
        assert "unknown" in reason


class TestMarginCapAndRiskReducingExits:
    def test_projected_margin_cap_blocks_entries_but_always_allows_exits(
        self, tmp_path: Path
    ):
        tmf, _ = _make_coordinator(tmp_path, "tmf", symbol="TMF00", point_value=10)
        mgc, _ = _make_coordinator(tmp_path, "mgc", symbol="MGC", point_value=320)

        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=500_000.0,
                max_total_margin_ratio=0.50,  # 250k max margin
                state_dir=str(tmp_path / "sup"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)

        # Current used margin: 4*18.5k (74k) + 3*50k (150k) = 224k (44.8% < 50%)
        tmf.current_real_net_qty = 4
        mgc.current_real_net_qty = 3
        snap = sup.evaluate()
        assert snap.entries_blocked is False
        assert tmf.guard.paused is False
        assert mgc.guard.paused is False

        # +1 TMF (+18.5k -> 242.5k = 48.5% <= 50%): ALLOWED
        ok_tmf, _ = sup.check_order_allowed("tmf_taiex", _make_intent("TMF00", 4, 5))
        assert ok_tmf is True

        # +1 MGC (+50k -> 274k = 54.8% > 50%): BLOCKED!
        ok_mgc, reason_mgc = sup.check_order_allowed(
            "mgc_gold", _make_intent("MGC", 3, 4)
        )
        assert ok_mgc is False
        assert "projected margin" in reason_mgc

        # Push current margin over cap: MGC 4 lots -> 74k + 200k = 274k (54.8% >= 50%)
        mgc.current_real_net_qty = 4
        snap_over = sup.evaluate()
        assert snap_over.entries_blocked is True
        assert "margin_utilization" in snap_over.entries_blocked_reason
        assert tmf.guard.paused is True
        assert mgc.guard.paused is True

        # Risk-REDUCING exits MUST ALWAYS be allowed on BOTH coordinators!
        ok_exit_tmf, r1 = sup.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 4, 2, is_risk_reducing=True)
        )
        ok_flat_mgc, r2 = sup.check_order_allowed(
            "mgc_gold", _make_intent("MGC", 4, 0, is_risk_reducing=True)
        )
        assert ok_exit_tmf is True and r1 == ""
        assert ok_flat_mgc is True and r2 == ""

        # Broker-halted coordinator MUST still block even risk-reducing exits
        tmf.guard.on_position_unknown("OI mismatch")
        ok_halted, reason_halted = sup.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 4, 0, is_risk_reducing=True)
        )
        assert ok_halted is False
        assert "halted" in reason_halted

        # Clear margin pressure -> MGC unpauses cleanly, TMF keeps its broker halt intact!
        mgc.current_real_net_qty = 1  # 74k + 50k = 124k (24.8% < 50%)
        snap_clear = sup.evaluate()
        assert snap_clear.entries_blocked is False
        assert mgc.guard.paused is False
        assert tmf.guard.halted is True
        assert "OI mismatch" in tmf.guard.halt_reason

    def test_supervisor_preserves_coordinator_own_local_pause(self, tmp_path: Path):
        tmf, _ = _make_coordinator(
            tmp_path, "tmf", symbol="TMF00", point_value=10, daily_loss_limit_ntd=10_000
        )
        mgc, _ = _make_coordinator(
            tmp_path, "mgc", symbol="MGC", point_value=320, daily_loss_limit_ntd=20_000
        )
        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=200_000.0,
                max_total_margin_ratio=0.50,
                state_dir=str(tmp_path / "sup"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=20_000.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)

        # TMF hits its OWN local pause before supervisor ever blocks
        tmf.guard.update_pnl(-12_000, day_key="2026-12-01")
        assert tmf.guard.paused is True

        # MGC pushes margin over 50% (3*50k = 150k / 200k = 75%)
        mgc.current_real_net_qty = 3
        sup.evaluate()
        assert mgc.guard.paused is True
        assert tmf.guard.paused is True

        # Margin drops back to 0% -> MGC restores, TMF MUST stay paused!
        mgc.current_real_net_qty = 0
        sup.evaluate()
        assert mgc.guard.paused is False
        assert tmf.guard.paused is True

    def test_wrap_executor_prevents_concurrent_margin_toctou_race(
        self, tmp_path: Path
    ):
        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=100_000.0,
                max_total_margin_ratio=0.50,  # 50k max -> only ONE 40k order fits!
                state_dir=str(tmp_path / "sup"),
            )
        )
        coord_a, _ = _make_coordinator(tmp_path, "ca", symbol="TMF00", point_value=10)
        coord_b, _ = _make_coordinator(tmp_path, "cb", symbol="MGC", point_value=320)
        sup.register("ca", coord_a, margin_per_lot_twd=40_000.0)
        sup.register("cb", coord_b, margin_per_lot_twd=40_000.0)

        accepted: list[str] = []

        def make_exec(cid: str, coord: PortfolioCoordinator):
            def _exec(intent: NetOrderIntent) -> str:
                # Commit net qty inside supervisor lock atomically with check
                coord.current_real_net_qty = intent.target_net_qty
                accepted.append(cid)
                return f"SEQ-{cid}"

            return sup.wrap_executor(cid, _exec)

        exec_a = make_exec("ca", coord_a)
        exec_b = make_exec("cb", coord_b)

        barrier = threading.Barrier(2)
        results: list[str | None] = [None, None]

        def worker(idx: int, fn, sym: str):
            barrier.wait()
            results[idx] = fn(_make_intent(sym, 0, 1))

        t1 = threading.Thread(target=worker, args=(0, exec_a, "TMF00"))
        t2 = threading.Thread(target=worker, args=(1, exec_b, "MGC"))
        t1.start()
        t2.start()
        t1.join()
        t2.join()

        # Exactly ONE of the two concurrent 40k orders succeeded; the second was blocked!
        assert len(accepted) == 1
        assert sum(1 for r in results if r is not None) == 1
        assert sup.snapshot().used_margin_twd == pytest.approx(40_000.0)


class TestMaintenanceMarginRateControls:
    def test_maint_rate_warning_blocks_entries_and_critical_triggers_flatten(
        self, tmp_path: Path
    ):
        tmf, sent_tmf = _make_coordinator(
            tmp_path, "tmf", symbol="TMF00", point_value=10, base_weight=2.0
        )
        mgc, sent_mgc = _make_coordinator(
            tmp_path,
            "mgc",
            symbol="MGC",
            point_value=320,
            strategy=_AlwaysShort1m(),
            base_weight=1.0,
        )
        halted_c, sent_halted = _make_coordinator(
            tmp_path, "hlt", symbol="MNQ", point_value=60, base_weight=1.0
        )

        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=500_000.0,
                min_maint_rate_pct=150.0,
                critical_maint_rate_pct=110.0,
                state_dir=str(tmp_path / "sup"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)
        sup.register("mnq_us", halted_c, margin_per_lot_twd=60_000.0)

        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ_TPE)
        tmf.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 10, 60))
        mgc.on_1m_bar(Bar("MGC", t0, 2650, 2655, 2645, 2650, 10, 60))
        halted_c.on_1m_bar(Bar("MNQ", t0, 21000, 21010, 20990, 21000, 10, 60))
        assert tmf.current_real_net_qty == 2
        assert mgc.current_real_net_qty == -1
        assert halted_c.current_real_net_qty == 1

        # Pre-existing streaming risk_off on mgc should be restored after recovery
        mgc.overlay.risk_off_direction = "bullish"
        mgc.overlay.risk_off_source = "W2"
        mgc.overlay.risk_off_reason = "gold spike"

        # Broker-halt mnq_us so emergency flatten must NOT touch it
        halted_c.guard.on_position_unknown("desync")

        # 1. Warning zone (<150%, >=110%): blocks new entries, does NOT flatten!
        sup.update_account_metrics(maint_rate_pct=140.0, now=t0)
        snap_warn = sup.evaluate(now=t0 + timedelta(seconds=10))
        assert snap_warn.entries_blocked is True
        assert "low_maint_rate" in snap_warn.entries_blocked_reason
        assert tmf.guard.paused is True
        assert mgc.guard.paused is True
        assert tmf.current_real_net_qty == 2  # still open!
        assert mgc.current_real_net_qty == -1

        ok_new, reason_new = sup.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 2, 3)
        )
        assert ok_new is False
        assert "maintenance margin" in reason_new
        ok_red, _ = sup.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 2, 1, is_risk_reducing=True)
        )
        assert ok_red is True

        # 2. Critical zone (<110%): sets risk_off="both" and flattens ALL non-halted!
        sup.update_account_metrics(maint_rate_pct=105.0, now=t0 + timedelta(seconds=20))
        snap_crit = sup.evaluate(now=t0 + timedelta(seconds=25))
        assert snap_crit.entries_blocked is True
        assert "critical_maint_rate" in snap_crit.entries_blocked_reason
        assert tmf.overlay.risk_off_direction == "both"
        assert mgc.overlay.risk_off_direction == "both"
        assert tmf.current_real_net_qty == 0
        assert mgc.current_real_net_qty == 0
        assert sent_tmf[-1].buy_sell == "SELL" and sent_tmf[-1].qty == 2
        assert sent_mgc[-1].buy_sell == "BUY" and sent_mgc[-1].qty == 1
        # Halted coordinator was NOT flattened
        assert halted_c.current_real_net_qty == 1
        assert len(sent_halted) == 1  # only its original entry

        # 3. Maintenance rate recovers to 180% -> unpauses & restores prior W2 risk_off!
        sup.update_account_metrics(maint_rate_pct=180.0, now=t0 + timedelta(seconds=40))
        snap_ok = sup.evaluate(now=t0 + timedelta(seconds=45))
        assert snap_ok.entries_blocked is False
        assert tmf.guard.paused is False
        assert mgc.guard.paused is False
        assert tmf.overlay.risk_off_direction == ""
        assert mgc.overlay.risk_off_direction == "bullish"
        assert mgc.overlay.risk_off_source == "W2"


class TestAggregateDailyLossLimit:
    def test_combined_loss_across_coordinators_blocks_both_below_local_limits(
        self, tmp_path: Path
    ):
        # Individual limits = 20,000 each; global account limit = 30,000
        tmf, _ = _make_coordinator(
            tmp_path, "tmf", symbol="TMF00", point_value=10, daily_loss_limit_ntd=20_000
        )
        mgc, _ = _make_coordinator(
            tmp_path,
            "mgc",
            symbol="MGC",
            point_value=320,
            daily_loss_limit_ntd=20_000,
        )

        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=500_000.0,
                account_daily_loss_limit_ntd=30_000.0,
                state_dir=str(tmp_path / "sup"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)

        # Coord A: -18k realized (< 20k local); Coord B: -15k realized (< 20k local)
        tmf._realized_net_pnl_twd = -18_000.0
        tmf.guard.update_pnl(-18_000, day_key="2026-12-01")
        mgc._realized_net_pnl_twd = -15_000.0
        mgc.guard.update_pnl(-15_000, day_key="2026-12-01")

        # Neither individual guard tripped!
        assert tmf.guard.paused is False
        assert mgc.guard.paused is False

        # Combined -33k breaches account limit (-30k) -> BOTH blocked!
        snap = sup.evaluate()
        assert snap.aggregate_daily_pnl_twd == pytest.approx(-33_000.0)
        assert snap.entries_blocked is True
        assert "account_daily_loss" in snap.entries_blocked_reason
        assert tmf.guard.paused is True
        assert mgc.guard.paused is True

        ok_a, r_a = sup.check_order_allowed("tmf_taiex", _make_intent("TMF00", 0, 1))
        ok_b, r_b = sup.check_order_allowed("mgc_gold", _make_intent("MGC", 0, 1))
        assert ok_a is False and "daily loss" in r_a
        assert ok_b is False and "daily loss" in r_b

        # Risk-reducing exit STILL allowed!
        ok_exit, _ = sup.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 1, 0, is_risk_reducing=True)
        )
        assert ok_exit is True

    def test_unrealized_loss_counts_toward_aggregate_daily_loss(self, tmp_path: Path):
        tmf, _ = _make_coordinator(tmp_path, "tmf", symbol="TMF00", point_value=10)
        mgc, _ = _make_coordinator(tmp_path, "mgc", symbol="MGC", point_value=100)

        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=500_000.0,
                account_daily_loss_limit_ntd=30_000.0,
                state_dir=str(tmp_path / "sup"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)

        # TMF realized -12k + unrealized -6k (long 2 from 41000 -> 40700) = -18k
        tmf._realized_net_pnl_twd = -12_000.0
        tmf.current_real_net_qty = 2
        tmf._avg_real_entry_price = 41_000.0
        tmf._last_price = 40_700

        # MGC unrealized -15k (short -1 from 2600 -> 2750, pv=100) = -15k
        mgc.current_real_net_qty = -1
        mgc._avg_real_entry_price = 2_600.0
        mgc._last_price = 2_750

        snap = sup.evaluate()
        assert snap.aggregate_daily_pnl_twd == pytest.approx(-33_000.0)
        assert snap.entries_blocked is True
        assert tmf.guard.paused is True
        assert mgc.guard.paused is True


class TestGlobalDrawdownThrottle:
    def test_global_dd_l1_l2_propagation_hysteresis_and_local_cap_preservation(
        self, tmp_path: Path
    ):
        tmf, _ = _make_coordinator(
            tmp_path, "tmf", symbol="TMF00", point_value=10, base_weight=4.0
        )
        mgc, _ = _make_coordinator(
            tmp_path, "mgc", symbol="MGC", point_value=320, base_weight=4.0
        )
        # Give MGC a stricter local DD throttle (0.25x) beforehand
        mgc.overlay.dd_throttle_mult = 0.25

        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=500_000.0,
                account_dd_l1_pct=0.05,
                account_dd_l2_pct=0.10,
                state_dir=str(tmp_path / "sup"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)

        # Peak = 500k, DD = 0% -> global 1.0x; TMF stays 1.0x, MGC keeps local 0.25x
        snap0 = sup.evaluate()
        assert snap0.global_dd_mult == pytest.approx(1.0)
        assert tmf.overlay.dd_throttle_mult == pytest.approx(1.0)
        assert mgc.overlay.dd_throttle_mult == pytest.approx(0.25)

        # Drop 5% to 475k -> global 0.5x; TMF throttled to 0.5x, MGC stays at min(0.25, 0.5)=0.25x
        sup.update_account_metrics(equity_twd=475_000.0)
        snap1 = sup.evaluate()
        assert snap1.current_drawdown_twd == pytest.approx(25_000.0)
        assert snap1.current_drawdown_pct == pytest.approx(0.05)
        assert snap1.global_dd_mult == pytest.approx(0.5)
        assert tmf.overlay.dd_throttle_mult == pytest.approx(0.5)
        assert mgc.overlay.dd_throttle_mult == pytest.approx(0.25)

        # The portfolio throttle is off unless this book opts in. The supervisor
        # still writes the multiplier; the flag is what lets it change size.
        tmf.risk_cfg.dd_throttle_enabled = True
        # Verify TMF rebalance actually scales down target from 4 lots -> 2 lots (4 * 0.5)!
        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ_TPE)
        tmf.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 10, 60))
        assert tmf.current_real_net_qty == 2

        # Drop 10% to 450k -> global 0.25x across BOTH coordinators!
        sup.update_account_metrics(equity_twd=450_000.0)
        snap2 = sup.evaluate()
        assert snap2.current_drawdown_pct == pytest.approx(0.10)
        assert snap2.global_dd_mult == pytest.approx(0.25)
        assert tmf.overlay.dd_throttle_mult == pytest.approx(0.25)
        assert mgc.overlay.dd_throttle_mult == pytest.approx(0.25)

        # Partial bounce to 470k (6% DD > 5% = L2*0.5): hysteresis keeps 0.25x!
        sup.update_account_metrics(equity_twd=470_000.0)
        snap_hyst = sup.evaluate()
        assert snap_hyst.global_dd_mult == pytest.approx(0.25)
        assert tmf.overlay.dd_throttle_mult == pytest.approx(0.25)

        # Heal to 475k (5% DD <= L2*0.5, >= L1): steps up to 0.5x for TMF, MGC stays 0.25x!
        sup.update_account_metrics(equity_twd=475_000.0)
        snap_rec1 = sup.evaluate()
        assert snap_rec1.global_dd_mult == pytest.approx(0.5)
        assert tmf.overlay.dd_throttle_mult == pytest.approx(0.5)
        assert mgc.overlay.dd_throttle_mult == pytest.approx(0.25)

        # Heal to 490k (2% DD <= L1*0.5 = 2.5%): recovers to 1.0x for TMF, MGC STILL keeps local 0.25x!
        sup.update_account_metrics(equity_twd=490_000.0)
        snap_rec2 = sup.evaluate()
        assert snap_rec2.global_dd_mult == pytest.approx(1.0)
        assert tmf.overlay.dd_throttle_mult == pytest.approx(1.0)
        assert mgc.overlay.dd_throttle_mult == pytest.approx(0.25)


class TestKillSwitchPersistenceAndLifecycle:
    def test_kill_switch_flattens_persists_across_restart_and_resets(
        self, tmp_path: Path
    ):
        state_dir = tmp_path / "sup_ks"
        tmf, sent_tmf = _make_coordinator(
            tmp_path, "tmf", symbol="TMF00", point_value=10, base_weight=2.0
        )
        mgc, sent_mgc = _make_coordinator(
            tmp_path,
            "mgc",
            symbol="MGC",
            point_value=320,
            strategy=_AlwaysShort1m(),
            base_weight=1.0,
            enable_streaming_risk_gate=False,  # kill switch MUST flatten even if streaming gate disabled!
        )
        hlt, sent_hlt = _make_coordinator(
            tmp_path, "hlt", symbol="MNQ", point_value=60, base_weight=1.0
        )

        cfg = AccountRiskConfig(
            account_id="acct-live",
            account_equity_twd=500_000.0,
            state_dir=str(state_dir),
        )
        sup = AccountRiskSupervisor(cfg)
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)
        sup.register("mnq_us", hlt, margin_per_lot_twd=60_000.0)

        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ_TPE)
        tmf.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 10, 60))
        mgc.on_1m_bar(Bar("MGC", t0, 2650, 2655, 2645, 2650, 10, 60))
        hlt.on_1m_bar(Bar("MNQ", t0, 21000, 21010, 20990, 21000, 10, 60))
        hlt.guard.on_position_unknown("manual check needed")

        # Advance equity high-water mark to 600k, then pull back to 560k
        sup.update_account_metrics(equity_twd=600_000.0, now=t0)
        sup.update_account_metrics(equity_twd=560_000.0, now=t0 + timedelta(minutes=1))
        assert sup.equity_peak_twd == pytest.approx(600_000.0)

        # Trigger Global Kill Switch with flatten_all=True
        snap_ks = sup.trigger_kill_switch(
            "broker_disconnect_emergency",
            flatten_all=True,
            now=t0 + timedelta(minutes=2),
        )
        assert snap_ks.kill_switch_active is True
        assert snap_ks.kill_switch_reason == "broker_disconnect_emergency"
        assert snap_ks.entries_blocked is True

        # Non-halted coordinators flattened immediately; streaming gate flag restored on mgc
        assert tmf.current_real_net_qty == 0
        assert mgc.current_real_net_qty == 0
        assert mgc.risk_cfg.enable_streaming_risk_gate is False
        assert sent_tmf[-1].buy_sell == "SELL" and sent_tmf[-1].qty == 2
        assert sent_mgc[-1].buy_sell == "BUY" and sent_mgc[-1].qty == 1
        assert tmf.overlay.risk_off_direction == "both"
        assert mgc.overlay.risk_off_direction == "both"
        assert tmf.guard.paused is True
        assert mgc.guard.paused is True
        # Halted coordinator untouched
        assert hlt.current_real_net_qty == 1
        assert len(sent_hlt) == 1

        # Simulate full process restart with fresh supervisor & fresh coordinator!
        sup_restarted = AccountRiskSupervisor(
            AccountRiskConfig(
                account_id="acct-live",
                account_equity_twd=550_000.0,  # lower than 600k peak!
                state_dir=str(state_dir),
            )
        )
        assert sup_restarted.kill_switch_active is True
        assert sup_restarted.kill_switch_reason == "broker_disconnect_emergency"
        assert sup_restarted.equity_peak_twd == pytest.approx(600_000.0)

        tmf_new, _ = _make_coordinator(
            tmp_path, "tmf_new", symbol="TMF00", point_value=10
        )
        sup_restarted.register("tmf_taiex", tmf_new, margin_per_lot_twd=18_500.0)
        # Immediately protected on registration before even calling evaluate()
        assert tmf_new.guard.paused is True
        assert tmf_new.overlay.risk_off_direction == "both"
        ok_after_restart, reason_r = sup_restarted.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 0, 1)
        )
        assert ok_after_restart is False
        assert "kill_switch" in reason_r

        # Explicit reset_kill_switch() clears kill switch & unblocks entries while preserving peak!
        snap_reset = sup_restarted.reset_kill_switch(now=t0 + timedelta(minutes=5))
        assert snap_reset.kill_switch_active is False
        assert snap_reset.kill_switch_reason == ""
        assert snap_reset.entries_blocked is False
        assert snap_reset.equity_peak_twd == pytest.approx(600_000.0)
        assert tmf_new.guard.paused is False
        assert tmf_new.overlay.risk_off_direction == ""
        ok_resumed, _ = sup_restarted.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 0, 1)
        )
        assert ok_resumed is True

        # Persisted file also reflects cleared kill switch & preserved 600k peak
        disk = json.loads(
            (state_dir / SUPERVISOR_STATE_FILENAME).read_text(encoding="utf-8")
        )
        assert disk["kill_switch_active"] is False
        assert disk["equity_peak_twd"] == pytest.approx(600_000.0)

    def test_kill_switch_flatten_false_and_stop_all(self, tmp_path: Path):
        tmf, sent_tmf = _make_coordinator(
            tmp_path, "tmf", symbol="TMF00", point_value=10, base_weight=1.0
        )
        mgc, sent_mgc = _make_coordinator(
            tmp_path, "mgc", symbol="MGC", point_value=320, base_weight=1.0
        )
        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=500_000.0,
                state_dir=str(tmp_path / "sup"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0)

        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ_TPE)
        tmf.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 10, 60))
        mgc.on_1m_bar(Bar("MGC", t0, 2650, 2655, 2645, 2650, 10, 60))
        assert tmf.current_real_net_qty == 1
        assert mgc.current_real_net_qty == 1

        # Kill switch with flatten_all=False blocks new entries without closing positions
        snap = sup.trigger_kill_switch("freeze_new_entries", flatten_all=False, now=t0)
        assert snap.kill_switch_active is True
        assert snap.entries_blocked is True
        assert tmf.current_real_net_qty == 1
        assert mgc.current_real_net_qty == 1
        assert tmf.guard.paused is True
        assert mgc.guard.paused is True
        assert len(sent_tmf) == 1
        assert len(sent_mgc) == 1

        # stop_all(keep_position=False) cleanly flattens & stops every coordinator
        final_snap = sup.stop_all(keep_position=False, now=t0 + timedelta(minutes=1))
        assert tmf.current_real_net_qty == 0
        assert mgc.current_real_net_qty == 0
        assert final_snap.used_margin_twd == pytest.approx(0.0)
        assert (tmp_path / "sup" / SUPERVISOR_STATE_FILENAME).is_file()

    def test_reset_kill_switch_keeps_other_active_blocks_and_corrupt_state_recovery(
        self, tmp_path: Path
    ):
        state_dir = tmp_path / "sup_corrupt"
        state_dir.mkdir(parents=True, exist_ok=True)
        # Corrupt state file must NOT crash startup
        (state_dir / SUPERVISOR_STATE_FILENAME).write_text(
            "{not valid json", encoding="utf-8"
        )

        tmf, _ = _make_coordinator(tmp_path, "tmf", symbol="TMF00", point_value=10)
        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=500_000.0,
                account_daily_loss_limit_ntd=30_000.0,
                state_dir=str(state_dir),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=18_500.0)
        assert sup.kill_switch_active is False

        # Breach daily loss AND trigger kill switch
        tmf._realized_net_pnl_twd = -35_000.0
        sup.trigger_kill_switch("manual_panic", flatten_all=True)
        assert tmf.overlay.risk_off_direction == "both"
        assert tmf.guard.paused is True

        # Reset kill switch -> risk_off clears, but daily loss still blocks entries!
        snap = sup.reset_kill_switch()
        assert snap.kill_switch_active is False
        assert snap.entries_blocked is True
        assert "account_daily_loss" in snap.entries_blocked_reason
        assert tmf.overlay.risk_off_direction == ""
        assert tmf.guard.paused is True

        # End-to-end wrap_executor + trigger_kill_switch re-entrant RLock safety
        sent_real: list[NetOrderIntent] = []
        tmf_live, _ = _make_coordinator(
            tmp_path,
            "tmf_live",
            symbol="TMF00",
            point_value=10,
            base_weight=2.0,
            executor=sup.wrap_executor(
                "tmf_live",
                lambda intent: (sent_real.append(intent), f"SEQ-{len(sent_real)}")[1],
            ),
        )
        tmf._realized_net_pnl_twd = 0.0
        sup.register("tmf_live", tmf_live, margin_per_lot_twd=18_500.0)
        sup.evaluate()
        t0 = datetime(2026, 12, 1, 9, 0, tzinfo=TZ_TPE)
        tmf_live.on_1m_bar(Bar("TMF00", t0, 41000, 41010, 40990, 41000, 10, 60))
        assert tmf_live.current_real_net_qty == 2
        assert len(sent_real) == 1

        # Triggering kill switch flattens tmf_live right through wrap_executor (no deadlock!)
        sup.trigger_kill_switch("rlock_reentry_check", flatten_all=True, now=t0)
        assert tmf_live.current_real_net_qty == 0
        assert len(sent_real) == 2
        assert sent_real[-1].buy_sell == "SELL"
        assert sent_real[-1].is_risk_reducing is True

    def test_zero_equity_and_disabled_registration_and_flip_margin(
        self, tmp_path: Path
    ):
        tmf, _ = _make_coordinator(tmp_path, "tmf", symbol="TMF00", point_value=10)
        mgc, _ = _make_coordinator(tmp_path, "mgc", symbol="MGC", point_value=320)
        sup = AccountRiskSupervisor(
            AccountRiskConfig(
                account_equity_twd=100_000.0,
                max_total_margin_ratio=0.50,
                state_dir=str(tmp_path / "sup_edge"),
            )
        )
        sup.register("tmf_taiex", tmf, margin_per_lot_twd=20_000.0)
        sup.register("mgc_gold", mgc, margin_per_lot_twd=50_000.0, enabled=False)

        # Disabled coordinator does not add to used_margin and rejects new entries
        mgc.current_real_net_qty = 2
        tmf.current_real_net_qty = 1
        snap = sup.evaluate()
        assert snap.used_margin_twd == pytest.approx(20_000.0)
        ok_dis, reason_dis = sup.check_order_allowed(
            "mgc_gold", _make_intent("MGC", 2, 3)
        )
        assert ok_dis is False and "disabled" in reason_dis

        # Flip +1 -> -1 keeps margin at 20k <= 50k -> ALLOWED; flip +1 -> -3 adds 2 lots (60k > 50k) -> BLOCKED
        ok_flip_same, _ = sup.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 1, -1)
        )
        ok_flip_bigger, reason_big = sup.check_order_allowed(
            "tmf_taiex", _make_intent("TMF00", 1, -3)
        )
        assert ok_flip_same is True
        assert ok_flip_bigger is False and "projected margin" in reason_big

        # Non-positive equity blocks all new entries cleanly without division by zero
        sup.update_account_metrics(equity_twd=0.0)
        snap_zero = sup.evaluate()
        assert snap_zero.entries_blocked is True
        assert "non_positive_equity" in snap_zero.entries_blocked_reason
        ok_zero, _ = sup.check_order_allowed("tmf_taiex", _make_intent("TMF00", 1, 2))
        assert ok_zero is False

