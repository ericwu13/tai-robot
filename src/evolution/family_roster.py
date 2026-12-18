"""Phase 3 Family Roster Re-Score, Trade Attribution, Correlation & N4 Shadow Allocator.

Deterministic, zero-LLM quantitative layer (TradingAgents Stage 1):
1. Classifies every candidate/live strategy into a canonical strategy family
   (``pullback_long``, ``breakout_short``, ``breakout_long``, ``mtf_trend``,
   ``mean_reversion``, ``other``).
2. Re-scores the entire roster on the same bars with cost-aware ``next_open``
   and ``stop_first`` semantics (honest P0 backtesting).
3. Computes per-strategy ``exit_tag`` attribution (SL vs TP vs TrailingStop vs
   force_close) and ``DAY`` (08:45-13:45) vs ``NIGHT`` (15:00-05:00) session P&L.
4. Computes pairwise daily return Pearson correlation matrix across the fleet
   to detect redundant strategies (e.g., two pullback-long bots with r > 0.7).
5. Implements the owner-approved **N4 Family Shadow Allocator** (60 trading-day
   lookback, weight ∝ max(0, trailing_family_pnl), equal within family, rounded
   to 0-2 lots per family — **paper shadow only**).
6. Renders a structured **Market & Family Brief** fed directly into the
   ``deep_think`` Strategy Architect LLM.
"""

from __future__ import annotations

import math
from collections import defaultdict
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from ..backtest.metrics import calculate_metrics
from .paper_gate import evolution_backtest_result


def classify_strategy_family(
    cls_or_name: Any,
    explicit_family: str | None = None,
) -> str:
    """Assign a strategy class or name to a canonical strategy family.

    An explicit non-empty ``explicit_family`` (e.g. from ``portfolio.yaml``)
    always wins over string heuristics.
    """
    if explicit_family and str(explicit_family).strip():
        return str(explicit_family).strip().lower()
    name = (
        cls_or_name if isinstance(cls_or_name, str)
        else getattr(cls_or_name, "display_name", "") or getattr(cls_or_name, "__name__", str(cls_or_name))
    ).lower()
    # Mean-reversion short (e.g., BbandSmaShortV3: BB midline rejection short)
    if "short" in name and (
        "mean" in name or "reversion" in name or "midline" in name
        or ("bband" in name and "sma" in name and "breakout" not in name)
    ):
        return "mean_reversion_short"
    if "short" in name and ("bollinger" in name or "bb" in name or "breakout" in name or "donchian" in name):
        return "breakout_short"
    if "short" in name:
        return "short_other"
    if "pullback" in name or "dep" in name or "dynamicexit" in name:
        return "pullback_long"
    if "mtf" in name or "macd" in name:
        return "mtf_trend"
    # Bidirectional Bollinger breakout (neither LongOnly nor ShortOnly)
    if ("bollinger" in name or "bb" in name) and "breakout" in name and "long" not in name:
        return "breakout_both"
    if "donchian" in name or "breakout" in name or "bollinger" in name or "bb" in name:
        return "breakout_long"
    if "rsi" in name or "mean" in name or "reversion" in name or "midline" in name:
        return "mean_reversion"
    return "other"


def _session_bucket(dt_str: str) -> str:
    """Return 'DAY' (08:45-13:45 TPE) or 'NIGHT' (15:00-05:00 TPE) from trade timestamp."""
    if not dt_str or len(dt_str) < 16:
        return "UNKNOWN"
    try:
        hh = int(dt_str[11:13])
        mm = int(dt_str[14:16])
    except ValueError:
        return "UNKNOWN"
    hhmm = hh * 100 + mm
    if 845 <= hhmm <= 1345:
        return "DAY"
    return "NIGHT"


def attribute_trades(trades: list) -> dict[str, Any]:
    """Break down trade P&L by ``exit_tag`` and ``DAY`` / ``NIGHT`` session."""
    by_exit_tag: dict[str, dict[str, float]] = {}
    by_session: dict[str, dict[str, float]] = {}

    for t in trades:
        tag = str(getattr(t, "exit_tag", "") or "untagged").strip() or "untagged"
        pnl = float(getattr(t, "pnl", 0) or 0)
        e_row = by_exit_tag.setdefault(tag, {"count": 0, "pnl": 0.0, "wins": 0})
        e_row["count"] += 1
        e_row["pnl"] += pnl
        if pnl > 0:
            e_row["wins"] += 1

        sess = _session_bucket(str(getattr(t, "entry_dt", "") or ""))
        s_row = by_session.setdefault(sess, {"count": 0, "pnl": 0.0, "wins": 0})
        s_row["count"] += 1
        s_row["pnl"] += pnl
        if pnl > 0:
            s_row["wins"] += 1

    return {"by_exit_tag": by_exit_tag, "by_session": by_session}


