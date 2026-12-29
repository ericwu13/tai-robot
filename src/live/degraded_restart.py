"""Headless restart when the quote link is a zombie.

A bot is restarted only while its session is open, with more than
``MIN_MINUTES_LEFT_FOR_RESTART`` minutes left before the close, ``DEGRADED``,
and with no fresh quote tick for ``restart_after_s`` (default 300s). An
``auth_expired_507`` restart with an open position may proceed while
``mins_left > 0``, including inside that near-close window, so the child
can flatten. A flat book still skips the window. The
fresh-tick clock is ``BacktestApp._last_fresh_tick_at`` (wall clock), never
the watchdog's ``last_tick_time``. A fill in flight defers the restart and
does not consume the session budget. ``semi_auto`` alerts once
and is not restarted.

A flat book keeps one automatic restart per session. While a position is
open, up to ``MAX_HOLDING_AUTO_RESTARTS`` automatic restarts may run in
the same session, each at least ``RESTART_SPACING_S`` after the previous
restart's recorded time, and each keeps the position. An operator
``restart-keep`` uses the same resume handoff, does not consume that
budget, and still records its time so the spacing applies to the next
automatic restart.

The budget lives in ``{bot_dir}/auto_restart.json``. The relogin slot is
an OS file lock under the deploy root so a crash cannot leave a holder.
"""

from __future__ import annotations

import logging
import math
import os
import time
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from src.utils.file_lock import _lock_nb, _open_lock_fd, _unlock_fd

from .host_stall import deploy_root
from .live_runner import LiveRunner, minutes_until_session_close, session_for
from .session_store import load_session, save_session
from .tick_watchdog import TickWatchdog

_TZ_TAIPEI = timezone(timedelta(hours=8))

logger = logging.getLogger(__name__)
_snapshot_error: str | None = None

AUTO_RESTART_FILENAME = "auto_restart.json"
RELOGIN_SLOT_NAME = ".relogin.slot"
DEFAULT_RESTART_AFTER_S = 300.0
MAX_HOLDING_AUTO_RESTARTS = 3
RESTART_SPACING_S = 300.0
OPERATOR_RESTART_COMMAND = (
    "restart-keep (keeps the position; portfolio: "
    "restart-keep --config <root>\\portfolio.yaml)"
)
# One login slot for the whole fleet: 13 bots, 45s each.
DEFAULT_RELOGIN_WAIT_S = 13 * 45
PID_WAIT_S = 60.0
# Session-end flatten is 2 minutes, 5 on settlement day. The handoff
# (pid wait + relogin slot + login) has to finish before that window.
_SESSION_END_CLOSE_MAX_MIN = 5
_DEFAULT_LOGIN_TIMEOUT_S = 90.0
MIN_MINUTES_LEFT_FOR_RESTART = max(
    TickWatchdog.NEAR_CLOSE_SUPPRESS,
    _SESSION_END_CLOSE_MAX_MIN
    + math.ceil((PID_WAIT_S + DEFAULT_RELOGIN_WAIT_S + _DEFAULT_LOGIN_TIMEOUT_S) / 60.0),
)

# path -> fd this process holds. The OS drops it when the fd closes.
_HELD_SLOTS: dict[str, int] = {}


@dataclass(frozen=True)
class RestartDecision:
    session_key: str
    reason: str = ""


@dataclass(frozen=True)
class AlertOnly:
    """Already restarted this session, or semi_auto. Do not spawn."""

    session_key: str
    reason: str


@dataclass(frozen=True)
class Defer:
    reason: str


@dataclass(frozen=True)
class Noop:
    reason: str = ""


def auth_restart_refused(outcome) -> bool:
    """True only when the policy refused the restart.

    ``Noop`` (market closed, waiting) and ``Defer`` (fill pending) are
    not refusals. Fail-close runs only for ``AlertOnly``.
    ``restart_spacing`` is a wait, not a session refusal: the next poll
    may restart once five minutes have passed.
    """
    if not isinstance(outcome, AlertOnly):
        return False
    return outcome.reason != "restart_spacing"


def _taipei_now() -> datetime:
    return datetime.now(_TZ_TAIPEI)


def auto_restart_path(bot_dir: str) -> str:
    return os.path.join(bot_dir, AUTO_RESTART_FILENAME)


def _parse_marker_time(value) -> datetime | None:
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_TZ_TAIPEI)
    return parsed


def _as_taipei(dt: datetime) -> datetime:
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_TZ_TAIPEI)
    return dt.astimezone(_TZ_TAIPEI)


