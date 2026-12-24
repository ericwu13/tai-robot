"""W2 cross-market monitor bridge — the primary fast trigger (stdlib only).

Standalone stand-in for the n8n W2 workflow (docs/news_framework_n8n_setup.md §3).
Polls global equity proxies (Yahoo v8 chart API, keyless) and, when the
semiconductor complex moves hard, writes a circuit-breaker signal for the bot
and posts a Discord alert.

Two symbol tiers (see ``SYMBOLS``):

- ``"signal"`` — US semis + Nasdaq proxies whose moves historically lead
  TAIEX.  A DOWNSIDE breach may write ``risk_off``, but only with the vote
  quorum behind it (below); an UPSIDE breach is a Discord alert only.
- ``"alert"``  — wider context (EU semis/indices, JP/KR/HK/CN indices,
  Nasdaq futures).  Discord alert only in BOTH directions; these symbols
  NEVER write signal.json on their own.  They exist to give the human a
  heads-up during hours when the signal-tier markets are closed — and they
  still carry vote thresholds, so they count toward the quorum.

Quorum gate on ``risk_off`` (the single-symbol veto):
  A lone signal-tier downside breach is NOT enough to flatten the book.
  ``risk_off`` is written only when ``_vote_direction`` also returns
  "trending-down" — i.e. at least VOTE_MIN_SYMBOLS fresh symbols breach
  their vote thresholds down and none breaches up.  A single-symbol breach
  (or one contradicted by an up-breach elsewhere) posts the Discord alert
  and nothing else.  ASML.AS in particular was a 20%-win single trigger,
  which is why it now sits in the alert tier: it votes, it does not fire.

Safety asymmetry (deliberate, mirrors the design doc):
- DOWNSIDE breach (signal tier + quorum) -> writes `risk_off` automatically
  (bounded cost if wrong).
- UPSIDE breach (any tier)      -> Discord alert only. Entering a position
  always requires the human: run `--force-fire deploy_long` (or deploy_short)
  yourself, or activate the W5 manual-tap webhook (n8n/W5_manual_tap.json)
  and tap the Discord link.

Session hand-offs are handled by the quote-freshness guard: a closed
market's last print ages past ``max_age`` and drops out of every
decision, so one symbol table covers Tokyo/Seoul, Frankfurt/Amsterdam
and New York without any per-symbol clock table.  ``max_age`` alone is
not enough — Yahoo sometimes keeps advancing ``regularMarketTime`` on a
closed market (issue #137, ``^TWII`` on a Sunday restamped Friday's
close).  Two *independent* extra rejects (not aliases of each other):

- period: stamp outside ``currentTradingPeriod.regular``
  ``[start, end + PERIOD_END_GRACE_SEC]`` (1 h — ``^N225`` closing
  auction is ~15 min after 14:30).  Waived only when the last bar
  exists *and* the stamp is within the tape bound of that bar, so a
  rolled-forward period (Yahoo publishes tomorrow's session before
  the next open) does not drop a just-printed close.
- tape: stamp more than ``BAR_WIDTH_SEC + max_age`` ahead of
  ``timestamp[-1]``.  A 5 h-after-last-bar ``^KS11`` official-close
  restamp is a closed session and is **not** a quorum member.

Yahoo also rolls the period forward on a weekday holiday while
leaving Friday's bars in place — only the tape rule rejects that
shape.  Missing period and/or bars fall back to whichever rule
remains plus ``max_age``, and log which fallback applied.  The
allowance is PER SYMBOL (``max_age``), because Yahoo is real-time
only for US cash — it publishes CME futures ~10 min and
Asian/European quotes ~15-20 min delayed.  A single 10-minute guard
silently discarded a live KOSPI -4% print and every NQ=F quote ever.

Usage:
    # one check (log, quotes and history always; signal.json only when a threshold fires)
    python crossmarket_monitor.py --signal-out C:/n8n-bridge/signal.json --once

    # run continuously every 120s (active 08:00-05:00 TPE, idle 05:00-08:00)
    python crossmarket_monitor.py --signal-out C:/n8n-bridge/signal.json --loop 120

    # end-to-end pipeline test: force a signal right now (fresh UUID/stamp)
    python crossmarket_monitor.py --signal-out C:/n8n-bridge/signal.json --force-fire risk_off

    # optional Discord alerts
    set NEWS_DISCORD_WEBHOOK=https://discord.com/api/webhooks/...   (or --discord-webhook)

Liveness: every pass appends ONE line to ``<signal dir>/monitor.log`` (override
with ``--log-file``) and stamps ``last_check``/``last_result`` into
monitor_state.json, so "is the bridge still running?" is answerable from disk
without waiting for an alert that may never be due::

    2026-08-06 15:02:03 TPE | fresh 2/11 (^N225 -0.99%, ^KS11 -4.81%) | fired: alert-down | vote: -

Display numbers: every pass also appends ``crossmarket_history_YYYYMM.jsonl``
(research) and writes ``<signal dir>/crossmarket_quotes.json``
(per-symbol price/% vs thresholds, freshness, quorum, last fire) for the
dashboard ticker strip.  Display-only, separate from monitor_state.json
(dedup keys) and never raises; nothing reads it back into a decision.
Each pass is also logged to ``<signal dir>/runs/W2.jsonl`` (``--force-fire``
to ``runs/W5.jsonl``) via ``src/news/bridge_runs.py``.
"""
from __future__ import annotations

import argparse
import json
import os
import sys
import time
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

_TZ_TAIPEI = timezone(timedelta(hours=8))