def daily_pnl_series(trades: list) -> dict[str, float]:
    """Aggregate realized trade P&L by exit calendar date (YYYY-MM-DD)."""
    daily: dict[str, float] = defaultdict(float)
    for t in trades:
        dt_s = str(getattr(t, "exit_dt", "") or getattr(t, "entry_dt", "") or "")
        day = dt_s[:10]
        if len(day) == 10 and day[4] == "-":
            daily[day] += float(getattr(t, "pnl", 0) or 0)
    return dict(daily)


def pearson_corr(xs: list[float], ys: list[float]) -> float | None:
    """Pure-Python Pearson correlation (None if < 3 points or zero variance)."""
    n = min(len(xs), len(ys))
    if n < 3:
        return None
    mx = sum(xs[:n]) / n
    my = sum(ys[:n]) / n
    num = sum((xs[i] - mx) * (ys[i] - my) for i in range(n))
    dx = math.sqrt(sum((xs[i] - mx) ** 2 for i in range(n)))
    dy = math.sqrt(sum((ys[i] - my) ** 2 for i in range(n)))
    if dx <= 0.0 or dy <= 0.0:
        return None
    return max(-1.0, min(1.0, num / (dx * dy)))


def pairwise_correlation_matrix(
    series_by_name: dict[str, dict[str, float]],
) -> dict[str, dict[str, float | None]]:
    """Compute pairwise daily P&L Pearson correlation on the union of trading days."""
    names = sorted(series_by_name.keys())
    all_days = sorted({d for s in series_by_name.values() for d in s.keys()})
    matrix: dict[str, dict[str, float | None]] = {a: {} for a in names}
    if len(all_days) < 3:
        for a in names:
            for b in names:
                matrix[a][b] = 1.0 if a == b else None
        return matrix

    vecs = {name: [series_by_name[name].get(d, 0.0) for d in all_days] for name in names}
    for i, a in enumerate(names):
        matrix[a][a] = 1.0
        for b in names[i + 1 :]:
            r = pearson_corr(vecs[a], vecs[b])
            rounded = round(r, 4) if r is not None else None
            matrix[a][b] = rounded
            matrix[b][a] = rounded
    return matrix


@dataclass
class StrategyRosterEntry:
    name: str
    family: str
    total_trades: int
    total_pnl: float
    trailing_pnl: float
    profit_factor: float
    win_rate_pct: float
    max_drawdown_pct: float
    sharpe_ratio: float
    attribution: dict[str, Any] = field(default_factory=dict)
    daily_pnl: dict[str, float] = field(default_factory=dict)
    trades: list = field(default_factory=list, repr=False)
    error: str = ""


@dataclass
class FamilyShadowAllocation:
    """N4 paper-shadow family sizing recommendation (0-2 lots per family)."""

    family: str
    members: list[str]
    trailing_pnl: float
    raw_weight: float
    recommended_lots: int        # 0, 1, or 2 (paper shadow only)
    per_member_lots: dict[str, float]


@dataclass
class FamilyRosterReport:
    as_of_date: str
    lookback_days: int
    entries: list[StrategyRosterEntry]
    family_allocations: list[FamilyShadowAllocation]
    correlations: dict[str, dict[str, float | None]]
    shadow_only: bool = True

    def max_correlation_with(self, candidate_daily: dict[str, float]) -> tuple[str, float | None]:
        """Return (most_correlated_member_name, max_r) against existing roster."""
        if not candidate_daily or not self.entries:
            return "", None
        best_name = ""
        best_r: float | None = None
        for entry in self.entries:
            if not entry.daily_pnl:
                continue
            all_days = sorted(set(candidate_daily.keys()) | set(entry.daily_pnl.keys()))
            if len(all_days) < 3:
                continue
            r = pearson_corr(
                [candidate_daily.get(d, 0.0) for d in all_days],
                [entry.daily_pnl.get(d, 0.0) for d in all_days],
            )
            if r is not None and (best_r is None or r > best_r):
                best_r = round(r, 4)
                best_name = entry.name
        return best_name, best_r

    def to_dict(self) -> dict[str, Any]:
        return {
            "as_of_date": self.as_of_date,
            "lookback_days": self.lookback_days,
            "shadow_only": self.shadow_only,
            "entries": [
                {
                    "name": e.name,
                    "family": e.family,
                    "total_trades": e.total_trades,
                    "total_pnl": round(e.total_pnl, 2),
                    "trailing_pnl": round(e.trailing_pnl, 2),
                    "profit_factor": round(e.profit_factor, 3),
                    "win_rate_pct": round(e.win_rate_pct, 2),
                    "max_drawdown_pct": round(e.max_drawdown_pct, 2),
                    "sharpe_ratio": round(e.sharpe_ratio, 3),
                    "attribution": e.attribution,
                    "error": e.error,
                }
                for e in self.entries
            ],
            "family_allocations": [
                {
                    "family": a.family,
                    "members": a.members,
                    "trailing_pnl": round(a.trailing_pnl, 2),
                    "raw_weight": round(a.raw_weight, 4),
                    "recommended_lots": a.recommended_lots,
                    "per_member_lots": a.per_member_lots,
                }
                for a in self.family_allocations
            ],
            "correlations": self.correlations,
        }


