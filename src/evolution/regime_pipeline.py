"""Regime threshold tuning — mutate ADX thresholds and confirm_sessions,
score each candidate by replaying a bot's ``regime_history.csv`` under
that candidate's own thresholds, and write the best one as a proposal
under ``data/regime/proposals/``.

Proposals only (#595): nothing here writes ``regime_evolved_params.json``
or any live config, and no live or portfolio loader reads the proposals
folder. Nothing in the app starts this pipeline.

Uses the same validation philosophy as the strategy SEE pipeline: gene
bounds, fitness floor, and rolling-window evaluation. No AI codegen —
the genes are numeric parameters on the RegimeConfig dataclass.
"""

from __future__ import annotations

import csv
import dataclasses
import json
import os
import random
from dataclasses import dataclass
from datetime import date

from src.evolution.regime_fitness import compute_regime_fitness
from src.regime.episodes import parse_history
from src.regime.replay import HistoryRow, ReplaySession, replay
from src.regime.state_machine import RegimeConfig
from src.utils.fileio import open_shared_text

REGIME_GENE_BOUNDS: dict[str, tuple[float, float]] = {
    "adx_enter": (18.0, 32.0),
    "adx_strong": (25.0, 40.0),
    "confirm_sessions": (1, 3),
}

PROPOSALS_DIR = os.path.join("data", "regime", "proposals")
ROLLING_WINDOW_SESSIONS = 60
MIN_HISTORY_SESSIONS = 10
MIN_FITNESS_THRESHOLD = 0.3
POPULATION_SIZE = 8
MUTATION_STD_RATIO = 0.15
NUM_GENERATIONS = 5

# The non-gene RegimeConfig fields RegimeStateMachine.step reads. They
# are recorded in the proposal so its score can be reproduced.
_FIXED_FIELDS = (
    "adx_exit", "max_flips", "flip_window", "pause_sessions",
    "vote_quorum_up", "vote_quorum_down", "pause_freezes_exits",
    "exits_count_as_flips", "transitional_resets_streak",
)


@dataclass
class RegimeCandidate:
    adx_enter: float
    adx_strong: float
    confirm_sessions: int
    fitness: float = 0.0


@dataclass
class ScoredSession:
    """One assessed NIGHT row and the P&L recorded for that session."""
    row: HistoryRow
    pnl: float | None = None
    trades: int = 0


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


def mutate(parent: RegimeCandidate, rng=random) -> RegimeCandidate:
    """Create a mutated child from a parent candidate.

    ADX genes are rounded to the 0.1 precision the history records, so
    the values scored are the values proposed.
    """
    adx_enter = round(parent.adx_enter + rng.gauss(0, parent.adx_enter * MUTATION_STD_RATIO), 1)
    adx_strong = round(parent.adx_strong + rng.gauss(0, parent.adx_strong * MUTATION_STD_RATIO), 1)
    cs_delta = rng.choice([-1, 0, 0, 1])
    confirm_sessions = parent.confirm_sessions + cs_delta
    child = RegimeCandidate(
        adx_enter=adx_enter,
        adx_strong=adx_strong,
        confirm_sessions=confirm_sessions,
    )
    child = clamp_genes(child)
    child.adx_strong = round(child.adx_strong, 1)  # enter + 1.0 float noise
    return child


def load_history(history_path: str) -> list[ScoredSession]:
    """Assessed NIGHT rows of a ``regime_history.csv`` with their P&L.

    Rows come from the replay script's ``load_rows``. P&L is joined by
    (date, session) through ``parse_history``, which merges the separate
    result row a mid-session stop leaves before the catch-up
    classification. A missing file gives no rows.
    """
    if not history_path or not os.path.isfile(history_path):
        return []
    from scripts.replay_regime_rules import load_rows

    rows = load_rows(history_path, "NIGHT")
    with open_shared_text(history_path, encoding="utf-8-sig", newline="") as f:
        recorded = {(s.date, s.slot): s for s in parse_history(list(csv.reader(f)))}
    history = []
    for row in rows:
        rec = recorded.get((row.date, "NIGHT"))
        history.append(ScoredSession(
            row=row,
            pnl=rec.pnl if rec else None,
            trades=(rec.trades or 0) if rec else 0,
        ))
    return history


def _genes(candidate: RegimeCandidate) -> dict:
    return {
        "adx_enter": float(candidate.adx_enter),
        "adx_strong": float(candidate.adx_strong),
        "confirm_sessions": int(candidate.confirm_sessions),
    }