# Per-symbol config.
#   tier    — "signal" (downside may auto-write risk_off) | "alert" (Discord only)
#   down/up — intraday-move % thresholds vs previous close
#   vote    — (down, up) thresholds for the regime vote (looser: a vote only
#             accelerates regime confirmation, it never flattens the book)
#   max_age — freshness allowance in seconds, matched to that feed's latency:
#               600  US cash equities/ETFs — Yahoo serves these real-time
#               900  CME futures — ~10 min delayed (NQ=F arrived at 603 s and
#                    604 s in two live runs while Globex was trading: a 600 s
#                    guard is chronically ~3 s too tight and drops it always)
#               1500 Asian/European cash — ~15-20 min delayed (^KS11 arrived
#                    at 1208 s while KOSPI was open and -4.07%)
#             Too tight and the symbol is dead weight; these values still
#             reject a CLOSED market, whose last print keeps ageing past the
#             window a few minutes later.  Falls back to QUOTE_MAX_AGE_SEC.
SYMBOLS = {
    # ── signal tier ───────────────────────────────────────────────────
    "SOXX":      {"tier": "signal", "down": -2.5, "up": 2.5, "vote": (-2.5, 2.5),
                  "max_age": 600,
                  "desc": "SOX proxy ETF — closest TAIEX correlate"},
    "TSM":       {"tier": "signal", "down": -3.5, "up": 3.5, "vote": (-2.0, 2.0),
                  "max_age": 600, "desc": "TSMC ADR"},
    "QQQ":       {"tier": "signal", "down": -2.0, "up": 2.0, "vote": (-2.0, 2.0),
                  "max_age": 600, "desc": "Nasdaq proxy"},
    # ── alert tier (never writes signal.json) ─────────────────────────
    # ASML.AS was signal tier until the fire review: 20% win rate as a
    # lone trigger.  It keeps its vote thresholds (it still counts toward
    # the quorum) but can no longer fire risk_off by itself.
    "ASML.AS":   {"tier": "alert", "down": -3.0, "up": 3.0, "vote": (-3.0, 3.0),
                  "max_age": 1500,
                  "desc": "European semi bellwether (Euronext 15:00-23:30 TPE, delayed)"},
    "^STOXX50E": {"tier": "alert", "down": -2.0, "up": 2.0, "vote": (-2.0, 2.0),
                  "max_age": 1500, "desc": "Euro Stoxx 50 (delayed feed)"},
    "NQ=F":      {"tier": "alert", "down": -1.5, "up": 1.5, "vote": (-1.5, 1.5),
                  "max_age": 900,
                  "desc": "Nasdaq futures (near 24h, CME 10-min delayed on Yahoo)"},
    "^N225":     {"tier": "alert", "down": -2.0, "up": 2.0, "vote": (-2.0, 2.0),
                  "max_age": 1500, "desc": "Nikkei 225 (delayed feed)"},
    "^KS11":     {"tier": "alert", "down": -2.0, "up": 2.0, "vote": (-2.0, 2.0),
                  "max_age": 1500, "desc": "KOSPI (delayed feed)"},
    "^HSI":      {"tier": "alert", "down": -1.5, "up": 1.5, "vote": (-1.5, 1.5),
                  "max_age": 1500, "desc": "Hang Seng (HK 09:30-16:00 TPE, delayed feed)"},
    "^TWII":     {"tier": "alert", "down": -1.5, "up": 1.5, "vote": (-1.5, 1.5),
                  "max_age": 1500, "desc": "TAIEX (09:00-13:30 TPE)"},
    "000001.SS": {"tier": "alert", "down": -1.5, "up": 1.5, "vote": (-1.5, 1.5),
                  "max_age": 1500, "desc": "Shanghai Composite (09:30-15:00 TPE, delayed feed)"},
}

# Per-symbol regime-vote thresholds, derived from the one table above.
VOTE_THRESHOLDS = {sym: cfg["vote"] for sym, cfg in SYMBOLS.items()}

# A vote fires when at least this many FRESH symbols breach their vote
# threshold in one direction and none breaches the other way.
VOTE_MIN_SYMBOLS = 2

QUOTE_MAX_AGE_SEC = 600    # default allowance for symbols with no max_age
# 1-min chart bars are labeled by their OPEN.  Adding this reaches the
# bar's close before comparing a print stamp to the tape.
BAR_WIDTH_SEC = 60
# Closing-auction window after currentTradingPeriod.regular.end.
# ^N225 stamps ~15 min after 14:30; 1 h covers that without accepting
# a multi-hour official-close restamp.  Independent of the tape bound.
# Only consulted when last_bar_time is missing — with bars present the
# tape rule (and its period waiver) decides, so tuning this constant
# has no effect on that path.
PERIOD_END_GRACE_SEC = 3600
# TPE hours.  The day window runs to 15:00 (not 14:00) so the Korea/Japan
# closing prints — 14:30-14:50 TPE, routinely the sharpest move of their
# session — are still fresh when the Taiwan night session opens at 15:00.
DAY_START, DAY_END = 8, 15        # Taiwan day session coverage
NIGHT_START, NIGHT_END = 15, 5    # night session coverage (contiguous with DAY_END)

# Liveness log — one line per pass, so "is the bridge even running?" is
# answerable from disk without a Discord alert having fired.
LOG_NAME = "monitor.log"
LOG_MAX_BYTES = 1_000_000
LOG_KEEP_LINES = 2000

# Display-only numbers for the dashboard ticker strip, beside signal.json.
# Deliberately NOT inside monitor_state.json: that file holds the dedup
# keys, and a failed save there re-fires risk_off.  Nothing reads this
# file back into a decision.
QUOTES_NAME = "crossmarket_quotes.json"
HISTORY_STEM = "crossmarket_history"      # + _YYYYMM.jsonl, never trimmed
QUOTES_VERSION = 1
REPLACE_RETRIES = 3
REPLACE_RETRY_SEC = 0.2

