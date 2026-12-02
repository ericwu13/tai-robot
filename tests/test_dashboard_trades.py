"""Fleet trade list and the real-order tile split (#396 server)."""

from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime

import pytest

from scripts.dashboard import real_pnl, server, snapshot
from scripts.monitor.common import TZ_TPE
from tests.test_dashboard import NOW, _alive, _trade, make_bot
from tests.test_dashboard_real_pnl import PV, trade

DAY = datetime(2026, 10, 23, 15, 0, tzinfo=TZ_TPE)


def test_summarize_splits_real_and_estimated_without_dropping_keys():
    real = trade(side="SHORT", entry=45000, exit_=44900, real_entry=44980, real_exit=44921,
                 real_entry_dt="2026-10-20 09:00:02", real_exit_dt="2026-10-20 13:43:03")
    estimated = trade(side="SHORT", entry=45000, exit_=44900, real_entry=44980, real_exit=0,
                      real_entry_dt="2026-10-20 09:00:02")
    summary = real_pnl.summarize([real, estimated], PV, DAY)
    assert summary is not None
    for key in ("pnl_total", "pnl_today", "pnl_today_real", "trades_today_real",
                "sim_pnl_same_trades", "slippage_total", "trades", "trades_today",
                "estimated", "unreliable", "missing", "trusted_from"):
        assert key in summary
    assert summary["pnl_real_only"] + summary["pnl_estimated"] == summary["pnl_total"]
    assert summary["pnl_real_only"] == (44980 - 44921) * PV
    assert summary["estimated"] == 1 and summary["trades"] == 2


def test_is_real_order_bot_matches_running_or_lagging_non_paper():
    """HUNG / NO_HEARTBEAT / stopped / retired-saved modes are not counted.

    The page predicate is the same rule; both are checked against one table.
    """
    cases = [
        ({"state": "RUNNING", "trading_mode": "auto"}, True),
        ({"state": "LAGGING", "trading_mode": "semi_auto"}, True),
        ({"state": "RUNNING", "trading_mode": "paper"}, False),
        ({"state": "RUNNING", "trading_mode": ""}, False),
        ({"state": "RUNNING"}, False),
        ({"state": "STOPPED", "trading_mode": "auto"}, False),
        ({"state": "HUNG", "trading_mode": "auto"}, False),
        ({"state": "NO_HEARTBEAT", "trading_mode": "auto"}, False),
        ({"state": "CRASHED", "trading_mode": "semi_auto"}, False),
    ]
    for summary, want in cases:
        assert snapshot.is_real_order_bot(summary) is want

    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    start = html.find("function isRealOrderBot")
    assert start >= 0
    body = html[start:html.find("\n}", start)]
    assert '=== "RUNNING"' in body and '=== "LAGGING"' in body
    assert '!== "paper"' in body


def test_fleet_trades_one_day_strategy_and_tile_parity(tmp_path):
    base = tmp_path / "live"
    live = make_bot(base, trades=[
        _trade(500, "2026-10-26 09:30:00") | {"strategy": "LegShort"},
        _trade(-200, "2026-10-26 09:50:00"),
        _trade(1000, "2026-10-23 13:40:00") | {"strategy": "OldLeg"},
    ])
    sess = json.loads((live / "session.json").read_text(encoding="utf-8"))
    sess["trading_mode"] = "auto"
    (live / "session.json").write_text(json.dumps(sess), encoding="utf-8")
    other = make_bot(base, name="TX00_beta", trades=[_trade(100, "2026-10-26 10:05:00")])
    retired = make_bot(base, name="TMF00_old", lock_pid=None, hb_age_s=None,
                       trades=[_trade(9000, "2026-10-26 09:10:00")])
    old = NOW.timestamp() - 30 * 86400
    for name in os.listdir(retired):
        os.utime(retired / name, (old, old))
    snapshot._stat_cache.clear()

    payload = snapshot.fleet_trades(NOW, str(base), pid_alive_fn=_alive)
    assert payload["session"]
    assert payload["include_retired"] is False
    ids = {row["bot_id"] for row in payload["trades"]}
    assert live.name in ids and other.name in ids and retired.name not in ids
    assert all(row["exit_dt"].startswith("2026-10-26") for row in payload["trades"])
    by_strategy = {row["strategy"] for row in payload["trades"] if row["bot_id"] == live.name}
    assert "LegShort" in by_strategy
    # Empty per-trade strategy falls back to the bot summary label.
    assert "Demo" in by_strategy
    assert "OldLeg" not in by_strategy
    bots = snapshot.fleet(NOW, str(base), pid_alive_fn=_alive)["bots"]
    included = [b for b in bots if b.get("active", True)]
    assert payload["sim_pnl"] == sum(b["pnl_today"] for b in included)
    assert payload["count"] == sum(b["trades_today"] for b in included)

    with_retired = snapshot.fleet_trades(NOW, str(base), include_retired=True, pid_alive_fn=_alive)
    assert retired.name in {row["bot_id"] for row in with_retired["trades"]}
    assert with_retired["sim_pnl"] == sum(b["pnl_today"] for b in bots)

    from scripts.dashboard.pnl_history import _SessionOf
    old_day = _SessionOf()("2026-10-23 13:40:00")
    bad = snapshot.fleet_trades(NOW, str(base), session=old_day, pid_alive_fn=_alive)
    assert [row["strategy"] for row in bad["trades"]] == ["OldLeg"]
    assert bad["sim_pnl"] == 1000


@pytest.fixture
def live_server(tmp_path, monkeypatch):
    base = tmp_path / "live"
    make_bot(base, trades=[_trade(500, "2026-10-26 09:30:00")])
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(base))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server.DashboardHandler, "host_label", "Steven")
    monkeypatch.setattr(server, "now_tpe", lambda: NOW)
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, r.read()


def test_trades_route_validates_session_and_host(live_server):
    status, body = _get(live_server + "/api/trades")
    assert status == 200
    payload = json.loads(body)
    assert payload["count"] == 1 and payload["sim_pnl"] == 500
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(live_server + "/api/trades?session=yesterday")
    assert exc.value.code == 400
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(live_server + "/api/trades", headers={"Host": "attacker.example"})
    assert exc.value.code == 403
    src = open(server.__file__, encoding="utf-8").read()
    assert "_ck(lang," in src
    assert server._ck("en", "trades", "", False) != server._ck("zh", "trades", "", False)
