"""Tests for regime settings wiring, evolved-params overlay, outcome
fitness, gene bounds, and fitness-gated proposal write."""

from __future__ import annotations

import json
import os
import tempfile
from datetime import datetime, timedelta

import pytest

from src.daily_report.regime_classifier import RegimeResult
from src.regime.manager import RegimeManager
from src.regime.state_machine import RegimeConfig
from src.regime.config_loader import (
    EVOLVED_MAX_AGE_DAYS, _load_evolved_params, build_regime_config,
)
from src.evolution.regime_fitness import (
    compute_label_accuracy,
    compute_weighted_pnl,
    compute_regime_fitness,
)
from src.evolution.regime_pipeline import (
    REGIME_GENE_BOUNDS,
    RegimeCandidate,
    clamp_genes,
    mutate,
    MIN_FITNESS_THRESHOLD,
    run_regime_evolution,
)


# ── Helpers ──────────────────────────────────────────────────────────


def _make_settings(**overrides) -> dict:
    """Flat settings dict mimicking what ``_load_settings()`` produces."""
    base = {
        "regime_adx_enter": 22.0,
        "regime_adx_exit": 18.0,
        "regime_adx_strong": 28.0,
        "regime_confirm_sessions": 3,
        "regime_flip_pause_sessions": 4,
        "regime_max_flips_in_window": 2,
        "regime_flip_window_sessions": 8,
        "regime_classify_interval": 1800,
    }
    base.update(overrides)
    return base


def _make_report(effective_regime: str, pnl: float) -> dict:
    """Minimal daily report dict with regime switching data."""
    return {
        "regime_switching": {"effective_regime": effective_regime},
        "trades": [{"pnl": pnl}],
    }


# ── 1. Settings wiring ──────────────────────────────────────────────


class TestSettingsWiring:
    def test_config_picks_up_settings_values(self, tmp_path):
        settings = _make_settings()
        cfg = build_regime_config(settings, enabled=True,
                                  long_strategy="A", short_strategy="B",
                                  base_dir=str(tmp_path))
        assert cfg.adx_enter == 22.0
        assert cfg.adx_exit == 18.0
        assert cfg.adx_strong == 28.0
        assert cfg.confirm_sessions == 3
        assert cfg.pause_sessions == 4
        assert cfg.max_flips == 2
        assert cfg.flip_window == 8
        assert cfg.classify_interval == 1800
        assert cfg.enabled is True
        assert cfg.long_strategy == "A"
        assert cfg.short_strategy == "B"

    def test_config_uses_defaults_when_settings_empty(self, tmp_path):
        cfg = build_regime_config({}, enabled=False, base_dir=str(tmp_path))
        default = RegimeConfig()
        assert cfg.adx_enter == default.adx_enter
        assert cfg.adx_exit == default.adx_exit
        assert cfg.confirm_sessions == default.confirm_sessions

    def test_vote_quorum_maps_from_settings(self, tmp_path):
        cfg = build_regime_config(
            {"regime_vote_quorum_up": 3, "regime_vote_quorum_down": 2},
            base_dir=str(tmp_path))
        assert cfg.vote_quorum_up == 3
        assert cfg.vote_quorum_down == 2

    def test_vote_quorum_defaults_are_asymmetric(self, tmp_path):
        cfg = build_regime_config({}, base_dir=str(tmp_path))
        assert (cfg.vote_quorum_up, cfg.vote_quorum_down) == (2, 1)

    def test_settings_values_differ_from_defaults(self, tmp_path):
        """Proves the test is meaningful — settings != dataclass defaults."""
        settings = _make_settings()
        cfg = build_regime_config(settings, base_dir=str(tmp_path))
        default = RegimeConfig()
        assert cfg.adx_enter != default.adx_enter
        assert cfg.confirm_sessions != default.confirm_sessions


# ── 2. Evolved params overlay ────────────────────────────────────────


