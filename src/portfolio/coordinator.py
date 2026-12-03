"""Single-SKCOM Multi-Sleeve Portfolio Coordinator.

Replaces N redundant SKCOM processes with ONE coordinator that:
  1. Fans out ONE 1-min bar / tick / Best-5 feed to N independent
     ``LiveRunner`` / ``RegimeSwitchingRunner`` sleeves (each keeping its own
     ``data/live/<sleeve_dir>/`` for dashboard, monitor, and Saturday evo).
  2. Runs ONE Mode B Portfolio Regime Overlay (``RegimeManager`` at NIGHT 04:58
     and optional DAY 13:45) + ONE ``LocalPushClient`` / ``MicrostructureMonitor``
     / ``signal.json`` / ``events.json`` risk gate.
  3. Aggregates fractional sleeve weights, deduplicates identical strategies,
     internally nets opposing longs & shorts at zero cost, enforces account-wide
     ``max_net_lots`` & ``daily_loss_limit_ntd``, and emits ONE single net
     ``NetOrderIntent`` per change to the broker executor.
  4. Reconciles ``current_real_net_qty`` directly against the single SKCOM
     account OpenInterest (sole owner — no multi-process shared-book guessing).
"""

from __future__ import annotations

import json
import logging
import os
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable

from ..backtest.broker import OrderSide
from ..evolution.family_roster import daily_pnl_series
from ..live.live_runner import LiveRunner, LiveState
from ..live.trading_guard import TradingGuard, trading_day_key
from ..market_data.models import Bar
from ..news.event_calendar import active_event, load_events
from ..news.regime_vote import read_all_regime_votes
from ..news.signal_file import SignalLedger, read_signal
from ..news.streaming.bus import LocalPushClient, SignalEvent
from ..news.streaming.microstructure import (
    MicrostructureConfig,
    MicrostructureMonitor,
    parse_com_best5_args,
)
from ..regime.manager import RegimeManager
from ..regime.state_machine import RegimeConfig
from ..regime.switch_logic import classification_due
from .models import (
    NetAllocationPlan,
    NetOrderIntent,
    PortfolioOverlayState,
    PortfolioRiskConfig,
    PortfolioSnapshot,
    SleeveSpec,
    SleeveStateSnapshot,
)
from .overlay import (
    compute_causal_inv_vol_multipliers,
    compute_net_target,
    session_from_dt,
    update_drawdown_throttle,
)

logger = logging.getLogger(__name__)

_TZ_TPE = timezone(timedelta(hours=8))
STATE_FILENAME = "portfolio_state.json"
NET_ORDERS_FILENAME = "net_orders.jsonl"