# Reference-close cross-check (see ``verify_prev_close``).  Yahoo's
# ``chartPreviousClose`` is trusted blindly otherwise; on 2026-11-17 it
# served FRIDAY's ^TWII close on a Tuesday (Monday 11/16 missing), so a
# ~-2.5% day printed as -8.39%.  Only quotes moving at least
# PREV_CHECK_MIN_PCT are checked (below every alert/vote threshold), so
# a quiet pass makes no extra request.
PREV_CHECK_MIN_PCT = 1.0
# chartPreviousClose vs the daily chart's last prior close: above this
# the daily close wins (the 1-min chart's reference is the stale one).
PREV_CHECK_TOL_PCT = 0.5
# Exchange calendar per symbol (``holidays`` financial calendars) so a
# real exchange holiday is not read as a missing session.  A symbol not
# listed here (NQ=F trades through most holidays), or a host whose
# ``holidays`` lacks its market (XTAI needs 0.103+), is never rejected
# for a gap: master behaviour.
PREV_CHECK_CALENDAR = {
    "SOXX": "XNYS", "TSM": "XNYS", "QQQ": "XNYS",
    "ASML.AS": "XECB", "^STOXX50E": "XECB",
    "^N225": "XJPX", "^KS11": "XKRX", "^HSI": "XHKG",
    "^TWII": "XTAI", "000001.SS": "XSHG",
}

_UA = {"User-Agent": "Mozilla/5.0 (tai-robot news bridge)", "Connection": "close"}


def _int_or_none(value) -> int | None:
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _session_fields(result: dict) -> dict:
    """Pull regular-period bounds and last 1-min bar out of a Yahoo chart."""
    try:
        meta = result.get("meta") or {}
        regular = ((meta.get("currentTradingPeriod") or {}).get("regular")
                   or {})
        timestamps = result.get("timestamp") or []
        last_bar = _int_or_none(timestamps[-1]) if timestamps else None
        return {
            "period_start": _int_or_none(regular.get("start")),
            "period_end": _int_or_none(regular.get("end")),
            "last_bar_time": last_bar,
        }
    except (TypeError, AttributeError, IndexError):
        return {"period_start": None, "period_end": None, "last_bar_time": None}


def _gmtoffset(meta: dict) -> int:
    """Exchange UTC offset in seconds (0 when Yahoo omits it)."""
    off = _int_or_none(meta.get("gmtoffset"))
    if off is None:
        regular = ((meta.get("currentTradingPeriod") or {}).get("regular")
                   or {})
        off = _int_or_none(regular.get("gmtoffset"))
    return off or 0


def parse_chart_quote(result: dict) -> dict:
    """Turn one Yahoo v8 ``chart.result[]`` item into a quote dict.

    Always exposes ``period_start`` / ``period_end`` / ``last_bar_time``
    (None when the payload omitted them) so the session-stamp guard can
    tell "Yahoo said nothing" from "the caller never parsed a chart".
    """
    meta = result["meta"]
    price = float(meta["regularMarketPrice"])
    prev = float(meta.get("chartPreviousClose") or meta.get("previousClose"))
    qtime = int(meta["regularMarketTime"])
    quote = {
        "price": price,
        "prev_close": prev,
        "pct": (price - prev) / prev * 100.0,
        "quote_time": qtime,
        "gmtoffset": _gmtoffset(meta),
    }
    quote.update(_session_fields(result))
    return quote


def _tape_limit_sec(max_age: float) -> float:
    """How far a stamp may lead ``timestamp[-1]`` (bar close + feed delay)."""
    return BAR_WIDTH_SEC + float(max_age)


def _session_fallback_note(quote: dict) -> str | None:
    """Which session field(s) were missing when we fell back to max_age."""
    has_period = (quote.get("period_start") is not None
                  and quote.get("period_end") is not None)
    has_tape = quote.get("last_bar_time") is not None
    if has_period and has_tape:
        return None
    if not has_period and not has_tape:
        return "session metadata missing — freshness by max_age only"
    if not has_period:
        return "period missing — tape + max_age only"
    return "last bar missing — period + max_age only"


def session_stale_reason(quote: dict,
                         *,
                         now: float | None = None,
                         max_age: float = QUOTE_MAX_AGE_SEC) -> str | None:
    """Additional reject when Yahoo's stamp does not belong to this session.

    Returns a rule-specific per-symbol print suffix, or None if the stamp
    is acceptable.  Does **not** replace ``max_age``.  ``now`` is accepted
    so callers can freeze the clock; the rules themselves compare the
    payload fields to each other.

    A stamp outside ``currentTradingPeriod.regular`` is waived when the
    last bar exists and the stamp is within the tape bound of that bar
    (``NQ=F`` Globex / a period Yahoo has already rolled to the next
    session).  The tape rule is *not* waived — it is what rejects a
    weekday-holiday restamp sitting inside today's rolled period.
    """
    del now  # rules are field-vs-field; age vs wall clock is the caller's
    stamp = float(quote["quote_time"])
    start = quote.get("period_start")
    end = quote.get("period_end")
    last_bar = quote.get("last_bar_time")
    tape_limit = _tape_limit_sec(max_age)

    tape_bad = (
        last_bar is not None
        and stamp > float(last_bar) + tape_limit
    )
    period_bad = (
        start is not None and end is not None
        and not (float(start) <= stamp <= float(end) + PERIOD_END_GRACE_SEC)
    )
    if period_bad and last_bar is not None and not tape_bad:
        period_bad = False
    if tape_bad:
        ahead = int(stamp - float(last_bar))
        return f"STALE — stamp ahead of last bar by {ahead}s"
    if period_bad:
        return "STALE — stamp outside trading period"
    return None


def _local_date(ts: float, gmtoffset: int):
    return datetime.fromtimestamp(float(ts) + gmtoffset, timezone.utc).date()


