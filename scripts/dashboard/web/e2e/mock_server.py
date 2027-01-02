"""The real dashboard server over made-up bots, for browser tests and `npm run dev`.

    python scripts/dashboard/web/e2e/mock_server.py      # http://127.0.0.1:8799

Read-only, on a temporary folder: it never sees data/live or the real settings.
Its clock starts at START every time, so a page looks the same on any day.
"""

import csv
import functools
import json
import os
import random
import sys
import tempfile
import threading
import time
from datetime import datetime, timedelta
from math import sin

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4)))

from mock_news import quotes, write_news  # noqa: E402
from scripts.dashboard import server  # noqa: E402
from scripts.monitor.common import TZ_TPE  # noqa: E402
from src.live.headless import write_headless_marker  # noqa: E402
from src.market_data import holidays  # noqa: E402
from src.regime.switch_logic import current_session  # noqa: E402

# Asked ten thousand times below, and it looks at the disk every time.
holidays.closures_override_path = functools.cache(holidays.closures_override_path)
# The tests open eight browsers at the same moment; one viewer never needs more
# than the default five waiting connections.
server.ThreadingHTTPServer.request_queue_size = 64

PORT = 8799
START = datetime(2026, 12, 29, 22, 40, tzinfo=TZ_TPE)      # a Tuesday night session
_BOOT = time.monotonic()


def clock() -> datetime:
    return START + timedelta(seconds=time.monotonic() - _BOOT)


def text(at: datetime) -> str:
    return at.strftime("%Y-%m-%d %H:%M")


