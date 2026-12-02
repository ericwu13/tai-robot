"""Stage-3 Multi-Coordinator / Cross-Instrument Account Risk Supervisor.

Supervises multiple ``PortfolioCoordinator`` instances (e.g. ``tmf_taiex``,
``mgc_gold``, ``mnq_us``) sharing one futures margin account:

  1. Aggregates real-time used margin, realized + unrealized daily P&L,
     cumulative P&L, and account-level drawdown across ALL registered
     coordinators.
  2. Enforces global margin utilization caps (blocking new risk-increasing
     entries across coordinators while ALWAYS allowing risk-reducing exits)
     and eliminates cross-coordinator margin TOCTOU races via serialized
     pre-trade checks (``check_order_allowed``).
  3. Monitors broker maintenance margin rate: blocks new entries below
     ``min_maint_rate_pct`` (default 150%) and triggers emergency flatten
     below ``critical_maint_rate_pct`` (default 110%).
  4. Enforces an account-wide daily loss cap across ALL coordinators even
     when no individual coordinator has breached its own local limit.
  5. Applies an account-level staircase drawdown throttle (with recovery
     hysteresis) across every registered coordinator's
     ``overlay.dd_throttle_mult`` without clobbering stricter local caps.
  6. Provides a persistent Global Kill Switch (``trigger_kill_switch`` /
     ``reset_kill_switch``) and high-water-mark durability via atomic
     ``account_supervisor_state.json`` writes so restarts never silently
     clear an active Kill Switch or peak equity.
"""

from __future__ import annotations

import json
import logging
import os
import threading
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from .coordinator import PortfolioCoordinator
from .models import NetOrderIntent

logger = logging.getLogger(__name__)

_TZ_TPE = timezone(timedelta(hours=8))
SUPERVISOR_STATE_FILENAME = "account_supervisor_state.json"
_SUPERVISOR_SOURCE = "SUPERVISOR"


