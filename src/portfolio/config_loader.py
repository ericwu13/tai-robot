"""YAML loader for ``portfolio.yaml`` multi-sleeve fleet configurations."""

from __future__ import annotations

import os
from pathlib import Path
from typing import Any

import yaml

from ..evolution.family_roster import classify_strategy_family
from ..regime.state_machine import RegimeConfig
from .models import (
    DEFAULT_REGIME_MULTIPLIERS,
    PortfolioRiskConfig,
    SleeveSpec,
)


def load_portfolio_config(
    path: str | os.PathLike,
) -> tuple[PortfolioRiskConfig, list[SleeveSpec], RegimeConfig, dict[str, Any]]:
    """Parse ``portfolio.yaml`` into risk config, sleeve specs, regime overlay, and runtime opts."""
    raw = yaml.safe_load(Path(path).read_text(encoding="utf-8")) or {}
    if not isinstance(raw, dict):
        raise ValueError(f"Expected YAML mapping in {path}")

    p = raw.get("portfolio") or {}
    risk_raw = raw.get("risk") or {}
    overlay_raw = raw.get("regime_overlay") or {}
    stream_raw = raw.get("streaming") or {}

    symbol = str(p.get("symbol") or "TMF00").strip()
    point_value = int(p.get("point_value", 10) or 10)

    # Merge custom regime multipliers on top of Mode B defaults
    mults = {k: dict(v) for k, v in DEFAULT_REGIME_MULTIPLIERS.items()}
    custom_mults = overlay_raw.get("multipliers") or {}
    if isinstance(custom_mults, dict):
        for reg_name, fam_map in custom_mults.items():
            if isinstance(fam_map, dict):
                base = mults.setdefault(str(reg_name), {})
                for fam, w in fam_map.items():
                    base[str(fam)] = max(0.0, float(w))

    risk_cfg = PortfolioRiskConfig(
        symbol=symbol,
        point_value=point_value,
        max_net_lots=max(0, int(risk_raw.get("max_net_lots", 3))),
        max_gross_lots=max(0, int(risk_raw.get("max_gross_lots", 6))),
        max_same_strategy_lots=max(0, int(risk_raw.get("max_same_strategy_lots", 1))),
        daily_loss_limit_ntd=max(0, int(risk_raw.get("daily_loss_limit_ntd", 20_000))),
        enable_regime_overlay=bool(overlay_raw.get("enabled", True)),
        regime_multipliers=mults,
        enable_n4_weights=bool(risk_raw.get("enable_n4_weights", False)),
        enable_inv_vol_weights=bool(risk_raw.get("enable_inv_vol_weights", True)),
        inv_vol_lookback_days=max(5, int(risk_raw.get("inv_vol_lookback_days", 20))),
        inv_vol_min_daily_sd_twd=float(risk_raw.get("inv_vol_min_daily_sd_twd", 500.0)),
        inv_vol_min_mult=float(risk_raw.get("inv_vol_min_mult", 0.4)),
        inv_vol_max_mult=float(risk_raw.get("inv_vol_max_mult", 2.0)),
        dd_throttle_enabled=bool(risk_raw.get("dd_throttle_enabled", True)),
        dd_throttle_l1_twd=float(risk_raw.get("dd_throttle_l1_twd", 15_000.0)),
        dd_throttle_l1_mult=float(risk_raw.get("dd_throttle_l1_mult", 0.5)),
        dd_throttle_l2_twd=float(risk_raw.get("dd_throttle_l2_twd", 30_000.0)),
        dd_throttle_l2_mult=float(risk_raw.get("dd_throttle_l2_mult", 0.25)),
        dd_throttle_recovery_ratio=float(risk_raw.get("dd_throttle_recovery_ratio", 0.5)),
        enable_streaming_risk_gate=bool(stream_raw.get("risk_gate_enabled", True)),
        rounding_mode=str(risk_raw.get("rounding_mode", "half_away_from_zero")),
        cost_per_rt_twd=float(risk_raw.get("cost_per_rt_twd", 70.0)),
    )

    regime_cfg = RegimeConfig(
        enabled=bool(overlay_raw.get("enabled", True)),
        adx_enter=float(overlay_raw.get("adx_enter", 25.0)),
        adx_exit=float(overlay_raw.get("adx_exit", 20.0)),
        adx_strong=float(overlay_raw.get("adx_strong", 30.0)),
        confirm_sessions=int(overlay_raw.get("confirm_sessions", 2)),
        classify_interval=int(overlay_raw.get("classify_interval", 3600)),
        classify_day_session=bool(overlay_raw.get("classify_day_session", False)),
    )

    specs: list[SleeveSpec] = []
    seen_ids: set[str] = set()
    for item in raw.get("sleeves") or []:
        if not isinstance(item, dict):
            continue
        sid = str(item.get("id") or item.get("sleeve_id") or "").strip()
        sname = str(item.get("strategy") or item.get("strategy_name") or "").strip()
        if not sid or not sname:
            raise ValueError(f"Sleeve entry missing id or strategy: {item!r}")
        if sid in seen_ids:
            raise ValueError(f"Duplicate sleeve id: {sid!r}")
        seen_ids.add(sid)
        fam = str(item.get("family") or "").strip() or classify_strategy_family(sname)
        mode = str(item.get("mode") or item.get("execution_mode") or "paper").strip().lower()
        if mode not in ("paper", "real"):
            raise ValueError(f"Invalid sleeve execution_mode {mode!r} for {sid}")
        raw_sessions = item.get("allowed_sessions")
        if isinstance(raw_sessions, str):
            allowed_sessions = tuple(
                s.strip().upper() for s in raw_sessions.split(",") if s.strip()
            )
        elif isinstance(raw_sessions, (list, tuple)):
            allowed_sessions = tuple(
                str(s).strip().upper() for s in raw_sessions if str(s).strip()
            )
        else:
            allowed_sessions = ("DAY", "NIGHT")
        specs.append(
            SleeveSpec(
                sleeve_id=sid,
                strategy_name=sname,
                symbol=str(item.get("symbol") or symbol),
                family=fam,
                enabled=bool(item.get("enabled", True)),
                execution_mode=mode,
                role=str(item.get("role") or "static").strip(),
                base_weight=float(item.get("weight", item.get("base_weight", 1.0))),
                max_lots=max(1, int(item.get("max_lots", 1))),
                respect_regime_overlay=bool(item.get("respect_regime_overlay", True)),
                allowed_sessions=allowed_sessions or ("DAY", "NIGHT"),
                bot_dir=str(item.get("bot_dir") or ""),
                strategy_kwargs=dict(item.get("params") or item.get("strategy_kwargs") or {}),
                long_strategy=str(item.get("long_strategy") or ""),
                short_strategy=str(item.get("short_strategy") or ""),
            )
        )

    runtime_opts: dict[str, Any] = {
        "execution_mode": str(p.get("execution_mode", "paper")).strip().lower(),
        "log_dir": str(p.get("log_dir", "data/live")),
        "state_dir": str(p.get("state_dir", "data/live/_portfolio")),
        "strategies_dir": str(p.get("strategies_dir", "strategies")),
        "stream_enabled": bool(stream_raw.get("enabled", True)),
        "stream_host": str(stream_raw.get("host", "127.0.0.1")),
        "stream_port": int(stream_raw.get("port", 18765)),
        "signal_path": str(stream_raw.get("signal_path", "")),
        "events_path": str(stream_raw.get("events_path", "")),
        "regime_vote_path": str(stream_raw.get("regime_vote_path", "")),
        "calendar_min_severity": str(stream_raw.get("calendar_min_severity", "high")),
        "max_signal_age_sec": int(stream_raw.get("max_signal_age_sec", 900)),
    }
    return risk_cfg, specs, regime_cfg, runtime_opts