def compute_n4_shadow_allocations(
    entries: list[StrategyRosterEntry],
    *,
    max_lots_per_family: int = 2,
) -> list[FamilyShadowAllocation]:
    """N4 owner-adopted rule: weight ∝ max(0, trailing 60d family P&L), 0-2 lots."""
    by_family: dict[str, list[StrategyRosterEntry]] = defaultdict(list)
    for e in entries:
        if not e.error:
            by_family[e.family].append(e)

    if not by_family:
        return []

    fam_pnls = {fam: sum(m.trailing_pnl for m in members) for fam, members in by_family.items()}
    pos_total = sum(max(0.0, p) for p in fam_pnls.values())
    n_fams = len(by_family)
    # Total shadow lot budget equals n_fams (same average 1 lot/family as equal weight)
    budget = float(n_fams)

    allocs: list[FamilyShadowAllocation] = []
    for fam in sorted(by_family.keys()):
        members = by_family[fam]
        tpnl = fam_pnls[fam]
        if pos_total <= 0.0 or tpnl <= 0.0:
            raw_w = 0.0
            lots = 0
        else:
            raw_w = tpnl / pos_total
            lots = max(0, min(int(max_lots_per_family), int(round(raw_w * budget))))
            if lots == 0 and raw_w >= 0.15:
                lots = 1
        per_m = (
            {m.name: round(lots / len(members), 3) for m in members}
            if members
            else {}
        )
        allocs.append(
            FamilyShadowAllocation(
                family=fam,
                members=[m.name for m in members],
                trailing_pnl=tpnl,
                raw_weight=raw_w,
                recommended_lots=lots,
                per_member_lots=per_m,
            )
        )
    return allocs


def score_family_roster(
    strategies: dict[str, type],
    bars: list,
    *,
    point_value: int = 10,
    cost_per_rt_twd: float | None = None,
    lookback_days: int = 60,
    capital_base: float = 100_000.0,
    family_overrides: dict[str, str] | None = None,
    param_overrides_by_name: dict[str, dict] | None = None,
) -> FamilyRosterReport:
    """Re-score every strategy through the evolution fill model."""
    del cost_per_rt_twd  # cost follows evolution.fill_model
    as_of_dt = bars[-1].dt if bars else datetime.now()
    as_of_date = as_of_dt.strftime("%Y-%m-%d")
    lookback_cutoff = (as_of_dt - timedelta(days=max(1, int(lookback_days)))).strftime("%Y-%m-%d")
    overrides = family_overrides or {}
    param_map = param_overrides_by_name or {}

    entries: list[StrategyRosterEntry] = []
    for name, cls in sorted(strategies.items()):
        fam = classify_strategy_family(name or cls, explicit_family=overrides.get(name))
        try:
            res = evolution_backtest_result(
                cls,
                bars,
                point_value,
                param_overrides=param_map.get(name),
                capital_base=int(capital_base),
            )
            m = calculate_metrics(res.trades, res.equity_curve, initial_balance=capital_base)
            d_pnl = daily_pnl_series(res.trades)
            trailing = sum(v for d, v in d_pnl.items() if d >= lookback_cutoff)
            entries.append(
                StrategyRosterEntry(
                    name=name,
                    family=fam,
                    total_trades=m.total_trades,
                    total_pnl=float(m.total_pnl),
                    trailing_pnl=float(trailing),
                    profit_factor=float(m.profit_factor),
                    # calculate_metrics().win_rate is a 0..1 fraction; render as 0..100%.
                    win_rate_pct=float(m.win_rate) * 100.0,
                    max_drawdown_pct=float(m.max_drawdown_pct),
                    sharpe_ratio=float(m.sharpe_ratio),
                    attribution=attribute_trades(res.trades),
                    daily_pnl=d_pnl,
                    trades=list(res.trades),
                )
            )
        except Exception as exc:
            entries.append(
                StrategyRosterEntry(
                    name=name,
                    family=fam,
                    total_trades=0,
                    total_pnl=0.0,
                    trailing_pnl=0.0,
                    profit_factor=0.0,
                    win_rate_pct=0.0,
                    max_drawdown_pct=0.0,
                    sharpe_ratio=0.0,
                    error=f"{type(exc).__name__}: {exc}",
                )
            )

    corrs = pairwise_correlation_matrix({e.name: e.daily_pnl for e in entries if not e.error})
    allocs = compute_n4_shadow_allocations(entries)
    return FamilyRosterReport(
        as_of_date=as_of_date,
        lookback_days=int(lookback_days),
        entries=entries,
        family_allocations=allocs,
        correlations=corrs,
        shadow_only=True,
    )


