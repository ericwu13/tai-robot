"""Deterministic Session Gene evaluator (DAY / NIGHT / BOTH) — zero LLM.

Because ``PortfolioCoordinator`` supports per-sleeve ``allowed_sessions`` in
``portfolio.yaml`` and intraday futures strategies flatten at session close,
filtering realized backtest trades by entry session bucket (``DAY`` 08:45-13:45
TPE vs ``NIGHT`` 15:00-05:00 TPE) lets evolution evaluate whether a sleeve should
trade ``BOTH``, ``DAY`` only, or ``NIGHT`` only without touching strategy code.

Walk-forward discipline (recommend-only):
1. Splits chronologically into DESIGN window and untouched N1 HOLDOUT (default
   56 days).
2. Evaluates ``BOTH``, ``DAY``, and ``NIGHT`` on DESIGN (PF, PnL, WR, MaxDD)
   and across non-overlapping 14-day design folds.
3. Recommends restricting to ``DAY`` or ``NIGHT`` only when ALL hold:
   - Candidate has at least ``min_design_trades`` (default 15) in DESIGN.
   - Candidate beats ``BOTH`` on DESIGN total PnL (``design_delta > 0``) AND
     DESIGN PF >= ``BOTH`` PF AND DESIGN PF >= 1.10.
   - Candidate wins at least ``min_fold_majority`` (60%) of divergent design folds.
   - Untouched N1 HOLDOUT: candidate holdout PnL > 0 AND >= ``BOTH`` holdout PnL
     (N6 absolute floor on holdout — never recommend a restriction that hurts
     out-of-sample).
"""

from __future__ import annotations

import math
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..backtest.metrics import calculate_metrics
from .family_roster import _session_bucket
from .paper_gate import DEFAULT_RESEARCH_HOLDOUT_DAYS, _trade_dt

SESSION_MODES: dict[str, tuple[str, ...]] = {
    "BOTH": ("DAY", "NIGHT"),
    "DAY": ("DAY",),
    "NIGHT": ("NIGHT",),
}


@dataclass(frozen=True)
class SessionModeStats:
    mode: str
    allowed_sessions: tuple[str, ...]
    design_trades: int
    design_pnl: float
    design_pf: float
    design_wr_pct: float
    design_dd_pct: float
    holdout_trades: int
    holdout_pnl: float
    holdout_pf: float
    holdout_wr_pct: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "mode": self.mode,
            "allowed_sessions": list(self.allowed_sessions),
            "design_trades": self.design_trades,
            "design_pnl": round(self.design_pnl, 2),
            "design_pf": round(self.design_pf, 3) if math.isfinite(self.design_pf) else "inf",
            "design_wr_pct": round(self.design_wr_pct, 1),
            "design_dd_pct": round(self.design_dd_pct, 2),
            "holdout_trades": self.holdout_trades,
            "holdout_pnl": round(self.holdout_pnl, 2),
            "holdout_pf": round(self.holdout_pf, 3) if math.isfinite(self.holdout_pf) else "inf",
            "holdout_wr_pct": round(self.holdout_wr_pct, 1),
        }


@dataclass(frozen=True)
class SessionGeneResult:
    sleeve_id: str
    current_mode: str
    recommended_mode: str
    recommended_sessions: tuple[str, ...]
    changed: bool
    reason: str
    design_delta: float
    holdout_delta: float
    fold_wins: int
    fold_divergent: int
    stats_by_mode: dict[str, SessionModeStats] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "sleeve_id": self.sleeve_id,
            "current_mode": self.current_mode,
            "recommended_mode": self.recommended_mode,
            "recommended_sessions": list(self.recommended_sessions),
            "changed": self.changed,
            "reason": self.reason,
            "design_delta": round(self.design_delta, 2),
            "holdout_delta": round(self.holdout_delta, 2),
            "fold_wins": self.fold_wins,
            "fold_divergent": self.fold_divergent,
            "stats_by_mode": {k: v.to_dict() for k, v in self.stats_by_mode.items()},
        }


@dataclass
class FleetSessionGeneReport:
    as_of_date: str
    holdout_days: int
    results: list[SessionGeneResult]
    recommend_only: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_date": self.as_of_date,
            "holdout_days": self.holdout_days,
            "recommend_only": self.recommend_only,
            "recommendations": [r.to_dict() for r in self.results if r.changed],
            "all_sleeves": [r.to_dict() for r in self.results],
        }


def _normalize_mode(sessions: tuple[str, ...] | list[str] | None) -> str:
    norm = {str(s).strip().upper() for s in (sessions or ()) if str(s).strip()}
    if norm == {"DAY"}:
        return "DAY"
    if norm == {"NIGHT"}:
        return "NIGHT"
    return "BOTH"


def _trade_session(trade: Any) -> str:
    entry_dt = str(getattr(trade, "entry_dt", "") or "")
    return _session_bucket(entry_dt)


