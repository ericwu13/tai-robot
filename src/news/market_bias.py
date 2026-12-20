"""大盤方向: an advisory read of the index-futures backdrop.

What the data allows (2026-12 check: TXF daily 2012-2026, the live 2026
``regime_history.csv``, W2/W3/W4 history): nothing here called the next
1-5 days better than chance. Not the moving averages, not the regime
classifier (its 2026 labels ran opposite to the next 5 days), and not the
W2/W3/W4 votes, which mostly repeat the move already made. The one thing
that held up is volatility: a big day tends to be followed by a big day.

So this keeps three answers apart and never blends them into one score:

* ``trend``   -- the slow backdrop (weeks): close vs MA60 and MA20 vs MA60.
  A description of where the market has been, not a forecast.
* ``risk``    -- size, not side: high ATR ratio, a wide last day, a
  high-severity calendar event now or next session, a recent W2 fire.
* ``context`` -- the W2/W3/W4 votes with weight 0: whether each agrees
  with the backdrop, nothing more.

Pure: no I/O and no clock. Nothing trades on it.
"""
from __future__ import annotations

from dataclasses import dataclass, replace
from datetime import date, datetime, timedelta

from src.strategy.indicators.atr import atr, true_range

# Session clock (TPE wall time, bar OPEN times; src.market_data.sessions).
_DAY_OPEN = 8 * 60 + 45
_DAY_CLOSE = 13 * 60 + 45
_NIGHT_OPEN = 15 * 60
_NIGHT_CLOSE = 5 * 60
_DAY_LAST_BAR = _DAY_CLOSE - 1          # the 13:44 1-min bar ends the day session

MA_FAST = 20
MA_SLOW = 60
ATR_PERIOD = 14
ATR_AVG = 20                # trailing ATR values averaged for the ratio (as the classifier)
VOL_HIGH = 1.3              # regime_classifier._classify_volatility "high"
WIDE_DAY = 1.5              # last day's true range vs the ATR before it
W2_FIRE_WINDOW_H = 4        # src.news.regime_vote: W2's edge lives ~4 h after a fire
MAX_MISSING = 2             # trading days a gap may lack before the series is cut there

_DIRS = ("trending-up", "trending-down")


def _weekend(d: date) -> bool:
    return d.weekday() >= 5


@dataclass
class DailyBar:
    day: str                # trading day YYYY-MM-DD (a night belongs to the next day session)
    open: float
    high: float
    low: float
    close: float
    complete: bool = True
    missing_before: int = 0  # open trading days with no bar between this day and the one before


# ── 1-min bars -> sessions -> trading days ───────────────────────────────

def session_key(dt: datetime) -> tuple[str, str] | None:
    """``(open_date, "DAY"|"NIGHT")`` for a naive TPE bar-open time, else None.

    The midnight-straddling night keeps its OPEN date (switch_logic rule).
    """
    m = dt.hour * 60 + dt.minute
    if _DAY_OPEN <= m < _DAY_CLOSE:
        return dt.date().isoformat(), "DAY"
    if m >= _NIGHT_OPEN:
        return dt.date().isoformat(), "NIGHT"
    if m < _NIGHT_CLOSE:
        return (dt.date() - timedelta(days=1)).isoformat(), "NIGHT"
    return None


def fold_sessions(bars) -> dict[tuple[str, str], list]:
    """``{(open_date, slot): [first_dt, last_dt, open, high, low, close]}``.

    ``bars`` yields ``(naive TPE datetime, open, high, low, close)``.
    """
    out: dict[tuple[str, str], list] = {}
    for dt, o, h, lo, c in bars:
        key = session_key(dt)
        if key is None:
            continue
        cur = out.get(key)
        if cur is None:
            out[key] = [dt, dt, o, h, lo, c]
            continue
        _extend(cur, [dt, dt, o, h, lo, c])
    return out


def _extend(cur: list, v: list) -> None:
    if v[0] < cur[0]:
        cur[0], cur[2] = v[0], v[2]
    if v[1] >= cur[1]:
        cur[1], cur[5] = v[1], v[5]
    cur[3] = max(cur[3], v[3])
    cur[4] = min(cur[4], v[4])


def merge_sessions(into: dict, add: dict) -> None:
    """Union of two fold_sessions results (bots on one symbol hold the same bars)."""
    for key, v in add.items():
        cur = into.get(key)
        if cur is None:
            into[key] = list(v)
        else:
            _extend(cur, v)


def next_open_day(d: date, is_closed=_weekend) -> date:
    nxt = d + timedelta(days=1)
    for _ in range(30):
        if not is_closed(nxt):
            return nxt
        nxt += timedelta(days=1)
    return nxt