def _now_tpe(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(_TZ_TPE)
    return now.replace(tzinfo=_TZ_TPE) if now.tzinfo is None else now


def _atomic_write_json(path: str | os.PathLike, data: dict[str, Any]) -> None:
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = f"{target}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, target)


def _signed_runner_position(runner: LiveRunner) -> int:
    sz = int(getattr(runner.broker, "position_size", 0) or 0)
    if sz <= 0:
        return 0
    side = getattr(runner.broker, "position_side", None)
    if side == OrderSide.SHORT:
        return -sz
    return sz


def _is_risk_reducing(current_net: int, target_net: int) -> bool:
    """True when moving from current_net -> target_net reduces or flattens exposure."""
    if target_net == 0:
        return current_net != 0
    # Same sign and strictly smaller magnitude
    if (current_net > 0 and target_net > 0) or (current_net < 0 and target_net < 0):
        return abs(target_net) < abs(current_net)
    return False


class PortfolioCoordinator:
    """Single-SKCOM multi-sleeve execution & risk coordinator."""

    def __init__(
        self,
        *,
        risk_config: PortfolioRiskConfig,
        specs: list[SleeveSpec],
        sleeves: dict[str, LiveRunner],
        state_dir: str | os.PathLike,
        execution_mode: str = "paper",      # "paper" | "auto"
        net_broker_executor: Callable[[NetOrderIntent], str | None] | None = None,
        regime_config: RegimeConfig | None = None,
        microstructure_config: MicrostructureConfig | None = None,
        signal_path: str = "",
        events_path: str = "",
        regime_vote_path: str = "",
        calendar_min_severity: str = "high",
        max_signal_age_sec: int = 900,
    ) -> None:
        self.risk_cfg = risk_config
        self.specs = list(specs)
        self._spec_by_id = {s.sleeve_id: s for s in self.specs}
        self.sleeves = dict(sleeves)
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self.execution_mode = execution_mode if execution_mode in ("paper", "auto") else "paper"
        self._executor = net_broker_executor

        self.guard = TradingGuard(daily_loss_limit=int(risk_config.daily_loss_limit_ntd))
        self.overlay = PortfolioOverlayState()
        self._restore_drawdown_state()
        self.microstructure = MicrostructureMonitor(
            microstructure_config or MicrostructureConfig(),
            symbol=risk_config.symbol,
        )

        # Shared 1m bars buffer for portfolio-level Mode B RegimeManager
        self._bars_1m: list[Bar] = []
        self._last_price: int = 0
        self.current_real_net_qty: int = 0
        # Accepted real order whose fill is not confirmed yet. The net book
        # stays put until a seq-matched deal or a fresh OpenInterest read.
        self._pending_order: dict[str, Any] | None = None
        # Set by a test executor that stands in for an already-filled order.
        self._accept_as_fill: bool = False
        # OpenInterest generations at or below this are not newer than our
        # last own fill (or the snapshot already in hand when we sent).
        self._oi_trusted_gen: int = -1
        self._realized_net_pnl_twd: float = 0.0
        self._avg_real_entry_price: float = 0.0
        self._last_plan: NetAllocationPlan | None = None
        self._last_trading_day: str = ""
        self._latest_micro_event: SignalEvent | None = None
        self._suppress_orders: bool = False

        # Streaming & bridge file inputs
        self._push_client: LocalPushClient | None = None
        self._signal_path = str(signal_path or "")
        self._events_path = str(events_path or "")
        self._regime_vote_path = str(regime_vote_path or "")
        self._calendar_min_severity = str(calendar_min_severity or "high")
        self._max_signal_age_sec = int(max_signal_age_sec or 900)
        self._signal_ledger = (
            SignalLedger(str(self.state_dir / "portfolio_signal_ledger.json"))
            if self._signal_path
            else None
        )
        self._vote_ledger_path = str(self.state_dir / "portfolio_vote_ledger.json")
        self._last_file_poll_mono: float = 0.0

        # Mode B Portfolio RegimeManager (optional)
        self.regime_manager: RegimeManager | None = None
        if regime_config is not None and regime_config.enabled:
            self.regime_manager = RegimeManager(
                bot_dir=str(self.state_dir),
                cfg=regime_config,
                bars_provider=lambda: list(self._bars_1m),
            )
            self.regime_manager.ensure_initial_state()
            eff = getattr(self.regime_manager._state, "effective_regime", "")
            if eff:
                self.overlay.regime = eff
                self.overlay.regime_source = "restored"

        # Cumulative operational telemetry (proves real netting & dedup savings!)
        self._prev_sleeve_positions: dict[str, int] = {
            sid: _signed_runner_position(r) for sid, r in self.sleeves.items()
        }
        self._stats: dict[str, Any] = {
            "bars_processed": 0,
            "ticks_processed": 0,
            "best5_processed": 0,
            "gross_sleeve_transitions": 0,
            "net_orders_emitted": 0,
            "net_lots_traded": 0,
            "cumulative_netted_lots_saved": 0.0,
            "cumulative_deduped_lots_saved": 0.0,
            "estimated_cost_saved_twd": 0.0,
            "blocked_orders": 0,
        }
        self._listeners: dict[str, list[Callable]] = {
            "on_net_order": [],
            "on_status": [],
            "on_microstructure": [],
        }

    # ── Event hooks & streaming attachment ──

    def on(self, event: str, cb: Callable) -> None:
        if event in self._listeners:
            self._listeners[event].append(cb)

    def _emit(self, event: str, payload: Any) -> None:
        for cb in self._listeners.get(event, ()):
            try:
                cb(payload)
            except Exception:
                logger.debug("PortfolioCoordinator listener %s failed", event, exc_info=True)

    def attach_streaming_bus(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 18765,
        push_client: LocalPushClient | None = None,
    ) -> None:
        if push_client is not None:
            self._push_client = push_client
        elif host and port:
            cli = LocalPushClient(host=host, port=int(port))
            cli.start()
            self._push_client = cli

    def set_regime(self, regime: str, *, source: str = "manual", now: datetime | None = None) -> None:
        """Update Mode B portfolio regime overlay and immediately re-evaluate target."""
        moment = _now_tpe(now)
        self.overlay.regime = str(regime or "transitional")
        self.overlay.regime_source = source
        self.overlay.regime_updated_at = moment.isoformat(timespec="seconds")
        self._emit("on_status", f"[PORTFOLIO] Regime -> {self.overlay.regime} ({source})")

    def set_n4_family_multipliers(self, multipliers: dict[str, float]) -> None:
        self.overlay.n4_family_multipliers = {
            str(k): max(0.0, float(v)) for k, v in (multipliers or {}).items()
        }

    def _restore_drawdown_state(self) -> None:
        """Restore persisted portfolio drawdown throttle state across restarts."""
        st_path = self.state_dir / STATE_FILENAME
        if not st_path.is_file():
            return
        try:
            raw = json.loads(st_path.read_text(encoding="utf-8"))
            ov = raw.get("overlay") if isinstance(raw, dict) else None
            if not isinstance(ov, dict):
                return
            self.overlay.equity_peak_twd = float(ov.get("equity_peak_twd", 0.0) or 0.0)
            self.overlay.cumulative_realized_pnl_twd = float(
                ov.get("cumulative_realized_pnl_twd", 0.0) or 0.0
            )
            self.overlay.current_drawdown_twd = float(
                ov.get("current_drawdown_twd", 0.0) or 0.0
            )
            self.overlay.dd_throttle_mult = float(ov.get("dd_throttle_mult", 1.0) or 1.0)
            update_drawdown_throttle(self.overlay, self.risk_cfg)
        except Exception:
            logger.debug("Could not restore drawdown state from %s", st_path, exc_info=True)

    def refresh_inv_vol_weights(self, *, now: datetime | None = None) -> dict[str, float]:
        """Recompute strictly causal inverse-volatility multipliers for real sleeves."""
        if not self.risk_cfg.enable_inv_vol_weights:
            self.overlay.inv_vol_multipliers = {}
            return {}
        moment = _now_tpe(now)
        real_ids = [
            s.sleeve_id
            for s in self.specs
            if s.enabled and s.execution_mode == "real" and s.sleeve_id in self.sleeves
        ]
        daily_by_sleeve = {
            sid: daily_pnl_series(getattr(self.sleeves[sid].broker, "trades", ()))
            for sid in real_ids
        }
        mults = compute_causal_inv_vol_multipliers(
            daily_by_sleeve,
            real_ids,
            as_of_date=moment.strftime("%Y-%m-%d"),
            lookback_days=self.risk_cfg.inv_vol_lookback_days,
            min_daily_sd_twd=self.risk_cfg.inv_vol_min_daily_sd_twd,
            min_mult=self.risk_cfg.inv_vol_min_mult,
            max_mult=self.risk_cfg.inv_vol_max_mult,
        )
        self.overlay.inv_vol_multipliers = mults
        return mults

    def start_all(self, *, now: datetime | None = None) -> None:
        """Mark all sleeves RUNNING and initialize causal Risk Parity weights."""
        for runner in self.sleeves.values():
            if runner.state != LiveState.RUNNING:
                runner.state = LiveState.RUNNING
            # stop() releases this lock. Acquire here so the two match.
            runner.acquire_lock()
        self.refresh_inv_vol_weights(now=now)

    def set_suppress_strategy(self, suppress: bool) -> None:
        """Suppress strategy entries/net orders during SKCOM history tick catchup."""
        flag = bool(suppress)
        self._suppress_orders = flag
        for runner in self.sleeves.values():
            runner.suppress_strategy = flag

    def reload_saved_bars(self) -> int:
        """Reload persisted 1-min bars across all sleeves for warm startup."""
        total = 0
        for sid, runner in self.sleeves.items():
            try:
                n = int(runner.reload_1m_bars() or 0)
                total += n
            except Exception as exc:
                logger.warning("[PORTFOLIO] Sleeve %s reload_1m_bars failed: %s", sid, exc)
        return total

    # ── Single-Feed Market Data Fan-Out ──

    def on_1m_bar(self, bar: Bar, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Fan out ONE 1-min bar to all sleeves, then reconcile net target."""
        self._bars_1m.append(bar)
        if len(self._bars_1m) > 20_000:
            self._bars_1m = self._bars_1m[-15_000:]
        self._last_price = int(round(bar.close))
        self._stats["bars_processed"] += 1

        # Roll daily loss pause latch across 15:00 TPE trading day boundary
        bar_tpe = _now_tpe(now or bar.dt)
        day_k = trading_day_key(bar_tpe)
        if self._last_trading_day and day_k != self._last_trading_day:
            self.guard.roll_day(day_k)
            self._realized_net_pnl_twd = 0.0
            self.refresh_inv_vol_weights(now=bar_tpe)
            # Auto-expire previous session's risk_off at session roll
            if self.overlay.risk_off_direction:
                self.overlay.risk_off_direction = ""
                self.overlay.risk_off_reason = ""
                self.overlay.risk_off_source = ""
        self._last_trading_day = day_k

        for sid, runner in self.sleeves.items():
            spec = self._spec_by_id.get(sid)
            if spec is not None and not spec.enabled:
                continue
            try:
                runner.feed_1m_bar(bar)
            except Exception as exc:
                logger.warning("[PORTFOLIO] Sleeve %s feed_1m_bar failed: %s", sid, exc)

        if self._suppress_orders:
            return None
        return self.rebalance(price_hint=self._last_price, now=bar_tpe, trigger="bar")

    def on_tick(
        self,
        price: int,
        qty: int = 1,
        *,
        bid: int = 0,
        ask: int = 0,
        tick_dt: str = "",
        now: datetime | None = None,
    ) -> NetOrderIntent | None:
        """Fan out ONE live tick to sleeve TP/SL monitors + MicrostructureMonitor."""
        self._last_price = int(price)
        self._stats["ticks_processed"] += 1
        moment = _now_tpe(now)

        # Microstructure aggressive sweep check (runs ONCE for the entire fleet!)
        b5 = self.microstructure.latest_best5
        use_bid = float(bid) if bid > 0 else (b5.best_bid if b5 else 0.0)
        use_ask = float(ask) if ask > 0 else (b5.best_ask if b5 else 0.0)
        if qty > 0 and (use_bid > 0 or use_ask > 0):
            ev = self.microstructure.on_tick(float(price), int(qty), use_bid, use_ask, moment)
            if ev is not None:
                self._latest_micro_event = ev
                self._emit("on_microstructure", ev)

        if self._suppress_orders:
            return None

        any_exit = False
        for sid, runner in self.sleeves.items():
            spec = self._spec_by_id.get(sid)
            if spec is not None and not spec.enabled:
                continue
            try:
                res = runner.check_tick_exit(int(price), tick_dt=tick_dt)
                if res is not None:
                    any_exit = True
            except Exception as exc:
                logger.warning("[PORTFOLIO] Sleeve %s check_tick_exit failed: %s", sid, exc)

        if any_exit:
            return self.rebalance(price_hint=int(price), now=moment, trigger="tick_exit")
        return None

    def on_best5(self, raw_args: tuple, *, price_scale: float = 100.0, now: datetime | None = None) -> SignalEvent | None:
        """Process ONE SKCOM Best-5 snapshot on the main thread."""
        self._stats["best5_processed"] += 1
        moment = _now_tpe(now)
        snap = parse_com_best5_args(raw_args, symbol=self.risk_cfg.symbol, price_scale=price_scale, now=moment)
        if snap is None:
            return None
        ev = self.microstructure.on_best5(snap)
        if ev is not None:
            self._latest_micro_event = ev
            self._emit("on_microstructure", ev)
            self._emit("on_status", f"[PORTFOLIO MICRO] {ev.direction}: {ev.reason}")
        return ev

    # ── Streaming Risk Gate & Regime Overlay Polls ──

    def _apply_risk_off_event(self, source: str, direction: str, severity: str, reason: str) -> None:
        sev = (severity or "").strip().lower()
        d = (direction or "").strip().lower()
        # Critical or directionless risk_off clamps BOTH legs; directional clamps conflicting leg
        eff_dir = "both" if (sev == "critical" or d not in ("bearish", "bullish")) else d
        self.overlay.risk_off_direction = eff_dir
        self.overlay.risk_off_source = source or "STREAM"
        self.overlay.risk_off_reason = reason
        self._emit("on_status", f"[PORTFOLIO] risk_off ({eff_dir}) from {source}: {reason}")

    def on_streaming_poll(self, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Sub-second non-blocking drain of LocalPushClient + optional bridge files."""
        moment = _now_tpe(now)
        changed = False

        # 1. Drain LocalPushClient (<1s path)
        if self._push_client is not None:
            try:
                events = self._push_client.drain_events()
            except Exception:
                events = []
            for ev in events:
                if ev.event_type == "risk_off":
                    self._apply_risk_off_event(ev.source, ev.direction, ev.severity, ev.reason)
                    changed = True
                elif ev.event_type == "clear":
                    self.overlay.risk_off_direction = ""
                    self.overlay.risk_off_reason = ""
                    self.overlay.risk_off_source = ""
                    self._emit("on_status", f"[PORTFOLIO] clear from {ev.source}: {ev.reason}")
                    changed = True
                elif ev.event_type == "microstructure":
                    self._latest_micro_event = ev
                    self._emit("on_microstructure", ev)

        # 2. File fallback (signal.json + events.json calendar)
        mono = time.monotonic()
        if (self._signal_path or self._events_path) and (
            now is not None or (mono - self._last_file_poll_mono) >= 5.0
        ):
            self._last_file_poll_mono = mono
            if self._signal_path:
                sig, _rej = read_signal(
                    self._signal_path, now=moment, max_age_sec=self._max_signal_age_sec
                )
                if sig is not None:
                    seen = self._signal_ledger is not None and self._signal_ledger.is_consumed(sig.signal_id)
                    if not seen:
                        if self._signal_ledger is not None:
                            self._signal_ledger.mark_consumed(sig.signal_id)
                        if sig.action == "risk_off":
                            self._apply_risk_off_event(sig.source, sig.direction, sig.severity, sig.reason)
                            changed = True
                        elif sig.action == "clear":
                            self.overlay.risk_off_direction = ""
                            self.overlay.risk_off_reason = ""
                            self.overlay.risk_off_source = ""
                            changed = True

            if self._events_path:
                ev_list, _err = load_events(self._events_path)
                act = active_event(ev_list, now=moment, min_severity=self._calendar_min_severity)
                if act is not None:
                    if not self.overlay.calendar_sit_out:
                        self.overlay.calendar_sit_out = True
                        self.overlay.calendar_event_name = act.name
                        self._emit("on_status", f"[PORTFOLIO] Calendar sit-out: {act.name}")
                        changed = True
                elif self.overlay.calendar_sit_out:
                    self.overlay.calendar_sit_out = False
                    self.overlay.calendar_event_name = ""
                    self._emit("on_status", "[PORTFOLIO] Calendar sit-out ended")
                    changed = True

        if changed:
            return self.rebalance(price_hint=self._last_price, now=moment, trigger="streaming_poll")
        return None

    def on_regime_poll(self, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Run Mode B portfolio RegimeManager + any RegimeSwitchingRunner sleeves."""
        moment = _now_tpe(now)
        changed = False

        # 1. Top-level Mode B portfolio regime classifier (04:58 NIGHT + optional 13:45 DAY)
        if self.regime_manager is not None:
            last_key = self.regime_manager._state.last_assessed
            # DAY catch-up in the 13:45-15:00 gap hides an unassessed NIGHT
            # (the same bug #412 fixed). NIGHT only.
            sess = classification_due(moment, last_key, include_day_session=False)
            if sess is not None:
                votes = []
                if self._regime_vote_path:
                    votes, _ = read_all_regime_votes(
                        self._regime_vote_path,
                        now=moment,
                        ledger_path=self._vote_ledger_path,
                    )
                rec = self.regime_manager.classify_session(
                    sess.open_date,
                    sess.slot,
                    vote_directions=[v.direction for v in votes],
                    vote_sources=[f"{v.source or '?'}:{v.direction}" for v in votes],
                )
                if rec is not None:
                    new_eff = self.regime_manager._state.effective_regime
                    if new_eff != self.overlay.regime:
                        self.set_regime(new_eff, source=f"{sess.slot.lower()}_{sess.open_date}", now=moment)
                        changed = True

        # 2. Poll any child RegimeSwitchingRunner sleeves too (Mode A + B hybrid!)
        for sid, runner in self.sleeves.items():
            if hasattr(runner, "on_status_poll"):
                try:
                    runner.on_status_poll(now=moment)
                    changed = True
                except Exception as exc:
                    logger.warning("[PORTFOLIO] Regime sleeve %s poll error: %s", sid, exc)

        if changed:
            return self.rebalance(price_hint=self._last_price, now=moment, trigger="regime_poll")
        return None

    # ── Netting, Unified Risk Gating & Execution ──

    def _collect_sleeve_positions(self) -> tuple[dict[str, int], dict[str, str]]:
        pos_map: dict[str, int] = {}
        strat_map: dict[str, str] = {}
        for sid, runner in self.sleeves.items():
            cur = _signed_runner_position(runner)
            prev = self._prev_sleeve_positions.get(sid, 0)
            if cur != prev:
                spec = self._spec_by_id.get(sid)
                if spec is not None and spec.execution_mode == "real":
                    self._stats["gross_sleeve_transitions"] += abs(cur - prev)
                self._prev_sleeve_positions[sid] = cur
            pos_map[sid] = cur
            strat_map[sid] = getattr(runner.strategy, "display_name", "") or runner.strategy.__class__.__name__
        return pos_map, strat_map

    def _update_simulated_net_pnl(self, delta_qty: int, fill_price: int, now: datetime) -> None:
        """Track realized net P&L on the consolidated real book for daily_loss_limit."""
        if fill_price <= 0 or delta_qty == 0:
            return
        cur = self.current_real_net_qty
        pv = int(self.risk_cfg.point_value)
        cost_half = float(self.risk_cfg.cost_per_rt_twd) / 2.0

        # Closing / reducing portion realizes PnL
        if cur != 0 and ((cur > 0 and delta_qty < 0) or (cur < 0 and delta_qty > 0)):
            closed = min(abs(cur), abs(delta_qty))
            direction = 1 if cur > 0 else -1
            pnl = (fill_price - self._avg_real_entry_price) * direction * closed * pv - (cost_half * 2 * closed)
            self._realized_net_pnl_twd += pnl
            self.guard.update_pnl(
                int(round(self._realized_net_pnl_twd)),
                day_key=trading_day_key(now),
            )
            prev_thr = self.overlay.dd_throttle_mult
            self.overlay.cumulative_realized_pnl_twd += pnl
            new_thr = update_drawdown_throttle(self.overlay, self.risk_cfg)
            if abs(new_thr - prev_thr) > 1e-6:
                self._emit(
                    "on_status",
                    f"[PORTFOLIO DD THROTTLE] {prev_thr:.2f}x -> {new_thr:.2f}x "
                    f"(dd={self.overlay.current_drawdown_twd:,.0f} NTD)",
                )

        new_net = cur + delta_qty
        if new_net == 0:
            self._avg_real_entry_price = 0.0
        elif cur == 0 or (cur > 0 and new_net < 0) or (cur < 0 and new_net > 0):
            self._avg_real_entry_price = float(fill_price)
        elif abs(new_net) > abs(cur):
            # Adding to same side: weighted average entry price
            added = abs(new_net) - abs(cur)
            self._avg_real_entry_price = (
                (self._avg_real_entry_price * abs(cur) + fill_price * added) / abs(new_net)
            )

    def rebalance(
        self,
        *,
        price_hint: int = 0,
        now: datetime | None = None,
        trigger: str = "rebalance",
    ) -> NetOrderIntent | None:
        """Recompute net target across all sleeves and emit 1 net order if needed."""
        moment = _now_tpe(now)
        if session_from_dt(moment) == "":
            self.persist_state(now=moment)
            return None
        pos_map, strat_map = self._collect_sleeve_positions()
        plan = compute_net_target(
            pos_map,
            self.specs,
            self.risk_cfg,
            self.overlay,
            active_strategy_by_sleeve=strat_map,
            current_session=session_from_dt(moment),
        )
        self._last_plan = plan

        if plan.netted_lots_saved > 0:
            self._stats["cumulative_netted_lots_saved"] = round(
                self._stats["cumulative_netted_lots_saved"] + plan.netted_lots_saved, 4
            )
        if plan.deduped_lots_saved > 0:
            self._stats["cumulative_deduped_lots_saved"] = round(
                self._stats["cumulative_deduped_lots_saved"] + plan.deduped_lots_saved, 4
            )

        delta = plan.target_net_qty - self.current_real_net_qty
        if delta == 0:
            self.persist_state(now=moment)
            return None

        reducing = _is_risk_reducing(self.current_real_net_qty, plan.target_net_qty)

        # Unified TradingGuard checks:
        # - Halted (unknown position / broker desync) blocks ALL automatic orders.
        # - fill_pending blocks entries and exits, the same gate TradingGuard.decide
        #   uses, until the accepted order is confirmed or rejected.
        # - Paused (daily loss limit) / link_entries_blocked blocks risk-INCREASING
        #   orders, while ALWAYS allowing risk-REDUCING orders & flattens!
        if self.guard.halted:
            self._stats["blocked_orders"] += 1
            self._emit("on_status", f"[PORTFOLIO] BLOCKED (halted): {self.guard.halt_reason}")
            self.persist_state(now=moment)
            return None

        if self._pending_order is not None or self.guard.fill_pending:
            self._stats["blocked_orders"] += 1
            kind = "risk-increasing" if not reducing else "risk-reducing"
            self._emit(
                "on_status",
                f"[PORTFOLIO] BLOCKED ({kind}) fill pending "
                f"seq={self._pending_order['seq'] if self._pending_order else '?'}",
            )
            self.persist_state(now=moment)
            return None

        if not reducing:
            ok_entry, block_reason = self.guard.check_entry(self.execution_mode)
            if not ok_entry:
                self._stats["blocked_orders"] += 1
                self._emit("on_status", f"[PORTFOLIO] Entry blocked ({trigger}): {block_reason}")
                self.persist_state(now=moment)
                return None

        intent = NetOrderIntent(
            symbol=self.risk_cfg.symbol,
            current_net_qty=self.current_real_net_qty,
            target_net_qty=plan.target_net_qty,
            delta_qty=delta,
            buy_sell="BUY" if delta > 0 else "SELL",
            qty=abs(delta),
            is_risk_reducing=reducing,
            price_hint=int(price_hint or self._last_price),
            reason=f"{trigger}: {plan.reason}",
            ts=moment.isoformat(timespec="seconds"),
            plan_summary=plan.to_dict(),
        )

        # Dispatch to the single net broker executor when in auto mode.
        # An accepted seq is not a fill: the net moves in ``_commit_book``
        # only (paper, a simulated fill, a seq-matched deal, or a fresh OI read).
        seq_no = ""
        if self.execution_mode == "auto" and self._executor is not None:
            self._accept_as_fill = False
            res_seq = self._executor(intent)
            simulate = self._accept_as_fill
            self._accept_as_fill = False
            if not res_seq:
                self._stats["blocked_orders"] += 1
                self._emit("on_status", f"[PORTFOLIO] Executor declined net order: {intent.buy_sell} {intent.qty}")
                self.persist_state(now=moment)
                return None
            seq_no = str(res_seq)
            if not simulate:
                self._arm_pending(seq_no, intent, moment)
                return intent

        self._commit_book(intent, seq_no, moment)
        return intent

    def acknowledge_simulated_fill(self) -> None:
        """The executor represents an order that already filled.

        Unit tests use this so one call still moves the net book. A live
        accept leaves it unset.
        """
        self._accept_as_fill = True

    def note_oi_floor(self, reply_gen: int) -> None:
        """Ignore OpenInterest replies at or before ``reply_gen``.

        Called when we send, and again when our own fill lands, so a snapshot
        that was already in flight cannot halt the book.
        """
        gen = int(reply_gen)
        if gen > self._oi_trusted_gen:
            self._oi_trusted_gen = gen

    def note_seq_fill(
        self,
        seq_no: str,
        fill_price: int,
        *,
        oi_gen: int | None = None,
        now: datetime | None = None,
    ) -> bool:
        """Move the net by the pending order when ``seq_no`` matches it."""
        pending = self._pending_order
        seq = str(seq_no or "").strip()
        if pending is None or seq != pending["seq"]:
            return False
        price = int(fill_price or 0)
        if price <= 0:
            price = int(pending["price"] or 0)
        self._commit_book(pending["intent"], seq, _now_tpe(now), fill_price=price)
        self._finish_fill_guard(pending["action"])
        if oi_gen is not None:
            self.note_oi_floor(oi_gen)
        return True

    def note_order_rejected(self, seq_no: str, *, now: datetime | None = None) -> bool:
        """C/Y reject: net stays, pending clears. Does not assume a fill."""
        pending = self._pending_order
        seq = str(seq_no or "").strip()
        if pending is None or seq != pending["seq"]:
            return False
        self._pending_order = None
        if self.guard.fill_pending:
            self.guard.fill_pending = False
            self.guard.fill_pending_type = ""
        self.persist_state(now=_now_tpe(now))
        return True

    def _arm_pending(self, seq_no: str, intent: NetOrderIntent, moment: datetime) -> None:
        action = "exit" if intent.is_risk_reducing else "entry"
        self._pending_order = {
            "seq": str(seq_no).strip(),
            "delta": int(intent.delta_qty),
            "target": int(intent.target_net_qty),
            "price": int(intent.price_hint or 0),
            "action": action,
            "intent": intent,
        }
        self.guard.on_fill_pending(action)
        self._emit(
            "on_status",
            f"[PORTFOLIO] fill pending {action} seq={seq_no} "
            f"{intent.buy_sell} x{intent.qty}",
        )
        self.persist_state(now=moment)

    def _finish_fill_guard(self, action: str) -> None:
        self.guard.on_fill_confirmed()
        if action == "entry":
            self.guard.on_entry_sent()
        else:
            self.guard.on_exit_sent()
        # A timeout halt means the fill was unknown. This confirm is the proof.
        if self.guard.halted:
            self.guard.clear_halt()

    def _commit_book(
        self,
        intent: NetOrderIntent,
        seq_no: str,
        moment: datetime,
        *,
        fill_price: int | None = None,
    ) -> None:
        price = intent.price_hint if fill_price is None else int(fill_price)
        self._update_simulated_net_pnl(int(intent.delta_qty), int(price or 0), moment)
        self.current_real_net_qty = int(intent.target_net_qty)
        self._pending_order = None
        self._stats["net_orders_emitted"] += 1
        self._stats["net_lots_traded"] += int(intent.qty)
        saved_legs = max(0, self._stats["gross_sleeve_transitions"] - self._stats["net_lots_traded"])
        self._stats["estimated_cost_saved_twd"] = round(
            (saved_legs / 2.0) * float(self.risk_cfg.cost_per_rt_twd), 2
        )
        self._append_net_order_log(intent, seq_no=seq_no)
        self._emit("on_net_order", intent)
        self.persist_state(now=moment)

    def reconcile_account_net(
        self,
        broker_net_qty: int,
        *,
        reply_gen: int | None = None,
        now: datetime | None = None,
    ) -> bool | None:
        """Compare the net book to one OpenInterest read.

        Returns True when it matches, False when the guard halts, or None
        when the reply is not newer than our last own fill (or the order is
        still pending and this read is still the pre-fill book). A pending
        order whose target qty is on this read is confirmed only when the
        reply generation is strictly newer than the floor. The generation
        in flight when we sent (gen == floor) stays unconfirmed.
        """
        broker_net = int(broker_net_qty)
        moment = _now_tpe(now)
        pending = self._pending_order
        if pending is not None and broker_net == int(pending["target"]):
            if reply_gen is not None and int(reply_gen) <= self._oi_trusted_gen:
                return None
            self._commit_book(
                pending["intent"], pending["seq"], moment,
                fill_price=int(pending["price"] or 0),
            )
            self._finish_fill_guard(pending["action"])
            if reply_gen is not None:
                self.note_oi_floor(reply_gen)
            return True
        if reply_gen is not None and int(reply_gen) <= self._oi_trusted_gen:
            return None
        if pending is not None and broker_net == self.current_real_net_qty:
            return None
        if broker_net == self.current_real_net_qty:
            if reply_gen is not None:
                self.note_oi_floor(reply_gen)
            return True
        msg = (
            f"Account net OI mismatch: broker={broker_net} vs "
            f"coordinator={self.current_real_net_qty} — halting automatic orders"
        )
        self.guard.on_position_unknown(msg)
        self._emit("on_status", f"[PORTFOLIO HALT] {msg}")
        if reply_gen is not None:
            self.note_oi_floor(reply_gen)
        self.persist_state(now=moment)
        return False

    def stop_all(self, *, keep_position: bool = False, now: datetime | None = None) -> PortfolioSnapshot:
        """Gracefully stop push bus, flatten net book (unless keep_position), and save all sleeves."""
        moment = _now_tpe(now)
        if self._push_client is not None:
            try:
                self._push_client.stop()
            except Exception:
                pass
            self._push_client = None

        for runner in self.sleeves.values():
            try:
                runner.stop(keep_position=keep_position)
            except Exception as exc:
                logger.warning("[PORTFOLIO] Error stopping sleeve %s: %s", runner.bot_name, exc)

        # on_position_unknown clears real_entry_confirmed, and LiveRunner's
        # FORCE_CLOSE then becomes SKIP_EXIT. Do not flatten that book here.
        # An in-flight accept is not a position we can stack another order on.
        if (
            not keep_position
            and self.current_real_net_qty != 0
            and not self.guard.halted
            and self._pending_order is None
        ):
            delta = -self.current_real_net_qty
            intent = NetOrderIntent(
                symbol=self.risk_cfg.symbol,
                current_net_qty=self.current_real_net_qty,
                target_net_qty=0,
                delta_qty=delta,
                buy_sell="BUY" if delta > 0 else "SELL",
                qty=abs(delta),
                is_risk_reducing=True,
                price_hint=self._last_price,
                reason="coordinator_stop_flatten",
                ts=moment.isoformat(timespec="seconds"),
            )
            book = True
            seq_no = "stop"
            if self.execution_mode == "auto" and self._executor is not None:
                self._accept_as_fill = False
                res_seq = self._executor(intent)
                simulate = self._accept_as_fill
                self._accept_as_fill = False
                if not res_seq:
                    book = False
                else:
                    seq_no = str(res_seq)
                    if not simulate:
                        self._arm_pending(seq_no, intent, moment)
                        book = False
            if book:
                self._commit_book(intent, seq_no, moment)

        return self.persist_state(now=moment)

    # ── Persistence & Snapshot ──

    def _append_net_order_log(self, intent: NetOrderIntent, *, seq_no: str = "") -> None:
        rec = intent.to_dict()
        rec["seq_no"] = seq_no
        rec["execution_mode"] = self.execution_mode
        rec["realized_net_pnl_twd"] = round(self._realized_net_pnl_twd, 2)
        try:
            with open(self.state_dir / NET_ORDERS_FILENAME, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
        except OSError:
            pass

    def snapshot(self, *, now: datetime | None = None) -> PortfolioSnapshot:
        moment = _now_tpe(now)
        sleeve_rows: list[dict[str, Any]] = []
        for spec in self.specs:
            r = self.sleeves.get(spec.sleeve_id)
            if r is None:
                continue
            v_pos = _signed_runner_position(r)
            v_pnl = float(sum(t.pnl for t in r.broker.trades))
            sname = getattr(r.strategy, "display_name", "") or r.strategy.__class__.__name__
            snap = SleeveStateSnapshot(
                sleeve_id=spec.sleeve_id,
                strategy_name=sname,
                family=spec.family,
                execution_mode=spec.execution_mode,
                role=spec.role,
                virtual_position=v_pos,
                trades=len(r.broker.trades),
                virtual_pnl=round(v_pnl, 2),
                news_idle=bool(getattr(r, "news_idle", False)),
                regime_idle=bool(getattr(r, "regime_idle", False)),
            )
            sleeve_rows.append(snap.__dict__)

        return PortfolioSnapshot(
            updated_at=moment.isoformat(timespec="seconds"),
            symbol=self.risk_cfg.symbol,
            execution_mode=self.execution_mode,
            current_real_net_qty=self.current_real_net_qty,
            target_net_qty=self._last_plan.target_net_qty if self._last_plan else 0,
            guard_halted=bool(self.guard.halted),
            guard_paused=bool(self.guard.paused),
            guard_reason=self.guard.halt_reason or ("daily_loss_limit" if self.guard.paused else ""),
            overlay=self.overlay.to_dict(),
            last_plan=self._last_plan.to_dict() if self._last_plan else {},
            sleeves=sleeve_rows,
            stats={
                **self._stats,
                "realized_net_pnl_twd": round(self._realized_net_pnl_twd, 2),
                "avg_real_entry_price": round(self._avg_real_entry_price, 2),
            },
        )

    def persist_state(self, *, now: datetime | None = None) -> PortfolioSnapshot:
        snap = self.snapshot(now=now)
        try:
            _atomic_write_json(self.state_dir / STATE_FILENAME, snap.to_dict())
        except OSError:
            pass
        return snap
