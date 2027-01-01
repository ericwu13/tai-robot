"""The real dashboard server over made-up bots, for browser tests and `npm run dev`.

    python scripts/dashboard/web/e2e/mock_server.py      # http://127.0.0.1:8799

Read-only, on a temporary folder: it never sees data/live or settings.yaml.
Its clock starts at START every time, so a page looks the same on any day.
"""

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

from scripts.dashboard import server  # noqa: E402
from scripts.monitor.common import TZ_TPE  # noqa: E402
from src.regime.switch_logic import current_session  # noqa: E402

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


def make_bot(base: str, name: str, trades: list[dict], *, broker=None, heartbeat=None,
             lock: bool = True, idle_days: int = 0, **session) -> None:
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
        # One estimated fill and one without any price.
        source = "estimate" if i == 61 else "deal"
        enter = 0 if i == 59 else row["real_entry_price"]
        if i == 59:
            row["real_entry_price"] = 0
        done.append(row)
        orders += [order(f"D{i}A", 0, net, at, enter, source=source),
                   order(f"D{i}B", net, 0, at + hour, row["real_exit_price"],
                         reason="session_end: flatten" if i % 5 == 0 else "bar_close: rebalance")]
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
    make_bot(base, "TMF00_carol", paper[:25])
    make_bot(base, "TMF00_delta", [*paper, trade("LONG", t1, t2)], regime_mode=True,
             active_leg="short", long_strategy="Pullback", short_strategy="BbandShort",
             news={"event_suppressed": True},
             broker={"position_size": 2, "position_side": "SHORT", "entry_price": price_at(t3),
                     "_entry_dt": text(t3)})
    dump(os.path.join(base, "TMF00_delta", "regime_state.json"),
         {"effective_regime": "trending-down", "effective_since": "2026-12-22",
          "last_assessed": "2026-12-28|NIGHT", "paused_until_session": 12, "session_count": 9})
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
    return base


def keep_alive(base: str) -> None:
    """Heartbeats and the account balance stay fresh while the server runs."""
    while True:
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
        sys.exit(server.main(["--port", str(PORT), "--base-dir", bots]))