def trading_days(sessions: dict[tuple[str, str], list], is_closed=_weekend) -> list[DailyBar]:
    """A night folds into its own next open day, and not into a later one.

    A later night replaces an orphan whose day never arrived, so two nights
    are never merged and the missing day stays a hole. Every day but the
    last is complete. The last is complete once its day session reached the
    13:44 bar; a night still waiting for its day session is that day in
    progress, labelled with the next open day.
    """
    order = sorted(sessions, key=lambda k: (k[0], k[1] == "NIGHT"))
    days: list[DailyBar] = []
    pending: tuple[str, list] | None = None
    for key in order:
        s = sessions[key]
        if key[1] == "NIGHT":
            target = next_open_day(date.fromisoformat(key[0]), is_closed).isoformat()
            pending = (target, list(s))
            continue
        agg = list(s)
        if pending is not None and pending[0] == key[0]:
            _extend(agg, pending[1])
        pending = None
        last = agg[1]
        days.append(DailyBar(key[0], agg[2], agg[3], agg[4], agg[5],
                             complete=last.hour * 60 + last.minute >= _DAY_LAST_BAR))
    if pending is not None:
        night = pending[1]
        days.append(DailyBar(pending[0], night[2], night[3], night[4], night[5],
                             complete=False))
    for d in days[:-1]:
        d.complete = True
    return days


def join_history(older: list[DailyBar], live: list[DailyBar],
                 is_closed=_weekend) -> list[DailyBar]:
    """Broker daily bars before the bots' first day.

    Cache stamp D is the night of D plus the next day session, so when
    live bars exist each cache bar is copied forward one trading day
    (``next_open_day``) before the compare. No live bars: broker keys
    unchanged. No gap check: ``contiguous_tail`` drops a stale cache.
    """
    if not live:
        return list(older)
    first = live[0].day
    kept: list[DailyBar] = []
    for d in older:
        shifted = next_open_day(date.fromisoformat(d.day), is_closed).isoformat()
        if shifted < first:
            kept.append(replace(d, day=shifted))
    return kept + list(live)


def contiguous_tail(days: list[DailyBar], is_closed=_weekend,
                    max_missing: int = MAX_MISSING) -> list[DailyBar]:
    """The newest run with no gap of more than ``max_missing`` open trading days.

    Bots that were down for a week leave a hole; a moving average or a
    true range across it describes a move nobody traded. Sets
    ``missing_before`` on copies (the caller's bars may be cached).
    """
    days = [replace(d) for d in days]
    start = 0
    for i in range(1, len(days)):
        a, b = date.fromisoformat(days[i - 1].day), date.fromisoformat(days[i].day)
        missing = 0
        d = a + timedelta(days=1)
        while d < b and missing <= max_missing:
            if not is_closed(d):
                missing += 1
            d += timedelta(days=1)
        days[i].missing_before = missing
        if missing > max_missing:
            start = i
    if days:
        days[start].missing_before = 0
    return days[start:]


# ── the three reads ──────────────────────────────────────────────────────

def _sma(xs: list[float], n: int) -> float:
    return sum(xs[-n:]) / n


def trend_read(days: list[DailyBar]) -> dict:
    """Close vs the slow MA. ``state``: up / down / mixed / unknown.

    With 60+ days: up when close > MA60 and MA20 > MA60, down when both are
    below, mixed otherwise. With 20-59 days only close vs MA20 is known
    (``basis`` says so). The last day may be in progress: its close is the
    latest price.
    """
    closes = [float(d.close) for d in days]
    n = len(closes)
    out = {"state": "unknown", "basis": "", "days": n, "close": closes[-1] if closes else None,
           "ma20": None, "ma60": None, "dist_pct": None}
    if n < MA_FAST:
        return out
    close = closes[-1]
    ma20 = _sma(closes, MA_FAST)
    out["ma20"] = round(ma20, 1)
    if n >= MA_SLOW:
        ma60 = _sma(closes, MA_SLOW)
        out.update(ma60=round(ma60, 1), basis="ma60",
                   dist_pct=round((close / ma60 - 1) * 100, 2))
        if close > ma60 and ma20 > ma60:
            out["state"] = "up"
        elif close < ma60 and ma20 < ma60:
            out["state"] = "down"
        else:
            out["state"] = "mixed"
    else:
        out.update(basis="ma20", dist_pct=round((close / ma20 - 1) * 100, 2),
                   state="up" if close > ma20 else "down" if close < ma20 else "mixed")
    return out


def _atr_ratio(highs, lows, closes) -> float | None:
    """Current ATR / mean of the trailing ``ATR_AVG`` ATRs (regime_classifier's rule)."""
    if len(highs) < ATR_PERIOD + 1 + ATR_AVG:
        return None
    trail = []
    for off in range(ATR_AVG):
        end = len(highs) - off
        v = atr(highs[:end], lows[:end], closes[:end], ATR_PERIOD)
        if v is not None:
            trail.append(v)
    cur = atr(highs, lows, closes, ATR_PERIOD)
    if cur is None or not trail:
        return None
    avg = sum(trail) / len(trail)
    return cur / avg if avg > 0 else None


