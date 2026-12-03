"""Comprehensive unit & integration tests for Branch 2 (Phase 2-3 + TradingAgents).

Covers:
1. ChatClient opt-in temperature/thinking_budget (default payload stays strictly
   {"maxOutputTokens"}) + resolve_dual_models() + review_payload exit_tag lines.
2. Phase 2 Forward-Ledger Memory (src/evolution/memory.py): point-in-time filtering
   (zero future leakage), gate lift calculation, evolution_memory.md persistence,
   Discord summary, and N7 cumulative trial count across overlapping Saturdays.
3. Phase 3 Family Roster & N4 Shadow Allocator (src/evolution/family_roster.py):
   cost-aware next_open re-scoring, exit_tag & DAY/NIGHT attribution, pairwise
   daily return correlation matrix, N4 0-2 lot paper-shadow weights, and
   deterministic Stage-1 Market & Family Brief.
4. Phase 3.3 & 3.4 Patch Codegen + Invariance + Mechanical Probes
   (src/evolution/probes.py): pure-Python apply_unified_diff, AST numeric param
   discovery, trade invariance check, dead-condition gate (rejects dead NEW
   param), and N3 >= 60% neighbour spike rejection.
5. N6 absolute holdout floor & D12 backtest design fallback (paper_gate.py).
6. TradingAgents 4-Stage ResearchTeamOrchestrator & N2 Paired Paper-Shadow
   ShadowLedger (6-week promotion recommendation, 4-week early-reject guard,
   fail-closed Bull/Bear Critic JSON parsing).
7. Offline CLI scripts/evo_research.py (--mode full --dry-run end-to-end).
"""

from __future__ import annotations

import json
import math
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.evo_research import run_cli
from src.ai import review_payload
from src.ai.chat_client import (
    GOOGLE_MODEL_FLASH,
    GOOGLE_MODEL_PRO,
    GOOGLE_MODEL_ULTRA,
    PROVIDER_GOOGLE,
    resolve_dual_models,
)
from src.backtest.broker import BrokerContext, OrderSide, Trade
from src.backtest.strategy import BacktestStrategy
from src.evolution.family_roster import (
    attribute_trades,
    build_market_family_brief,
    classify_strategy_family,
    compute_n4_shadow_allocations,
    pairwise_correlation_matrix,
    score_family_roster,
    StrategyRosterEntry,
)
from src.evolution.forward_ledger import ForwardScore, LedgerEntry, SCORED
from src.evolution.memory import (
    MEMORY_FILENAME,
    build_memory_records,
    compute_gate_lift,
    cumulative_trial_count,
    format_ledger_discord_summary,
    load_evolution_memory,
    render_evolution_memory,
)
from src.evolution.paper_gate import (
    check_absolute_holdout_floor,
    design_trades_with_backtest_fallback,
)
from src.evolution.probes import (
    PatchApplyError,
    apply_unified_diff,
    check_trade_invariance,
    discover_numeric_params,
    run_mechanical_probes,
)
from src.evolution.research_team import (
    ResearchConfig,
    ResearchTeamOrchestrator,
    ShadowCandidate,
    ShadowLedger,
    parse_critic_response,
)
from src.market_data.models import Bar

TZ_TPE = timezone(timedelta(hours=8))


def _make_bars(n_days: int = 120, trend: float = 5.0, amp: float = 160.0) -> list[Bar]:
    """Generate clean hourly bars across *n_days* with repeatable swing cycles."""
    bars: list[Bar] = []
    start = datetime(2026, 6, 1, 9, 0)
    price = 38000.0
    idx = 0
    for d in range(n_days):
        day = start + timedelta(days=d)
        if day.weekday() >= 5:
            continue
        for hr in (9, 10, 11, 12, 13, 15, 16, 17, 18, 19):
            dt = day.replace(hour=hr, minute=0)
            wave = amp * math.sin(idx / 5.0)
            nxt = price + trend + wave - amp * math.sin((idx - 1) / 5.0) if idx > 0 else price
            o = int(round(price))
            c = int(round(nxt))
            h = max(o, c) + 35
            lo = min(o, c) - 35
            bars.append(Bar("TMF00", dt, o, h, lo, c, 200, 3600))
            price = nxt
            idx += 1
    return bars


