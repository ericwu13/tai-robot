"""新聞訊號 bot block of the 新聞訊號 view (``bot`` in ``GET /api/news/pulse``).

Read-only: the bot dirs whose strategy is ``NewsSignalStrategy`` (state, sim
result, and the ``CHECK`` rows the runner logs whether it traded or not), the
next check time, and W1's ``release_forecasts.jsonl``.
"""
from __future__ import annotations

import json
import os
import re
from datetime import datetime, timedelta, timezone

from scripts.dashboard import real_book, snapshot

STRATEGY = "NewsSignalStrategy"
FORECASTS_NAME = "release_forecasts.jsonl"     # calendar_bridge.FORECASTS_FILENAME
CHECKS_SHOWN = 8
FORECASTS_SHOWN = 8
FORECAST_DAYS = 4
DECISIONS_READ = 200

_TZ_TPE = timezone(timedelta(hours=8))
_CHECK_RE = re.compile(r"move=([+-]\d+) need=(\d+) (\w+)")


def checks(bot_dir: str) -> list[dict]:
    """Newest first, one per bar (a reconnect replays bars)."""
    rows = {}
    for r in snapshot.read_decisions(bot_dir, DECISIONS_READ):
        m = _CHECK_RE.search(r["reason"]) if r["action"] == "CHECK" else None
        if m:
            bar = snapshot.parse_tpe(r["bar_dt"])          # 1-min bar OPEN; decided at its close
            at = (bar + timedelta(minutes=1)).strftime("%Y-%m-%d %H:%M") if bar else r["bar_dt"]
            rows[r["bar_dt"]] = {"at": at, "slot": r["tag"], "move": int(m[1]),
                                 "need": int(m[2]), "result": m[3]}
    return [rows[k] for k in sorted(rows, reverse=True)][:CHECKS_SHOWN]


def forecasts(now: datetime, paths: dict, read_lines) -> list[dict]:
    """Upcoming releases, latest recorded forecast of each, soonest first."""
    beside = paths.get("events_path") or paths.get("signal_path") or paths.get("regime_vote_path")
    if not beside:
        return []
    lines = read_lines(os.path.join(os.path.dirname(beside), FORECASTS_NAME)) or []
    latest = {}
    for line in lines:
        try:
            r = json.loads(line)
            at = datetime.fromisoformat(r["release_at"])
            if now < at <= now + timedelta(days=FORECAST_DAYS) and r["impact"] in ("High", "Medium"):
                latest[(at, str(r["title"]))] = r
        except (ValueError, KeyError, TypeError):
            continue
    return [{"at": at.astimezone(_TZ_TPE).strftime("%Y-%m-%d %H:%M"), "title": title[:120],
             "high": r["impact"] == "High", "forecast": str(r.get("forecast") or ""),
             "previous": str(r.get("previous") or "")}
            for (at, title), r in sorted(latest.items(), key=lambda x: x[0])][:FORECASTS_SHOWN]


def _next_check(now: datetime) -> str:
    from src.market_data.holidays import is_taifex_holiday
    from src.strategy.examples.news_signal import next_check
    return next_check(now, is_taifex_holiday).strftime("%Y-%m-%d %H:%M")


def bot_dirs(base_dir: str) -> list[str]:
    """Dirs running the strategy. A sleeve has no session.json before its first
    trade, so the coordinator's book is asked too."""
    from src.strategy.examples.news_signal import NewsSignalStrategy
    if not base_dir:
        return []
    _status, _path, state = real_book.find_state(base_dir)
    booked = {os.path.normcase(os.path.abspath(d)) for d, _sid, name in
              (real_book._sleeve_dirs(base_dir, state) if state else [])
              if name == NewsSignalStrategy.display_name}
    return [d for d in snapshot.discover_bot_dirs(base_dir)
            if snapshot.read_session(d).get("strategy_state_class") == STRATEGY
            or os.path.normcase(os.path.abspath(d)) in booked]


def panel(now: datetime, base_dir: str, paths: dict, read_lines, *,
          pid_alive_fn=snapshot.pid_alive) -> dict:
    bots = []
    for d in bot_dirs(base_dir):
        s = snapshot.bot_summary(now, d, pid_alive_fn=pid_alive_fn)
        bots.append({
            **{k: s[k] for k in ("id", "bot_name", "state", "trading_mode", "trades", "win_rate", "pnl_total",
                                 "last_bar_dt", "position")},
            "points": round(s["pnl_total"] / s["point_value"]) if s["point_value"] else 0,
            "checks": checks(d)})
    return {"bots": bots, "next_check": _next_check(now), "forecasts": forecasts(now, paths, read_lines)}
