"""LiveRunner: orchestrates live bar processing, strategy execution, and logging.

Receives parsed KLine strings from the GUI (never touches COM directly).
Uses the same bar-processing sequence as BacktestEngine.run().

State machine: IDLE → WARMING_UP → RUNNING → STOPPED
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import time
from collections import deque
from datetime import date, datetime, timedelta, timezone
from enum import Enum
from typing import Callable

logger = logging.getLogger(__name__)

from ..market_data.models import Bar
from ..market_data.data_store import DataStore
from ..backtest.broker import Order, OrderSide, SimulatedBroker, Trade, _mode_to_source
from ..backtest.strategy import BacktestStrategy
from ..backtest.data_loader import parse_kline_strings
from ..backtest.engine import BacktestResult
from ..backtest.metrics import calculate_metrics
from .bar_aggregator import BarAggregator, aggregate_bars
from .csv_logger import CsvLogger
from .session_store import save_session, load_session


class LiveState(Enum):
    IDLE = "IDLE"
    WARMING_UP = "WARMING_UP"
    RUNNING = "RUNNING"
    STOPPED = "STOPPED"


# Taipei timezone (UTC+8)
_TZ_TAIPEI = timezone(timedelta(hours=8))

# Synthetic paper stop used only when a restored position has no recoverable
# stop (issue #168). Never treated as the strategy's own level, and never
# placed in semi_auto/auto (those modes alert only).
_LOSS_LIMIT_STOP_TAG = "loss_limit_stop"


def _coerce_price(value) -> int | None:
    """Positive int price, or None when the value is missing or unusable."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _position_is_open(broker) -> bool:
    """True when the broker holds a positive numeric position.

    A missing or non-numeric size (a test double that skipped broker
    setup) is treated as flat so resume/save still complete.
    """
    size = getattr(broker, "position_size", 0)
    if isinstance(size, bool) or not isinstance(size, (int, float)):
        return False
    return size > 0

# Taiwan futures sessions (approximate)
_AM_OPEN = (8, 45)   # 08:45
_AM_CLOSE = (13, 45)  # 13:45 — back-month + non-settlement days
_AM_CLOSE_SETTLEMENT = (13, 30)  # front-month on settlement day (3rd Wed)
_PM_OPEN = (15, 0)    # 15:00
# Night session closes at 05:00 next day
_NIGHT_CLOSE_MIN = 5 * 60

# One warning per process when the holiday/closure lookup raises.
_holiday_schedule_warned = False


def _taipei_now() -> datetime:
    """Return current time in Taipei timezone."""
    return datetime.now(_TZ_TAIPEI)


def _as_taipei(dt: datetime | None) -> datetime:
    """Naive datetimes are Taipei wall time. Aware ones convert to Taipei."""
    if dt is None:
        return _taipei_now()
    if dt.tzinfo is None:
        return dt.replace(tzinfo=_TZ_TAIPEI)
    return dt.astimezone(_TZ_TAIPEI)


def _session_open_date(dt: datetime) -> date:
    """OPEN date of the clock session containing a Taipei ``dt``.

    The 00:00-05:00 night tail belongs to the previous calendar day.
    Callers use this only when the clock says a session is open, so a
    Monday-before-05:00 instant never reaches here.
    """
    if dt.hour * 60 + dt.minute < _NIGHT_CLOSE_MIN:
        return (dt - timedelta(days=1)).date()
    return dt.date()


def _clock_session_key(dt: datetime) -> str | None:
    """Session key from the clock schedule, ignoring the holiday calendar.

    ``dt`` is Taipei time. Weekend rules match the historical
    ``is_market_open`` clock: Saturday is open only for the 00:00-05:00
    Friday-night tail, Sunday is closed, and Monday has no night
    carryover before 05:00.
    """
    weekday = dt.weekday()  # Mon=0, Sun=6
    minutes = dt.hour * 60 + dt.minute

    # Saturday: only the Friday-night tail (00:00-05:00).
    if weekday == 5:
        if minutes >= _NIGHT_CLOSE_MIN:
            return None
        return f"{_session_open_date(dt).isoformat()}|NIGHT"

    if weekday == 6:
        return None

    am_open = _AM_OPEN[0] * 60 + _AM_OPEN[1]
    am_close = _AM_CLOSE[0] * 60 + _AM_CLOSE[1]
    pm_open = _PM_OPEN[0] * 60 + _PM_OPEN[1]

    # Monday: no night carryover (the market was closed Sunday).
    if weekday == 0 and minutes < _NIGHT_CLOSE_MIN:
        return None
    if am_open <= minutes < am_close:
        return f"{_session_open_date(dt).isoformat()}|DAY"
    if minutes >= pm_open or minutes < _NIGHT_CLOSE_MIN:
        return f"{_session_open_date(dt).isoformat()}|NIGHT"
    return None


def session_for(dt: datetime | None = None) -> str | None:
    """Scheduled session key, or None when that session is closed.

    The key is ``YYYY-MM-DD|DAY`` or ``YYYY-MM-DD|NIGHT``, dated by the
    session OPEN date (the night tail after midnight keeps the previous
    day's key). A weekday open date that ``is_taifex_holiday`` reports
    closed — public calendar or the closures file — yields None. That
    covers the holiday's DAY and NIGHT sessions and the 00:00-05:00 tail
    of a night that opened on the holiday. The tail of a night that
    opened on a trading day stays open (Friday into Saturday, and the
    night before a Monday holiday).

    If the holiday lookup raises, the clock key is returned (fail open)
    and one warning is logged for the process (issue #198).
    """
    global _holiday_schedule_warned
    dt = _as_taipei(dt)
    key = _clock_session_key(dt)
    if key is None:
        return None
    try:
        from ..market_data.holidays import is_taifex_holiday
        if is_taifex_holiday(_session_open_date(dt)):
            return None
    except Exception as exc:
        if not _holiday_schedule_warned:
            _holiday_schedule_warned = True
            logger.warning("holiday schedule check failed: %s", exc)
    return key


def _stream_session_key(now: datetime) -> str:
    """Session a stream suppression belongs to: the open one, else the next.

    Same expiry anchor as the regime breaker. A blank string means no
    session is resolvable, and the suppression is already stale.
    """
    current = session_for(now)
    if current:
        return current
    nxt = _next_session_open(_as_taipei(now))
    return session_for(nxt) if nxt is not None else ""


def _calendar_event_ts(ev, now: datetime) -> datetime:
    """Session-open timestamp of a calendar event, for the suppression key."""
    from ..regime.switch_logic import current_session
    sessions = list(getattr(ev, "sessions", []) or [])
    live = current_session(now)
    slot = live.slot if live is not None and live.slot in sessions else (
        "NIGHT" if "NIGHT" in sessions else "DAY"
    )
    year, month, day = (int(part) for part in str(ev.date).split("-"))
    hour, minute = (15, 0) if slot == "NIGHT" else (8, 45)
    return datetime(year, month, day, hour, minute, tzinfo=_TZ_TAIPEI)


def _push_event_fresh(ts: object, now: datetime, max_age_sec: int) -> bool:
    """True when *ts* is the event's own stamp and still actionable.

    Missing, naive, and unparsable stamps are stale. The push server
    replays its ring on every connect, so a replay with no age must not
    force-close a resumed position. Same window as ``read_signal``:
    strictly younger than *max_age_sec*, and at most ``CLOCK_SKEW_SEC``
    in the future.
    """
    if not isinstance(ts, str) or not ts.strip():
        return False
    try:
        stamped = datetime.fromisoformat(ts.strip())
    except ValueError:
        return False
    if stamped.tzinfo is None:
        return False
    from ..news.signal_file import CLOCK_SKEW_SEC
    age = (
        _as_taipei(now).astimezone(timezone.utc)
        - stamped.astimezone(timezone.utc)
    ).total_seconds()
    return -CLOCK_SKEW_SEC <= age < max_age_sec


def is_market_open(dt: datetime | None = None) -> bool:
    """Check if Taiwan futures market is open.

    Uses Taipei time (UTC+8). Closed on weekends (Sat/Sun).
    Sessions: AM 08:45-13:45, PM/Night 15:00-05:00+1
    Weekend rule: closes Sat 05:00, reopens Mon 08:45.
    The Sat 00:00-05:00 tail is Friday night.

    Delegates to ``session_for``. A weekday TAIFEX holiday on the
    session OPEN date is closed, including that night's tail.
    """
    return session_for(dt) is not None


def _next_session_open(now: datetime) -> datetime | None:
    """First later DAY 08:45 or NIGHT 15:00 that ``session_for`` calls open.

    ``now`` is Taipei time and the market is closed. Skipping a whole
    holiday (or a Monday holiday's night tail) lands on the next session
    that actually trades, not on the next clock boundary.
    """
    for ahead in range(16):
        day = (now + timedelta(days=ahead)).date()
        for hour, minute in (_AM_OPEN, _PM_OPEN):
            open_dt = datetime(
                day.year, day.month, day.day, hour, minute, tzinfo=_TZ_TAIPEI,
            )
            if open_dt <= now:
                continue
            if session_for(open_dt) is not None:
                return open_dt
    return None


def seconds_until_market_open(now: datetime | None = None) -> int:
    """Return seconds until the next market session opens, or 0 if already open.

    Sessions: AM 08:45-13:45, PM/Night 15:00-05:00+1.
    The target is the first later instant ``session_for`` reports open, so
    a 00:00-05:00 tail after a weekday holiday waits for that morning's
    08:45 when that day trades (issue #198). Reconnect should be scheduled
    ~2 min before open to allow login time.
    """
    now = _as_taipei(now)
    if session_for(now) is not None:
        return 0
    nxt = _next_session_open(now)
    if nxt is None:
        # No session inside the lookahead. Keep a finite delay so a caller
        # does not treat a closed market as already open.
        am_open = _AM_OPEN[0] * 60 + _AM_OPEN[1]
        t = now.hour * 60 + now.minute
        return (24 * 60 - t + am_open) * 60
    delta = (nxt - now).total_seconds()
    secs = int(delta)
    if now + timedelta(seconds=secs) < nxt:
        secs += 1
    return max(0, secs)


def _am_close_minutes(order_symbol: str | None = None,
                      now: datetime | None = None) -> int:
    """Return the AM-session close time as minutes-since-midnight.

    Normally 13:45 (= 825). On settlement day (3rd Wed) for the
    front-month contract, returns 13:30 (= 810) — TAIFEX force-settles
    the expiring near-month at that time.

    Back-month contracts and non-settlement days keep the standard 13:45.
    """
    if order_symbol:
        # Issue #58: if holidays lookup fails (e.g. mis-bundled frozen
        # EXE), degrade to normal close time rather than raising up the
        # stack into the tick watchdog and hanging the bot.
        try:
            from ..market_data.holidays import is_settlement_day, is_front_month_contract
            if now is None:
                now = _taipei_now()
            if is_settlement_day(now) and is_front_month_contract(order_symbol, now):
                return _AM_CLOSE_SETTLEMENT[0] * 60 + _AM_CLOSE_SETTLEMENT[1]
        except Exception:
            pass
    return _AM_CLOSE[0] * 60 + _AM_CLOSE[1]


def minutes_until_session_close(order_symbol: str | None = None) -> int | None:
    """Return minutes until the current session closes, or None if market is closed.

    Sessions: AM closes 13:45 (or 13:30 for front-month on settlement
    day), Night closes 05:00.  Pass ``order_symbol`` (e.g. "TXFD6") so
    the settlement-day adjustment can be applied for the front-month
    contract.

    Saturday night carryover closes at 05:00.
    """
    now = _taipei_now()
    if not is_market_open(now):
        return None

    h, m = now.hour, now.minute
    t = h * 60 + m

    am_close = _am_close_minutes(order_symbol, now)
    night_close = 5 * 60  # 300

    # AM session (08:45-13:45 or 13:30 on settlement day)
    if am_close > t >= _AM_OPEN[0] * 60 + _AM_OPEN[1]:
        return am_close - t

    # Night session (15:00-05:00+1)
    if t >= _PM_OPEN[0] * 60 + _PM_OPEN[1]:
        # After 15:00, close is at 05:00 next day = (24*60 - t) + 300
        return (24 * 60 - t) + night_close
    if t < night_close:
        # After midnight, before 05:00
        return night_close - t

    return None


def should_defer_session_end_report(
    exit_pending: bool,
    real_exit_recorded: bool,
    minutes_to_close: int,
    min_minutes_before_close: int,
) -> bool:
    """Whether to hold the session-end daily report for a pending real exit fill.

    Issue #92: the session-end force-close's REAL exit price arrives
    asynchronously (a ``SKReplyLib.OnNewData`` deal row) ~1-6s AFTER the sim
    position closes and the report is due. The report snapshots each trade's
    ``real_exit_price`` and its ``{date}_{session}`` debounce blocks any later
    correction, so generating it before the fill lands freezes
    ``real_exit_price=0`` into both the report JSON and ``session.json`` — the
    Trades tab then shows "--" on reload while Discord (a later fill-confirm
    timer) shows the right price.

    Defer while the fill is in flight (``exit_pending`` and not yet
    ``real_exit_recorded``), but only while a later 30s poll is still
    guaranteed before the session actually closes. Within
    ``min_minutes_before_close`` minutes of the close no further poll is
    assured, so generate anyway — a genuinely stuck fill then degrades to the
    simulated price, exactly as before this fix, rather than losing the report.
    """
    if not exit_pending:
        return False
    if real_exit_recorded:
        return False
    return minutes_to_close > min_minutes_before_close


def _tick_within_age(tick_dt: datetime | None, now: datetime | None,
                     max_tick_age_s: float) -> bool:
    """True if the live tick is fresh enough to trust as a market price.

    The guard is INACTIVE (always returns True) unless BOTH ``tick_dt`` and
    ``now`` are supplied — this preserves the 3-arg ``select_freshest_price``
    call form for callers that don't track a tick timestamp.

    A mixed naive/aware pair is normalized to naive before subtracting,
    mirroring how run_backtest's ``_on_com_tick`` computes ``tick_age`` (the
    tick dt is naive Taipei; ``_taipei_now()`` is aware Taipei). A tick dated
    in the future (negative age, e.g. minor clock skew) counts as fresh.
    """
    if tick_dt is None or now is None:
        return True
    now_naive = now.replace(tzinfo=None) if now.tzinfo else now
    tick_naive = tick_dt.replace(tzinfo=None) if tick_dt.tzinfo else tick_dt
    return (now_naive - tick_naive).total_seconds() <= max_tick_age_s