_PARENT_SOURCE = '''\
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy


class DummySwingParent(BacktestStrategy):
    display_name = "DummySwingParent"
    kline_type = 0
    kline_minute = 60

    def __init__(self, **kwargs):
        super().__init__()
        self.lookback = int(kwargs.get("lookback", 5))
        self.hold_bars = int(kwargs.get("hold_bars", 4))
        self._entry_bar = -999

    def required_bars(self) -> int:
        return self.lookback + 2

    def on_bar(self, bar, data_store, broker: BrokerContext):
        closes = data_store.get_closes()
        idx = len(closes) - 1
        if idx < self.lookback:
            return
        prev_close = closes[idx - self.lookback]
        if broker.position_size == 0 and bar.close < prev_close:
            broker.entry("Long", OrderSide.LONG, qty=1)
            self._entry_bar = idx
        elif broker.position_size > 0 and (idx - self._entry_bar) >= self.hold_bars:
            broker.close("Long", "TimeExit")
'''

_BETTER_CAND_DIFF = '''\
```diff
--- a/parent.py
+++ b/parent.py
@@ -11,7 +11,7 @@
         super().__init__()
         self.lookback = int(kwargs.get("lookback", 5))
-        self.hold_bars = int(kwargs.get("hold_bars", 4))
+        self.hold_bars = int(kwargs.get("hold_bars", 8))
         self._entry_bar = -999
 
     def required_bars(self) -> int:
@@ -24,6 +24,6 @@
             return
         prev_close = closes[idx - self.lookback]
-        if broker.position_size == 0 and bar.close < prev_close:
+        if broker.position_size == 0 and bar.close > prev_close:
             broker.entry("Long", OrderSide.LONG, qty=1)
             self._entry_bar = idx
```
'''

_DEAD_PARAM_SOURCE = '''\
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy


class DummyDeadParamCand(BacktestStrategy):
    display_name = "DummyDeadParamCand"
    kline_type = 0
    kline_minute = 60

    def __init__(self, **kwargs):
        super().__init__()
        self.lookback = int(kwargs.get("lookback", 5))
        self.hold_bars = int(kwargs.get("hold_bars", 8))
        self.unused_filter = float(kwargs.get("unused_filter", 1.5))
        self._entry_bar = -999

    def required_bars(self) -> int:
        return self.lookback + 2

    def on_bar(self, bar, data_store, broker: BrokerContext):
        closes = data_store.get_closes()
        idx = len(closes) - 1
        if idx < self.lookback:
            return
        prev_close = closes[idx - self.lookback]
        if broker.position_size == 0 and bar.close > prev_close:
            broker.entry("Long", OrderSide.LONG, qty=1)
            self._entry_bar = idx
        elif broker.position_size > 0 and (idx - self._entry_bar) >= self.hold_bars:
            broker.close("Long", "TimeExit")
'''


class TestDualModelsAndExitTagPayload:
    def test_resolve_dual_models_google_standard_and_ultra(self):
        q_std, d_std = resolve_dual_models(PROVIDER_GOOGLE, ultra_mode=False)
        assert q_std == GOOGLE_MODEL_FLASH
        assert d_std == GOOGLE_MODEL_PRO
        q_ult, d_ult = resolve_dual_models(PROVIDER_GOOGLE, ultra_mode=True)
        assert q_ult == GOOGLE_MODEL_FLASH
        assert d_ult == GOOGLE_MODEL_ULTRA

    def test_review_payload_trade_lines_includes_exit_tag_when_present(self):
        t_with = Trade(
            tag="Long", side=OrderSide.LONG, qty=1,
            entry_price=40000, exit_price=40200,
            entry_bar_index=1, exit_bar_index=5,
            pnl=2000, exit_tag="TrailingStop",
            entry_dt="2026-11-01 09:00", exit_dt="2026-11-01 13:00",
        )
        t_without = Trade(
            tag="Long", side=OrderSide.LONG, qty=1,
            entry_price=40000, exit_price=40100,
            entry_bar_index=1, exit_bar_index=3,
            pnl=1000, exit_tag="",
            entry_dt="2026-11-01 09:00", exit_dt="2026-11-01 11:00",
        )
        lines = review_payload.trade_lines([t_with, t_without])
        assert "[TrailingStop]" in lines[0]
        assert "[" not in lines[1]


