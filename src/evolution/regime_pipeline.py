"""Regime threshold evolution — mutate ADX thresholds and confirm_sessions,
evaluate via outcome-based fitness on rolling daily report history, and
persist the best parameters to ``data/regime/regime_evolved_params.json``.

Uses the same validation philosophy as the strategy SEE pipeline: gene
bounds, fitness floor, and rolling-window evaluation. No AI codegen —
the genes are numeric parameters on the RegimeConfig dataclass.
"""

from __future__ import annotations

import json
import os
import random
from dataclasses import dataclass
from datetime import datetime
from glob import glob
from typing import Any

from src.daily_report.regime_classifier import (
    RegimeResult,
    _classify_direction,
    _classify_trend,
    _classify_volatility,
    _combine_label,
)
from src.evolution.regime_fitness import compute_regime_fitness
from src.regime.state_machine import (
    RegimeConfig,
    RegimeState,
    RegimeStateMachine,
)

REGIME_GENE_BOUNDS: dict[str, tuple[float, float]] = {
    "adx_enter": (18.0, 32.0),
    "adx_strong": (25.0, 40.0),
    "confirm_sessions": (1, 3),
}

EVOLVED_PARAMS_PATH = os.path.join("data", "regime", "regime_evolved_params.json")
ROLLING_WINDOW_SESSIONS = 60
MIN_FITNESS_THRESHOLD = 0.3
POPULATION_SIZE = 8
MUTATION_STD_RATIO = 0.15
NUM_GENERATIONS = 5


@dataclass
class RegimeCandidate:
    adx_enter: float
    adx_strong: float
    confirm_sessions: int
    fitness: float = 0.0


def clamp_genes(candidate: RegimeCandidate) -> RegimeCandidate:
    """Clamp gene values to their defined bounds."""
    lo, hi = REGIME_GENE_BOUNDS["adx_enter"]
    candidate.adx_enter = max(lo, min(hi, candidate.adx_enter))
    lo, hi = REGIME_GENE_BOUNDS["adx_strong"]
    candidate.adx_strong = max(lo, min(hi, candidate.adx_strong))
    lo, hi = REGIME_GENE_BOUNDS["confirm_sessions"]
    candidate.confirm_sessions = max(int(lo), min(int(hi), candidate.confirm_sessions))
    if candidate.adx_strong <= candidate.adx_enter:
        candidate.adx_strong = candidate.adx_enter + 1.0
        _, max_strong = REGIME_GENE_BOUNDS["adx_strong"]
        candidate.adx_strong = min(candidate.adx_strong, max_strong)
    return candidate


def mutate(parent: RegimeCandidate) -> RegimeCandidate:
    """Create a mutated child from a parent candidate."""
    adx_enter = parent.adx_enter + random.gauss(0, parent.adx_enter * MUTATION_STD_RATIO)
    adx_strong = parent.adx_strong + random.gauss(0, parent.adx_strong * MUTATION_STD_RATIO)
    cs_delta = random.choice([-1, 0, 0, 1])
    confirm_sessions = parent.confirm_sessions + cs_delta
    child = RegimeCandidate(
        adx_enter=adx_enter,
        adx_strong=adx_strong,
        confirm_sessions=confirm_sessions,
    )
    return clamp_genes(child)


def load_recent_reports(
    reports_dir: str = "",
    max_sessions: int = ROLLING_WINDOW_SESSIONS,
) -> list[dict]:
    """Load the most recent daily report JSONs that contain regime data."""
    if not reports_dir:
        reports_dir = os.path.join("data", "daily-reports")
    if not os.path.isdir(reports_dir):
        return []
    paths = sorted(glob(os.path.join(reports_dir, "*.json")))
    reports = []
    for p in paths:
        try:
            with open(p, "r", encoding="utf-8") as f:
                data = json.load(f)
        except (json.JSONDecodeError, OSError):
            continue
        if data.get("regime_switching"):
            reports.append(data)
    return reports[-max_sessions:]


def _opt_float(src: dict, *keys: str) -> float | None:
    for key in keys:
        if key in src and src[key] is not None and not isinstance(src[key], bool):
            try:
                return float(src[key])
            except (TypeError, ValueError):
                continue
    return None