def _metrics_for(trades: list, capital_base: int) -> tuple[int, float, float, float, float]:
    if not trades:
        return 0, 0.0, 0.0, 0.0, 0.0
    eq: list[int] = []
    cum = 0
    for t in trades:
        cum += int(getattr(t, "pnl", 0) or 0)
        eq.append(cum)
    base = int(capital_base) if int(capital_base or 0) > 0 else 100_000
    m = calculate_metrics(trades, eq, initial_balance=base)
    return (
        m.total_trades,
        float(m.total_pnl),
        float(m.profit_factor),
        float(m.win_rate) * 100.0,
        float(m.max_drawdown_pct),
    )


def _fold_win_ratio(
    base_trades: list,
    cand_trades: list,
    start_dt: datetime,
    end_dt: datetime,
    fold_days: int,
) -> tuple[int, int]:
    """Return ``(wins, divergent_folds)`` of candidate over baseline on design folds."""
    step = timedelta(days=max(1, int(fold_days)))
    wins = 0
    divergent = 0
    cur = start_dt
    while cur < end_dt:
        nxt = min(end_dt, cur + step)
        b_pnl = 0.0
        c_pnl = 0.0
        for t in base_trades:
            dt = _trade_dt(t)
            if dt is not None and cur <= dt < nxt:
                b_pnl += float(getattr(t, "pnl", 0) or 0)
        for t in cand_trades:
            dt = _trade_dt(t)
            if dt is not None and cur <= dt < nxt:
                c_pnl += float(getattr(t, "pnl", 0) or 0)
        delta = c_pnl - b_pnl
        if abs(delta) > 1e-9:
            divergent += 1
            if delta > 0:
                wins += 1
        cur = nxt
    return wins, divergent


def evaluate_session_gene(
    sleeve_id: str,
    trades: list,
    *,
    as_of: datetime | None = None,
    holdout_days: int = DEFAULT_RESEARCH_HOLDOUT_DAYS,
    fold_days: int = 14,
    min_design_trades: int = 15,
    min_fold_majority: float = 0.60,
    min_design_pf: float = 1.10,
    capital_base: int = 100_000,
    current_sessions: tuple[str, ...] | list[str] = ("DAY", "NIGHT"),
) -> SessionGeneResult:
    """Evaluate BOTH vs DAY vs NIGHT walk-forward and return a recommend-only verdict."""
    cur_mode = _normalize_mode(current_sessions)
    dated: list[tuple[datetime, Any]] = []
    for t in trades or []:
        dt = _trade_dt(t)
        if dt is not None:
            dated.append((dt, t))
    dated.sort(key=lambda pair: pair[0])

    if not dated:
        return SessionGeneResult(
            sleeve_id=sleeve_id,
            current_mode=cur_mode,
            recommended_mode=cur_mode,
            recommended_sessions=SESSION_MODES[cur_mode],
            changed=False,
            reason="no dated trades",
            design_delta=0.0,
            holdout_delta=0.0,
            fold_wins=0,
            fold_divergent=0,
        )

    anchor = as_of or dated[-1][0]
    if anchor.tzinfo is not None and dated[0][0].tzinfo is None:
        anchor = anchor.replace(tzinfo=None)
    cutoff = anchor - timedelta(days=max(1, int(holdout_days)))
    design_all = [t for dt, t in dated if dt < cutoff]
    holdout_all = [t for dt, t in dated if dt >= cutoff]
    if not design_all:
        # Short history fallback: 70/30 chronological split
        split_idx = max(1, int(len(dated) * 0.70))
        design_all = [t for _, t in dated[:split_idx]]
        holdout_all = [t for _, t in dated[split_idx:]]
        cutoff = dated[split_idx][0] if split_idx < len(dated) else anchor

    design_start = _trade_dt(design_all[0]) or cutoff

    stats_by_mode: dict[str, SessionModeStats] = {}
    trades_by_mode_design: dict[str, list] = {}
    for mode, allowed in SESSION_MODES.items():
        allowed_set = set(allowed)
        d_tr = [t for t in design_all if _trade_session(t) in allowed_set]
        h_tr = [t for t in holdout_all if _trade_session(t) in allowed_set]
        trades_by_mode_design[mode] = d_tr
        dn, dpnl, dpf, dwr, ddd = _metrics_for(d_tr, capital_base)
        hn, hpnl, hpf, hwr, _ = _metrics_for(h_tr, capital_base)
        stats_by_mode[mode] = SessionModeStats(
            mode=mode,
            allowed_sessions=allowed,
            design_trades=dn,
            design_pnl=dpnl,
            design_pf=dpf,
            design_wr_pct=dwr,
            design_dd_pct=ddd,
            holdout_trades=hn,
            holdout_pnl=hpnl,
            holdout_pf=hpf,
            holdout_wr_pct=hwr,
        )

    base = stats_by_mode["BOTH"]
    best_mode = "BOTH"
    best_score = 0.0
    best_meta: tuple[float, float, int, int] = (0.0, 0.0, 0, 0)

    for mode in ("DAY", "NIGHT"):
        st = stats_by_mode[mode]
        if st.design_trades < int(min_design_trades):
            continue
        design_delta = st.design_pnl - base.design_pnl
        if design_delta <= 0.0:
            continue
        pf_ok = math.isinf(st.design_pf) or (
            st.design_pf >= min_design_pf
            and (not math.isinf(base.design_pf) and st.design_pf >= base.design_pf)
        )
        if not pf_ok:
            continue
        wins, div = _fold_win_ratio(
            trades_by_mode_design["BOTH"],
            trades_by_mode_design[mode],
            design_start,
            cutoff,
            fold_days,
        )
        if div < 2 or (wins / div) < float(min_fold_majority):
            continue
        # Untouched N1 holdout: N6 absolute floor (must be positive AND >= BOTH)
        holdout_delta = st.holdout_pnl - base.holdout_pnl
        if st.holdout_trades == 0 or st.holdout_pnl <= 0.0 or holdout_delta < 0.0:
            continue
        if design_delta > best_score:
            best_score = design_delta
            best_mode = mode
            best_meta = (design_delta, holdout_delta, wins, div)

    if best_mode != "BOTH":
        changed = best_mode != cur_mode
        dd, hd, wins, div = best_meta
        st = stats_by_mode[best_mode]
        reason = (
            f"recommend {best_mode} over BOTH: design Δ={dd:+,.0f} "
            f"(PF {base.design_pf:.2f}->{st.design_pf:.2f}, folds {wins}/{div}), "
            f"untouched {holdout_days}d holdout={st.holdout_pnl:+,.0f} (Δ={hd:+,.0f})"
        )
        return SessionGeneResult(
            sleeve_id=sleeve_id,
            current_mode=cur_mode,
            recommended_mode=best_mode,
            recommended_sessions=SESSION_MODES[best_mode],
            changed=changed,
            reason=reason,
            design_delta=dd,
            holdout_delta=hd,
            fold_wins=wins,
            fold_divergent=div,
            stats_by_mode=stats_by_mode,
        )

    # No DAY/NIGHT candidate cleared the gates. Keep the sleeve's current
    # sessions: recommending BOTH here would widen a restricted sleeve back
    # into the session that just failed the walk-forward gates.
    day_st = stats_by_mode["DAY"]
    ngt_st = stats_by_mode["NIGHT"]
    reason = (
        f"keep {cur_mode} (DAY design={day_st.design_pnl:+,.0f}/PF {day_st.design_pf:.2f}, "
        f"NIGHT design={ngt_st.design_pnl:+,.0f}/PF {ngt_st.design_pf:.2f}; "
        f"no single-session mode cleared design+fold+holdout gates)"
    )
    return SessionGeneResult(
        sleeve_id=sleeve_id,
        current_mode=cur_mode,
        recommended_mode=cur_mode,
        recommended_sessions=SESSION_MODES[cur_mode],
        changed=False,
        reason=reason,
        design_delta=0.0,
        holdout_delta=0.0,
        fold_wins=0,
        fold_divergent=0,
        stats_by_mode=stats_by_mode,
    )