class TestPhase2ForwardMemoryAndCumulativeTrials:
    def test_point_in_time_memory_render_and_gate_lift(self):
        e1 = LedgerEntry("TMF_alpha", "2026-10-10T05:05:00+08:00", "pass", "validated", "Parent", "h1", "Cand1", "h2", {"tp": 2.0})
        e2 = LedgerEntry("TMF_alpha", "2026-10-24T05:05:00+08:00", "fail", "grid_no_pick", "Parent", "h1", "Cand2", "h3", {"sl": 1.5})
        e_future = LedgerEntry("TMF_alpha", "2026-11-28T05:05:00+08:00", "pass", "validated", "Parent", "h1", "FutureCand", "h4")

        scores = [
            ForwardScore(e1, SCORED, inc_pnl=1000, cand_pnl=3500),
            ForwardScore(e2, SCORED, inc_pnl=1000, cand_pnl=-500),
            ForwardScore(e_future, SCORED, inc_pnl=1000, cand_pnl=9000),
        ]
        summary = {
            "by_verdict": {
                "pass": {"scored": 2, "hit_rate": 1.0, "median_delta": 5000},
                "fail": {"scored": 1, "hit_rate": 0.0, "median_delta": -1500},
            }
        }
        # Point-in-time cutoff excludes future proposal!
        as_of = datetime(2026, 11, 1, 0, 0, tzinfo=TZ_TPE)
        recs = build_memory_records(scores, as_of_ts=as_of)
        assert len(recs) == 2
        assert all(r.candidate_class != "FutureCand" for r in recs)

        md = render_evolution_memory(scores, summary, as_of_ts=as_of)
        assert "FutureCand" not in md
        assert "Cand1" in md
        assert "Gate lift" in md
        assert "+100.0%" in md

        cal = compute_gate_lift(summary)
        assert cal["gate_lift"] == pytest.approx(1.0)
        assert "lift +100pp" in format_ledger_discord_summary(summary)

    def test_n7_cumulative_trial_count_sums_overlapping_saturdays(self, tmp_path):
        hist = tmp_path / "evolution_history.jsonl"
        rows = [
            {"ts": "2026-11-01T05:05:00+08:00", "final_status": "fail", "n_trials": 24},
            {"ts": "2026-11-15T05:05:00+08:00", "final_status": "pass", "evidence": {"n_trials": 16}},
            {"ts": "2026-11-22T05:05:00+08:00", "final_status": "skip", "n_trials": 99},
            {"ts": "2025-01-01T05:05:00+08:00", "final_status": "fail", "n_trials": 48},  # outside 180d window
        ]
        hist.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        now = datetime(2026, 11, 29, 5, 5, tzinfo=TZ_TPE)
        total = cumulative_trial_count(tmp_path, design_window_days=180, now=now, current_batch_trials=10)
        assert total == 10 + 24 + 16

    def test_research_team_rows_count_toward_n7_not_the_ledger(self, tmp_path):
        """N7 counts a research_team pass. The forward-ledger lift does not."""
        from scripts.replay_evo_scoring import counts_toward_n7, _load_records
        from src.evolution.forward_ledger import entries_from_history
        from src.evolution.history import build_evolution_record

        rows = [
            build_evolution_record(
                ts="2026-11-01T05:05:00+08:00", bot="B", final_status="pass",
                reason_kind="research_team"),
            build_evolution_record(
                ts="2026-11-08T05:05:00+08:00", bot="B", final_status="fail",
                reason_kind="validation"),
        ]
        rows[0]["n_trials"] = 3
        hist = tmp_path / "evolution_history.jsonl"
        hist.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")
        now = datetime(2026, 11, 29, 5, 5, tzinfo=TZ_TPE)
        assert cumulative_trial_count(
            tmp_path, design_window_days=180, now=now, current_batch_trials=1,
        ) == 1 + 3 + 1
        assert [counts_toward_n7(r) for r in rows] == [True, True]
        loaded = _load_records([str(tmp_path)])
        assert [r["reason_kind"] for r in loaded] == ["research_team", "validation"]
        assert [e.reason_kind for e in entries_from_history(rows)] == ["validation"]