def _extract_regime_result(report: dict) -> RegimeResult | None:
    """Build a ``RegimeResult`` from raw indicator metrics in *report*, or None.

    Checks ``market_regime`` (written by ``generate_daily_report`` via
    ``RegimeResult.to_dict()``), then ``regime_switching`` feature blocks,
    then top-level keys. Returns None when raw ADX / directional fields are
    absent so legacy label-only reports keep their recorded labels.
    """
    rs = report.get("regime_switching")
    candidates = [
        report.get("market_regime"),
        rs.get("features") if isinstance(rs, dict) else None,
        rs.get("last_features") if isinstance(rs, dict) else None,
        rs if isinstance(rs, dict) else None,
        report,
    ]
    src: dict | None = None
    adx_val: float | None = None
    for block in candidates:
        if not isinstance(block, dict):
            continue
        val = _opt_float(block, "adx", "adx_value")
        if val is not None:
            src = block
            adx_val = val
            break
    if src is None or adx_val is None:
        return None

    pdi = _opt_float(src, "plus_di", "plus_di_value")
    mdi = _opt_float(src, "minus_di", "minus_di_value")
    ema_slope = _opt_float(src, "ema_slope") or 0.0
    ema_50 = _opt_float(src, "ema_50") or 0.0
    last_close = _opt_float(src, "last_close") or 0.0
    atr_ratio = _opt_float(src, "atr_ratio")
    if atr_ratio is None:
        atr_ratio = 1.0
    atr_val = _opt_float(src, "atr", "atr_value") or 0.0

    # Derive DI direction from secondary fields if plus_di/minus_di are absent.
    if pdi is None or mdi is None:
        raw_dir = str(src.get("direction") or "").strip().lower()
        if raw_dir == "bullish":
            pdi, mdi = 25.0, 15.0
        elif raw_dir == "bearish":
            pdi, mdi = 15.0, 25.0
        elif ema_slope > 0:
            pdi, mdi = 25.0, 15.0
        elif ema_slope < 0:
            pdi, mdi = 15.0, 25.0
        elif ema_50 > 0 and last_close > 0:
            if last_close >= ema_50:
                pdi, mdi = 25.0, 15.0
            else:
                pdi, mdi = 15.0, 25.0
        else:
            return None

    direction = str(src.get("direction") or "").strip().lower()
    if direction not in ("bullish", "bearish"):
        if ema_50 > 0 and last_close > 0:
            direction = _classify_direction(last_close, ema_50)
        else:
            direction = "bullish" if pdi >= mdi else "bearish"

    trend = str(src.get("trend_strength") or "") or _classify_trend(adx_val)
    vol = str(src.get("volatility") or "") or _classify_volatility(atr_ratio)
    label = str(src.get("label") or "") or _combine_label(trend, vol, direction)

    return RegimeResult(
        label=label,
        trend_strength=trend,
        volatility=vol,
        direction=direction,
        adx_value=adx_val,
        plus_di_value=pdi,
        minus_di_value=mdi,
        atr_value=atr_val,
        atr_ratio=atr_ratio,
        ema_50=ema_50,
        last_close=last_close,
        ema_slope=ema_slope,
    )


def _align_trades_to_regime(trades: list[dict], effective_regime: str) -> list[dict]:
    """Adjust trade P&L sign when an explicit trade side opposes the simulated regime."""
    if effective_regime == "trending-up":
        expected = "LONG"
    elif effective_regime == "trending-down":
        expected = "SHORT"
    else:
        return trades

    out: list[dict] = []
    for t in trades:
        if not isinstance(t, dict):
            out.append(t)
            continue
        raw_side = t.get("side")
        side = str(getattr(raw_side, "value", raw_side) or "").strip().upper()
        if side in ("LONG", "SHORT") and side != expected:
            flipped = dict(t)
            flipped["pnl"] = -float(t.get("pnl") or 0.0)
            out.append(flipped)
        else:
            out.append(t)
    return out


