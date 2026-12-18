"""大盤方向 (src/news/market_bias.py + scripts/dashboard/market_bias.py).

Three reads kept apart: trend backdrop (MA20/MA60), size risk (ATR ratio,
wide day, calendar event, W2 fire), and the W2/W3/W4 votes at weight 0.
"""
from __future__ import annotations

import json
from datetime import date, datetime, timedelta, timezone

from scripts.dashboard import market_bias as dash
from scripts.dashboard import news_pulse
from src.market_data.holidays import is_taifex_holiday
from src.news import market_bias as mb

TPE = timezone(timedelta(hours=8))


def _days(closes, start="2026-06-01", width=100, complete_last=True):
    """Weekday DailyBars with the given closes and a fixed high-low width."""
    out, d = [], date.fromisoformat(start)
    for c in closes:
        while d.weekday() >= 5:
            d += timedelta(days=1)
        out.append(mb.DailyBar(d.isoformat(), c, c + width / 2, c - width / 2, c))
        d += timedelta(days=1)
    if out and not complete_last:
        out[-1].complete = False
    return out


# ── sessions -> trading days ─────────────────────────────────────────────

def test_session_key_keeps_the_nights_open_date():
    assert mb.session_key(datetime(2026, 8, 4, 8, 45)) == ("2026-08-04", "DAY")
    assert mb.session_key(datetime(2026, 8, 4, 13, 44)) == ("2026-08-04", "DAY")
    assert mb.session_key(datetime(2026, 8, 4, 13, 45)) is None
    assert mb.session_key(datetime(2026, 8, 4, 15, 0)) == ("2026-08-04", "NIGHT")
    assert mb.session_key(datetime(2026, 8, 5, 4, 59)) == ("2026-08-04", "NIGHT")
    assert mb.session_key(datetime(2026, 8, 5, 5, 0)) is None


def _bars(*rows):
    return [(datetime.fromisoformat(t), o, h, lo, c) for t, o, h, lo, c in rows]


def test_a_night_folds_into_the_next_day_session():
    s = mb.fold_sessions(_bars(
        ("2026-08-03T08:45", 100, 101, 99, 100), ("2026-08-03T13:44", 100, 105, 100, 104),
        ("2026-08-03T15:00", 104, 110, 103, 109), ("2026-08-04T04:59", 109, 109, 90, 95),
        ("2026-08-04T08:45", 95, 96, 94, 96), ("2026-08-04T13:44", 96, 97, 95, 97)))
    days = mb.trading_days(s)
    assert [d.day for d in days] == ["2026-08-03", "2026-08-04"]
    d2 = days[1]
    assert (d2.open, d2.high, d2.low, d2.close) == (104, 110, 90, 97)   # night opens the day
    assert all(d.complete for d in days)


def test_a_day_without_its_close_bar_is_in_progress_only_when_last():
    s = mb.fold_sessions(_bars(("2026-08-03T08:45", 1, 1, 1, 1), ("2026-08-03T10:00", 1, 1, 1, 1),
                               ("2026-08-04T08:45", 2, 2, 2, 2), ("2026-08-04T10:00", 2, 2, 2, 2)))
    days = mb.trading_days(s)
    assert [d.complete for d in days] == [True, False]


def test_friday_night_in_progress_is_labelled_monday():
    s = mb.fold_sessions(_bars(("2026-08-07T08:45", 1, 1, 1, 1), ("2026-08-07T13:44", 1, 1, 1, 1),
                               ("2026-08-07T15:00", 2, 3, 1, 2), ("2026-08-08T02:00", 2, 2, 2, 3)))
    days = mb.trading_days(s)
    assert [d.day for d in days] == ["2026-08-07", "2026-08-10"]
    assert days[-1].complete is False and days[-1].close == 3


