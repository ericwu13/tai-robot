"""Pure deterministic Mode B Portfolio Overlay & Netting Engine.

Given each sleeve's signed virtual position (+1, -1, 0), applies:
  1. Execution-mode filter (real sleeves drive broker target; paper sleeves
     are still recorded in telemetry).
  2. Same-strategy deduplication (prevents a Regime sleeve + identical static
     sleeve from silently double-counting into 2 lots).
  3. Mode B Regime Overlay (fractional family multipliers by regime).
  4. Optional N4 trailing-60d family momentum multipliers.
  5. Gross-lot scaling (if aggregate gross exceeds ``max_gross_lots``).
  6. Internal long/short netting (cancels opposing sleeves at zero cost!).
  7. Directional Streaming ``risk_off`` & Macro Calendar sit-out clamps.
  8. Rounding + hard ``max_net_lots`` clamp.
"""

from __future__ import annotations

import math

from ..evolution.family_roster import classify_strategy_family
from .models import (
    NetAllocationPlan,
    PortfolioOverlayState,
    PortfolioRiskConfig,
    SleeveContribution,
    SleeveSpec,
)


def _round_lots(val: float, mode: str) -> int:
    if abs(val) < 1e-9:
        return 0
    if mode == "truncate":
        return int(math.trunc(val))
    # Deterministic half-away-from-zero so +0.5 -> +1 and -0.5 -> -1 predictably
    sign = 1 if val > 0 else -1
    return sign * int(math.floor(abs(val) + 0.5))


def _regime_multiplier(
    cfg: PortfolioRiskConfig,
    overlay: PortfolioOverlayState,
    family: str,
    respect_overlay: bool,
) -> float:
    if not cfg.enable_regime_overlay or not respect_overlay:
        return 1.0
    table = cfg.regime_multipliers.get(overlay.regime)
    if not table:
        return 1.0
    return max(0.0, float(table.get(family, table.get("other", 1.0))))


def _n4_multiplier(
    cfg: PortfolioRiskConfig,
    overlay: PortfolioOverlayState,
    family: str,
) -> float:
    if not cfg.enable_n4_weights or not overlay.n4_family_multipliers:
        return 1.0
    return max(0.0, float(overlay.n4_family_multipliers.get(family, 1.0)))