class TestEvolvedParamsOverlay:
    def test_evolved_params_override_settings(self, tmp_path):
        evolved_dir = tmp_path / "data" / "regime"
        evolved_dir.mkdir(parents=True)
        evolved_file = evolved_dir / "regime_evolved_params.json"
        evolved_file.write_text(json.dumps({
            "adx_enter": 20.0,
            "adx_strong": 35.0,
            "confirm_sessions": 1,
            # Relative to today: a fixed date ages out of the
            # EVOLVED_MAX_AGE_DAYS window and the test starts failing.
            "evolved_at": (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d"),
            "fitness_score": 0.65,
        }))
        settings = _make_settings()
        cfg = build_regime_config(settings, base_dir=str(tmp_path))
        assert cfg.adx_enter == 20.0
        assert cfg.adx_strong == 35.0
        assert cfg.confirm_sessions == 1

    def test_evolved_params_inside_max_age_still_apply(self, tmp_path):
        evolved_dir = tmp_path / "data" / "regime"
        evolved_dir.mkdir(parents=True)
        # Two days inside, not one: a midnight tick between writing and
        # loading must not push the age past the window.
        at = datetime.now() - timedelta(days=EVOLVED_MAX_AGE_DAYS - 2)
        (evolved_dir / "regime_evolved_params.json").write_text(json.dumps({
            "adx_enter": 20.0, "evolved_at": at.strftime("%Y-%m-%d")}))
        cfg = build_regime_config(_make_settings(), base_dir=str(tmp_path))
        assert cfg.adx_enter == 20.0

    def test_stale_evolved_params_ignored(self, tmp_path):
        evolved_dir = tmp_path / "data" / "regime"
        evolved_dir.mkdir(parents=True)
        evolved_file = evolved_dir / "regime_evolved_params.json"
        evolved_file.write_text(json.dumps({
            "adx_enter": 20.0,
            "adx_strong": 35.0,
            "confirm_sessions": 1,
            "evolved_at": "2020-01-01",
            "fitness_score": 0.65,
        }))
        settings = _make_settings()
        cfg = build_regime_config(settings, base_dir=str(tmp_path))
        assert cfg.adx_enter == 22.0  # from settings, not evolved

    def test_missing_evolved_file_uses_settings(self, tmp_path):
        settings = _make_settings()
        cfg = build_regime_config(settings, base_dir=str(tmp_path))
        assert cfg.adx_enter == 22.0

    def test_corrupt_evolved_file_uses_settings(self, tmp_path):
        evolved_dir = tmp_path / "data" / "regime"
        evolved_dir.mkdir(parents=True)
        (evolved_dir / "regime_evolved_params.json").write_text("not json")
        settings = _make_settings()
        cfg = build_regime_config(settings, base_dir=str(tmp_path))
        assert cfg.adx_enter == 22.0


# ── 3. Outcome fitness ──────────────────────────────────────────────


class TestOutcomeFitness:
    def test_label_accuracy_all_correct(self):
        reports = [
            _make_report("trending-up", 100),
            _make_report("trending-down", 50),
            _make_report("trending-up", 200),
        ]
        assert compute_label_accuracy(reports) == 1.0

    def test_label_accuracy_mixed(self):
        reports = [
            _make_report("trending-up", 100),
            _make_report("trending-up", -50),
        ]
        assert compute_label_accuracy(reports) == 0.5

    def test_label_accuracy_ignores_range_bound(self):
        reports = [
            _make_report("range-bound", 100),
            _make_report("unknown", -50),
        ]
        assert compute_label_accuracy(reports) == 0.0

    def test_label_accuracy_no_trades(self):
        reports = [{"regime_switching": {"effective_regime": "trending-up"},
                     "trades": []}]
        assert compute_label_accuracy(reports) == 0.0

    def test_weighted_pnl(self):
        reports = [
            _make_report("trending-up", 100),
            _make_report("trending-down", -30),
            _make_report("range-bound", 200),  # skipped
        ]
        assert compute_weighted_pnl(reports) == 70.0

    def test_combined_fitness(self):
        reports = [
            _make_report("trending-up", 100),
            _make_report("trending-up", 100),
        ]
        fitness = compute_regime_fitness(reports, pnl_normalization_cap=200)
        # accuracy = 1.0, pnl = 200 → normalized = 1.0
        # combined = 1.0*0.6 + 1.0*0.4 = 1.0
        assert fitness == pytest.approx(1.0)

    def test_fitness_zero_when_no_directional_reports(self):
        reports = [_make_report("range-bound", 500)]
        assert compute_regime_fitness(reports) == 0.0


# ── 4. Gene bounds respected after mutation ──────────────────────────


class TestGeneBounds:
    def test_clamp_within_bounds(self):
        candidate = RegimeCandidate(adx_enter=15.0, adx_strong=50.0,
                                    confirm_sessions=0)
        clamped = clamp_genes(candidate)
        lo_e, hi_e = REGIME_GENE_BOUNDS["adx_enter"]
        lo_s, hi_s = REGIME_GENE_BOUNDS["adx_strong"]
        lo_c, hi_c = REGIME_GENE_BOUNDS["confirm_sessions"]
        assert lo_e <= clamped.adx_enter <= hi_e
        assert lo_s <= clamped.adx_strong <= hi_s
        assert lo_c <= clamped.confirm_sessions <= hi_c

    def test_adx_strong_always_above_adx_enter(self):
        candidate = RegimeCandidate(adx_enter=30.0, adx_strong=29.0,
                                    confirm_sessions=2)
        clamped = clamp_genes(candidate)
        assert clamped.adx_strong > clamped.adx_enter

    def test_mutation_stays_in_bounds(self):
        parent = RegimeCandidate(adx_enter=25.0, adx_strong=30.0,
                                 confirm_sessions=2)
        for _ in range(100):
            child = mutate(parent)
            lo_e, hi_e = REGIME_GENE_BOUNDS["adx_enter"]
            lo_s, hi_s = REGIME_GENE_BOUNDS["adx_strong"]
            lo_c, hi_c = REGIME_GENE_BOUNDS["confirm_sessions"]
            assert lo_e <= child.adx_enter <= hi_e
            assert lo_s <= child.adx_strong <= hi_s
            assert lo_c <= child.confirm_sessions <= hi_c
            assert child.adx_strong > child.adx_enter


# ── 5. Proposal not written if fitness below threshold ───────────────
# #595: the pipeline reads regime_history.csv and writes proposals only.
# The rest of that contract is in tests/test_regime_proposals.py.


def _write_history(bot_dir, adx: float, pnl: float, nights: int = 15) -> str:
    """History written by the real RegimeManager: up-trend nights."""
    bot_dir.mkdir()
    mgr = RegimeManager(str(bot_dir), RegimeConfig(enabled=True))
    mgr._get_regime_result = lambda: RegimeResult(
        label="", trend_strength="", volatility="", direction="bullish",
        adx_value=adx, plus_di_value=30.0, minus_di_value=10.0,
        atr_value=100.0, atr_ratio=1.0, ema_50=22000.0,
        last_close=22100.0, ema_slope=50.0)
    for i in range(nights):
        day = f"2026-07-{i+1:02d}"
        assert mgr.classify_session(day, "NIGHT") is not None
        mgr.do_record_session_result(day, "NIGHT", pnl, 1)
    return str(bot_dir / "regime_history.csv")


class TestFitnessGatedWrite:
    def test_no_write_below_threshold(self, tmp_path):
        # ADX below every candidate's adx_enter → range-bound → fitness = 0
        history = _write_history(tmp_path / "TMF00_bot", adx=10.0, pnl=100)
        proposals = tmp_path / "data" / "regime" / "proposals"
        result = run_regime_evolution(
            history_path=history,
            base_dir=str(tmp_path),
        )
        assert result is None
        assert not proposals.exists()

    def test_write_when_fitness_sufficient(self, tmp_path):
        history = _write_history(tmp_path / "TMF00_bot", adx=45.0, pnl=5000)
        result = run_regime_evolution(
            history_path=history,
            base_dir=str(tmp_path),
        )
        proposals = list((tmp_path / "data" / "regime" / "proposals").iterdir())
        assert result is not None
        assert result.fitness >= MIN_FITNESS_THRESHOLD
        assert len(proposals) == 1
        data = json.loads(proposals[0].read_text())
        assert data["adx_enter"] > 0
        assert data["fitness_score"] > 0
