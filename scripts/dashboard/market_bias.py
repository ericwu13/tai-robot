"""大盤方向 card: the ``bias`` key of ``GET /api/news/pulse``.

Inputs, all read-only:

* daily bars of one index-futures symbol, built from every bot's
  ``bars_1m_*.csv`` (``news_trend.symbol_files`` / ``pick_symbol``, the
  情緒走勢 chart's own choice). Each file is folded into sessions once per
  stat change (the pulse is rebuilt every few seconds while a tab is open).
* older days from the broker daily cache ``<install>/data/TXF1_1D.csv``,
  only when it reaches the bots' first day (``market_bias.join_history``).
* the pulse's own vote rows, W2 panel and the W1 events file.

Logic lives in ``src.news.market_bias`` (pure). Every read goes through
``fileio`` / the caller's ``read_json`` (share-delete); nothing is written.
"""
from __future__ import annotations

import os
import threading
from datetime import datetime, timedelta

from scripts.dashboard import fileio, news_trend, snapshot
from src.news import market_bias as mb

FILES_READ = 120            # newest bars_1m files per symbol: ~90 trading days (MA60 + ATR warmup)
KEEP_DAYS = 200             # newest daily bars handed on; MA60 + ATR need ~75
# Every index symbol's K-line request goes through TX00 (kline_config), so
# one daily cache serves TX, MTX and TMF.
DAILY_CACHE_NAME = "TXF1_1D.csv"
EVENT_SEVERITY = "high"     # news.calendar_min_severity default

_lock = threading.Lock()
_sessions: dict[str, tuple] = {}
_daily: dict[str, tuple] = {}


def _cached(store: dict, path: str, build):
    key = news_trend._stat_key(path)
    with _lock:
        hit = store.get(path)
        if key is not None and hit and hit[0] == key:
            return hit[1]
    value = build(path)
    if key is not None:
        with _lock:
            if len(store) > 4000:
                store.clear()
            store[path] = (key, value)
    return value


def _fold(path: str) -> dict:
    return mb.fold_sessions(
        (news_trend._wall(b["time"]), b["open"], b["high"], b["low"], b["close"])
        for b in snapshot.read_bars(path))


def live_days(base_dir: str, is_closed=mb._weekend) -> tuple[str, list[mb.DailyBar]]:
    files = news_trend.symbol_files(base_dir) if base_dir else {}
    sym = news_trend.pick_symbol(files)
    if not sym:
        return "", []
    newest = sorted({d for d, _ in files[sym]}, reverse=True)[:FILES_READ]
    cut = newest[-1] if newest else ""
    sessions: dict = {}
    for day, path in files[sym]:
        if day >= cut:
            mb.merge_sessions(sessions, _cached(_sessions, path, _fold))
    return sym, mb.trading_days(sessions, is_closed)


def _parse_daily(path: str) -> list[mb.DailyBar]:
    """Broker daily K-lines: ``YYYY/MM/DD HH:MM,o,h,l,c,v``.

    The stamp is 04:00 UTC of the trading day written as New York wall time
    (``evolution.backfill.daily_bar_stamp``): ``00:00`` on the day in US
    daylight time, ``23:00`` the calendar day before in standard time.
    """
    text = fileio.read_text(path)
    out: dict[str, mb.DailyBar] = {}
    for line in (text or "").splitlines():
        parts = line.split(",")
        if len(parts) < 5:
            continue
        try:
            stamp = datetime.strptime(parts[0].strip(), "%Y/%m/%d %H:%M")
            o, h, lo, c = (float(x) for x in parts[1:5])
        except ValueError:
            continue
        day = stamp.date() + timedelta(days=1 if stamp.hour >= 12 else 0)
        out[day.isoformat()] = mb.DailyBar(day.isoformat(), o, h, lo, c)
    return [out[k] for k in sorted(out)]


def cache_days(base_dir: str) -> list[mb.DailyBar]:
    if not base_dir:
        return []
    path = os.path.join(os.path.dirname(os.path.abspath(base_dir)), DAILY_CACHE_NAME)
    return _cached(_daily, path, _parse_daily)


def _event(now: datetime, paths: dict, read_json) -> dict | None:
    path = paths.get("events_path") or ""
    if not path:
        return None
    try:
        from src.news.event_calendar import active_event, parse_events, upcoming_event
    except Exception:  # noqa: BLE001 — advisory
        return None
    data = read_json(path)
    if data is None:
        return None
    events, _err = parse_events(data)
    ev = active_event(events, now, EVENT_SEVERITY)
    if ev is not None:
        return {"name": ev.name[:120], "when": "now"}
    ev = upcoming_event(events, now, EVENT_SEVERITY)
    return {"name": ev.name[:120], "when": "next"} if ev is not None else None


def _w2_fire(now: datetime, w2: dict) -> dict | None:
    fired = (w2 or {}).get("last_fired") or {}
    try:
        at = datetime.fromisoformat(str(fired.get("at") or ""))
    except ValueError:
        return None
    if at.tzinfo is None:
        return None
    age = now - at
    if age < timedelta(0) or age > timedelta(hours=mb.W2_FIRE_WINDOW_H):
        return None
    return {"age_min": int(age.total_seconds() // 60), "labels": list(fired.get("labels") or [])}


def _is_closed():
    try:
        from src.market_data.holidays import is_taifex_holiday
        return is_taifex_holiday
    except Exception:  # noqa: BLE001 — weekends only
        return lambda d: d.weekday() >= 5


def bias(now: datetime, base_dir: str, paths: dict | None, read_json,
         votes: list[dict], w2: dict) -> dict:
    is_closed = _is_closed()
    sym, days = live_days(base_dir, is_closed)
    days = mb.join_history(cache_days(base_dir), days, is_closed)[-KEEP_DAYS:]
    days = mb.contiguous_tail(days, is_closed)
    return mb.market_bias(days, symbol=sym, votes=votes,
                          event=_event(now, paths or {}, read_json),
                          w2_fire=_w2_fire(now, w2))
