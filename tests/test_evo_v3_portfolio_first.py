"""Regression and unit tests for EVO v3 Portfolio-First fixes and architecture.

Covers:
1. Phase 1 bleeding-stop fixes:
   - assess_retirement() condition (b) winner protection (not_improvable_pf_below)
   - Hard Python Healthy Winner Guard (0-LLM skip on auto_run, manual override exempt)
   - Monte Carlo 30-trade cliff elimination (compute_fitness gate_min_trades=False)
   - O(N^2) indicator tail-cap exactness (atr, ema, rsi) and DataStore parallel deques
2. Layer 1 & Layer 2 deterministic upgrades:
   - Expanded pre-registered knob grids (BollingerBreakoutATR, BbandSmaShort, Donchian)
   - render_knob_default() two-decimal float formatting (e.g. 0.25)
   - Deterministic walk-forward Session Gene (DAY / NIGHT / BOTH) + N6 holdout floor
3. Phase 3/4 wiring bug fixes:
   - classify_strategy_family() (BbandSmaShortV3, BollingerBreakoutATR, explicit override)
   - live regime multipliers: mean_reversion_short == breakout_short, breakout_both == breakout_long
   - score_family_roster() win_rate_pct 0..100 scale, trades reuse, and Family Gaps brief
   - ResearchTeamOrchestrator Stage 3d min_holdout_trades & N7 cumulative DSR enforcement
   - scripts/evo_research.py auto bar interval detection (single CSV & dir) + session gene output
   - portfolio_job.py Layer 1 zero-LLM roster/session-gene artifacts & full roster wiring
"""

from __future__ import annotations

import json
import math
import random
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import run_backtest as rb
from src.backtest.broker import OrderSide, Trade
from src.backtest.metrics import calculate_metrics
from src.evolution.evaluator import monte_carlo_robustness
from src.evolution.family_roster import (
    build_market_family_brief,
    classify_strategy_family,
    score_family_roster,
)
from src.evolution.fitness import compute_fitness
from src.evolution.history import evolution_history_path, load_evolution_history
from src.evolution.knobs import (
    BBAND_SMA_SHORT_GRID,
    BOLLINGER_BREAKOUT_ATR_GRID,
    DONCHIAN_BREAKOUT_GRID,
    class_knob_eligibility,
    knob_grid_for,
    render_knob_default,
)
from src.evolution.notify import load_watermark
from src.evolution.paper_gate import (
    HealthyWinnerConfig,
    RetireConfig,
    WeekRecord,
    assess_retirement,
    check_healthy_winner,
    evolution_gate_config_from_mapping,
    healthy_winner_config_from_mapping,
)
from src.evolution.research_team import (
    ResearchConfig,
    ResearchTeamOrchestrator,
)
from src.evolution.session_gene import (
    evaluate_fleet_session_genes,
    evaluate_session_gene,
    format_session_gene_summary,
)
from src.market_data.bar_builder import Bar
from src.market_data.data_store import DataStore
from src.portfolio.config_loader import load_portfolio_config
from src.portfolio.models import (
    DEFAULT_REGIME_MULTIPLIERS,
    HARD_ZERO_REGIME_MULTIPLIERS,
    PortfolioOverlayState,
    PortfolioRiskConfig,
    SleeveSpec,
)
from src.portfolio.overlay import _regime_multiplier, compute_net_target
from src.strategy.indicators.atr import atr
from src.strategy.indicators.ma import ema
from src.strategy.indicators.rsi import rsi


