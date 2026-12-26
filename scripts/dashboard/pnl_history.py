"""Cumulative P&L by trading session — the 損益走勢 charts.

``GET /pnl-history/<bot_id>`` and ``GET /pnl-history/fleet`` both answer a
list, oldest session first, one point per session that closed a trade::

    {"session": "2026-11-05",          # trading day = its night-open date
     "sim_cumulative": 12340,          # simulated, every closed trade
     "real_cumulative": 8800,          # real-order, classification == "real" ONLY
     "real_est_cumulative": 9100,      # real + "estimated" (the 實單累計 tile's rule)
     "sim_pnl": 1200, "real_pnl": 900, "real_est_pnl": 950,   # this session alone
     "trades": 4, "real": 2, "estimated": 1, "unreliable": 0, "missing": 0,
     "is_current": true}               # the session the page calls 本交易日

Trades come from ``session.json`` (``broker.trades``) — the same closed
trades every other P&L figure on the dashboard uses; ``decisions.csv`` is
the signal/event log and carries no per-trade P&L. The real classification
is ``real_pnl.classify``; real figures are net of fee and tax. ``real_cumulative`` counts ``real`` trades only:
an ``estimated`` trade substitutes the simulated price for a fill that was
never recorded, so it is reported beside the line, not on it.

Every point has ``trading_day``, the TAIFEX trading date the account book
uses for that session (Friday's night is Monday).
``/pnl-history/fleet`` adds, on a coordinator install, the account's own figures (``_overlay_portfolio_real``)::

     "acct_pnl": 830, "acct_cumulative": 4100,   # net of fee and tax
     "acct_gross": 900, "acct_trips": 1, "acct_estimated": 0, "acct_missing": 0

They use the book's rule (estimated trips count, a missing price does not), so
the last point equals 實單帳本's ``today`` and all-time net.

A trade belongs to the trading day it EXITED in, by the dashboard's own
boundary (``snapshot.trading_day_start``: the most recent night-session
open, 15:00 TPE, on the TAIFEX calendar).

``GET /api/pnl-market?symbol=&since=YYYY-MM-DD`` (``market_days``) answers
the index-futures price on the same axis: one candle per trading day,
labelled the same way, so a P&L point and the market move it rode share
one key. A trading day runs from its night open to the next one, so its
close is the day-session close (13:45) TAIFEX reports for it, and
``change`` is that close minus the previous trading day's close (``None``
when that day has no bars: a gap is not a one-day move).
"""
from __future__ import annotations

from datetime import date, datetime, timedelta

from scripts.dashboard import news_trend, real_pnl, snapshot

_KEYS = ("sim_pnl", "real_pnl", "real_est_pnl", "trades", "real",
         "estimated", "unreliable", "missing")


class _SessionOf:
    """exit_dt → session label, memoised (the calendar lookup is not free)."""

    def __init__(self):
        self._memo: dict[tuple, str] = {}

    def __call__(self, exit_dt) -> str | None:
        dt = snapshot.parse_tpe(exit_dt)
        if dt is None:
            return None
        return self.of(dt)

    def of(self, dt: datetime) -> str:
        """A TPE time (aware, or naive wall clock) → its trading-day label."""
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=snapshot.TZ_TPE)
        # Exits and bars are inside a session, so (date, before/after the
        # 15:00 open) decides the trading day; the lookup itself handles
        # weekends/holidays.
        key = (dt.date(), dt.hour >= 15)
        if key not in self._memo:
            self._memo[key] = snapshot.trading_day_start(dt).strftime("%Y-%m-%d")
        return self._memo[key]

    def previous(self, label: str) -> str | None:
        """The trading day before ``label``: the one still open a minute
        before ``label``'s own 15:00 night open."""
        try:
            d = date.fromisoformat(label)
        except ValueError:
            return None
        prev = self.of(datetime(d.year, d.month, d.day, 14, 59, tzinfo=snapshot.TZ_TPE))
        return prev if prev < label else None   # calendar fallback (midnight) answers itself


def _per_session(trades: list[dict], point_value: int, session_of) -> dict[str, dict]:
    out: dict[str, dict] = {}
    for t in trades:
        session = session_of(t.get("exit_dt"))
        if session is None:
            continue
        row = out.setdefault(session, dict.fromkeys(_KEYS, 0))
        row["trades"] += 1
        row["sim_pnl"] += snapshot._to_int(t.get("pnl"))
        c = real_pnl.classify(t, point_value)
        status = c["status"]
        if status in ("real", "estimated", "unreliable", "missing"):
            row[status] += 1
        if status in real_pnl.COUNTED:
            row["real_est_pnl"] += c["real_net"]
        if status == "real":
            row["real_pnl"] += c["real_net"]
    return out


