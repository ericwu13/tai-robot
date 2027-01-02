"""W3 news outcome (#594): did price move the way each W3 score said?

Record-only and offline. Reads the W3 per-article history
(``news_log_YYYYMM.jsonl``) and the recorded 1-minute bars
(``bars_1m_YYYYMMDD.csv``), and writes only
``<scorecards dir>/news_outcome/YYYY-MM.json``. Nothing reads that file
back: the scoring prompt, the vote thresholds and every live path are
untouched. Every time comes from the records; there is no wall clock.

Bar stamps are OPEN times. ``src/live/csv_logger.py`` writes ``bar.dt``,
which ``src/market_data/models.py`` defines as ``dt: datetime  # bar open
time`` and ``src/market_data/bar_builder.py`` builds as "a 60s bar
starting at 09:00:00 covers ticks from 09:00:00.000 up to (but not
including) 09:01:00.000". So the 13:44 bar is the last of the day
session, and a bar is fully closed at ``dt + 1 minute``.

Primary horizon: the first TAIFEX day session after the target night
(the record's ``session``) ends at 05:00, from the open of its first
1-minute bar to the close of its last. That is the first session the leg
chosen at the ~04:58 classification trades.

One rule per article, first match wins:

1. The key names no TAIFEX night, or ``scored_at`` is after that night's
   04:58 classification: ``not_checked``.
2. Neutral: ``neutral``, never judged.
3. The measured session's bars are missing or incomplete: ``not_checked``.
   A later day is never used instead.
4. Otherwise ``matched`` when the direction-adjusted move is above 0,
   else ``not_matched`` (a zero move is not matched).

A session is complete when its bars reach both ends: the opening bar and
the bar that closes the session. Holes in between do not change an
open-to-close move.

``target_night`` is a separate diagnostic over the target night itself,
from the close of the last bar fully closed by ``scored_at`` to the
night's last close. Its counts never enter the primary ones.
"""

from __future__ import annotations

import bisect
import csv
import inspect
import json
import math
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path
from typing import NamedTuple

from src.market_data.sessions import DAY_OPEN, NIGHT_OPEN
from src.regime.switch_logic import (
    SessionInfo,
    classification_due,
    current_session,
    holiday_calendar_degraded,
    upcoming_night_session,
)
from src.scorecard.generate import resolve_runtime_paths, scorecards_dir
from src.utils import fileio
from src.utils.log_redact import redact_report_text

SCHEMA_VERSION = 1
TZ_TPE = timezone(timedelta(hours=8))
BAR_LENGTH = timedelta(minutes=1)
# The classification fires this long before the night closes (04:58).
CLASSIFY_LEAD = timedelta(
    minutes=inspect.signature(classification_due).parameters["window_minutes"].default)

MATCHED, NOT_MATCHED, NEUTRAL, NOT_CHECKED = "matched", "not_matched", "neutral", "not_checked"
OUTCOMES = (MATCHED, NOT_MATCHED, NEUTRAL, NOT_CHECKED)
_SIGN = {"bullish": 1, "bearish": -1}

_MONTH_RE = re.compile(r"_(\d{6})$")
_BARS_RE = re.compile(r"^bars_1m_(\d{8})\.csv$")
_SESSION_RE = re.compile(r"^(\d{4}-\d{2}-\d{2})\|NIGHT$")


class Bar(NamedTuple):
    dt: datetime        # bar OPEN time, TPE
    open: int
    close: int


class Article(NamedTuple):
    scored_at: datetime
    session: str
    direction: str
    score: float | None
    session_net: float | None
    title: str


# ── inputs ───────────────────────────────────────────────────────────────

def news_log_files(path: str) -> list[str]:
    """History files for the base path ``.../news_log.jsonl``, oldest first.

    Same layout as ``scripts/news_bridge/rss_news_log.log_files``, copied
    because src/ cannot import scripts/ in the EXE.
    """
    p = Path(path)
    out = [str(p)] if p.is_file() else []
    months = []
    try:
        for f in p.parent.iterdir():
            m = _MONTH_RE.search(f.stem) if f.suffix == p.suffix else None
            if m and f.stem == f"{p.stem}_{m.group(1)}" and f.is_file():
                months.append((m.group(1), str(f)))
    except OSError:
        months = []
    return out + [f for _, f in sorted(months)]


