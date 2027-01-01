"""Single-SKCOM Multi-Sleeve Portfolio Coordinator.

Replaces N redundant SKCOM processes with ONE coordinator that:
  1. Fans out ONE 1-min bar / tick feed to N independent
     ``LiveRunner`` / ``RegimeSwitchingRunner`` sleeves (each keeping its own
     ``data/live/<sleeve_dir>/`` for dashboard, monitor, and Saturday evo).
  2. Runs ONE Mode B Portfolio Regime Overlay (``RegimeManager`` at NIGHT 04:58)
     and the master's ``signal.json`` / ``events.json`` risk gate.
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
from typing import Any, Callable, Mapping, NamedTuple

from ..backtest.broker import OrderSide
from ..evolution.family_roster import daily_pnl_series
from ..live.live_runner import LiveRunner, LiveState, should_defer_session_end_report
from ..runtime_info import process_runtime_info
from ..live.trading_guard import TradingGuard, trading_day_key
from ..market_data.models import Bar
from ..news.event_calendar import active_event, load_events
from ..news.regime_vote import read_all_regime_votes
from ..news.signal_file import SignalLedger, read_signal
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
from .notices import ORDER_FAILED_REMINDER_S, OrderFailedNoticeGate
from .overlay import (
    compute_causal_inv_vol_multipliers,
    compute_net_target,
    session_from_dt,
    update_drawdown_throttle,
)
from .sleeve_fills import (
    LegBook,
    OrderLegs,
    allocate_real_lots,
    apply_price,
    apply_same_side_handoff,
    apply_stop_ref,
    clear_seq,
    detect_same_side_handoff,
    holder_real_lots,
    integer_weights,
    mark_unallocated_paper,
    moves_between,
    plan_order_legs,
    signed_position,
    snapshot as leg_snapshot,
    stamp_real_lots,
    stamp_seq,
)

logger = logging.getLogger(__name__)

_TZ_TPE = timezone(timedelta(hours=8))
STATE_FILENAME = "portfolio_state.json"
NET_ORDERS_FILENAME = "net_orders.jsonl"


def _now_tpe(now: datetime | None = None) -> datetime:
    if now is None:
        return datetime.now(_TZ_TPE)
    return now.replace(tzinfo=_TZ_TPE) if now.tzinfo is None else now


# Sleeps between os.replace attempts. On Windows a reader holding the
# target open (the dashboard) fails the replace with WinError 5 for a
# moment. At most 100 ms in all, short enough for the Tk loop.
_REPLACE_RETRY_DELAYS_S = (0.02, 0.03, 0.05)


def _atomic_write_json(path: str | os.PathLike, data: dict[str, Any]) -> None:
    """Write via a temp file and ``os.replace``, retried a few times.

    Raises the last ``OSError`` when every attempt fails; the temp file
    is removed then.
    """
    target = Path(path)
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = f"{target}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    for delay in (*_REPLACE_RETRY_DELAYS_S, None):
        try:
            os.replace(tmp, target)
            return
        except OSError:
            if delay is None:
                try:
                    os.remove(tmp)
                except OSError:
                    pass
                raise
            time.sleep(delay)


def _signed_runner_position(runner: LiveRunner) -> int:
    sz = int(getattr(runner.broker, "position_size", 0) or 0)
    if sz <= 0:
        return 0
    side = getattr(runner.broker, "position_side", None)
    if side == OrderSide.SHORT:
        return -sz
    return sz


def _saved_avg_entry(raw: dict) -> float:
    """Average real entry from the state file, or 0.0 when not known.

    A file written before the top-level key still has the snapshot's
    rounded ``stats.avg_real_entry_price``.
    """
    value = raw.get("avg_real_entry_price")
    if value is None:
        stats = raw.get("stats")
        value = stats.get("avg_real_entry_price") if isinstance(stats, dict) else None
    try:
        price = float(value or 0.0)
    except (TypeError, ValueError):
        return 0.0
    return price if price > 0 else 0.0


def _deal_time_text(fill_dt: str, moment: datetime) -> str:
    """``YYYY-MM-DD HH:MM:SS`` from a deal row's ``YYYYMMDD HH:MM:SS``, else ``moment``."""
    text = str(fill_dt or "").strip()
    try:
        return datetime.strptime(text, "%Y%m%d %H:%M:%S").strftime("%Y-%m-%d %H:%M:%S")
    except ValueError:
        return moment.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")


def _is_reduce_fill(cur: int, delta: int) -> bool:
    return cur != 0 and ((cur > 0 and delta < 0) or (cur < 0 and delta > 0))


def _net_fill(
    cur: int, avg: float, delta: int, price: float, pv: int, cost_rt: float,
) -> tuple[float, float | None]:
    """Average-cost booking of one net fill: ``(new average, realized)``.

    ``realized`` is 0.0 when the fill does not reduce the book, and None
    when it reduces a book whose average is unknown (0.0): nothing is
    realized then, as booking against 0 would add the whole contract
    value as profit.

    Live booking and late-deal replay use :func:`_fifo_fill` instead.
    This signature stays for any caller that still books average-cost.
    """
    avg_known = avg > 0
    reducing = _is_reduce_fill(cur, delta)
    realized: float | None = 0.0
    if reducing and not avg_known:
        realized = None
    elif reducing:
        closed = min(abs(cur), abs(delta))
        direction = 1 if cur > 0 else -1
        realized = (price - avg) * direction * closed * pv - (cost_rt / 2.0 * 2 * closed)
    new_net = cur + delta
    new_avg = avg
    if new_net == 0:
        new_avg = 0.0
    elif cur == 0 or (cur > 0 and new_net < 0) or (cur < 0 and new_net > 0):
        new_avg = float(price)
    elif abs(new_net) > abs(cur) and avg_known:
        # Adding to same side: weighted average. An unknown average stays unknown.
        added = abs(new_net) - abs(cur)
        new_avg = (avg * abs(cur) + price * added) / abs(new_net)
    return new_avg, realized


def _seed_open_lots(net: int, avg: float) -> list[dict[str, Any]]:
    """One lot block at ``avg`` when the book is open, else no lots.

    A resume mid-position has only the saved average, so the open book
    starts as that single block — master's basis until a later fill.
    """
    qty = abs(int(net))
    if qty == 0:
        return []
    return [{"qty": qty, "price": float(avg)}]


def _copy_lots(lots: list[dict[str, Any]] | None) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for lot in lots or []:
        qty = int(lot.get("qty") or 0)
        if qty <= 0:
            continue
        out.append({"qty": qty, "price": float(lot.get("price") or 0.0)})
    return out


def _lots_qty(lots: list[dict[str, Any]] | None) -> int:
    return sum(int(lot.get("qty") or 0) for lot in (lots or []))


def _avg_from_lots(lots: list[dict[str, Any]]) -> float:
    qty = _lots_qty(lots)
    if qty <= 0:
        return 0.0
    return sum(float(lot["price"]) * int(lot["qty"]) for lot in lots) / qty