def _cumulate(per: dict[str, dict], current: str) -> list[dict]:
    sim = real = real_est = 0
    points = []
    for session in sorted(per):
        row = per[session]
        sim += row["sim_pnl"]
        real += row["real_pnl"]
        real_est += row["real_est_pnl"]
        points.append({"session": session, "sim_cumulative": sim,
                       "real_cumulative": real, "real_est_cumulative": real_est,
                       **row, "is_current": session == current})
    return points


def _merge(into: dict[str, dict], per: dict[str, dict]) -> None:
    for session, row in per.items():
        acc = into.setdefault(session, dict.fromkeys(_KEYS, 0))
        for k in _KEYS:
            acc[k] += row[k]


def current_session(now: datetime) -> str:
    return snapshot.trading_day_start(now).strftime("%Y-%m-%d")


def _point_value(bot_dir: str) -> int:
    sess = snapshot.read_session(bot_dir)
    broker = sess.get("broker") if isinstance(sess.get("broker"), dict) else {}
    return snapshot._to_int(sess.get("point_value") or broker.get("point_value"), 1)


def _bot_sessions(now: datetime, bot_dir: str, session_of, book=None) -> dict[str, dict]:
    """Per-session rows from session.json, plus a stale sleeve's missing trades.

    A coordinator sleeve whose session.json missed an exit (#432) lacks
    the trades its portfolio_state.json counts. Those go on the current
    session's simulated figures under the same rule as the fleet row's
    ``pnl_today`` (``snapshot.book_catchup``); their real fills are unknown.
    """
    trades = snapshot._session_trades(bot_dir)
    per = _per_session(trades, _point_value(bot_dir), session_of)
    sess = snapshot.read_session(bot_dir)
    view = snapshot.session_sleeve_view(bot_dir, sess, book=book)
    missing, today = snapshot.book_catchup(
        view, trades, sess, snapshot.trading_day_start(now))
    if missing and today:
        row = per.setdefault(current_session(now), dict.fromkeys(_KEYS, 0))
        row["trades"] += missing[0]
        row["sim_pnl"] += missing[1]
    return per


def bot_history(now: datetime, bot_dir: str, session_of=None) -> list[dict]:
    session_of = session_of or _SessionOf()
    return _dated(_cumulate(_bot_sessions(now, bot_dir, session_of), current_session(now)))


def _dated(points: list[dict]) -> list[dict]:
    for p in points:
        p["trading_day"] = trading_day(p["session"])
    return points


def fleet_history(now: datetime, base_dir: str, *, include_retired: bool = False,
                  real_only: bool = False,
                  pid_alive_fn=snapshot.pid_alive) -> list[dict]:
    """Every bot's sessions summed. Retired bots (the page's 顯示已停用 toggle)
    are left out unless asked for, and ``real_only`` (the 只看實單 picker)
    drops paper bots, so the chart matches the fleet tiles. A bot with no
    mode (unreadable session.json) is kept, as on the page (maybeReal)."""
    session_of = _SessionOf()
    combined: dict[str, dict] = {}
    book = snapshot.BookCache()
    for bot_dir in snapshot.discover_bot_dirs(base_dir):
        try:
            if not include_retired or real_only:
                summary = snapshot.bot_summary(now, bot_dir,
                                               pid_alive_fn=pid_alive_fn,
                                               book=book)
                if not include_retired and not summary.get("active", True):
                    continue
                if real_only and summary.get("trading_mode") == "paper":
                    continue
            _merge(combined, _bot_sessions(now, bot_dir, session_of, book))
        except Exception:  # noqa: BLE001 — one broken bot must not blank the chart
            continue
    points = _cumulate(combined, current_session(now))
    return _dated(_overlay_portfolio_real(now, base_dir, points, session_of))


def trading_day(session: str) -> str:
    """A session label (its night-open date) → its TAIFEX trading date."""
    from scripts.dashboard import real_trips
    try:
        d = date.fromisoformat(session)
    except ValueError:
        return session
    return real_trips.taifex_trading_date(
        datetime(d.year, d.month, d.day, 15, 0, tzinfo=snapshot.TZ_TPE))