def _number(value) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return float(value) if math.isfinite(value) else None


def _stamp(value) -> datetime | None:
    """ISO ``scored_at`` as TPE. A naive stamp is TPE wall time."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        dt = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    return dt.replace(tzinfo=TZ_TPE) if dt.tzinfo is None else dt.astimezone(TZ_TPE)


def _session_date(key) -> date | None:
    m = _SESSION_RE.match(key) if isinstance(key, str) else None
    if not m:
        return None
    try:
        return date.fromisoformat(m.group(1))
    except ValueError:
        return None


def parse_article(raw) -> Article | None:
    """One history record, or None when it has no usable time or session."""
    if not isinstance(raw, dict):
        return None
    when, key = _stamp(raw.get("scored_at")), raw.get("session")
    if when is None or _session_date(key) is None:
        return None
    direction = str(raw.get("direction") or "").lower()
    title = raw.get("title")
    return Article(
        scored_at=when,
        session=key,
        # The scorer adds nothing to the net for any other value.
        direction=direction if direction in _SIGN else NEUTRAL,
        score=_number(raw.get("score")),
        session_net=_number(raw.get("session_net")),
        title=redact_report_text(title) if isinstance(title, str) else "",
    )


def load_articles(path: str) -> tuple[list[Article], int]:
    """``(articles, skipped)`` over every history file, in log order."""
    articles, skipped = [], 0
    for name in news_log_files(path):
        with fileio.open_shared_text(name, errors="replace") as f:
            for line in f:
                if not line.strip():
                    continue
                try:
                    article = parse_article(json.loads(line))
                except ValueError:
                    article = None
                if article is None:
                    skipped += 1
                else:
                    articles.append(article)
    return articles, skipped


def symbol_bar_dirs(log_dir: str, symbol: str) -> list[str]:
    """Every ``<symbol>_*`` bot dir: bots on one symbol record the same bars."""
    try:
        names = sorted(os.listdir(log_dir))
    except OSError:
        return []
    return [os.path.join(log_dir, n) for n in names
            if n.startswith(f"{symbol}_") and os.path.isdir(os.path.join(log_dir, n))]


def _read_bar_file(path: str) -> list[Bar]:
    out = []
    with fileio.open_shared_text(path, errors="replace", newline="") as f:
        for row in csv.reader(f):
            if len(row) < 6:
                continue
            try:
                dt = datetime.strptime(row[0], "%Y/%m/%d %H:%M").replace(tzinfo=TZ_TPE)
                out.append(Bar(dt, int(float(row[1])), int(float(row[4]))))
            except (ValueError, OverflowError):
                continue        # the header, or a torn last line
    return out


class RecordedBars:
    """1-minute bars from ``bars_1m_YYYYMMDD.csv`` files, read on demand.

    ``CsvLogger`` files each bar under its own date. A repeated stamp
    keeps the last row read, as ``load_1m_bars_from_csvs`` does.
    """

    def __init__(self, dirs: list[str]):
        self._files: dict[date, list[str]] = {}
        for folder in dirs:
            for name in sorted(os.listdir(folder)):
                m = _BARS_RE.match(name)
                if not m:
                    continue
                try:
                    day = datetime.strptime(m.group(1), "%Y%m%d").date()
                except ValueError:
                    continue
                self._files.setdefault(day, []).append(os.path.join(folder, name))
        self._days = sorted(self._files)
        self._cache: dict[date, list[Bar]] = {}

    def __bool__(self) -> bool:
        return bool(self._days)

    def _on(self, day: date) -> list[Bar]:
        if day not in self._cache:
            merged = {b.dt: b for path in self._files.get(day, ()) for b in _read_bar_file(path)}
            self._cache[day] = [merged[k] for k in sorted(merged)]
        return self._cache[day]

    def between(self, start: datetime, end: datetime) -> list[Bar]:
        """Bars that opened in ``[start, end)``."""
        lo = bisect.bisect_left(self._days, start.date())
        hi = bisect.bisect_right(self._days, end.date())
        return [b for day in self._days[lo:hi] for b in self._on(day) if start <= b.dt < end]

    def last_closed_by(self, when: datetime) -> Bar | None:
        """The newest bar whose whole minute had passed at ``when``."""
        latest_open = when - BAR_LENGTH
        for day in reversed(self._days[:bisect.bisect_right(self._days, latest_open.date())]):
            bars = self._on(day)
            i = bisect.bisect_right(bars, latest_open, key=lambda b: b.dt)
            if i:
                return bars[i - 1]
        return None


# ── calendar ─────────────────────────────────────────────────────────────

def _at(day: date, minutes: int) -> datetime:
    return datetime(day.year, day.month, day.day, tzinfo=TZ_TPE) + timedelta(minutes=minutes)


def target_night(key: str) -> SessionInfo | None:
    """The TAIFEX night a ``YYYY-MM-DD|NIGHT`` key names, or None."""
    day = _session_date(key)
    return current_session(_at(day, NIGHT_OPEN)) if day else None


def classification_time(night: SessionInfo) -> datetime:
    return night.close_dt - CLASSIFY_LEAD


def next_day_session(night: SessionInfo) -> SessionInfo | None:
    """The first day session after ``night`` closes.

    The calendar opens a day and a night session on every trading date,
    so the next night to open is on the first trading date after 05:00.
    """
    following = upcoming_night_session(night.close_dt)
    if following is None:
        return None
    return current_session(_at(following.open_dt.date(), DAY_OPEN))


def _day_close(day: SessionInfo, symbol: str) -> datetime:
    """When the recorded feed stops: 13:30 on settlement day for the
    near-month contract (issue #66), else 13:45."""
    from src.live.live_runner import _am_close_minutes
    from src.market_data.kline_config import resolve_order_symbol
    return _at(day.open_dt.date(), _am_close_minutes(resolve_order_symbol(symbol), day.open_dt))


# ── comparison ───────────────────────────────────────────────────────────

class Window(NamedTuple):
    status: str             # complete | missing | incomplete
    bars: list


def measure(bars: RecordedBars, session: SessionInfo, closes: datetime) -> Window:
    """The session's bars and whether they reach both of its ends."""
    got = bars.between(session.open_dt, session.close_dt)
    if not got:
        return Window("missing", got)
    whole = got[0].dt == session.open_dt and got[-1].dt + BAR_LENGTH >= closes
    return Window("complete" if whole else "incomplete", got)


def judge(direction: str, blocked: str, window: Window | None,
          start: int | None, end: int | None) -> dict:
    """Outcome fields for one score. ``blocked`` is why it cannot count."""
    move = None if start is None or end is None else end - start
    adjusted = None
    if blocked:
        outcome, reason, start, end, move = NOT_CHECKED, blocked, None, None, None
    elif direction not in _SIGN:
        outcome, reason = NEUTRAL, ""
    elif window is None or window.status != "complete":
        outcome = NOT_CHECKED
        reason = f"bars_{window.status}" if window else "no_day_session"
    elif move is None:
        outcome, reason = NOT_CHECKED, "no_start_bar"
    else:
        adjusted = _SIGN[direction] * move
        outcome, reason = (MATCHED if adjusted > 0 else NOT_MATCHED), ""
    return {"start_price": start, "end_price": end, "move": move,
            "adjusted_move": adjusted, "outcome": outcome, "reason": reason}


def _iso(dt: datetime | None) -> str | None:
    return dt.isoformat(timespec="seconds") if dt else None


def _ends(window: Window | None) -> tuple[int | None, int | None]:
    if window is None or window.status != "complete":
        return None, None
    return window.bars[0].open, window.bars[-1].close


def _window_fields(window: Window | None) -> dict:
    bars = window.bars if window else []
    return {"bars_status": window.status if window else None,
            "first_bar": _iso(bars[0].dt) if bars else None,
            "last_bar": _iso(bars[-1].dt) if bars else None}


def _counts(rows) -> dict:
    out = dict.fromkeys(OUTCOMES, 0)
    for row in rows:
        out[row["outcome"]] += 1
    return out


def _split(rows) -> dict:
    """``{"counts", "bullish", "bearish", "neutral"}`` for one list of rows."""
    out = {"counts": _counts(rows)}
    for side, names in (("bullish", (MATCHED, NOT_MATCHED, NOT_CHECKED)),
                        ("bearish", (MATCHED, NOT_MATCHED, NOT_CHECKED)),
                        (NEUTRAL, (NEUTRAL, NOT_CHECKED))):
        counts = _counts(r for r in rows if r["direction"] == side)
        out[side] = {n: counts[n] for n in names}
    return out


def _summary(groups: list[tuple[str | None, list[dict]]], label: str) -> dict:
    """Totals plus how many distinct measured sessions the judged rows cover."""
    out = _split([r for _, rows in groups for r in rows])

    def distinct(side=None) -> int:
        return len({key for key, rows in groups for r in rows
                    if r["outcome"] in (MATCHED, NOT_MATCHED)
                    and (side is None or r["direction"] == side)})

    out[label] = distinct()
    for side in _SIGN:
        out[side][label] = distinct(side)
    return out


def _net_direction(net: float) -> str:
    return "bullish" if net > 0 else "bearish" if net < 0 else NEUTRAL


def _blocked(article: Article, cutoff: datetime | None) -> str:
    if cutoff is None:
        return "no_night_session"
    return "after_classification" if article.scored_at > cutoff else ""


def _session_net(articles: list[Article], cutoff: datetime | None):
    """``(article, blocked)``: the last net logged at or before the cutoff."""
    if cutoff is None:
        return None, "no_night_session"
    logged = [a for a in articles if a.scored_at <= cutoff and a.session_net is not None]
    return (logged[-1], "") if logged else (None, "no_session_net")


def _net_row(pick: Article | None, blocked: str, window, start, end) -> dict:
    direction = _net_direction(pick.session_net) if pick else None
    return {"scored_at": _iso(pick.scored_at) if pick else None,
            "value": pick.session_net if pick else None,
            "direction": direction,
            **judge(direction or "", blocked, window, start, end)}


def _row(article: Article, result: dict, *, title: bool) -> dict:
    row = {"scored_at": _iso(article.scored_at)}
    if title:
        row["title"] = article.title
    row.update(direction=article.direction, score=article.score)
    row.update(result)
    return row


def _section(sessions: list[dict], key: str, label: str) -> dict:
    return {
        "articles": _summary([(s[key], s["articles"]) for s in sessions], label),
        "session_net": _summary([(s[key], [s["session_net"]]) for s in sessions], label),
    }


def build_month(month: str, articles: list[Article], bars: RecordedBars,
                symbol: str = "") -> dict:
    """The report for every target session that opened in ``month``."""
    by_session: dict[str, list[Article]] = {}
    for a in articles:
        if a.session[:7] == month:
            by_session.setdefault(a.session, []).append(a)

    primary, secondary = [], []
    for key in sorted(by_session):
        group = sorted(by_session[key], key=lambda a: a.scored_at)   # stable: log order on ties
        night = target_night(key)
        cutoff = classification_time(night) if night else None
        day = next_day_session(night) if night else None
        pick, net_blocked = _session_net(group, cutoff)

        window = measure(bars, day, _day_close(day, symbol)) if day else None
        start, end = _ends(window)
        rows = [_row(a, judge(a.direction, _blocked(a, cutoff), window, start, end), title=True)
                for a in group]
        primary.append({
            "session": key,
            "classified_at": _iso(cutoff),
            "day_session": day.key if day else None,
            **_window_fields(window),
            "start_price": start, "end_price": end,
            "move": None if start is None else end - start,
            **_split(rows),
            "session_net": _net_row(pick, net_blocked, window, start, end),
            "articles": rows,
        })

        window = measure(bars, night, night.close_dt) if night else None
        _, end = _ends(window)

        def before(a: Article, end=end):
            bar = bars.last_closed_by(a.scored_at) if end is not None else None
            return (bar.close, _iso(bar.dt)) if bar else (None, None)

        rows = []
        for a in group:
            blocked = _blocked(a, cutoff)
            start, start_bar = (None, None) if blocked else before(a)
            rows.append(_row(a, {"start_bar": start_bar,
                                 **judge(a.direction, blocked, window, start, end)}, title=False))
        start, start_bar = before(pick) if pick else (None, None)
        secondary.append({
            "session": key,
            **_window_fields(window),
            **_split(rows),
            "session_net": {"start_bar": start_bar,
                            **_net_row(pick, net_blocked, window, start, end)},
            "articles": rows,
        })

    return {
        "schema_version": SCHEMA_VERSION,
        "month": month,
        "record_only": True,
        "symbol": symbol,
        "bar_stamp": "open",
        "horizon": "next_day_session",
        "summary": _section(primary, "day_session", "day_sessions"),
        "sessions": primary,
        "target_night": {
            "horizon": "target_night",
            "summary": _section(secondary, "session", "night_sessions"),
            "sessions": secondary,
        },
    }


# ── output and CLI ───────────────────────────────────────────────────────

def output_path(log_dir: str, month: str) -> str:
    return os.path.join(scorecards_dir(log_dir), "news_outcome", f"{month}.json")


def write_month(log_dir: str, doc: dict) -> str:
    path = output_path(log_dir, doc["month"])
    fileio.atomic_write_json(path, doc)
    return path


def _check_calendar(keys) -> None:
    """Refuse to pick days from a weekend-only calendar."""
    for key in sorted(keys):
        night = target_night(key)
        day = next_day_session(night) if night else None
        for when in (_at(_session_date(key), NIGHT_OPEN), day and day.open_dt):
            if when and holiday_calendar_degraded(when):
                raise RuntimeError(f"TAIFEX holiday calendar unavailable for {key}")


def run(runtime: dict, news_log: str, *, month: str = "", bars_dir: str = "") -> list[str]:
    """Build and write one month, or every month in the history."""
    if not news_log_files(news_log):
        raise FileNotFoundError(f"no W3 history for {news_log}")
    if bars_dir and not os.path.isdir(bars_dir):
        raise FileNotFoundError(f"no bars dir {bars_dir}")
    symbol = str(runtime.get("symbol") or "")
    bars = RecordedBars([bars_dir] if bars_dir else symbol_bar_dirs(runtime["log_dir"], symbol))
    if not bars:
        raise FileNotFoundError("no bars_1m_YYYYMMDD.csv files found")
    articles, skipped = load_articles(news_log)
    if skipped:
        print(f"skipped {skipped} unreadable W3 history lines", flush=True)
    months = [month] if month else sorted({a.session[:7] for a in articles})
    _check_calendar({a.session for a in articles if a.session[:7] in months})
    docs = [build_month(m, articles, bars, symbol) for m in months]
    paths = []
    for doc in docs:
        paths.append(write_month(runtime["log_dir"], doc))
        total = doc["summary"]["articles"]
        print(f"wrote {paths[-1]}")
        print("  " + " ".join(f"{k}={v}" for k, v in total["counts"].items())
              + f" day_sessions={total['day_sessions']}")
    return paths


def cli_main(args) -> int:
    """``run_bot_cli.py news-outcome --config portfolio.yaml --news-log PATH``."""
    config = str(getattr(args, "config", "") or "")
    news_log = str(getattr(args, "news_log", "") or "")
    month = str(getattr(args, "month", "") or "")
    if not config or not os.path.isfile(config):
        print("error: --config is required and must exist", flush=True)
        return 1
    if not news_log:
        print("error: --news-log is required", flush=True)
        return 1
    if month:
        try:
            month = datetime.strptime(month, "%Y-%m").strftime("%Y-%m")
        except ValueError:
            print(f"error: --month must be YYYY-MM, got {month!r}", flush=True)
            return 1
    try:
        run(resolve_runtime_paths(config), news_log, month=month,
            bars_dir=str(getattr(args, "bars_dir", "") or ""))
    except Exception as exc:  # noqa: BLE001 — an offline report fails with a message
        print(f"error: news-outcome failed: [{type(exc).__name__}] {exc}", flush=True)
        return 1
    return 0