def read_restart_budget(bot_dir: str, session_key: str) -> tuple[str, int, str | None]:
    """``(status, count, at)`` for ``session_key``.

    ``none`` — no marker, or a readable marker for another session.
    ``ok`` — current session, count and last-restart time are usable.
    ``capped`` — the file exists but cannot be trusted; treat as the cap.
    An old marker with only ``session_key`` / ``at`` counts as 1 at ``at``.
    """
    path = auto_restart_path(bot_dir)
    if not os.path.isfile(path):
        return "none", 0, None
    data = load_auto_restart(bot_dir)
    if not isinstance(data, dict):
        return "capped", MAX_HOLDING_AUTO_RESTARTS, None
    key = data.get("session_key")
    if key != session_key:
        if isinstance(key, str) and key:
            return "none", 0, None
        return "capped", MAX_HOLDING_AUTO_RESTARTS, None
    at = data.get("at")
    if _parse_marker_time(at) is None:
        return "capped", MAX_HOLDING_AUTO_RESTARTS, None
    if "count" not in data:
        return "ok", 1, str(at)
    raw = data.get("count")
    if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
        return "capped", MAX_HOLDING_AUTO_RESTARTS, str(at)
    return "ok", int(raw), str(at)


def restart_count_for_alert(bot_dir: str, session_key: str) -> int:
    status, count, _at = read_restart_budget(bot_dir, session_key)
    if status == "none":
        return 0
    return int(count)


def save_auto_restart(bot_dir: str, session_key: str, *,
                      old_pid: int | None = None,
                      pending_notify: bool = True,
                      at: str | None = None,
                      operator: bool = False) -> dict:
    """Atomically write the session marker (``os.replace``).

    An automatic restart increments ``count``. An operator ``restart-keep``
    leaves ``count`` unchanged and only records ``at``.
    """
    status, prev_count, _prev_at = read_restart_budget(bot_dir, session_key)
    if operator:
        if status == "capped":
            count = MAX_HOLDING_AUTO_RESTARTS
        elif status == "ok":
            count = prev_count
        else:
            count = 0
    elif status == "ok":
        count = prev_count + 1
    elif status == "capped":
        count = MAX_HOLDING_AUTO_RESTARTS
    else:
        count = 1
    payload = {
        "session_key": session_key,
        "at": at or _taipei_now().isoformat(timespec="seconds"),
        "old_pid": int(old_pid if old_pid is not None else os.getpid()),
        "pending_notify": bool(pending_notify),
        "count": int(count),
    }
    os.makedirs(bot_dir, exist_ok=True)
    save_session(auto_restart_path(bot_dir), payload)
    return payload


def load_auto_restart(bot_dir: str) -> dict | None:
    data = load_session(auto_restart_path(bot_dir))
    if not isinstance(data, dict):
        return None
    return data


def clear_pending_notify(bot_dir: str) -> dict | None:
    """Flip ``pending_notify`` to False. ``session_key`` stays.

    Returns the record that was pending, or None when there is nothing
    to announce. A second call returns None and does not rewrite a
    record that is already clear, so the session budget stays consumed.
    """
    data = load_auto_restart(bot_dir)
    if data is None or data.get("pending_notify") is not True:
        return None
    announced = dict(data)
    data["pending_notify"] = False
    save_session(auto_restart_path(bot_dir), data)
    return announced


def relogin_slot_path(bot_dir: str) -> str | None:
    root = deploy_root(bot_dir)
    if not root:
        return None
    return os.path.join(root, RELOGIN_SLOT_NAME)


def _close_fd(fd: int) -> None:
    try:
        os.close(fd)
    except OSError:
        pass


def acquire_relogin_slot(bot_dir: str, *, wait_s: float = DEFAULT_RELOGIN_WAIT_S,
                         poll_s: float = 0.25, sleep=None,
                         monotonic=None) -> bool:
    """Take the host relogin lock. False when ``wait_s`` elapses.

    Each caller opens its own fd. A second thread in this process waits
    like any other process. Callers release with
    :func:`release_relogin_slot`.
    """
    path = relogin_slot_path(bot_dir)
    if not path:
        return False
    key = os.path.abspath(path)
    pause = time.sleep if sleep is None else sleep
    clock = time.monotonic if monotonic is None else monotonic
    deadline = clock() + max(0.0, float(wait_s))
    poll = 0.05 if poll_s is None or float(poll_s) <= 0 else float(poll_s)
    fd = _open_lock_fd(path)
    try:
        while True:
            if _lock_nb(fd):
                _HELD_SLOTS[key] = fd
                return True
            now = clock()
            if now >= deadline:
                _close_fd(fd)
                return False
            pause(min(poll, max(0.0, deadline - now)))
    except BaseException:
        if _HELD_SLOTS.get(key) != fd:
            _close_fd(fd)
        raise