def test_two_nights_with_no_day_between_them_leave_a_hole():
    """Mon day, Mon night (extreme), no Tue day, Tue night, Wed day.

    Tuesday stays missing. Wednesday is Tue night + Wed day only.
    """
    s = mb.fold_sessions(_bars(
        ("2026-08-03T08:45", 100, 101, 99, 100), ("2026-08-03T13:44", 100, 101, 99, 100),
        ("2026-08-03T15:00", 100, 999, 1, 50), ("2026-08-04T04:00", 50, 999, 1, 50),
        ("2026-08-04T15:00", 200, 210, 190, 205), ("2026-08-05T04:00", 205, 210, 190, 205),
        ("2026-08-05T08:45", 205, 220, 200, 210), ("2026-08-05T13:44", 210, 220, 200, 215)))
    days = mb.trading_days(s)
    assert [d.day for d in days] == ["2026-08-03", "2026-08-05"]
    assert (days[0].open, days[0].high, days[0].low, days[0].close) == (100, 101, 99, 100)
    assert (days[1].open, days[1].high, days[1].low, days[1].close) == (200, 220, 190, 215)
    tail = mb.contiguous_tail(days)
    assert [d.day for d in tail] == ["2026-08-03", "2026-08-05"] and tail[-1].missing_before == 1


def test_an_orphan_night_before_an_outage_does_not_fold_into_the_later_day():
    s = mb.fold_sessions(_bars(
        ("2026-08-03T08:45", 100, 110, 90, 100), ("2026-08-03T13:44", 100, 110, 90, 105),
        ("2026-08-03T15:00", 105, 999, 1, 50), ("2026-08-04T02:00", 50, 999, 1, 40),
        ("2026-08-07T08:45", 300, 310, 290, 305), ("2026-08-07T13:44", 305, 320, 290, 315)))
    days = mb.trading_days(s)
    assert [d.day for d in days] == ["2026-08-03", "2026-08-07"]
    assert (days[0].high, days[0].low) == (110, 90)
    assert (days[1].open, days[1].high, days[1].low, days[1].close) == (300, 320, 290, 315)
    assert [d.day for d in mb.contiguous_tail(days)] == ["2026-08-07"]


def test_merge_sessions_is_a_union_across_bots():
    a = mb.fold_sessions(_bars(("2026-08-03T08:45", 100, 101, 99, 100)))
    b = mb.fold_sessions(_bars(("2026-08-03T13:44", 100, 120, 80, 110)))
    into: dict = {}
    mb.merge_sessions(into, a)
    mb.merge_sessions(into, b)
    v = into[("2026-08-03", "DAY")]
    assert v[2:] == [100, 120, 80, 110]
    assert a[("2026-08-03", "DAY")][2:] == [100, 101, 99, 100]       # inputs not mutated


# ── holes ────────────────────────────────────────────────────────────────

def test_contiguous_tail_cuts_at_a_hole_but_not_at_a_weekend():
    days = _days([1] * 5, start="2026-08-03") + _days([2] * 3, start="2026-08-24")
    tail = mb.contiguous_tail(days)
    assert [d.day for d in tail] == ["2026-08-24", "2026-08-25", "2026-08-26"]
    assert days[5].missing_before == 0            # caller's bars untouched (copies)


def test_contiguous_tail_tolerates_two_missing_days_and_marks_them():
    days = _days([1, 1], start="2026-08-03") + _days([2, 2], start="2026-08-07")  # Wed+Thu missing
    tail = mb.contiguous_tail(days)
    assert len(tail) == 4 and tail[2].missing_before == 2


def test_holidays_are_not_holes():
    closed = {date(2026, 8, 5), date(2026, 8, 6), date(2026, 8, 7)}
    days = _days([1, 1], start="2026-08-03") + _days([2], start="2026-08-10")
    tail = mb.contiguous_tail(days, lambda d: d.weekday() >= 5 or d in closed)
    assert len(tail) == 3 and tail[-1].missing_before == 0


def test_a_stale_daily_cache_falls_away_and_a_fresh_one_extends():
    live = _days([5] * 10, start="2026-11-02")
    # Broker keys are the night's open date, one trading day before the
    # day-session label the live bars use.
    stale = _days([1] * 80, start="2026-01-02")
    fresh = _days([1] * 80, start="2026-07-10")              # broker key of Fri 10-30
    assert fresh[-1].day == "2026-10-29"
    assert len(mb.contiguous_tail(mb.join_history(stale, live))) == 10
    joined = mb.contiguous_tail(mb.join_history(fresh, live))
    assert len(joined) == 90 and joined[-11].day == "2026-10-30"