def risk_read(days: list[DailyBar], *, event: dict | None = None,
              w2_fire: dict | None = None) -> dict:
    """``level``: high / normal / unknown, with the reasons.

    Volatility is measured on COMPLETE days only. ``event`` is
    ``{"name", "when": "now"|"next"}`` for a high-severity calendar event;
    ``w2_fire`` is ``{"age_min", "labels"}`` for a W2 fire within
    ``W2_FIRE_WINDOW_H``. Any reason makes the level high; with no reason
    and no volatility data the level is unknown.
    """
    done = [d for d in days if d.complete]
    highs = [d.high for d in done]
    lows = [d.low for d in done]
    closes = [d.close for d in done]
    reasons: list[dict] = []
    ratio = _atr_ratio(highs, lows, closes)
    if ratio is not None and ratio > VOL_HIGH:
        reasons.append({"code": "atr", "value": round(ratio, 2)})
    wide = None
    if len(done) >= ATR_PERIOD + 2 and not done[-1].missing_before:
        prior = atr(highs[:-1], lows[:-1], closes[:-1], ATR_PERIOD)
        tr = true_range(highs[-1], lows[-1], closes[-2])
        if prior:
            wide = tr / prior
            if wide >= WIDE_DAY:
                reasons.append({"code": "wide_day", "value": round(wide, 2),
                                "day": done[-1].day})
    if event:
        reasons.append({"code": "event", "name": str(event.get("name", "")),
                        "when": event.get("when", "now")})
    if w2_fire:
        reasons.append({"code": "w2_fire", "age_min": w2_fire.get("age_min"),
                        "labels": list(w2_fire.get("labels") or [])})
    if reasons:
        level = "high"
    elif ratio is None:
        level = "unknown"
    else:
        level = "normal"
    return {"level": level, "reasons": reasons,
            "atr_ratio": round(ratio, 2) if ratio is not None else None,
            "last_range_x": round(wide, 2) if wide is not None else None}


def context_read(votes: list[dict], trend_state: str) -> dict:
    """W2/W3/W4 votes that are live, and whether each agrees with the backdrop.

    ``votes`` are news_pulse vote rows (``source``, ``vote``, ``known``,
    ``stale``, ``failing``). Weight 0: shown, never counted into ``trend``.
    """
    side = {"up": "trending-up", "down": "trending-down"}.get(trend_state, "")
    rows = []
    for v in votes or []:
        vote = v.get("vote") or ""
        if vote not in _DIRS or not v.get("known") or v.get("stale") or v.get("failing"):
            continue
        rows.append({"source": v.get("source", ""), "vote": vote,
                     "agrees": (vote == side) if side else None})
    return {"votes": rows,
            "agree": sum(1 for r in rows if r["agrees"] is True),
            "disagree": sum(1 for r in rows if r["agrees"] is False)}


_SOURCES = ("W2", "W3", "W4")


def _vote_status(v: dict | None) -> str:
    """active | unknown | failing | stale | expired | no_vote, first match wins."""
    if v is None or not v.get("known"):
        return "unknown"
    if v.get("failing"):
        return "failing"
    if v.get("stale"):
        return "stale"
    if (v.get("vote") or "") in _DIRS:
        return "active"
    if v.get("vote_expired"):
        return "expired"
    return "no_vote"


def fused_read(votes: list[dict], price_state: str, event: dict | None = None) -> dict:
    """Advisory fused view: each live W2/W3/W4 vote counts once, no weights.

    Price up/down: label stays the price state; votes only qualify it.
    Price mixed: label follows the vote majority (tie = mixed).
    """
    rows: dict[str, dict] = {}
    for v in votes or []:
        rows.setdefault(v.get("source", ""), v)  # first row per source
    parts = []
    for src in _SOURCES:
        v = rows.get(src)
        status = _vote_status(v)
        parts.append({
            "source": src,
            "vote": (v.get("vote") or "") if v else "",
            "active": status == "active",
            "status": status,
        })
    up = sum(1 for p in parts if p["active"] and p["vote"] == "trending-up")
    down = sum(1 for p in parts if p["active"] and p["vote"] == "trending-down")
    label, qualifier = price_state, None
    if price_state in ("up", "down"):
        agree, oppose = (up, down) if price_state == "up" else (down, up)
        if agree > oppose:
            qualifier = "aligned"
        elif oppose > agree:
            qualifier = "divergent"
    elif price_state == "mixed":
        label = "up" if up > down else "down" if down > up else "mixed"
    else:
        label = "unknown"
    ev = (
        {"name": str(event.get("name", "")), "when": event.get("when", "now")}
        if event
        else None
    )
    return {
        "label": label,
        "qualifier": qualifier,
        "tally": {"up": up, "down": down, "active": up + down},
        "price_state": price_state,
        "parts": parts,
        "event": ev,
    }


def market_bias(days: list[DailyBar], *, symbol: str = "", votes: list[dict] | None = None,
                event: dict | None = None, w2_fire: dict | None = None) -> dict:
    trend = trend_read(days)
    last = days[-1] if days else None
    return {
        "available": bool(days),
        "symbol": symbol,
        "last_day": last.day if last else "",
        "in_progress": bool(last and not last.complete),
        "first_day": days[0].day if days else "",
        "trend": trend,
        "risk": risk_read(days, event=event, w2_fire=w2_fire),
        "context": context_read(votes or [], trend["state"]),
        "fused": fused_read(votes or [], trend["state"], event),
    }