def parse_daily_closes(result: dict) -> list[tuple]:
    """``[(exchange-local date, close), ...]`` from a 1d-interval chart."""
    off = _gmtoffset(result.get("meta") or {})
    stamps = result.get("timestamp") or []
    try:
        closes = result["indicators"]["quote"][0].get("close") or []
    except (KeyError, IndexError, TypeError, AttributeError):
        return []
    out = []
    for ts, close in zip(stamps, closes):
        if ts is None or close is None:
            continue
        out.append((_local_date(ts, off), float(close)))
    return sorted(out)


def fetch_daily_closes(symbol: str) -> list[tuple] | None:
    """Daily closes for the last ~2 weeks, or None on any failure."""
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?interval=1d&range=10d")
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.load(resp)
        return parse_daily_closes(data["chart"]["result"][0])
    except Exception as e:                                    # noqa: BLE001
        print(f"  [{symbol}] daily-close check unavailable: "
              f"{type(e).__name__}: {e}")
        return None


def _weekdays_between(earlier, later) -> list:
    """Mon-Fri dates strictly between two dates."""
    out, day = [], earlier + timedelta(days=1)
    while day < later:
        if day.weekday() < 5:
            out.append(day)
        day += timedelta(days=1)
    return out


def exchange_holidays(symbol: str, years) -> set | None:
    """Holidays of *symbol*'s exchange, or None when it has no calendar."""
    market = PREV_CHECK_CALENDAR.get(symbol)
    if not market:
        return None
    try:
        import holidays as _hol                                # noqa: PLC0415
        return set(_hol.financial_holidays(market, years=sorted(set(years))))
    except Exception:                                         # noqa: BLE001
        return None


def verify_prev_close(quote: dict, daily: list[tuple] | None,
                      symbol: str = "") -> dict:
    """Cross-check ``quote["prev_close"]`` against the daily chart.

    - daily chart unavailable / no prior bar: quote unchanged (fail-open,
      today's behaviour), ``prev_note`` says it was not verified.
    - a weekday between the last prior daily close and today that is
      not a holiday on the symbol's exchange (``PREV_CHECK_CALENDAR``):
      a session is missing from Yahoo's series, so neither close can be
      trusted -> ``prev_reject`` (the caller drops the symbol from every
      decision, like a stale stamp).  A symbol with no calendar is never
      rejected for a gap (fail-open, master behaviour); an unlisted
      closure (typhoon day) still rejects, but only on a move of at
      least PREV_CHECK_MIN_PCT.
    - otherwise, when the two closes differ by > PREV_CHECK_TOL_PCT the
      daily close replaces ``prev_close`` and ``pct`` is recomputed.
    """
    if not daily:
        quote["prev_note"] = "prev close unverified"
        return quote
    session = _local_date(quote["quote_time"], quote.get("gmtoffset") or 0)
    prior = [(d, c) for d, c in daily if d < session and c]
    if not prior:
        quote["prev_note"] = "prev close unverified"
        return quote
    prev_date, daily_prev = prior[-1]
    gap = _weekdays_between(prev_date, session)
    if gap:
        closed = exchange_holidays(symbol, {d.year for d in gap})
        missing = [] if closed is None else [d for d in gap if d not in closed]
        if missing:
            quote["prev_reject"] = (
                f"SUSPECT prev close — last daily close is {prev_date} "
                f"({len(missing)} trading day(s) missing before {session}: "
                f"{', '.join(str(d) for d in missing)})")
            return quote
    chart_prev = quote["prev_close"]
    if abs(daily_prev / chart_prev - 1.0) * 100.0 > PREV_CHECK_TOL_PCT:
        quote["prev_note"] = (f"prev close {chart_prev:.2f} -> daily "
                              f"{daily_prev:.2f} ({prev_date})")
        quote["prev_close"] = daily_prev
        quote["pct"] = (quote["price"] - daily_prev) / daily_prev * 100.0
    return quote


def fetch_quote(symbol: str) -> dict | None:
    """Return {price, prev_close, pct, quote_time, session fields} or None.

    A quote moving >= PREV_CHECK_MIN_PCT has its reference close
    cross-checked against the daily chart (``verify_prev_close``).
    """
    url = (f"https://query1.finance.yahoo.com/v8/finance/chart/{symbol}"
           f"?interval=1m&range=1d")
    try:
        req = urllib.request.Request(url, headers=_UA)
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.load(resp)
        q = parse_chart_quote(data["chart"]["result"][0])
    except Exception as e:                                    # noqa: BLE001
        print(f"  [{symbol}] fetch failed: {type(e).__name__}: {e}")
        return None
    if abs(q["pct"]) >= PREV_CHECK_MIN_PCT:
        q = verify_prev_close(q, fetch_daily_closes(symbol), symbol)
    return q


def write_signal(path: str, action: str, reason: str, source: str,
                 direction: str = "") -> str:
    """Write one signal. *direction* ("bearish"/"bullish") tells a bot
    running ``news.suppress_scope=conflicting_leg`` which leg the shock
    threatens; omitted (manual taps) the bot gates both legs."""
    sid = str(uuid.uuid4())
    payload = {
        "version": 1,
        "signal_id": sid,
        "issued_at": datetime.now(_TZ_TAIPEI).isoformat(timespec="seconds"),
        "action": action,
        "severity": "high",
        "source": source,
        "reason": reason,
    }
    if direction:
        payload["direction"] = direction
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(out) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, indent=2, ensure_ascii=False)
    os.replace(tmp, out)
    print(f"  SIGNAL WRITTEN: {action} ({sid[:8]}...) -> {out}")
    return sid


