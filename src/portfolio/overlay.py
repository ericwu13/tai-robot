"""Pure deterministic Mode B Portfolio Overlay, Risk Parity & Netting Engine.

Given each sleeve's signed virtual position (+1, -1, 0), applies:
  1. Execution-mode filter (real sleeves drive broker target; paper sleeves
     are still recorded in telemetry).
  2. Sleeve-level session gate (``DAY`` 08:45-13:45 vs ``NIGHT`` 15:00-05:00).
  3. Same-strategy deduplication (prevents a Regime sleeve + identical static
     sleeve from silently double-counting into 2 lots).
  4. Causal Inverse-Volatility Risk Parity (20-30d rolling daily P&L stdev).
  5. Mode B Asymmetric Regime Overlay (fractional family multipliers by regime,
     keeping Long & Short simultaneously alive with zero manual switching).
  6. Optional N4 trailing-60d family momentum multipliers.
  7. Gross-lot scaling (if aggregate gross exceeds ``max_gross_lots``).
  8. Internal long/short netting (cancels opposing sleeves at zero cost!).
  9. Portfolio-level staircase Drawdown Throttle (auto-deleveraging + hysteresis).
 10. Directional Streaming ``risk_off`` & Macro Calendar sit-out clamps.
 11. Rounding + hard ``max_net_lots`` clamp.
"""

from __future__ import annotations

import math
import statistics
from datetime import datetime

from ..evolution.family_roster import classify_strategy_family
from .models import (
    NetAllocationPlan,
    PortfolioOverlayState,
    PortfolioRiskConfig,
    SleeveContribution,
    SleeveSpec,
)

def session_from_dt(dt: datetime | None) -> str:
    """``DAY`` or ``NIGHT`` only while that session is open, else ``''``.

    ``session_for`` is the clock: the afternoon gap, 05:00–08:45, and a
    weekend outside the Friday-night tail are closed.
    """
    from ..live.live_runner import session_for

    key = session_for(dt)
    if not key:
        return ""
    slot = key.rsplit("|", 1)[-1].strip().upper()
    return slot if slot in ("DAY", "NIGHT") else ""


def compute_causal_inv_vol_multipliers(
    daily_pnl_by_sleeve: dict[str, dict[str, float]],
    sleeve_ids: list[str],
    *,
    as_of_date: str,
    lookback_days: int = 20,
    min_daily_sd_twd: float = 500.0,
    min_mult: float = 0.4,
    max_mult: float = 2.0,
) -> dict[str, float]:
    """Compute strictly causal (``date < as_of_date``) inverse-volatility multipliers.

    Normalized so the mean multiplier across ``sleeve_ids`` equals ``1.0``, preserving
    the fleet's aggregate gross lot budget while equalizing per-sleeve risk.
    """
    ids = list(sleeve_ids)
    if not ids:
        return {}
    if len(ids) == 1:
        return {ids[0]: 1.0}

    # Strictly causal union of active trading dates before as_of_date
    all_dates = sorted(
        {
            d
            for sid in ids
            for d in (daily_pnl_by_sleeve.get(sid) or {}).keys()
            if d < as_of_date
        }
    )
    if len(all_dates) < 5:
        return {sid: 1.0 for sid in ids}

    window = all_dates[-max(5, int(lookback_days)) :]
    floor_sd = max(1.0, float(min_daily_sd_twd))
    raw_inv: dict[str, float] = {}
    for sid in ids:
        dmap = daily_pnl_by_sleeve.get(sid) or {}
        series = [float(dmap.get(d, 0.0)) for d in window]
        sd = statistics.stdev(series) if len(series) >= 2 else floor_sd
        eff_sd = max(sd, floor_sd)
        raw_inv[sid] = 1.0 / eff_sd

    mean_inv = sum(raw_inv.values()) / len(ids)
    if mean_inv <= 0.0:
        return {sid: 1.0 for sid in ids}

    lo = max(0.05, float(min_mult))
    hi = max(lo, float(max_mult))
    clamped = {sid: max(lo, min(hi, raw_inv[sid] / mean_inv)) for sid in ids}
    mean_clamped = sum(clamped.values()) / len(ids)
    if mean_clamped <= 0.0:
        return {sid: 1.0 for sid in ids}
    return {sid: round(val / mean_clamped, 4) for sid, val in clamped.items()}


def update_drawdown_throttle(
    overlay: PortfolioOverlayState,
    cfg: PortfolioRiskConfig,
) -> float:
    """Update peak/drawdown and apply staircase deleveraging with recovery hysteresis."""
    if overlay.cumulative_realized_pnl_twd > overlay.equity_peak_twd:
        overlay.equity_peak_twd = overlay.cumulative_realized_pnl_twd
    dd = max(0.0, overlay.equity_peak_twd - overlay.cumulative_realized_pnl_twd)
    overlay.current_drawdown_twd = dd

    if not cfg.dd_throttle_enabled:
        overlay.dd_throttle_mult = 1.0
        return 1.0

    l1 = max(0.0, float(cfg.dd_throttle_l1_twd))
    l2 = max(l1, float(cfg.dd_throttle_l2_twd))
    m1 = max(0.0, min(1.0, float(cfg.dd_throttle_l1_mult)))
    m2 = max(0.0, min(m1, float(cfg.dd_throttle_l2_mult)))
    rec = max(0.0, min(0.95, float(cfg.dd_throttle_recovery_ratio)))

    cur = float(overlay.dd_throttle_mult)
    # Escalate immediately on deeper drawdown
    if l2 > 0.0 and dd >= l2:
        new_m = m2
    elif l1 > 0.0 and dd >= l1:
        # If already at L2, stay at L2 until DD heals below recovery threshold
        if cur <= m2 + 1e-9 and l2 > 0.0 and dd > l2 * rec:
            new_m = m2
        else:
            new_m = m1
    else:
        # Below L1: recover stepwise with hysteresis
        if cur <= m2 + 1e-9 and l2 > 0.0 and dd > l2 * rec:
            new_m = m2
        elif cur <= m1 + 1e-9 and l1 > 0.0 and dd > l1 * rec:
            new_m = m1
        else:
            new_m = 1.0

    overlay.dd_throttle_mult = new_m
    return new_m