def _now_tpe(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(_TZ_TPE)
    return now.replace(tzinfo=_TZ_TPE) if now.tzinfo is None else now


def _atomic_write_json(path: str | os.PathLike[str], data: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = Path(f"{target}.tmp.{os.getpid()}.{threading.get_ident()}")
    try:
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, indent=2)
        os.replace(tmp, target)
    except Exception:
        try:
            if tmp.exists():
                tmp.unlink()
        except OSError:
            pass
        raise


def _coordinator_realized_daily_pnl(coord: PortfolioCoordinator) -> float:
    """Return daily realized net P&L (TWD) for a coordinator."""
    realized = float(getattr(coord, "_realized_net_pnl_twd", 0.0) or 0.0)
    if realized != 0.0:
        return realized
    # Fallback if caller updated coord.guard.update_pnl(...) directly before any bar roll.
    if not getattr(coord, "_last_trading_day", ""):
        guard_pnl = float(getattr(coord.guard, "_last_net_pnl", 0) or 0.0)
        if guard_pnl != 0.0:
            return guard_pnl
    return 0.0


def _coordinator_unrealized_pnl(coord: PortfolioCoordinator) -> float:
    """Return mark-to-market unrealized P&L (TWD) for a coordinator's open net book."""
    qty = int(getattr(coord, "current_real_net_qty", 0) or 0)
    if qty == 0:
        return 0.0
    last_px = float(getattr(coord, "_last_price", 0) or 0.0)
    avg_px = float(getattr(coord, "_avg_real_entry_price", 0.0) or 0.0)
    if last_px <= 0.0 or avg_px <= 0.0:
        return 0.0
    pv = float(getattr(coord.risk_cfg, "point_value", 0) or 0.0)
    return (last_px - avg_px) * qty * pv


def _coordinator_cum_pnl(coord: PortfolioCoordinator) -> float:
    """Return cumulative mark-to-market P&L (realized + unrealized) for a coordinator."""
    cum_realized = float(
        getattr(coord.overlay, "cumulative_realized_pnl_twd", 0.0) or 0.0
    )
    return cum_realized + _coordinator_unrealized_pnl(coord)


@dataclass
class AccountRiskConfig:
    """Account-wide cross-coordinator risk & supervision rules."""

    account_id: str = "default"
    account_equity_twd: float = 500_000.0
    max_total_margin_ratio: float = 0.50
    min_maint_rate_pct: float = 150.0
    critical_maint_rate_pct: float = 110.0
    account_daily_loss_limit_ntd: float = 30_000.0
    account_dd_l1_pct: float = 0.05
    account_dd_l2_pct: float = 0.10
    account_dd_l1_mult: float = 0.5
    account_dd_l2_mult: float = 0.25
    account_dd_recovery_ratio: float = 0.5
    state_dir: str = "data/live/_supervisor"


@dataclass
class CoordinatorRegistration:
    """Registration metadata for one instrument ``PortfolioCoordinator``."""

    coordinator_id: str
    coordinator: PortfolioCoordinator
    margin_per_lot_twd: float
    asset_class: str = "equity_index"
    enabled: bool = True


@dataclass(frozen=True)
class AccountSnapshot:
    """Atomic account-level supervision snapshot for Dashboard & persistence."""

    updated_at: str
    account_id: str
    equity_twd: float
    used_margin_twd: float
    margin_utilization: float
    maint_rate_pct: float | None
    aggregate_daily_pnl_twd: float
    aggregate_cum_pnl_twd: float
    equity_peak_twd: float
    current_drawdown_twd: float
    current_drawdown_pct: float
    global_dd_mult: float
    kill_switch_active: bool
    kill_switch_reason: str
    entries_blocked: bool
    entries_blocked_reason: str
    coordinators: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "version": 1,
            "updated_at": self.updated_at,
            "account_id": self.account_id,
            "equity_twd": round(self.equity_twd, 2),
            "used_margin_twd": round(self.used_margin_twd, 2),
            "margin_utilization": round(self.margin_utilization, 6),
            "maint_rate_pct": (
                round(self.maint_rate_pct, 2)
                if self.maint_rate_pct is not None
                else None
            ),
            "aggregate_daily_pnl_twd": round(self.aggregate_daily_pnl_twd, 2),
            "aggregate_cum_pnl_twd": round(self.aggregate_cum_pnl_twd, 2),
            "equity_peak_twd": round(self.equity_peak_twd, 2),
            "current_drawdown_twd": round(self.current_drawdown_twd, 2),
            "current_drawdown_pct": round(self.current_drawdown_pct, 6),
            "global_dd_mult": round(self.global_dd_mult, 4),
            "kill_switch_active": self.kill_switch_active,
            "kill_switch_reason": self.kill_switch_reason,
            "entries_blocked": self.entries_blocked,
            "entries_blocked_reason": self.entries_blocked_reason,
            "coordinators": list(self.coordinators),
        }


