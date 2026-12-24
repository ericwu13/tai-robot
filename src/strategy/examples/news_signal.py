"""新聞訊號 News Signal (1分K, 夜盤, 多空, 模擬用).

美國數據常公布的兩個時間，前 3 分鐘走得夠大就順著做，30 分鐘後出場。
Follows a large first 3-minute move at the two usual US release times. It
does not check that a release was due (neither did the test), so it also runs
on US holidays when TAIFEX is open.

規則 Rules (exactly the rule that was tested; do not tune it on the same
months again):
    時間 slots      08:30 與 10:00 美東 (夏令換算自動)
    幅度 threshold  |3 分鐘漲跌| >= 0.5 x 平均每小時高低差
    進場 entry      第 3 分鐘收盤後，下一根開盤，順向
    停損 stop       1.0 x 平均每小時高低差；無停利
    出場 exit       持有滿 30 分鐘

It reads price only. On 2026-04..12 news, entering on a headline's
direction had no edge, and W2/W3/W4 are not used here either: their history
is kept (see scripts/news_bridge/README.md) so they can be tested first.
成績尚未證實 (2026-05..12: 26 trades, +52 +/- 35 points each, most of it
from one trade), so run it as paper.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
from zoneinfo import ZoneInfo

from ...backtest.broker import BrokerContext, OrderSide
from ...backtest.strategy import BacktestStrategy
from ...market_data.data_store import DataStore
from ...market_data.models import Bar
from ...market_data.sessions import DAY_CLOSE, DAY_OPEN, NIGHT_CLOSE, NIGHT_OPEN

_NY = ZoneInfo("America/New_York")
_TPE = timezone(timedelta(hours=8))
_MIN = timedelta(minutes=1)

SLOTS_ET = ((8, 30), (10, 0))
WAIT_MINUTES = 3
_FULL_HOUR_BARS = 30      # an hour with fewer 1-min bars is not a full hour
_RANGE_HOURS = 80         # what a 5000-bar store holds
_MIN_RANGE_HOURS = 40


class NewsSignalStrategy(BacktestStrategy):
    display_name = "新聞訊號 News Signal"
    kline_type = 0
    kline_minute = 1

    TAG = "News"
    EXIT_TAG = "Exit News"

    STATE_FIELDS = ("_side", "_stop", "_deadline", "_signal_at")

    def __init__(
        self,
        min_move: float = 0.5,
        stop_ranges: float = 1.0,
        hold_minutes: int = 30,
        no_entry_before_close_min: int = 30,
        flat_before_close_min: int = 5,
    ):
        self.min_move = min_move
        self.stop_ranges = stop_ranges
        self.hold_minutes = hold_minutes
        self.no_entry_before_close_min = no_entry_before_close_min
        self.flat_before_close_min = flat_before_close_min

        self._side = 0                 # +1 / -1 while a plan is live, else 0
        self._stop = 0
        self._deadline = ""
        self._signal_at = ""
        self._check: tuple[str, str] | None = None
        self._last_now: datetime | None = None

    def required_bars(self) -> int:
        return _MIN_RANGE_HOURS * 60

    def take_check(self) -> tuple[str, str] | None:
        """``(slot, result)`` of a check made on this bar, handed out once.

        The live runner writes it to ``decisions.csv``, so a night without a
        trade still shows why (dashboard 新聞訊號 view).
        """
        out, self._check = self._check, None
        return out

    def on_bar(self, bar: Bar, data_store: DataStore, broker: BrokerContext) -> None:
        now = bar.dt + timedelta(seconds=bar.interval or 60)
        last, self._last_now = self._last_now, now
        if broker.position_size > 0:
            if self._side:
                self._manage(now, broker)
            return
        if self._side and self._signal_at != bar.dt.isoformat():
            self._side = 0             # the planned trade has opened and closed

        slot = now - WAIT_MINUTES * _MIN
        et = slot.replace(tzinfo=_TPE).astimezone(_NY)
        if (et.hour, et.minute) in SLOTS_ET and et.weekday() < 5:
            self._decide(slot, f"{et:%H:%M}", now, bar, data_store, broker)
        elif last is not None:
            self._note_missed(last, now)

    def _note_missed(self, last: datetime, now: datetime) -> None:
        """A check time that fell between two bars (no tick, or a reconnect)."""
        aware = now.replace(tzinfo=_TPE)
        day = aware.astimezone(_NY)
        for h, m in SLOTS_ET:
            t = day.replace(hour=h, minute=m, second=0, microsecond=0) + WAIT_MINUTES * _MIN
            if (day.weekday() < 5 and last.replace(tzinfo=_TPE) < t < aware
                    and aware - t <= timedelta(hours=1)):
                self._check = (f"{h:02d}:{m:02d}", "move=+0 need=0 bar_missing")

    def _decide(self, slot: datetime, label: str, now: datetime, bar: Bar,
                data_store: DataStore, broker: BrokerContext) -> None:
        bars = data_store.get_bars()
        before = next((b for b in reversed(bars[-WAIT_MINUTES - 5:]) if b.dt == slot - _MIN), None)
        avg = average_hourly_range(bars, now)
        move = 0 if before is None else bar.close - before.close
        need = self.min_move * avg
        left = minutes_to_close(now)
        if before is None:
            why = "no_price_before_release"
        elif not avg:
            why = "range_not_ready"
        elif left is None or left <= self.no_entry_before_close_min:
            why = "near_close"
        elif abs(move) < need:
            why = "move_too_small"
        else:
            why = "enter"
        self._check = (label, f"move={int(move):+d} need={round(need)} {why}")
        if why != "enter":
            return

        self._side = 1 if move > 0 else -1
        self._stop = round(bar.close - self._side * self.stop_ranges * avg)
        self._deadline = (now + self.hold_minutes * _MIN).isoformat()
        self._signal_at = bar.dt.isoformat()
        broker.entry(self.TAG, OrderSide.LONG if self._side > 0 else OrderSide.SHORT)
        # Queued with the entry so the fill bar itself is already protected.
        broker.exit(self.EXIT_TAG, self.TAG, stop=self._stop)

    def _manage(self, now: datetime, broker: BrokerContext) -> None:
        left = minutes_to_close(now)
        if now >= datetime.fromisoformat(self._deadline):
            broker.close(self.TAG, "time_stop")
        elif left is None or left <= self.flat_before_close_min:
            broker.close(self.TAG, "session_end")
        else:
            broker.exit(self.EXIT_TAG, self.TAG, stop=self._stop)


def minutes_to_close(now: datetime) -> int | None:
    """Minutes until the session *now* sits in closes; None when closed."""
    m = now.hour * 60 + now.minute
    if DAY_OPEN <= m < DAY_CLOSE:
        return DAY_CLOSE - m
    if m >= NIGHT_OPEN:
        return 24 * 60 - m + NIGHT_CLOSE
    if m < NIGHT_CLOSE:
        return NIGHT_CLOSE - m
    return None


def average_hourly_range(bars: list[Bar], now: datetime) -> float:
    """Mean high-low of the last full clock hours finished by *now*; 0 = too few."""
    hours: dict[datetime, list[int]] = {}
    for b in bars:
        h = hours.setdefault(b.dt.replace(minute=0, second=0, microsecond=0), [b.high, b.low, 0])
        h[0], h[1], h[2] = max(h[0], b.high), min(h[1], b.low), h[2] + 1
    done = [hi - lo for start, (hi, lo, n) in sorted(hours.items())
            if n >= _FULL_HOUR_BARS and start + timedelta(hours=1) <= now][-_RANGE_HOURS:]
    return sum(done) / len(done) if len(done) >= _MIN_RANGE_HOURS else 0.0


def next_check(now: datetime, is_closed=lambda d: d.weekday() > 4) -> datetime:
    """Next check time after aware *now*, in Taipei time. Both slots fall in the
    night session that opens on the same calendar day in New York and Taipei."""
    day = now.astimezone(_NY).replace(second=0, microsecond=0)
    for i in range(30):
        d = day + timedelta(days=i)
        for h, m in SLOTS_ET:
            t = d.replace(hour=h, minute=m) + WAIT_MINUTES * _MIN
            if t > now and d.weekday() < 5 and not is_closed(d.date()):
                return t.astimezone(_TPE)
    raise ValueError("no open day in 30 days")