def select_freshest_price(tick_price: int, bars_1m, agg_bars, *,
                          tick_dt: datetime | None = None,
                          now: datetime | None = None,
                          max_tick_age_s: float = 120) -> tuple[int, str]:
    """Pick the freshest available market price and its source label.

    Freshness priority (strictly monotonic — newest first):
      1. live tick price (now)                  -> ``(tick_price, "即時 tick")``
      2. last CLOSED 1-min bar close (<=~1min old) -> ``(close, "1m bar")``
      3. last aggregated strategy-TF bar close (can be many minutes old)
                                                -> ``(close, "agg bar")``
      4. nothing available                      -> ``(0, "N/A")``

    ``bars_1m`` / ``agg_bars`` may be any sequence (``list`` or the
    ``deque`` that LiveRunner uses) — only truthiness and ``[-1].close``
    are touched, so both work.

    The agg-bar branch is the DOCUMENTED LAST RESORT for the startup edge
    (no live tick yet AND no closed 1-min bar). It is the stale value
    behind issue #61 — the session-end / stop force-close used to read it
    at an arbitrary wall-clock moment unrelated to any bar boundary, so it
    could be many minutes stale (incident: agg=45,879 vs true fill 45,778,
    ~101pt gap). Everything above it is fresher. A nonzero ``tick_price``
    always wins (truthiness check mirrors the original _get_latest_price);
    a tick that scaled to 0 is treated as "no tick".

    STALE-TICK GUARD (issue #61 follow-up): pass ``tick_dt`` (the tick's
    parsed datetime) and ``now`` (current Taipei time) to bound tick
    staleness. When the stored tick is older than ``max_tick_age_s`` (default
    120s, matching the live tick-watchdog), the tick rung is SKIPPED and the
    selection falls through to the fresher-by-construction 1-min bar close (a
    closed 1-min bar is at most ~1 min old). This catches a silent COM feed
    stall (disconnect / zombie subscription) where ``_live_last_tick_price``
    stays nonzero but is minutes stale. The guard is INACTIVE unless BOTH
    ``tick_dt`` and ``now`` are supplied, so the 3-arg call form is unchanged.
    """
    if tick_price and _tick_within_age(tick_dt, now, max_tick_age_s):
        return tick_price, "即時 tick"
    if bars_1m:
        return bars_1m[-1].close, "1m bar"
    if agg_bars:
        return agg_bars[-1].close, "agg bar"
    return 0, "N/A"


# Map (kline_type, kline_minute) to interval in seconds
_INTERVAL_SECONDS = {
    (0, 240): 14400,
    (0, 60): 3600,
    (0, 30): 1800,
    (0, 15): 900,
    (0, 5): 300,
    (0, 1): 60,
    (4, 1): 86400,
}


def load_1m_bars_from_csvs(bot_dir: str, symbol: str) -> list[Bar]:
    """Load ALL saved 1-min bars from a bot directory's daily CSVs.

    Unlike ``reload_1m_bars`` (which feeds the live in-memory caches and
    dedups against the session's seen-set), this is a pure reader used by
    the evolution pipeline to reconstruct the FULL session history — the
    in-memory deque only holds the last 5000 bars (~3.5 days), while the
    daily CSVs retain everything since the bot's first deploy.

    Returns bars sorted by dt; duplicate timestamps resolved by
    last-file-wins. Garbage rows and unreadable files are skipped.
    """
    import csv as csv_mod
    import glob as glob_mod

    out: dict[datetime, Bar] = {}
    for path in sorted(glob_mod.glob(os.path.join(bot_dir, "bars_1m_*.csv"))):
        try:
            with open(path, "r", encoding="utf-8") as f:
                reader = csv_mod.reader(f)
                next(reader, None)  # header
                for row in reader:
                    if len(row) < 6:
                        continue
                    try:
                        dt = datetime.strptime(row[0], "%Y/%m/%d %H:%M")
                        out[dt] = Bar(
                            symbol=symbol, dt=dt,
                            open=int(float(row[1])), high=int(float(row[2])),
                            low=int(float(row[3])), close=int(float(row[4])),
                            volume=int(float(row[5])), interval=60,
                        )
                    except (ValueError, IndexError):
                        continue
        except OSError:
            continue
    return [out[k] for k in sorted(out)]


# Modes a dropped mode_override.json may select on a headless bot.
# Fail closed: only the exact string ``paper`` is a downgrade (or a
# no-op). ``auto``, ``real``, ``semi_auto``, ``" paper "``, ``"PAPER"``,
# and any non-string JSON value are refused. There is no settings or
# flag bypass. Membership is tested only after ``isinstance(mode, str)``
# so a list or dict cannot raise TypeError into the bar path.
_HEADLESS_FILE_MODES = frozenset({"paper"})

# One warning per minute when a mode_override check raises. A refused
# file that cannot be renamed or removed is not on this clock: it is
# fingerprinted and ignored until that exact file changes.
_MODE_OVERRIDE_REMOVE_WARN_S = 60.0


def mode_override_fingerprint(path: str) -> tuple:
    """Identity of a mode_override.json we could not consume.

    ``("stat", mtime_ns, size, sha256)`` when the file can be stat'd.
    The hash is part of the identity so a same-size, same-mtime rewrite
    (FAT, some network shares) is a different file and is read again.
    ``("missing",)`` when the path is gone. ``("unreadable",)`` when
    stat fails. A stat that works but a read that fails uses an empty
    digest, so a later successful read does not match it.
    """
    if not os.path.exists(path):
        return ("missing",)
    try:
        st = os.stat(path)
    except OSError:
        return ("unreadable",)
    mtime_ns = getattr(st, "st_mtime_ns", int(st.st_mtime * 1_000_000_000))
    try:
        with open(path, "rb") as f:
            digest = hashlib.sha256(f.read()).hexdigest()
    except OSError:
        digest = ""
    return ("stat", int(mtime_ns), int(st.st_size), digest)


def arm_headless_file_guard(runner, *, app_headless: bool = True,
                            origin: str | None = None) -> None:
    """Arm mode_override.json live-mode refusal on an unattended deploy.

    ``arm_headless_file_guard(runner)`` always arms. Fail closed: the
    guard stays off only for an attended GUI deploy (``app_headless`` is
    false and ``origin`` is exactly ``"gui"``). A headless app, a CLI
    origin, or a missing origin arms it. This does not change
    ``trading_mode`` — ``deploy --mode auto`` is assigned by the caller
    and is not a file drop.

    ``setattr`` is guarded. A bare ``object()`` fake (and anything else
    that rejects new attributes) must not raise into deploy.
    """
    armed = bool(app_headless) or origin != "gui"
    try:
        setattr(runner, "_headless", armed)
    except (AttributeError, TypeError):
        logger.debug(
            "headless file guard not set on %s",
            type(runner).__name__, exc_info=True)