class AccountRiskSupervisor:
    """Cross-instrument account risk supervisor over multiple PortfolioCoordinators."""

    def __init__(self, config: AccountRiskConfig | None = None) -> None:
        self.cfg = config or AccountRiskConfig()
        self.state_dir = Path(self.cfg.state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.state_path = self.state_dir / SUPERVISOR_STATE_FILENAME

        self._lock = threading.RLock()
        self._registrations: dict[str, CoordinatorRegistration] = {}

        # Account live metrics & persistent supervision latches
        self._equity_twd: float = max(0.0, float(self.cfg.account_equity_twd))
        self._equity_peak_twd: float = self._equity_twd
        self._maint_rate_pct: float | None = None
        self._current_drawdown_twd: float = 0.0
        self._current_drawdown_pct: float = 0.0
        self._global_dd_mult: float = 1.0

        self._kill_switch_active: bool = False
        self._kill_switch_reason: str = ""
        self._kill_switch_flatten: bool = True

        self._entries_blocked: bool = False
        self._entries_blocked_reason: str = ""

        # Non-destructive tracking of supervisor-applied mutations per coordinator
        self._supervisor_paused: set[str] = set()
        self._supervisor_risk_off: set[str] = set()
        self._saved_risk_off: dict[str, tuple[str, str, str]] = {}
        # coordinator_id -> (local_base_mult, last_applied_mult)
        self._supervisor_dd_cap: dict[str, tuple[float, float]] = {}

        self._restore_state()
        self._update_global_dd_throttle()

    # ── Read-only properties ──

    @property
    def equity_twd(self) -> float:
        with self._lock:
            return self._equity_twd

    @property
    def equity_peak_twd(self) -> float:
        with self._lock:
            return self._equity_peak_twd

    @property
    def maint_rate_pct(self) -> float | None:
        with self._lock:
            return self._maint_rate_pct

    @property
    def global_dd_mult(self) -> float:
        with self._lock:
            return self._global_dd_mult

    @property
    def kill_switch_active(self) -> bool:
        with self._lock:
            return self._kill_switch_active

    @property
    def kill_switch_reason(self) -> str:
        with self._lock:
            return self._kill_switch_reason

    @property
    def registrations(self) -> dict[str, CoordinatorRegistration]:
        with self._lock:
            return dict(self._registrations)

    # ── Registration ──

    def register(
        self,
        coordinator_id: str,
        coordinator: PortfolioCoordinator,
        *,
        margin_per_lot_twd: float,
        asset_class: str = "equity_index",
        enabled: bool = True,
    ) -> CoordinatorRegistration:
        """Register a ``PortfolioCoordinator`` under this account supervisor."""
        cid = str(coordinator_id or "").strip()
        if not cid:
            raise ValueError("coordinator_id must be a non-empty string")
        margin = float(margin_per_lot_twd)
        if margin < 0.0:
            raise ValueError("margin_per_lot_twd must be >= 0")

        with self._lock:
            reg = CoordinatorRegistration(
                coordinator_id=cid,
                coordinator=coordinator,
                margin_per_lot_twd=margin,
                asset_class=str(asset_class or "equity_index"),
                enabled=bool(enabled),
            )
            self._registrations[cid] = reg

            # If a kill switch or global DD throttle is already active (e.g.
            # restored across a restart), immediately protect the newly
            # registered coordinator against new entries before evaluate().
            if reg.enabled:
                if self._kill_switch_active:
                    self._apply_supervisor_pause(cid, coordinator)
                    if self._kill_switch_flatten:
                        self._apply_supervisor_risk_off(
                            cid,
                            coordinator,
                            f"kill_switch: {self._kill_switch_reason}",
                        )
                if self._global_dd_mult < 1.0 - 1e-9:
                    self._apply_global_dd_throttle(cid, coordinator)

            return reg

    def unregister(self, coordinator_id: str) -> CoordinatorRegistration | None:
        """Remove a coordinator from supervision and release supervisor-only locks."""
        with self._lock:
            reg = self._registrations.pop(coordinator_id, None)
            if reg is None:
                return None

            coord = reg.coordinator
            if not self._kill_switch_active:
                self._clear_supervisor_pause(coordinator_id, coord)
                self._clear_supervisor_risk_off(coordinator_id, coord)
                self._restore_coordinator_dd_cap(coordinator_id, coord)
            else:
                self._supervisor_paused.discard(coordinator_id)
                self._supervisor_risk_off.discard(coordinator_id)
                self._saved_risk_off.pop(coordinator_id, None)
                self._supervisor_dd_cap.pop(coordinator_id, None)
            return reg

    # ── Live Account Metrics & Drawdown Throttle ──

    def update_account_metrics(
        self,
        *,
        equity_twd: float | None = None,
        maint_rate_pct: float | None = None,
        now: datetime | None = None,
    ) -> AccountSnapshot:
        """Update live broker equity, high-water mark, and maintenance margin rate."""
        with self._lock:
            if equity_twd is not None:
                self._equity_twd = max(0.0, float(equity_twd))
                if self._equity_twd > self._equity_peak_twd:
                    self._equity_peak_twd = self._equity_twd

            if maint_rate_pct is not None:
                self._maint_rate_pct = float(maint_rate_pct)

            self._update_global_dd_throttle()
            snap = self._build_snapshot(now=_now_tpe(now))
            self._persist_snapshot(snap)
            return snap

    def _update_global_dd_throttle(self) -> float:
        """Compute account-level drawdown and staircase throttle with hysteresis."""
        if self._equity_twd > self._equity_peak_twd:
            self._equity_peak_twd = self._equity_twd

        dd_twd = max(0.0, self._equity_peak_twd - self._equity_twd)
        dd_pct = (
            dd_twd / self._equity_peak_twd if self._equity_peak_twd > 0.0 else 0.0
        )
        self._current_drawdown_twd = dd_twd
        self._current_drawdown_pct = dd_pct

        l1 = max(0.0, float(self.cfg.account_dd_l1_pct))
        l2 = max(l1, float(self.cfg.account_dd_l2_pct))
        m1 = max(0.0, min(1.0, float(self.cfg.account_dd_l1_mult)))
        m2 = max(0.0, min(m1, float(self.cfg.account_dd_l2_mult)))
        rec = max(0.0, min(0.95, float(self.cfg.account_dd_recovery_ratio)))

        cur = float(self._global_dd_mult)
        eps = 1e-9

        if l2 > 0.0 and dd_pct + eps >= l2:
            new_m = m2
        elif l1 > 0.0 and dd_pct + eps >= l1:
            if cur <= m2 + eps and l2 > 0.0 and dd_pct > l2 * rec + eps:
                new_m = m2
            else:
                new_m = m1
        else:
            if cur <= m2 + eps and l2 > 0.0 and dd_pct > l2 * rec + eps:
                new_m = m2
            elif cur <= m1 + eps and l1 > 0.0 and dd_pct > l1 * rec + eps:
                new_m = m1
            else:
                new_m = 1.0

        self._global_dd_mult = new_m
        return new_m

    # ── Non-Destructive Coordinator Control Helpers ──

    def _apply_supervisor_pause(self, cid: str, coord: PortfolioCoordinator) -> None:
        """Pause new entries on a coordinator without clobbering existing pauses/halts."""
        if not coord.guard.paused:
            coord.guard.paused = True
            self._supervisor_paused.add(cid)

    def _clear_supervisor_pause(self, cid: str, coord: PortfolioCoordinator) -> None:
        """Restore only supervisor-applied pauses; preserve local pauses and halts."""
        if cid not in self._supervisor_paused:
            return
        self._supervisor_paused.discard(cid)

        # Preserve pause if coordinator breached its own local daily loss limit.
        local_limit = int(getattr(coord.guard, "daily_loss_limit", 0) or 0)
        local_day_latch = bool(getattr(coord.guard, "_pause_day_key", ""))
        local_realized = _coordinator_realized_daily_pnl(coord)
        if local_day_latch or (local_limit > 0 and local_realized < -local_limit):
            return

        coord.guard.paused = False

    def _apply_supervisor_risk_off(
        self, cid: str, coord: PortfolioCoordinator, reason: str
    ) -> None:
        """Force ``risk_off_direction='both'`` while saving any non-supervisor state."""
        if cid not in self._supervisor_risk_off:
            if coord.overlay.risk_off_source != _SUPERVISOR_SOURCE:
                self._saved_risk_off[cid] = (
                    coord.overlay.risk_off_direction,
                    coord.overlay.risk_off_reason,
                    coord.overlay.risk_off_source,
                )
            self._supervisor_risk_off.add(cid)

        coord.overlay.risk_off_direction = "both"
        coord.overlay.risk_off_source = _SUPERVISOR_SOURCE
        coord.overlay.risk_off_reason = reason

    def _clear_supervisor_risk_off(self, cid: str, coord: PortfolioCoordinator) -> None:
        """Clear supervisor-applied risk-off without erasing streaming risk-off."""
        if cid not in self._supervisor_risk_off:
            return
        self._supervisor_risk_off.discard(cid)
        saved = self._saved_risk_off.pop(cid, None)

        if coord.overlay.risk_off_source != _SUPERVISOR_SOURCE:
            return

        if saved is not None:
            coord.overlay.risk_off_direction = saved[0]
            coord.overlay.risk_off_reason = saved[1]
            coord.overlay.risk_off_source = saved[2]
        else:
            coord.overlay.risk_off_direction = ""
            coord.overlay.risk_off_reason = ""
            coord.overlay.risk_off_source = ""

    def _apply_global_dd_throttle(self, cid: str, coord: PortfolioCoordinator) -> None:
        """Cap coordinator's ``overlay.dd_throttle_mult`` to ``global_dd_mult`` cleanly."""
        cur_mult = float(coord.overlay.dd_throttle_mult)
        g_mult = float(self._global_dd_mult)

        prev = self._supervisor_dd_cap.get(cid)
        if prev is not None:
            local_base, last_applied = prev
            # If the coordinator updated its own throttle since our last pass,
            # adopt that updated local value as the new local base.
            if abs(cur_mult - last_applied) > 1e-9:
                local_base = cur_mult
        else:
            local_base = cur_mult

        target = min(local_base, g_mult)
        coord.overlay.dd_throttle_mult = target

        if target < local_base - 1e-9:
            self._supervisor_dd_cap[cid] = (local_base, target)
        else:
            self._supervisor_dd_cap.pop(cid, None)

    def _restore_coordinator_dd_cap(
        self, cid: str, coord: PortfolioCoordinator
    ) -> None:
        prev = self._supervisor_dd_cap.pop(cid, None)
        if prev is None:
            return
        local_base, last_applied = prev
        if abs(float(coord.overlay.dd_throttle_mult) - last_applied) <= 1e-9:
            coord.overlay.dd_throttle_mult = local_base

    def _flatten_coordinator(
        self,
        cid: str,
        coord: PortfolioCoordinator,
        *,
        now: datetime,
        trigger: str,
    ) -> NetOrderIntent | None:
        """Flatten a non-halted coordinator via its standard ``rebalance()`` path."""
        if coord.guard.halted:
            logger.warning(
                "[SUPERVISOR] Skipping flatten on halted coordinator %s: %s",
                cid,
                coord.guard.halt_reason,
            )
            return None

        prev_gate = bool(coord.risk_cfg.enable_streaming_risk_gate)
        try:
            if not prev_gate:
                coord.risk_cfg.enable_streaming_risk_gate = True
            return coord.rebalance(
                price_hint=int(getattr(coord, "_last_price", 0) or 0),
                now=now,
                trigger=trigger,
            )
        except Exception as exc:
            logger.error(
                "[SUPERVISOR] Emergency flatten failed for coordinator %s: %s",
                cid,
                exc,
                exc_info=True,
            )
            return None
        finally:
            if not prev_gate:
                coord.risk_cfg.enable_streaming_risk_gate = prev_gate

    # ── Core Supervision Evaluation & Pre-Trade Gating ──

    def _compute_aggregates(
        self,
    ) -> tuple[float, float, float, float]:
        """Compute (used_margin_twd, margin_utilization, agg_daily_pnl, agg_cum_pnl)."""
        used_margin = 0.0
        agg_daily_pnl = 0.0
        agg_cum_pnl = 0.0

        for reg in self._registrations.values():
            if not reg.enabled:
                continue
            coord = reg.coordinator
            qty = abs(int(getattr(coord, "current_real_net_qty", 0) or 0))
            used_margin += qty * reg.margin_per_lot_twd
            agg_daily_pnl += (
                _coordinator_realized_daily_pnl(coord)
                + _coordinator_unrealized_pnl(coord)
            )
            agg_cum_pnl += _coordinator_cum_pnl(coord)

        if self._equity_twd > 0.0:
            margin_util = used_margin / self._equity_twd
        else:
            margin_util = 1.0 if used_margin > 0.0 else 0.0

        return used_margin, margin_util, agg_daily_pnl, agg_cum_pnl

    def evaluate(self, now: datetime | None = None) -> AccountSnapshot:
        """Evaluate global risk across all coordinators, enforce controls, and persist."""
        with self._lock:
            moment = _now_tpe(now)
            used_margin, margin_util, agg_daily_pnl, _agg_cum_pnl = (
                self._compute_aggregates()
            )
            self._update_global_dd_throttle()

            critical_maint = (
                self._maint_rate_pct is not None
                and self._maint_rate_pct < self.cfg.critical_maint_rate_pct
            )
            low_maint = (
                self._maint_rate_pct is not None
                and self._maint_rate_pct < self.cfg.min_maint_rate_pct
            )
            daily_loss_hit = (
                self.cfg.account_daily_loss_limit_ntd > 0.0
                and (-agg_daily_pnl) >= self.cfg.account_daily_loss_limit_ntd
            )
            margin_cap_hit = (
                self._equity_twd <= 0.0
                or margin_util + 1e-9 >= self.cfg.max_total_margin_ratio
            )

            reasons: list[str] = []
            if self._kill_switch_active:
                reasons.append(f"kill_switch({self._kill_switch_reason})")
            if critical_maint and self._maint_rate_pct is not None:
                reasons.append(
                    f"critical_maint_rate({self._maint_rate_pct:.1f}%<{self.cfg.critical_maint_rate_pct:.1f}%)"
                )
            elif low_maint and self._maint_rate_pct is not None:
                reasons.append(
                    f"low_maint_rate({self._maint_rate_pct:.1f}%<{self.cfg.min_maint_rate_pct:.1f}%)"
                )
            if daily_loss_hit:
                reasons.append(
                    f"account_daily_loss({agg_daily_pnl:,.0f}<=-{self.cfg.account_daily_loss_limit_ntd:,.0f})"
                )
            if margin_cap_hit:
                if self._equity_twd <= 0.0:
                    reasons.append("non_positive_equity")
                else:
                    reasons.append(
                        f"margin_utilization({margin_util:.1%}>={self.cfg.max_total_margin_ratio:.1%})"
                    )

            entries_blocked = bool(reasons)
            entries_blocked_reason = "; ".join(reasons)
            self._entries_blocked = entries_blocked
            self._entries_blocked_reason = entries_blocked_reason

            should_emergency_flatten = critical_maint or (
                self._kill_switch_active and self._kill_switch_flatten
            )
            emergency_reason = (
                f"kill_switch: {self._kill_switch_reason}"
                if self._kill_switch_active
                else (
                    f"critical_maint_rate: {self._maint_rate_pct:.1f}% < {self.cfg.critical_maint_rate_pct:.1f}%"
                    if critical_maint and self._maint_rate_pct is not None
                    else ""
                )
            )

            for cid, reg in self._registrations.items():
                if not reg.enabled:
                    continue
                coord = reg.coordinator

                # 1 & 2. Emergency flatten / entry pause controls
                if should_emergency_flatten:
                    newly_emergency = cid not in self._supervisor_risk_off
                    self._apply_supervisor_pause(cid, coord)
                    self._apply_supervisor_risk_off(cid, coord, emergency_reason)
                    if not coord.guard.halted and (
                        coord.current_real_net_qty != 0 or newly_emergency
                    ):
                        trigger = (
                            "supervisor_kill_switch"
                            if self._kill_switch_active
                            else "supervisor_critical_maint_rate"
                        )
                        self._flatten_coordinator(
                            cid, coord, now=moment, trigger=trigger
                        )
                else:
                    self._clear_supervisor_risk_off(cid, coord)
                    if entries_blocked:
                        self._apply_supervisor_pause(cid, coord)
                    else:
                        self._clear_supervisor_pause(cid, coord)

                # 3. Global drawdown throttle propagation
                self._apply_global_dd_throttle(cid, coord)

            snap = self._build_snapshot(
                now=moment,
                entries_blocked=entries_blocked,
                entries_blocked_reason=entries_blocked_reason,
            )
            self._persist_snapshot(snap)
            return snap

    def check_order_allowed(
        self, coordinator_id: str, intent: NetOrderIntent
    ) -> tuple[bool, str]:
        """Serialized pre-trade risk gate eliminating cross-coordinator margin races.

        Risk-reducing orders (``intent.is_risk_reducing == True``) are ALWAYS
        permitted unless the coordinator itself is broker-halted.
        """
        with self._lock:
            reg = self._registrations.get(coordinator_id)
            if reg is None:
                return False, f"unknown coordinator: {coordinator_id}"

            coord = reg.coordinator
            if coord.guard.halted:
                reason = coord.guard.halt_reason or "halted"
                return False, f"coordinator halted: {reason}"

            if intent.is_risk_reducing:
                return True, ""

            if not reg.enabled:
                return False, f"coordinator disabled: {coordinator_id}"

            if self._kill_switch_active:
                return False, f"kill_switch active: {self._kill_switch_reason}"

            if self._maint_rate_pct is not None:
                if self._maint_rate_pct < self.cfg.critical_maint_rate_pct:
                    return (
                        False,
                        f"critical maintenance margin rate: {self._maint_rate_pct:.1f}% < "
                        f"{self.cfg.critical_maint_rate_pct:.1f}%",
                    )
                if self._maint_rate_pct < self.cfg.min_maint_rate_pct:
                    return (
                        False,
                        f"maintenance margin rate below minimum: {self._maint_rate_pct:.1f}% < "
                        f"{self.cfg.min_maint_rate_pct:.1f}%",
                    )

            used_margin, _margin_util, agg_daily_pnl, _agg_cum = (
                self._compute_aggregates()
            )

            if (
                self.cfg.account_daily_loss_limit_ntd > 0.0
                and (-agg_daily_pnl) >= self.cfg.account_daily_loss_limit_ntd
            ):
                return (
                    False,
                    f"account daily loss limit reached: {agg_daily_pnl:,.0f} <= "
                    f"-{self.cfg.account_daily_loss_limit_ntd:,.0f} TWD",
                )

            if self._equity_twd <= 0.0:
                return False, "account equity is non-positive"

            delta_lots = abs(int(intent.target_net_qty)) - abs(
                int(intent.current_net_qty)
            )
            projected_delta_margin = max(0, delta_lots) * reg.margin_per_lot_twd
            projected_margin = used_margin + projected_delta_margin
            projected_ratio = projected_margin / self._equity_twd

            if projected_ratio > self.cfg.max_total_margin_ratio + 1e-9:
                return (
                    False,
                    f"projected margin utilization {projected_ratio:.1%} > "
                    f"max {self.cfg.max_total_margin_ratio:.1%}",
                )

            return True, ""

    def wrap_executor(
        self,
        coordinator_id: str,
        executor: Callable[[NetOrderIntent], str | None],
    ) -> Callable[[NetOrderIntent], str | None]:
        """Wrap a coordinator's broker executor with atomic ``check_order_allowed`` gating."""

        def _guarded(intent: NetOrderIntent) -> str | None:
            with self._lock:
                allowed, reason = self.check_order_allowed(coordinator_id, intent)
                if not allowed:
                    logger.warning(
                        "[SUPERVISOR] Blocked order on %s (%s %d): %s",
                        coordinator_id,
                        intent.buy_sell,
                        intent.qty,
                        reason,
                    )
                    return None
                return executor(intent)

        return _guarded

    # ── Kill Switch & Lifecycle ──

    def trigger_kill_switch(
        self,
        reason: str,
        *,
        flatten_all: bool = True,
        now: datetime | None = None,
    ) -> AccountSnapshot:
        """Activate persistent Global Kill Switch and optionally flatten all coordinators."""
        with self._lock:
            moment = _now_tpe(now)
            self._kill_switch_active = True
            self._kill_switch_reason = str(reason or "manual_kill_switch")
            self._kill_switch_flatten = bool(flatten_all)
            self._entries_blocked = True
            self._entries_blocked_reason = f"kill_switch({self._kill_switch_reason})"

            # Persist kill switch latch BEFORE attempting broker flattens so a crash
            # mid-flatten never loses the kill switch state.
            self._persist_snapshot(self._build_snapshot(now=moment))
            return self.evaluate(now=moment)

    def reset_kill_switch(self, now: datetime | None = None) -> AccountSnapshot:
        """Explicitly clear the Global Kill Switch and re-evaluate coordinator controls."""
        with self._lock:
            self._kill_switch_active = False
            self._kill_switch_reason = ""
            self._kill_switch_flatten = True
            return self.evaluate(now=now)

    def stop_all(
        self,
        *,
        keep_position: bool = False,
        now: datetime | None = None,
    ) -> AccountSnapshot:
        """Cleanly stop all registered coordinators and write final atomic snapshot."""
        with self._lock:
            moment = _now_tpe(now)
            for cid, reg in self._registrations.items():
                try:
                    reg.coordinator.stop_all(keep_position=keep_position, now=moment)
                except Exception as exc:
                    logger.warning(
                        "[SUPERVISOR] Error stopping coordinator %s: %s", cid, exc
                    )
            snap = self._build_snapshot(now=moment)
            self._persist_snapshot(snap)
            return snap

    # ── Snapshot & Atomic Persistence ──

    def snapshot(self, now: datetime | None = None) -> AccountSnapshot:
        """Return a read-only ``AccountSnapshot`` without mutating coordinators."""
        with self._lock:
            return self._build_snapshot(now=_now_tpe(now))

    def _build_snapshot(
        self,
        *,
        now: datetime,
        entries_blocked: bool | None = None,
        entries_blocked_reason: str | None = None,
    ) -> AccountSnapshot:
        used_margin, margin_util, agg_daily_pnl, agg_cum_pnl = (
            self._compute_aggregates()
        )
        blocked = (
            self._entries_blocked if entries_blocked is None else bool(entries_blocked)
        )
        blocked_reason = (
            self._entries_blocked_reason
            if entries_blocked_reason is None
            else str(entries_blocked_reason)
        )

        coord_rows: list[dict[str, Any]] = []
        for cid, reg in self._registrations.items():
            c = reg.coordinator
            net_qty = int(getattr(c, "current_real_net_qty", 0) or 0)
            c_margin = abs(net_qty) * reg.margin_per_lot_twd
            c_realized = _coordinator_realized_daily_pnl(c)
            c_unrealized = _coordinator_unrealized_pnl(c)
            c_cum_realized = float(
                getattr(c.overlay, "cumulative_realized_pnl_twd", 0.0) or 0.0
            )
            coord_rows.append(
                {
                    "coordinator_id": cid,
                    "symbol": str(getattr(c.risk_cfg, "symbol", "")),
                    "asset_class": reg.asset_class,
                    "enabled": reg.enabled,
                    "execution_mode": str(getattr(c, "execution_mode", "paper")),
                    "current_real_net_qty": net_qty,
                    "margin_per_lot_twd": round(reg.margin_per_lot_twd, 2),
                    "used_margin_twd": round(c_margin, 2),
                    "realized_daily_pnl_twd": round(c_realized, 2),
                    "unrealized_pnl_twd": round(c_unrealized, 2),
                    "daily_pnl_twd": round(c_realized + c_unrealized, 2),
                    "cum_pnl_twd": round(c_cum_realized + c_unrealized, 2),
                    "dd_throttle_mult": round(float(c.overlay.dd_throttle_mult), 4),
                    "guard_halted": bool(c.guard.halted),
                    "guard_paused": bool(c.guard.paused),
                    "supervisor_paused": cid in self._supervisor_paused,
                    "supervisor_risk_off": cid in self._supervisor_risk_off,
                    "risk_off_direction": str(c.overlay.risk_off_direction or ""),
                }
            )

        return AccountSnapshot(
            updated_at=now.isoformat(timespec="seconds"),
            account_id=self.cfg.account_id,
            equity_twd=self._equity_twd,
            used_margin_twd=used_margin,
            margin_utilization=margin_util,
            maint_rate_pct=self._maint_rate_pct,
            aggregate_daily_pnl_twd=agg_daily_pnl,
            aggregate_cum_pnl_twd=agg_cum_pnl,
            equity_peak_twd=self._equity_peak_twd,
            current_drawdown_twd=self._current_drawdown_twd,
            current_drawdown_pct=self._current_drawdown_pct,
            global_dd_mult=self._global_dd_mult,
            kill_switch_active=self._kill_switch_active,
            kill_switch_reason=self._kill_switch_reason,
            entries_blocked=blocked,
            entries_blocked_reason=blocked_reason,
            coordinators=coord_rows,
        )

    def _persist_snapshot(self, snap: AccountSnapshot) -> None:
        try:
            _atomic_write_json(self.state_path, snap.to_dict())
        except OSError:
            logger.warning(
                "[SUPERVISOR] Failed to persist state to %s",
                self.state_path,
                exc_info=True,
            )

    def _restore_state(self) -> None:
        """Restore persisted high-water mark, kill switch, and DD throttle on startup."""
        if not self.state_path.is_file():
            return
        try:
            raw = json.loads(self.state_path.read_text(encoding="utf-8"))
            if not isinstance(raw, dict):
                return
            persisted_peak = float(raw.get("equity_peak_twd", 0.0) or 0.0)
            if persisted_peak > self._equity_peak_twd:
                self._equity_peak_twd = persisted_peak

            self._kill_switch_active = bool(raw.get("kill_switch_active", False))
            self._kill_switch_reason = str(raw.get("kill_switch_reason", "") or "")
            if self._kill_switch_active:
                self._entries_blocked = True
                self._entries_blocked_reason = (
                    f"kill_switch({self._kill_switch_reason})"
                )

            persisted_dd_mult = raw.get("global_dd_mult")
            if persisted_dd_mult is not None:
                val = float(persisted_dd_mult)
                if 0.0 < val <= 1.0:
                    self._global_dd_mult = val
        except Exception:
            logger.warning(
                "[SUPERVISOR] Could not restore state from %s",
                self.state_path,
                exc_info=True,
            )