def compute_net_target(
    sleeve_positions: dict[str, int],
    specs: list[SleeveSpec],
    risk_cfg: PortfolioRiskConfig,
    overlay: PortfolioOverlayState,
    *,
    active_strategy_by_sleeve: dict[str, str] | None = None,
) -> NetAllocationPlan:
    """Compute the single net broker target position across all sleeves."""
    active_map = active_strategy_by_sleeve or {}

    # Track allocated real weight per (strategy_name, sign) for deduplication
    used_by_strat_dir: dict[tuple[str, int], float] = {}
    contributions: list[SleeveContribution] = []

    raw_real_sum = 0.0
    real_long_sum = 0.0
    real_short_sum = 0.0  # positive magnitude of shorts
    deduped_saved = 0.0

    for spec in specs:
        if not spec.enabled:
            continue
        raw_pos = int(sleeve_positions.get(spec.sleeve_id, 0) or 0)
        # Clamp individual sleeve raw position to its own max_lots
        if spec.max_lots > 0 and abs(raw_pos) > spec.max_lots:
            raw_pos = spec.max_lots if raw_pos > 0 else -spec.max_lots

        strat_name = active_map.get(spec.sleeve_id) or spec.strategy_name
        family = spec.family or classify_strategy_family(strat_name)
        base_w = max(0.0, float(spec.base_weight))
        reg_m = _regime_multiplier(risk_cfg, overlay, family, spec.respect_regime_overlay)
        n4_m = _n4_multiplier(risk_cfg, overlay, family)

        # Paper sleeves never contribute to real broker target
        if spec.execution_mode != "real" or raw_pos == 0:
            contributions.append(
                SleeveContribution(
                    sleeve_id=spec.sleeve_id,
                    strategy_name=strat_name,
                    family=family,
                    execution_mode=spec.execution_mode,
                    raw_position=raw_pos,
                    base_weight=base_w,
                    regime_mult=reg_m,
                    n4_mult=n4_m,
                    effective_weight=0.0,
                )
            )
            continue

        sign = 1 if raw_pos > 0 else -1
        raw_signed = float(raw_pos) * base_w
        raw_real_sum += raw_signed

        # Same-strategy deduplication cap on PRE-overlay lots (e.g. Regime sleeve +
        # identical static sleeve capped at max_same_strategy_lots BEFORE regime
        # multipliers like 1.5x are applied, so intentional overlay boosts work!).
        raw_mag = abs(raw_signed)
        dedup_trim = 0.0
        max_same = float(risk_cfg.max_same_strategy_lots)
        if max_same > 0.0 and raw_mag > 0.0:
            key = (strat_name.strip().lower(), sign)
            already = used_by_strat_dir.get(key, 0.0)
            headroom = max(0.0, max_same - already)
            if raw_mag > headroom:
                dedup_trim = raw_mag - headroom
                raw_mag = headroom
                deduped_saved += dedup_trim
            used_by_strat_dir[key] = already + raw_mag

        desired_mag = raw_mag * reg_m * n4_m
        eff = sign * desired_mag
        if eff > 0:
            real_long_sum += eff
        elif eff < 0:
            real_short_sum += abs(eff)

        contributions.append(
            SleeveContribution(
                sleeve_id=spec.sleeve_id,
                strategy_name=strat_name,
                family=family,
                execution_mode=spec.execution_mode,
                raw_position=raw_pos,
                base_weight=base_w,
                regime_mult=reg_m,
                n4_mult=n4_m,
                effective_weight=eff,
                dedup_trimmed=dedup_trim,
            )
        )

    gross_real = real_long_sum + real_short_sum
    # Gross-lot proportional scale if sum of active sleeves exceeds max_gross_lots
    if risk_cfg.max_gross_lots > 0 and gross_real > float(risk_cfg.max_gross_lots):
        scale = float(risk_cfg.max_gross_lots) / gross_real
        real_long_sum *= scale
        real_short_sum *= scale
        gross_real = float(risk_cfg.max_gross_lots)

    # Internal netting: min(long, short) opposing lots cancel out with zero broker orders!
    netted_saved = min(real_long_sum, real_short_sum)
    post_overlay = real_long_sum - real_short_sum

    # Directional Streaming Risk Gate & Macro Calendar Sit-Out
    clamped_risk = False
    reasons: list[str] = [f"regime={overlay.regime}"]
    if netted_saved > 0:
        reasons.append(f"netted={netted_saved:.2f}")
    if deduped_saved > 0:
        reasons.append(f"deduped={deduped_saved:.2f}")

    gated_val = post_overlay
    if risk_cfg.enable_streaming_risk_gate:
        if overlay.calendar_sit_out:
            if abs(gated_val) > 0:
                clamped_risk = True
            gated_val = 0.0
            reasons.append(f"calendar_sit_out({overlay.calendar_event_name})")
        elif overlay.risk_off_direction:
            d = overlay.risk_off_direction.strip().lower()
            if d == "both":
                if abs(gated_val) > 0:
                    clamped_risk = True
                gated_val = 0.0
                reasons.append(f"risk_off_both({overlay.risk_off_source})")
            elif d == "bearish":
                # Instantly zero out net LONG exposure while keeping profitable SHORT sleeves!
                if gated_val > 0.0:
                    clamped_risk = True
                    gated_val = 0.0
                reasons.append(f"risk_off_bearish_cap<=0({overlay.risk_off_source})")
            elif d == "bullish":
                if gated_val < 0.0:
                    clamped_risk = True
                    gated_val = 0.0
                reasons.append(f"risk_off_bullish_cap>=0({overlay.risk_off_source})")

    target_int = _round_lots(gated_val, risk_cfg.rounding_mode)

    # Hard account-wide max net lots clamp
    clamped_max_net = False
    max_net = max(0, int(risk_cfg.max_net_lots))
    if abs(target_int) > max_net:
        target_int = max_net if target_int > 0 else -max_net
        clamped_max_net = True
        reasons.append(f"max_net_cap={max_net}")

    return NetAllocationPlan(
        target_net_qty=target_int,
        raw_fractional_sum=raw_real_sum,
        post_overlay_sum=post_overlay,
        gross_real_lots=gross_real,
        netted_lots_saved=netted_saved,
        deduped_lots_saved=deduped_saved,
        clamped_by_risk_gate=clamped_risk,
        clamped_by_max_net=clamped_max_net,
        reason="; ".join(reasons),
        contributions=tuple(contributions),
    )