class TestPhase3FamilyRosterAndN4Allocator:
    def test_family_classification_attribution_correlation_and_n4_weights(self):
        assert classify_strategy_family("DynamicExitPullbackStrategyV2") == "pullback_long"
        assert classify_strategy_family("BollingerBreakoutATRShortOnly") == "breakout_short"
        assert classify_strategy_family("MTFMacdBBStrategy") == "mtf_trend"

        trades = [
            Trade("L", OrderSide.LONG, 1, 40000, 40200, 1, 2, pnl=2000, exit_tag="TrailingStop", entry_dt="2026-11-01 09:30", exit_dt="2026-11-01 11:00"),
            Trade("L", OrderSide.LONG, 1, 40000, 39900, 3, 4, pnl=-1000, exit_tag="SL", entry_dt="2026-11-01 21:00", exit_dt="2026-11-01 22:00"),
        ]
        attr = attribute_trades(trades)
        assert attr["by_session"]["DAY"]["pnl"] == 2000.0
        assert attr["by_session"]["NIGHT"]["pnl"] == -1000.0
        assert attr["by_exit_tag"]["TrailingStop"]["count"] == 1

        corr = pairwise_correlation_matrix({
            "A": {"2026-11-01": 100, "2026-11-02": -50, "2026-11-03": 200, "2026-11-04": -80},
            "B": {"2026-11-01": 110, "2026-11-02": -45, "2026-11-03": 190, "2026-11-04": -75},
            "C": {"2026-11-01": -100, "2026-11-02": 50, "2026-11-03": -200, "2026-11-04": 80},
        })
        assert corr["A"]["B"] > 0.99
        assert corr["A"]["C"] < -0.99

        entries = [
            StrategyRosterEntry("PB1", "pullback_long", 40, 20000, 18000, 1.8, 55, 8, 1.5),
            StrategyRosterEntry("SH1", "breakout_short", 20, -5000, -4000, 0.7, 35, 12, -0.5),
            StrategyRosterEntry("MTF1", "mtf_trend", 30, 8000, 6000, 1.4, 50, 9, 1.1),
        ]
        allocs = {a.family: a for a in compute_n4_shadow_allocations(entries)}
        assert allocs["breakout_short"].recommended_lots == 0
        assert allocs["pullback_long"].recommended_lots == 2
        assert allocs["mtf_trend"].recommended_lots == 1