def release_relogin_slot(bot_dir: str) -> None:
    """Drop the slot this process holds. A second call is a no-op."""
    path = relogin_slot_path(bot_dir)
    if not path:
        return
    key = os.path.abspath(path)
    fd = _HELD_SLOTS.pop(key, None)
    if fd is None:
        return
    try:
        _unlock_fd(fd)
    except OSError:
        pass
    _close_fd(fd)


def wait_for_old_pid(pid: int, *, timeout_s: float = PID_WAIT_S,
                     poll_s: float = 0.25, sleep=None, monotonic=None,
                     alive=None) -> bool:
    """True once ``LiveRunner._pid_alive(pid)`` is false. False on timeout."""
    pid = int(pid)
    if pid <= 0:
        return True
    check = LiveRunner._pid_alive if alive is None else alive
    pause = time.sleep if sleep is None else sleep
    clock = time.monotonic if monotonic is None else monotonic
    deadline = clock() + max(0.0, float(timeout_s))
    poll = 0.05 if poll_s is None or float(poll_s) <= 0 else float(poll_s)
    while True:
        if not check(pid):
            return True
        now = clock()
        if now >= deadline:
            return False
        pause(min(poll, max(0.0, deadline - now)))


def poll_old_pid_until_exit_or_budget(
    pid: int,
    symbol: str | None,
    *,
    poll_s: float = 0.25,
    sleep=None,
    alive=None,
    minutes_left=None,
) -> tuple[str, int | None]:
    """After ``wait_for_old_pid`` timed out. ``("exited", None)`` or ``("budget", mins)``.

    Same ``poll_s`` default as :func:`wait_for_old_pid`. Give up when
    ``minutes_until_session_close`` is ``None`` or at or under
    ``MIN_MINUTES_LEFT_FOR_RESTART`` — the gate ``observe_app`` already
    uses, not a new timeout. ``symbol`` is that gate's order symbol
    (``resolve_order_symbol`` of the deploy arg). This does not call
    ``save_auto_restart`` and does not touch ``session_key`` or
    ``pending_notify``.

    Budget is checked before liveness. A closed or near-close session
    does not fall through to login even if the pid died on the same poll.
    """
    check = LiveRunner._pid_alive if alive is None else alive
    pause = time.sleep if sleep is None else sleep
    mins_fn = minutes_until_session_close if minutes_left is None else minutes_left
    poll = 0.05 if poll_s is None or float(poll_s) <= 0 else float(poll_s)
    while True:
        try:
            mins = mins_fn(symbol)
        except TypeError:
            mins = mins_fn()
        if mins is None or mins <= MIN_MINUTES_LEFT_FOR_RESTART:
            return "budget", mins
        if not check(int(pid)):
            return "exited", None
        pause(poll)


def _snapshot_degraded(app) -> bool:
    global _snapshot_error
    host = getattr(app, "_link_host", None)
    snap = getattr(host, "snapshot", None)
    if not callable(snap):
        return False
    try:
        data = snap()
    except Exception as exc:
        name = type(exc).__name__
        if name != _snapshot_error:
            _snapshot_error = name
            logger.warning(
                "degraded-restart: link snapshot raised %s; treating as not degraded",
                name,
            )
        return False
    _snapshot_error = None
    if not isinstance(data, dict):
        return False
    return bool(data.get("degraded"))


def _fresh_tick_at(app) -> float:
    try:
        return float(getattr(app, "_last_fresh_tick_at", 0.0) or 0.0)
    except (TypeError, ValueError):
        return 0.0


def _confirmed_close_never_sent(app) -> bool:
    """True when the sim already closed but the real exit was never accepted.

    ``real_entry_confirmed`` stays set until the exit fill. The closed
    trade's empty ``exit_order_seq`` means ``SendFutureOrderCLR`` did not
    return OK, so the broker lot is still open.
    """
    guard = getattr(app, "_trading_guard", None)
    if not bool(getattr(guard, "real_entry_confirmed", False)):
        return False
    runner = getattr(app, "_live_runner", None)
    broker = getattr(runner, "broker", None) if runner is not None else None
    trades = list(getattr(broker, "trades", None) or [])
    if not trades:
        return False
    last = trades[-1]
    if str(getattr(last, "exit_order_seq", "") or "").strip():
        return False
    try:
        return int(getattr(last, "qty", 0) or 0) > 0
    except (TypeError, ValueError):
        return False