def _mk_trade(
    entry_dt: str,
    exit_dt: str | None = None,
    pnl: int = 500,
    side: OrderSide = OrderSide.LONG,
    exit_tag: str = "tp",
) -> Trade:
    return Trade(
        tag="t",
        side=side,
        qty=1,
        entry_price=20000,
        exit_price=20000 + (pnl // 10),
        entry_bar_index=0,
        exit_bar_index=1,
        pnl=pnl,
        entry_dt=entry_dt,
        exit_dt=exit_dt or entry_dt,
        exit_tag=exit_tag,
        source="paper",
    )


_TPE = timezone(timedelta(hours=8))


def _mk_result(name: str, trades: list[Trade], capital_base: int = 100_000):
    eq: list[int] = []
    cum = 0
    for t in trades:
        cum += int(t.pnl)
        eq.append(cum)
    return types.SimpleNamespace(
        strategy_name=name,
        trades=trades,
        equity_curve=eq,
        metrics=calculate_metrics(trades, eq, initial_balance=capital_base),
    )


def _mk_bars(n: int, *, start: datetime | None = None, interval_s: int = 60) -> list[Bar]:
    t0 = start or datetime(2026, 6, 1, 8, 45)
    bars: list[Bar] = []
    price = 22000
    for i in range(n):
        dt = t0 + timedelta(seconds=i * interval_s)
        delta = int(round(30 * math.sin(i * 0.17) + 12 * math.cos(i * 0.05)))
        o = price
        c = max(1000, o + delta)
        h = max(o, c) + 25
        lo = min(o, c) - 25
        bars.append(Bar(symbol="TMF", dt=dt, open=o, high=h, low=lo, close=c, volume=100, interval=interval_s))
        price = c
    return bars


# ── 1. Retirement condition (b) winner protection ────────────────────


class TestRetireConditionBWinnerProtection:
    def _four_failed_weeks(self, now: datetime) -> list[WeekRecord]:
        return [
            WeekRecord(
                at=(now - timedelta(days=7 * (4 - i))).strftime("%Y-%m-%dT06:10:00"),
                evaluated=True,
                passed=False,
            )
            for i in range(4)
        ]

    def test_profitable_bot_never_recommended_for_retire_after_four_failed_saturdays(self):
        now = datetime(2026, 12, 18, 6, 10)
        # 40 trades: 20 wins (+2000), 20 losses (-1000) -> PF = 2.00
        trades = [
            _mk_trade(
                (now - timedelta(days=1 + i)).strftime("%Y-%m-%d 10:00"),
                pnl=2000 if i % 2 == 0 else -1000,
            )
            for i in range(40)
        ]
        rec = assess_retirement(
            trades,
            weeks=self._four_failed_weeks(now),
            now=now,
        )
        assert rec.recommend is False
        assert rec.evidence["condition_b"] is False
        assert rec.evidence["underperforming"] is False
        assert rec.evidence["eval_pf"] == pytest.approx(2.0)

    def test_losing_bot_still_recommended_for_retire_after_four_failed_saturdays(self):
        now = datetime(2026, 12, 18, 6, 10)
        # 40 trades: 20 wins (+800), 20 losses (-1000) -> PF = 0.80 < 1.05
        trades = [
            _mk_trade(
                (now - timedelta(days=1 + i)).strftime("%Y-%m-%d 10:00"),
                pnl=800 if i % 2 == 0 else -1000,
            )
            for i in range(40)
        ]
        rec = assess_retirement(
            trades,
            weeks=self._four_failed_weeks(now),
            now=now,
        )
        assert rec.recommend is True
        assert rec.evidence["condition_b"] is True
        assert rec.evidence["underperforming"] is True
        assert rec.evidence["eval_pf"] == pytest.approx(0.8)

    def test_all_winner_inf_pf_never_underperforming(self):
        now = datetime(2026, 12, 18, 6, 10)
        trades = [
            _mk_trade((now - timedelta(days=1 + i)).strftime("%Y-%m-%d 10:00"), pnl=500)
            for i in range(35)
        ]
        rec = assess_retirement(
            trades,
            weeks=self._four_failed_weeks(now),
            now=now,
        )
        assert rec.recommend is False
        assert rec.evidence["underperforming"] is False
        assert math.isinf(rec.evidence["eval_pf"])

    def test_retire_not_improvable_pf_below_parsed_from_mapping(self):
        cfg = evolution_gate_config_from_mapping({
            "retire": {"not_improvable_pf_below": 1.15},
        })
        assert cfg.retire.not_improvable_pf_below == pytest.approx(1.15)
        default_cfg = RetireConfig()
        assert default_cfg.not_improvable_pf_below == pytest.approx(1.05)


# ── 2. Healthy Winner Guard ──────────────────────────────────────────


class TestHealthyWinnerGuard:
    def test_strong_winner_triggers_guard(self):
        now = datetime(2026, 12, 18, 6, 0)
        # 40 trades, 60% WR, PF=3.0, small DD, positive last 60d
        trades = [
            _mk_trade(
                (now - timedelta(days=1 + i * 2)).strftime("%Y-%m-%d 10:00"),
                pnl=1500 if (i % 5) < 3 else -750,
            )
            for i in range(40)
        ]
        res = check_healthy_winner(trades, as_of=now, capital_base=100_000)
        assert res.healthy is True
        assert "keep running without LLM mutation" in res.reason
        assert res.metrics["trades"] == 40
        assert res.metrics["trailing_pnl"] > 0

    def test_negative_trailing_60d_allows_evolution(self):
        now = datetime(2026, 12, 18, 6, 0)
        trades: list[Trade] = []
        # Strong older history (90-180 days ago)
        for i in range(35):
            trades.append(
                _mk_trade(
                    (now - timedelta(days=75 + i * 2)).strftime("%Y-%m-%d 10:00"),
                    pnl=3000 if (i % 5) < 4 else -500,
                )
            )
        # Recent 60 days bleeding
        for i in range(6):
            trades.append(
                _mk_trade(
                    (now - timedelta(days=5 + i * 5)).strftime("%Y-%m-%d 10:00"),
                    pnl=-1000,
                )
            )
        res = check_healthy_winner(trades, as_of=now, capital_base=100_000)
        assert res.healthy is False
        assert "trail60d" in res.reason

    def test_small_sample_low_pf_or_disabled_allows_evolution(self):
        now = datetime(2026, 12, 18, 6, 0)
        small = [_mk_trade((now - timedelta(days=1 + i)).strftime("%Y-%m-%d 10:00"), pnl=1000) for i in range(20)]
        assert check_healthy_winner(small, as_of=now).healthy is False

        weak = [
            _mk_trade(
                (now - timedelta(days=1 + i)).strftime("%Y-%m-%d 10:00"),
                pnl=1100 if i % 2 == 0 else -1000,
            )
            for i in range(40)
        ]
        assert check_healthy_winner(weak, as_of=now).healthy is False

        strong = [_mk_trade((now - timedelta(days=1 + i)).strftime("%Y-%m-%d 10:00"), pnl=1000) for i in range(40)]
        off = HealthyWinnerConfig(enabled=False)
        assert check_healthy_winner(strong, as_of=now, config=off).healthy is False
        parsed_off = healthy_winner_config_from_mapping({"healthy_winner_guard": {"enabled": False}})
        assert parsed_off.enabled is False

    def test_pipeline_auto_run_skips_healthy_winner_with_zero_ai_calls(self, tmp_path, monkeypatch):
        from tests.test_evolution_min_design_trades import (
            _DiscordLog,
            _InlineThread,
            _NO_CHANGE,
            _app,
            _design_book,
            _freeze_now,
        )

        rb._evolution_guard_clear()
        _freeze_now(monkeypatch, datetime(2026, 6, 6, 6, 10, tzinfo=_TPE))
        monkeypatch.setattr("threading.Thread", _InlineThread)
        chat = MagicMock()
        chat.max_tokens = 1024
        chat.conversation = []
        chat.send_message.return_value = _NO_CHANGE
        app = _app(
            tmp_path,
            _design_book(36),
            chat,
            settings_extra={"evolution_healthy_winner_guard": {"enabled": True}},
        )
        discord = _DiscordLog()
        monkeypatch.setattr(rb, "_discord", discord)
        monkeypatch.setattr(rb, "_log", lambda *_a, **_kw: None)

        rb.BacktestApp._bot_evolution(app, auto_run=True)

        assert chat.send_message.call_count == 0
        assert load_watermark(str(tmp_path)) is None
        rows = load_evolution_history(evolution_history_path(tmp_path))
        assert len(rows) == 1
        assert rows[0]["final_status"] == "skip"
        assert rows[0]["reason_kind"] == "healthy_winner"
        assert any("healthy winner guard" in m for m in discord.msgs)

    def test_pipeline_manual_evolve_bypasses_healthy_winner_guard(self, tmp_path, monkeypatch):
        from tests.test_evolution_min_design_trades import (
            _DiscordLog,
            _InlineThread,
            _NO_CHANGE,
            _app,
            _design_book,
            _freeze_now,
        )

        rb._evolution_guard_clear()
        _freeze_now(monkeypatch, datetime(2026, 6, 6, 6, 10, tzinfo=_TPE))
        monkeypatch.setattr("threading.Thread", _InlineThread)
        chat = MagicMock()
        chat.max_tokens = 1024
        chat.conversation = []
        chat.send_message.return_value = _NO_CHANGE
        app = _app(
            tmp_path,
            _design_book(36),
            chat,
            settings_extra={"evolution_healthy_winner_guard": {"enabled": True}},
        )
        monkeypatch.setattr(rb, "_discord", _DiscordLog())
        monkeypatch.setattr(rb, "_log", lambda *_a, **_kw: None)

        # auto_run=False -> manual Evolve button must NOT be blocked by Healthy Winner Guard
        rb.BacktestApp._bot_evolution(app, auto_run=False)

        assert chat.send_message.call_count == 1


# ── 3. Monte Carlo 30-trade cliff fix ────────────────────────────────


class TestMonteCarlo30TradeCliffFix:
    def test_compute_fitness_gate_min_trades_flag(self):
        trades_28 = [
            _mk_trade(f"2026-07-{(i % 28) + 1:02d} 10:00", pnl=1500 if i % 3 != 0 else -700)
            for i in range(28)
        ]
        res = _mk_result("LowFreq60m", trades_28)
        # Legacy default still gates < 30 trades to 0.0
        assert compute_fitness(res).composite == 0.0
        # Un-gated mode is smooth and positive for 28 winning trades
        ungated = compute_fitness(res, gate_min_trades=False)
        assert ungated.composite > 0.25
        # Zero trades still scores 0.0 even when un-gated
        empty_res = _mk_result("Empty", [])
        assert compute_fitness(empty_res, gate_min_trades=False).composite == 0.0

    def test_monte_carlo_no_false_cliff_around_30_trades(self, monkeypatch):
        class _Dummy60m:
            def __init__(self, period=20):
                self.period = period

        # Perturbations vary trade count across the 30-trade boundary (28, 30, 32)
        counts = [28, 30, 32]

        def _fake_run(cls, bars, **kwargs):
            n = counts.pop(0)
            trs = [
                _mk_trade(f"2026-08-{(i % 28) + 1:02d} 10:00", pnl=1500 if i % 3 != 0 else -700)
                for i in range(n)
            ]
            return _mk_result("Dummy60m", trs)

        monkeypatch.setattr("src.evolution.evaluator._run_backtest", _fake_run)
        mean_fit, cv = monte_carlo_robustness(_Dummy60m, _mk_bars(10), trials=3, seed=7)
        assert mean_fit > 0.25
        # Pre-fix: 28 trades -> 0.0 while 30/32 -> ~0.60, giving CV ~0.71 (false FRAGILE).
        assert cv < 0.15


# ── 4. Indicator exactness & DataStore parallel deques ───────────────


class TestIndicatorExactnessAndDataStoreCaches:
    def _ref_ema(self, values: list[float], period: int) -> float:
        mult = 2.0 / (period + 1)
        val = sum(values[:period]) / period
        for v in values[period:]:
            val = (v - val) * mult + val
        return val

    def _ref_atr(self, highs: list[float], lows: list[float], closes: list[float], period: int) -> float:
        trs = []
        for i in range(1, len(closes)):
            trs.append(max(highs[i] - lows[i], abs(highs[i] - closes[i - 1]), abs(lows[i] - closes[i - 1])))
        val = sum(trs[:period]) / period
        for tr in trs[period:]:
            val = (val * (period - 1) + tr) / period
        return val

    def _ref_rsi(self, closes: list[float], period: int) -> float:
        changes = [closes[i] - closes[i - 1] for i in range(1, len(closes))]
        gains = [max(c, 0.0) for c in changes]
        losses = [max(-c, 0.0) for c in changes]
        avg_g = sum(gains[:period]) / period
        avg_l = sum(losses[:period]) / period
        for i in range(period, len(changes)):
            avg_g = (avg_g * (period - 1) + gains[i]) / period
            avg_l = (avg_l * (period - 1) + losses[i]) / period
        if avg_l == 0:
            return 100.0
        rs = avg_g / avg_l
        return 100.0 - (100.0 / (1.0 + rs))

    def test_atr_ema_rsi_tail_cap_matches_full_scan_within_float_eps(self):
        rng = random.Random(2026)
        closes = [22000.0]
        highs = [22020.0]
        lows = [21980.0]
        for _ in range(5000):
            c = max(1000.0, closes[-1] + rng.uniform(-80.0, 80.0))
            h = c + rng.uniform(5.0, 50.0)
            lo = c - rng.uniform(5.0, 50.0)
            closes.append(c)
            highs.append(h)
            lows.append(lo)

        for p in (7, 14, 20, 50):
            assert ema(closes, p) == pytest.approx(self._ref_ema(closes, p), abs=1e-11)
            assert atr(highs, lows, closes, p) == pytest.approx(self._ref_atr(highs, lows, closes, p), abs=1e-11)
            assert rsi(closes, p) == pytest.approx(self._ref_rsi(closes, p), abs=1e-11)

    def test_datastore_parallel_deques_match_get_bars_across_rollover(self):
        store = DataStore(max_bars=50)
        bars = _mk_bars(120)
        for b in bars:
            store.add_bar(b)
        assert len(store.get_bars()) == 50
        for n in (1, 10, 50, 999):
            sliced = store.get_bars(n)
            assert store.get_closes(n) == [b.close for b in sliced]
            assert store.get_highs(n) == [b.high for b in sliced]
            assert store.get_lows(n) == [b.low for b in sliced]


# ── 5. Expanded 60m/30m knob grids ───────────────────────────────────


class TestExpandedKnobGrids:
    def test_knob_grid_for_60m_and_30m_families(self):
        assert knob_grid_for("BollingerBreakoutATR") is BOLLINGER_BREAKOUT_ATR_GRID
        assert knob_grid_for("BollingerBreakoutATRShortOnly") is BOLLINGER_BREAKOUT_ATR_GRID
        assert knob_grid_for("2.11BbandSmaShortV3") is BBAND_SMA_SHORT_GRID
        assert knob_grid_for("DonchianBreakoutStrategy") is DONCHIAN_BREAKOUT_GRID
        assert knob_grid_for("UnregisteredStrategy") is None

    def test_render_knob_default_preserves_two_decimal_floats(self):
        assert render_knob_default("atr_sl_mult", 0.25) == "0.25"
        assert render_knob_default("atr_sl_mult", 0.75) == "0.75"
        assert render_knob_default("atr_stop_mult", 2.0) == "2.0"
        assert render_knob_default("bb_period", 20) == "20"

    def test_bollinger_and_donchian_classes_are_knob_eligible(self):
        src = (
            "class BollingerBreakoutATR:\n"
            "    def __init__(self, **kwargs):\n"
            "        self.bb_period = int(kwargs.get('bb_period', 20))\n"
            "        self.bb_std = float(kwargs.get('bb_std', 2.0))\n"
            "        self.atr_multiplier = float(kwargs.get('atr_multiplier', 2.0))\n"
            "        self.rr_ratio = float(kwargs.get('rr_ratio', 2.0))\n"
        )
        ns: dict = {}
        exec(src, ns)
        cls = ns["BollingerBreakoutATR"]
        eff, reason = class_knob_eligibility(cls, knob_grid_for(cls.__name__), src)
        assert reason == ""
        assert set(eff.keys()) == {"bb_period", "bb_std", "atr_multiplier", "rr_ratio"}


# ── 6. Deterministic Session Gene evaluator ──────────────────────────


class TestSessionGeneEvaluator:
    def _build_session_trades(self, *, night_wins_holdout: bool) -> list[Trade]:
        t0 = datetime(2026, 6, 1)
        trades: list[Trade] = []
        # 200 days spanning DESIGN (first ~144d) and HOLDOUT (last 56d)
        for d in range(200):
            day = t0 + timedelta(days=d)
            in_holdout = d >= 144
            # DAY session trade (09:30 TPE): consistently loses in design;
            # in holdout either loses (confirming NIGHT) or wins big (failing N6)
            day_pnl = (3000 if not night_wins_holdout and in_holdout else -800)
            trades.append(
                _mk_trade(
                    day.strftime("%Y-%m-%d 09:30"),
                    day.strftime("%Y-%m-%d 11:30"),
                    pnl=day_pnl,
                )
            )
            # NIGHT session trade (20:30 TPE): consistently wins in design;
            # in holdout either wins (confirming NIGHT) or loses (failing N6)
            night_pnl = (-500 if not night_wins_holdout and in_holdout else 1200)
            trades.append(
                _mk_trade(
                    day.strftime("%Y-%m-%d 20:30"),
                    day.strftime("%Y-%m-%d 22:30"),
                    pnl=night_pnl,
                )
            )
        return trades

    def test_recommends_night_when_day_loses_and_holdout_confirms(self):
        trades = self._build_session_trades(night_wins_holdout=True)
        res = evaluate_session_gene("DEPV2", trades, holdout_days=56)
        assert res.recommended_mode == "NIGHT"
        assert res.recommended_sessions == ("NIGHT",)
        assert res.changed is True
        assert res.design_delta > 0
        assert res.holdout_delta > 0
        assert res.fold_divergent >= 2
        assert res.fold_wins / res.fold_divergent >= 0.60

    def test_n6_holdout_floor_blocks_single_session_that_fails_oos(self):
        trades = self._build_session_trades(night_wins_holdout=False)
        res = evaluate_session_gene("DEPV2", trades, holdout_days=56)
        assert res.recommended_mode == "BOTH"
        assert res.changed is False

    def test_failed_gates_keep_current_restricted_session(self):
        trades = self._build_session_trades(night_wins_holdout=False)
        res = evaluate_session_gene(
            "DEPV2", trades, holdout_days=56, current_sessions=("NIGHT",),
        )
        assert res.current_mode == "NIGHT"
        assert res.recommended_mode == "NIGHT"
        assert res.recommended_sessions == ("NIGHT",)
        assert res.changed is False
        assert "keep NIGHT" in res.reason
        rep = evaluate_fleet_session_genes(
            {"DEPV2": trades},
            current_sessions_by_sleeve={"DEPV2": ("NIGHT",)},
            holdout_days=56,
        )
        txt = format_session_gene_summary(rep)
        assert "→ BOTH" not in txt
        assert "NIGHT → BOTH" not in txt

        day = evaluate_session_gene(
            "DEPV2", trades, holdout_days=56, current_sessions=("DAY",),
        )
        assert day.current_mode == "DAY"
        assert day.recommended_mode == "DAY"
        assert day.recommended_sessions == ("DAY",)
        assert day.changed is False
        assert "keep DAY" in day.reason

    def test_fleet_session_gene_report_and_summary(self):
        trades_map = {
            "DEPV2": self._build_session_trades(night_wins_holdout=True),
            "BBATR": self._build_session_trades(night_wins_holdout=False),
        }
        rep = evaluate_fleet_session_genes(trades_map, holdout_days=56)
        assert rep.recommend_only is True
        assert len(rep.results) == 2
        d = rep.to_dict()
        assert len(d["recommendations"]) == 1
        assert d["recommendations"][0]["sleeve_id"] == "DEPV2"
        txt = format_session_gene_summary(rep)
        assert "DEPV2: BOTH → NIGHT" in txt


# ── 7. Phase 3/4 wiring & bug fixes ──────────────────────────────────


class TestPhase3And4WiringFixes:
    def test_classify_strategy_family_and_explicit_override(self):
        assert classify_strategy_family("2.11BbandSmaShortV3") == "mean_reversion_short"
        assert classify_strategy_family("BollingerBreakoutATR") == "breakout_both"
        assert classify_strategy_family("BollingerBreakoutATRShortOnly") == "breakout_short"
        assert classify_strategy_family("BollingerBreakoutATR_LongOnly") == "breakout_long"
        assert classify_strategy_family("DynamicExitPullbackStrategyV2") == "pullback_long"
        assert classify_strategy_family("BollingerBreakoutATR", explicit_family="custom_breakout") == "custom_breakout"

    def test_score_family_roster_win_rate_pct_scale_and_family_gaps(self, monkeypatch):
        class _FakeWinStrat:
            pass

        bars = _mk_bars(200, interval_s=3600)
        # 6 wins out of 10 -> win_rate = 0.60 -> win_rate_pct MUST be 60.0 (not 0.60!)
        fake_trades = [
            _mk_trade(
                (bars[0].dt + timedelta(days=i)).strftime("%Y-%m-%d 10:00"),
                pnl=1000 if i < 6 else -500,
            )
            for i in range(10)
        ]
        fake_res = _mk_result("WinStrat", fake_trades)
        monkeypatch.setattr(
            "src.evolution.family_roster.evolution_backtest_result",
            lambda *a, **kw: fake_res,
        )

        rep = score_family_roster(
            {"2.11BbandSmaShortV3": _FakeWinStrat},
            bars,
            family_overrides={"2.11BbandSmaShortV3": "mean_reversion_short"},
        )
        assert len(rep.entries) == 1
        entry = rep.entries[0]
        assert entry.family == "mean_reversion_short"
        assert entry.win_rate_pct == pytest.approx(60.0)
        assert len(entry.trades) == 10
        brief = build_market_family_brief(rep)
        assert "60.0%" in brief
        assert "## 3b. Portfolio Family Gaps" in brief

    def test_research_team_enforces_min_holdout_trades_and_dsr_gate(self, monkeypatch):
        parent_src = (
            "from src.backtest.strategy import BacktestStrategy\n"
            "class ParentStrat(BacktestStrategy):\n"
            "    def __init__(self, threshold=10):\n"
            "        super().__init__()\n"
            "        self.threshold = threshold\n"
            "    def on_bar(self, bar):\n"
            "        pass\n"
        )
        cand_src = parent_src.replace("threshold=10", "threshold=12").replace("ParentStrat", "CandStrat")
        ns: dict = {}
        exec(parent_src, ns)
        parent_cls = ns["ParentStrat"]

        bars = _mk_bars(240, start=datetime(2026, 6, 1, 9, 0), interval_s=3600 * 24)
        holdout_cutoff = bars[-1].dt - timedelta(days=56)

        chat = MagicMock()
        chat.provider = "google"
        chat.one_shot.side_effect = [
            f"```python\n{cand_src}\n```",
            '{"verdict":"APPROVE","bull_case":"ok","bear_case":"none","risk_flags":[],"reason":"ok"}',
        ]

        # Stub probes to pass so execution reaches Stage 3d gates
        passing_probe = types.SimpleNamespace(
            passed_dead_gate=True,
            passed_spike_gate=True,
            candidate_delta=500.0,
            new_params=["threshold"],
            dead_new_params=[],
            non_dead_neighbours=2,
            beating_neighbours=2,
            neighbour_beat_fraction=1.0,
            outcomes=[],
            summary="ok",
            to_prompt_facts=lambda: "probes ok",
        )
        monkeypatch.setattr("src.evolution.research_team.run_mechanical_probes", lambda *a, **kw: passing_probe)

        # Case 1: Only 1 holdout trade (< min_holdout_trades=3) -> MUST reject at stage3_holdout
        def _bt_thin(cls, feed, pv, **kw):
            trs = [
                _mk_trade((holdout_cutoff - timedelta(days=10 + i)).strftime("%Y-%m-%d 10:00"), pnl=1000)
                for i in range(10)
            ] + [
                _mk_trade((holdout_cutoff + timedelta(days=5)).strftime("%Y-%m-%d 10:00"), pnl=5000 if cls.__name__ == "CandStrat" else 100)
            ]
            return _mk_result(cls.__name__, trs)

        monkeypatch.setattr("src.evolution.research_team.evolution_backtest_result", _bt_thin)
        monkeypatch.setattr("src.evolution.family_roster.evolution_backtest_result", _bt_thin)

        orch = ResearchTeamOrchestrator(
            chat,
            config=ResearchConfig(holdout_days=56, min_holdout_trades=3, enforce_dsr_gate=True),
        )
        res_thin = orch.run_cycle(
            bot_id="b1",
            parent_cls=parent_cls,
            parent_source=parent_src,
            bars=bars,
            proposal_mode="new_family",
        )
        assert res_thin.approved is False
        assert res_thin.stage_reached == "stage3_holdout"
        assert res_thin.cand_holdout_trades == 1
        assert "thin sample" in res_thin.reason

        # Case 2: >=3 holdout trades and positive N6 holdout, but low DSR (< dsr_min=0.95) -> MUST reject
        chat.one_shot.side_effect = [
            f"```python\n{cand_src}\n```",
            '{"verdict":"APPROVE","bull_case":"ok","bear_case":"none","risk_flags":[],"reason":"ok"}',
        ]

        def _bt_noisy_design(cls, feed, pv, **kw):
            # Alternating +/- design folds -> near-zero Sharpe -> DSR << 0.95
            trs = [
                _mk_trade(
                    (holdout_cutoff - timedelta(days=14 * (i + 1) - 2)).strftime("%Y-%m-%d 10:00"),
                    pnl=1000 if i % 2 == 0 else -950,
                )
                for i in range(10)
            ] + [
                _mk_trade(
                    (holdout_cutoff + timedelta(days=5 + i * 7)).strftime("%Y-%m-%d 10:00"),
                    pnl=2000 if cls.__name__ == "CandStrat" else 100,
                )
                for i in range(4)
            ]
            return _mk_result(cls.__name__, trs)

        monkeypatch.setattr("src.evolution.research_team.evolution_backtest_result", _bt_noisy_design)
        monkeypatch.setattr("src.evolution.family_roster.evolution_backtest_result", _bt_noisy_design)

        orch_dsr = ResearchTeamOrchestrator(
            chat,
            config=ResearchConfig(holdout_days=56, min_holdout_trades=3, enforce_dsr_gate=True, dsr_min=0.95),
        )
        res_dsr = orch_dsr.run_cycle(
            bot_id="b1",
            parent_cls=parent_cls,
            parent_source=parent_src,
            bars=bars,
            proposal_mode="new_family",
        )
        assert res_dsr.approved is False
        assert res_dsr.stage_reached == "stage3_holdout"
        assert "DSR gate failed" in res_dsr.reason

    def test_evo_research_auto_interval_csv_and_dir_and_session_gene_output(self, tmp_path):
        from scripts.evo_research import detect_bar_interval_seconds, load_bars_auto, run_cli

        # Write two 1-min CSV files into a directory
        bars_dir = tmp_path / "bars_dir"
        bars_dir.mkdir()
        header = "datetime,open,high,low,close,volume\n"
        (bars_dir / "bars_1m_2026-06-01.csv").write_text(
            header
            + "2026-06-01 08:45,22000,22010,21990,22005,50\n"
            + "2026-06-01 08:46,22005,22020,22000,22015,60\n",
            encoding="utf-8",
        )
        (bars_dir / "bars_1m_2026-06-02.csv").write_text(
            header
            + "2026-06-02 08:45,22020,22030,22010,22025,55\n"
            + "2026-06-02 08:46,22025,22040,22020,22035,70\n",
            encoding="utf-8",
        )
        dir_bars = load_bars_auto(str(bars_dir))
        assert len(dir_bars) == 4
        assert all(b.interval == 60 for b in dir_bars)
        assert detect_bar_interval_seconds(dir_bars) == 60

        # Single 60-min CSV auto-detected as 3600s
        csv_60m = tmp_path / "bars_60m.csv"
        csv_60m.write_text(
            header
            + "2026-06-01 09:00,22000,22050,21950,22020,500\n"
            + "2026-06-01 10:00,22020,22080,22010,22070,600\n",
            encoding="utf-8",
        )
        bars_60 = load_bars_auto(str(csv_60m))
        assert len(bars_60) == 2
        assert all(b.interval == 3600 for b in bars_60)

        # CLI --mode roster writes session_gene_report.json alongside family_roster.json
        strat_dir = tmp_path / "strats"
        strat_dir.mkdir()
        (strat_dir / "noop.py").write_text(
            "from src.backtest.strategy import BacktestStrategy\n"
            "class NoopStrat(BacktestStrategy):\n"
            "    def on_bar(self, bar):\n"
            "        pass\n",
            encoding="utf-8",
        )
        out_dir = tmp_path / "out"
        res = run_cli([
            "--mode", "roster",
            "--strategies-dir", str(strat_dir),
            "--bars", str(bars_dir),
            "--out", str(out_dir),
        ])
        assert res["bar_interval_s"] == 60
        assert (out_dir / "family_roster.json").is_file()
        assert (out_dir / "session_gene_report.json").is_file()
        assert (out_dir / "market_family_brief.md").is_file()
        sg_json = json.loads((out_dir / "session_gene_report.json").read_text(encoding="utf-8"))
        assert sg_json["recommend_only"] is True

    def test_portfolio_job_layer1_outputs_and_roster_wiring(self, tmp_path, monkeypatch):
        from src.evolution.portfolio_job import (
            JobOptions,
            PortfolioEvolutionHost,
            run_job,
        )

        from src.backtest.strategy import BacktestStrategy

        # Minimal strategy catalog with 2 sleeves
        class _StratA(BacktestStrategy):
            @property
            def name(self) -> str:
                return "StratA"

            @property
            def required_bars(self) -> int:
                return 1

            def on_bar(self, bar, data_store, broker):
                return None

        class _StratB(BacktestStrategy):
            @property
            def name(self) -> str:
                return "StratB"

            @property
            def required_bars(self) -> int:
                return 1

            def on_bar(self, bar, data_store, broker):
                return None

        # Create portfolio.yaml with 2 sleeves using real portfolio.yaml schema
        log_dir = tmp_path / "data" / "live"
        state_root = tmp_path / "evo_state"
        for sid in ("sleeve_a", "sleeve_b"):
            sdir = log_dir / f"TMF00_{sid}"
            sdir.mkdir(parents=True)
            (sdir / "bars_1m_20260601.csv").write_text(
                "datetime,open,high,low,close,volume\n"
                "2026/06/01 08:45,22000,22010,21990,22005,50\n"
                "2026/06/01 08:46,22005,22015,22000,22010,55\n",
                encoding="utf-8",
            )

        pf_cfg = tmp_path / "portfolio.yaml"
        pf_cfg.write_text(
            "portfolio:\n"
            '  symbol: "TMF00"\n'
            "  point_value: 10\n"
            f'  log_dir: "{log_dir.as_posix()}"\n'
            f'  state_dir: "{(log_dir / "_portfolio").as_posix()}"\n'
            "sleeves:\n"
            '  - id: "sleeve_a"\n'
            '    strategy: "StratA"\n'
            '    family: "breakout_both"\n'
            '    allowed_sessions: ["DAY", "NIGHT"]\n'
            '    mode: "paper"\n'
            "    enabled: true\n"
            '  - id: "sleeve_b"\n'
            '    strategy: "StratB"\n'
            '    family: "mean_reversion_short"\n'
            '    allowed_sessions: ["NIGHT"]\n'
            '    mode: "paper"\n'
            "    enabled: true\n",
            encoding="utf-8",
        )

        captured_hosts: list[PortfolioEvolutionHost] = []

        def _fake_bot_evo(host, *, auto_run=False):
            captured_hosts.append(host)

        # Avoid touching real strategies or running actual worker threads
        monkeypatch.setattr(rb.BacktestApp, "_bot_evolution", _fake_bot_evo)
        monkeypatch.setattr(
            "src.evolution.family_roster.evolution_backtest_result",
            lambda cls, bars, pv, **kw: _mk_result(cls.__name__, []),
        )

        # Saturday 06:10 TPE (inside post-close evolution window)
        sat_morning = datetime(2026, 6, 6, 6, 10, tzinfo=_TPE)
        logs: list[str] = []
        opts = JobOptions(
            config=str(pf_cfg),
            state_dir=str(state_root),
            dry_run=True,
            discord=False,
        )
        rc = run_job(
            opts,
            now_fn=lambda: sat_morning,
            real_clock=lambda: sat_morning,
            settings={"evolution_auto_pipeline": True},
            catalog={"StratA": _StratA, "StratB": _StratB},
            log=logs.append,
        )
        assert rc == 0, logs

        dry_root = state_root / "dryrun"
        assert (dry_root / "portfolio_roster_TMF00.json").is_file(), logs
        assert (dry_root / "session_gene_report_TMF00.json").is_file(), logs
        assert (dry_root / "market_family_brief_TMF00.md").is_file(), logs
        roster_data = json.loads((dry_root / "portfolio_roster_TMF00.json").read_text(encoding="utf-8"))
        fams = {e["name"]: e["family"] for e in roster_data["entries"]}
        assert fams == {"sleeve_a": "breakout_both", "sleeve_b": "mean_reversion_short"}
        assert len(captured_hosts) == 2, logs
        for h in captured_hosts:
            assert set(h._evo_roster_strategies.keys()) == {"sleeve_a", "sleeve_b"}
            assert h._evo_family_overrides == {
                "sleeve_a": "breakout_both",
                "sleeve_b": "mean_reversion_short",
            }


# ── 8. Live family multiplier parity (master net targets) ────────────

_REGIMES = ("trending-up", "trending-down", "range-bound", "transitional")

# (regime, short_mult, long_mult, post_overlay, target_net, netted)
_DEFAULT_NET = (
    ("trending-up", 0.5, 1.25, 0.75, 1, 0.5),
    ("trending-down", 1.5, 0.25, -1.25, -1, 0.25),
    ("range-bound", 0.5, 0.5, 0.0, 0, 0.5),
    ("transitional", 1.0, 1.0, 0.0, 0, 1.0),
)
_HARD_ZERO_NET = (
    ("trending-up", 0.0, 1.25, 1.25, 1, 0.0),
    ("trending-down", 1.5, 0.0, -1.5, -2, 0.0),
    ("range-bound", 0.5, 0.5, 0.0, 0, 0.5),
    ("transitional", 1.0, 1.0, 0.0, 0, 1.0),
)

_CANONICAL_FAMILIES = frozenset({
    "pullback_long",
    "breakout_long",
    "mtf_trend",
    "breakout_short",
    "short_other",
    "mean_reversion",
    "other",
})


def _legacy_only_multipliers(src: dict[str, dict[str, float]]) -> dict[str, dict[str, float]]:
    """A custom table that names only the pre-v3 breakout keys plus ``other``."""
    return {
        regime: {
            "breakout_short": row["breakout_short"],
            "breakout_long": row["breakout_long"],
            "other": row["other"],
        }
        for regime, row in src.items()
    }


def _omitted_family_plan(regime: str, multipliers: dict[str, dict[str, float]]):
    """Real sleeves with family omitted, so classify_strategy_family is the fallback."""
    cfg = PortfolioRiskConfig(
        max_net_lots=3,
        enable_regime_overlay=True,
        regime_multipliers={k: dict(v) for k, v in multipliers.items()},
    )
    specs = [
        SleeveSpec("bb_short", "2.11BbandSmaShortV3", family="", execution_mode="real"),
        SleeveSpec("bb_long", "BollingerBreakoutATR", family="", execution_mode="real"),
    ]
    return compute_net_target(
        {"bb_short": -1, "bb_long": 1},
        specs,
        cfg,
        PortfolioOverlayState(regime=regime),
    )


def _assert_master_net(plan, short_m: float, long_m: float, post: float, target: int, netted: float) -> None:
    by_id = {c.sleeve_id: c for c in plan.contributions}
    short = by_id["bb_short"]
    long = by_id["bb_long"]
    assert short.family == "mean_reversion_short"
    assert long.family == "breakout_both"
    assert short.regime_mult == pytest.approx(short_m)
    assert long.regime_mult == pytest.approx(long_m)
    assert short.effective_weight == pytest.approx(-short_m)
    assert long.effective_weight == pytest.approx(long_m)
    assert plan.raw_fractional_sum == pytest.approx(0.0)
    assert plan.post_overlay_sum == pytest.approx(post)
    assert plan.netted_lots_saved == pytest.approx(netted)
    assert plan.target_net_qty == target


def _portfolio_yaml(path: Path, multiplier_block: str) -> None:
    """Real sleeves, family omitted, overlay on. ``multiplier_block`` is indented under multipliers."""
    path.write_text(
        "portfolio:\n"
        "  symbol: TMF00\n"
        "  point_value: 10\n"
        "risk:\n"
        "  max_net_lots: 3\n"
        "  rounding_mode: half_away_from_zero\n"
        "regime_overlay:\n"
        "  enabled: true\n"
        "  multipliers:\n"
        f"{multiplier_block}"
        "sleeves:\n"
        "  - id: bb_short\n"
        '    strategy: "2.11BbandSmaShortV3"\n'
        "    mode: real\n"
        "    weight: 1.0\n"
        "  - id: bb_long\n"
        '    strategy: "BollingerBreakoutATR"\n'
        "    mode: real\n"
        "    weight: 1.0\n",
        encoding="utf-8",
    )


class TestLiveFamilyMultiplierParity:
    def test_new_families_resolve_through_legacy_fallback(self):
        """The 7-key tables do not name the new families; lookup copies the breakout keys."""
        for table in (DEFAULT_REGIME_MULTIPLIERS, HARD_ZERO_REGIME_MULTIPLIERS):
            assert set(table) == set(_REGIMES)
            cfg = PortfolioRiskConfig(
                max_net_lots=3,
                enable_regime_overlay=True,
                regime_multipliers={k: dict(v) for k, v in table.items()},
            )
            for regime in _REGIMES:
                row = table[regime]
                assert set(row) == _CANONICAL_FAMILIES
                assert "mean_reversion_short" not in row
                assert "breakout_both" not in row
                overlay = PortfolioOverlayState(regime=regime)
                short_m = _regime_multiplier(cfg, overlay, "mean_reversion_short", True)
                long_m = _regime_multiplier(cfg, overlay, "breakout_both", True)
                assert short_m == row["breakout_short"]
                assert long_m == row["breakout_long"]
                plan = compute_net_target(
                    {"bb_short": -1, "bb_long": 1},
                    [
                        SleeveSpec(
                            "bb_short", "2.11BbandSmaShortV3",
                            family="", execution_mode="real",
                        ),
                        SleeveSpec(
                            "bb_long", "BollingerBreakoutATR",
                            family="", execution_mode="real",
                        ),
                    ],
                    cfg,
                    overlay,
                )
                by_id = {c.sleeve_id: c for c in plan.contributions}
                assert by_id["bb_short"].family == "mean_reversion_short"
                assert by_id["bb_long"].family == "breakout_both"
                assert by_id["bb_short"].regime_mult == short_m
                assert by_id["bb_long"].regime_mult == long_m

    def test_omitted_family_keeps_master_net_targets(self):
        cases = (
            (DEFAULT_REGIME_MULTIPLIERS, _DEFAULT_NET),
            (HARD_ZERO_REGIME_MULTIPLIERS, _HARD_ZERO_NET),
            (_legacy_only_multipliers(DEFAULT_REGIME_MULTIPLIERS), _DEFAULT_NET),
        )
        for table, expected in cases:
            assert {row[0] for row in expected} == set(_REGIMES)
            for regime, short_m, long_m, post, target, netted in expected:
                plan = _omitted_family_plan(regime, table)
                _assert_master_net(plan, short_m, long_m, post, target, netted)

    def test_yaml_legacy_override_reaches_new_families(self, tmp_path):
        """A portfolio.yaml that names only the legacy keys applies those overrides."""
        path = tmp_path / "portfolio.yaml"
        _portfolio_yaml(
            path,
            "    trending-up:\n"
            "      breakout_short: 0.0\n"
            "      breakout_long: 0.1\n"
            "    trending-down:\n"
            "      breakout_short: 2.0\n"
            "      breakout_long: 0.0\n",
        )
        risk, specs, _regime, _opts = load_portfolio_config(path)
        assert risk.enable_regime_overlay is True
        by_spec = {s.sleeve_id: s for s in specs}
        assert "family:" not in path.read_text(encoding="utf-8")
        assert by_spec["bb_short"].family == "mean_reversion_short"
        assert by_spec["bb_long"].family == "breakout_both"
        for regime in ("trending-up", "trending-down"):
            row = risk.regime_multipliers[regime]
            assert "mean_reversion_short" not in row
            assert "breakout_both" not in row

        up = PortfolioOverlayState(regime="trending-up")
        assert _regime_multiplier(risk, up, "mean_reversion_short", True) == 0.0
        assert _regime_multiplier(risk, up, "breakout_both", True) == pytest.approx(0.1)
        _assert_master_net(
            compute_net_target({"bb_short": -1, "bb_long": 1}, specs, risk, up),
            0.0, 0.1, 0.1, 0, 0.0,
        )

        down = PortfolioOverlayState(regime="trending-down")
        assert _regime_multiplier(risk, down, "mean_reversion_short", True) == 2.0
        assert _regime_multiplier(risk, down, "breakout_both", True) == 0.0
        _assert_master_net(
            compute_net_target({"bb_short": -1, "bb_long": 1}, specs, risk, down),
            2.0, 0.0, -2.0, -2, 0.0,
        )

    def test_yaml_explicit_new_family_key_wins(self, tmp_path):
        """An explicit mean_reversion_short in the YAML beats the breakout_short fallback."""
        path = tmp_path / "portfolio.yaml"
        _portfolio_yaml(
            path,
            "    trending-up:\n"
            "      breakout_short: 0.0\n"
            "      mean_reversion_short: 0.25\n",
        )
        risk, specs, _regime, _opts = load_portfolio_config(path)
        row = risk.regime_multipliers["trending-up"]
        assert row["breakout_short"] == 0.0
        assert row["mean_reversion_short"] == 0.25
        up = PortfolioOverlayState(regime="trending-up")
        assert _regime_multiplier(risk, up, "mean_reversion_short", True) == 0.25
        assert _regime_multiplier(risk, up, "breakout_short", True) == 0.0
        plan = compute_net_target(
            {"bb_short": -1, "bb_long": 1}, specs, risk, up,
        )
        short = {c.sleeve_id: c for c in plan.contributions}["bb_short"]
        assert short.family == "mean_reversion_short"
        assert short.regime_mult == 0.25