def build_market_family_brief(
    roster: FamilyRosterReport,
    *,
    regime_history_rows: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    memory_md: str = "",
) -> str:
    """Build deterministic Stage-1 Market & Family Brief for the Strategy Architect."""
    lines = [
        f"# Market & Family Quantitative Brief (as of {roster.as_of_date})",
        "",
        f"## 1. Strategy Family Roster (next_open, cost-adjusted, {roster.lookback_days}d trailing)",
    ]
    for e in roster.entries:
        if e.error:
            lines.append(f"- {e.name} [{e.family}]: ERROR ({e.error})")
            continue
        sess = e.attribution.get("by_session") or {}
        day_p = sess.get("DAY", {}).get("pnl", 0.0)
        ngt_p = sess.get("NIGHT", {}).get("pnl", 0.0)
        exits = e.attribution.get("by_exit_tag") or {}
        top_exits = ", ".join(
            f"{k}:{int(v['count'])}({v['pnl']:+,.0f})"
            for k, v in sorted(exits.items(), key=lambda kv: -kv[1]["count"])[:4]
        )
        lines.append(
            f"- {e.name} [{e.family}]: trades={e.total_trades}, total={e.total_pnl:+,.0f}, "
            f"trail{roster.lookback_days}d={e.trailing_pnl:+,.0f}, PF={e.profit_factor:.2f}, "
            f"WR={e.win_rate_pct:.1f}%, MaxDD={e.max_drawdown_pct:.1f}%, Sharpe={e.sharpe_ratio:.2f} | "
            f"DAY={day_p:+,.0f} NIGHT={ngt_p:+,.0f} | exits=[{top_exits}]"
        )

    lines.extend(["", "## 2. N4 Family Shadow Allocation (Paper Shadow Only, 0-2 lots)"])
    if not roster.family_allocations:
        lines.append("- (none)")
    else:
        for a in roster.family_allocations:
            lines.append(
                f"- {a.family}: trail_pnl={a.trailing_pnl:+,.0f}, weight={a.raw_weight:.2f}, "
                f"shadow_lots={a.recommended_lots} (members={', '.join(a.members)})"
            )

    # Highlight redundant high-correlation pairs (r >= 0.50)
    high_corr: list[str] = []
    names = sorted(roster.correlations.keys())
    for i, a in enumerate(names):
        for b in names[i + 1 :]:
            r = roster.correlations[a].get(b)
            if r is not None and r >= 0.50:
                high_corr.append(f"- {a} <-> {b}: r={r:+.2f} (HIGH REDUNDANCY)")
    if high_corr:
        lines.extend(["", "## 3. Fleet Redundancy Warnings (Pairwise Daily PnL r >= 0.50)"] + high_corr)

    # Surface structural portfolio gaps so new_family proposals fill true holes
    present_fams = {e.family for e in roster.entries if not e.error}
    gaps: list[str] = []
    if "mean_reversion_short" in present_fams and "mean_reversion" not in present_fams:
        gaps.append("- Missing `mean_reversion` (long-side 60m mean reversion to pair with `mean_reversion_short`)")
    if "breakout_long" not in present_fams and "breakout_both" not in present_fams:
        gaps.append("- Missing `breakout_long` / `breakout_both`")
    if "breakout_short" not in present_fams and "breakout_both" not in present_fams:
        gaps.append("- Missing `breakout_short` / `breakout_both`")
    if "mtf_trend" not in present_fams:
        gaps.append("- Missing `mtf_trend` (multi-timeframe trend filter)")
    if gaps:
        lines.extend(["", "## 3b. Portfolio Family Gaps (Priority Targets for New Uncorrelated Families)"] + gaps)

    if regime_history_rows:
        recent = list(regime_history_rows)[-10:]
        counts: dict[str, int] = defaultdict(int)
        for row in recent:
            reg = str(row.get("regime") or row.get("state") or "unknown")
            counts[reg] += 1
        dist = ", ".join(f"{k}={v}" for k, v in sorted(counts.items()))
        lines.extend(["", f"## 4. Recent Regime Distribution (last {len(recent)} sessions): {dist}"])

    if memory_md:
        lines.extend(["", "## 5. Evolution Forward Memory", memory_md.strip()])

    lines.append("")
    return "\n".join(lines)