def _overlay_portfolio_real(now: datetime, base_dir: str, points: list[dict],
                            session_of) -> list[dict]:
    """When portfolio state exists, fleet real lines come from ``real_trips``.

    ``sim_*`` stays the sleeve-session sum. Each closed trip with
    ``gross_pnl`` is bucketed by ``_SessionOf`` on ``exit_time`` so the
    x-axis matches ``sim_*`` (Friday night stays on Friday's label).
    Estimated trips go on ``real_est_*`` only. ``acct_*`` is the same day by
    the account book's own rule. All of them are net of fee and tax.
    """
    try:
        from scripts.dashboard import real_book
        book = real_book.real_book(now, base_dir)
    except Exception:  # noqa: BLE001 — a missing book keeps the sleeve sum
        return points
    if not book.get("available"):
        return points
    acct_keys = ("acct_pnl", "acct_gross", "acct_trips", "acct_estimated", "acct_missing")
    per: dict[str, dict[str, float]] = {}
    for trip in book.get("trips") or []:
        session = session_of(trip.get("exit_time"))
        if session is None:
            continue
        row = per.setdefault(session, {"real_pnl": 0, "real_est_pnl": 0,
                                       **dict.fromkeys(acct_keys, 0)})
        if trip.get("gross_pnl") is None:
            row["acct_missing"] += 1
            continue
        pnl = round(trip.get("net_pnl") or 0)
        row["acct_trips"] += 1
        row["acct_gross"] += trip["gross_pnl"]
        row["acct_pnl"] += trip.get("net_pnl") or 0
        row["acct_estimated"] += 1 if trip.get("estimated") else 0
        row["real_est_pnl"] += pnl
        if not trip.get("estimated"):
            row["real_pnl"] += pnl
    by_session = {p["session"]: dict(p) for p in points}
    current = current_session(now)
    for session, row in per.items():
        if session not in by_session:
            blank = dict.fromkeys(_KEYS, 0)
            by_session[session] = {
                "session": session, "sim_cumulative": 0,
                "real_cumulative": 0, "real_est_cumulative": 0,
                **blank, "is_current": session == current,
            }
        by_session[session]["real_pnl"] = row["real_pnl"]
        by_session[session]["real_est_pnl"] = row["real_est_pnl"]
        by_session[session].update({k: row[k] for k in acct_keys})
    for session, point in by_session.items():
        if session not in per:
            point["real_pnl"] = 0
            point["real_est_pnl"] = 0
            point.update(dict.fromkeys(acct_keys, 0))
    rebuilt = []
    real = real_est = 0
    sim = 0
    acct = 0.0
    for session in sorted(by_session):
        point = by_session[session]
        sim += int(point.get("sim_pnl") or 0)
        real += int(point.get("real_pnl") or 0)
        real_est += int(point.get("real_est_pnl") or 0)
        point["sim_cumulative"] = sim
        point["real_cumulative"] = real
        point["real_est_cumulative"] = real_est
        acct += point["acct_pnl"]
        point["acct_cumulative"] = round(acct, 2)
        point["is_current"] = session == current
        rebuilt.append(point)
    return rebuilt


def market_days(now: datetime, file_list: list[tuple[str, str]], since: str) -> list[dict]:
    """One candle per trading day from ``since`` (the first P&L session) on.

    ``file_list`` is ``news_trend.symbol_files(...)[symbol]``: every bot's
    1-min CSVs for one symbol, read through ``news_trend``'s stat-keyed
    30-min buckets (the 情緒/籌碼 charts share them, so no extra parse).
    A bucket never straddles the 15:00 night open (``session_align``), so
    its start time decides its trading day. Files from the day before
    ``since`` are read too: the previous trading day's close sits there or
    in ``since``'s own day session, and the first ``change`` needs it.
    """
    try:
        first = date.fromisoformat(since)
    except ValueError:
        return []
    since_file = (first - timedelta(days=1)).strftime("%Y%m%d")
    session_of = _SessionOf()
    days: dict[str, list] = {}          # label → [first_t, last_t, open, high, low, close]
    for day, path in file_list:
        if day < since_file:
            continue
        for b, v in news_trend._file_buckets(path).items():
            label = session_of.of(news_trend._wall(b))
            cur = days.get(label)
            if cur is None:
                days[label] = list(v)
                continue
            if v[0] < cur[0]:
                cur[0], cur[2] = v[0], v[2]
            if v[1] >= cur[1]:
                cur[1], cur[5] = v[1], v[5]
            cur[3] = max(cur[3], v[3])
            cur[4] = min(cur[4], v[4])
    current = current_session(now)
    out = []
    for label in sorted(days):
        if label < since:
            continue
        _, _, o, h, lo, c = days[label]
        base = days.get(session_of.previous(label) or "")
        change = c - base[5] if base else None
        out.append({"session": label, "trading_day": trading_day(label), "open": o, "high": h, "low": lo, "close": c,
                    "change": change,
                    "change_pct": round(change * 100 / base[5], 2) if change is not None and base[5] else None,
                    "is_current": label == current})
    return out


def market(now: datetime, base_dir: str, symbol: str, since: str) -> dict:
    """``/api/pnl-market``: ``symbol`` when a bot has bars for it, else the
    index-futures symbol with the most days (``news_trend.pick_symbol``)."""
    files = news_trend.symbol_files(base_dir)
    sym = news_trend.pick_symbol(files, symbol)
    return {"symbol": sym, "days": market_days(now, files.get(sym, []), since) if sym else []}
