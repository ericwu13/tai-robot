"""Made-up news, quotes and positioning for the mock server's news view."""

import json
import os
import random
from datetime import datetime, timedelta

from scripts.news_bridge.rss_scorer import EMA_DECAY, w3_session_target
from src.news.bridge_runs import record_run

HEADLINES = {
    "bullish": ["Foundry raises full-year capital spending plan", "Chip makers lead gains in New York",
                "Export orders beat estimates for a fourth month", "Memory contract prices rise again"],
    "bearish": ["Chip index slips as server orders are pushed back", "Yields climb after a weak bond auction",
                "Smartphone maker trims its component orders", "Foreign funds cut index futures again"],
    "neutral": ["Exchange publishes its holiday calendar", "Central bank minutes due later this week"],
}
REASONS = {"bullish": "Supports demand for local chip makers",
           "bearish": "Weighs on the largest index members", "neutral": "No clear effect on the index"}


def _lines(path: str, rows: list[dict]) -> None:
    os.makedirs(os.path.dirname(path), exist_ok=True)
    with open(path, "a", encoding="utf-8") as f:
        f.writelines(json.dumps(row, ensure_ascii=False) + "\n" for row in rows)


def _articles(bridge: str, start: datetime, price_at) -> dict:
    """Two weeks of scoring runs; the news half follows the price. The last run's totals."""
    night, net, peak, runs, months = "", 0.0, 0.0, [], {}
    half_hour = timedelta(minutes=30)
    at = start.replace(minute=10) - timedelta(days=14)
    while at < start:
        key, _hold = w3_session_target(at)
        if key != night:
            night, net, peak, runs = key, 0.0, 0.0, []
        dice = random.Random(int(at.timestamp()))
        move = (price_at(at) - price_at(at - 4 * half_hour)) / 160
        scores = [round(max(-0.95, min(0.95, dice.gauss(move, 0.45))), 2)
                  for _ in range(dice.randint(0, 4))]
        scores = [s if abs(s) >= 0.15 else 0 for s in scores]
        run = round(sum(max(-0.5, min(0.5, s)) for s in scores), 3)
        net = round(net * EMA_DECAY + run, 3)
        peak = max(peak, net, key=abs)
        runs = [*runs, run][-4:]
        rows = []
        for i, score in enumerate(scores):
            direction = "bullish" if score > 0 else "bearish" if score < 0 else "neutral"
            n = dice.randrange(10_000)
            rows.append({
                "published_at": (at - timedelta(minutes=4 + 6 * i)).isoformat(), "scored_at": at.isoformat(),
                "session": key, "source": ("Demo Wire", "Market Post", "Chip Daily")[n % 3],
                "title": HEADLINES[direction][n % len(HEADLINES[direction])],
                "link": f"https://news.example/{n}" if n % 5 else "",
                "summary": "A made-up summary of one sentence." if n % 2 else "",
                "direction": direction, "confidence": round(0.5 + n % 45 / 100, 2), "score": score,
                "reason": REASONS[direction], "run_net": run, "session_net": net, "run_scale": 1.0})
        months.setdefault(f"{at:%Y%m}", []).extend(rows)
        at += half_hour
    for month, rows in months.items():
        _lines(os.path.join(bridge, "news", f"news_log_{month}.jsonl"), rows)
    return {"session_key": night, "session_net": net, "session_peak": peak, "recent_runs": runs}