def test_join_history_prefers_the_bots_on_shared_days():
    live = _days([5, 6], start="2026-11-02")                 # Mon, Tue
    older = _days([1, 2, 3], start="2026-10-28")             # Wed..Fri broker keys
    assert [d.day for d in older] == ["2026-10-28", "2026-10-29", "2026-10-30"]
    joined = mb.join_history(older, live)
    assert [(d.day, d.close) for d in joined] == [
        ("2026-10-29", 1), ("2026-10-30", 2), ("2026-11-02", 5), ("2026-11-03", 6)]
    assert older[2].day == "2026-10-30"                      # cache bars not mutated


def test_join_history_shifts_a_broker_bar_off_the_live_session():
    """Reed: Friday night + Monday day is broker 05-08 and live 05-11."""
    older = [
        mb.DailyBar("2026-05-07", 100, 150, 90, 140),
        mb.DailyBar("2026-05-08", 2200, 3400, 2100, 3310),
    ]
    live = [mb.DailyBar("2026-05-11", 2200, 3400, 2100, 3310)]
    joined = mb.join_history(older, live)
    assert [(d.day, d.close) for d in joined] == [("2026-05-08", 140), ("2026-05-11", 3310)]
    assert joined[1].open == 2200
    tail = mb.contiguous_tail(joined)
    assert [(d.day, d.close, d.missing_before) for d in tail] == [
        ("2026-05-08", 140, 0), ("2026-05-11", 3310, 0)]
    assert [d.day for d in older] == ["2026-05-07", "2026-05-08"]
    assert older[1].open == 2200 and older[1].close == 3310


def test_join_history_shifts_a_thursday_bar_across_a_friday_holiday():
    # 2026-05-01 Labor Day is a Friday. Thursday's broker bar is the night
    # of 04-30 plus Monday's day session, so it lands on the live Monday.
    assert is_taifex_holiday(date(2026, 5, 1))
    assert not is_taifex_holiday(date(2026, 4, 30))
    thu = mb.DailyBar("2026-04-30", 10, 12, 9, 11)
    live = [mb.DailyBar("2026-05-04", 20, 22, 19, 21)]
    joined = mb.join_history([thu], live, is_taifex_holiday)
    assert [(d.day, d.close) for d in joined] == [("2026-05-04", 21)]
    assert thu.day == "2026-04-30"


def test_join_history_without_live_bars_keeps_broker_keys():
    older = [mb.DailyBar("2026-05-08", 2200, 3400, 2100, 3310)]
    got = mb.join_history(older, [])
    assert [d.day for d in got] == ["2026-05-08"] and got[0] is older[0]


# ── trend ────────────────────────────────────────────────────────────────

def test_trend_up_down_mixed_with_60_days():
    up = mb.trend_read(_days([100 + i for i in range(60)]))
    assert up["state"] == "up" and up["basis"] == "ma60" and up["dist_pct"] > 0
    down = mb.trend_read(_days([200 - i for i in range(60)]))
    assert down["state"] == "down"
    # Long rise then a drop below MA60 while MA20 is still above it.
    mixed = mb.trend_read(_days([100 + i for i in range(59)] + [100]))
    assert mixed["state"] == "mixed"


def test_trend_falls_back_to_ma20_then_unknown():
    r = mb.trend_read(_days([100 + i for i in range(30)]))
    assert r["basis"] == "ma20" and r["state"] == "up" and r["ma60"] is None
    r = mb.trend_read(_days([100] * 19))
    assert r["state"] == "unknown" and r["days"] == 19


def test_in_progress_day_counts_as_the_latest_price():
    days = _days([100] * 59 + [130], complete_last=False)
    assert mb.trend_read(days)["close"] == 130