def _round_lots(val: float, mode: str) -> int:
    if abs(val) < 1e-9:
        return 0
    if mode == "truncate":
        return int(math.trunc(val))
    # Deterministic half-away-from-zero so +0.5 -> +1 and -0.5 -> -1 predictably
    sign = 1 if val > 0 else -1
    return sign * int(math.floor(abs(val) + 0.5))


# Single lookup for families added after the 7-key tables. Defaults and a
# portfolio.yaml that only overrides breakout_short / breakout_long resolve
# here; an explicit new-family key already in the table wins above.
_LEGACY_FAMILY_FALLBACK = {
    "mean_reversion_short": "breakout_short",
    "breakout_both": "breakout_long",
}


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
    if family in table:
        val = table[family]
    elif family in _LEGACY_FAMILY_FALLBACK and _LEGACY_FAMILY_FALLBACK[family] in table:
        val = table[_LEGACY_FAMILY_FALLBACK[family]]
    else:
        val = table.get("other", 1.0)
    return max(0.0, float(val))


def _n4_multiplier(
    cfg: PortfolioRiskConfig,
    overlay: PortfolioOverlayState,
    family: str,
) -> float:
    if not cfg.enable_n4_weights or not overlay.n4_family_multipliers:
        return 1.0
    return max(0.0, float(overlay.n4_family_multipliers.get(family, 1.0)))


def _inv_vol_multiplier(
    cfg: PortfolioRiskConfig,
    overlay: PortfolioOverlayState,
    sleeve_id: str,
) -> float:
    if not cfg.enable_inv_vol_weights or not overlay.inv_vol_multipliers:
        return 1.0
    return max(0.0, float(overlay.inv_vol_multipliers.get(sleeve_id, 1.0)))


def compute_net_target(
    sleeve_positions: dict[str, int],
    specs: list[SleeveSpec],
    risk_cfg: PortfolioRiskConfig,
    overlay: PortfolioOverlayState,
    *,
    active_strategy_by_sleeve: dict[str, str] | None = None,
    current_session: str = "",
) -> NetAllocationPlan:
    """Compute the single net broker target position across all sleeves."""
    active_map = active_strategy_by_sleeve or {}
    sess_now = (current_session or "").strip().upper()

    # Track allocated real weight per (strategy_name, sign) for deduplication
    used_by_strat_dir: dict[tuple[str, int], float] = {}
    contributions: list[SleeveContribution] = []

    raw_real_sum = 0.0
    real_long_sum = 0.0
    real_short_sum = 0.0  # positive magnitude of shorts
    deduped_saved = 0.0
    session_gated_ids: list[str] = []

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
        iv_m = _inv_vol_multiplier(risk_cfg, overlay, spec.sleeve_id)

        # Session gate. An empty label is closed, not "in every session":
        # a single-session sleeve is gated out, a dual-session sleeve is not.
        allowed = tuple(s.strip().upper() for s in (spec.allowed_sessions or ()) if s.strip())
        dual = "DAY" in allowed and "NIGHT" in allowed
        if not sess_now:
            gated_out = not dual
        else:
            gated_out = bool(allowed) and sess_now not in allowed

        # Paper sleeves, flat sleeves, or session-gated sleeves contribute 0.0 to real target
        if spec.execution_mode != "real" or raw_pos == 0 or gated_out:
            if gated_out and spec.execution_mode == "real" and raw_pos != 0:
                session_gated_ids.append(spec.sleeve_id)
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
                    inv_vol_mult=iv_m,
                    session_gated=gated_out,
                    effective_weight=0.0,
                )
            )
            continue

        sign = 1 if raw_pos > 0 else -1
        raw_signed = float(raw_pos) * base_w
        raw_real_sum += raw_signed

        # Same-strategy deduplication cap on PRE-overlay lots (e.g. Regime sleeve +
        # identical static sleeve capped at max_same_strategy_lots BEFORE multipliers).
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

        desired_mag = raw_mag * iv_m * reg_m * n4_m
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
                inv_vol_mult=iv_m,
                session_gated=False,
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

    # Portfolio-level staircase Drawdown Throttle
    reasons: list[str] = [f"regime={overlay.regime}"]
    if sess_now:
        reasons.append(f"session={sess_now}")
    if session_gated_ids:
        reasons.append(f"session_gated={','.join(session_gated_ids)}")
    if netted_saved > 0:
        reasons.append(f"netted={netted_saved:.2f}")
    if deduped_saved > 0:
        reasons.append(f"deduped={deduped_saved:.2f}")

    if risk_cfg.dd_throttle_enabled and 0.0 <= overlay.dd_throttle_mult < 0.9999:
        post_overlay *= max(0.0, float(overlay.dd_throttle_mult))
        reasons.append(f"dd_throttle={overlay.dd_throttle_mult:.2f}x")

    # Directional Streaming Risk Gate & Macro Calendar Sit-Out
    clamped_risk = False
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
