"""Data models for the single-SKCOM PortfolioCoordinator."""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any

# Mode B default regime multipliers by strategy family (from src.evolution.family_roster).
# S6 Asymmetric Soft-Tilt (always-on multi-direction): Long and Short sleeves BOTH
# stay live simultaneously with zero manual switching. Proven low-volatility short
# sleeves retain a non-zero hedge floor during trending-up instead of being hard-zeroed,
# while counter-trend exposure scales down smoothly and range-bound tilts to mean-reversion.
# mean_reversion_short copies breakout_short and breakout_both copies breakout_long so a
# sleeve that omits family: keeps the master net target (classify_strategy_family fallback).
DEFAULT_REGIME_MULTIPLIERS: dict[str, dict[str, float]] = {
    "trending-up": {
        "pullback_long": 1.0,
        "breakout_long": 1.25,
        "breakout_both": 1.25,
        "mtf_trend": 1.0,
        "breakout_short": 0.5,
        "mean_reversion_short": 0.5,
        "short_other": 0.75,
        "mean_reversion": 0.75,
        "other": 1.0,
    },
    "trending-down": {
        "pullback_long": 0.25,
        "breakout_long": 0.25,
        "breakout_both": 0.25,
        "mtf_trend": 0.25,
        "breakout_short": 1.5,
        "mean_reversion_short": 1.5,
        "short_other": 1.25,
        "mean_reversion": 0.5,
        "other": 0.5,
    },
    "range-bound": {
        "pullback_long": 0.5,
        "breakout_long": 0.5,
        "breakout_both": 0.5,
        "mtf_trend": 0.5,
        "breakout_short": 0.5,
        "mean_reversion_short": 0.5,
        "short_other": 0.75,
        "mean_reversion": 1.25,
        "other": 0.75,
    },
    "transitional": {
        "pullback_long": 1.0,
        "breakout_long": 1.0,
        "breakout_both": 1.0,
        "mtf_trend": 1.0,
        "breakout_short": 1.0,
        "mean_reversion_short": 1.0,
        "short_other": 1.0,
        "mean_reversion": 1.0,
        "other": 1.0,
    },
}

# Optional S5 Hard-Zero regime multipliers for aggressive single-side directional tilting.
HARD_ZERO_REGIME_MULTIPLIERS: dict[str, dict[str, float]] = {
    "trending-up": {
        "pullback_long": 1.0,
        "breakout_long": 1.25,
        "breakout_both": 1.25,
        "mtf_trend": 1.0,
        "breakout_short": 0.0,
        "mean_reversion_short": 0.0,
        "short_other": 0.0,
        "mean_reversion": 0.5,
        "other": 1.0,
    },
    "trending-down": {
        "pullback_long": 0.0,
        "breakout_long": 0.0,
        "breakout_both": 0.0,
        "mtf_trend": 0.0,
        "breakout_short": 1.5,
        "mean_reversion_short": 1.5,
        "short_other": 1.25,
        "mean_reversion": 0.5,
        "other": 0.5,
    },
    "range-bound": {
        "pullback_long": 0.5,
        "breakout_long": 0.5,
        "breakout_both": 0.5,
        "mtf_trend": 0.5,
        "breakout_short": 0.5,
        "mean_reversion_short": 0.5,
        "short_other": 0.5,
        "mean_reversion": 1.0,
        "other": 0.5,
    },
    "transitional": {
        "pullback_long": 1.0,
        "breakout_long": 1.0,
        "breakout_both": 1.0,
        "mtf_trend": 1.0,
        "breakout_short": 1.0,
        "mean_reversion_short": 1.0,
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
    allowed_sessions: tuple[str, ...] = ("DAY", "NIGHT")  # ("DAY",), ("NIGHT",), or both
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
    enable_regime_overlay: bool = False
    regime_multipliers: dict[str, dict[str, float]] = field(
        default_factory=lambda: {
            k: dict(v) for k, v in DEFAULT_REGIME_MULTIPLIERS.items()
        }
    )
    enable_n4_weights: bool = False
    # Causal Inverse-Volatility Risk Parity across real sleeves
    enable_inv_vol_weights: bool = False
    inv_vol_lookback_days: int = 20
    inv_vol_min_daily_sd_twd: float = 500.0
    inv_vol_min_mult: float = 0.4
    inv_vol_max_mult: float = 2.0
    # Staircase Portfolio Drawdown Throttle (auto-deleveraging + hysteresis recovery)
    dd_throttle_enabled: bool = False
    dd_throttle_l1_twd: float = 15_000.0
    dd_throttle_l1_mult: float = 0.5
    dd_throttle_l2_twd: float = 30_000.0
    dd_throttle_l2_mult: float = 0.25
    dd_throttle_recovery_ratio: float = 0.5
    enable_streaming_risk_gate: bool = False
    rounding_mode: str = "half_away_from_zero"  # half_away_from_zero | truncate
    cost_per_rt_twd: float = 70.0


@dataclass
class PortfolioOverlayState:
    """Current live portfolio-level Regime + Inv-Vol + DD Throttle + Streaming + Calendar overlay."""

    regime: str = "transitional"      # trending-up | trending-down | range-bound | transitional
    regime_source: str = "init"
    regime_updated_at: str = ""
    risk_off_direction: str = ""      # "" | "bearish" | "bullish" | "both"
    risk_off_reason: str = ""
    risk_off_source: str = ""
    risk_off_issued_at: str = ""      # signal issued_at; age expires on its own clock
    calendar_sit_out: bool = False
    calendar_event_name: str = ""
    n4_family_multipliers: dict[str, float] = field(default_factory=dict)
    inv_vol_multipliers: dict[str, float] = field(default_factory=dict)
    dd_throttle_mult: float = 1.0
    equity_peak_twd: float = 0.0
    cumulative_realized_pnl_twd: float = 0.0
    current_drawdown_twd: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "regime": self.regime,
            "regime_source": self.regime_source,
            "regime_updated_at": self.regime_updated_at,
            "risk_off_direction": self.risk_off_direction,
            "risk_off_reason": self.risk_off_reason,
            "risk_off_source": self.risk_off_source,
            "risk_off_issued_at": self.risk_off_issued_at,
            "calendar_sit_out": self.calendar_sit_out,
            "calendar_event_name": self.calendar_event_name,
            "n4_family_multipliers": dict(self.n4_family_multipliers),
            "inv_vol_multipliers": {
                k: round(v, 4) for k, v in self.inv_vol_multipliers.items()
            },
            "dd_throttle_mult": round(self.dd_throttle_mult, 4),
            "equity_peak_twd": round(self.equity_peak_twd, 2),
            "cumulative_realized_pnl_twd": round(self.cumulative_realized_pnl_twd, 2),
            "current_drawdown_twd": round(self.current_drawdown_twd, 2),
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
    inv_vol_mult: float = 1.0
    session_gated: bool = False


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
                    "inv_vol_mult": round(c.inv_vol_mult, 4),
                    "session_gated": c.session_gated,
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