def _chips(days: list[datetime]) -> list[dict]:
    """A foreign flow for each day, decided the way W4 decides."""
    rows, net = [], -21_400
    for i, day in enumerate(days):
        dice = random.Random(i)
        delta = round(2_900 * dice.gauss(0.5 if i // 9 % 2 else -0.5, 1))
        equity = round(9e9 * dice.gauss(delta / 4_000, 1))
        net += delta
        side = "trending-up" if delta > 0 else "trending-down"
        against = equity * delta < 0 and abs(equity) > 5e9
        decision, reason = (
            ("", f"|ΔOI| {abs(delta):,} < 1,000 (hysteresis)") if abs(delta) < 1_000
            else ("", "contradiction: equity flow points the other way") if against
            else (side, "strong: |ΔOI| >= 5,000") if abs(delta) >= 5_000
            else (side, "weak ΔOI but equity flow agrees") if abs(equity) > 5e9
            else ("", "weak ΔOI, no confirming equity flow"))
        rows.append({"date": day.strftime("%Y%m%d"), "net_oi": net, "delta_oi": delta,
                     "equity_net": equity, "decision": decision, "reason": reason, "final": True,
                     "session": f"{day:%Y-%m-%d}|NIGHT", "src": "live" if i > 20 else "backfill"})
    rows[0] |= {"delta_oi": None, "decision": "",
                "reason": "no recent OI history for ΔOI (need previous trading day)"}
    rows[-1] |= {"equity_net": None, "decision": "", "final": False,
                 "reason": "TWSE equity flow unavailable — cannot rule out hedging, no vote"}
    return rows


def quotes(now: datetime) -> dict:
    """crossmarket_quotes.json as of ``now``: two open markets moved, one failed, the rest are shut."""
    def row(tier: str, price: float, pct: float, alert: float, vote: float, closed: str = "") -> dict:
        return {"tier": tier, "pct": pct, "price": price, "prev_close": round(price / (1 + pct / 100), 2),
                "age_s": 30_600 if closed else 42, "fresh": not closed, "stale_reason": closed,
                "down": -alert, "up": alert, "vote_down": -vote, "vote_up": vote}
    shut = "last bar 17:00 is outside the current period"
    return {
        "asof": now.isoformat(timespec="seconds"), "fetch_failed": ["ASML.AS"],
        "quorum": {"direction": "trending-down", "up": [], "down": ["SOXX", "TSM"], "min_symbols": 2},
        "last_fired": {"at": now.replace(hour=22, minute=6).isoformat(timespec="seconds"), "what": ["signal-down"]},
        "quotes": {
            "SOXX": row("signal", 251.34, -2.61, 2, 1.5), "TSM": row("signal", 288.9, -1.87, 3, 1.5),
            "QQQ": row("signal", 612.05, -0.74, 1.5, 1), "NQ=F": row("alert", 25110.5, 0.32, 1.5, 1),
            "ASML.AS": {**row("alert", 0, 0, 3, 2, "fetch_failed"), "pct": None, "price": None,
                        "prev_close": None, "age_s": None},
            "^N225": row("alert", 50412.8, -0.41, 2, 1.5, shut),
            "^KS11": row("alert", 4120.6, 0.88, 2, 1.5, shut),
            "^HSI": row("alert", 25801.2, -1.12, 2, 1.5, shut)}}


def _runs(bridge: str, start: datetime) -> None:
    """A day of run logs. W4 writes none, as an older bridge; W5 is pressed by hand, never yet."""
    minute = timedelta(minutes=1)
    last = start - 10 * minute
    record_run(bridge, "W1", ok=True, result="2 events, 2 forecasts", host="DEMO-PC",
               finished_at=start.replace(hour=10, minute=0))
    for i in reversed(range(30)):
        record_run(bridge, "W2", ok=True, result="NQ -1.4%, SOX -2.2%", host="DEMO-PC",
                   finished_at=start - 25 * minute - 2 * i * minute)
    for i in reversed(range(40)):
        bad = i in (0, 7)
        record_run(bridge, "W3", ok=not bad, exit_code=int(bad), host="DEMO-PC",
                   result="" if bad else "3 articles scored",
                   error="Gemini timed out reading C:\\bridge\\news\\feeds.json" if bad else "",
                   finished_at=last - 30 * i * minute)


def write_news(bridge: str, start: datetime, days: list[datetime], price_at, dump) -> float:
    """What the four bridges leave behind, in ``bridge``. Returns tonight's news total."""
    minute = timedelta(minutes=1)
    tonight = _articles(bridge, start, price_at)
    dump(os.path.join(bridge, "rss.json"), {
        "last_check": (start - 10 * minute).isoformat(), "fetch_status": "degraded", "feeds_ok": 5,
        "feeds_failed": 1, **tonight})
    chips = _chips(days)
    _lines(os.path.join(bridge, "chips_history.jsonl"), chips)
    dump(os.path.join(bridge, ".chips_state.json"), {
        "last_check": start.replace(hour=15, minute=20).isoformat(), "last_result": "no-data",
        "fetch_error_streak": 2, "last_fetch_error": "TWSE BFI82U HTTP 503",
        "daily": {row["date"]: row for row in chips[-12:]}})
    dump(os.path.join(bridge, "crossmarket_quotes.json"), quotes(start))
    _runs(bridge, start)
    day = timedelta(days=1)
    dump(os.path.join(bridge, "events.json"), {"version": 1, "events": [
        {"date": f"{start:%Y-%m-%d}", "name": "FOMC minutes", "severity": "high", "sessions": ["NIGHT"]},
        {"date": f"{start + 8 * day:%Y-%m-%d}", "name": "US payrolls", "severity": "medium",
         "sessions": ["DAY", "NIGHT"]}]})
    _lines(os.path.join(bridge, "release_forecasts.jsonl"), [
        {"release_at": (start + after).isoformat(), "title": title, "impact": impact,
         "forecast": forecast, "previous": previous}
        for after, title, impact, forecast, previous in (
            (23 * 60 * minute, "Initial jobless claims", "High", "218K", "214K"),
            (24 * 60 * minute + 20 * minute, "Chicago PMI", "Medium", "", "46.1"))])
    return tonight["session_net"]