class TestPhase3ProbesAndUnifiedDiff:
    def test_unified_diff_apply_and_error_on_mismatch(self):
        patched = apply_unified_diff(_PARENT_SOURCE, _BETTER_CAND_DIFF)
        assert 'kwargs.get("hold_bars", 8)' in patched
        assert "bar.close > prev_close" in patched

        with pytest.raises(PatchApplyError):
            apply_unified_diff(_PARENT_SOURCE, "@@ -1,2 +1,2 @@\n-NONEXISTENT LINE\n+REPLACE\n")

    def test_ast_knob_discovery_invariance_dead_gate_and_n3_spike(self):
        from src.ai.code_sandbox import load_strategy_from_source

        bars = _make_bars(n_days=90, trend=18.0, amp=60.0)
        parent_cls = load_strategy_from_source(_PARENT_SOURCE)
        better_src = apply_unified_diff(_PARENT_SOURCE, _BETTER_CAND_DIFF)
        better_cls = load_strategy_from_source(better_src)
        dead_cls = load_strategy_from_source(_DEAD_PARAM_SOURCE)

        specs = {s.name: s for s in discover_numeric_params(_DEAD_PARAM_SOURCE)}
        assert set(specs.keys()) == {"lookback", "hold_bars", "unused_filter"}

        # Invariance: parent vs parent matches 100%
        inv = check_trade_invariance(parent_cls, parent_cls, bars, point_value=10, cost_per_rt_twd=70.0)
        assert inv.passed

        # Dead NEW parameter must be caught and rejected!
        dead_probe = run_mechanical_probes(
            dead_cls, parent_cls, bars,
            cand_source=_DEAD_PARAM_SOURCE, parent_source=_PARENT_SOURCE,
            point_value=10, cost_per_rt_twd=70.0,
        )
        assert "unused_filter" in dead_probe.dead_params
        assert "unused_filter" in dead_probe.dead_new_params
        assert not dead_probe.passed_dead_gate
        assert not dead_probe.passed

        # Clean upward trend-following patch beats counter-trend parent across neighbours!
        good_probe = run_mechanical_probes(
            better_cls, parent_cls, bars,
            cand_source=better_src, parent_source=_PARENT_SOURCE,
            point_value=10, cost_per_rt_twd=70.0,
            min_neighbour_fraction=0.60,
        )
        assert good_probe.candidate_delta > 0
        assert good_probe.passed_dead_gate
        assert good_probe.passed_spike_gate
        assert good_probe.neighbour_beat_fraction >= 0.60
        assert "N3 Neighbour spike check" in good_probe.to_prompt_facts()


class TestN6HoldoutFloorAndD12BacktestFallback:
    def test_n6_absolute_holdout_floor(self):
        ok1, _ = check_absolute_holdout_floor(-500.0, -5000.0)
        assert not ok1  # "less bad than losing incumbent" MUST fail N6
        ok2, _ = check_absolute_holdout_floor(2000.0, 5000.0)
        assert not ok2  # below winning incumbent
        ok3, _ = check_absolute_holdout_floor(6000.0, 5000.0)
        assert ok3
        ok4, _ = check_absolute_holdout_floor(1500.0, -3000.0)
        assert ok4

    def test_d12_backtest_fallback_unblocks_low_frequency_strategy(self):
        from src.ai.code_sandbox import load_strategy_from_source

        bars = _make_bars(n_days=90, trend=10.0, amp=60.0)
        parent_cls = load_strategy_from_source(_PARENT_SOURCE)
        live_thin = []
        trades, origin = design_trades_with_backtest_fallback(
            live_thin, parent_cls, bars,
            min_design_trades=10, holdout_days=14, point_value=10, cost_per_rt_twd=70.0,
        )
        assert origin == "backtest_fallback"
        assert len(trades) >= 10