# ── risk ─────────────────────────────────────────────────────────────────

def test_risk_unknown_without_history_and_normal_when_calm():
    assert mb.risk_read(_days([100] * 10))["level"] == "unknown"
    calm = mb.risk_read(_days([100] * 60))
    assert calm["level"] == "normal" and calm["atr_ratio"] == 1.0 and calm["reasons"] == []


def test_risk_high_on_atr_ratio_and_wide_day():
    days = _days([100] * 50)
    for d in days[-8:]:                                  # last 8 days three times as wide
        d.high, d.low = d.close + 150, d.close - 150
    r = mb.risk_read(days)
    codes = {x["code"] for x in r["reasons"]}
    assert r["level"] == "high" and "atr" in codes and r["atr_ratio"] > mb.VOL_HIGH
    one = _days([100] * 50)
    one[-1].high, one[-1].low = 300, 0
    r = mb.risk_read(one)
    assert [x["code"] for x in r["reasons"]] == ["wide_day"] and r["reasons"][0]["day"] == one[-1].day


def test_wide_day_ignores_the_in_progress_day_and_a_gap_before():
    days = _days([100] * 50, complete_last=False)
    days[-1].high, days[-1].low = 300, 0
    assert mb.risk_read(days)["reasons"] == []
    gap = _days([100] * 50)
    gap[-1].high, gap[-1].low = 300, 0
    gap[-1].missing_before = 1
    assert all(x["code"] != "wide_day" for x in mb.risk_read(gap)["reasons"])


def test_event_and_w2_fire_raise_risk_even_without_history():
    r = mb.risk_read([], event={"name": "FOMC", "when": "next"},
                     w2_fire={"age_min": 30, "labels": ["SOX -3%"]})
    assert r["level"] == "high"
    assert r["reasons"] == [{"code": "event", "name": "FOMC", "when": "next"},
                            {"code": "w2_fire", "age_min": 30, "labels": ["SOX -3%"]}]


# ── context ──────────────────────────────────────────────────────────────

def test_context_keeps_only_live_votes_and_marks_agreement():
    votes = [
        {"source": "W2", "vote": "trending-up", "known": True, "stale": False, "failing": False},
        {"source": "W3", "vote": "trending-down", "known": True, "stale": False, "failing": False},
        {"source": "W4", "vote": "trending-up", "known": True, "stale": True, "failing": False},
        {"source": "W4", "vote": "", "known": True, "stale": False, "failing": False},
    ]
    c = mb.context_read(votes, "up")
    assert [(v["source"], v["agrees"]) for v in c["votes"]] == [("W2", True), ("W3", False)]
    assert (c["agree"], c["disagree"]) == (1, 1)
    c = mb.context_read(votes, "mixed")
    assert [v["agrees"] for v in c["votes"]] == [None, None] and c["agree"] == c["disagree"] == 0


def test_votes_never_change_the_trend():
    days = _days([100 + i for i in range(60)])
    bull = mb.market_bias(days, votes=[{"source": "W3", "vote": "trending-down", "known": True}])
    none = mb.market_bias(days)
    assert bull["trend"] == none["trend"]


# ── dashboard adapter ────────────────────────────────────────────────────

def _open_days(start: date, n: int) -> list[date]:
    out, d = [], start
    while len(out) < n:
        if not is_taifex_holiday(d):
            out.append(d)
        d += timedelta(days=1)
    return out


def _bot(base, name, days, price):
    d = base / name
    d.mkdir(parents=True)
    (d / "session.json").write_text("{}", encoding="utf-8")
    files: dict[str, list[str]] = {}
    for i, day in enumerate(days):
        p = price(i)
        rows = [(datetime.combine(day, datetime.min.time()) + timedelta(hours=8, minutes=45), p),
                (datetime.combine(day, datetime.min.time()) + timedelta(hours=13, minutes=44), p + 5)]
        for dt, px in rows:
            files.setdefault(dt.strftime("%Y%m%d"), []).append(
                f"{dt:%Y-%m-%d %H:%M},{px},{px + 20},{px - 20},{px},1\n")
    for key, lines in files.items():
        (d / f"bars_1m_{key}.csv").write_text("datetime,open,high,low,close,volume\n"
                                              + "".join(lines), encoding="utf-8")
    return d