def evaluate_candidate(candidate: RegimeCandidate, reports: list[dict]) -> float:
    """Evaluate a candidate's fitness against historical reports.

    When reports carry raw regime indicator metrics (``adx``, ``plus_di``,
    ``minus_di``, ``atr_ratio``, ``ema_slope``), replays them chronologically
    through :class:`RegimeStateMachine` using ``candidate.adx_enter``,
    ``candidate.adx_strong``, and ``candidate.confirm_sessions`` to derive
    the candidate's counterfactual ``effective_regime`` sequence before
    scoring with :func:`compute_regime_fitness`.

    Falls back cleanly to the reports' existing ``effective_regime`` labels
    only when raw indicator fields are absent.
    """
    if not reports:
        return 0.0

    cfg = RegimeConfig(
        adx_enter=float(candidate.adx_enter),
        adx_exit=min(20.0, float(candidate.adx_enter) - 1.0),
        adx_strong=float(candidate.adx_strong),
        confirm_sessions=int(candidate.confirm_sessions),
    )
    machine = RegimeStateMachine()
    state = RegimeState()

    simulated_reports: list[dict] = []
    any_simulated = False
    for idx, report in enumerate(reports):
        result = _extract_regime_result(report)
        if result is None:
            simulated_reports.append(report)
            continue
        any_simulated = True
        session_date = str(report.get("date") or f"session-{idx}")
        rs = report.get("regime_switching") or {}
        votes: list[str] | None = None
        if isinstance(rs, dict):
            raw_votes = rs.get("votes") or rs.get("_votes")
            if isinstance(raw_votes, list):
                votes = [str(v) for v in raw_votes if v]
        state = machine.step(
            state, result, cfg, session_date, vote_directions=votes,
        )
        new_rs = dict(rs) if isinstance(rs, dict) else {}
        new_rs["effective_regime"] = state.effective_regime
        new_rs["raw_regime"] = state.raw_regime
        sim_report = dict(report)
        sim_report["regime_switching"] = new_rs
        trades = report.get("trades")
        if isinstance(trades, list):
            sim_report["trades"] = _align_trades_to_regime(
                trades, state.effective_regime,
            )
        simulated_reports.append(sim_report)

    if not any_simulated:
        return compute_regime_fitness(reports)
    return compute_regime_fitness(simulated_reports)


def run_regime_evolution(
    reports_dir: str = "",
    base_dir: str = "",
    seed: RegimeCandidate | None = None,
) -> RegimeCandidate | None:
    """Run the regime threshold evolution loop.

    Returns the best candidate if it clears the fitness threshold,
    otherwise None. Writes to ``regime_evolved_params.json`` on success.
    """
    reports = load_recent_reports(reports_dir)
    if len(reports) < 10:
        return None

    if seed is None:
        seed = RegimeCandidate(adx_enter=25.0, adx_strong=30.0, confirm_sessions=2)

    seed.fitness = evaluate_candidate(seed, reports)

    population = [seed]
    for _ in range(POPULATION_SIZE - 1):
        child = mutate(seed)
        child.fitness = evaluate_candidate(child, reports)
        population.append(child)

    for _gen in range(NUM_GENERATIONS):
        population.sort(key=lambda c: c.fitness, reverse=True)
        survivors = population[:max(2, POPULATION_SIZE // 2)]
        children = []
        while len(children) < POPULATION_SIZE - len(survivors):
            parent = random.choice(survivors)
            child = mutate(parent)
            child.fitness = evaluate_candidate(child, reports)
            children.append(child)
        population = survivors + children

    population.sort(key=lambda c: c.fitness, reverse=True)
    best = population[0]

    if best.fitness < MIN_FITNESS_THRESHOLD:
        return None

    _write_evolved_params(best, base_dir)
    return best


def _write_evolved_params(candidate: RegimeCandidate, base_dir: str = "") -> None:
    path = os.path.join(base_dir, EVOLVED_PARAMS_PATH) if base_dir else EVOLVED_PARAMS_PATH
    os.makedirs(os.path.dirname(path), exist_ok=True)
    data = {
        "adx_enter": round(candidate.adx_enter, 1),
        "adx_strong": round(candidate.adx_strong, 1),
        "confirm_sessions": candidate.confirm_sessions,
        "evolved_at": datetime.now().strftime("%Y-%m-%d"),
        "fitness_score": round(candidate.fitness, 4),
    }
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