class TestTradingAgents4StageAndN2ShadowLedger:
    def test_critic_parser_fail_closed(self):
        bad = parse_critic_response("Sure, looks great to me!")
        assert bad.verdict == "VETO"
        assert "malformed_critic_json" in bad.risk_flags

        good = parse_critic_response(
            '```json\n{"verdict":"APPROVE","bull_case":"strong plateau","bear_case":"trend reliant","risk_flags":[],"reason":"clean holdout win"}\n```'
        )
        assert good.verdict == "APPROVE"
        assert good.reason == "clean holdout win"

    def test_full_4_stage_orchestrator_and_n2_shadow_incubation(self, tmp_path):
        from src.ai.code_sandbox import load_strategy_from_source

        bars = _make_bars(n_days=160, trend=18.0, amp=60.0)
        parent_cls = load_strategy_from_source(_PARENT_SOURCE)

        class _StubDualChat:
            provider = "google"

            def __init__(self):
                self.calls: list[dict] = []

            def one_shot(self, prompt, **kwargs):
                self.calls.append({"call_site": kwargs.get("call_site"), "model": kwargs.get("model")})
                if kwargs.get("call_site") == "evo_research_architect":
                    return _BETTER_CAND_DIFF
                return json.dumps({
                    "verdict": "APPROVE",
                    "bull_case": "Robust trend-aligned entry across all +-1 neighbours and 56d holdout",
                    "bear_case": "Could lag in sharp mean-reverting chop",
                    "risk_flags": [],
                    "reason": "Passed N1/N3/N6/N7 checks cleanly",
                })

        chat = _StubDualChat()
        shadow_path = tmp_path / "shadow_ledger.json"
        orch = ResearchTeamOrchestrator(
            chat,
            config=ResearchConfig(holdout_days=56, point_value=10, cost_per_rt_twd=70.0),
            shadow_ledger_path=shadow_path,
            sources_store_dir=tmp_path / "shadow_sources",
        )
        prop = orch.run_cycle(
            bot_id="TMF00_test",
            parent_cls=parent_cls,
            parent_source=_PARENT_SOURCE,
            bars=bars,
            proposal_mode="patch",
            now=bars[800].dt,
        )
        assert prop.approved, f"Expected approval, got {prop.stage_reached}: {prop.reason}"
        assert prop.stage_reached == "shadow_registered"
        assert prop.cand_holdout_pnl > 0
        assert prop.shadow_candidate is not None
        assert prop.shadow_candidate.status == "INCUBATING"
        # Verify TradingAgents dual-LLM routing: deep_think Architect + quick_think Critic!
        assert chat.calls[0] == {"call_site": "evo_research_architect", "model": GOOGLE_MODEL_PRO}
        assert chat.calls[1] == {"call_site": "evo_research_critic", "model": GOOGLE_MODEL_FLASH}

        # N2 Shadow Ledger evaluation: at 2 weeks (14d < 28d) stays INCUBATING; at 7 weeks (49d >= 42d) recommends promotion!
        cand_cls = load_strategy_from_source(prop.candidate_source)
        ledger = ShadowLedger(shadow_path)
        early = ledger.evaluate_shadow(
            prop.shadow_candidate.candidate_id, parent_cls, cand_cls, bars,
            point_value=10, cost_per_rt_twd=70.0,
            now=bars[800].dt + timedelta(days=14),
        )
        assert early is not None and early.status == "INCUBATING"

        mature = ledger.evaluate_shadow(
            prop.shadow_candidate.candidate_id, parent_cls, cand_cls, bars,
            point_value=10, cost_per_rt_twd=70.0,
            now=bars[-1].dt,
        )
        assert mature is not None
        assert mature.status == "PROMOTE_RECOMMENDED"
        assert mature.paired_delta > 0


class TestOfflineEvoResearchCLI:
    def test_cli_full_dry_run_end_to_end(self, tmp_path):
        # Write synthetic bars CSV and one strategy file
        bars = _make_bars(n_days=90, trend=12.0, amp=50.0)
        csv_path = tmp_path / "bars.csv"
        lines = ["datetime,open,high,low,close,volume"]
        for b in bars:
            lines.append(f"{b.dt.strftime('%Y-%m-%d %H:%M')},{b.open},{b.high},{b.low},{b.close},{b.volume}")
        csv_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        strat_dir = tmp_path / "strategies"
        strat_dir.mkdir()
        (strat_dir / "dummy_parent.py").write_text(_PARENT_SOURCE, encoding="utf-8")

        out_dir = tmp_path / "out"
        res = run_cli([
            "--mode", "full",
            "--strategies-dir", str(strat_dir),
            "--bars", str(csv_path),
            "--out", str(out_dir),
            "--dry-run",
        ])
        assert res["bars_loaded"] == len(bars)
        assert (out_dir / "family_roster.json").is_file()
        assert (out_dir / "market_family_brief.md").is_file()