def _take_fifo(
    lots: list[dict[str, Any]], qty: int,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Consume ``qty`` lots oldest first. Returns ``(consumed, remaining)``."""
    left = max(0, int(qty))
    remaining = _copy_lots(lots)
    consumed: list[dict[str, Any]] = []
    while left > 0 and remaining:
        head = remaining[0]
        take = min(int(head["qty"]), left)
        consumed.append({"qty": take, "price": float(head["price"])})
        head["qty"] = int(head["qty"]) - take
        left -= take
        if head["qty"] <= 0:
            remaining.pop(0)
    return consumed, remaining


def _fifo_fill(
    lots: list[dict[str, Any]],
    cur: int,
    avg: float,
    delta: int,
    price: float,
    pv: int,
    cost_rt: float,
) -> tuple[list[dict[str, Any]], float, float | None]:
    """FIFO booking of one net fill: ``(remaining lots, new average, realized)``.

    A reducing fill consumes the oldest open lots. ``avg_real_entry_price``
    is the average of the lots left. Realized P&L uses those same consumed
    lots. ``realized`` is None when the book average is unknown (0.0),
    matching :func:`_net_fill`. A flip opens the remainder at the fill
    price. Costs per closed lot match master: ``cost_rt`` per lot.
    """
    avg_known = avg > 0
    reducing = _is_reduce_fill(cur, delta)
    realized: float | None = 0.0
    new_lots = _copy_lots(lots)
    if reducing:
        closed = min(abs(cur), abs(delta))
        consumed, new_lots = _take_fifo(new_lots, closed)
        if not avg_known:
            realized = None
        else:
            direction = 1 if cur > 0 else -1
            realized = 0.0
            for lot in consumed:
                realized += (
                    (price - float(lot["price"])) * direction * int(lot["qty"]) * pv
                )
            realized -= cost_rt / 2.0 * 2 * closed
        remainder = abs(int(delta)) - closed
        if remainder > 0:
            new_lots = [{"qty": remainder, "price": float(price)}]
    elif delta != 0:
        new_lots.append({"qty": abs(int(delta)), "price": float(price)})
    new_net = cur + delta
    if new_net == 0:
        new_avg = 0.0
        new_lots = []
    elif cur == 0 or (cur > 0 and new_net < 0) or (cur < 0 and new_net > 0):
        new_avg = float(price)
    elif not avg_known:
        new_avg = 0.0
    else:
        new_avg = _avg_from_lots(new_lots)
    return new_lots, new_avg, realized


def _new_fill_segment(net: int = 0, avg: float = 0.0) -> dict[str, Any]:
    """Net fills since the book was last flat (or since a resume).

    ``lots`` is the open book in fill order. Memory only: nothing here is
    written to ``portfolio_state.json``.
    """
    return {
        "start_net": int(net),
        "start_avg": float(avg),
        "fills": [],
        "lots": _seed_open_lots(net, avg),
    }


def _is_risk_reducing(current_net: int, target_net: int) -> bool:
    """True when moving from current_net -> target_net reduces or flattens exposure."""
    if target_net == 0:
        return current_net != 0
    # Same sign and strictly smaller magnitude
    if (current_net > 0 and target_net > 0) or (current_net < 0 and target_net < 0):
        return abs(target_net) < abs(current_net)
    return False


class SleeveRowMismatch(NamedTuple):
    sleeve_id: str
    session_position: int
    # The row's virtual_position; None when there is no row or it is unreadable.
    saved_position: int | None
    text: str


def sleeve_row_mismatches(positions: Mapping[str, int], raw: dict) -> list[SleeveRowMismatch]:
    """Sleeves whose position differs from their saved state row.

    ``positions`` are signed sleeve positions by sleeve id: the restored
    runners at a resume, or the session files for ``--clear-halt``. A
    sleeve with a position and no readable row is a mismatch too. A flat
    sleeve with no row (a new sleeve) is not.
    """
    rows: dict[str, Any] = {}
    saved = raw.get("sleeves")
    if isinstance(saved, list):
        for row in saved:
            if isinstance(row, dict) and row.get("sleeve_id"):
                rows[str(row["sleeve_id"])] = row
    out: list[SleeveRowMismatch] = []
    for sid, pos in positions.items():
        row = rows.get(sid)
        value = row.get("virtual_position") if row is not None else None
        if not isinstance(value, int) or isinstance(value, bool):
            if pos != 0:
                why = "no state row" if row is None else f"unreadable state row {value!r}"
                out.append(SleeveRowMismatch(sid, pos, None, f"sleeve {sid} session {pos} but {why}"))
            continue
        if int(value) != pos:
            out.append(SleeveRowMismatch(
                sid, pos, int(value),
                f"sleeve {sid} session {pos} != portfolio_state virtual_position {int(value)}",
            ))
    return out


class PortfolioStartRefused(RuntimeError):
    """A sleeve directory is already locked by another live process."""


# Same buffers as BacktestApp._check_session_end_close.
_SESSION_END_CLOSE_MINUTES = 2
_SETTLEMENT_END_CLOSE_MINUTES = 5
# BacktestApp._SESSION_END_REPORT_MIN_MINUTES: a report waiting on its
# session-end exit goes out anyway at this many minutes before the close.
_SESSION_END_REPORT_MIN_MINUTES = 1


def session_end_flatten_due(now: datetime, symbol: str) -> int | None:
    """Minutes left when the session-end flatten is due, else None.

    Same clock as ``minutes_until_session_close`` and the same thresholds
    as ``BacktestApp._check_session_end_close``: 2 minutes before a normal
    close (04:58 night, 13:43 day) and 5 minutes before the front-month
    settlement close (~13:25). ``now`` is injectable.
    """
    from ..live.live_runner import _AM_OPEN, _PM_OPEN, _am_close_minutes, is_market_open
    from ..market_data.kline_config import resolve_order_symbol

    moment = _now_tpe(now)
    if not is_market_open(moment):
        return None
    try:
        order_symbol = resolve_order_symbol(symbol)
    except Exception:
        order_symbol = symbol or ""
    t = moment.hour * 60 + moment.minute
    am_close = _am_close_minutes(order_symbol, moment)
    night_close = 5 * 60
    am_open = _AM_OPEN[0] * 60 + _AM_OPEN[1]
    pm_open = _PM_OPEN[0] * 60 + _PM_OPEN[1]
    if am_close > t >= am_open:
        mins = am_close - t
    elif t >= pm_open:
        mins = (24 * 60 - t) + night_close
    elif t < night_close:
        mins = night_close - t
    else:
        return None
    try:
        from ..market_data.holidays import is_front_month_contract, is_settlement_day
        is_settlement = bool(
            is_settlement_day(moment) and is_front_month_contract(order_symbol, moment)
        )
    except Exception:
        is_settlement = False
    limit = _SETTLEMENT_END_CLOSE_MINUTES if is_settlement else _SESSION_END_CLOSE_MINUTES
    if mins > limit:
        return None
    return mins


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
        # No confirm path. Any other mode must not collapse to unpaused paper.
        if execution_mode == "semi_auto":
            raise ValueError(
                "execution_mode 'semi_auto' is refused; "
                "PortfolioCoordinator is paper or auto"
            )
        if execution_mode not in ("paper", "auto"):
            raise ValueError(f"unknown execution_mode {execution_mode!r}")
        self.execution_mode = execution_mode
        self._executor = net_broker_executor
        self._label_sleeve_modes()

        self.guard = TradingGuard(daily_loss_limit=int(risk_config.daily_loss_limit_ntd))
        self._halt_episode_open = False
        self._halt_episode_sent = False
        self._halt_episode_kind = ""
        # Reminder cadence and the skipped session-end alert. Memory only:
        # a restart may send the session-end skip once more.
        self._halt_open_pos_alert_at: datetime | None = None
        self._halt_session_end_skip_key: str = ""
        # A fill-timeout halt its own order may lift (#421): seq, the halt
        # reason the timeout wrote, and whether the order has since settled
        # by its own rows. Memory only, like the pending order.
        self._late_fill_recovery: dict[str, Any] | None = None
        self._install_guard_watch()
        self.overlay = PortfolioOverlayState()

        # Shared 1m bars buffer for portfolio-level Mode B RegimeManager
        self._bars_1m: list[Bar] = []
        self._last_price: int = 0
        self.current_real_net_qty: int = 0
        # Accepted real order whose fill is not confirmed yet. The net book
        # stays put until a seq-matched deal or a fresh OpenInterest read.
        self._pending_order: dict[str, Any] | None = None
        # Set by a test executor that stands in for an already-filled order.
        self._accept_as_fill: bool = False
        # Only an OI reply strictly newer than this floor confirms a book change.
        self._last_book_change_gen: int = -1
        self._broker_loss_today: int = 0
        self._broker_loss_day_key: str = ""
        self._session_end_flattened_key: str = ""
        # Sleeves whose session-end close was a real trade: their report
        # waits for the real exit price (BacktestApp._session_end_exit_pending).
        self._session_end_report_pending: set[str] = set()
        # Once-per-session portfolio real P&L line (#493). Restored below.
        self._portfolio_real_pnl_report_key: str = ""
        self._halt_tick_noted: str | None = None
        # Set only when a STOP flatten is still unconfirmed at the fill timeout.
        self._pending_target_net: int | None = None
        self._operator_stop_flatten_sent: bool = False
        self.alerts: list[str] = []
        # After the fields above. Restoring first, then assigning the zeros,
        # wiped the daily loss, its day key and the pending target, and the
        # next persist saved a fresh day over a pause.
        self._restore_drawdown_state()
        self._restore_persisted_halt()
        self._discord_notify: Callable[[str], None] | None = None
        # Order notices (sent, filled, late price, failed, internal cross)
        # as structured payloads (dicts); run_portfolio formats and posts
        # them the way the per-bot order_sent / fill_confirmed /
        # order_failed do.
        self._order_notify: Callable[[dict[str, Any]], None] | None = None
        # Set by the executor when it returns no seq: (key, detail). Read
        # and cleared around each executor call, like _accept_as_fill.
        self._executor_decline: tuple[str, str] | None = None
        # Key of the last order-failed notice; "" after an accepted order.
        self._decline_notified: str = ""
        self._order_failed_gate = OrderFailedNoticeGate()
        # Sleeves whose unfilled entry was rejected. Memory only: a restart
        # restores the flattened sim from session.json and does not keep this.
        self._entry_reject_hold: dict[str, int] = {}
        # Per seq: the sleeve legs and account action of a sent order, for
        # its sent / fill / late-price notices. Memory only, bounded.
        self._order_notices: dict[str, dict[str, Any]] = {}
        self._realized_net_pnl_twd: float = 0.0
        self._avg_real_entry_price: float = 0.0
        if self.guard.halted and self.current_real_net_qty:
            # A saved halt keeps the saved net, so it keeps its average too.
            self._avg_real_entry_price = _saved_avg_entry(self._read_state_file() or {})
        self._last_plan: NetAllocationPlan | None = None
        self._last_trading_day: str = ""
        self._suppress_orders: bool = False
        # True while the sleeve runners do not hold the saved sleeve state
        # (a halted start). Their sessions and the saved state rows are
        # then left as they are on disk.
        self._sleeves_unrestored: bool = False
        self._saved_sleeve_rows: list[dict] = self._read_saved_sleeve_rows()
        # Startup stamp only. persist_state writes these; it never shells out.
        _runtime = process_runtime_info()
        self.app_version = _runtime.version
        self.git_commit = _runtime.commit
        self.started_at = _runtime.started_at
        # Registered SKCOM version, e.g. "2.13.57_x64". run_portfolio
        # sets it after login (#489); "" until then.
        self.capital_api_version = ""

        # Bridge file inputs (signal.json + events.json). No push bus.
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
        }
        # Sleeve legs of recent real orders, by seq (#432). Memory only.
        self._order_legs: dict[str, OrderLegs] = {}
        # Net fills since the book was last flat, and the last closed run,
        # for a deal price that arrives after its booking. Memory only.
        self._fill_segment: dict[str, Any] = _new_fill_segment(
            self.current_real_net_qty, self._avg_real_entry_price)
        self._closed_segment: dict[str, Any] | None = None
        self._leg_book: LegBook = self._fresh_leg_book()
        # Record-only execution events. None unless the live runner attaches
        # a recorder. Trading never reads these slots.
        self._exec_events = None
        self._record_quote: dict[str, Any] | None = None
        self._exec_send_meta: tuple | None = None
        # Latest position-log fill waiting for one OpenInterest answer.
        self._position_log_latest: dict[str, Any] | None = None
        self._position_log_net_answered: bool = True
        self._position_log_net_fail_logged: bool = False

    def _label_sleeve_modes(self) -> None:
        """``auto`` on the records of each enabled real sleeve of an auto
        portfolio, ``paper`` on the rest (#432).

        Only the label: every sleeve runner keeps ``trading_mode`` paper,
        so a restored position still gets the paper protective stop. In
        the portfolio that sim stop is the only stop.
        """
        for sid, runner in self.sleeves.items():
            setter = getattr(runner, "set_session_mode_label", None)
            if callable(setter):
                setter("auto" if self.is_real_sleeve(sid) else "paper")

    # ── Event hooks ──

    def on(self, event: str, cb: Callable) -> None:
        if event in self._listeners:
            self._listeners[event].append(cb)

    def _emit(self, event: str, payload: Any) -> None:
        for cb in self._listeners.get(event, ()):
            try:
                cb(payload)
            except Exception:
                logger.debug("PortfolioCoordinator listener %s failed", event, exc_info=True)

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

    def _read_state_file(self) -> dict | None:
        st_path = self.state_dir / STATE_FILENAME
        if not st_path.is_file():
            return None
        try:
            raw = json.loads(st_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError, UnicodeError, ValueError):
            return None
        return raw if isinstance(raw, dict) else None

    def _read_saved_sleeve_rows(self) -> list[dict]:
        """The saved sleeve rows. No file or no ``sleeves`` list: none.

        Never None. A halted start must not save the runners' unverified
        positions in place of missing rows: the next start would then
        find them in agreement and trade them.
        """
        raw = self._read_state_file()
        rows = raw.get("sleeves") if isinstance(raw, dict) else None
        if not isinstance(rows, list):
            return []
        return [dict(row) for row in rows if isinstance(row, dict)]

    def _restore_drawdown_state(self) -> None:
        """Restore drawdown, the loss figure, and guard.to_dict across restarts."""
        raw = self._read_state_file()
        if raw is None:
            return
        self._portfolio_real_pnl_report_key = str(
            raw.get("portfolio_real_pnl_report_key") or "")
        try:
            ov = raw.get("overlay")
            if isinstance(ov, dict):
                self.overlay.equity_peak_twd = float(ov.get("equity_peak_twd", 0.0) or 0.0)
                self.overlay.cumulative_realized_pnl_twd = float(
                    ov.get("cumulative_realized_pnl_twd", 0.0) or 0.0
                )
                self.overlay.current_drawdown_twd = float(
                    ov.get("current_drawdown_twd", 0.0) or 0.0
                )
                self.overlay.dd_throttle_mult = float(ov.get("dd_throttle_mult", 1.0) or 1.0)
                self.overlay.risk_off_direction = str(ov.get("risk_off_direction") or "")
                self.overlay.risk_off_reason = str(ov.get("risk_off_reason") or "")
                self.overlay.risk_off_source = str(ov.get("risk_off_source") or "")
                self.overlay.risk_off_issued_at = str(ov.get("risk_off_issued_at") or "")
                update_drawdown_throttle(self.overlay, self.risk_cfg)
            guard_raw = raw.get("trading_guard")
            if isinstance(guard_raw, dict):
                self.guard.restore_inflight(guard_raw)
            # The pending order itself is not in the file. A restored
            # fill_pending with nothing to wait for would block every order.
            if self._pending_order is None:
                self.guard.fill_pending = False
                self.guard.fill_pending_type = ""
            target = raw.get("pending_target_net", None)
            if isinstance(target, int) and not isinstance(target, bool):
                self._pending_target_net = int(target)
            loss = raw.get("broker_loss_today")
            if isinstance(loss, int) and not isinstance(loss, bool):
                self._broker_loss_today = int(loss)
                self._broker_loss_day_key = str(raw.get("broker_loss_day_key") or "")
                self.guard._last_net_pnl = self._broker_loss_today
                # Auto pauses from the saved figure (run_backtest.py
                # 13919-13937). Paper is roll_day only (13964-13969).
                # semi_auto is refused at construction.
                if (
                    self.execution_mode == "auto"
                    and self.guard.daily_loss_limit > 0
                    and self._broker_loss_today < -self.guard.daily_loss_limit
                ):
                    self.guard.paused = True
                    self.guard._pause_day_key = self._broker_loss_day_key
        except Exception:
            logger.debug("Could not restore portfolio state", exc_info=True)

    def _restore_persisted_halt(self) -> None:
        """A saved halt stays halted. ``daily_loss_limit`` remains a day-keyed pause."""
        raw = self._read_state_file()
        if not isinstance(raw, dict) or raw.get("guard_halted") is not True:
            return
        reason = str(raw.get("guard_reason") or "")
        if not reason or reason == "daily_loss_limit":
            return
        self.guard.halted = True
        self.guard.halt_reason = reason
        try:
            self.current_real_net_qty = int(raw.get("current_real_net_qty") or 0)
        except (TypeError, ValueError):
            pass
        self._halt_episode_kind = "still"
        self._halt_episode_open = True
        self._halt_episode_sent = False
        self._halt_open_pos_alert_at = None

    def _install_guard_watch(self) -> None:
        """One alert when halted or paused flips false to true. Reset on clear."""
        guard = self.guard
        orig_unknown = guard.on_position_unknown
        orig_timeout = guard.on_fill_timeout
        orig_pnl = guard.update_pnl
        orig_clear = guard.clear_halt
        orig_reset = guard.reset

        def on_position_unknown(reason: str) -> None:
            was_h, was_p = guard.halted, guard.paused
            orig_unknown(reason)
            self._after_guard_transition(was_h, was_p)

        def on_fill_timeout() -> None:
            was_h, was_p = guard.halted, guard.paused
            orig_timeout()
            self._after_guard_transition(was_h, was_p)

        def update_pnl(net_pnl: int, day_key: str = "") -> bool:
            was_h, was_p = guard.halted, guard.paused
            triggered = orig_pnl(net_pnl, day_key=day_key)
            self._after_guard_transition(was_h, was_p)
            return triggered

        def clear_halt() -> None:
            orig_clear()
            self._reset_halt_episode()

        def reset() -> None:
            orig_reset()
            self._reset_halt_episode()

        guard.on_position_unknown = on_position_unknown
        guard.on_fill_timeout = on_fill_timeout
        guard.update_pnl = update_pnl
        guard.clear_halt = clear_halt
        guard.reset = reset

    def _after_guard_transition(self, was_halted: bool, was_paused: bool) -> None:
        if not was_halted and self.guard.halted:
            self._begin_halt_episode("halt")
        elif not was_paused and self.guard.paused:
            self._begin_halt_episode("pause")

    def _begin_halt_episode(self, kind: str) -> None:
        self._halt_episode_kind = kind
        self._halt_episode_open = True
        self._halt_episode_sent = False
        self._halt_open_pos_alert_at = None
        self._flush_halt_alert()

    def _reset_halt_episode(self) -> None:
        self._halt_episode_open = False
        self._halt_episode_sent = False
        self._halt_episode_kind = ""
        self._halt_open_pos_alert_at = None
        self._late_fill_recovery = None

    def _flush_halt_alert(self, moment: datetime | None = None) -> None:
        """Send the episode alert. The dedupe sticks only after a successful send."""
        if not self._halt_episode_open or self._halt_episode_sent:
            return
        if not (self.guard.halted or self.guard.paused):
            return
        net = int(self.current_real_net_qty)
        if self._halt_episode_kind == "pause":
            msg = (
                "[PORTFOLIO] 🚫 **每日虧損上限 Daily Loss Limit** "
                f"今日損益: {int(self._broker_loss_today):+,} | "
                f"上限: -{int(self.guard.daily_loss_limit):,} | book {net:+d}"
            )
        elif self._halt_episode_kind == "still":
            msg = (
                "[PORTFOLIO] HALT: still halted. broker position is UNCONFIRMED "
                f"(book {net:+d}). {self.guard.halt_reason}. "
                "Check the account and close by hand if needed. | "
                "🛑 仍停止交易：券商部位未確認，請檢查帳戶，必要時手動平倉。"
            )
        else:
            msg = (
                "[PORTFOLIO] HALT: broker position is UNCONFIRMED "
                f"(book {net:+d}). {self.guard.halt_reason}. "
                "Check the account and close by hand if needed. | "
                "🛑 停止交易：券商部位未確認，請檢查帳戶，必要時手動平倉。"
            )
        if not self._notify_priority(msg):
            return
        self._halt_episode_sent = True
        if moment is not None:
            self._halt_open_pos_alert_at = (
                moment.replace(tzinfo=_TZ_TPE) if moment.tzinfo is None else moment
            )
        self.alerts.append(msg)
        self._emit("on_status", msg)
        self.persist_state(now=moment)

    def _stamp_moment(self, moment: datetime) -> datetime:
        return moment.replace(tzinfo=_TZ_TPE) if moment.tzinfo is None else moment

    def _known_open_stop_prices(self) -> list[int]:
        """Stop prices already sitting on open sleeve exits. Memory only."""
        prices: list[int] = []
        for sid, runner in self.sleeves.items():
            spec = self._spec_by_id.get(sid)
            if spec is not None and not spec.enabled:
                continue
            broker = getattr(runner, "broker", None)
            if broker is None:
                continue
            try:
                pos = int(getattr(broker, "position_size", 0) or 0)
            except (TypeError, ValueError):
                continue
            if pos == 0:
                continue
            for order in list(getattr(broker, "_pending_exits", None) or []):
                stop = getattr(order, "stop", None)
                if stop is None:
                    continue
                try:
                    prices.append(int(stop))
                except (TypeError, ValueError):
                    continue
        return prices

    def _halted_open_position_reminder_text(self) -> str:
        net = int(self.current_real_net_qty)
        reason = str(self.guard.halt_reason or "")
        stops = self._known_open_stop_prices()
        stop_txt = ""
        if stops:
            stop_txt = " Stop: " + ", ".join(str(price) for price in stops) + "."
        return (
            "[PORTFOLIO] HALT reminder: real position still open "
            f"(book {net:+d}).{stop_txt} {reason}. "
            "Close the position by hand. | "
            f"🛑 停止交易提醒：實單部位仍開著（book {net:+d}），請手動平倉。"
        )

    def _send_halted_open_position_reminder(self, moment: datetime) -> None:
        """Repeat the halt alert. The cadence sticks only after a successful send."""
        msg = self._halted_open_position_reminder_text()
        if not self._notify_priority(msg):
            return
        self._halt_open_pos_alert_at = self._stamp_moment(moment)
        self.alerts.append(msg)
        self._emit("on_status", msg)

    def _maybe_remind_halted_open_book(self, moment: datetime) -> None:
        """Hot path: halted flag, book net, last-post moment. No I/O until due."""
        if not self.guard.halted:
            return
        if int(self.current_real_net_qty) == 0:
            return
        last = self._halt_open_pos_alert_at
        stamped = self._stamp_moment(moment)
        if last is None:
            if self._halt_episode_sent:
                self._halt_open_pos_alert_at = stamped
            return
        if (stamped - last).total_seconds() < ORDER_FAILED_REMINDER_S:
            return
        self._guarded(
            "halted open-position reminder",
            self._send_halted_open_position_reminder,
            stamped,
        )

    def _halted_session_end_skip_text(self) -> str:
        net = int(self.current_real_net_qty)
        reason = str(self.guard.halt_reason or "")
        return (
            "[PORTFOLIO] SESSION-END CLOSE DID NOT RUN: flatten skipped because "
            f"the portfolio is halted. Position still open (book {net:+d}). {reason}. "
            "Close the position by hand. | "
            "收盤平倉未執行：停止交易中，部位仍開著，請手動平倉。"
        )

    def _send_halted_session_end_skip(self, moment: datetime) -> None:
        key = self._session_end_marker(moment)
        if self._halt_session_end_skip_key == key:
            return
        msg = self._halted_session_end_skip_text()
        if not self._notify_priority(msg):
            return
        self._halt_session_end_skip_key = key
        self.alerts.append(msg)
        self._emit("on_status", msg)

    def _maybe_alert_halted_session_end_skip(self, moment: datetime) -> None:
        """One loud alert per session when a halt skips the flatten. Memory only."""
        if not self.guard.halted:
            return
        if int(self.current_real_net_qty) == 0:
            return
        if self._halt_session_end_skip_key == self._session_end_marker(moment):
            return
        self._guarded(
            "halted session-end skip alert",
            self._send_halted_session_end_skip,
            moment,
        )

    def _notify_priority(self, msg: str) -> bool:
        notify = self._discord_notify
        if not callable(notify):
            return True
        try:
            notify(msg, priority=True)
        except TypeError:
            try:
                notify(msg)
            except Exception:
                logger.warning("[PORTFOLIO] Discord alert failed", exc_info=True)
                return False
        except Exception:
            logger.warning("[PORTFOLIO] Discord alert failed", exc_info=True)
            return False
        return True

    def _notify_order_event(self, payload: dict[str, Any]) -> bool:
        """One order notice payload. A failure is logged, never raised.

        False only when the callback raised.
        """
        notify = self._order_notify
        if not callable(notify):
            return True
        try:
            notify(payload)
        except Exception:
            logger.warning("[PORTFOLIO] order notice failed", exc_info=True)
            return False
        return True

    def is_real_sleeve(self, sleeve_id: str) -> bool:
        """An enabled real sleeve of an auto portfolio: its trades are orders."""
        spec = self._spec_by_id.get(sleeve_id)
        return (
            self.execution_mode == "auto"
            and spec is not None
            and spec.enabled
            and spec.execution_mode == "real"
        )

    def real_sleeve_ids(self) -> list[str]:
        return [sid for sid in self.sleeves if self.is_real_sleeve(sid)]

    def _leg_notes(self, intent: NetOrderIntent, legs) -> list[dict[str, Any]]:
        """Notice rows for sleeve legs. ``netted``: the leg's own action is the
        opposite of what the order did to the account (a sleeve entry on an
        order that reduced it, or an exit on one that grew it)."""
        cur = abs(int(intent.current_net_qty))
        tgt = abs(int(intent.target_net_qty))
        out: list[dict[str, Any]] = []
        for leg in legs:
            spec = self._spec_by_id.get(leg.sleeve_id)
            action = str(leg.action)
            out.append({
                "sleeve": leg.sleeve_id,
                "strategy": spec.strategy_name if spec is not None else "",
                "action": action,
                "netted": (action == "entry" and tgt < cur)
                or (action == "exit" and tgt > cur),
            })
        return out

    def _order_payload(self, kind: str, intent: NetOrderIntent, seq: str) -> dict[str, Any]:
        seq = str(seq or "").strip()
        note = self._order_notices.get(seq) if seq else None
        return {
            "kind": kind,
            "seq": seq,
            "side": intent.buy_sell,
            "qty": int(intent.qty),
            "symbol": intent.symbol,
            "from_net": int(intent.current_net_qty),
            "to_net": int(intent.target_net_qty),
            "price_hint": int(intent.price_hint or 0),
            "action": "exit" if intent.is_risk_reducing else "entry",
            "reason": str(intent.reason or ""),
            "legs": list(note["legs"]) if note else [],
        }

    def _remember_order_notice(self, seq: str, intent: NetOrderIntent, legs) -> None:
        seq = str(seq or "").strip()
        if not seq:
            return
        self._order_notices[seq] = {
            "legs": self._leg_notes(intent, legs),
            "action": "exit" if intent.is_risk_reducing else "entry",
        }
        while len(self._order_notices) > 32:
            self._order_notices.pop(next(iter(self._order_notices)))

    def _add_holders(self, payload: dict[str, Any], net: int) -> None:
        """Which real sleeve holds what once the account is at ``net``.

        The account can open a position on a sleeve's exit, and then the
        lot is another sleeve's. From the leg book, and only when it adds
        up to ``net``. The notice goes out with or without it.

        A reverse closes first: between the two halves the book is flat
        and the new sleeve's open has not been sent. That queued entry is
        named only when the leg book has exactly one such intent, with a
        known side and lots. An operator STOP flatten does not move the
        leg book. Its fill notice says the account is flat when the net
        after the fill is 0; the order-sent notice stays without a line.
        """
        try:
            if str(payload.get("reason") or "") == "coordinator_stop_flatten":
                if payload.get("kind") == "fill_confirmed" and int(net) == 0:
                    payload["holders"] = []
                    payload["stop_flatten"] = True
                return
            book = self._leg_book
            lots = book.weights if book.weights is not None else book.positions
            brokers = self._real_brokers()
            held = [(sid, broker, int(lots.get(sid, 0)))
                    for sid, broker in brokers.items()]
            if sum(n for _sid, _broker, n in held) != int(net):
                return
            payload["holders"] = [
                {"sleeve": sid, "lots": n,
                 "price": int(getattr(broker, "real_entry_price", 0)
                              or getattr(broker, "entry_handoff_price", 0) or 0)}
                for sid, broker, n in held if n
            ]
            pending = self._reverse_pending(brokers, lots)
            if pending is not None and not payload["holders"]:
                payload["reverse_pending"] = pending
        except Exception:
            logger.warning("[PORTFOLIO] holders line failed", exc_info=True)

    def _reverse_pending(
        self, brokers: dict[str, Any], lots: dict[str, int],
    ) -> dict[str, Any] | None:
        """The one queued reverse entry, or None when that is not unique."""
        plan = self._last_plan
        weights = integer_weights(plan, brokers)
        if plan is None or weights is None:
            return None
        queued: list[dict[str, Any]] = []
        for sid, broker in brokers.items():
            book_lot = int(lots.get(sid, 0))
            want = int(weights.get(sid, 0))
            if book_lot == want:
                continue
            if book_lot != 0 or want == 0 or signed_position(broker) != want:
                return None
            queued.append({"sleeve": sid, "lots": want})
        if len(queued) != 1:
            return None
        return queued[0]

    def _notify_order_sent(self, intent: NetOrderIntent, seq_no: str) -> None:
        payload = self._order_payload("order_sent", intent, seq_no)
        self._add_holders(payload, intent.target_net_qty)
        self._notify_order_event(payload)

    def _notify_internal_cross(
        self, before: LegBook | None, intent: NetOrderIntent | None = None,
        seq_no: str = "",
    ) -> None:
        """Real sleeve moves that no order notice names. Reads only.

        Sleeves that move against each other need no order of their own, so
        the order notices leave them out. Without an order, ``before`` is
        the leg book the net was last aligned to. After an order, it is that
        order's own, and the moves its notice names are skipped. The leg
        book takes each move once, so each is told once.
        """
        net = int(self.current_real_net_qty)
        seq = str(seq_no or "").strip()
        named: set[tuple[str, str]] = set()
        if intent is not None:
            rec = self._order_legs.get(seq)
            before = rec.book_before if rec is not None else None
            note = self._order_notices.get(seq) or {}
            named = {(leg["sleeve"], leg["action"]) for leg in note.get("legs") or []}
        if before is None or self.execution_mode != "auto":
            return
        rows = [row for row in moves_between(self._real_brokers(), before, self._leg_book)
                if (row["sleeve"], row["action"]) not in named]
        lots = sum(row["qty"] if row["side"] == "BUY" else -row["qty"] for row in rows)
        if not rows or (intent is None and lots != 0):
            # Moves that do not offset are no cross: a lot cap kept a sleeve
            # out, or an order moved the net without this book.
            return
        for row in rows:
            row["strategy"] = self._spec_by_id[row["sleeve"]].strategy_name
        self._emit("on_status", "[PORTFOLIO] internal cross, no separate order: " + "; ".join(
            f"{row['sleeve']} {row['action']} {row['side']} {row['qty']} @{row['price']} sim"
            for row in rows))
        # A plain dict, never a NetOrderIntent: the executor turns a
        # quantity of 0 into 1.
        payload = {
            "kind": "internal_cross",
            "seq": seq,
            "symbol": self.risk_cfg.symbol,
            "from_net": net,
            "to_net": net if intent is None else int(intent.target_net_qty),
            "legs": rows,
        }
        self._add_holders(payload, payload["to_net"])
        self._notify_order_event(payload)

    def note_executor_decline(self, key: str, detail: str) -> None:
        """The executor's reason for returning no seq (the order-failed notice).

        ``key`` groups repeats (``margin``, ``code:<n>``, ...); ``detail``
        is the text shown.
        """
        self._executor_decline = (str(key or "declined"), str(detail or ""))

    def _send_to_executor(self, intent: NetOrderIntent) -> tuple[str, bool]:
        """Call the executor once. ``(seq or "", simulate)``.

        No seq posts the first order-failed notice immediately, then a
        reminder every 15 minutes while the same reason repeats. An
        accepted order clears that reminder state.
        """
        self._accept_as_fill = False
        self._executor_decline = None
        sent_at = datetime.now(_TZ_TPE).isoformat(timespec="milliseconds")
        res_seq = self._executor(intent)
        ack_at = datetime.now(_TZ_TPE).isoformat(timespec="milliseconds")
        simulate = self._accept_as_fill
        decline = self._executor_decline
        self._accept_as_fill = False
        self._executor_decline = None
        try:
            self._exec_send_meta = (intent, sent_at, ack_at, decline)
        except Exception:
            self._exec_send_meta = None
        if res_seq:
            self._decline_notified = ""
            gate = getattr(self, "_order_failed_gate", None)
            if gate is not None:
                try:
                    gate.note_accepted()
                except Exception:
                    pass
            return str(res_seq), simulate
        self._guarded("order failed notice", self._notify_order_failed, intent, decline)
        try:
            self._record_send_event(intent, "", decline)
        except Exception:
            pass
        return "", simulate

    def _notify_order_failed(
        self, intent: NetOrderIntent, decline: tuple[str, str] | None,
    ) -> None:
        key, detail = decline or ("declined", "executor returned no order seq")
        gate = getattr(self, "_order_failed_gate", None)
        decision = None
        if gate is not None:
            try:
                decision = gate.consider(key)
            except Exception:
                logger.warning(
                    "[PORTFOLIO] order-failed reminder gate failed",
                    exc_info=True)
                decision = {"reminder": False, "count": 1}
            if decision is None:
                return
        elif key == self._decline_notified:
            return
        payload = self._order_payload("order_failed", intent, "")
        payload["failure"] = detail
        if decision is not None:
            payload["reminder"] = bool(decision.get("reminder"))
            payload["repeat_count"] = decision.get("count")
            payload["first_at"] = decision.get("first_at")
            payload["last_at"] = decision.get("last_at")
        legs: list = []
        try:
            legs = self._plan_legs(intent)[0]
        except Exception:
            logger.warning("[PORTFOLIO] order-failed leg preview failed", exc_info=True)
        payload["legs"] = self._leg_notes(intent, legs)
        if self._notify_order_event(payload):
            self._decline_notified = key
            if gate is not None:
                try:
                    gate.mark_posted()
                except Exception:
                    pass

    def note_broker_loss(self, loss_today: int, *, day_key: str) -> bool:
        """Feed one broker loss reading into the guard.

        Real mode is ``TradingGuard.update_pnl`` (``trading_guard.py``
        315-337), the call ``_update_real_account_display`` makes for
        semi_auto/auto (``run_backtest.py`` 13919-13937): roll the day,
        then re-check this figure. Paper is the other branch
        (``run_backtest.py`` 13964-13969): ``roll_day`` only, so a
        carried pause ends on a new key and this reading does not start
        another. A bar clock does neither.
        """
        self._broker_loss_today = int(loss_today)
        self._broker_loss_day_key = str(day_key or "")
        if self.execution_mode != "auto":
            self.guard.roll_day(self._broker_loss_day_key)
            self.persist_state()
            return False
        triggered = self.guard.update_pnl(
            self._broker_loss_today, day_key=self._broker_loss_day_key,
        )
        self.persist_state()
        return triggered

    def note_unconfirmed_pending_target(self) -> int | None:
        """Remember the in-flight order's target when a STOP fill times out."""
        pending = self._pending_order
        if pending is None:
            return None
        self._pending_target_net = int(pending["target"])
        self.persist_state()
        return self._pending_target_net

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

    def _sleeve_dirs(self) -> list[str]:
        seen: set[str] = set()
        out: list[str] = []
        for spec in self.specs:
            runner = self.sleeves.get(spec.sleeve_id)
            candidates = [spec.bot_dir]
            if runner is not None:
                candidates.append(getattr(runner, "bot_dir", ""))
            for raw in candidates:
                text = str(raw or "").strip()
                if text and text not in seen:
                    seen.add(text)
                    out.append(text)
        return out

    def _bots_roots(self) -> list[str]:
        """Parent of each sleeve dir: the shared ``data/live`` bots root."""
        roots: list[str] = []
        for directory in self._sleeve_dirs():
            parent = os.path.dirname(os.path.abspath(directory))
            if parent and parent not in roots:
                roots.append(parent)
        return roots

    def _live_lock_conflict(self) -> str:
        """Refuse start when a bot dir this start would clash with is locked.

        Always this portfolio's own sleeve dirs: two writers in one dir. In
        auto, also every other dir under the bots root, such as DEPV2 or
        ShortOnly, because a second live process on the account breaks the
        net reconcile. Paper sends no order, so it can run beside them.
        Checked before acquire.
        """
        seen: set[str] = set()
        candidates: list[str] = []
        for directory in self._sleeve_dirs():
            if directory not in seen:
                seen.add(directory)
                candidates.append(directory)
        roots = self._bots_roots() if self.execution_mode == "auto" else []
        for root in roots:
            if not os.path.isdir(root):
                continue
            for name in sorted(os.listdir(root)):
                path = os.path.join(root, name)
                if os.path.isdir(path) and path not in seen:
                    seen.add(path)
                    candidates.append(path)
        for directory in candidates:
            locked, pid = LiveRunner.check_lock(directory)
            if locked and int(pid) != os.getpid():
                return f"{directory} lock held by live pid {pid}"
        return ""

    def start_all(
        self,
        *,
        now: datetime | None = None,
        broker_net_qty: int | None = None,
        oi_known: bool = False,
    ) -> str:
        """One process, every sleeve. Refuse a live foreign lock before acquiring."""
        conflict = self._live_lock_conflict()
        if conflict:
            raise PortfolioStartRefused(conflict)
        for runner in self.sleeves.values():
            if runner.state != LiveState.RUNNING:
                runner.state = LiveState.RUNNING
            # stop() releases this lock. Acquire here so the two match.
            runner.acquire_lock()
        if self.guard.halted:
            # A saved halt restores no session. Its alert's save keeps the rows.
            self._sleeves_unrestored = bool(oi_known)
            self._flush_halt_alert(now)
        result = "started"
        if oi_known:
            result = self.resume_real_book(int(broker_net_qty or 0), now=now)
        elif self.execution_mode == "paper":
            result = self.resume_paper_book(now=now)
        self._sleeves_unrestored = result == "halted"
        self._leg_book = self._fresh_leg_book()
        self._fill_segment = _new_fill_segment(
            self.current_real_net_qty, self._avg_real_entry_price)
        self._closed_segment = None
        # After the resume, so the restored sleeve trades are in the window.
        self.refresh_inv_vol_weights(now=now)
        return result

    def resume_real_book(self, broker_net_qty: int, *, now: datetime | None = None) -> str:
        """Resume when broker OI matches the persisted net. Otherwise halt.

        A halt restored from the state file stays halted: this does not clear
        it and does not resume trading. A mismatch sends no order, does not
        flatten, and does not replace the saved net, average or sleeve rows.
        Sleeve sessions and exit levels are restored only on a match while
        not halted, and each restored sleeve must then equal its saved
        ``virtual_position`` (#432); any difference halts the same way.
        """
        if self.guard.halted:
            self._sleeves_unrestored = True
            self._flush_halt_alert(now)
            return "halted"
        raw = self._read_state_file() or {}
        try:
            persisted = int(raw.get("current_real_net_qty", 0) or 0)
        except (TypeError, ValueError):
            persisted = 0
        acceptable = {persisted}
        target = raw.get("pending_target_net", None)
        if isinstance(target, int) and not isinstance(target, bool):
            acceptable.add(int(target))
            self._pending_target_net = int(target)
        broker_net = int(broker_net_qty)
        # No pending order is restored with the file. A leftover fill gate
        # would block entries and exits for the whole process.
        if self._pending_order is None:
            self.guard.fill_pending = False
            self.guard.fill_pending_type = ""
        if broker_net not in acceptable:
            return self._halt_unrestored(
                raw, persisted,
                f"position_unknown: broker OI {broker_net:+d} != "
                f"persisted net {persisted:+d}",
                now=now,
            )
        self._restore_sleeve_sessions()
        mismatches = self._sleeve_row_mismatches(raw)
        if mismatches:
            return self._halt_unrestored(
                raw, persisted,
                "position_unknown: sleeve session.json disagrees with "
                f"portfolio_state.json ({'; '.join(mismatches)}); no order "
                "sent. --clear-halt alone does not fix this: make the files "
                "agree (or see --adopt-sleeve-state) before the next start",
                now=now,
            )
        self.current_real_net_qty = broker_net
        # The saved average belongs to the saved net. A book that resumed
        # at the STOP target instead has no known average.
        self._avg_real_entry_price = (
            _saved_avg_entry(raw) if broker_net == persisted and broker_net != 0 else 0.0
        )
        self._pending_target_net = None
        self._emit("on_status", f"[PORTFOLIO] resumed net {persisted:+d}")
        self.persist_state(now=now)
        return "resumed"

    def _halt_unrestored(
        self, raw: dict, persisted: int, reason: str, *, now: datetime | None,
    ) -> str:
        """Halt a real resume. The saved net, average and sleeve rows stay."""
        self._sleeves_unrestored = True
        self.current_real_net_qty = persisted
        self._avg_real_entry_price = _saved_avg_entry(raw) if persisted else 0.0
        self.guard.on_position_unknown(reason)
        self.persist_state(now=now)
        return "halted"

    def _sleeve_row_mismatches(self, raw: dict) -> list[str]:
        """Restored sleeves whose position differs from the saved state row."""
        positions = {sid: _signed_runner_position(r) for sid, r in self.sleeves.items()}
        return [m.text for m in sleeve_row_mismatches(positions, raw)]

    def _restore_sleeve_sessions(self) -> int:
        """Put each sleeve's ``session.json`` back. Returns how many loaded."""
        from ..live.session_store import load_session

        restored = 0
        for runner in self.sleeves.values():
            data = load_session(getattr(runner, "_session_path", ""))
            if not data:
                continue
            try:
                runner.restore_session(data)
                restored += 1
            except Exception as exc:
                logger.warning(
                    "[PORTFOLIO] Sleeve %s session restore failed: %s",
                    getattr(runner, "bot_name", "?"), exc,
                )
        # A restored sleeve position is not a new sleeve transition.
        self._prev_sleeve_positions = {
            sid: _signed_runner_position(r) for sid, r in self.sleeves.items()
        }
        return restored

    def resume_paper_book(self, *, now: datetime | None = None) -> str:
        """Paper restart: saved sleeve sessions and the paper book. No OI check.

        Master paper ``--resume`` loads ``session.json`` in ``DeployDriver.start``
        and ``LiveRunner.restore_session`` in ``_deploy_live_continue``.
        ``_reconcile_resumed_guard`` leaves the sim position authoritative
        in paper and does not call GetOpenInterest. Real mode stays on
        ``resume_real_book``.
        """
        raw = self._read_state_file()
        restored = self._restore_sleeve_sessions()
        if restored == 0 and not isinstance(raw, dict):
            return "started"
        data = raw if isinstance(raw, dict) else {}
        try:
            persisted = int(data.get("current_real_net_qty", 0) or 0)
        except (TypeError, ValueError):
            persisted = 0
        self.current_real_net_qty = persisted
        self._avg_real_entry_price = _saved_avg_entry(data) if persisted else 0.0
        self._emit("on_status", f"[PORTFOLIO] paper resumed net {persisted:+d}")
        self.persist_state(now=now)
        return "resumed"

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
        """Fan out ONE 1-min bar to all sleeves, then reconcile net target.

        A bar not newer than the last one is dropped. A reconnect replays
        the session's ticks; sleeves already skip a seen bar dt, and the
        regime buffer and the trading-day roll must not see it either.
        """
        if self._bars_1m and bar.dt <= self._bars_1m[-1].dt:
            return None
        self._bars_1m.append(bar)
        if len(self._bars_1m) > 20_000:
            self._bars_1m = self._bars_1m[-15_000:]
        self._last_price = int(round(bar.close))
        self._stats["bars_processed"] += 1

        # Simulated net P&L and inv-vol weights follow the trading day.
        # The loss pause does not: master rolls it only from a rights
        # reading (``update_pnl`` / paper ``roll_day``), never from a bar.
        bar_tpe = _now_tpe(now or bar.dt)
        day_k = trading_day_key(bar_tpe)
        if self._last_trading_day and day_k != self._last_trading_day:
            self._realized_net_pnl_twd = 0.0
            self.refresh_inv_vol_weights(now=bar_tpe)
        self._last_trading_day = day_k
        self._expire_risk_off(bar_tpe)

        # Data-only after the latch until the next session (_check_session_end_close).
        hold = self._flatten_hold(bar_tpe)
        for sid, runner in self.sleeves.items():
            spec = self._spec_by_id.get(sid)
            if spec is not None and not spec.enabled:
                continue
            if self._sleeves_unrestored:
                continue
            prev_suppress = runner.suppress_strategy
            if hold:
                runner.suppress_strategy = True
            try:
                runner.feed_1m_bar(bar, now=bar_tpe)
            except Exception as exc:
                logger.warning("[PORTFOLIO] Sleeve %s feed_1m_bar failed: %s", sid, exc)
            if hold:
                runner.suppress_strategy = prev_suppress

        if self._suppress_orders:
            return None
        if session_end_flatten_due(bar_tpe, self.risk_cfg.symbol) is not None:
            return self.maybe_session_end_flatten(now=bar_tpe)
        return self.rebalance(price_hint=self._last_price, now=bar_tpe, trigger="bar")

    def on_tick(
        self,
        price: int,
        qty: int = 1,
        *,
        bid: int = 0,
        ask: int = 0,
        tick_dt: str = "",
        tick_symbol: str = "",
        now: datetime | None = None,
    ) -> NetOrderIntent | None:
        """Fan out ONE live tick to sleeve TP/SL monitors."""
        self._last_price = int(price)
        self._stats["ticks_processed"] += 1
        moment = _now_tpe(now)
        del qty
        try:
            from src.scorecard.events import record_quote
            record_quote(
                self, last=int(price), bid=int(bid or 0), ask=int(ask or 0),
                quote_ts=str(tick_dt or ""), tick_symbol=str(tick_symbol or ""),
            )
        except Exception:
            pass
        if self._halt_episode_open and not self._halt_episode_sent:
            self._flush_halt_alert(moment)
        self._maybe_remind_halted_open_book(moment)

        if self._suppress_orders:
            return None
        if session_end_flatten_due(moment, self.risk_cfg.symbol) is not None:
            return self.maybe_session_end_flatten(now=moment)
        if self._flatten_hold(moment):
            return None
        if self.guard.halted:
            if self._halt_tick_noted != self.guard.halt_reason:
                self._halt_tick_noted = self.guard.halt_reason
                self._block_order(
                    f"[PORTFOLIO] BLOCKED (halted): {self.guard.halt_reason}", moment,
                )
            return None

        any_exit = False
        for sid, runner in self.sleeves.items():
            spec = self._spec_by_id.get(sid)
            if spec is not None and not spec.enabled:
                continue
            if self._sleeves_unrestored:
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

    # ── File risk gate & regime overlay polls ──

    def _apply_risk_off_event(
        self,
        source: str,
        direction: str,
        severity: str,
        reason: str,
        *,
        issued_at: str = "",
    ) -> None:
        sev = (severity or "").strip().lower()
        d = (direction or "").strip().lower()
        # Critical or directionless risk_off clamps BOTH legs; directional clamps conflicting leg
        eff_dir = "both" if (sev == "critical" or d not in ("bearish", "bullish")) else d
        self.overlay.risk_off_direction = eff_dir
        self.overlay.risk_off_source = source or "FILE"
        self.overlay.risk_off_reason = reason
        if issued_at:
            self.overlay.risk_off_issued_at = issued_at
        self._emit("on_status", f"[PORTFOLIO] risk_off ({eff_dir}) from {source}: {reason}")

    def _clear_risk_off(self) -> None:
        self.overlay.risk_off_direction = ""
        self.overlay.risk_off_reason = ""
        self.overlay.risk_off_source = ""
        self.overlay.risk_off_issued_at = ""

    def _expire_risk_off(self, now: datetime) -> bool:
        """Drop risk_off only when it is older than its own max age.

        A 15:00 trading-day roll does not clear it. A signal that arrived
        in the 13:45-15:00 gap is still in force at the night open until
        ``max_signal_age_sec`` has passed since ``issued_at``.
        """
        if not self.overlay.risk_off_direction or not self.overlay.risk_off_issued_at:
            return False
        try:
            issued = datetime.fromisoformat(self.overlay.risk_off_issued_at)
        except ValueError:
            return False
        if issued.tzinfo is None:
            issued = issued.replace(tzinfo=_TZ_TPE)
        age = (
            now.astimezone(timezone.utc) - issued.astimezone(timezone.utc)
        ).total_seconds()
        if age < self._max_signal_age_sec:
            return False
        self._clear_risk_off()
        self._emit("on_status", "[PORTFOLIO] risk_off expired by age")
        return True

    def on_streaming_poll(self, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Poll signal.json and events.json. There is no push bus."""
        moment = _now_tpe(now)
        changed = self._expire_risk_off(moment)

        # signal.json + events.json calendar (master's file path)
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
                            self._apply_risk_off_event(
                                sig.source, sig.direction, sig.severity, sig.reason,
                                issued_at=sig.issued_at.isoformat(),
                            )
                            changed = True
                        elif sig.action == "clear":
                            self._clear_risk_off()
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

        if session_end_flatten_due(moment, self.risk_cfg.symbol) is not None:
            return self.maybe_session_end_flatten(now=moment)
        # History catchup or a STOP: the overlay change waits for a live bar.
        if changed and not self._suppress_orders:
            return self.rebalance(price_hint=self._last_price, now=moment, trigger="streaming_poll")
        return None

    def on_regime_poll(self, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Run Mode B portfolio RegimeManager + any RegimeSwitchingRunner sleeves."""
        moment = _now_tpe(now)
        changed = False

        # Mode B portfolio regime classifier. NIGHT only: classification_due
        # is (now, last_assessed_key, window_minutes=2.0).
        if self.regime_manager is not None:
            last_key = self.regime_manager._state.last_assessed
            sess = classification_due(moment, last_key)
            if sess is not None:
                votes = []
                if self._regime_vote_path:
                    votes = read_all_regime_votes(
                        self._regime_vote_path,
                        sess.key,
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

        if session_end_flatten_due(moment, self.risk_cfg.symbol) is not None:
            flat = self.maybe_session_end_flatten(now=moment)
            if flat is not None:
                return flat
            return None
        if changed and not self._suppress_orders:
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

    def _update_simulated_net_pnl(
        self,
        delta_qty: int,
        fill_price: int,
        now: datetime,
        *,
        seq: str = "",
        estimated: bool = False,
    ) -> None:
        """Track simulated net P&L for the drawdown throttle. Not the loss limit.

        An open book with no known average entry (0.0, e.g. a resume that
        could not restore it) realizes nothing. Booking against 0 would add
        the whole contract value as profit.

        Every fill also goes into the current fill segment, so a deal price
        that arrives after an estimated booking can re-price it
        (:meth:`note_late_deal`).
        """
        if delta_qty == 0:
            return
        cur = self.current_real_net_qty
        self._align_segment_lots(cur, self._avg_real_entry_price)
        if fill_price > 0:
            new_lots, new_avg, realized = _fifo_fill(
                self._fill_segment.get("lots") or [],
                cur, self._avg_real_entry_price, delta_qty, fill_price,
                int(self.risk_cfg.point_value), float(self.risk_cfg.cost_per_rt_twd),
            )
            self._fill_segment["lots"] = new_lots
            if realized is None:
                logger.warning(
                    "[PORTFOLIO] avg entry unknown for book %+d; close at %d not realized",
                    cur, fill_price,
                )
            elif _is_reduce_fill(cur, delta_qty):
                self._book_realized(realized)
            self._avg_real_entry_price = new_avg
        self._record_segment_fill(cur, delta_qty, fill_price, seq=seq, estimated=estimated)

    def _book_realized(self, pnl: float) -> None:
        self._realized_net_pnl_twd += pnl
        prev_thr = self.overlay.dd_throttle_mult
        self.overlay.cumulative_realized_pnl_twd += pnl
        new_thr = update_drawdown_throttle(self.overlay, self.risk_cfg)
        if abs(new_thr - prev_thr) > 1e-6:
            self._emit(
                "on_status",
                f"[PORTFOLIO DD THROTTLE] {prev_thr:.2f}x -> {new_thr:.2f}x "
                f"(dd={self.overlay.current_drawdown_twd:,.0f} NTD)",
            )

    def _align_segment_lots(self, cur: int, avg: float) -> None:
        """Keep the open segment's lots in step with the live book.

        A resume already seeds one block at the saved average. When the
        live net moved without a priced booking (an unpriced fill, or a
        book whose net was set without a fill), rebuild one block at the
        current average — master's basis.
        """
        seg = self._fill_segment
        lots = seg.get("lots")
        if not isinstance(lots, list):
            lots = []
            seg["lots"] = lots
        if _lots_qty(lots) == abs(int(cur)):
            return
        if not seg["fills"]:
            seeded = _new_fill_segment(cur, avg)
            seg["start_net"] = seeded["start_net"]
            seg["start_avg"] = seeded["start_avg"]
            seg["lots"] = seeded["lots"]
            return
        seg["lots"] = _seed_open_lots(cur, avg)

    def _record_segment_fill(
        self, cur: int, delta: int, price: int, *, seq: str, estimated: bool,
    ) -> None:
        seg = self._fill_segment
        seg["fills"].append({
            "seq": str(seq or ""),
            "delta": int(delta),
            "price": float(price),
            "booked": float(price),
            "estimated": bool(estimated),
            "priced_qty": 0,
            "price_sum": 0.0,
        })
        if cur + delta == 0:
            self._closed_segment = seg
            self._fill_segment = _new_fill_segment()

    def _replay_segment_book(
        self, seg: dict[str, Any],
    ) -> tuple[float, float, list[dict[str, Any]]]:
        """Realized P&L, final average, and remaining lots of one segment."""
        cur, avg = int(seg["start_net"]), float(seg["start_avg"])
        lots = _seed_open_lots(cur, avg)
        pv = int(self.risk_cfg.point_value)
        cost_rt = float(self.risk_cfg.cost_per_rt_twd)
        total = 0.0
        for fill in seg["fills"]:
            delta = int(fill["delta"])
            if fill["price"] > 0:
                lots, avg, realized = _fifo_fill(
                    lots, cur, avg, delta, fill["price"], pv, cost_rt,
                )
                if realized is not None and _is_reduce_fill(cur, delta):
                    total += realized
            cur += delta
        return total, avg, lots

    def _replay_segment(self, seg: dict[str, Any]) -> tuple[float, float]:
        """Realized P&L and final average of one segment, as booked."""
        total, avg, _lots = self._replay_segment_book(seg)
        return total, avg

    def note_late_deal(
        self,
        seq_no: str,
        fill_price: int,
        *,
        qty: int | None = None,
        fill_dt: str = "",
        now: datetime | None = None,
    ) -> bool:
        """A deal row for an order the book already took at an estimate.

        A fresh OpenInterest read confirms a pending order at its price
        hint, and the order's own deal row can come after it. Its price
        then re-prices that booking: the average entry while the lots are
        open, the realized P&L (and the drawdown throttle) once they were
        closed, and the sleeve trade the order was for (#432). Returns
        False when no estimated booking of this seq is known.
        """
        seq = str(seq_no or "").strip()
        price = int(fill_price or 0)
        if not seq or price <= 0:
            return False
        pending = self._pending_order
        if pending is not None and pending["seq"] == seq:
            return False
        found = None
        for seg in (self._fill_segment, self._closed_segment):
            if seg is None:
                continue
            for fill in reversed(seg["fills"]):
                if fill["seq"] == seq and fill["estimated"]:
                    found = (seg, fill)
                    break
            if found is not None:
                break
        if found is None:
            return False
        seg, fill = found
        total = abs(int(fill["delta"]))
        left = total - int(fill["priced_qty"])
        take = left if qty is None else min(left, max(0, int(qty)))
        if take <= 0:
            return False
        moment = _now_tpe(now)
        old_realized, _old_avg = self._replay_segment(seg)
        fill["priced_qty"] = int(fill["priced_qty"]) + take
        fill["price_sum"] = float(fill["price_sum"]) + price * take
        unpriced = total - int(fill["priced_qty"])
        booked = float(fill["booked"])
        if unpriced > 0 and booked <= 0:
            # No estimate for the rest: the deals seen so far price it all.
            fill["price"] = fill["price_sum"] / int(fill["priced_qty"])
        else:
            fill["price"] = (fill["price_sum"] + booked * unpriced) / total
        if unpriced <= 0:
            fill["estimated"] = False
        new_realized, new_avg, new_lots = self._replay_segment_book(seg)
        correction = new_realized - old_realized
        if abs(correction) > 1e-9:
            self._book_realized(correction)
        if seg is self._fill_segment:
            self._avg_real_entry_price = new_avg
            seg["lots"] = new_lots
        filled_qty = abs(int(fill.get("delta") or 0))
        self._guarded("sleeve fill price", self._price_order_legs,
                      seq, price, fill_dt, moment, filled_qty, True)
        self._append_late_fill_log(
            seq, price=price, qty=take, fill_time=_deal_time_text(fill_dt, moment),
            booked=booked, correction=correction,
        )
        detail = (
            f"late deal seq={seq} x{take} @{price} (booked @{booked:.0f}); "
            f"realized {correction:+,.0f} NTD, avg {self._avg_real_entry_price:.1f}"
        )
        self._emit("on_status", f"[PORTFOLIO] {detail}")
        self._guarded("fill price notice", self._notify_late_deal,
                      seq, int(fill["delta"]), price, booked, take, correction)
        self.persist_state(now=moment)
        return True

    def _notify_late_deal(
        self, seq: str, delta: int, price: int, booked: float, qty: int,
        correction: float,
    ) -> None:
        note = self._order_notices.get(seq) or {}
        payload = {
            "kind": "fill_price_correction",
            "seq": seq,
            "side": "BUY" if delta > 0 else "SELL",
            "qty": int(qty),
            "symbol": self.risk_cfg.symbol,
            "action": note.get("action", ""),
            "legs": list(note.get("legs") or []),
            "price": int(price),
            "est_price": int(round(booked)),
            "correction": float(correction),
        }
        self._add_holders(payload, self.current_real_net_qty)
        self._notify_order_event(payload)

    def _block_order(self, message: str, moment: datetime) -> None:
        """Record a blocked automatic order. A block is never silent."""
        self._stats["blocked_orders"] += 1
        self.alerts.append(message)
        self._emit("on_status", message)
        self.persist_state(now=moment)
        try:
            rec = getattr(self, "_exec_events", None)
            if rec is not None:
                target = (
                    int(self.current_real_net_qty),
                    int(getattr(self._last_plan, "target_net_qty", self.current_real_net_qty) or 0),
                )
                rec.note_block(str(message), target, {
                    "message": str(message),
                    "net_from": target[0],
                    "net_to": target[1],
                })
        except Exception:
            pass

    def _flatten_hold(self, moment: datetime) -> bool:
        """Latched session stays data-only until the next open (``_check_session_end_close``)."""
        key = self._session_end_flattened_key
        if not key:
            return False
        return not session_from_dt(moment) or key == self._session_end_marker(moment)

    def _stop_sleeve(self, runner, *, keep_position: bool) -> None:
        if self._sleeves_unrestored:
            runner.release_lock()
            runner.state = LiveState.STOPPED
            return
        runner.stop(keep_position=keep_position)

    def _session_end_marker(self, moment: datetime) -> str:
        """One shot per session, so night 04:58 and day 13:43 both fire."""
        slot = session_from_dt(moment) or "CLOSE"
        return f"{trading_day_key(moment)}|{slot}|flatten"

    def rebalance(
        self,
        *,
        price_hint: int = 0,
        now: datetime | None = None,
        trigger: str = "rebalance",
    ) -> NetOrderIntent | None:
        """Recompute net target across all sleeves and emit 1 net order if needed."""
        moment = _now_tpe(now)
        if self._flatten_hold(moment):
            return None
        if session_end_flatten_due(moment, self.risk_cfg.symbol) is not None:
            return self.maybe_session_end_flatten(now=moment)
        if self.guard.halted:
            self._block_order(
                f"[PORTFOLIO] BLOCKED (halted): {self.guard.halt_reason}", moment,
            )
            return None
        return self._rebalance_body(moment, price_hint=price_hint, trigger=trigger)

    def _rebalance_body(
        self,
        moment: datetime,
        *,
        price_hint: int = 0,
        trigger: str = "rebalance",
    ) -> NetOrderIntent | None:
        """Ordinary net rebalance. Callers own the halt and session-end gates."""
        if session_from_dt(moment) == "":
            self.persist_state(now=moment)
            return None
        self._enforce_entry_reject_hold()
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
            before = self._leg_book
            if self._pending_order is None:
                self._guarded("sleeve handoff", self._book_same_side_handoff, moment)
                self._guarded("leg book sync", self._sync_leg_book, plan)
            self.persist_state(now=moment)
            self._guarded("internal cross notice", self._notify_internal_cross, before)
            return None

        reducing = _is_risk_reducing(self.current_real_net_qty, plan.target_net_qty)

        # Halted: nothing automatic, including a reduce or a partial-fill exit.
        if self.guard.halted:
            self._block_order(
                f"[PORTFOLIO] BLOCKED (halted): {self.guard.halt_reason}", moment,
            )
            return None

        if self._pending_order is not None or self.guard.fill_pending:
            self._block_order(
                "[PORTFOLIO] BLOCKED fill pending "
                f"seq={self._pending_order['seq'] if self._pending_order else '?'}",
                moment,
            )
            return None

        if (
            self.current_real_net_qty != 0
            and plan.target_net_qty != 0
            and (self.current_real_net_qty > 0) != (plan.target_net_qty > 0)
        ):
            # One order must not cross flat. Close first; the open waits
            # until a later poll sees a confirmed flat book.
            close_delta = -self.current_real_net_qty
            close = NetOrderIntent(
                symbol=self.risk_cfg.symbol,
                current_net_qty=self.current_real_net_qty,
                target_net_qty=0,
                delta_qty=close_delta,
                buy_sell="BUY" if close_delta > 0 else "SELL",
                qty=abs(close_delta),
                is_risk_reducing=True,
                price_hint=int(price_hint or self._last_price),
                reason=f"{trigger}: close before reverse",
                ts=moment.isoformat(timespec="seconds"),
            )
            return self._dispatch_intent(close, moment)

        if trigger == "session_end" and not reducing:
            self.persist_state(now=moment)
            return None

        if not reducing:
            ok_entry, block_reason = self.guard.check_entry(self.execution_mode)
            if not ok_entry:
                self._block_order(
                    f"[PORTFOLIO] Entry blocked ({trigger}): {block_reason}", moment,
                )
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

        return self._dispatch_intent(intent, moment)

    def _dispatch_intent(self, intent: NetOrderIntent, moment: datetime) -> NetOrderIntent | None:
        """Send one net order. An accept is not a fill unless the executor says so."""
        seq_no = ""
        if getattr(self, "_auth_expired", False):
            self._stats["blocked_orders"] += 1
            self._emit(
                "on_status",
                "[PORTFOLIO] Executor declined net order: SKCOM auth expired",
            )
            self.persist_state(now=moment)
            return None
        if self.execution_mode == "auto" and self._executor is not None:
            res_seq, simulate = self._send_to_executor(intent)
            if not res_seq:
                self._stats["blocked_orders"] += 1
                self._emit(
                    "on_status",
                    f"[PORTFOLIO] Executor declined net order: {intent.buy_sell} {intent.qty}",
                )
                self.persist_state(now=moment)
                return None
            seq_no = res_seq
            if not simulate:
                # The fill gate first: the order is out, so nothing after
                # this may leave it ungated (a duplicate on the next bar).
                self._arm_pending(seq_no, intent, moment)
            self._guarded("sleeve attribution", self._attribute_order, intent, seq_no)
            self._guarded("order notice", self._notify_order_sent, intent, seq_no)
            self._guarded("internal cross notice", self._notify_internal_cross,
                          None, intent, seq_no)
            try:
                meta = self._exec_send_meta
                decline = meta[3] if meta else None
                self._record_send_event(intent, seq_no, decline)
            except Exception:
                pass
            if not simulate:
                return intent
        else:
            self._guarded("sleeve attribution", self._attribute_order, intent, "")
        self._commit_book(intent, seq_no, moment)
        if seq_no:
            self._guarded(
                "sleeve fill price", self._price_order_legs, seq_no,
                int(intent.price_hint or 0), "", moment,
                abs(int(intent.delta_qty)), True,
            )
        return intent

    def _guarded(self, what: str, fn: Callable[..., Any], *args: Any) -> None:
        """Sleeve records and notices: never raised into an order or fill path."""
        try:
            fn(*args)
        except Exception:
            logger.warning("[PORTFOLIO] %s failed", what, exc_info=True)
            self._emit("on_status", f"[PORTFOLIO] WARNING {what} failed; see the log")

    # ── Sleeve attribution of real fills (#432) ──

    def _real_brokers(self) -> dict[str, Any]:
        out: dict[str, Any] = {}
        for spec in self.specs:
            sid = spec.sleeve_id
            runner = self.sleeves.get(sid)
            if (runner is not None and spec.enabled
                    and spec.execution_mode == "real"):
                out[sid] = runner.broker
        return out

    def _sleeve_order(self) -> list[str]:
        return [spec.sleeve_id for spec in self.specs]

    def _fresh_leg_book(self) -> LegBook:
        """The book matches the sleeves only when both are flat; else unknown."""
        try:
            brokers = self._real_brokers()
            book = leg_snapshot(brokers, None)
        except Exception:
            logger.warning("[PORTFOLIO] leg book reset failed", exc_info=True)
            return LegBook({}, {}, None)
        if int(self.current_real_net_qty) == 0 and not any(book.positions.values()):
            book.weights = {sid: 0 for sid in brokers}
        return book

    def _sync_leg_book(self, plan: NetAllocationPlan) -> None:
        """The book equals this plan's target: align the legs to it."""
        brokers = self._real_brokers()
        weights = integer_weights(plan, brokers)
        if weights is not None and sum(weights.values()) != int(self.current_real_net_qty):
            weights = None
        self._leg_book = leg_snapshot(brokers, weights)

    def _book_same_side_handoff(self, moment: datetime) -> None:
        """Price a same-side real-sleeve handoff that sent no order (#555).

        Runs only on the ``delta == 0`` path, before the leg book moves.
        Writes nothing unless one real sleeve went flat and another
        opened the same side and qty, and the closer has a recorded
        real entry price. Never sends an order.
        """
        if self.execution_mode != "auto":
            return
        brokers = self._real_brokers()
        found = detect_same_side_handoff(self._leg_book, brokers)
        if found is None:
            return
        closer_id, opener_id, entry, qty = found
        closer = brokers.get(closer_id)
        opener = brokers.get(opener_id)
        when = moment.replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        price = apply_same_side_handoff(closer, opener, entry, qty, when)
        if price <= 0:
            return
        for sid in (closer_id, opener_id):
            runner = self.sleeves.get(sid)
            if runner is not None:
                self._save_sleeve(runner)
        self._emit(
            "on_status",
            f"[PORTFOLIO] handoff {closer_id} -> {opener_id} "
            f"x{qty} @{price} (no order)",
        )

    def _plan_legs(self, intent: NetOrderIntent):
        """``(legs, leg book after)`` for this order. Changes nothing."""
        brokers = self._real_brokers()
        plan = self._last_plan
        now_book = leg_snapshot(brokers, integer_weights(plan, brokers))
        return plan_order_legs(
            brokers, self._leg_book, now_book,
            current_net=int(intent.current_net_qty),
            target_net=int(intent.target_net_qty),
            plan_target=int(plan.target_net_qty if plan is not None else intent.target_net_qty),
        )

    def _attribute_order(self, intent: NetOrderIntent, seq_no: str) -> None:
        """Stamp an accepted order's seq on the sleeve legs it moves.

        Paper orders (no seq) only move the leg book.
        """
        before = self._leg_book
        legs, after = self._plan_legs(intent)
        self._leg_book = after
        seq = str(seq_no or "").strip()
        if not seq:
            return
        self._guarded("order notice legs", self._remember_order_notice, seq, intent, legs)
        stamped: list = []
        for leg in legs:
            runner = self.sleeves.get(leg.sleeve_id)
            if runner is None:
                continue
            try:
                ok = stamp_seq(runner.broker, leg, seq)
            except Exception as exc:
                logger.warning("[PORTFOLIO] seq stamp failed %s: %s", leg.sleeve_id, exc)
                continue
            if ok:
                if leg.action == "exit":
                    try:
                        leg.hold_lots = holder_real_lots(runner.broker, leg)
                    except Exception:
                        leg.hold_lots = None
                stamped.append(leg)
                self._save_sleeve(runner)
            self._emit(
                "on_status",
                f"[PORTFOLIO] seq={seq} {leg.action} -> sleeve {leg.sleeve_id} "
                f"({'exact' if leg.exact else 'shared, no price'})"
                + ("" if ok else " not stamped"),
            )
        self._order_legs[seq] = OrderLegs(seq, stamped, before)
        while len(self._order_legs) > 32:
            self._order_legs.pop(next(iter(self._order_legs)))

    def _price_order_legs(
        self, seq: str, price: int, fill_dt: str, moment: datetime,
        filled_qty: int | None = None, order_done: bool = False,
    ) -> None:
        """Allocate broker-filled lots, then stamp prices (#493).

        ``filled_qty`` is the cumulative actual fill. Allocated legs get
        the deal price; every still-open entry leg keeps the deal as its
        stop reference. When the order is done, unallocated legs become
        paper and lose the seq so ``real_pnl`` does not call them missing.
        """
        rec = self._order_legs.get(str(seq or "").strip())
        if rec is None:
            return
        if filled_qty is None:
            filled_qty = rec.filled_qty
        filled_qty = max(int(rec.filled_qty or 0), int(filled_qty or 0))
        rec.filled_qty = filled_qty
        rec.done = rec.done or bool(order_done)
        brokers = self._real_brokers()
        allocated = allocate_real_lots(
            rec.legs, filled_qty, brokers, self._sleeve_order())
        when = _deal_time_text(fill_dt, moment)
        px = int(price or 0)
        for leg in rec.legs:
            runner = self.sleeves.get(leg.sleeve_id)
            if runner is None:
                continue
            lots = int(allocated.get(id(leg), 0) or 0)
            if lots > 0:
                try:
                    stamp_real_lots(runner.broker, leg, lots)
                except Exception as exc:
                    logger.warning("[PORTFOLIO] real_lots stamp failed %s: %s",
                                   leg.sleeve_id, exc)
            if lots > 0 and px > 0:
                try:
                    ok = apply_price(runner.broker, leg, rec.seq, px, when)
                except Exception as exc:
                    logger.warning("[PORTFOLIO] fill price failed %s: %s",
                                   leg.sleeve_id, exc)
                    ok = False
                rec.priced = rec.priced or ok
                self._emit(
                    "on_status",
                    f"[PORTFOLIO] real {leg.action} fill @{px} seq={rec.seq} "
                    f"-> sleeve {leg.sleeve_id} x{lots}"
                    + ("" if ok else " not written"),
                )
            if leg.action == "entry" and px > 0:
                try:
                    if apply_stop_ref(runner.broker, leg, rec.seq, px):
                        self._emit(
                            "on_status",
                            f"[PORTFOLIO] entry fill @{px} seq={rec.seq} "
                            f"-> sleeve {leg.sleeve_id} stop reference")
                except Exception as exc:
                    logger.warning("[PORTFOLIO] stop reference failed %s: %s",
                                   leg.sleeve_id, exc)
            if rec.done and lots <= 0:
                try:
                    mark_unallocated_paper(runner.broker, leg, rec.seq)
                except Exception as exc:
                    logger.warning("[PORTFOLIO] paper mark failed %s: %s",
                                   leg.sleeve_id, exc)
            self._save_sleeve(runner)

    def _unwind_order_legs(self, seq: str) -> None:
        """An order that filled nothing: drop its stamps, restore the leg book."""
        rec = self._order_legs.pop(str(seq or "").strip(), None)
        if rec is None:
            return
        for leg in rec.legs:
            runner = self.sleeves.get(leg.sleeve_id)
            if runner is None:
                continue
            if clear_seq(runner.broker, leg, rec.seq):
                self._save_sleeve(runner)
        self._leg_book = rec.book_before

    def _save_sleeve(self, runner) -> None:
        """Write one sleeve's ``session.json``. Never while its session was not restored."""
        if self._sleeves_unrestored:
            return
        save = getattr(runner, "_auto_save_session", None)
        if callable(save):
            save()

    def _discard_unfilled_sleeve_entry(self, runner) -> bool:
        """Drop a sleeve's placeholder sim entry. No trade and no P&L.

        Same flatten as the per-bot ``_discard_unfilled_sim_entry``: the
        sim filled before the broker reported, and a reject with nothing
        filled means that lot never opened. A confirmed real lot is left
        alone.
        """
        broker = getattr(runner, "broker", None)
        if broker is None:
            return False
        size = getattr(broker, "position_size", 0)
        open_pos = (
            not isinstance(size, bool)
            and isinstance(size, (int, float))
            and size > 0
        )
        if not open_pos:
            return False
        real_lots = getattr(broker, "real_lots", None)
        if int(getattr(broker, "real_entry_price", 0) or 0) > 0:
            return False
        if isinstance(real_lots, (int, float)) and not isinstance(real_lots, bool) and real_lots > 0:
            return False
        for name, value in (
            ("position_size", 0),
            ("position_side", None),
            ("entry_price", 0),
            ("entry_tag", ""),
            ("entry_strategy", ""),
            ("real_entry_price", 0),
            ("real_entry_dt", ""),
            ("net_fill_price", 0),
            ("real_lots", None),
            ("entry_order_seq", ""),
            ("entry_seq_tracked", False),
            ("entry_handoff", ""),
            ("entry_handoff_price", 0),
            ("pending_exit_order_seq", ""),
            ("pending_real_exit_price", None),
            ("pending_real_exit_dt", ""),
        ):
            if hasattr(broker, name):
                setattr(broker, name, value)
        for name in ("_pending_exits", "_pending_entries", "_pending_market_closes"):
            pending = getattr(broker, name, None)
            if hasattr(pending, "clear"):
                pending.clear()
        return True

    def _entry_reject_sleeve_ids(self, seq: str) -> list[str]:
        rec = self._order_legs.get(str(seq or "").strip())
        if rec is None:
            return []
        ids: list[str] = []
        for leg in rec.legs:
            if leg.action == "entry" and leg.sleeve_id not in ids:
                ids.append(leg.sleeve_id)
        return ids

    def _hold_rejected_entry_sleeves(self, sleeve_ids: list[str]) -> None:
        for sid in sleeve_ids:
            runner = self.sleeves.get(sid)
            if runner is None:
                continue
            flattened = self._discard_unfilled_sleeve_entry(runner)
            self._save_sleeve(runner)
            size = int(getattr(runner.broker, "position_size", 0) or 0)
            if flattened or size <= 0:
                # The sleeve's own strategy-bar counter. A 1-min feed bar
                # that does not finish this sleeve's timeframe must not
                # count as the strategy going flat.
                self._entry_reject_hold[sid] = int(
                    getattr(runner, "_bar_index", 0) or 0)

    def _enforce_entry_reject_hold(self) -> None:
        """Keep a rejected sleeve flat until its strategy stays flat for a bar.

        Flattening the sim is not enough: a strategy that enters whenever
        it is flat opens the same sim again on the next strategy bar, and
        the rebalance would send again. The hold drops that re-entry. The
        first later strategy bar on which the sleeve stays flat is the
        signal reset, and a still later entry signal may send. A 1-min
        coordinator bar that does not advance the sleeve's ``_bar_index``
        is not that reset: H1 and 15-min strategies do not run on it.
        """
        if not self._entry_reject_hold:
            return
        for sid, latched_bar in list(self._entry_reject_hold.items()):
            runner = self.sleeves.get(sid)
            if runner is None:
                self._entry_reject_hold.pop(sid, None)
                continue
            size = int(getattr(runner.broker, "position_size", 0) or 0)
            bar_index = int(getattr(runner, "_bar_index", 0) or 0)
            if size > 0:
                if self._discard_unfilled_sleeve_entry(runner):
                    self._save_sleeve(runner)
                # This strategy bar re-entered, so it is not the reset.
                # The next 1-min bar is still flat only because we
                # flattened again; keep the hold until a later strategy
                # bar stays flat on its own.
                if bar_index > latched_bar:
                    self._entry_reject_hold[sid] = bar_index
                continue
            if bar_index > latched_bar:
                self._entry_reject_hold.pop(sid, None)

    def _flatten_sleeve_sims(self, reason: str, *,
                             now: datetime | None = None) -> None:
        """Force-close every sleeve's simulated position. The real net is separate.

        ``force_close_position`` does not save, so each closed sleeve is
        saved here, as the per-bot session-end close does
        (``BacktestApp._check_session_end_close``). Otherwise a restart
        restores the position from the last entry save (#432).
        """
        for sid, runner in self.sleeves.items():
            if int(getattr(runner.broker, "position_size", 0) or 0) <= 0:
                continue
            try:
                runner.force_close_position("session_end", reason, now=now)
            except Exception as exc:
                logger.warning(
                    "[PORTFOLIO] Sleeve %s session-end force close failed: %s", sid, exc,
                )
            self._save_sleeve(runner)
            trades = getattr(runner.broker, "trades", None) or []
            if trades and getattr(trades[-1], "source", "") == "real":
                self._session_end_report_pending.add(sid)
            else:
                self._session_end_report_pending.discard(sid)

    def maybe_session_end_reports(self, *, now: datetime | None = None) -> None:
        """Each sleeve's session-end daily report, as the per-bot
        ``BacktestApp._check_session_end_report``. Never raises.

        Due in the session-end close window. A sleeve whose session-end
        close was real waits for its real exit price, and a sleeve still
        holding a sim position waits for the flatten (here it can be held
        by an order in flight or a halt; the per-bot close never is). Both
        go out anyway at the final minute. ``_generate_daily_report`` keeps
        the per-session debounce in ``session.json``. Nothing runs while
        the sleeves do not hold their saved sessions: the report's save
        would overwrite them.
        """
        if self._sleeves_unrestored:
            return
        moment = _now_tpe(now)
        for sid, runner in self.sleeves.items():
            self._guarded(f"sleeve {sid} session-end report",
                          self._session_end_report, sid, runner, moment)
        self._guarded("portfolio real P&L report",
                      self._portfolio_real_pnl_report, moment)

    def _session_end_report(self, sid: str, runner, moment: datetime) -> None:
        if runner.state != LiveState.RUNNING:
            return
        mins = session_end_flatten_due(moment, runner.symbol or self.risk_cfg.symbol)
        if mins is None:
            return
        broker = runner.broker
        holding = int(getattr(broker, "position_size", 0) or 0) > 0
        trades = getattr(broker, "trades", None) or []
        last = trades[-1] if trades else None
        if should_defer_session_end_report(
                exit_pending=holding or sid in self._session_end_report_pending,
                real_exit_recorded=not holding and (
                    last is None or last.real_exit_price != 0),
                minutes_to_close=mins,
                min_minutes_before_close=_SESSION_END_REPORT_MIN_MINUTES):
            self._emit(
                "on_status",
                f"[PORTFOLIO] SESSION-END REPORT DEFERRED {sid}: "
                + ("sleeve position not closed yet" if holding else "awaiting real exit fill")
                + f" (mins_to_close={mins})",
            )
            return
        self._session_end_report_pending.discard(sid)
        runner._generate_daily_report(now=moment)

    def _live_base_dir(self) -> str:
        for runner in self.sleeves.values():
            bot_dir = str(getattr(runner, "bot_dir", "") or "")
            if bot_dir:
                return os.path.dirname(bot_dir)
        return ""

    def _portfolio_real_pnl_report(self, moment: datetime) -> None:
        """One portfolio-level real P&L line per session, from ``real_trips``."""
        if self._sleeves_unrestored:
            return
        mins = session_end_flatten_due(moment, self.risk_cfg.symbol)
        if mins is None:
            return
        if ((self._pending_order is not None or self.guard.fill_pending)
                and mins > _SESSION_END_REPORT_MIN_MINUTES):
            return
        key = self._session_end_marker(moment).replace("|flatten", "|real_pnl")
        if key == self._portfolio_real_pnl_report_key:
            return
        live = self._live_base_dir()
        if not live:
            return
        try:
            from src.scorecard.book import real_book
            aware = moment if moment.tzinfo is not None else moment.replace(tzinfo=_TZ_TPE)
            book = real_book(aware, live)
        except Exception:
            logger.warning("[PORTFOLIO] real P&L report read failed", exc_info=True)
            return
        if not book.get("available"):
            return
        today = book.get("today") or {}
        period = book.get("period") or {}
        line = (
            "[PORTFOLIO] 實單損益 Real P&L · "
            f"今日 today gross {int(today.get('gross_pnl') or 0):+,} "
            f"net {float(today.get('net_pnl') or 0):+,.0f} · "
            f"累計 period gross {int(period.get('gross_pnl') or 0):+,} "
            f"net {float(period.get('net_pnl') or 0):+,.0f}"
        )
        self._emit("on_status", line)
        notify = self._discord_notify
        if callable(notify):
            try:
                notify(line)
            except TypeError:
                try:
                    notify(line)
                except Exception:
                    logger.warning("[PORTFOLIO] real P&L Discord failed", exc_info=True)
            except Exception:
                logger.warning("[PORTFOLIO] real P&L Discord failed", exc_info=True)
        self._portfolio_real_pnl_report_key = key
        self.persist_state(now=moment)

    def flatten_session_end_after_resume(self, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Session-end flatten right after resume. Halted books send nothing."""
        return self.maybe_session_end_flatten(now=now)

    def maybe_session_end_flatten(self, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Force-close sleeve sims once per session, then let rebalance send the net.

        A halt sends nothing, including this flatten. The one-shot key latches
        only when the book is confirmed flat. A timeout halts and does not
        re-send. A fill that is still pending is not sent twice.
        """
        moment = _now_tpe(now)
        if session_end_flatten_due(moment, self.risk_cfg.symbol) is None:
            return None
        if self.guard.halted:
            self._maybe_alert_halted_session_end_skip(moment)
            return None
        marker = self._session_end_marker(moment)
        if self._session_end_flattened_key == marker:
            return None
        if self._pending_order is not None:
            return None
        self._flatten_sleeve_sims("session_end", now=moment)
        sent = self._rebalance_body(moment, price_hint=self._last_price, trigger="session_end")
        if self.current_real_net_qty == 0 and self._pending_order is None:
            self._session_end_flattened_key = marker
        return sent

    def acknowledge_simulated_fill(self) -> None:
        """The executor represents an order that already filled.

        Unit tests use this so one call still moves the net book. A live
        accept leaves it unset.
        """
        self._accept_as_fill = True

    def note_book_change(self, generation: int) -> None:
        """Raise ``last_book_change_gen``.

        Only an OpenInterest reply with a generation strictly newer than
        this floor confirms a book change. Send, an own fill, and a
        reconcile that consumed a reply all come through here.
        """
        gen = int(generation)
        if gen > self._last_book_change_gen:
            self._last_book_change_gen = gen

    def note_oi_floor(self, reply_gen: int) -> None:
        """Same floor as :meth:`note_book_change`."""
        self.note_book_change(reply_gen)

    def oi_reply_confirms(self, reply_gen: int | None) -> bool:
        """True when this OpenInterest reply may confirm the book.

        Only a generation strictly newer than ``last_book_change_gen``
        confirms. A missing generation is not a stale reply.
        """
        if reply_gen is None:
            return True
        return int(reply_gen) > self._last_book_change_gen

    def note_seq_fill(
        self,
        seq_no: str,
        fill_price: int,
        *,
        qty: int | None = None,
        oi_gen: int | None = None,
        now: datetime | None = None,
        fill_dt: str = "",
    ) -> bool:
        """Book ``qty`` of the pending order. The unfilled remainder stays pending.

        A deal price also goes on the sleeve trade the order was for, when
        exactly one sleeve moved (#432).
        """
        pending = self._pending_order
        seq = str(seq_no or "").strip()
        if pending is None or seq != pending["seq"]:
            return False
        intent = pending["intent"]
        original = abs(int(intent.delta_qty))
        filled = int(pending.get("filled") or 0)
        remaining = original - filled
        if remaining <= 0:
            return False
        take = remaining if qty is None else min(remaining, max(0, int(qty)))
        if take <= 0:
            return False
        sign = 1 if int(intent.delta_qty) > 0 else -1
        price = int(fill_price or 0)
        source = "deal"
        if price <= 0:
            price = int(pending["price"] or 0)
            source = "estimate"
        moment = _now_tpe(now)
        done = filled + take >= original
        self._commit_book(
            intent, seq, moment, fill_price=price,
            book_delta=sign * take, clear_pending=done,
            price_source=source, fill_dt=fill_dt,
        )
        self._guarded("sleeve fill price", self._price_order_legs,
                      seq, int(fill_price or 0), fill_dt, moment,
                      filled + take, done)
        if not done:
            pending["filled"] = filled + take
            self._pending_order = pending
            self.persist_state(now=moment)
        else:
            self._finish_fill_guard(pending["action"])
            self._note_late_fill_settled(seq)
        if oi_gen is not None:
            self.note_book_change(oi_gen)
        return True

    def release_unconfirmed_session_flatten(self, seq_no: str, *, now: datetime | None = None) -> bool:
        """Session-end close timed out. Halt, and do not re-send.

        The order stays pending so its own late fill books once. The latch
        stays unset. Returns False when this timeout is not that close.
        """
        pending = self._pending_order
        seq = str(seq_no or "").strip()
        if pending is None or seq != pending["seq"]:
            return False
        intent = pending.get("intent")
        reason = str(getattr(intent, "reason", "") or "")
        if not reason.startswith("session_end") or int(pending.get("target") or 0) != 0:
            return False
        if not self.guard.halted:
            self.guard.on_position_unknown(
                f"session-end close fill not confirmed seq={seq}"
            )
        if self.guard.fill_pending:
            self.guard.fill_pending = False
            self.guard.fill_pending_type = ""
        return True

    def arm_late_fill_recovery(self, seq_no: str) -> bool:
        """A fill timeout just halted on the pending order (#421).

        The caller arms this only when that timeout set the halt. The halt
        is lifted once the same order settles by its own rows and a fresh
        OpenInterest read matches the book. Any other halt reason, a
        restart, or a zero-fill reject keeps it halted.
        """
        pending = self._pending_order
        seq = str(seq_no or "").strip()
        if pending is None or seq != pending["seq"] or not self.guard.halted:
            return False
        self._late_fill_recovery = {
            "seq": seq, "reason": self.guard.halt_reason, "settled": False,
        }
        return True

    def _note_late_fill_settled(self, seq: str) -> None:
        marker = self._late_fill_recovery
        if marker is not None and marker["seq"] == seq:
            marker["settled"] = True

    def _maybe_lift_timeout_halt(self, moment: datetime) -> bool:
        """Lift the timeout's halt after its order settled and OI matched."""
        marker = self._late_fill_recovery
        if (
            marker is None
            or not marker["settled"]
            or self._pending_order is not None
            or not self.guard.halted
            or self.guard.halt_reason != marker["reason"]
        ):
            return False
        net = int(self.current_real_net_qty)
        self.guard.clear_halt()
        msg = (
            f"[PORTFOLIO] RECOVERED: seq={marker['seq']} filled after its fill "
            f"timeout and OpenInterest matches book {net:+d}. Halt lifted; "
            "automatic orders resume."
        )
        self._notify_priority(msg)
        self.alerts.append(msg)
        self._emit("on_status", msg)
        self.persist_state(now=moment)
        return True

    def note_order_rejected(
        self, seq_no: str, *, now: datetime | None = None, reason: str = "",
    ) -> bool:
        """C/Y reject: net stays, pending clears. Does not assume a fill.

        After a partial fill (an IOC market order cancels what it could not
        fill) the lots already booked stay, and the order is done: the
        current net is now its end state.

        A tracked entry that filled nothing posts one order-failed notice
        and flattens that sleeve's unconfirmed sim entry (#603). Exit
        rejects and untracked rejects stay on the master halt path.
        """
        pending = self._pending_order
        seq = str(seq_no or "").strip()
        if pending is None or seq != pending["seq"]:
            return False
        intent = pending.get("intent")
        action = str(pending.get("action") or "")
        if not action and intent is not None:
            action = "exit" if intent.is_risk_reducing else "entry"
        self._pending_order = None
        filled_qty = int(pending.get("filled") or 0)
        entry_sleeves: list[str] = []
        if filled_qty <= 0:
            if action == "entry":
                entry_sleeves = self._entry_reject_sleeve_ids(seq)
            self._guarded("sleeve seq unwind", self._unwind_order_legs, seq)
        if filled_qty == 0 and action == "entry":
            detail = str(reason or "").strip() or (
                f"entry rejected seq={seq or '?'} nothing filled")
            if intent is not None:
                self._guarded(
                    "order failed notice", self._notify_order_failed, intent,
                    ("entry_rejected", detail),
                )
            self._guarded(
                "unfilled entry flatten",
                self._hold_rejected_entry_sleeves, entry_sleeves,
            )
        if filled_qty > 0:
            self._pending_target_net = None
            self._finish_fill_guard(pending["action"])
            self._note_late_fill_settled(seq)
            self._guarded(
                "sleeve fill price", self._price_order_legs, seq,
                0, "", _now_tpe(now), filled_qty, True,
            )
            self._emit(
                "on_status",
                f"[PORTFOLIO] seq={seq} partial fill {int(pending['filled'])}/"
                f"{abs(int(pending['delta']))}, rest cancelled; net "
                f"{int(self.current_real_net_qty):+d}",
            )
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
            "filled": 0,
        }
        self._late_fill_recovery = None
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
        # A halt stays until a person calls clear_halt. A late fill alone
        # does not lift it; see arm_late_fill_recovery for the one case.

    def _commit_book(
        self,
        intent: NetOrderIntent,
        seq_no: str,
        moment: datetime,
        *,
        fill_price: int | None = None,
        book_delta: int | None = None,
        clear_pending: bool = True,
        price_source: str = "",
        fill_dt: str = "",
    ) -> None:
        """Move the book. ``price_source``: ``deal`` (the order's deal row),
        ``estimate`` (the price hint: an OpenInterest confirm or a simulated
        accept) or ``paper``."""
        price = intent.price_hint if fill_price is None else int(fill_price)
        delta = int(intent.delta_qty if book_delta is None else book_delta)
        source = price_source or ("paper" if self.execution_mode == "paper" else "estimate")
        self._update_simulated_net_pnl(
            delta, int(price or 0), moment, seq=seq_no, estimated=source == "estimate",
        )
        if book_delta is None:
            self.current_real_net_qty = int(intent.target_net_qty)
        else:
            self.current_real_net_qty = int(self.current_real_net_qty) + delta
        if clear_pending:
            self._pending_order = None
            self._pending_target_net = None
        self._stats["net_orders_emitted"] += 1
        self._stats["net_lots_traded"] += abs(delta)
        saved_legs = max(0, self._stats["gross_sleeve_transitions"] - self._stats["net_lots_traded"])
        self._stats["estimated_cost_saved_twd"] = round(
            (saved_legs / 2.0) * float(self.risk_cfg.cost_per_rt_twd), 2
        )
        self._append_net_order_log(
            intent, seq_no=seq_no, fill_price=int(price or 0), fill_qty=abs(delta),
            fill_time=_deal_time_text(fill_dt, moment), price_source=source,
        )
        if self.execution_mode == "auto" and source != "paper":
            self._guarded("fill notice", self._notify_fill_confirmed,
                          intent, delta, int(price or 0), source, seq_no)
            self._guarded(
                "position log", self._append_position_log,
                intent, seq_no, delta, int(price or 0), source, moment,
            )
        self._emit("on_net_order", intent)
        self.persist_state(now=moment)
        try:
            from src.scorecard.events import record_booking
            record_booking(
                self, intent, seq_no,
                fill_price=int(price or 0),
                price_source=source,
                fill_dt=fill_dt,
                qty=abs(delta),
            )
        except Exception:
            pass

    def _record_send_event(self, intent, seq_no: str, decline) -> None:
        """Record-only send snapshot. Never raises into the order path."""
        try:
            from src.scorecard.events import record_send
            meta = self._exec_send_meta
            sent_at = meta[1] if meta else ""
            ack_at = meta[2] if meta else ""
            record_send(
                self, intent, seq_no,
                sent_at=str(sent_at or ""), ack_at=str(ack_at or ""),
                decline=decline,
            )
        except Exception:
            pass

    def _notify_fill_confirmed(
        self, intent: NetOrderIntent, delta: int, price: int, source: str, seq_no: str,
    ) -> None:
        payload = self._order_payload("fill_confirmed", intent, seq_no)
        payload.update({
            "side": "BUY" if delta > 0 else "SELL",
            "fill_qty": abs(int(delta)),
            "price": int(price),
            "estimated": source != "deal",
            "net_after": int(self.current_real_net_qty),
        })
        self._add_holders(payload, self.current_real_net_qty)
        entered = {leg["sleeve"] for leg in payload["legs"] if leg["action"] == "entry"}
        for row in payload.get("holders") or []:
            if not row["price"] and row["sleeve"] in entered:
                row["price"] = int(price)  # stamped on the sleeve after this notice
        self._notify_order_event(payload)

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
        still pending and this read is the pre-fill book or a partial fill
        between the book and the target, which its own deal and cancel rows
        settle). A pending order whose target qty is on this read is
        confirmed only when the reply generation is strictly newer than the
        floor. The generation in flight when we sent (gen == floor) stays
        unconfirmed.
        """
        broker_net = int(broker_net_qty)
        moment = _now_tpe(now)
        pending = self._pending_order
        if pending is not None and broker_net == int(pending["target"]):
            if not self.oi_reply_confirms(reply_gen):
                return None
            remainder = int(pending["target"]) - int(self.current_real_net_qty)
            filled_qty = abs(int(pending["intent"].delta_qty))
            self._commit_book(
                pending["intent"], pending["seq"], moment,
                fill_price=int(pending["price"] or 0),
                book_delta=remainder,
                price_source="estimate",
            )
            self._finish_fill_guard(pending["action"])
            # Qty is known; the deal price may still arrive via note_late_deal.
            self._guarded(
                "sleeve fill price", self._price_order_legs, pending["seq"],
                0, "", moment, filled_qty, True,
            )
            if reply_gen is not None:
                self.note_book_change(reply_gen)
            self._maybe_lift_timeout_halt(moment)
            return True
        if not self.oi_reply_confirms(reply_gen):
            return None
        if pending is not None:
            low, high = sorted((int(self.current_real_net_qty), int(pending["target"])))
            if low <= broker_net <= high:
                return None
        if broker_net == self.current_real_net_qty:
            if reply_gen is not None:
                self.note_book_change(reply_gen)
            self._maybe_lift_timeout_halt(moment)
            return True
        msg = (
            f"Account net OI mismatch: broker={broker_net} vs "
            f"coordinator={self.current_real_net_qty} — halting automatic orders"
        )
        self._late_fill_recovery = None
        self.guard.on_position_unknown(msg)
        if reply_gen is not None:
            self.note_book_change(reply_gen)
        self.persist_state(now=moment)
        return False

    def stop_all(self, *, keep_position: bool = False, now: datetime | None = None) -> PortfolioSnapshot:
        """Stop sleeves and flatten the net book unless keep_position is set.

        A keep-position stop suppresses the strategies first, as the per-bot
        ``_stop_live`` does. ``LiveRunner.stop`` flushes the partial bar;
        with the strategy live a multi-minute sleeve could fill and save an
        entry no order was sent for, and the next start would send it.
        """
        moment = _now_tpe(now)
        if keep_position:
            self.set_suppress_strategy(True)

        for runner in self.sleeves.values():
            try:
                self._stop_sleeve(runner, keep_position=keep_position)
            except Exception as exc:
                logger.warning("[PORTFOLIO] Error stopping sleeve %s: %s", runner.bot_name, exc)

        # A halt blocks every automatic order, including this flatten.
        # An in-flight entry is not stacked under a second order; the STOP
        # loop waits it out and only then flattens, if the halt has cleared.
        if not keep_position and not self.guard.halted:
            self.flatten_for_operator_stop(now=moment)
        elif not keep_position and self.guard.halted:
            if self.current_real_net_qty != 0:
                logger.warning(
                    "[PORTFOLIO] STOP declined; open book %+d left for the operator",
                    int(self.current_real_net_qty),
                )

        return self.persist_state(now=moment)

    def stop_summary(self) -> dict[str, Any]:
        """Mode, book, each real sleeve's trades and sim P&L, paper sleeves summed.

        The numbers the per-bot ``bot_stopped`` notice posts (its
        ``LiveRunner`` summary), for the portfolio's clean-stop notice.
        """
        real: list[dict[str, Any]] = []
        paper = {"sleeves": 0, "trades": 0, "pnl": 0}
        for sid, runner in self.sleeves.items():
            trades = list(getattr(runner.broker, "trades", []) or [])
            pnl = int(round(sum(float(t.pnl or 0) for t in trades)))
            if self.is_real_sleeve(sid):
                spec = self._spec_by_id.get(sid)
                real.append({
                    "sleeve": sid,
                    "strategy": spec.strategy_name if spec is not None else "",
                    "trades": len(trades),
                    "real_trades": sum(1 for t in trades if getattr(t, "source", "") == "real"),
                    "pnl": pnl,
                })
            else:
                paper["sleeves"] += 1
                paper["trades"] += len(trades)
                paper["pnl"] += pnl
        return {
            "mode": self.execution_mode,
            "book": int(self.current_real_net_qty),
            "real": real,
            "paper": paper,
        }

    def flatten_for_operator_stop(self, *, now: datetime | None = None) -> NetOrderIntent | None:
        """Flatten the net book for an operator STOP.

        A halt sends nothing. An in-flight order is not stacked under a
        second order.
        """
        if self.guard.halted or self._pending_order is not None or self.current_real_net_qty == 0:
            return None
        moment = _now_tpe(now)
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
            res_seq, simulate = self._send_to_executor(intent)
            if not res_seq:
                return None
            seq_no = res_seq
            if not simulate:
                self._arm_pending(seq_no, intent, moment)
                book = False
            self._guarded("order notice", self._notify_order_sent, intent, seq_no)
            try:
                meta = self._exec_send_meta
                decline = meta[3] if meta else None
                self._record_send_event(intent, seq_no, decline)
            except Exception:
                pass
        if book:
            self._commit_book(intent, seq_no, moment)
        return intent

    # ── Persistence & Snapshot ──

    def _append_position_log(
        self,
        intent: NetOrderIntent,
        seq_no: str,
        delta: int,
        price: int,
        source: str,
        moment: datetime,
    ) -> None:
        """One real booking in the public position-log shape. Never read back.

        First line of a seq keeps that seq; later partials are ``seq#2``.
        The counter is memory only, 256 seqs. A write error reaches ``_guarded``.
        """
        from ..market_data.kline_config import resolve_order_symbol

        symbol = str(self.risk_cfg.symbol or "")
        try:
            product = resolve_order_symbol(symbol)
        except Exception:
            product = symbol
        seq = str(seq_no or "").strip()
        parts: dict[str, int] | None = getattr(self, "_position_log_parts", None)
        if parts is None:
            parts = {}
            self._position_log_parts = parts
        seen = int(parts.get(seq, 0)) + 1
        rec = {
            "ts": moment.isoformat(timespec="seconds"),
            "bot_id": os.path.basename(os.path.normpath(self.state_dir)),
            "account": "",
            "product": product,
            "order_seq": seq if seen == 1 else f"{seq}#{seen}",
            "side": "BUY" if int(delta) > 0 else "SELL",
            "qty": abs(int(delta)),
            "fill_price": int(price),
            "price_source": "deal" if source == "deal" else "fill_poller",
            "action": "EXIT" if intent.is_risk_reducing else "ENTRY",
            "net_position_after": None,
            "net_status": "unanswered",
            "bot_position_after": int(self.current_real_net_qty),
        }
        path = self.state_dir / "position_log.jsonl"
        path.parent.mkdir(parents=True, exist_ok=True)
        with open(path, "a", encoding="utf-8", newline="\n") as fh:
            fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        if seq not in parts and len(parts) >= 256:
            parts.pop(next(iter(parts)))
        parts[seq] = seen
        # A newer fill overtakes any still-unanswered older fill.
        self._position_log_latest = dict(rec)
        self._position_log_net_answered = False

    def answer_position_log_net(self, net: int, moment: datetime | None = None) -> None:
        """Append one NET_UPDATE for the newest unanswered fill. Never read back.

        The fill line itself is left byte for byte. A later fill that
        arrived first leaves the older line unanswered. A second call
        after the answer writes nothing.
        """
        latest = getattr(self, "_position_log_latest", None)
        if not latest or getattr(self, "_position_log_net_answered", True):
            return
        stamp = moment if moment is not None else _now_tpe(None)
        rec = {
            "event": "NET_UPDATE",
            "ts": stamp.isoformat(timespec="seconds"),
            "bot_id": latest.get("bot_id", ""),
            "account": "",
            "product": latest.get("product", ""),
            "order_seq": latest.get("order_seq", ""),
            "side": latest.get("side", ""),
            "qty": latest.get("qty", 0),
            "fill_price": latest.get("fill_price"),
            "price_source": latest.get("price_source", ""),
            "action": latest.get("action", ""),
            "net_position_after": int(net),
            "net_status": "answered",
            "bot_position_after": latest.get("bot_position_after"),
        }
        path = self.state_dir / "position_log.jsonl"
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            with open(path, "a", encoding="utf-8", newline="\n") as fh:
                fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        except Exception as exc:
            if not getattr(self, "_position_log_net_fail_logged", False):
                self._position_log_net_fail_logged = True
                logger.warning(
                    "[PORTFOLIO] position log net failed: [%s] %s",
                    type(exc).__name__, exc,
                )
            return
        self._position_log_net_answered = True

    def _append_net_order_log(
        self,
        intent: NetOrderIntent,
        *,
        seq_no: str = "",
        fill_price: int = 0,
        fill_qty: int = 0,
        fill_time: str = "",
        price_source: str = "",
    ) -> None:
        """One booking: ``fill_qty`` lots at ``fill_price`` (``price_source``)."""
        rec = intent.to_dict()
        rec["seq_no"] = seq_no
        rec["execution_mode"] = self.execution_mode
        rec["fill_price"] = int(fill_price)
        rec["fill_qty"] = int(fill_qty)
        rec["fill_time"] = fill_time
        rec["price_source"] = price_source
        rec["realized_net_pnl_twd"] = round(self._realized_net_pnl_twd, 2)
        self._write_net_order_record(rec)

    def _append_late_fill_log(
        self, seq: str, *, price: int, qty: int, fill_time: str,
        booked: float, correction: float,
    ) -> None:
        """A deal price for a booking already logged at an estimate."""
        self._write_net_order_record({
            "event": "late_fill",
            "symbol": self.risk_cfg.symbol,
            "seq_no": seq,
            "execution_mode": self.execution_mode,
            "fill_price": int(price),
            "fill_qty": int(qty),
            "fill_time": fill_time,
            "price_source": "deal",
            "booked_price": round(float(booked), 2),
            "realized_correction_twd": round(float(correction), 2),
            "realized_net_pnl_twd": round(self._realized_net_pnl_twd, 2),
            "avg_real_entry_price": round(float(self._avg_real_entry_price), 2),
        })

    def _write_net_order_record(self, rec: dict[str, Any]) -> None:
        try:
            with open(self.state_dir / NET_ORDERS_FILENAME, "a", encoding="utf-8") as f:
                f.write(json.dumps(rec, ensure_ascii=False) + "\n")
                f.flush()
                try:
                    os.fsync(f.fileno())
                except OSError as exc:
                    logger.warning(
                        "[PORTFOLIO] %s fsync failed (%s); line written",
                        NET_ORDERS_FILENAME, exc)
        except OSError as exc:
            # Both: the module log, and on_status, which run_portfolio
            # routes to rb._log (the process log). Never raise into the
            # trading loop. seq_no and event only — no account fields.
            msg = (
                f"[PORTFOLIO] WARNING {NET_ORDERS_FILENAME} not written ({exc}); "
                f"seq={rec.get('seq_no', '')} event={rec.get('event', 'booking')} "
                "missing from the real ledger"
            )
            logger.warning(msg)
            self._emit("on_status", msg)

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
        if self._sleeves_unrestored:
            # The runners do not hold verified sleeves. Keep the saved rows,
            # or none when there were none: never the runners' positions.
            sleeve_rows = [dict(row) for row in self._saved_sleeve_rows]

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
        payload = snap.to_dict()
        payload["trading_guard"] = self.guard.to_dict()
        payload["broker_loss_today"] = int(self._broker_loss_today)
        payload["broker_loss_day_key"] = self._broker_loss_day_key
        if self._pending_target_net is not None:
            payload["pending_target_net"] = int(self._pending_target_net)
        payload["avg_real_entry_price"] = float(self._avg_real_entry_price)
        payload["portfolio_real_pnl_report_key"] = str(
            self._portfolio_real_pnl_report_key or "")
        payload["app_version"] = str(getattr(self, "app_version", "") or "")
        payload["git_commit"] = str(getattr(self, "git_commit", "") or "")
        payload["started_at"] = str(getattr(self, "started_at", "") or "")
        payload["capital_api_version"] = str(getattr(self, "capital_api_version", "") or "")
        try:
            _atomic_write_json(self.state_dir / STATE_FILENAME, payload)
        except OSError as exc:
            # Both: the module log, and on_status, which run_portfolio
            # routes to rb._log (the process log).
            msg = (f"[PORTFOLIO] WARNING {STATE_FILENAME} not saved ({exc}); "
                   "the file on disk is the previous save")
            logger.warning(msg)
            self._emit("on_status", msg)
        return snap