def evaluate_fleet_session_genes(
    trades_by_sleeve: dict[str, list],
    *,
    current_sessions_by_sleeve: dict[str, tuple[str, ...] | list[str]] | None = None,
    as_of: datetime | None = None,
    holdout_days: int = DEFAULT_RESEARCH_HOLDOUT_DAYS,
    fold_days: int = 14,
    min_design_trades: int = 15,
    capital_base: int = 100_000,
) -> FleetSessionGeneReport:
    """Evaluate Session Gene across every sleeve in a fleet (zero LLM)."""
    cur_map = current_sessions_by_sleeve or {}
    results = [
        evaluate_session_gene(
            sleeve_id,
            trades,
            as_of=as_of,
            holdout_days=holdout_days,
            fold_days=fold_days,
            min_design_trades=min_design_trades,
            capital_base=capital_base,
            current_sessions=cur_map.get(sleeve_id, ("DAY", "NIGHT")),
        )
        for sleeve_id, trades in sorted(trades_by_sleeve.items())
    ]
    as_of_str = (as_of or datetime.now()).strftime("%Y-%m-%d")
    return FleetSessionGeneReport(
        as_of_date=as_of_str,
        holdout_days=int(holdout_days),
        results=results,
        recommend_only=True,
    )


def format_session_gene_summary(report: FleetSessionGeneReport) -> str:
    """Compact digest for logs, briefs, and Discord (recommend-only)."""
    recs = [r for r in report.results if r.changed]
    if not recs:
        return (
            f"🕒 Session Gene ({report.holdout_days}d holdout): "
            f"0/{len(report.results)} sleeves recommend session change (all keep current)"
        )
    lines = [
        f"🕒 Session Gene Recommendations ({report.holdout_days}d holdout, recommend-only):"
    ]
    for r in recs:
        lines.append(
            f"- {r.sleeve_id}: {r.current_mode} → {r.recommended_mode} "
            f"(design Δ={r.design_delta:+,.0f}, holdout Δ={r.holdout_delta:+,.0f}, "
            f"folds {r.fold_wins}/{r.fold_divergent})"
        )
    return "\n".join(lines)
