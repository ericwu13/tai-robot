"""Data models for the single-SKCOM PortfolioCoordinator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Mode B default regime multipliers by strategy family (from src.evolution.family_roster).
# Fractional weights (0.5, 1.5) aggregate cleanly across sleeves before rounding to
# integer net lots — making half-sizing real instead of rounding every isolated bot to 1.
DEFAULT_REGIME_MULTIPLIERS: dict[str, dict[str, float]] = {
    "trending-up": {
        "pullback_long": 1.0,
        "breakout_long": 1.0,
        "mtf_trend": 1.0,
        "breakout_short": 0.0,
        "short_other": 0.0,
        "mean_reversion": 0.5,
        "other": 1.0,
    },
    "trending-down": {
        "pullback_long": 0.0,
        "breakout_long": 0.0,
        "mtf_trend": 0.0,
        "breakout_short": 1.5,
        "short_other": 1.0,
        "mean_reversion": 0.5,
        "other": 0.5,
    },
    "range-bound": {
        "pullback_long": 0.5,
        "breakout_long": 0.5,
        "mtf_trend": 0.5,
        "breakout_short": 0.5,
        "short_other": 0.5,
        "mean_reversion": 1.0,
        "other": 0.5,
    },
    "transitional": {
        "pullback_long": 1.0,
        "breakout_long": 1.0,
        "mtf_trend": 1.0,
        "breakout_short": 1.0,
        "short_other": 1.0,
        "mean_reversion": 1.0,
        "other": 1.0,
    },
}


@dataclass
class SleeveSpec:
    """Configuration for one virtual strategy sleeve inside the coordinator."""

    sleeve_id: str
    strategy_name: str
    symbol: str = "TMF00"
    family: str = ""                 # auto-inferred via classify_strategy_family if empty
    enabled: bool = True
    execution_mode: str = "paper"    # "paper" | "real"
    role: str = "static"             # "static" | "regime_sleeve"
    base_weight: float = 1.0         # fractional lot weight (e.g. 0.5, 1.0, 1.5)
    max_lots: int = 1                # per-sleeve lot cap
    respect_regime_overlay: bool = True
    bot_dir: str = ""                # defaults to <log_dir>/<symbol>_<sleeve_id>
    strategy_kwargs: dict[str, Any] = field(default_factory=dict)
    # Optional regime-sleeve legs (only used when role == "regime_sleeve")
    long_strategy: str = ""
    short_strategy: str = ""


@dataclass
class PortfolioRiskConfig:
    """Account-wide risk & netting rules enforced by PortfolioCoordinator."""

    symbol: str = "TMF00"
    point_value: int = 10
    max_net_lots: int = 3
    max_gross_lots: int = 6
    max_same_strategy_lots: int = 1
    daily_loss_limit_ntd: int = 20_000
    enable_regime_overlay: bool = True
    regime_multipliers: dict[str, dict[str, float]] = field(
        default_factory=lambda: {
            k: dict(v) for k, v in DEFAULT_REGIME_MULTIPLIERS.items()
        }
    )
    enable_n4_weights: bool = False
    enable_streaming_risk_gate: bool = True
    rounding_mode: str = "half_away_from_zero"  # half_away_from_zero | truncate
    cost_per_rt_twd: float = 70.0


@dataclass
class PortfolioOverlayState:
    """Current live portfolio-level Regime + Streaming + Calendar + N4 overlay."""

    regime: str = "transitional"      # trending-up | trending-down | range-bound | transitional
    regime_source: str = "init"
    regime_updated_at: str = ""
    risk_off_direction: str = ""      # "" | "bearish" | "bullish" | "both"
    risk_off_reason: str = ""
    risk_off_source: str = ""
    calendar_sit_out: bool = False
    calendar_event_name: str = ""
    n4_family_multipliers: dict[str, float] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "regime_source": self.regime_source,
            "regime_updated_at": self.regime_updated_at,
            "risk_off_direction": self.risk_off_direction,
            "risk_off_reason": self.risk_off_reason,
            "risk_off_source": self.risk_off_source,
            "calendar_sit_out": self.calendar_sit_out,
            "calendar_event_name": self.calendar_event_name,
            "n4_family_multipliers": dict(self.n4_family_multipliers),
        }


@dataclass(frozen=True)
class SleeveContribution:
    """Per-sleeve contribution to the portfolio net target."""

    sleeve_id: str
    strategy_name: str
    family: str
    execution_mode: str
    raw_position: int              # signed virtual lots from sleeve broker (+1, -1, 0)
    base_weight: float
    regime_mult: float
    n4_mult: float
    effective_weight: float        # signed fractional lots after overlay & dedup
    dedup_trimmed: float = 0.0


@dataclass(frozen=True)
class NetAllocationPlan:
    """Deterministic output of ``compute_net_target`` for one bar/poll."""

    target_net_qty: int
    raw_fractional_sum: float
    post_overlay_sum: float
    gross_real_lots: float
    netted_lots_saved: float       # opposing real lots cancelled internally (free!)
    deduped_lots_saved: float      # duplicate same-strategy lots trimmed
    clamped_by_risk_gate: bool
    clamped_by_max_net: bool
    reason: str
    contributions: tuple[SleeveContribution, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "target_net_qty": self.target_net_qty,
            "raw_fractional_sum": round(self.raw_fractional_sum, 4),
            "post_overlay_sum": round(self.post_overlay_sum, 4),
            "gross_real_lots": round(self.gross_real_lots, 4),
            "netted_lots_saved": round(self.netted_lots_saved, 4),
            "deduped_lots_saved": round(self.deduped_lots_saved, 4),
            "clamped_by_risk_gate": self.clamped_by_risk_gate,
            "clamped_by_max_net": self.clamped_by_max_net,
            "reason": self.reason,
            "contributions": [
                {
                    "sleeve_id": c.sleeve_id,
                    "strategy_name": c.strategy_name,
                    "family": c.family,
                    "execution_mode": c.execution_mode,
                    "raw_position": c.raw_position,
                    "regime_mult": c.regime_mult,
                    "n4_mult": c.n4_mult,
                    "effective_weight": round(c.effective_weight, 4),
                    "dedup_trimmed": round(c.dedup_trimmed, 4),
                }
                for c in self.contributions
            ],
        }


@dataclass(frozen=True)
class NetOrderIntent:
    """Single net broker order required to move account from current -> target."""

    symbol: str
    current_net_qty: int
    target_net_qty: int
    delta_qty: int                 # target - current (non-zero)
    buy_sell: str                  # "BUY" | "SELL"
    qty: int                       # abs(delta_qty)
    is_risk_reducing: bool         # True when moving closer to 0 (always allowed!)
    price_hint: int = 0
    reason: str = ""
    ts: str = ""
    plan_summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "current_net_qty": self.current_net_qty,
            "target_net_qty": self.target_net_qty,
            "delta_qty": self.delta_qty,
            "buy_sell": self.buy_sell,
            "qty": self.qty,
            "is_risk_reducing": self.is_risk_reducing,
            "price_hint": self.price_hint,
            "reason": self.reason,
            "ts": self.ts,
        }


@dataclass(frozen=True)
class SleeveStateSnapshot:
    sleeve_id: str
    strategy_name: str
    family: str
    execution_mode: str
    role: str
    virtual_position: int
    trades: int
    virtual_pnl: float
    news_idle: bool
    regime_idle: bool


@dataclass(frozen=True)
class PortfolioSnapshot:
    """Atomic status snapshot written to ``portfolio_state.json``."""

    updated_at: str
    symbol: str
    execution_mode: str            # "paper" | "auto"
    current_real_net_qty: int
    target_net_qty: int
    guard_halted: bool
    guard_paused: bool
    guard_reason: str
    overlay: dict[str, Any]
    last_plan: dict[str, Any]
    sleeves: list[dict[str, Any]]
    stats: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "updated_at": self.updated_at,
            "symbol": self.symbol,
            "execution_mode": self.execution_mode,
            "current_real_net_qty": self.current_real_net_qty,
            "target_net_qty": self.target_net_qty,
            "guard_halted": self.guard_halted,
            "guard_paused": self.guard_paused,
            "guard_reason": self.guard_reason,
            "overlay": self.overlay,
            "last_plan": self.last_plan,
            "sleeves": self.sleeves,
            "stats": self.stats,
        }