class LiveRunner:
    """Orchestrates live bar processing without touching COM.

    GUI feeds it KLine strings; it aggregates, runs strategy, logs decisions.
    """

    def __init__(
        self,
        strategy: BacktestStrategy,
        symbol: str,
        point_value: int = 200,
        log_dir: str | None = None,
        bot_name: str = "",
        strategy_display_name: str = "",
    ):
        self.strategy = strategy
        self.symbol = symbol
        self.point_value = point_value
        self.bot_name = bot_name
        self.strategy_display_name = strategy_display_name or strategy.name
        self.state = LiveState.IDLE

        # Determine target interval from strategy
        kt = strategy.kline_type
        km = strategy.kline_minute
        self.target_interval = _INTERVAL_SECONDS.get((kt, km), 14400)

        # Core components
        self.broker = SimulatedBroker(point_value=point_value)
        self.data_store = DataStore(max_bars=5000)
        self.aggregator = BarAggregator(symbol, self.target_interval)

        # MTF: opt-in higher-timeframe aggregators driven by completed
        # primary bars. Empty for single-TF strategies — zero-cost when
        # unused, no behaviour change for existing strategies.
        self._htf_intervals: list[int] = list(
            getattr(strategy, "htf_intervals", []) or []
        )
        self._htf_aggregators: dict[int, BarAggregator] = {}
        self._htf_required: dict[int, int] = {}
        if self._htf_intervals:
            from ..backtest.engine import validate_htf_intervals
            validate_htf_intervals(self.target_interval, self._htf_intervals)
            for iv in self._htf_intervals:
                self.data_store._register_htf(iv)
                self._htf_aggregators[iv] = BarAggregator(symbol, iv)
            self._htf_required = strategy.htf_required_bars() or {}

        # CSV logger — files go to data/live/{symbol}_{bot_name}/
        if log_dir is None:
            log_dir = os.path.join("data", "live")
        self.csv_logger = CsvLogger(log_dir, symbol, bot_name=bot_name)
        self.bot_dir = self.csv_logger._base_dir
        self._session_path = os.path.join(self.bot_dir, "session.json")
        self._started_at = datetime.now().isoformat(timespec="seconds")

        # Lock file for multi-instance conflict prevention
        self._lock_path = os.path.join(self.bot_dir, ".lock")

        # Freshest tick from the GUI feed (run_backtest._on_com_tick mirrors
        # every tick here BEFORE feeding BarBuilder). Used by
        # _entry_fill_price as the next-open fallback for 1-min strategies,
        # where no partial aggregated bar exists at signal time.
        self.latest_tick_price: int = 0
        self.latest_tick_dt: datetime | None = None
        # Source label of the last entry fill ("next-open"/"tick"/"bar close")
        # — surfaced in the ENTRY_FILL decision reason for auditability.
        self._entry_fill_src: str = "bar close"

        # Tracking
        self._bar_index = 0  # running bar index for broker
        # Issue #235: trades whose close was already logged. Keyed on a
        # stable trade identity so _check_for_trade_close cannot emit a
        # second TRADE_CLOSE for the same close (force-close, tick exit,
        # or a repeated call on the same bar).
        self._logged_trade_closes: set[tuple] = set()
        self._seen_1m_dts: set[datetime] = set()  # for dedup
        self._1m_bars: deque[Bar] = deque(maxlen=5000)  # raw 1-min bars
        self._aggregated_bars: list[Bar] = []  # all completed aggregated bars
        self._warmup_bar_count: int = 0  # count of warmup bars in _aggregated_bars
        self._callbacks: dict[str, list] = {}
        self.suppress_strategy: bool = False  # suppress strategy during history catchup
        # Issue #79: True from warmup start until history replay completes.
        # While set, _check_mode_override() is skipped so a stale
        # mode_override.json (or a race with the resume UI sync) can't flip
        # the trading mode mid-replay and blank the mode tag. Backed by the
        # _is_reloading property, which stamps _reload_started_at on each
        # False→True flip so a window that never closes can be auto-cleared.
        self._reloading_flag: bool = False
        self._reload_started_at: float | None = None
        self.trading_mode: str = "paper"  # "paper", "semi_auto", or "auto"
        self.broker.trade_source = _mode_to_source(self.trading_mode)
        self.broker.strategy_label = self.strategy_display_name
        from .trading_guard import DEFAULT_DAILY_LOSS_LIMIT_NTD
        self.daily_loss_limit: int = DEFAULT_DAILY_LOSS_LIMIT_NTD  # NTD, for session persistence

        # Issue #168: a resumed open position must keep a stop. The strategy
        # object is new, so levels it latched at entry are gone unless we
        # saved them. ``restored_without_stop`` blocks new entries until
        # that position is flat again.
        self.restored_without_stop: bool = False
        self._restored_open_position: bool = False
        self._protective_stop_only: bool = False
        self._saved_exit_levels: dict | None = None
        self._restore_alerted: bool = False
        self._awaiting_restore_tick: bool = False
        # Optional TradingGuard.to_dict. The guard stays on the app — the
        # fill poller holds that instance — so the runner only snapshots it.
        self._guard_state_provider: Callable[[], dict] | None = None

        # Hot-swap mode switching (Feature 2)
        self._allow_live_override: bool = False
        # Dashboard paper→auto. Off unless this bot's settings opt it in.
        # A per-bot loss ceiling may only lower the confirmed cap.
        self._dashboard_auto_opt_in: bool = False
        from .mode_request import MAX_MODE_SWITCH_LOSS_LIMIT_NTD
        self._mode_switch_loss_cap: int = MAX_MODE_SWITCH_LOSS_LIMIT_NTD
        # Set by arm_headless_file_guard on an unattended deploy. While
        # True, mode_override.json may only select paper — auto, real,
        # semi_auto, and any other value are refused. allow_live_override
        # and user_confirmed do not bypass it. Default False so the GUI
        # dropdown and GUI file hot-swap stay as they are. deploy --mode
        # auto assigns trading_mode directly and does not consult this.
        self._headless: bool = False
        # monotonic timestamps for rate-limited mode_override warnings.
        self._mode_override_remove_warn_at: float | None = None
        self._mode_override_error_warn_at: float | None = None
        # Fingerprint of a mode_override.json whose rename and remove
        # both failed. That exact file is ignored (still never applied
        # as a live mode). A different mtime, size, or content hash is
        # a new file and is evaluated again.
        self._ignored_mode_override: tuple | None = None
        self.on_mode_changed: Callable[[str, str], None] | None = None
        # Optional external veto: returns a reason string to block the
        # switch, or None to allow it. The GUI wires this to the
        # TradingGuard so a switch can't happen while a real order is
        # in flight (fill_pending) — LiveRunner itself only sees the
        # simulated position, which is already flat once an exit order
        # has been sent.
        self.mode_switch_veto: Callable[[], str | None] | None = None

        # Regime switching: when True, strategy.on_bar is skipped but
        # DataStore/HTF/bar_index/CSV logging all continue. Distinct
        # from suppress_strategy (cleared on every reconnect replay).
        self.regime_idle: bool = False

        # News circuit breaker: same "no trading, keep the data flowing"
        # semantics as regime_idle, but owned by src.news so a `clear`
        # signal or an event window ending cannot accidentally un-idle a
        # regime sit_out (and vice versa). Mirrored (leg-aware) from
        # BreakerState by RegimeSwitchingRunner._sync_news_idle, which
        # also fills news_idle_reason for the NEWS_SUPPRESSED audit rows.
        self.news_idle: bool = False
        self.news_idle_reason: str = ""

        # Branch 3 streaming push bus & plain-LiveRunner circuit breaker
        self._push_client = None
        self._stream_breaker_enabled: bool = False
        self._stream_signal_path: str = ""
        self._stream_events_path: str = ""
        self._stream_signal_ledger = None
        self._stream_calendar_min_severity: str = "high"
        self._stream_max_signal_age_sec: int = 900
        self._stream_suppress_scope: str = "both"
        self._stream_last_file_poll_mono: float = 0.0
        self._stream_manual_suppressed: bool = False
        self._stream_manual_reason: str = ""
        # One plain-runner suppression (stream risk_off or calendar):
        # reason + session key from the event's own time. Blank once it
        # expires. The regime breaker's file-based news_idle does not
        # use these. Empty direction flattens any open position.
        self._stream_news_idle_session: str = ""
        self._plain_suppress_direction: str = ""
        # A sit-out loaded from session.json blocks entries only. Resume
        # must not flatten: the saved file has no scope, and the dialog
        # otherwise widens a directional sit-out to "both".
        self._plain_suppress_from_resume: bool = False
        self.latest_microstructure_event = None

        # Daily-report dedupe key: "{date}_{session}" (e.g.
        # "2026-07-21_DAY") of the last emitted report. Persisted in
        # session.json so a restart can't re-send the same session's report.
        # Keyed by session so DAY+NIGHT bots fire separate reports.
        self._last_report_key: str | None = None

    # ── Lock file ──

    def acquire_lock(self) -> None:
        """Write PID to the lock file.

        Drop ``.exiting`` when it names this process. Another pid's
        marker stays for the watchdog.
        """
        try:
            from src.live.leftover_sweep import EXITING_FILENAME
            from src.utils.fileio import read_json
            path = os.path.join(self.bot_dir, EXITING_FILENAME)
            data = read_json(path)
            if isinstance(data, dict) and int(data.get("pid", 0)) == os.getpid():
                os.remove(path)
        except (OSError, TypeError, ValueError):
            pass
        with open(self._lock_path, "w") as f:
            f.write(str(os.getpid()))

    def release_lock(self) -> None:
        """Remove the lock file. Do not write or delete ``.exiting``.

        ``_shutdown_link`` writes the marker. The watchdog deletes it,
        and ``acquire_lock`` deletes it only for this process's own pid.
        """
        try:
            os.remove(self._lock_path)
        except OSError:
            pass

    @staticmethod
    def _pid_alive(pid: int) -> bool:
        """Return True if a process with this PID is currently running.

        os.kill(pid, 0) is NOT an existence check on Windows: signal 0 is
        CTRL_C_EVENT, which CPython routes to GenerateConsoleCtrlEvent().
        Its result tracks console process-group bookkeeping, not liveness —
        a dead PID that shared the caller's console keeps reporting success,
        and a live process outside it reports failure (the stale-lock
        false-conflict bug).
        """
        if pid <= 0:
            return False
        if os.name == "nt":
            import ctypes
            from ctypes import wintypes

            PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
            ERROR_ACCESS_DENIED = 5
            STILL_ACTIVE = 259

            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            handle = kernel32.OpenProcess(
                PROCESS_QUERY_LIMITED_INFORMATION, False, pid)
            if not handle:
                # Access denied means a process with this PID exists but
                # we cannot open it (other user / elevated) — treat as
                # alive so we never steal a lock we can't verify.
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = wintypes.DWORD()
                if not kernel32.GetExitCodeProcess(
                        handle, ctypes.byref(exit_code)):
                    return True  # can't tell — stay conservative
                # A terminated process whose handles are still held keeps
                # its PID reserved; the exit code distinguishes it.
                return exit_code.value == STILL_ACTIVE
            finally:
                kernel32.CloseHandle(handle)
        try:
            os.kill(pid, 0)
            return True
        except PermissionError:
            return True
        except OSError:
            return False

    @staticmethod
    def check_lock(bot_dir: str) -> tuple[bool, int]:
        """Check if a lock file exists and whether the owning process is alive.

        Returns (is_locked, pid).  ``is_locked`` is True only when the lock
        file exists AND the PID is still running.  A stale lock (owner dead,
        or unreadable content) is deleted so it cannot block later deploys
        that abort before reaching acquire_lock().
        """
        lock = os.path.join(bot_dir, ".lock")
        if not os.path.isfile(lock):
            return False, 0
        try:
            with open(lock) as f:
                pid = int(f.read().strip())
        except (ValueError, OSError):
            pid = 0
        if LiveRunner._pid_alive(pid):
            return True, pid
        try:
            os.remove(lock)
        except OSError:
            pass
        return False, pid

    @staticmethod
    def bot_dir_for(base_dir: str, symbol: str, bot_name: str) -> str:
        """Return the bot directory path without creating it."""
        return os.path.join(base_dir, f"{symbol}_{bot_name}")

    # ── Hot-swap mode switching ──

    # Safety cap on the reloading window (issue #79 review). If the
    # history→live transition never fires (e.g. the tick feed died), the
    # window would otherwise stay open forever and wedge hot-swap.
    RELOAD_TIMEOUT_SECONDS = 600  # 10 minutes

    @property
    def _is_reloading(self) -> bool:
        return self._reloading_flag

    @_is_reloading.setter
    def _is_reloading(self, value: bool) -> None:
        value = bool(value)
        if value and not self._reloading_flag:
            # False→True: stamp the start for the safety timeout.
            self._reload_started_at = time.monotonic()
        elif not value:
            self._reload_started_at = None
        self._reloading_flag = value

    def _warn_mode_override_rate_limited(self, attr: str, message: str) -> None:
        """Log ``message`` at warning, at most once per minute."""
        now = time.monotonic()
        last = getattr(self, attr, None)
        if last is not None and now - last < _MODE_OVERRIDE_REMOVE_WARN_S:
            return
        setattr(self, attr, now)
        logger.warning("%s", message)

    def _rotated_refused_path(self, archive: str) -> str:
        """A free ``mode_override.json.refused.N`` path. Never the live file."""
        n = 1
        while n < 10000:
            candidate = f"{archive}.{n}"
            if not os.path.exists(candidate):
                return candidate
            n += 1
        return f"{archive}.{time.time_ns()}"

    def _consume_refused_override(self, path: str, fingerprint: tuple) -> None:
        """Drop a refused mode_override.json so the next bar does not re-apply it.

        Rename to ``mode_override.json.refused`` first (an audit copy).
        An older ``.refused`` is moved to ``.refused.N`` first, so a newer
        refusal does not destroy the previous copy. If the rename fails,
        remove the file. If that also fails, remember ``fingerprint`` and
        warn once; later bars with that exact file return before this
        method. The mode is still left unchanged.
        """
        archive = path + ".refused"
        try:
            if os.path.exists(archive):
                os.replace(archive, self._rotated_refused_path(archive))
            os.replace(path, archive)
            self._ignored_mode_override = None
            return
        except OSError:
            logger.debug(
                "could not archive refused mode_override.json to %s",
                archive, exc_info=True)
        try:
            os.remove(path)
        except OSError as exc:
            self._ignored_mode_override = fingerprint
            logger.warning(
                "[MODE] could not remove refused mode_override.json "
                "(%s: %s); trading mode unchanged; ignoring this file "
                "until it changes",
                type(exc).__name__, exc,
            )
            return
        self._ignored_mode_override = None

    def _refuse_headless_file_mode(self, mode) -> bool:
        """Refuse a live/real or unusable mode_override.json on a headless bot.

        Returns True when the mode must not be applied. Only the exact
        string ``paper`` is accepted. ``None``, numbers, lists, dicts,
        and any other string are refusals. The caller consumes the file.
        The GUI path (``_headless`` false) is not this method's concern.
        """
        if not self._headless:
            return False
        if isinstance(mode, str) and mode in _HEADLESS_FILE_MODES:
            return False
        msg = (
            f"[MODE] headless refused mode_override.json trading_mode={mode!r} "
            f"— a file drop cannot switch a headless bot to a live or "
            f"real-money mode; staying on {self.trading_mode!r} (file consumed)"
        )
        logger.warning("%s", msg)
        self._emit("on_status", msg)
        return True

    def _reject_bad_override(self, path: str, shown, fingerprint: tuple) -> None:
        """Consume an override that must not be applied. Never raises."""
        try:
            if self._headless:
                self._refuse_headless_file_mode(shown)
                self._consume_refused_override(path, fingerprint)
                return
            try:
                os.remove(path)
            except OSError:
                self._ignored_mode_override = fingerprint
            else:
                self._ignored_mode_override = None
        except Exception:
            logger.debug("rejecting mode_override.json failed", exc_info=True)

    def _reject_invalid_json(self, path: str, fingerprint: tuple) -> None:
        """Log and consume a file that is not JSON. Never raises.

        Empty, truncated, and undecodable files used to stay in place and
        be re-read on every bar. A UTF-8 BOM in front of valid JSON is
        decoded by the caller and does not reach here.
        """
        try:
            if self._headless:
                msg = (
                    "[MODE] headless refused mode_override.json "
                    "(not valid JSON); staying on "
                    f"{self.trading_mode!r} (file consumed)"
                )
                logger.warning("%s", msg)
                self._emit("on_status", msg)
                self._consume_refused_override(path, fingerprint)
                return
            logger.warning(
                "[MODE] ignored mode_override.json (not valid JSON)")
            try:
                os.remove(path)
            except OSError:
                self._ignored_mode_override = fingerprint
            else:
                self._ignored_mode_override = None
        except Exception:
            logger.debug("rejecting invalid mode_override.json failed",
                         exc_info=True)

    def _check_mode_override(self) -> str | None:
        """Read and consume a mode_override.json file from the bot directory.

        Headless bots (``_headless``) accept only the exact string
        ``paper`` from this file. ``auto``, ``real``, any other string,
        and any non-string JSON value are refused, the file is consumed,
        and the current mode is left unchanged. ``allow_live_override``
        does not bypass that. Nothing here is allowed to raise into the
        bar path: a failure logs (rate-limited) and returns None.
        """
        try:
            return self._read_mode_override()
        except Exception as exc:
            try:
                self._warn_mode_override_rate_limited(
                    "_mode_override_error_warn_at",
                    "[MODE] mode_override.json check failed "
                    f"({type(exc).__name__}); trading mode unchanged",
                )
            except Exception:
                pass
            return None

    def _read_mode_override(self) -> str | None:
        """Body of ``_check_mode_override``. May raise; the wrapper catches."""
        # Issue #79: never consume/apply a mode override during warmup or
        # history replay. Applying one mid-replay races with the resume UI
        # sync and makes the mode tag disappear until the user manually
        # switches modes. Live hot-swaps resume once _is_reloading clears.
        if self._is_reloading:
            # Safety timeout (issue #79 review): auto-clear a reloading window
            # that has been open too long so hot-swap isn't wedged forever.
            if (self._reload_started_at is not None
                    and time.monotonic() - self._reload_started_at
                    > self.RELOAD_TIMEOUT_SECONDS):
                # Issue #105: this valve clears ONLY the reload window, never
                # suppress_strategy. With age-based transition in both
                # directions (see tick_classifier), reaching this timeout
                # means the feed is dead or every tick is stale — in which
                # case keeping the strategy suppressed is the correct
                # outcome, not a bug to paper over.
                self._emit(
                    "on_status",
                    "[RESUME] _is_reloading stuck > 10 min — auto-clearing "
                    "reload window (mode overrides re-enabled; strategy stays "
                    "SUPPRESSED until a fresh tick arrives — check the quote "
                    "feed)")
                self._is_reloading = False
                # fall through and process the override normally below
            else:
                # Delete (not just skip) any mode_override.json queued during
                # the reload window (issue #79 review). Leaving it in place lets
                # a stale override apply the instant the window clears — possibly
                # flipping the bot to auto with no human in the loop.
                override_path = os.path.join(self.bot_dir, "mode_override.json")
                try:
                    if os.path.exists(override_path):
                        os.remove(override_path)
                        self._emit(
                            "on_status",
                            "[RESUME] Deleted stale mode_override.json during reload")
                except OSError:
                    pass
                return None
        override_path = os.path.join(self.bot_dir, "mode_override.json")
        if not os.path.exists(override_path):
            return None
        # Same bytes we already refused or already applied, and could
        # not delete. Skip the warning and do not apply again.
        fingerprint = mode_override_fingerprint(override_path)
        # Default None: a runner built without __init__ (the dashboard
        # paper-switch contract) has not stored an ignored fingerprint.
        ignored = getattr(self, "_ignored_mode_override", None)
        if ignored is not None and fingerprint == ignored:
            return None
        try:
            # utf-8-sig: a BOM-prefixed object is valid JSON, not a
            # stuck malformed file.
            with open(override_path, "r", encoding="utf-8-sig") as f:
                data = json.load(f)
        except (json.JSONDecodeError, UnicodeDecodeError):
            self._reject_invalid_json(override_path, fingerprint)
            return None
        except OSError:
            return None
        # isinstance before any membership test: a list or dict is not
        # hashable, and data.get on a JSON array or string raises.
        # The GUI dropdown calls _apply_mode_switch directly and never
        # reaches this guard. deploy --mode auto assigns trading_mode
        # and does not read this file.
        if not isinstance(data, dict):
            self._reject_bad_override(override_path, data, fingerprint)
            return None
        mode = data.get("trading_mode")
        if not isinstance(mode, str):
            self._reject_bad_override(override_path, mode, fingerprint)
            return None
        # Default False matches LiveRunner.__init__. Missing means the
        # GUI path: exact paper still applies, and auto still depends on
        # allow_live_override. A headless deploy sets this True.
        if getattr(self, "_headless", False) and mode not in _HEADLESS_FILE_MODES:
            self._reject_bad_override(override_path, mode, fingerprint)
            return None
        try:
            os.remove(override_path)
        except OSError as exc:
            # Accepted mode (headless: exact paper). Apply it once, then
            # ignore this exact file. A changed file is read again.
            self._ignored_mode_override = fingerprint
            msg = (
                "[MODE] could not remove mode_override.json after reading "
                f"trading_mode={mode!r} ({type(exc).__name__}: {exc}); "
                "applied once and ignoring this file until it changes"
            )
            logger.warning("%s", msg)
            self._emit("on_status", msg)
            return mode
        self._ignored_mode_override = None
        return mode

    def _apply_mode_switch(self, new_mode: str, *, user_confirmed: bool = False) -> None:
        """Switch trading mode if safe to do so.

        ``user_confirmed=True`` means a human approved this switch via a
        GUI confirmation dialog — that bypasses the allow_live_override
        gate, which exists to stop UNATTENDED switches to auto (a dropped
        mode_override.json file has no human in the loop).

        A headless file drop never relies on this gate. ``_check_mode_override``
        refuses auto/real/any other non-paper mode before calling here, and
        ``user_confirmed`` cannot bypass that refusal.
        """
        if new_mode == self.trading_mode:
            return
        if new_mode not in ("paper", "semi_auto", "auto"):
            self._emit("on_status", f"[MODE] rejected invalid mode: {new_mode!r}")
            return
        if new_mode == "auto" and not self._allow_live_override and not user_confirmed:
            self._emit("on_status", "[MODE] rejected auto override — allow_live_override=false in settings")
            return
        if self.broker.has_open_position():
            self._emit("on_status",
                        f"[MODE] cannot switch {self.trading_mode}→{new_mode}: open position exists, close it first")
            return
        if self.mode_switch_veto is not None:
            reason = self.mode_switch_veto()
            if reason:
                self._emit("on_status",
                            f"[MODE] cannot switch {self.trading_mode}→{new_mode}: {reason}")
                return
        old = self.trading_mode
        self.trading_mode = new_mode
        self.broker.trade_source = _mode_to_source(new_mode)
        self._emit("on_status", f"[MODE] switched {old} → {new_mode}")
        if self.on_mode_changed:
            self.on_mode_changed(old, new_mode)
        self._auto_save_session()

    # ── Strategy swap (regime switching) ──

    def swap_strategy(
        self, new_strategy: BacktestStrategy, display_name: str
    ) -> tuple[bool, str]:
        """Replace the active strategy in-place. Returns (ok, reason).

        Refuses unless the broker is flat, no external veto, and not in
        replay. A leg on a DIFFERENT timeframe is supported: the primary
        aggregator + DataStore are rebuilt from accumulated 1-min history
        (see ``_rebuild_timeframe``) before the swap commits.
        """
        # Gate 1: flat
        if self.broker.has_open_position():
            return False, "open position exists"
        # Gate 2: external veto (fill_pending / poller active)
        if self.mode_switch_veto is not None:
            reason = self.mode_switch_veto()
            if reason:
                return False, reason
        # Gate 3: not in replay
        if self.suppress_strategy or self._is_reloading:
            return False, "in replay/reload window"
        # Gate 4: timeframe. Same TF proceeds directly. A different TF
        # triggers a swap-time aggregator rebuild from the accumulated
        # 1-min history; if there is not yet enough of it, refuse the swap
        # so the pending recommendation is retried on the next poll.
        new_kt = new_strategy.kline_type
        new_km = new_strategy.kline_minute
        new_interval = _INTERVAL_SECONDS.get((new_kt, new_km), 14400)
        if (new_kt, new_km) != (self.strategy.kline_type, self.strategy.kline_minute):
            if not self._rebuild_timeframe(new_interval, new_strategy):
                return False, (
                    f"insufficient 1-min history to rebuild "
                    f"({new_kt},{new_km}) timeframe")
        # Gate 5: enough bars (already guaranteed when a rebuild happened)
        if new_strategy.required_bars() > len(self.data_store):
            return False, f"insufficient bars: need {new_strategy.required_bars()}, have {len(self.data_store)}"

        # Atomic swap
        self.strategy = new_strategy
        self.strategy_display_name = display_name
        self.broker.strategy_label = display_name
        # Clear stale orders from the outgoing strategy
        self.broker._pending_entries.clear()
        self.broker._pending_exits.clear()
        self.broker._pending_market_closes.clear()
        # Ensure HTF intervals are registered
        new_htf = list(getattr(new_strategy, "htf_intervals", []) or [])
        for iv in new_htf:
            if iv not in self._htf_aggregators:
                self.data_store._register_htf(iv)
                agg = BarAggregator(self.symbol, iv)
                self._htf_aggregators[iv] = agg
                for b in self._aggregated_bars:
                    completed = agg.on_bar(b)
                    if completed is not None:
                        self.data_store._add_htf_bar(iv, completed)
        self._htf_intervals = new_htf
        self._htf_required = new_strategy.htf_required_bars() or {}

        self._auto_save_session()
        self._emit("on_status", f"[SWAP] strategy → {display_name}")
        return True, ""

    def _rebuild_timeframe(
        self, new_interval: int, new_strategy: BacktestStrategy
    ) -> bool:
        """Rebuild the primary aggregator + DataStore for a new target interval.

        Called by ``swap_strategy`` when the incoming leg runs on a
        different timeframe than the current one. Re-aggregates the FULL
        1-min history — persisted ``bars_1m_*.csv`` (via
        ``load_1m_bars_from_csvs``) merged with the in-memory ``_1m_bars``
        deque, deduped and sorted — to ``new_interval``.

        The trailing partial bar is deliberately kept INSIDE the fresh
        aggregator as the in-progress bar (NOT flushed into the store), so
        the next live 1-min bar continues it instead of double-counting.

        Sufficiency is checked BEFORE any state is mutated: if the rebuilt
        bar count is below the new strategy's ``required_bars()`` the method
        logs a warning and returns ``False`` without touching the runner —
        the caller aborts the swap and the pending recommendation is
        retried later, once more 1-min history has accumulated.

        On success the new aggregator, ``target_interval``, ``data_store``,
        ``_aggregated_bars``, ``_warmup_bar_count`` and HTF aggregators are
        committed atomically and ``True`` is returned. ``_bar_index`` is
        left untouched so existing broker trade indices stay valid.
        """
        # 1. Gather full 1-min history: persisted CSVs + in-memory deque,
        #    deduped by timestamp (in-memory wins) and sorted ascending.
        bars_1m_map: dict[datetime, Bar] = {}
        for b in load_1m_bars_from_csvs(self.bot_dir, self.symbol):
            bars_1m_map[b.dt] = b
        for b in self._1m_bars:
            bars_1m_map[b.dt] = b
        bars_1m = [bars_1m_map[k] for k in sorted(bars_1m_map)]

        # 2. Re-aggregate to the new interval. Feed each 1-min bar through a
        #    fresh aggregator: completed bars are collected, the trailing
        #    partial stays inside `new_agg` (for interval==60 every bar is a
        #    pass-through and there is no partial).
        new_agg = BarAggregator(self.symbol, new_interval)
        completed: list[Bar] = []
        for b in bars_1m:
            done = new_agg.on_bar(b)
            if done is not None:
                completed.append(done)

        # 3. Sufficiency check BEFORE committing anything.
        required = new_strategy.required_bars()
        if len(completed) < required:
            self._emit(
                "on_status",
                f"[SWAP] rebuild to {new_interval}s refused: "
                f"{len(completed)} bars < required {required} — "
                f"need more accumulated 1-min history")
            return False

        # 4. Validate the new strategy's HTF intervals against the new
        #    primary interval before mutating anything.
        new_htf = list(getattr(new_strategy, "htf_intervals", []) or [])
        if new_htf:
            from ..backtest.engine import validate_htf_intervals
            validate_htf_intervals(new_interval, new_htf)

        # 5. Build the replacement DataStore + HTF aggregators off the
        #    completed bars (HTF aggregators keep their own trailing partial).
        maxlen = self.data_store._bars.maxlen or 5000
        new_store = DataStore(max_bars=maxlen)
        new_htf_aggs: dict[int, BarAggregator] = {}
        for iv in new_htf:
            new_store._register_htf(iv)
            new_htf_aggs[iv] = BarAggregator(self.symbol, iv)
        for b in completed:
            new_store.add_bar(b)
            for iv, agg in new_htf_aggs.items():
                hb = agg.on_bar(b)
                if hb is not None:
                    new_store._add_htf_bar(iv, hb)

        # 6. Atomic commit. `_bar_index` is intentionally NOT reset.
        self.aggregator = new_agg
        self.target_interval = new_interval
        self.data_store = new_store
        self._aggregated_bars = list(completed)
        self._warmup_bar_count = len(completed)
        self._htf_intervals = new_htf
        self._htf_aggregators = new_htf_aggs
        self._htf_required = new_strategy.htf_required_bars() or {}

        self._emit(
            "on_status",
            f"[SWAP] rebuilt timeframe → {new_interval}s: "
            f"{len(completed)} bars from {len(bars_1m)} 1-min bars")
        return True

    # ── Callback system ──

    def on(self, event: str, handler) -> None:
        """Register a callback: 'on_bar', 'on_decision', 'on_status'."""
        self._callbacks.setdefault(event, []).append(handler)

    def _emit(self, event: str, *args) -> None:
        for handler in self._callbacks.get(event, []):
            try:
                handler(*args)
            except Exception:
                logger.exception(
                    "Callback error for event %r (handler=%s)",
                    event, getattr(handler, "__name__", repr(handler)),
                )

    def reset_bar_monotonicity(self, bar_was_truncated: bool = False) -> None:
        """Reset the out-of-order bar guards on all aggregators (issue #78).

        Called by the GUI when a reconnect re-enters the tick-history replay
        window, so the first bar after the gap is always accepted without
        discarding any in-progress aggregation.

        Args:
            bar_was_truncated: True when the BarBuilder held a partial bar
                that was force-finalized into a truncated bar by this
                resubscribe.  Only then should the dedup set be cleared
                (issue #98).
        """
        self.aggregator.reset_stale_tracking()
        for agg in self._htf_aggregators.values():
            agg.reset_stale_tracking()
        # Issue #78 (review): the first replayed tick force-finalizes the
        # in-progress 1-min bar into a TRUNCATED bar, which lands in the dedup
        # set. Drop that last entry so the correct, full replayed bar can be
        # re-accepted instead of being silently dedup-dropped.
        #
        # Issue #98: only pop when a truncated bar was actually produced.
        # Across session gaps (or double-resubscribe) the last entry is a
        # GOOD completed bar — popping it causes duplicate CSV rows when the
        # replay re-delivers that bar.
        if bar_was_truncated:
            self.clear_last_bar_dedup()

    def clear_last_bar_dedup(self) -> None:
        """Remove only the most-recent 1-min bar from the dedup set (issue #78).

        On a COM reconnect the BarBuilder force-finalizes whatever in-progress
        1-min bar it held into a TRUNCATED bar (missing the ticks that arrived
        after the drop). Its timestamp is recorded in ``_seen_1m_dts``. When the
        replay then delivers the CORRECT full bar for that same minute,
        ``_ingest_1m_bar`` would dedup-drop it, leaving the truncated bar in
        place forever.

        Removing ONLY the last (newest) entry lets the full replayed bar be
        re-accepted while older bars stay deduped — we must not re-process
        those or they would double-count trades/volume.
        """
        if self._seen_1m_dts:
            self._seen_1m_dts.discard(max(self._seen_1m_dts))

    # ── Warmup ──

    def get_warmup_params(self) -> dict:
        """Return parameters the GUI needs to fetch warmup data.

        Returns dict with kline_type, kline_minute, days_back.
        """
        kt = self.strategy.kline_type
        km = self.strategy.kline_minute
        required = self.strategy.required_bars()

        # Estimate days needed for required bars
        if kt == 4:  # daily
            days = required * 2
        elif km >= 240:  # H4
            days = required * 2
        elif km >= 60:  # 1H
            days = max(required // 10, 30)
        else:
            days = max(required // 30, 14)

        return {
            "kline_type": kt,
            "kline_minute": km,
            "days_back": days,
            "interval": self.target_interval,
        }

    def feed_warmup_bars(self, kline_strings: list[str]) -> int:
        """Parse historical bars and seed DataStore. Returns bar count loaded."""
        self.state = LiveState.WARMING_UP
        # Issue #79: warmup + the tick-history replay that follows are the
        # "reloading" window. Mark it so mode overrides are ignored until
        # the GUI clears the flag when live ticks begin.
        self._is_reloading = True

        bars = parse_kline_strings(
            kline_strings, symbol=self.symbol, interval=self.target_interval,
        )

        # No filtering needed — warmup data from COM KLine API is clean.
        # BB distortion at session gaps is handled in chart.py via gap detection.

        for bar in bars:
            self.data_store.add_bar(bar)
            self._feed_htf(bar)
            self._bar_index += 1

        self._aggregated_bars.extend(bars)
        self._warmup_bar_count = len(self._aggregated_bars)

        # For 1-min strategies, warmup bars are also 1-min. Store them
        # in _1m_bars for multi-TF charting AND track their dts in
        # _seen_1m_dts so a subsequent reload_1m_bars / tick-history
        # replay dedupes against them instead of adding duplicates
        # (issue #45).
        if self.target_interval == 60:
            for bar in bars:
                self._1m_bars.append(bar)
                self._seen_1m_dts.add(bar.dt)

        self.state = LiveState.RUNNING
        # Issue #168: warmup does not run the strategy, so a restored
        # position still has no strategy-held stop. Arm saved exits (or
        # the paper loss-limit stop) before the first live tick, and
        # alert once callbacks are registered — deploy wires them before
        # warmup.
        self._reconcile_restored_exits(alert=True)
        self._auto_save_session()  # persist immediately on start
        self._emit("on_status", f"Warmup complete: {len(bars)} bars loaded")
        return len(bars)

    # ── Live bar processing ──

    def feed_1m_bars(self, kline_strings: list[str]) -> list[Bar]:
        """Process polled 1-min bars: dedup → log CSV → aggregate → run strategy.

        Returns list of completed aggregated bars (may be empty).
        """
        if self.state != LiveState.RUNNING:
            return []

        # Parse 1-min bars
        bars_1m = parse_kline_strings(
            kline_strings, symbol=self.symbol, interval=60,
        )

        completed_agg: list[Bar] = []
        for bar in bars_1m:
            agg = self._ingest_1m_bar(bar)
            if agg is not None:
                completed_agg.append(agg)
        return completed_agg

    def check_tick_exit(self, price: int, tick_dt: str = "") -> dict | None:
        """Check if a tick price triggers a pending TP/SL exit.

        Called on every tick during RUNNING state for real-time exit
        detection.  This allows exits to fill at the exact tick price
        instead of waiting for the aggregated bar to complete.

        Returns a dict with trade info if an exit triggered, None otherwise.
        """
        if self.state != LiveState.RUNNING:
            return None
        # Issue #168: the first tick after a restore evaluates exits now.
        # A stop the market has already gapped through fills at this tick
        # (market), the same rule as backtest ``_resolve_exit`` (a gap
        # fills at the open, not at the stop). Falling through is the
        # guard — returning here would leave the position unprotected
        # until the next aggregated bar.
        if self._awaiting_restore_tick:
            self._awaiting_restore_tick = False
        if self.broker.position_size == 0 or not self.broker._pending_exits:
            return None

        from ..backtest.broker import OrderSide
        side = self.broker.position_side

        for order in list(self.broker._pending_exits):
            limit = order.limit
            stop = order.stop
            fill_price = None

            is_limit_tp = False
            if side == OrderSide.LONG:
                if limit is not None and price >= limit:
                    fill_price = limit  # TP: fill at intended limit price
                    is_limit_tp = True
                elif stop is not None and price <= stop:
                    fill_price = price  # SL: fill at actual tick (market price)
            elif side == OrderSide.SHORT:
                if limit is not None and price <= limit:
                    fill_price = limit  # TP: fill at intended limit price
                    is_limit_tp = True
                elif stop is not None and price >= stop:
                    fill_price = price  # SL: fill at actual tick (market price)

            if fill_price is not None:
                self.broker._current_bar_dt = tick_dt
                # Use _bar_index - 1 (last processed bar's idx).
                # _bar_index was already incremented past current bar;
                # using it directly causes _check_for_trade_close to
                # match the NEXT bar and fire a duplicate TRADE_CLOSE.
                self.broker._close_position(
                    order.tag, fill_price, self._bar_index - 1)
                # Log and save. Claim the trade first so a later bar's
                # _check_for_trade_close cannot log this close again.
                last_trade = self.broker.trades[-1]
                self._claim_trade_close_log(last_trade)
                # Create a minimal bar for logging (use TWT time)
                log_bar = Bar(symbol=self.symbol,
                              dt=datetime.now(_TZ_TAIPEI).replace(tzinfo=None),
                              open=price, high=price, low=price, close=price,
                              volume=0, interval=0)
                self._log_decision(
                    log_bar, "TRADE_CLOSE", last_trade.side.value,
                    last_trade.exit_tag, fill_price,
                    f"tick exit PnL={last_trade.pnl:+}",
                    exit_type="limit" if is_limit_tp else "stop",
                    exit_limit=limit if is_limit_tp else None,
                )
                self._auto_save_session()
                self._emit("on_tick_exit", last_trade)
                return {
                    "tag": order.tag,
                    "price": fill_price,
                    "pnl": last_trade.pnl,
                    "dt": tick_dt,
                }

        return None

    def feed_1m_bar(self, bar: Bar) -> Bar | None:
        """Process a single 1-min Bar object: dedup → log → aggregate → strategy.

        Used by tick-based live feed (BarBuilder produces Bar objects directly).
        Returns a completed aggregated bar if a timeframe boundary was crossed.
        """
        if self.state != LiveState.RUNNING:
            return None
        return self._ingest_1m_bar(bar)

    def _ingest_1m_bar(self, bar: Bar) -> Bar | None:
        """Internal: dedup → log CSV → aggregate → run strategy on one 1-min bar.

        Returns aggregated bar if boundary crossed, else None.
        """
        # Dedup: skip bars already seen
        if bar.dt in self._seen_1m_dts:
            return None
        self._seen_1m_dts.add(bar.dt)
        self._1m_bars.append(bar)

        # Log raw 1-min bar
        self.csv_logger.log_bar(bar)
        self._emit("on_1m_bar", bar)

        # Aggregate to target timeframe
        agg_bar = self.aggregator.on_bar(bar)
        if agg_bar is not None:
            self._process_aggregated_bar(agg_bar)
            return agg_bar
        return None

    def _feed_htf(self, primary_bar: Bar) -> None:
        """Feed a completed primary bar through HTF aggregators."""
        if not self._htf_aggregators:
            return
        for iv, agg in self._htf_aggregators.items():
            completed = agg.on_bar(primary_bar)
            if completed is not None:
                self.data_store._add_htf_bar(iv, completed)

    def _htf_warmup_satisfied(self) -> bool:
        if not self._htf_required:
            return True
        for iv, n in self._htf_required.items():
            if self.data_store._htf_len(iv) < n:
                return False
        return True

    def _process_aggregated_bar(self, bar: Bar) -> None:
        """Process a completed aggregated bar through the strategy pipeline.

        Same sequence as BacktestEngine.run() (engine.py:53-65).
        When suppress_strategy is True, only updates DataStore (no trading).
        """
        # Monotonic guard (issue #97). A session's final 1-min bar can sit
        # unfinalized in the BarBuilder until the next morning's resubscribe
        # flushes it; reset_stale_tracking() has disarmed the aggregator's
        # out-of-order guard by then, so the aggregator re-opens an already
        # emitted window and finalizes a stub duplicate. That stub is junk
        # built from 1-2 stale 1-min bars — it must not reach the DataStore,
        # the strategy or _aggregated_bars (a non-ascending series silently
        # blanks the lightweight-charts pane).
        if self._aggregated_bars and bar.dt <= self._aggregated_bars[-1].dt:
            logger.warning(
                "[LIVE] Dropped out-of-order aggregated bar: %s <= last %s",
                bar.dt, self._aggregated_bars[-1].dt,
            )
            return

        new_mode = self._check_mode_override()
        if new_mode:
            self._apply_mode_switch(new_mode)

        self.data_store.add_bar(bar)
        self._feed_htf(bar)
        self._aggregated_bars.append(bar)
        idx = self._bar_index
        self._bar_index += 1

        # History replay and regime sit-out build bars only. File-based
        # news_idle (the regime breaker) still returns here. A plain-runner
        # stream or calendar suppression sets _stream_manual_suppressed:
        # exits keep running and only new entries are blocked below.
        stream_blocks_entries = self._stream_manual_suppressed
        if self.suppress_strategy or self.regime_idle or (
                self.news_idle and not stream_blocks_entries):
            # Audit trail for suppressed windows: one row per bar the
            # news gate (and nothing else) swallowed, so a post-hoc
            # replay (scripts/replay_bars.py) can show what the strategy
            # would have done — the breaker keeps its own track record
            # instead of silently filtering live away from the backtest.
            # Only when news_idle is the BINDING block: replay catchup
            # bars and regime sit-outs are not missed trading.
            if self.news_idle and not self.suppress_strategy \
                    and not self.regime_idle:
                self._log_decision(
                    bar, "NEWS_SUPPRESSED", "", "", bar.close,
                    self.news_idle_reason or "news circuit breaker")
            return

        ctx = self.broker.context
        # Two timestamps:
        #   bar_close_dt  — synthetic bar END time (bar.dt + interval) at
        #                   second precision, used for bar-level exit
        #                   resolution where the actual fill moment within
        #                   the bar is unknown.
        #   fill_dt       — actual wall-clock TPE moment we're processing
        #                   the just-completed bar. This is the moment COM
        #                   delivered the next-minute tick that triggered
        #                   bar completion, i.e. the real entry/exit fill
        #                   time in live mode. For 30-min bars opening
        #                   10:45–11:15, fill_dt is when the 11:15 tick
        #                   actually arrived (e.g. 11:15:01.234), not
        #                   "11:15:00".
        bar_close_dt = ""
        if bar.dt:
            bar_close_dt = (bar.dt + timedelta(seconds=bar.interval)
                           ).strftime("%Y-%m-%d %H:%M:%S")
        fill_dt = datetime.now(_TZ_TAIPEI).replace(tzinfo=None
                  ).strftime("%Y-%m-%d %H:%M:%S")

        # Captured before check_exits: a restored protective stop may close
        # the position on this bar, and the strategy would otherwise re-enter
        # in the same call. The block stays in force for that bar even if
        # reconcile clears the flag after the close. Stream suppression is
        # separate and must not reuse the restored-stop audit reason.
        block_new_entries = self.restored_without_stop or stream_blocks_entries
        restored_blocks_entries = self.restored_without_stop

        # Check exit orders against this bar
        if idx > 0:
            self.broker.check_exits(idx, bar.open, bar.high, bar.low, bar.close, bar_close_dt)
            self._check_for_trade_close(bar, idx)

        # Run strategy if enough bars (primary AND HTF warmup satisfied)
        if (len(self.data_store) >= self.strategy.required_bars()
                and self._htf_warmup_satisfied()):
            old_entries = len(self.broker._pending_entries)
            old_exits = len(self.broker._pending_exits)
            old_closes = len(self.broker._pending_market_closes)

            self.strategy.on_bar(bar, self.data_store, ctx)
            # Issue #168: a fresh strategy calls exit(stop=None) and would
            # erase the restored stop. Put it back before the catch-up
            # check so this bar can still close.
            self._reconcile_restored_exits(alert=False)
            if self.restored_without_stop:
                block_new_entries = True
                restored_blocks_entries = True

            # Detect new entry/exit decisions
            if len(self.broker._pending_entries) > old_entries:
                for order in self.broker._pending_entries[old_entries:]:
                    self._log_decision(bar, "ENTRY", order.side.value, order.tag,
                                       bar.close, "strategy signal")
            if len(self.broker._pending_exits) > old_exits:
                for order in self.broker._pending_exits[old_exits:]:
                    price = order.limit or order.stop or bar.close
                    self._log_decision(bar, "EXIT_ORDER", order.side.value, order.tag,
                                       price, f"limit={order.limit} stop={order.stop}")
            if len(self.broker._pending_market_closes) > old_closes:
                for tag, from_entry in self.broker._pending_market_closes[old_closes:]:
                    self._log_decision(bar, "CLOSE", "", tag, bar.close, f"from={from_entry}")

            # Catch-up exit check: if strategy just queued new exits while a
            # position is open, check them immediately against this bar's OHLC.
            # Without this, strategies that set TP/SL one bar late (only when
            # position_size > 0) miss an entire bar of exit resolution — both
            # bar-level check_exits AND tick-level check_tick_exit are blind
            # because _pending_exits was empty until now.
            if (len(self.broker._pending_exits) > old_exits
                    and self.broker.position_size > 0):
                # Catch-up exit fired same bar as the strategy queued it —
                # use wall-clock fill_dt to record the actual moment.
                self.broker.check_exits(
                    idx, bar.open, bar.high, bar.low, bar.close, fill_dt)
                self._check_for_trade_close(bar, idx)

        # Fill entry orders and market closes.
        # Use wall-clock fill_dt (not synthetic bar boundary) so trade
        # entry_dt/exit_dt reflect when COM actually delivered the bar.
        #
        # Entries fill at the NEXT bar's open (entry_fill_price), matching
        # backtest fill_mode="next_open" — NOT at bar.close, which at a
        # session boundary is the previous session's close and can be 75+
        # minutes stale (incident: sim 44,930 = day close vs real IOC fill
        # 44,774 = night open). Market closes still fill at bar.close,
        # identical to backtest close-fill semantics.
        if block_new_entries and self.broker._pending_entries:
            if restored_blocks_entries:
                self._drop_entries_without_stop(bar)
            else:
                self.broker._pending_entries.clear()

        trades_before = len(self.broker.trades)
        entry_fill, self._entry_fill_src = self._entry_fill_price(bar)
        self.broker.on_bar_close(idx, bar.close, fill_dt,
                                 entry_fill_price=entry_fill)
        # Check for market close trades (broker.close() processed inside on_bar_close)
        if len(self.broker.trades) > trades_before:
            self._check_for_trade_close(bar, idx)
        self._check_for_entry_fill(bar, idx)

        self._emit("on_bar", bar)

    def _trade_close_identity(self, trade: Trade) -> tuple:
        """Stable identity of one closed trade (not object id).

        Two logs of the same close — a force-close plus the next bar, a
        tick exit plus ``_check_for_trade_close``, or a repeated call —
        share this key (issue #235).
        """
        side = trade.side.value if trade.side is not None else ""
        return (
            trade.entry_bar_index,
            trade.exit_bar_index,
            trade.entry_dt,
            trade.exit_dt,
            side,
            trade.entry_price,
            trade.exit_price,
            trade.qty,
            trade.tag,
        )

    def _claim_trade_close_log(self, trade: Trade) -> bool:
        """Return True the first time this trade's close is logged.

        A later claim for the same identity returns False. Callers that
        already emitted the close (FORCE_CLOSE, tick TRADE_CLOSE) claim
        so ``_check_for_trade_close`` will not emit another row.
        """
        key = self._trade_close_identity(trade)
        if key in self._logged_trade_closes:
            return False
        self._logged_trade_closes.add(key)
        return True

    def _check_for_trade_close(self, bar: Bar, idx: int) -> None:
        """Check if a trade was just closed by check_exits.

        Idempotent per trade identity: the same close is logged once
        (issue #235). A force-close or tick exit that already claimed
        the trade, or a second call on the same bar, does not emit
        another TRADE_CLOSE.
        """
        if not self.broker.trades or self.broker.trades[-1].exit_bar_index != idx:
            return
        trade = self.broker.trades[-1]
        if not self._claim_trade_close_log(trade):
            return
        exit_type = self.broker.last_exit_type or "close"
        exit_limit = self.broker.last_exit_limit
        self._log_decision(
            bar, "TRADE_CLOSE", trade.side.value, trade.exit_tag,
            trade.exit_price, f"PnL={trade.pnl:+}",
            exit_type=exit_type, exit_limit=exit_limit,
        )
        self._auto_save_session()

    def _entry_fill_price(self, bar: Bar) -> tuple[int, str]:
        """Next-open entry fill price + source label, matching backtest.

        Backtest runs fill_mode="next_open": a signal on bar N fills at
        bar N+1's open. In live mode bar N+1's open is ALREADY KNOWN at
        signal time — the aggregator can only finalize bar N when the
        first 1-min bar of the next window arrives, so get_partial_bar()
        holds that window and its open IS the next-open fill price.

        Fallback chain (never fills at 0):
          1. partial aggregated bar's open  — multi-minute strategies
          2. freshest tick (<=120s old)     — 1-min pass-through, where no
             partial exists; the tick that completed the bar is the next
             bar's first trade for practical purposes
          3. bar.close                      — stop()-flush edge / no tick
        """
        partial = self.aggregator.get_partial_bar()
        if partial is not None and partial.open > 0:
            return partial.open, "next-open"
        now = datetime.now(_TZ_TAIPEI).replace(tzinfo=None)
        if (self.latest_tick_price > 0
                and _tick_within_age(self.latest_tick_dt, now, 120)):
            return self.latest_tick_price, "tick"
        return bar.close, "bar close"

    def _check_for_entry_fill(self, bar: Bar, idx: int) -> None:
        """Check if an entry was just filled."""
        if self.broker.position_size > 0 and self.broker.entry_bar_index == idx:
            self._log_decision(
                bar, "ENTRY_FILL", self.broker.position_side.value,
                self.broker.entry_tag, self.broker.entry_price,
                f"filled at {self._entry_fill_src}",
            )
            self._auto_save_session()

    def _log_decision(self, bar: Bar, action: str, side: str, tag: str,
                      price: int, reason: str, *,
                      exit_type: str = "", exit_limit: int | None = None) -> None:
        now = datetime.now()
        self.csv_logger.log_decision(
            dt=now, bar_dt=bar.dt, strategy=self.strategy.name,
            action=action, side=side, tag=tag, price=price, reason=reason,
        )
        decision = {
            "dt": now, "bar_dt": bar.dt, "strategy": self.strategy.name,
            "action": action, "side": side, "tag": tag,
            "price": price, "reason": reason,
        }
        if exit_type:
            decision["exit_type"] = exit_type
        if exit_limit is not None:
            decision["exit_limit"] = exit_limit
        self._emit("on_decision", decision)

    def log_blocked_signal(self, action: str, side: str, price: int,
                           reason_code: str, detail: str = "") -> None:
        """Record a strategy signal the risk gate/TradingGuard rejected (issue #62).

        When an entry or exit signal is blocked before a real order is sent
        — daily-loss limit reached, waiting on a prior fill, system halted,
        no confirmed real position, settlement-day no-entry window, etc. —
        the block used to be invisible in ``decisions.csv`` and the UI event
        log. The user could only discover it by digging through raw logs.

        This surfaces the block as a ``SIGNAL_BLOCKED`` decision tied to the
        most recent bar, using the same emit path as ``_log_decision`` so it
        renders in the UI event log table and is appended to ``decisions.csv``.

        Args:
            action: the original signal action ("ENTRY_FILL", "TRADE_CLOSE", ...)
            side: signal direction ("LONG", "SHORT", or "")
            price: signal price (int; TAIFEX prices are integers)
            reason_code: short machine-readable block code, stored in the
                ``tag`` column (e.g. "DAILY_LOSS_LIMIT", "FILL_PENDING")
            detail: human-readable explanation, stored in the ``reason`` column
        """
        bar_dt = (self._aggregated_bars[-1].dt if self._aggregated_bars
                  else datetime.now(_TZ_TAIPEI).replace(tzinfo=None))
        now = datetime.now()
        reason = f"{action}: {detail}" if detail else action
        price = int(price)
        self.csv_logger.log_decision(
            dt=now, bar_dt=bar_dt, strategy=self.strategy.name,
            action="SIGNAL_BLOCKED", side=side, tag=reason_code,
            price=price, reason=reason,
        )
        self._emit("on_decision", {
            "dt": now, "bar_dt": bar_dt, "strategy": self.strategy.name,
            "action": "SIGNAL_BLOCKED", "side": side, "tag": reason_code,
            "price": price, "reason": reason,
        })

    # ── Status & results ──

    def get_status(self) -> dict:
        """Return current status for GUI display."""
        pos = "Flat"
        if self.broker.position_size > 0:
            pos = f"{self.broker.position_side.value} @ {self.broker.entry_price:,}"

        return {
            "state": self.state.value,
            "position": pos,
            "trades": len(self.broker.trades),
            "pnl": sum(t.pnl for t in self.broker.trades),
            "bars_1m": len(self._seen_1m_dts),
            "bars_agg": len(self._aggregated_bars),
            "market_open": is_market_open(),
        }

    def get_exit_info(self) -> dict | None:
        """Return current exit target info for 1-min bar logging.

        Works for ALL strategy timeframes (1m, 15m, 60m, H4 etc.) —
        the caller fires this on every 1-min bar regardless of the
        strategy's native timeframe.

        Two sources merged (broker-level takes priority):

        1. ``broker._pending_exits`` — for strategies using
           ``broker.exit(limit=, stop=)``.  Persists between strategy
           runs so values remain valid across 1-min bars even when the
           strategy only runs every 15/60 minutes.

        2. ``strategy.exit_levels()`` — optional opt-in for strategies
           that manage exits internally via ``broker.close()`` (e.g.
           trailing stops held in ``self.trailing_stop_price``).  Called
           via ``getattr`` so strategies without this method are safely
           ignored.

        Returns None when flat.
        """
        if self.broker.position_size == 0:
            return None
        info: dict = {
            "side": self.broker.position_side.value,
            "entry_price": self.broker.entry_price,
            "limit": None,
            "stop": None,
        }
        # Source 1: broker pending exit orders
        if self.broker._pending_exits:
            order = self.broker._pending_exits[0]
            if order.limit is not None:
                info["limit"] = int(order.limit)
            if order.stop is not None:
                info["stop"] = int(order.stop)
        # Source 2: strategy-reported levels (optional, via duck typing)
        exit_levels_fn = getattr(self.strategy, "exit_levels", None)
        if callable(exit_levels_fn):
            try:
                levels = exit_levels_fn() or {}
                if info["limit"] is None and levels.get("limit") is not None:
                    info["limit"] = int(levels["limit"])
                if info["stop"] is None and levels.get("stop") is not None:
                    info["stop"] = int(levels["stop"])
            except Exception:
                pass  # broken exit_levels() — silently fall back
        return info

    def get_result(self) -> BacktestResult:
        """Return a BacktestResult compatible with chart/trade display."""
        return BacktestResult(
            strategy_name=self.strategy.name,
            broker=self.broker,
            bars_processed=len(self._aggregated_bars),
        )

    def get_partial_bar(self) -> Bar | None:
        """Return a snapshot of the current in-progress aggregated bar."""
        return self.aggregator.get_partial_bar()

    def get_bars(self) -> list[Bar]:
        """Return all aggregated bars (warmup + live)."""
        return list(self._aggregated_bars)

    def get_live_bars(self) -> list[Bar]:
        """Return only live-trading aggregated bars (excluding warmup history)."""
        return list(self._aggregated_bars[self._warmup_bar_count:])

    @property
    def started_at(self) -> str:
        """When this session originally started (ISO string).

        Survives restarts: restore_session() replaces the process start
        time with the one persisted in session.json.
        """
        return self._started_at

    def get_1m_bars(self) -> list[Bar]:
        """Return snapshot of stored 1-min bars."""
        return list(self._1m_bars)

    def get_bars_at_interval(self, interval: int) -> list[Bar]:
        """Return bars at the given interval (seconds).

        If interval matches the strategy's native timeframe, returns aggregated
        bars plus the aggregator's in-progress partial (if any). Otherwise,
        re-aggregates stored 1-min bars on demand — aggregate_bars() already
        includes the partial via flush() at the end.

        Including the in-progress bar prevents the chart from showing stale
        data when a multi-minute bar is mid-formation (issue #44).
        """
        if interval == self.target_interval:
            bars = list(self._aggregated_bars)
            partial = self.aggregator.get_partial_bar()
            # A partial at/behind the last finalized bar is an orphan-window
            # artefact — appending it makes the series non-ascending, which
            # silently blanks the chart (issue #97).
            if partial is not None and (not bars or partial.dt > bars[-1].dt):
                bars.append(partial)
            return bars
        return aggregate_bars(list(self._1m_bars), interval)

    def force_close_bar_index(self) -> int:
        """Bar index a force-close must book.

        ``_process_aggregated_bar`` increments ``_bar_index`` before the
        strategy runs, so when a session-end close or an emergency
        flatten fires, ``_bar_index`` is the index the next bar will
        get. Booking the close there makes ``_check_for_trade_close``
        match that next bar and log a second TRADE_CLOSE (issue #235).
        The tick-exit path already passes ``_bar_index - 1``. Floor at
        the entry bar so the exit is never stamped before the trade
        opened.
        """
        return max(self._bar_index - 1, self.broker.entry_bar_index)

    def force_close_position(self, tag: str, reason: str) -> int:
        """Force-close any open position and emit a FORCE_CLOSE decision.

        The single in-runner emergency-exit path: ``stop()`` uses it, and
        so does the news circuit breaker's ``risk_off`` flatten. The
        emitted ``FORCE_CLOSE`` decision is what the GUI turns into a
        real closing order — ``TradingGuard`` lets FORCE_CLOSE bypass the
        fill-pending gate, which is exactly what an emergency exit needs.

        No-op (returns 0) when flat or when no bar exists yet. Returns
        the exit price otherwise. Does NOT save the session — the caller
        owns that, so ``stop()`` keeps its single save.
        """
        if not self._aggregated_bars or self.broker.position_size <= 0:
            return 0
        last_bar = self._aggregated_bars[-1]
        # Use wall-clock time — a manual stop or a news flatten fires
        # mid-bar, so neither bar open nor bar end reflects the actual
        # close moment.
        last_close_dt = datetime.now(_TZ_TAIPEI).replace(tzinfo=None).strftime("%Y-%m-%d %H:%M:%S")
        # Issue #61: prefer the last CLOSED 1-min bar close over the
        # strategy-TF aggregated close, which can be many minutes stale
        # at an arbitrary stop moment. No GUI tick price is reachable
        # from inside the runner, so tick_price=0; the helper falls back
        # to the agg close only when no 1-min bar exists.
        exit_price, _src = select_freshest_price(
            0, self._1m_bars, self._aggregated_bars)
        if exit_price <= 0:
            exit_price = last_bar.close  # last-resort (no 1m, no agg)
        # NB: _log_decision runs AFTER force_close has closed the
        # position, so position_side is already None here — read the
        # just-appended trade's side (trades[-1]) for the log row.
        # Issue #235: book the last processed bar, not _bar_index (the
        # next bar), and claim the trade so the next bar cannot log a
        # second TRADE_CLOSE for this close.
        self.broker.force_close(
            self.force_close_bar_index(), exit_price, last_close_dt)
        if self.broker.trades:
            self._claim_trade_close_log(self.broker.trades[-1])
        self._log_decision(
            last_bar, "FORCE_CLOSE",
            self.broker.trades[-1].side.value if self.broker.trades else "",
            tag, exit_price, reason,
        )
        return exit_price

    def stop(self, *, keep_position: bool = False) -> dict:
        """Stop live runner: flush aggregator, force-close position, return summary.

        ``keep_position`` (deploy abort): skip the force-close and the
        daily report. The open position is saved for ``--resume``, and
        ``last_report_key`` stays unset so the session-end report still
        fires after the position is closed.
        """
        if self.state == LiveState.STOPPED:
            return self._summary()

        # Flush partial aggregated bar
        partial = self.aggregator.flush()
        if partial is not None:
            self._process_aggregated_bar(partial)

        # Force close open position
        if not keep_position:
            self.force_close_position("stop", "live runner stopped")

        self._auto_save_session()
        # A kept position is still this session. Emitting now would latch
        # last_report_key and the later exit would never be reported.
        if not keep_position:
            self._generate_daily_report()
        if self._push_client is not None:
            try:
                self._push_client.stop()
            except Exception:
                pass
            self._push_client = None
        self.csv_logger.close()
        self.release_lock()
        self.state = LiveState.STOPPED
        self._emit("on_status", "Stopped")

        return self._summary()

    def _summary(self) -> dict:
        all_trades = self.broker.trades
        # "paper" = the full simulated view (every trade has a simulated
        # fill, including real-mirrored ones); "real" = the subset that
        # was actually executed at the broker.
        real = [t for t in all_trades if t.source == "real"]
        return {
            "trades": len(all_trades),
            "pnl": sum(t.pnl for t in all_trades),
            "paper_trades": len(all_trades),
            "paper_pnl": sum(t.pnl for t in all_trades),
            "real_trades": len(real),
            "real_pnl": sum(t.pnl for t in real),
            "bars_1m": len(self._seen_1m_dts),
            "bars_agg": len(self._aggregated_bars),
            "equity_curve": list(self.broker.equity_curve),
        }

    # ── Streaming signal push bus & plain-LiveRunner circuit breaker ──

    def attach_streaming_client(
        self,
        *,
        host: str = "127.0.0.1",
        port: int = 18765,
        push_client=None,
        breaker_enabled: bool = False,
        signal_path: str = "",
        events_path: str = "",
        ledger_path: str = "",
        calendar_min_severity: str = "high",
        max_signal_age_sec: int = 900,
        suppress_scope: str = "both",
    ) -> None:
        """Attach a sub-second ``LocalPushClient`` and/or plain-LiveRunner breaker."""
        self._stream_breaker_enabled = bool(breaker_enabled)
        self._stream_signal_path = str(signal_path or "")
        self._stream_events_path = str(events_path or "")
        self._stream_calendar_min_severity = str(calendar_min_severity or "high")
        self._stream_max_signal_age_sec = int(max_signal_age_sec or 900)
        self._stream_suppress_scope = str(suppress_scope or "both")

        if ledger_path or (self._stream_breaker_enabled and self._stream_signal_path):
            from ..news.signal_file import SignalLedger
            lp = ledger_path or os.path.join(self.bot_dir, "stream_signal_ledger.json")
            self._stream_signal_ledger = SignalLedger(lp)

        if push_client is not None:
            self._push_client = push_client
        elif host and port:
            from ..news.streaming.bus import LocalPushClient
            cli = LocalPushClient(host=host, port=int(port))
            cli.start()
            self._push_client = cli

    def on_microstructure_event(self, ev) -> None:
        """Record a real-time SKCOM Best-5 / tick-delta / basis anomaly."""
        if ev is None:
            return
        self.latest_microstructure_event = ev
        self._emit(
            "on_status",
            f"[MICRO] {getattr(ev, 'severity', 'info').upper()} "
            f"{getattr(ev, 'direction', '')}: {getattr(ev, 'reason', '')}",
        )

    def _direction_conflicts_with_open_position(self, direction: str) -> bool:
        """True when a directional risk_off should flatten the open position."""
        if self.broker.position_size == 0:
            return False
        d = (direction or "").strip().lower()
        if self._stream_suppress_scope != "conflicting_leg" or not d:
            return True
        if d == "bearish" and self.broker.position_side == OrderSide.LONG:
            return True
        if d == "bullish" and self.broker.position_side == OrderSide.SHORT:
            return True
        return False

    def _stamp_plain_suppression(
        self, reason: str, event_ts: datetime, direction: str = "",
    ) -> None:
        """One entry block for a stream risk_off or a calendar sit-out.

        The session key comes from the event's own timestamp, not from
        when this process received it. Exits keep running; a conflicting
        open position is flattened again on later polls.
        """
        self._stream_manual_suppressed = True
        self._stream_manual_reason = reason
        self._stream_news_idle_session = _stream_session_key(event_ts)
        self._plain_suppress_direction = direction or ""
        self._plain_suppress_from_resume = False
        self.news_idle = True
        self.news_idle_reason = reason
        self._auto_save_session()

    def _retry_plain_flatten(self) -> bool:
        """Flatten again while the suppression still covers an open position.

        ``force_close_position`` no-ops until an aggregated bar exists, so
        a resume that stamps the sit-out first must try again later.
        """
        if (self._plain_suppress_from_resume
                or not self._stream_manual_suppressed
                or self.broker.position_size <= 0):
            return False
        if not self._direction_conflicts_with_open_position(
                self._plain_suppress_direction):
            return False
        before = self.broker.position_size
        tag = ("news_calendar"
               if self._stream_manual_reason.startswith("[CALENDAR]")
               else "news_risk_off")
        self.force_close_position(tag, self._stream_manual_reason)
        return before > 0 and self.broker.position_size <= 0

    def _apply_stream_risk_off(
        self, source: str, direction: str, reason: str, event_ts: datetime,
    ) -> str:
        """Flatten a conflicting position and block new entries."""
        self._stamp_plain_suppression(
            f"[{source} risk_off] {reason}", event_ts, direction=direction or "",
        )
        flattened = self._retry_plain_flatten()
        if flattened:
            self._auto_save_session()
        note = (
            f"[STREAM] risk_off ({source}): {reason}"
            + (" [FLATTENED]" if flattened else " [SUPPRESSED]")
        )
        self._emit("on_status", note)
        return note

    def _clear_stream_suppression(self) -> None:
        self._stream_manual_suppressed = False
        self._stream_manual_reason = ""
        self._stream_news_idle_session = ""
        self._plain_suppress_direction = ""
        self._plain_suppress_from_resume = False
        self.news_idle = False
        self.news_idle_reason = ""
        self._auto_save_session()

    def _expire_stream_news_idle(self, now: datetime) -> str:
        """Release a suppression whose session key has moved. '' if kept.

        A blank stamp is stale. File-based ``news_idle`` does not set
        ``_stream_manual_suppressed`` and is left alone.
        """
        if not self._stream_manual_suppressed:
            return ""
        key = _stream_session_key(now)
        stamped = self._stream_news_idle_session
        if stamped and key == stamped:
            return ""
        logger.info(
            "[STREAM] suppression expired (session %s → %s)",
            stamped or "(none)", key or "(none)",
        )
        calendar = self._stream_manual_reason.startswith("[CALENDAR]")
        self._clear_stream_suppression()
        if calendar:
            return "[NEWS] Calendar window ended; entries resumed"
        return "[STREAM] risk_off expired; entries resumed"

    def on_streaming_poll(self, now: datetime | None = None) -> list[str]:
        """Non-blocking sub-second drain of push bus + optional file fallback.

        Safe to invoke from the 50ms Tk tick drain loop or 30s status poll.
        Does NOT define ``on_status_poll`` so ``hasattr(runner, 'on_status_poll')``
        duck-typing for ``RegimeSwitchingRunner`` remains unchanged.
        """
        lines: list[str] = []
        moment = now or _taipei_now()
        expired = self._expire_stream_news_idle(moment)
        if expired:
            self._emit("on_status", expired)
            lines.append(expired)

        # 1. Drain sub-second LocalPushClient events (O(1), non-blocking).
        # Age is checked once here, for every event the client delivers
        # (including the replay ring a new connection receives).
        if self._push_client is not None:
            try:
                events = self._push_client.drain_events()
            except Exception:
                events = []
            for ev in events:
                if not _push_event_fresh(
                    getattr(ev, "ts", ""), moment, self._stream_max_signal_age_sec,
                ):
                    logger.info(
                        "[STREAM] dropped stale %s event (ts=%r, max_age=%ss)",
                        getattr(ev, "event_type", ""),
                        getattr(ev, "ts", ""),
                        self._stream_max_signal_age_sec,
                    )
                    continue
                etype = getattr(ev, "event_type", "")
                if etype == "microstructure":
                    self.on_microstructure_event(ev)
                    lines.append(f"[MICRO] {ev.reason}")
                elif etype == "risk_off" and self._stream_breaker_enabled:
                    lines.append(
                        self._apply_stream_risk_off(
                            ev.source or "STREAM", ev.direction, ev.reason,
                            _as_taipei(datetime.fromisoformat(ev.ts.strip())),
                        )
                    )
                elif etype == "clear" and self._stream_breaker_enabled:
                    self._clear_stream_suppression()
                    msg = f"[STREAM] clear ({ev.source}): {ev.reason}"
                    self._emit("on_status", msg)
                    lines.append(msg)

        # 2. Plain-LiveRunner file fallback (signal.json + events.json calendar)
        # RegimeSwitchingRunner already owns its own T4 file-check step in on_status_poll.
        if (
            self._stream_breaker_enabled
            and not hasattr(self, "on_status_poll")
            and (self._stream_signal_path or self._stream_events_path)
        ):
            mono = time.monotonic()
            # Rate-limit disk reads to at most once every 5s (unless explicit `now` passed in tests)
            if now is not None or (mono - self._stream_last_file_poll_mono) >= 5.0:
                self._stream_last_file_poll_mono = mono
                if self._stream_signal_path:
                    from ..news.signal_file import read_signal
                    sig, _rej = read_signal(
                        self._stream_signal_path,
                        now=moment,
                        max_age_sec=self._stream_max_signal_age_sec,
                    )
                    if sig is not None:
                        already = (
                            self._stream_signal_ledger is not None
                            and self._stream_signal_ledger.is_consumed(sig.signal_id)
                        )
                        if not already:
                            if self._stream_signal_ledger is not None:
                                self._stream_signal_ledger.mark_consumed(sig.signal_id)
                            if sig.action == "risk_off":
                                lines.append(
                                    self._apply_stream_risk_off(
                                        sig.source or "signal_file", sig.direction,
                                        sig.reason, sig.issued_at,
                                    )
                                )
                            elif sig.action == "clear":
                                self._clear_stream_suppression()
                                lines.append(f"[NEWS] clear: {sig.reason}")

                calendar_held = self._stream_manual_reason.startswith("[CALENDAR]")
                if self._stream_events_path and (
                        not self._stream_manual_suppressed or calendar_held):
                    from ..news.event_calendar import active_event, load_events
                    ev_list, _err = load_events(self._stream_events_path)
                    active_ev = active_event(
                        ev_list, now=moment, min_severity=self._stream_calendar_min_severity
                    )
                    if active_ev is not None and not self._stream_manual_suppressed:
                        self._stamp_plain_suppression(
                            f"[CALENDAR] {active_ev.name}",
                            _calendar_event_ts(active_ev, moment),
                        )
                        lines.append(f"[NEWS] Calendar sit-out: {active_ev.name}")
                    elif active_ev is None and calendar_held:
                        self._clear_stream_suppression()
                        lines.append("[NEWS] Calendar window ended; entries resumed")

        if self._retry_plain_flatten():
            self._auto_save_session()
        return lines

    # ── Session persistence ──

    def _load_saved_exit_levels(self, raw) -> None:
        """Accept a session exit-level snapshot for this open position."""
        self._saved_exit_levels = None
        if not isinstance(raw, dict) or not _position_is_open(self.broker):
            return
        stop = _coerce_price(raw.get("stop"))
        limit = _coerce_price(raw.get("limit"))
        if stop is None and limit is None:
            return
        idx = raw.get("entry_bar_index")
        if idx is not None:
            try:
                if int(idx) != int(self.broker.entry_bar_index):
                    return
            except (TypeError, ValueError):
                return
        self._saved_exit_levels = {
            "stop": stop,
            "limit": limit,
            "from_entry": str(raw.get("from_entry") or self.broker.entry_tag or ""),
            "tag": str(raw.get("tag") or "restored_exit"),
            "entry_bar_index": self.broker.entry_bar_index,
        }

    def _strategy_reported_levels(self) -> dict:
        """Stop/limit from ``strategy.exit_levels()``, if that method exists.

        A fresh instance returns nothing: the stop was latched at entry on
        the previous process and is not recomputed from warmup bars.
        """
        fn = getattr(self.strategy, "exit_levels", None)
        if not callable(fn):
            return {}
        try:
            levels = fn() or {}
        except Exception:
            logger.exception("exit_levels() failed during restore reconcile")
            return {}
        if not isinstance(levels, dict):
            return {}
        out: dict = {}
        for key in ("stop", "limit"):
            price = _coerce_price(levels.get(key))
            if price is not None:
                out[key] = price
        return out

    def _non_synthetic_exit(self) -> Order | None:
        for order in self.broker._pending_exits:
            if order.tag == _LOSS_LIMIT_STOP_TAG:
                continue
            if order.stop is None and order.limit is None:
                continue
            return order
        return None

    def _only_synthetic_stop(self) -> bool:
        real = False
        synthetic = False
        for order in self.broker._pending_exits:
            if order.stop is None and order.limit is None:
                continue
            if order.tag == _LOSS_LIMIT_STOP_TAG:
                synthetic = True
            else:
                real = True
        return synthetic and not real

    def _has_loss_limit_stop(self) -> bool:
        return any(
            o.tag == _LOSS_LIMIT_STOP_TAG and o.stop is not None
            for o in self.broker._pending_exits
        )

    def _drop_loss_limit_stops(self) -> None:
        self.broker._pending_exits = [
            o for o in self.broker._pending_exits
            if o.tag != _LOSS_LIMIT_STOP_TAG
        ]

    def _install_exit(self, *, tag: str, stop, limit) -> None:
        """Queue one exit, replacing a stop-less order for this position."""
        from_entry = self.broker.entry_tag or ""
        for order in self.broker._pending_exits:
            if order.tag == _LOSS_LIMIT_STOP_TAG:
                continue
            if order.stop is None and order.from_entry:
                from_entry = order.from_entry
                break
        self.broker.queue_exit(Order(
            tag=tag or "restored_exit",
            side=OrderSide.LONG,
            qty=0,
            limit=limit,
            stop=stop,
            from_entry=from_entry,
        ))

    def _loss_limit_stop_price(self) -> int | None:
        """Price at which the session loss-limit is exhausted, or None.

        ``daily_loss_limit`` is NTD. Points = limit / (point value * qty),
        floored so the protective stop does not exceed the limit. Long
        stops sit below the entry; short stops sit above it.
        """
        limit_ntd = int(self.daily_loss_limit or 0)
        qty = int(self.broker.position_size or 0)
        pv = int(self.point_value or 0)
        entry = int(self.broker.entry_price or 0)
        if limit_ntd <= 0 or qty <= 0 or pv <= 0 or entry <= 0:
            return None
        points = limit_ntd // (pv * qty)
        if points <= 0:
            return None
        if self.broker.position_side == OrderSide.LONG:
            price = entry - points
        elif self.broker.position_side == OrderSide.SHORT:
            price = entry + points
        else:
            return None
        return price if price > 0 else None

    def _clear_restore_protection(self) -> None:
        self._restored_open_position = False
        self.restored_without_stop = False
        self._protective_stop_only = False
        self._saved_exit_levels = None

    def _remember_exit(self, *, stop, limit, tag: str, from_entry: str) -> None:
        self._saved_exit_levels = {
            "stop": _coerce_price(stop),
            "limit": _coerce_price(limit),
            "from_entry": from_entry or self.broker.entry_tag or "",
            "tag": tag or "restored_exit",
            "entry_bar_index": self.broker.entry_bar_index,
        }

    def _reconcile_restored_exits(self, *, alert: bool) -> None:
        """Keep a stop on a position that was open across a restart.

        Order of trust:
        1. ``strategy.exit_levels()`` when it actually returns a stop
           (the new instance recomputed one).
        2. The snapshot saved with the session.
        3. A non-synthetic pending exit restored with the broker.
        4. Nothing recoverable: flag ``restored_without_stop``, alert,
           block new entries, and in paper mode place the session
           loss-limit as a protective stop. Live modes alert only.
        """
        if not self._restored_open_position:
            return
        if self.broker.position_size <= 0:
            self._clear_restore_protection()
            return

        reported = self._strategy_reported_levels()
        if reported.get("stop") is not None:
            existing = self._non_synthetic_exit()
            if existing is None or existing.stop is None:
                self._install_exit(
                    tag="restored_exit",
                    stop=reported.get("stop"),
                    limit=reported.get("limit"),
                )
            self._remember_exit(
                stop=reported.get("stop"),
                limit=reported.get("limit"),
                tag="restored_exit",
                from_entry=self.broker.entry_tag or "",
            )
            self.restored_without_stop = False
            self._protective_stop_only = False
            self._drop_loss_limit_stops()
            return

        saved = self._saved_exit_levels or {}
        saved_stop = _coerce_price(saved.get("stop"))
        if saved_stop is not None:
            existing = self._non_synthetic_exit()
            if existing is not None and existing.stop is not None:
                self._remember_exit(
                    stop=existing.stop,
                    limit=existing.limit,
                    tag=existing.tag,
                    from_entry=existing.from_entry,
                )
            else:
                self._install_exit(
                    tag=str(saved.get("tag") or "restored_exit"),
                    stop=saved_stop,
                    limit=_coerce_price(saved.get("limit")),
                )
            self.restored_without_stop = False
            self._protective_stop_only = False
            self._drop_loss_limit_stops()
            return

        existing = self._non_synthetic_exit()
        if (existing is not None and existing.stop is not None
                and not self._protective_stop_only):
            self._remember_exit(
                stop=existing.stop,
                limit=existing.limit,
                tag=existing.tag,
                from_entry=existing.from_entry,
            )
            self.restored_without_stop = False
            return

        self.restored_without_stop = True
        self._protective_stop_only = True
        if self.trading_mode == "paper":
            if not self._has_loss_limit_stop():
                price = self._loss_limit_stop_price()
                carry_limit = None
                if existing is not None and existing.limit is not None:
                    carry_limit = _coerce_price(existing.limit)
                if price is not None:
                    self._install_exit(
                        tag=_LOSS_LIMIT_STOP_TAG,
                        stop=price,
                        limit=carry_limit,
                    )
        else:
            self._drop_loss_limit_stops()
        if alert:
            self._emit_restore_alert()

    def _emit_restore_alert(self) -> None:
        if self._restore_alerted:
            return
        self._restore_alerted = True
        side = (self.broker.position_side.value
                if self.broker.position_side else "?")
        entry = self.broker.entry_price
        if self.trading_mode == "paper":
            stop = None
            for order in self.broker._pending_exits:
                if order.tag == _LOSS_LIMIT_STOP_TAG and order.stop is not None:
                    stop = int(order.stop)
                    break
            if stop is not None:
                extra = (
                    f"模擬保護停損已套用 Paper protective stop @ {stop} "
                    f"(session loss limit {self.daily_loss_limit:,} NTD)."
                )
            else:
                extra = (
                    "模擬保護停損無法計算 "
                    "Paper protective stop could not be priced."
                )
        else:
            extra = (
                "實單僅警示 Live mode is alert-only — "
                "no synthetic stop was placed."
            )
        msg = (
            "[RESTORE] 恢復後沒有可還原的停損 "
            "Restored open position has no recoverable stop "
            f"({side} @ {entry}). 新進場已封鎖 New entries blocked. "
            + extra
        )
        self._emit("on_alert", msg)
        self._emit("on_status", msg)

    def _drop_entries_without_stop(self, bar: Bar) -> None:
        """Discard entries while a restored position has no real stop."""
        dropped = list(self.broker._pending_entries)
        self.broker._pending_entries.clear()
        for order in dropped:
            side = order.side.value if order.side else ""
            self.log_blocked_signal(
                "ENTRY_FILL", side, bar.close, "RESTORED_WITHOUT_STOP",
                "restored position has no recoverable stop — new entries blocked",
            )

    def _exit_levels_for_save(self) -> dict | None:
        """Strategy stop/limit to persist. Omits the synthetic paper stop."""
        if not _position_is_open(self.broker):
            self._saved_exit_levels = None
            return None
        if self._protective_stop_only or self._only_synthetic_stop():
            return None
        try:
            info = self.get_exit_info() or {}
        except Exception:
            logger.exception("get_exit_info failed while saving exit levels")
            info = {}
        stop = _coerce_price(info.get("stop"))
        limit = _coerce_price(info.get("limit"))
        if stop is None and limit is None:
            saved = self._saved_exit_levels
            if not saved:
                return None
            if saved.get("entry_bar_index") not in (
                    None, self.broker.entry_bar_index):
                return None
            if saved.get("from_entry") not in (
                    None, "", self.broker.entry_tag):
                return None
            return saved
        tag = "restored_exit"
        from_entry = self.broker.entry_tag or ""
        for order in self.broker._pending_exits:
            if order.tag == _LOSS_LIMIT_STOP_TAG:
                continue
            if order.stop is None and order.limit is None:
                continue
            tag = order.tag or tag
            from_entry = order.from_entry or from_entry
            break
        snap = {
            "stop": stop,
            "limit": limit,
            "from_entry": from_entry,
            "tag": tag,
            "entry_bar_index": self.broker.entry_bar_index,
        }
        self._saved_exit_levels = snap
        return snap

    def set_guard_state_provider(self, provider: Callable[[], dict] | None) -> None:
        """Supply ``TradingGuard.to_dict`` for session saves (issue #168).

        The guard lives on the app. The runner never rebinds it.
        """
        self._guard_state_provider = provider

    def _base_session_data(self) -> dict:
        """Session fields shared by LiveRunner and RegimeSwitchingRunner."""
        data = {
            "strategy": self.strategy_display_name,
            "symbol": self.symbol,
            "bot_name": self.bot_name,
            "point_value": self.point_value,
            "target_interval": self.target_interval,
            "trading_mode": self.trading_mode,
            "daily_loss_limit": self.daily_loss_limit,
            "started_at": self._started_at,
            "saved_at": datetime.now().isoformat(timespec="seconds"),
            "bar_index": self._bar_index,
            "broker": self.broker.to_dict(),
            "last_report_key": self._last_report_key,
        }
        # Exit levels must not drop the broker snapshot or the report
        # key when a partial runner (or a throwing strategy) can't
        # produce them.
        try:
            data.update(self._restore_session_fields())
        except Exception:
            logger.exception(
                "Restore fields omitted from session save (bot=%s)",
                getattr(self, "bot_name", ""))
        return data

    def _restore_session_fields(self) -> dict:
        """Exit levels and the in-flight fill gate (issue #168)."""
        fields: dict = {
            "exit_levels": self._exit_levels_for_save(),
            "restored_without_stop": bool(
                getattr(self, "restored_without_stop", False)
                and _position_is_open(self.broker)
            ),
        }
        get_state = getattr(self.strategy, "get_state", None)
        if callable(get_state):
            try:
                strat_state = get_state()
                if isinstance(strat_state, dict) and strat_state:
                    fields["strategy_state"] = strat_state
            except Exception:
                logger.exception(
                    "Strategy state snapshot failed (bot=%s)",
                    getattr(self, "bot_name", ""))
        provider = getattr(self, "_guard_state_provider", None)
        if provider is not None:
            try:
                snap = provider()
            except Exception:
                logger.exception(
                    "Trading guard snapshot failed (bot=%s)", self.bot_name)
                snap = None
            if isinstance(snap, dict):
                fields["trading_guard"] = snap
        if self._stream_manual_suppressed and self._stream_news_idle_session:
            fields["plain_suppression"] = {
                "reason": self._stream_manual_reason,
                "session_key": self._stream_news_idle_session,
                "direction": self._plain_suppress_direction,
            }
        return fields

    def _auto_save_session(self) -> None:
        """Save session state to disk (called on every trade event)."""
        try:
            save_session(self._session_path, self._base_session_data())
        except Exception:
            pass  # best-effort; don't crash the bot

    def _session_key(self) -> tuple[str, str]:
        """Return ``(YYYY-MM-DD, "DAY"|"NIGHT")`` for the current TPE moment.

        Delegates to :func:`src.regime.switch_logic.session_slot` so the
        session-boundary definition is shared with the switching runner.
        """
        from ..regime.switch_logic import session_slot
        return session_slot()

    def _generate_daily_report(self) -> None:
        """Generate a daily report after session stop (best-effort).

        Debounced by ``{open_date}_{session}`` key (persisted in
        session.json) using the session's OPEN date so that a night
        session crossing midnight produces one key, not two (issue #95).
        """
        try:
            from ..daily_report.report_generator import generate_session_report
            from ..regime.switch_logic import (
                current_session, last_completed_session)

            session = current_session()
            if session:
                session_date = session.open_date
                session_type = session.slot
                open_dt_str = session.open_dt.strftime("%Y-%m-%d %H:%M")
                close_dt_str = session.close_dt.strftime("%Y-%m-%d %H:%M")
            else:
                # Gap/weekend/holiday. Key the session that closed most
                # recently — session_slot()'s calendar date would latch
                # tonight's NIGHT key (issue #284).
                completed = last_completed_session()
                if completed is not None:
                    session_date = completed.open_date
                    session_type = completed.slot
                    open_dt_str = completed.open_dt.strftime("%Y-%m-%d %H:%M")
                    close_dt_str = completed.close_dt.strftime("%Y-%m-%d %H:%M")
                else:
                    session_date = ""
                    session_type = ""
                    open_dt_str = ""
                    close_dt_str = ""

            report_key = f"{session_date}_{session_type}"
            if report_key == self._last_report_key:
                if getattr(self, "_report_skip_logged", None) != (report_key, "sent"):
                    self._report_skip_logged = (report_key, "sent")
                    logger.info(
                        "daily report skipped: key %s already sent (bot=%s)",
                        report_key, self.bot_name)
                return

            report = generate_session_report(
                broker=self.broker,
                data_store=self.data_store,
                strategy_name=self.strategy_display_name,
                strategy_params=getattr(self.strategy, "params", None),
                point_value=self.point_value,
                symbol=self.symbol,
                date=session_date,
                bot_name=self.bot_name,
                started_at=self._started_at,
                session_open_dt=open_dt_str,
                session_close_dt=close_dt_str,
            )
            if report is None:
                if getattr(self, "_report_skip_logged", None) != (report_key, "no_trades"):
                    self._report_skip_logged = (report_key, "no_trades")
                    logger.info(
                        "daily report not generated: no completed trades for key %s (bot=%s)",
                        report_key, self.bot_name)
                return
            self._last_report_key = report_key
            self._auto_save_session()
            self._emit("on_daily_report", report)
        except Exception:
            logger.exception("Daily report generation failed (bot=%s)",
                             self.bot_name)

    def restore_session(self, session_data: dict) -> int:
        """Restore broker state from a saved session.

        Call this BEFORE feed_warmup_bars(). The warmup will rebuild DataStore
        for the strategy, while the broker keeps the restored trade history.

        Returns the number of trades restored.
        """
        broker_data = session_data.get("broker", {})
        self.broker = SimulatedBroker.from_dict(broker_data)
        # New trades belong to the strategy deployed NOW; a position
        # restored open keeps its persisted entry_strategy (regime mode:
        # the previous deploy may have run a different strategy).
        self.broker.strategy_label = self.strategy_display_name
        # from_dict does not restore trade_source; re-set it from the
        # current trading_mode so resumed sessions tag trades correctly.
        self.broker.trade_source = _mode_to_source(self.trading_mode)
        self._bar_index = session_data.get("bar_index", 0)
        self._started_at = session_data.get("started_at", self._started_at)
        self._last_report_key = (
            session_data.get("last_report_key")
            or session_data.get("last_report_date")
        )
        # Issue #168: arm exits before warmup/ticks. Alert waits for
        # feed_warmup_bars so the GUI has registered on_alert.
        self._load_saved_exit_levels(session_data.get("exit_levels"))
        self._restored_open_position = _position_is_open(self.broker)
        saved_strat_state = session_data.get("strategy_state")
        if self._restored_open_position and isinstance(saved_strat_state, dict):
            restore_fn = getattr(self.strategy, "restore_state", None)
            if callable(restore_fn):
                try:
                    restore_fn(saved_strat_state)
                except Exception:
                    logger.exception(
                        "Strategy state restore failed (bot=%s)",
                        getattr(self, "bot_name", ""))
        self.restored_without_stop = (
            bool(session_data.get("restored_without_stop"))
            and self._restored_open_position
        )
        self._protective_stop_only = self.restored_without_stop
        self._restore_alerted = False
        self._awaiting_restore_tick = self._restored_open_position
        if self._restored_open_position:
            self._reconcile_restored_exits(alert=False)
        self._restore_plain_suppression(session_data.get("plain_suppression"))
        return len(self.broker.trades)

    def _restore_plain_suppression(self, raw) -> None:
        """Put back a plain-runner sit-out only while the breaker is on.

        The session key must still be current. The restored sit-out blocks
        entries and does not flatten: plain session files do not store
        ``news_suppress_scope``, so a resume would otherwise treat a
        directional keep as scope ``both``.
        """
        if not getattr(self, "_stream_breaker_enabled", False) or not isinstance(raw, dict):
            return
        reason = str(raw.get("reason") or "")
        key = str(raw.get("session_key") or "")
        if not reason or not key or key != _stream_session_key(_taipei_now()):
            return
        self._stream_manual_suppressed = True
        self._stream_manual_reason = reason
        self._stream_news_idle_session = key
        self._plain_suppress_direction = str(raw.get("direction") or "")
        self._plain_suppress_from_resume = True
        self.news_idle = True
        self.news_idle_reason = reason

    # Emit a progress tick every N bars during reload so the GUI can keep
    # the Tkinter event loop pumping (issue #79 — long-lookback strategies
    # froze the UI for seconds while thousands of saved bars were re-fed).
    _RELOAD_PROGRESS_EVERY = 500

    def reload_1m_bars(self, progress_cb: Callable[[int, int], None] | None = None) -> int:
        """Reload saved 1-min bar CSVs into _1m_bars and _seen_1m_dts.

        Call AFTER restore_session() and feed_warmup_bars().

        Populates the 1-min bar cache for multi-TF charting and prevents
        duplicate processing when tick history replays the same data.

        Also merges the CSV bars into _aggregated_bars and rebuilds
        data_store so the strategy sees continuous bar history. For 1-min
        strategies the CSV bars are used directly; for higher timeframes
        (H1, H4, etc.) the 1-min bars are re-aggregated into the target
        interval first (issue #96). Without this, redeploying a bot
        during the pre-open window left the just-ended session's bars
        missing from DataStore — the dedup set swallowed the tick-replay
        bars and indicators computed from insufficient history.

        ``progress_cb`` (issue #79): optional ``(done, total) -> None`` hook
        invoked every ``_RELOAD_PROGRESS_EVERY`` bars during the two heavy
        loops (CSV parse and, for 1-min strategies, the data_store/HTF
        rebuild). LiveRunner is UI-agnostic, so the GUI passes a callback
        that logs progress and pumps the Tkinter event loop to stay
        responsive. ``total`` is 0 while it is not yet known (parse phase).
        Bars are still fed strictly in order — the callback only observes.

        Returns the number of NEW 1-min bars loaded from CSV.
        """
        import csv
        import glob as glob_mod

        def _tick(done: int, total: int) -> None:
            if progress_cb is not None:
                try:
                    progress_cb(done, total)
                except Exception:
                    pass  # a broken UI callback must never break the reload

        pattern = os.path.join(self.bot_dir, "bars_1m_*.csv")
        csv_files = sorted(glob_mod.glob(pattern))
        if not csv_files:
            return 0

        new_bars: list[Bar] = []
        for path in csv_files:
            try:
                with open(path, "r", encoding="utf-8") as f:
                    reader = csv.reader(f)
                    header = next(reader, None)
                    if not header:
                        continue
                    for row in reader:
                        if len(row) < 6:
                            continue
                        try:
                            dt = datetime.strptime(row[0], "%Y/%m/%d %H:%M")
                            if dt in self._seen_1m_dts:
                                continue
                            bar = Bar(
                                symbol=self.symbol,
                                dt=dt,
                                open=int(float(row[1])),
                                high=int(float(row[2])),
                                low=int(float(row[3])),
                                close=int(float(row[4])),
                                volume=int(float(row[5])),
                                interval=60,
                            )
                            self._seen_1m_dts.add(dt)
                            self._1m_bars.append(bar)
                            new_bars.append(bar)
                            # total unknown during parse → 0
                            if len(new_bars) % self._RELOAD_PROGRESS_EVERY == 0:
                                _tick(len(new_bars), 0)
                        except (ValueError, IndexError):
                            continue
            except OSError:
                continue

        # Merge CSV bars into _aggregated_bars and rebuild data_store so
        # the strategy sees continuous bar history (issue #45, #96).
        # For 1-min strategies the CSV bars ARE target-TF bars; for
        # higher timeframes, re-aggregate the 1-min bars first.
        if new_bars:
            from ..market_data.data_store import DataStore

            if self.target_interval == 60:
                bars_to_merge = new_bars
            else:
                all_1m = sorted(self._1m_bars, key=lambda b: b.dt)
                bars_to_merge = aggregate_bars(all_1m, self.target_interval)
                # Remove bars already present in _aggregated_bars
                existing_dts = {b.dt for b in self._aggregated_bars}
                bars_to_merge = [b for b in bars_to_merge if b.dt not in existing_dts]

            if bars_to_merge:
                merged = sorted(
                    list(self._aggregated_bars) + bars_to_merge,
                    key=lambda b: b.dt,
                )
                self._aggregated_bars[:] = merged
                maxlen = self.data_store._bars.maxlen or 5000
                new_store = DataStore(max_bars=maxlen)
                total = len(merged)
                for i, b in enumerate(merged, 1):
                    new_store.add_bar(b)
                    if i % self._RELOAD_PROGRESS_EVERY == 0:
                        _tick(i, total)
                self.data_store = new_store
                if self._htf_intervals:
                    for iv in self._htf_intervals:
                        new_store._register_htf(iv)
                    self._htf_aggregators = {
                        iv: BarAggregator(self.symbol, iv)
                        for iv in self._htf_intervals
                    }
                    for i, b in enumerate(merged, 1):
                        self._feed_htf(b)
                        if i % self._RELOAD_PROGRESS_EVERY == 0:
                            _tick(i, total)
                self._warmup_bar_count = len(self._aggregated_bars)

        return len(new_bars)

    @property
    def session_path(self) -> str:
        return self._session_path