def candidate_config(candidate: RegimeCandidate,
                     base_cfg: RegimeConfig | None = None) -> RegimeConfig:
    """The RegimeConfig a candidate is replayed under.

    The candidate's genes are set last, on top of *base_cfg* (default:
    the RegimeConfig defaults), so no loader default, settings value or
    evolved-params overlay in that base can shadow them. This function
    reads no file itself.
    """
    return dataclasses.replace(base_cfg or RegimeConfig(), **_genes(candidate))


def replay_candidate(candidate: RegimeCandidate, history: list[ScoredSession],
                     base_cfg: RegimeConfig | None = None) -> list[ReplaySession]:
    """Replay the history through the live state machine from a fresh state."""
    return replay([s.row for s in history], candidate_config(candidate, base_cfg))


def _traded(session: ScoredSession) -> bool:
    return session.pnl is not None and session.trades > 0


def evaluate_candidate(candidate: RegimeCandidate, history: list[ScoredSession],
                       base_cfg: RegimeConfig | None = None) -> float:
    """Score a candidate's replayed labels against the recorded P&L.

    The whole history is replayed so the state is warm; the last
    ``ROLLING_WINDOW_SESSIONS`` sessions are scored. Each replayed
    effective label is paired with the same session's P&L in the shape
    ``compute_regime_fitness`` reads. A session without trades is
    skipped, as that function skips a report without trades.
    """
    if not history:
        return 0.0
    sessions = replay_candidate(candidate, history, base_cfg)
    scored = [
        {
            "regime_switching": {"effective_regime": replayed.effective},
            "trades": [{"pnl": rec.pnl}] if _traded(rec) else [],
        }
        for replayed, rec in zip(sessions, history)
    ]
    return compute_regime_fitness(scored[-ROLLING_WINDOW_SESSIONS:])


def run_regime_evolution(
    history_path: str = "",
    base_dir: str = "",
    seed: RegimeCandidate | None = None,
    base_cfg: RegimeConfig | None = None,
) -> RegimeCandidate | None:
    """Run the regime threshold search over one ``regime_history.csv``.

    Returns the best candidate if it clears the fitness threshold,
    otherwise None. On success writes one proposal file under
    ``<base_dir>/data/regime/proposals/``. The search is seeded from the
    last history date, so the same inputs give the same proposal.
    """
    history = load_history(history_path)
    if len(history) < MIN_HISTORY_SESSIONS:
        return None
    try:
        # The date names the file, so it must be a plain ISO date.
        proposal_date = date.fromisoformat(history[-1].row.date).isoformat()
    except ValueError:
        return None
    rng = random.Random(proposal_date)

    if seed is None:
        seed = RegimeCandidate(**_genes(base_cfg or RegimeConfig()))
    seed = dataclasses.replace(seed)
    seed.fitness = evaluate_candidate(seed, history, base_cfg)

    population = [seed]
    for _ in range(POPULATION_SIZE - 1):
        child = mutate(seed, rng)
        child.fitness = evaluate_candidate(child, history, base_cfg)
        population.append(child)

    for _gen in range(NUM_GENERATIONS):
        population.sort(key=lambda c: c.fitness, reverse=True)
        survivors = population[:max(2, POPULATION_SIZE // 2)]
        children = []
        while len(children) < POPULATION_SIZE - len(survivors):
            parent = rng.choice(survivors)
            child = mutate(parent, rng)
            child.fitness = evaluate_candidate(child, history, base_cfg)
            children.append(child)
        population = survivors + children

    population.sort(key=lambda c: c.fitness, reverse=True)
    best = population[0]

    if best.fitness < MIN_FITNESS_THRESHOLD:
        return None

    source = os.path.basename(os.path.dirname(os.path.abspath(history_path)))
    window = history[-ROLLING_WINDOW_SESSIONS:]
    cfg = candidate_config(best, base_cfg)
    _write_proposal({
        "proposal": True,
        "date": proposal_date,
        "source": source,
        **_genes(best),
        "fitness_score": round(best.fitness, 4),
        "baseline": {**_genes(seed), "fitness_score": round(seed.fitness, 4)},
        "fixed_config": {name: getattr(cfg, name) for name in _FIXED_FIELDS},
        "window": {
            "first_date": window[0].row.date,
            "last_date": window[-1].row.date,
            "sessions": len(window),
            "traded_sessions": sum(1 for s in window if _traded(s)),
        },
    }, base_dir)
    return best


def _write_proposal(data: dict, base_dir: str = "") -> None:
    folder = os.path.join(base_dir, PROPOSALS_DIR)
    os.makedirs(folder, exist_ok=True)
    path = os.path.join(folder, f"{data['date']}_{data['source']}_regime_proposal.json")
    with open(path, "w", encoding="utf-8") as f:
        json.dump(data, f, indent=2)
        f.write("\n")