def holding_open_position(app) -> bool:
    """True when a restart must still be able to flatten.

    Portfolio: non-zero ``current_real_net_qty`` or any sleeve still open.
    Single-bot / EXE: non-zero broker ``position_size``, or a confirmed
    real lot whose sim close never got an accepted exit order.
    """
    coord = getattr(app, "_portfolio_coord", None)
    if coord is not None:
        try:
            if int(getattr(coord, "current_real_net_qty", 0) or 0) != 0:
                return True
        except (TypeError, ValueError):
            pass
        sleeves = getattr(coord, "sleeves", None) or {}
        for runner in getattr(sleeves, "values", lambda: [])():
            broker = getattr(runner, "broker", None)
            try:
                if int(getattr(broker, "position_size", 0) or 0) > 0:
                    return True
            except (TypeError, ValueError):
                continue
        return False
    runner = getattr(app, "_live_runner", None)
    broker = getattr(runner, "broker", None) if runner is not None else None
    try:
        if int(getattr(broker, "position_size", 0) or 0) > 0:
            return True
    except (TypeError, ValueError):
        return False
    return _confirmed_close_never_sent(app)


def holding_real_position(app) -> bool:
    """True when a real position is open for the restart budget and alerts.

    Auto portfolio: non-zero real net, or an open sleeve whose spec is
    ``execution_mode == "real"``. Paper sleeves never count. A paper-mode
    portfolio and a single bot keep master's ``holding_open_position``.
    """
    coord = getattr(app, "_portfolio_coord", None)
    if coord is None:
        return holding_open_position(app)
    mode = str(getattr(coord, "execution_mode", "") or "")
    if mode != "auto":
        return holding_open_position(app)
    try:
        if int(getattr(coord, "current_real_net_qty", 0) or 0) != 0:
            return True
    except (TypeError, ValueError):
        pass
    spec_by_id = getattr(coord, "_spec_by_id", None) or {}
    sleeves = getattr(coord, "sleeves", None) or {}
    for sid, runner in getattr(sleeves, "items", lambda: [])():
        spec = spec_by_id.get(sid) if hasattr(spec_by_id, "get") else None
        if spec is None or str(getattr(spec, "execution_mode", "") or "") != "real":
            continue
        broker = getattr(runner, "broker", None)
        try:
            if int(getattr(broker, "position_size", 0) or 0) > 0:
                return True
        except (TypeError, ValueError):
            continue
    return False


def _fill_is_pending(app) -> bool:
    guard = getattr(app, "_trading_guard", None)
    if getattr(guard, "fill_pending", False):
        return True
    poller = getattr(app, "_fill_poller", None)
    if getattr(poller, "active", False):
        return True
    return getattr(app, "_exit_fill_retry_ctx", None) is not None


def holding_restart_block(bot_dir: str, session_key: str, now_dt: datetime,
                          *, holding: bool) -> str:
    """Empty when the session budget still allows an automatic restart."""
    status, count, at = read_restart_budget(bot_dir, session_key)
    if status == "none":
        return ""
    if not holding:
        if status == "capped" or count >= 1:
            return "already_restarted"
        return ""
    elif status == "capped" or count >= MAX_HOLDING_AUTO_RESTARTS:
        return "restart_cap"
    parsed = _parse_marker_time(at)
    if parsed is None:
        return "restart_cap"
    elapsed = (_as_taipei(now_dt) - parsed).total_seconds()
    if elapsed < RESTART_SPACING_S:
        return "restart_spacing"
    return ""


def operator_restart_block(app, *, session_key, mins_left) -> str:
    """Empty when an operator keep-position restart may proceed.

    Same closed-session, fill-pending and semi_auto refusals as the
    automatic path. Does not use the automatic restart budget.
    """
    if session_key is None or mins_left is None or mins_left <= 0:
        return "market_closed"
    auth_expired = bool(getattr(app, "_auth_expired", False))
    if (not auth_expired
            and mins_left <= MIN_MINUTES_LEFT_FOR_RESTART):
        return "closed_or_near_close"
    if (auth_expired and mins_left <= MIN_MINUTES_LEFT_FOR_RESTART
            and not holding_open_position(app)):
        return "near_close_flat"
    if _fill_is_pending(app):
        return "fill_pending"
    mode = str(getattr(app, "_trading_mode", "") or "")
    if mode != "paper" and mode != "auto":
        return "semi_auto" if mode == "semi_auto" else "not_restartable"
    return ""