def test_bias_reads_bot_bars_and_ignores_a_stale_cache(tmp_path):
    base = tmp_path / "data" / "live"
    days = _open_days(date(2026, 9, 1), 70)
    _bot(base, "TMF00_long", days, lambda i: 40000 + 10 * i)
    (tmp_path / "data" / "TXF1_1D.csv").write_text(
        "datetime,open,high,low,close,volume\n2026/02/25 23:00,1,2,0,1,1\n", encoding="utf-8")
    now = datetime.combine(days[-1], datetime.min.time()).replace(hour=20, tzinfo=TPE)
    out = dash.bias(now, str(base), {}, lambda p: None, [], {})
    assert out["available"] and out["symbol"] == "TMF00"
    assert out["first_day"] == days[0].isoformat() and out["last_day"] == days[-1].isoformat()
    assert out["trend"]["state"] == "up" and out["trend"]["basis"] == "ma60"
    assert out["trend"]["days"] == 70


def test_bias_files_are_only_read(tmp_path):
    base = tmp_path / "data" / "live"
    bot = _bot(base, "TMF00_x", _open_days(date(2026, 9, 1), 25), lambda i: 40000)
    before = {p.name: p.stat().st_mtime_ns for p in bot.iterdir()}
    dash.bias(datetime(2026, 10, 20, 20, 0, tzinfo=TPE), str(base), {}, lambda p: None, [], {})
    assert {p.name: p.stat().st_mtime_ns for p in bot.iterdir()} == before


def test_daily_cache_stamp_is_new_york_wall_time(tmp_path):
    p = tmp_path / "TXF1_1D.csv"
    p.write_text("datetime,open,high,low,close,volume\n"
                 "2026/02/25 23:00,1,2,0,1,1\n"          # US standard time: trading day 02-26
                 "2026/05/08 00:00,1,2,0,1,1\n", encoding="utf-8")   # daylight time: 05-08
    assert [d.day for d in dash._parse_daily(str(p))] == ["2026-02-26", "2026-05-08"]


def test_w2_fire_window_and_event_lookup(tmp_path):
    now = datetime(2026, 8, 4, 21, 0, tzinfo=TPE)
    fired = {"last_fired": {"at": (now - timedelta(minutes=90)).isoformat(), "labels": ["SOX"]}}
    assert dash._w2_fire(now, fired) == {"age_min": 90, "labels": ["SOX"]}
    old = {"last_fired": {"at": (now - timedelta(hours=5)).isoformat()}}
    assert dash._w2_fire(now, old) is None
    assert dash._w2_fire(now, {"last_fired": {"at": "2026-08-04T20:00:00"}}) is None   # naive
    events = {"version": 1, "events": [{"date": "2026-08-04", "name": "CPI", "severity": "high",
                          "sessions": ["NIGHT"]}]}
    path = tmp_path / "events.json"
    path.write_text(json.dumps(events), encoding="utf-8")
    read = lambda p: json.loads(open(p, encoding="utf-8").read())   # noqa: E731
    assert dash._event(now, {"events_path": str(path)}, read) == {"name": "CPI", "when": "now"}
    assert dash._event(now, {}, read) is None


def test_pulse_carries_bias_and_survives_without_base_dir(tmp_path):
    out = news_pulse.pulse(datetime(2026, 8, 4, 21, 0, tzinfo=TPE), None, None, lambda p: None)
    assert out["bias"] == {"available": False}
    base = tmp_path / "data" / "live"
    _bot(base, "TMF00_x", _open_days(date(2026, 7, 1), 25), lambda i: 40000)
    out = news_pulse.pulse(datetime(2026, 8, 20, 21, 0, tzinfo=TPE), None, None,
                           lambda p: None, base_dir=str(base))
    assert out["bias"]["available"] and out["bias"]["trend"]["basis"] == "ma20"