def price_at(at: datetime) -> int:
    """One made-up market for every bot: waves of a week, half a day and an hour."""
    minutes = int((at - START).total_seconds() // 60)
    waves = 700 * sin(minutes / 2300) + 240 * sin(minutes / 190) + 45 * sin(minutes / 17)
    return 45000 + round(waves) + random.Random(minutes).randint(-6, 6)


def side_of(i: int, opened: datetime, closed: datetime) -> str:
    """Three trades of every five on the right side of the move."""
    return "LONG" if (price_at(closed) > price_at(opened)) == (i % 5 not in (0, 3)) else "SHORT"


def dump(path: str, payload) -> None:
    """Replaces the file in one step: the server must never read half of it."""
    with open(path + ".tmp", "w", encoding="utf-8") as f:
        json.dump(payload, f, ensure_ascii=False)
    while True:
        try:
            return os.replace(path + ".tmp", path)
        except PermissionError:  # Windows refuses while the server has it open
            time.sleep(0.02)


def trade(side: str, opened: datetime, closed: datetime, *, seqs=None) -> dict:
    """One lot of TMF (10 NTD a point); ``seqs`` ties it to two broker orders."""
    sign = 1 if side == "LONG" else -1
    enter, leave = price_at(opened), price_at(closed)
    row = {"side": side, "qty": 1, "entry_price": enter, "exit_price": leave,
           "entry_dt": text(opened), "exit_dt": text(closed), "exit_tag": "target",
           "pnl": (leave - enter) * sign * 10, "source": "paper"}
    if seqs:
        row |= {"source": "real", "real_entry_price": enter + sign * 2,
                "real_exit_price": leave - sign * 3, "real_exit_estimated": False,
                "entry_order_seq": seqs[0], "exit_order_seq": seqs[1]}
    return row


def order(seq: str, before: int, after: int, at: datetime, price: int, *,
          source: str = "deal", reason: str = "bar_close: rebalance") -> dict:
    lots = abs(after - before)
    return {"symbol": "TMF00", "current_net_qty": before, "target_net_qty": after,
            "delta_qty": after - before, "buy_sell": "BUY" if after > before else "SELL",
            "qty": lots, "is_risk_reducing": abs(after) < abs(before), "price_hint": price,
            "reason": reason, "ts": at.isoformat(), "seq_no": seq, "execution_mode": "auto",
            "fill_price": price, "fill_qty": lots if price else 0,
            "fill_time": at.strftime("%Y-%m-%d %H:%M:%S"), "price_source": source,
            "realized_net_pnl_twd": 0.0}


def session_days(count: int, hour: int) -> list[datetime]:
    """The last ``count`` days whose market was open at ``hour``, oldest first."""
    at, out = START.replace(hour=hour, minute=0), []
    while len(out) < count:
        at -= timedelta(days=1)
        if current_session(at):
            out.append(at)
    return out[::-1]


def news_checks() -> list[list]:
    """A news bot's look at the market after each release, whether it traded or not."""
    rows = []
    for i, day in enumerate(session_days(4, 22)):
        for slot, hour, minute, move in (("08:30", 21, 32, 29 - 17 * i), ("10:00", 23, 2, 41 * i - 48)):
            at, need = text(day.replace(hour=hour, minute=minute)), 48 + 7 * i
            result = "enter" if abs(move) >= need else "move_too_small"
            rows.append([at, at, "Demo", "CHECK", "", slot, 0, f"move={move:+d} need={need} {result}"])
    return rows


def write_decisions(folder: str, trades: list[dict], extra: list[list] = ()) -> None:
    """What the bot decided: every entry, fill and exit, then a few it held back."""
    rows = []
    for t in trades[-18:]:
        for action, at, price, reason in (
                ("ENTRY", t["entry_dt"], t["entry_price"], "pullback to EMA20, ADX 27.4"),
                ("ENTRY_FILL", t["entry_dt"], t["entry_price"], "filled at next-open"),
                ("TRADE_CLOSE", t["exit_dt"], t["exit_price"], "target reached")):
            rows.append([at, at, "Demo", action, t["side"], "", price, reason])
    for minute, action, price, reason in (
            (5, "NEWS_SUPPRESSED", 0, "bearish signal, severity high"),
            (20, "REAL_ORDER_TIMEOUT", price_at(START), "no fill confirmed in 30 s, "
             "position unknown: check the account, then deploy again")):
        at = text(START.replace(hour=21, minute=minute))
        rows.append([at, at, "Demo", action, "LONG", "", price, reason])
    with open(os.path.join(folder, "decisions.csv"), "w", encoding="utf-8", newline="") as f:
        csv.writer(f).writerows([["datetime", "bar_dt", "strategy", "action", "side", "tag",
                                  "price", "reason"], *rows, *extra])


def write_log(folder: str) -> None:
    """The last hours of a debug log, with lines the daily monitor looks for."""
    marked = {20: "Traceback (most recent call last)", 60: "Discord send failed: HTTP 503",
              100: "Dropped out-of-order aggregated bar 2026-12-29 21:15"}
    with open(os.path.join(folder, f"debug_{START:%Y%m%d}.log"), "w", encoding="utf-8") as f:
        for i in range(140):
            at = START - timedelta(minutes=2 * (140 - i))
            f.write(f"{at:%H:%M:%S} [INFO] {marked.get(i, f'bar {at:%H:%M} close={price_at(at)}')}\n")


def write_regime(root: str, folder: str) -> None:
    """Forty nights of classifications, and the votes waiting for the next one."""
    nights = [at.strftime("%Y-%m-%d") for at in session_days(40, 15)]
    spans = ["range-bound"] * 9 + ["trending-up"] * 13 + ["transitional"] * 3 + ["trending-down"] * 15
    deploy = {"trending-up": ("deploy_long", "Pullback"), "trending-down": ("deploy_short", "BbandShort")}
    with open(os.path.join(folder, "regime_history.csv"), "w", encoding="utf-8", newline="") as f:
        out = csv.writer(f)
        out.writerow(["date", "session", "raw_regime", "effective_regime", "confirm_count",
                      "decision", "strategy_active", "applied", "pnl", "trades", "votes"])
        for i, (night, regime) in enumerate(zip(nights, spans)):
            action, strategy = deploy.get(regime, ("sit_out", ""))
            out.writerow([night, "NIGHT", regime, regime, 1 + i % 4, action, strategy,
                          str(i % 7 != 3).lower(), (i * 37 % 23 - 9) * 60, i % 3,
                          "W3:trending-down" if i % 5 == 4 else ""])
    dump(os.path.join(folder, "regime_state.json"), {
        "raw_regime": "trending-down", "effective_regime": "trending-down",
        "effective_since": "2026-12-08", "pending_label": "trending-down", "pending_count": 15,
        "last_assessed": "2026-12-28|NIGHT", "key_format": "open-date",
        "paused_until_session": 12, "session_count": 9, "manual_override": "auto",
        "last_features": {"adx": 31.4, "plus_di": 14.2, "minus_di": 28.9, "atr_ratio": 1.18,
                          "ema_slope": -42.6, "ema_50": 45210, "last_close": 44980,
                          "_vote_sources": ["W3:trending-down"], "_vote_rule": "down:1/1"},
        "next_session": {"date": "2026-12-28", "action": "deploy_short", "strategy": "BbandShort",
                         "executed": True, "executed_at": "2026-12-29 05:02:11"}})
    bridge = os.path.join(root, "bridge")
    os.makedirs(bridge)
    net = write_news(bridge, START, [*session_days(69, 10), START], price_at, dump)
    for source, direction, night, fired in (
            ("w2", "trending-down", "2026-12-29", "2026-12-29T19:30:00+08:00"),
            ("w3", "trending-up" if net > 0 else "trending-down", "2026-12-29", "2026-12-29T22:10:00+08:00"),
            ("w4", "trending-up", "2026-12-28", "2026-12-28T16:05:00+08:00")):
        dump(os.path.join(bridge, f"regime_vote_{source}.json"), {
            "direction": direction, "source": source.upper(), "fired_at": fired,
            "expires_after_session": f"{night}|NIGHT"})
    dump(os.path.join(bridge, "monitor_state.json"),
         {"last_check": "2026-12-29T22:15:00+08:00", "last_result": "NQ -1.4%, SOX -2.2%"})
    # JSON is YAML; only the paths of these made-up votes are in it.
    dump(os.path.join(bridge, "paths.yaml"), {"news": {
        "regime_vote_path": os.path.join(bridge, "regime_vote.json"),
        "signal_path": os.path.join(bridge, "signal.json"),
        "rss_state_file": os.path.join(bridge, "rss.json"),
        "events_path": os.path.join(bridge, "events.json")}})


def make_bot(base: str, name: str, trades: list[dict], *, broker=None, heartbeat=None,
             lock: bool = True, headless: bool = True, idle_days: int = 0, decisions: list = (),
             **session) -> None:
    folder = os.path.join(base, name)
    os.makedirs(folder)
    total = sum(t["pnl"] for t in trades)
    dump(os.path.join(folder, "session.json"), {
        "strategy": "Demo", "symbol": "TMF00", "bot_name": name.split("_", 1)[1],
        "point_value": 10, "target_interval": 900, "trading_mode": "paper",
        "broker": {"trades": trades, "_cumulative_pnl": total, "position_size": 0,
                   **(broker or {})}, **session})
    if lock:
        with open(os.path.join(folder, ".lock"), "w", encoding="utf-8") as f:
            f.write(str(os.getpid()))
        dump(os.path.join(folder, "heartbeat.json"),
             {"ts": clock().timestamp(), "pid": os.getpid(), "inflight_com_call": None,
              **(heartbeat or {})})
        if headless:
            write_headless_marker(folder, mode_request=True)
    write_decisions(folder, trades, decisions)
    write_log(folder)
    days: dict[str, list[str]] = {}
    step = timedelta(minutes=30)
    at = START - timedelta(days=100) if name == "TMF00_alpha" else START - timedelta(hours=20)
    while at < START:
        if START - at <= timedelta(hours=10):
            step = timedelta(minutes=1)
        if current_session(at):
            a, b = price_at(at), price_at(at + step)
            days.setdefault(at.strftime("%Y%m%d"), []).append(
                f"{at:%Y/%m/%d %H:%M},{a},{max(a, b) + 4},{min(a, b) - 4},{b},9\n")
        at += step
    for day, rows in days.items():
        with open(os.path.join(folder, f"bars_1m_{day}.csv"), "w", encoding="utf-8") as f:
            f.write("datetime,open,high,low,close,volume\n" + "".join(rows))
    seen = (START - timedelta(days=idle_days, minutes=3)).timestamp()
    for entry in os.scandir(folder):
        os.utime(entry.path, (seen, seen))


def make_fleet(root: str) -> str:
    """Two real sleeves netted in one account, a paper sleeve the book has
    overtaken, and paper bots in every other state the page can show."""
    base = os.path.join(root, "data", "live")
    hour = timedelta(hours=1)
    orders, alpha, bravo = [], [], []
    for i, at in enumerate(session_days(64, 10)):
        side = side_of(i, at, at + hour)
        done, net = (alpha, 1) if side == "LONG" else (bravo, -1)
        row = trade(side, at, at + hour, seqs=(f"D{i}A", f"D{i}B"))
        # One estimated fill, one without any price and one too far off to be one.
        source = "estimate" if i == 61 else "deal"
        enter = 0 if i == 59 else row["real_entry_price"]
        if i == 59:
            row["real_entry_price"] = 0
        done.append(row)
        orders += [order(f"D{i}A", 0, net, at, enter, source=source),
                   order(f"D{i}B", net, 0, at + hour, row["real_exit_price"],
                         reason="session_end: flatten" if i % 5 == 0 else "bar_close: rebalance")]
        if i == 56:
            row["real_exit_price"] += 1500
    # Tonight the account reopened while alpha kept its own entry (#570).
    t1, t2, t3 = (START.replace(hour=h, minute=m) for h, m in ((16, 31), (17, 1), (18, 1)))
    short = trade("SHORT", t1, t3, seqs=("N1", "N3"))
    bravo.append(short)
    own = price_at(t2) + 2
    orders += [order("N1", 0, -1, t1, short["real_entry_price"]),
               order("N2", -1, 0, t2, own),
               order("N3", 0, 1, t3, short["real_exit_price"])]
    held = {"position_size": 1, "position_side": "LONG", "entry_price": own - 2,
            "real_entry_price": own, "_entry_dt": text(t2), "entry_order_seq": "N2"}
    make_bot(base, "TMF00_alpha", alpha, broker=held, strategy="DynamicExitPullback",
             heartbeat={"loss_paused": False, "loss_net": -420, "loss_limit": 9000})
    make_bot(base, "TMF00_bravo", bravo, strategy="BbandSmaShort")
    paper = [trade(side_of(i, at, at + 2 * hour), at, at + 2 * hour)
             for i, at in enumerate(session_days(40, 20))]
    # Started from the program's window, so the page cannot control it.
    make_bot(base, "TMF00_carol", paper[:25], headless=False, decisions=news_checks(),
             strategy_state_class="NewsSignalStrategy")
    make_bot(base, "TMF00_delta", [*paper, trade("LONG", t1, t2)], regime_mode=True,
             active_leg="short", long_strategy="Pullback", short_strategy="BbandShort",
             news_enabled=True,
             news={"event_suppressed": True, "event_name": "FOMC", "signal_suppressed": True,
                   "signal_direction": "bearish", "signal_severity": "high",
                   "signal_suppressed_at": "2026-12-29T20:05:00+08:00",
                   "suppressed_reason": "chip stocks fell after hours"},
             broker={"position_size": 2, "position_side": "SHORT", "entry_price": price_at(t3),
                     "_entry_dt": text(t3)})
    write_regime(root, os.path.join(base, "TMF00_delta"))
    make_bot(base, "TMF00_echo", paper[10:30], lock=False, idle_days=1)
    make_bot(base, "TMF00_golf", paper[:8], heartbeat={"ts": clock().timestamp() - 90 * 60,
                                                       "inflight_com_call": None})
    make_bot(base, "TMF00_hotel", paper[:12], lock=False, idle_days=40)
    sleeve = {"execution_mode": "real", "virtual_position": 0}
    folder = os.path.join(root, "data", "portfolio_state")
    os.makedirs(folder)
    dump(os.path.join(folder, "portfolio_state.json"), {
        "version": 1, "updated_at": clock().isoformat(), "symbol": "TMF00",
        "execution_mode": "auto", "current_real_net_qty": 1, "target_net_qty": 1,
        "avg_real_entry_price": float(short["real_exit_price"]),
        "guard_halted": False, "guard_paused": False, "guard_reason": "",
        "trading_guard": {"fill_pending": False}, "stats": {},
        "broker_loss_today": -700, "broker_loss_day_key": "2026-12-29",
        # Saved by an older version than the dashboard's.
        "app_version": "2.19.1", "capital_api_version": "2.13.57",
        "sleeves": [
            {**sleeve, "sleeve_id": "alpha", "strategy_name": "DynamicExitPullback",
             "virtual_position": 1, "trades": len(alpha)},
            {**sleeve, "sleeve_id": "bravo", "strategy_name": "BbandSmaShort",
             "trades": len(bravo)},
            {**sleeve, "sleeve_id": "carol", "strategy_name": "Demo",
             "execution_mode": "paper", "trades": 27}]})
    with open(os.path.join(folder, "net_orders.jsonl"), "w", encoding="utf-8") as f:
        f.writelines(json.dumps(o) + "\n" for o in orders)
    # The loops map shows these switches; the rest are off. JSON is YAML.
    dump(os.path.join(root, "portfolio.yaml"), {
        "regime_overlay": {"enabled": True}, "risk": {"enable_inv_vol_weights": True}})
    return base


def keep_alive(base: str) -> None:
    """Heartbeats, quotes and the account balance stay fresh while the server runs."""
    bridge = os.path.abspath(os.path.join(base, *[".."] * 2, "bridge"))
    while True:
        dump(os.path.join(bridge, "crossmarket_quotes.json"), quotes(clock()))
        # The page checks the balance's age against the browser's own clock.
        dump(os.path.join(base, "account_balance.json"),
             {"equity": 512_340, "available": 388_120,
              "updated_at": datetime.now(TZ_TPE).isoformat()})
        for name in ("alpha", "bravo", "carol", "delta"):
            path = os.path.join(base, f"TMF00_{name}", "heartbeat.json")
            with open(path, encoding="utf-8") as f:
                beat = json.load(f)
            dump(path, {**beat, "ts": clock().timestamp()})
        time.sleep(5)


if __name__ == "__main__":
    server.now_tpe = clock
    with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as root:
        bots = make_fleet(root)
        threading.Thread(target=keep_alive, args=(bots,), daemon=True).start()
        sys.exit(server.main(["--port", str(PORT), "--base-dir", bots,
                              "--settings", os.path.join(root, "bridge", "paths.yaml")]))