class DegradedRestartPolicy:
    """Injectable clock. ``degraded_open_since`` is the only timer."""

    def __init__(self, *, restart_after_s: float = DEFAULT_RESTART_AFTER_S,
                 now=None, now_dt=None, session_for_fn=None,
                 minutes_left_fn=None):
        self.restart_after_s = float(restart_after_s)
        self.degraded_open_since: float | None = None
        self._now = now or time.time
        self._now_dt = now_dt or _taipei_now
        self._session_for = session_for_fn or session_for
        self._minutes_left = minutes_left_fn or minutes_until_session_close
        self._alerted: set[tuple[str, str]] = set()

    def observe_app(self, app, *, bot_dir: str):
        now = float(self._now())
        auth_expired = bool(getattr(app, "_auth_expired", False))
        if not auth_expired and not _snapshot_degraded(app):
            self.degraded_open_since = None
            return Noop("not_degraded")
        session_key = self._session_for(self._now_dt())
        order_symbol = None
        runner = getattr(app, "_live_runner", None)
        watchdog = getattr(app, "_tick_watchdog", None)
        if watchdog is not None and getattr(watchdog, "order_symbol", None):
            order_symbol = watchdog.order_symbol
        elif runner is not None:
            order_symbol = getattr(runner, "symbol", None)
        try:
            mins_left = self._minutes_left(order_symbol)
        except TypeError:
            mins_left = self._minutes_left()
        # Auth expiry with an open book may restart while the session is
        # still open, even inside MIN_MINUTES_LEFT_FOR_RESTART, so the
        # child can flatten. A flat book refuses that window. Non-auth
        # restarts keep the existing near-close skip.
        if session_key is None or mins_left is None or mins_left <= 0:
            self.degraded_open_since = None
            return Noop("market_closed")
        if (not auth_expired
                and mins_left <= MIN_MINUTES_LEFT_FOR_RESTART):
            self.degraded_open_since = None
            return Noop("closed_or_near_close")
        if not auth_expired:
            fresh = _fresh_tick_at(app)
            if (self.degraded_open_since is not None
                    and fresh > self.degraded_open_since):
                # A tick after the clock started means the quote is alive,
                # even if the link machine is still DEGRADED (reply-only).
                # Do not re-arm in this same call: the next poll starts a
                # new 300s wait, so the open after an overnight DEGRADED
                # cannot restart on the first tick.
                self.degraded_open_since = None
                return Noop("fresh_tick")
            if self.degraded_open_since is None:
                self.degraded_open_since = now
                return Noop("clock_started")
            if now - self.degraded_open_since < self.restart_after_s:
                return Noop("waiting")
        if _fill_is_pending(app):
            return Defer("fill_pending")
        mode = str(getattr(app, "_trading_mode", "") or "")
        if mode != "paper" and mode != "auto":
            # semi_auto, and any other mode, is not spawned. The child
            # parser only accepts paper and auto, so this cannot escalate.
            reason = "semi_auto" if mode == "semi_auto" else "not_restartable"
            return self._alert_once(session_key, reason)
        holding = holding_real_position(app)
        coord = getattr(app, "_portfolio_coord", None)
        if (coord is not None
                and str(getattr(coord, "execution_mode", "") or "") != "auto"):
            # Paper portfolio keeps master's one restart per session.
            holding = False
        blocked = holding_restart_block(
            bot_dir, session_key, self._now_dt(),
            holding=holding,
        )
        if blocked:
            return self._alert_once(session_key, blocked)
        if (auth_expired and mins_left <= MIN_MINUTES_LEFT_FOR_RESTART
                and not holding_open_position(app)):
            # Flat and inside the handoff window: refuse, do not wait.
            return self._alert_once(session_key, "near_close_flat")
        if auth_expired:
            # Quote ticks can still be fresh and IsConnectedByID can stay 1
            # after SKOrderLib's token expires (issue #483). Skip the
            # quote-zombie wait; keep every other restart guard.
            return RestartDecision(session_key, reason="auth_expired_507")
        return RestartDecision(session_key)

    def _alert_once(self, session_key: str, reason: str):
        key = (session_key, reason)
        if key in self._alerted:
            return Noop(reason)
        self._alerted.add(key)
        return AlertOnly(session_key, reason)