def post_discord(webhook: str | None, msg: str) -> None:
    if not webhook:
        return
    try:
        body = json.dumps({"content": msg}).encode("utf-8")
        req = urllib.request.Request(
            webhook, data=body,
            headers={**_UA, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
        print("  discord alert sent")
    except Exception as e:                                    # noqa: BLE001
        print(f"  discord post failed: {type(e).__name__}: {e}")


def log_path_for(args) -> Path:
    """The liveness log path — ``--log-file`` or ``<signal dir>/monitor.log``.

    Defaulting off --signal-out means the deployed n8n command starts
    logging on its next tick with no edit to the workflow.
    """
    explicit = getattr(args, "log_file", None)
    return Path(explicit) if explicit else Path(args.signal_out).parent / LOG_NAME


def append_log(path: str | os.PathLike, line: str) -> None:
    """Append one liveness line, self-trimming.  Never raises: a monitoring
    pass that completed must not be reported as failed because the log
    write did."""
    try:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if out.stat().st_size > LOG_MAX_BYTES:
            with open(out, encoding="utf-8") as f:
                kept = f.readlines()[-LOG_KEEP_LINES:]
            tmp = str(out) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(kept)
            os.replace(tmp, out)
            print(f"  log trimmed to last {LOG_KEEP_LINES} lines")
    except Exception as e:                                    # noqa: BLE001
        print(f"  log write failed: {type(e).__name__}: {e}")


def load_state(path: Path) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def save_state(path: Path, state: dict) -> None:
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f)
    os.replace(tmp, path)


def night_session_key(now: datetime) -> str:
    """Return the NIGHT session key this vote targets.

    Time windows (all TPE):
      00:00-04:59  → yesterday|NIGHT  (inside the night that opened yesterday 15:00)
      05:00-14:59  → today|NIGHT      (the upcoming night opening today 15:00)
      15:00-23:59  → today|NIGHT      (the night currently in progress)

    The boundary is 05:00 (NIGHT_END), NOT 15:00 — a vote written during
    the morning/day session must target tonight's classification, not last
    night's (which was already classified at ~04:58).
    """
    if now.hour >= NIGHT_END:
        return f"{now.strftime('%Y-%m-%d')}|NIGHT"
    return f"{(now - timedelta(days=1)).strftime('%Y-%m-%d')}|NIGHT"


def _get_write_regime_vote():
    """Import write_regime_vote straight from the module file (scripts/ is
    not a package and src/news/__init__ pulls a wider dep chain)."""
    import importlib.util
    mod_path = Path(__file__).resolve().parents[2] / "src" / "news" / "regime_vote.py"
    spec = importlib.util.spec_from_file_location("regime_vote", mod_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.write_regime_vote


def in_active_window(now: datetime) -> bool:
    """True during the Taiwan day session (08:00-15:00) or the night
    session (15:00-05:00 TPE) — contiguous, so effectively 08:00-05:00
    with a 05:00-08:00 idle gap.  Loop mode only — ``--once`` is ungated."""
    if DAY_START <= now.hour < DAY_END:
        return True
    return now.hour >= NIGHT_START or now.hour < NIGHT_END


def _collect_quotes(args, records: dict | None = None) -> tuple[
        dict[str, dict], dict[str, list[str]], list[str], int, list[str]]:
    """Fetch every symbol once.

    Returns ``(fresh_quotes, breaches, details, fetch_failures,
    session_rejects)`` where *breaches* maps ``"<tier>_<direction>"`` to
    the human-readable breach lines, *fetch_failures* counts symbols
    whose fetch returned nothing, and *session_rejects* lists symbols
    the period/tape guard dropped (so ``monitor.log`` can show them) —
    including a quote whose reference close ``verify_prev_close``
    rejected (``SUSPECT prev close`` in its stale reason).

    *records*, when given, is filled with one display row per symbol —
    stale and failed ones included — for the ``crossmarket_quotes.json``
    sidecar.  It never changes what the pass decides.
    """
    fresh: dict[str, dict] = {}
    breaches: dict[str, list[str]] = {
        "signal_down": [], "signal_up": [], "alert_down": [], "alert_up": []}
    details: list[str] = []
    fetch_failures = 0
    session_rejects: list[str] = []

    for sym, cfg in SYMBOLS.items():
        down_th, up_th = cfg["down"], cfg["up"]
        vote_down, vote_up = cfg["vote"]
        if args.min_move is not None:
            down_th, up_th = -args.min_move, args.min_move
            vote_down, vote_up = -args.min_move, args.min_move
        row = {"tier": cfg["tier"], "price": None, "prev_close": None,
               "pct": None, "quote_time": None, "age_s": None,
               "fresh": False, "stale_reason": "fetch_failed",
               "down": down_th, "up": up_th,
               "vote_down": vote_down, "vote_up": vote_up}
        if records is not None:
            records[sym] = row
        q = fetch_quote(sym)
        if q is None:
            fetch_failures += 1
            continue
        now = time.time()
        age = now - q["quote_time"]
        max_age = cfg.get("max_age", QUOTE_MAX_AGE_SEC)
        # A reference close that failed verify_prev_close is rejected
        # even under --ignore-freshness: it is not a freshness question.
        session_reason = q.get("prev_reject") or (
            None if args.ignore_freshness
            else session_stale_reason(q, now=now, max_age=max_age))
        age_stale = age > max_age and not args.ignore_freshness
        stale = bool(session_reason) or age_stale
        fallback = (
            None if args.ignore_freshness or stale
            else _session_fallback_note(q))
        if session_reason:
            extra = f", {session_reason}"
            session_rejects.append(sym)
        elif age_stale:
            extra = f", STALE > {max_age}s allowance — ignored"
        elif fallback:
            extra = f", {fallback}"
        else:
            extra = ""
        if q.get("prev_note"):
            extra += f", {q['prev_note']}"
        print(f"  [{sym}] {q['pct']:+.2f}% (px {q['price']:.2f} vs pc "
              f"{q['prev_close']:.2f}, quote age {age:.0f}s{extra})")
        row.update(price=q["price"], prev_close=q["prev_close"], pct=q["pct"],
                   quote_time=int(q["quote_time"]), age_s=int(age),
                   fresh=not stale,
                   stale_reason=(session_reason
                                 or (f"STALE > {max_age}s allowance" if age_stale
                                     else None)))
        if stale:
            continue
        fresh[sym] = q
        details.append(f"{sym} {q['pct']:+.2f}%")
        line = f"{sym} {q['pct']:+.2f}%"
        if q["pct"] <= down_th:
            breaches[f"{cfg['tier']}_down"].append(line)
        elif q["pct"] >= up_th:
            breaches[f"{cfg['tier']}_up"].append(line)

    return fresh, breaches, details, fetch_failures, session_rejects


def _vote_direction(fresh: dict[str, dict],
                    min_move: float | None = None) -> tuple[str | None, list[str], list[str]]:
    """Return ``(direction, up_syms, down_syms)``.

    *direction* is ``"trending-up"``/``"trending-down"`` when at least
    VOTE_MIN_SYMBOLS fresh symbols breach their vote threshold one way
    and none breaches the other way; ``None`` otherwise.  The caller
    uses *up_syms*/*down_syms* to detect contradictions worth alerting.

    *min_move* is the ``--min-move`` test override: it replaces every
    symbol's vote thresholds too, so a pipeline smoke test can still
    reach the quorum that now gates ``risk_off``.
    """
    up, down = [], []
    for sym, q in fresh.items():
        if min_move is not None:
            vote_down, vote_up = -min_move, min_move
        else:
            vote_down, vote_up = VOTE_THRESHOLDS[sym]
        if q["pct"] >= vote_up:
            up.append(sym)
        elif q["pct"] <= vote_down:
            down.append(sym)
    if len(up) >= VOTE_MIN_SYMBOLS and not down:
        return "trending-up", up, down
    if len(down) >= VOTE_MIN_SYMBOLS and not up:
        return "trending-down", up, down
    return None, up, down


def check_once(args, state: dict) -> dict:
    """One polling pass. Returns the (possibly updated) dedup state."""
    now = datetime.now(_TZ_TAIPEI)
    print(f"[{now:%Y-%m-%d %H:%M:%S}] checking "
          f"{', '.join(SYMBOLS)} (min move override: {args.min_move or '-'})")

    records: dict[str, dict] = {}
    fresh, breaches, details, fetch_failures, session_rejects = _collect_quotes(
        args, records)
    fired: list[str] = []

    # The vote direction IS the quorum: computed up front because the
    # risk_off gate below depends on it (a lone signal-tier breach must
    # not flatten the book).  Pure and cheap, so it runs even without a
    # --vote-out — the log line then still shows what the vote saw.
    direction, vote_up_syms, vote_down_syms = _vote_direction(fresh, args.min_move)

    # One fire per direction per US-session date (dedup across restarts).
    # Signal-tier fires and alert-tier alerts keep SEPARATE keys so an
    # alert can never suppress a later signal-tier risk_off.
    us_date = (now - timedelta(hours=13)).strftime("%Y-%m-%d")  # rough US session key

    # ── signal tier: downside auto-fires WITH QUORUM, upside alerts only ──
    if breaches["signal_down"]:
        if direction == "trending-down":
            fired.append("signal-down")
            if state.get(f"down:{us_date}") is None:
                reason = "downside breach: " + ", ".join(breaches["signal_down"])
                sid = write_signal(args.signal_out, "risk_off", reason,
                                   "crossmarket-monitor", direction="bearish")
                state[f"down:{us_date}"] = sid
                post_discord(args.discord_webhook,
                             f"🔴 **跨市場警報 Cross-market DOWNSIDE** — {reason}\n"
                             f"已寫入 risk_off（自動）。要進空單請手動: "
                             f"`--force-fire deploy_short`")
            else:
                fired[-1] += "(deduped)"
                print("  signal-tier downside already fired for this US session — deduped")
        else:
            # Quorum not met: only one symbol broke, or a fresh symbol
            # broke the other way.  Alert the human, write nothing.  The
            # dedup key is deliberately distinct from "down:" so it can
            # never suppress a real risk_off later in the same session.
            fired.append("signal-down(no-quorum)")
            key = f"signal-alert-down:{us_date}"
            if state.get(key) is None:
                state[key] = "alerted"
                post_discord(args.discord_webhook,
                             "🟠 **跨市場觀察 Cross-market DOWNSIDE (alert tier)** — "
                             + ", ".join(breaches["signal_down"])
                             + "\n未達票數門檻，未寫入 risk_off "
                               "(quorum not met — no risk_off).")
                print("  signal-tier downside without quorum — Discord alert only")
            else:
                fired[-1] += "(deduped)"
                print("  signal-tier no-quorum downside already alerted — deduped")

    if breaches["signal_up"]:
        fired.append("signal-up")
        if state.get(f"up:{us_date}") is None:
            state[f"up:{us_date}"] = "alerted"
            post_discord(args.discord_webhook,
                         "🟢 **跨市場警報 Cross-market UPSIDE** — "
                         + ", ".join(breaches["signal_up"])
                         + "\n未自動下單。要進多單請手動: `--force-fire deploy_long`")
            print("  UPSIDE breach — Discord alert only (no auto signal, by design)")
        else:
            fired[-1] += "(deduped)"
            print("  signal-tier upside already alerted for this US session — deduped")

    # ── alert tier: Discord only, both directions, never signal.json ──
    # NOTE: the loop variable is `side`, NOT `direction` — `direction`
    # holds the vote quorum the risk_off gate above used and is read
    # again by the regime-vote block below.
    for side, emoji, word in (("down", "🟠", "DOWNSIDE"), ("up", "🔵", "UPSIDE")):
        hits = breaches[f"alert_{side}"]
        if not hits:
            continue
        fired.append(f"alert-{side}")
        key = f"alert-{side}:{us_date}"
        if state.get(key) is not None:
            fired[-1] += "(deduped)"
            print(f"  alert-tier {side} already alerted for this US session — deduped")
            continue
        state[key] = "alerted"
        post_discord(args.discord_webhook,
                     f"{emoji} **跨市場觀察 Cross-market {word} (alert tier)** — "
                     + ", ".join(hits)
                     + "\n僅通知，未寫入訊號 (alert tier writes no signal).")
        print(f"  alert-tier {side} breach — Discord alert only (never a signal)")

    # ── regime vote: >=2 fresh symbols agree, none disagrees ──────────
    # Same *direction* the risk_off gate above used — one quorum, two
    # consumers.
    vote_note = direction or "-"
    vote_out = getattr(args, "vote_out", None)
    if direction and vote_out:
        if state.get(f"vote:{us_date}") is None:
            _write_vote = _get_write_regime_vote()
            hot_lane = bool(getattr(args, "w2_hot_lane_enabled", False))
            try:
                admit_h = float(getattr(args, "w2_hot_lane_admit_max_age_h", 4.0)
                                or 4.0)
            except (TypeError, ValueError):
                admit_h = 4.0
            admitted = _write_vote(
                vote_out, direction, night_session_key(now), source="W2",
                hot_lane_enabled=hot_lane, admit_max_age_h=admit_h)
            state[f"vote:{us_date}"] = direction
            msg = f"📊 **Regime vote** — {direction} ({', '.join(details)})"
            if admitted:
                msg += (f"\nW2 vote written ({direction}); "
                        f"admitted for tonight's classify")
            post_discord(args.discord_webhook, msg)
        else:
            vote_note = f"{direction}(deduped)"
            print("  vote already written for this US session — deduped")
    elif not direction and vote_up_syms and vote_down_syms and vote_out:
        vote_note = "contradiction"
        if state.get(f"vote-contra:{us_date}") is None:
            state[f"vote-contra:{us_date}"] = "alerted"
            post_discord(args.discord_webhook,
                         f"⚠️ **W2 regime vote: no vote — contradiction**\n"
                         f"Up: {', '.join(vote_up_syms)} | "
                         f"Down: {', '.join(vote_down_syms)}")
            print("  vote contradiction — Discord alert sent")
        else:
            vote_note = "contradiction(deduped)"
            print("  vote contradiction already alerted — deduped")

    # ── liveness: one log line + machine-readable state per pass ──────
    summary = (f"fresh {len(fresh)}/{len(SYMBOLS)} ({', '.join(details) or 'none'})"
               f" | fired: {'+'.join(fired) or 'none'}"
               f" | vote: {vote_note}"
               + (f" | fetch-fail {fetch_failures}" if fetch_failures else "")
               + (f" | session-reject {len(session_rejects)} "
                  f"({', '.join(session_rejects)})" if session_rejects else ""))
    state["last_check"] = now.isoformat(timespec="seconds")
    state["last_result"] = summary
    append_log(log_path_for(args), f"{now:%Y-%m-%d %H:%M:%S} TPE | {summary}")
    write_quotes_sidecar(args, now, records, fired, direction,
                         vote_up_syms, vote_down_syms)
    if not getattr(args, "ignore_freshness", False):      # test runs mark old quotes fresh
        append_history(args, now, records)

    return state


def quotes_path_for(args) -> Path:
    return Path(args.signal_out).parent / QUOTES_NAME


def _dump_json_atomic(path: Path, payload: dict) -> None:
    """tmp + os.replace, retried briefly: on Windows a reader holding the
    file open makes the replace fail with PermissionError for a moment."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(path) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    for attempt in range(REPLACE_RETRIES):
        try:
            os.replace(tmp, path)
            return
        except PermissionError:
            if attempt == REPLACE_RETRIES - 1:
                raise
            time.sleep(REPLACE_RETRY_SEC)


def write_quotes_sidecar(args, now: datetime, records: dict, fired: list[str],
                         direction: str | None, up_syms: list[str],
                         down_syms: list[str]) -> bool:
    """Write ``crossmarket_quotes.json`` for the dashboard.  Never raises.

    ``last_fired`` carries the most recent pass that fired something new
    (a ``(deduped)`` repeat is not a fire) across quiet passes, so the
    strip can say when W2 last acted without parsing monitor.log.
    """
    try:
        path = quotes_path_for(args)
        last_fired = None
        try:
            with open(path, encoding="utf-8") as f:
                prev = json.load(f)
            if isinstance(prev, dict) and isinstance(prev.get("last_fired"), dict):
                last_fired = prev["last_fired"]
        except (OSError, ValueError):
            pass
        new = [f for f in fired if not f.endswith("(deduped)")]
        if new:
            last_fired = {"at": now.isoformat(timespec="seconds"), "what": new}
        _dump_json_atomic(path, {
            "version": QUOTES_VERSION,
            "asof": now.isoformat(timespec="seconds"),
            "quorum": {"direction": direction, "up": list(up_syms),
                       "down": list(down_syms), "min_symbols": VOTE_MIN_SYMBOLS},
            "fired": list(fired),
            "last_fired": last_fired,
            "fetch_failed": [s for s, r in records.items()
                             if r.get("stale_reason") == "fetch_failed"],
            "quotes": records,
        })
        return True
    except Exception as e:                                    # noqa: BLE001
        print(f"  quotes sidecar write failed: {type(e).__name__}: {e}")
        return False


def append_history(args, now: datetime, records: dict) -> bool:
    """One line per pass, ``{"at", "pct": {symbol: %}}`` with fresh quotes only.

    W3 and W4 keep their own history; without this W2's numbers were gone
    after the next pass, so nothing could be tested against them. Never raises.
    """
    try:
        pct = {s: round(float(r["pct"]), 2) for s, r in records.items()
               if r.get("fresh") and r.get("pct") is not None}
        path = quotes_path_for(args).with_name(f"{HISTORY_STEM}_{now:%Y%m}.jsonl")
        with open(path, "a", encoding="utf-8", newline="\n") as f:
            f.write(json.dumps({"v": 1, "at": now.isoformat(timespec="seconds"), "pct": pct},
                               separators=(",", ":")) + "\n")
        return True
    except Exception as e:                                    # noqa: BLE001
        print(f"  quotes history write failed: {type(e).__name__}: {e}")
        return False


class _NoRunLog:
    """Stand-in when src/news/bridge_runs.py cannot be loaded."""
    result = ""
    exit_code = None

    def fail(self, error):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run_recorder(bridge_dir, workflow: str):
    """``bridge_runs.run_recorder`` (runs/<W>.jsonl for the dashboard's
    工作流程 view), loaded by file path like ``_get_write_regime_vote``.
    Bookkeeping only — a load failure degrades to a no-op."""
    try:
        import importlib.util
        mod_path = Path(__file__).resolve().parents[2] / "src" / "news" / "bridge_runs.py"
        spec = importlib.util.spec_from_file_location("bridge_runs", mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.run_recorder(bridge_dir, workflow)
    except Exception as e:  # noqa: BLE001
        print(f"  run log unavailable: {type(e).__name__}: {e}")
        return _NoRunLog()


def main() -> int:
    ap = argparse.ArgumentParser(description="Cross-market monitor -> signal.json")
    ap.add_argument("--signal-out", required=True, help="signal.json path the bot reads")
    ap.add_argument("--vote-out", default=None,
                    help="regime_vote.json path (regime confirmation acceleration)")
    ap.add_argument("--once", action="store_true", help="single check then exit")
    ap.add_argument("--loop", type=int, metavar="SEC",
                    help="poll every SEC seconds (active window only)")
    ap.add_argument("--force-fire", metavar="ACTION",
                    choices=["risk_off", "clear", "deploy_short", "deploy_long"],
                    help="write ACTION now (pipeline test / manual tap) and exit")
    ap.add_argument("--min-move", type=float, default=None,
                    help="TEST ONLY: replace all tier thresholds with this abs %% move")
    ap.add_argument("--ignore-freshness", action="store_true",
                    help="TEST ONLY: accept stale quotes (closed market)")
    ap.add_argument("--log-file", default=None, metavar="PATH",
                    help=f"liveness log (default: <signal dir>/{LOG_NAME})")
    ap.add_argument("--settings", default=None,
                    help="path to settings.yaml (reads news.discord_webhook)")
    ap.add_argument("--discord-webhook",
                    default=os.environ.get("NEWS_DISCORD_WEBHOOK") or None)
    args = ap.parse_args()

    if args.settings:
        try:
            import yaml
            with open(args.settings, encoding="utf-8") as f:
                _cfg = yaml.safe_load(f) or {}
            news = _cfg.get("news", {}) or {}
            if not args.discord_webhook:
                args.discord_webhook = news.get("discord_webhook") or None
            if getattr(args, "w2_hot_lane_enabled", None) is None:
                args.w2_hot_lane_enabled = bool(
                    news.get("w2_hot_lane_enabled", False))
            if getattr(args, "w2_hot_lane_admit_max_age_h", None) is None:
                try:
                    args.w2_hot_lane_admit_max_age_h = float(
                        news.get("w2_hot_lane_admit_max_age_h", 4.0) or 4.0)
                except (TypeError, ValueError):
                    args.w2_hot_lane_admit_max_age_h = 4.0
        except Exception:
            pass

    bridge_dir = Path(args.signal_out).parent
    if args.force_fire:
        # The W5 manual tap is this same entry point with --force-fire.
        with _run_recorder(bridge_dir, "W5") as run:
            sid = write_signal(args.signal_out, args.force_fire,
                               f"manual --force-fire {args.force_fire}", "manual-tap")
            post_discord(args.discord_webhook,
                         f"🖐️ 手動訊號 manual signal written: `{args.force_fire}`")
            append_log(log_path_for(args),
                       f"{datetime.now(_TZ_TAIPEI):%Y-%m-%d %H:%M:%S} TPE | "
                       f"force-fire {args.force_fire} -> {sid[:8]}")
            run.result = f"force-fire {args.force_fire} -> {sid[:8]}"
            run.exit_code = 0
        return 0

    state_path = Path(args.signal_out).parent / "monitor_state.json"
    state = load_state(state_path)

    if args.loop:
        print(f"looping every {args.loop}s (active {DAY_START:02d}:00-{NIGHT_END:02d}:00 "
              f"TPE, idle {NIGHT_END:02d}:00-{DAY_START:02d}:00)")
        while True:
            if in_active_window(datetime.now(_TZ_TAIPEI)):
                with _run_recorder(bridge_dir, "W2") as run:
                    state = check_once(args, state)
                    save_state(state_path, state)
                    run.result = str(state.get("last_result") or "")
            else:
                print(f"[{datetime.now(_TZ_TAIPEI):%H:%M}] outside active window — idle")
            time.sleep(args.loop)
    else:
        with _run_recorder(bridge_dir, "W2") as run:
            state = check_once(args, state)
            save_state(state_path, state)
            run.result = str(state.get("last_result") or "")
            run.exit_code = 0
    return 0


if __name__ == "__main__":
    sys.exit(main())
