"""The real dashboard server over made-up bots, for browser tests and `npm run dev`.

    python scripts/dashboard/web/e2e/mock_server.py      # http://127.0.0.1:8799

Read-only, on a temporary folder: it never sees data/live or settings.yaml.
"""

import json
import os
import random
import sys
import tempfile
from datetime import timedelta

sys.path.insert(0, os.path.abspath(os.path.join(os.path.dirname(__file__), *[".."] * 4)))

from scripts.dashboard import server  # noqa: E402
from scripts.monitor.common import now_tpe  # noqa: E402

PORT = 8799


def make_bot(base: str, name: str, *, mode: str, pnl: list[int]) -> None:
    folder = os.path.join(base, name)
    os.makedirs(folder)
    now = now_tpe().replace(second=0, microsecond=0)
    stamp = lambda minutes_ago: (now - timedelta(minutes=minutes_ago)).strftime("%Y-%m-%d %H:%M")  # noqa: E731
    trades = [{"side": "LONG", "qty": 1, "pnl": value, "entry_price": 45000,
               "exit_price": 45000 + value // 10, "entry_dt": stamp(60 * i + 90),
               "exit_dt": stamp(60 * i + 30), "exit_tag": "target", "source": "paper"}
              for i, value in enumerate(pnl)]
    with open(os.path.join(folder, "session.json"), "w", encoding="utf-8") as f:
        json.dump({"strategy": "Demo", "symbol": "TMF00", "bot_name": name.split("_", 1)[1],
                   "point_value": 10, "target_interval": 900, "trading_mode": mode,
                   "broker": {"trades": trades, "_cumulative_pnl": sum(pnl),
                              "position_size": 0}}, f)
    with open(os.path.join(folder, ".lock"), "w", encoding="utf-8") as f:
        f.write(str(os.getpid()))
    with open(os.path.join(folder, "heartbeat.json"), "w", encoding="utf-8") as f:
        json.dump({"ts": now_tpe().timestamp(), "pid": os.getpid(), "inflight_com_call": None}, f)
    walk, price = random.Random(name), 45000
    days: dict[str, list[str]] = {}
    for ago in range(600, 0, -1):
        at, close = now - timedelta(minutes=ago), price + walk.randint(-12, 12)
        days.setdefault(at.strftime("%Y%m%d"), []).append(
            f"{at:%Y/%m/%d %H:%M},{price},{max(price, close) + 4},{min(price, close) - 4},{close},9\n")
        price = close
    for day, rows in days.items():
        with open(os.path.join(folder, f"bars_1m_{day}.csv"), "w", encoding="utf-8") as f:
            f.write("datetime,open,high,low,close,volume\n" + "".join(rows))


def make_portfolio(root: str) -> None:
    """The coordinator's book, saved by an older version than the dashboard's."""
    folder = os.path.join(root, "data", "portfolio_state")
    os.makedirs(folder)
    with open(os.path.join(folder, "portfolio_state.json"), "w", encoding="utf-8") as f:
        json.dump({"version": 1, "updated_at": now_tpe().isoformat(), "symbol": "TMF00",
                   "execution_mode": "paper", "current_real_net_qty": 0, "target_net_qty": 0,
                   "app_version": "2.19.1", "capital_api_version": "2.13.57",
                   "sleeves": [{"sleeve_id": s, "strategy_name": "Demo", "execution_mode": "paper",
                                "virtual_position": 0, "trades": 0} for s in ("alpha", "bravo")]}, f)


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as root:
        bots = os.path.join(root, "data", "live")
        make_bot(bots, "TMF00_alpha", mode="paper", pnl=[420, -180, 260])
        make_bot(bots, "TMF00_bravo", mode="paper", pnl=[-300, 150])
        make_portfolio(root)
        sys.exit(server.main(["--port", str(PORT), "--base-dir", bots]))
