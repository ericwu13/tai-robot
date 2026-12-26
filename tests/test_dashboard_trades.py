"""Fleet trade list of one trading day (GET /api/trades).

One trading day, every bot, built from ``_trade_row`` and ``_SessionOf``.
The sim total equals the sum of ``bot_summary`` ``pnl_today`` over the same
bots. ``summarize`` splits ``pnl_total`` into real and estimated without
changing it.
"""
from __future__ import annotations

import json
import os
import threading
import urllib.error
import urllib.request
from datetime import datetime

import pytest

from scripts.dashboard import pnl_history, real_pnl, server, snapshot
from scripts.monitor.common import TZ_TPE

PV = 10
# Friday day session: the trading day opened Thursday 2026-11-05 15:00.
NOW = datetime(2026, 11, 6, 10, 0, tzinfo=TZ_TPE)
TODAY = "2026-11-05"


def _never_alive(pid):
    return False


def _trade(exit_dt, pnl, *, strategy=None, source="paper"):
    row = {"side": "LONG", "qty": 1, "entry_price": 45000,
           "exit_price": 45000 + pnl // PV, "entry_dt": exit_dt,
           "exit_dt": exit_dt, "pnl": pnl, "exit_tag": "tp", "source": source}
    if strategy is not None:
        row["strategy"] = strategy
    return row


def _bot(base, name, trades, *, strategy="Demo", regime=None, mode="paper",
         retired=False):
    d = base / name
    d.mkdir(parents=True)
    sess = {"strategy": strategy, "symbol": name.split("_")[0],
            "bot_name": name.split("_", 1)[1], "point_value": PV,
            "target_interval": 60, "trading_mode": mode,
            "broker": {"trades": trades, "position_size": 0, "point_value": PV}}
    if regime:
        sess["regime_mode"] = True
        sess["long_strategy"], sess["short_strategy"] = regime
    (d / "session.json").write_text(json.dumps(sess), encoding="utf-8")
    if retired:
        old = NOW.timestamp() - 30 * 86400
        for f in d.iterdir():
            os.utime(f, (old, old))
    return d


def _tile_pnl(base, *, include_retired: bool) -> int:
    """Sum of ``pnl_today`` over the bots the list is allowed to use."""
    total = 0
    for d in snapshot.discover_bot_dirs(str(base)):
        summary = snapshot.bot_summary(NOW, d, pid_alive_fn=_never_alive)
        if include_retired or summary.get("active", True):
            total += summary["pnl_today"]
    return total


def _fleet(base, **kwargs):
    return snapshot.fleet_trades(NOW, str(base), pid_alive_fn=_never_alive, **kwargs)


# ── row shape ──────────────────────────────────────────────────────────

def test_trade_row_strategy_is_the_leg_or_the_bot_label():
    leg = snapshot._trade_row(_trade("2026-11-05 21:00", 10, strategy="LongLeg"))
    assert leg["strategy"] == "LongLeg"
    assert leg["side"] == "LONG"
    blank = snapshot._trade_row(_trade("2026-11-05 21:00", 10))
    assert blank["strategy"] == ""
    filled = snapshot._trade_row(_trade("2026-11-05 21:00", 10),
                                 strategy_label="Regime L=LongLeg S=ShortLeg")
    assert filled["strategy"] == "Regime L=LongLeg S=ShortLeg"
    kept = snapshot._trade_row(
        _trade("2026-11-05 21:00", 10, strategy="LongLeg"),
        strategy_label="Regime L=LongLeg S=ShortLeg")
    assert kept["strategy"] == "LongLeg"


# ── fleet_trades ───────────────────────────────────────────────────────

def _layout(base):
    """Two live bots and one retired folder. Today's sim total is 900
    without the retired bot and 5900 with it."""
    _bot(base, "TMF00_regime", [
        _trade("2026-11-05 21:00", 1000, strategy="LongLeg"),
        _trade("2026-11-06 09:30", 200, strategy=""),          # empty leg → bot label
        _trade("2026-11-05 10:00", 50, strategy="OldLeg"),     # previous trading day
    ], regime=("LongLeg", "ShortLeg"), mode="auto")
    _bot(base, "TXF00_plain", [
        _trade("2026-11-06 11:00", -300),                      # no strategy key
        _trade("2026-11-04 22:00", 80, strategy="DemoStrat"),  # session 2026-11-04
    ], strategy="DemoStrat", mode="paper")
    _bot(base, "TMF00_old", [
        _trade("2026-11-05 18:00", 5000, strategy="Gone"),
    ], strategy="Gone", mode="auto", retired=True)


def test_fleet_trades_one_day_keeps_the_leg_and_skips_retired(tmp_path):
    _layout(tmp_path)
    got = _fleet(tmp_path)
    assert got["session"] == TODAY
    assert [(r["bot_id"], r["strategy"], r["pnl"], r["trading_mode"])
            for r in got["trades"]] == [
        ("TXF00_plain", "DemoStrat", -300, "paper"),
        ("TMF00_regime", "Regime L=LongLeg S=ShortLeg", 200, "auto"),
        ("TMF00_regime", "LongLeg", 1000, "auto"),
    ]
    assert all(r["session"] == TODAY for r in got["trades"])
    assert all("real_status" in r for r in got["trades"])
    assert got["count"] == 3 and got["sim_pnl"] == 900

    with_old = _fleet(tmp_path, include_retired=True)
    assert [(r["bot_id"], r["strategy"], r["pnl"]) for r in with_old["trades"]] == [
        ("TXF00_plain", "DemoStrat", -300),
        ("TMF00_regime", "Regime L=LongLeg S=ShortLeg", 200),
        ("TMF00_regime", "LongLeg", 1000),
        ("TMF00_old", "Gone", 5000),
    ]
    assert with_old["sim_pnl"] == 5900

    earlier = _fleet(tmp_path, session="2026-11-04")
    assert [(r["bot_id"], r["pnl"]) for r in earlier["trades"]] == [
        ("TMF00_regime", 50),
        ("TXF00_plain", 80),
    ]
    assert earlier["sim_pnl"] == 130
    assert earlier["sim_pnl"] != got["sim_pnl"]


def test_fleet_trades_header_matches_pnl_today(tmp_path):
    _layout(tmp_path)
    got = _fleet(tmp_path)
    assert got["sim_pnl"] == sum(r["pnl"] for r in got["trades"])
    assert got["sim_pnl"] == _tile_pnl(tmp_path, include_retired=False) == 900
    with_old = _fleet(tmp_path, include_retired=True)
    assert with_old["sim_pnl"] == _tile_pnl(tmp_path, include_retired=True) == 5900


def test_fleet_trades_skips_a_broken_bot(tmp_path):
    _bot(tmp_path, "TXF00_plain", [_trade("2026-11-06 11:00", -300)],
         strategy="DemoStrat")
    bad = tmp_path / "TMF00_bad"
    bad.mkdir()
    (bad / "session.json").write_text("{not json", encoding="utf-8")
    got = _fleet(tmp_path)
    assert [r["bot_id"] for r in got["trades"]] == ["TXF00_plain"]
    assert got["sim_pnl"] == _tile_pnl(tmp_path, include_retired=False)


def test_explicit_session_uses_the_same_day_rule_as_the_chart(tmp_path):
    """The label is ``_SessionOf``, not the calendar date of the exit."""
    _bot(tmp_path, "TXF00_plain", [
        _trade("2026-11-05 02:10", 15, strategy="DemoStrat"),  # after midnight, still 11-04
    ], strategy="DemoStrat")
    assert pnl_history._SessionOf()("2026-11-05 02:10") == "2026-11-04"
    got = _fleet(tmp_path, session="2026-11-04")
    assert [r["pnl"] for r in got["trades"]] == [15]
    assert _fleet(tmp_path)["trades"] == []


# ── summarize split ────────────────────────────────────────────────────

def _real_trade(**kwargs):
    """SHORT, sim exit 44900 → sim pnl +1000 at PV 10. Overrides select the
    real-price case."""
    side = "SHORT"
    entry, exit_ = 45000, kwargs.pop("exit_", 44900)
    t = {"side": side, "qty": 1, "entry_price": entry, "exit_price": exit_,
         "pnl": (entry - exit_) * PV, "entry_dt": "2026-10-26 09:00:00",
         "exit_dt": "2026-10-26 10:00:00", "source": "real",
         "real_entry_price": kwargs.pop("real_entry", 0),
         "real_exit_price": kwargs.pop("real_exit", 0)}
    t.update(kwargs)
    return t


def test_summarize_real_only_plus_estimated_equals_pnl_total():
    trades = [
        _real_trade(real_entry=45000, real_exit=44950),   # real +500
        _real_trade(real_entry=45000, real_exit=0),       # estimated +1000 (sim exit)
        _real_trade(real_entry=45000, real_exit=200),     # unreliable, not counted
        _real_trade(),                                    # missing, not counted
    ]
    s = real_pnl.summarize(trades, PV, NOW)
    assert s["pnl_real_only"] == 500 - 48          # net of fee and tax
    assert s["pnl_estimated"] == 1000 - 48
    assert s["pnl_real_only"] + s["pnl_estimated"] == s["pnl_total"] == 1500 - 96
    # Existing keys stay, and the counted split does not absorb exclusions.
    for key in ("pnl_today", "pnl_today_real", "trades_today_real",
                "sim_pnl_same_trades", "slippage_total", "trades", "trades_today",
                "estimated", "unreliable", "missing", "trusted_from"):
        assert key in s
    assert (s["estimated"], s["unreliable"], s["missing"]) == (1, 1, 1)
    assert s["trades"] == 2


# ── HTTP ───────────────────────────────────────────────────────────────

@pytest.fixture
def trades_server(tmp_path, monkeypatch):
    _layout(tmp_path)
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(tmp_path))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server, "now_tpe", lambda: NOW)
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _get(url, headers=None):
    req = urllib.request.Request(url, headers=headers or {})
    with urllib.request.urlopen(req, timeout=10) as r:
        ctype = r.headers.get("Content-Type") or ""
        body = r.read()
        return r.status, ctype, body


def _json(url, headers=None):
    status, ctype, body = _get(url, headers)
    assert status == 200 and ctype.startswith("application/json")
    return json.loads(body)


def test_api_trades_day_strategy_and_retired_filter(trades_server):
    base = server.DashboardHandler.base_dir
    before = {n: os.path.getmtime(os.path.join(base, n)) for n in os.listdir(base)}
    got = _json(trades_server + "/api/trades")
    assert got["session"] == TODAY
    assert [(r["bot_id"], r["strategy"], r["pnl"]) for r in got["trades"]] == [
        ("TXF00_plain", "DemoStrat", -300),
        ("TMF00_regime", "Regime L=LongLeg S=ShortLeg", 200),
        ("TMF00_regime", "LongLeg", 1000),
    ]
    assert got["sim_pnl"] == sum(r["pnl"] for r in got["trades"]) == 900
    assert "Gone" not in {r["strategy"] for r in got["trades"]}
    retired = _json(trades_server + "/api/trades?retired=1")
    assert retired["sim_pnl"] == 5900
    assert any(r["bot_id"] == "TMF00_old" for r in retired["trades"])
    # Same flag as /pnl-history/fleet: only the exact value "1" includes them.
    assert _json(trades_server + "/api/trades?retired=true")["sim_pnl"] == 900
    named = _json(trades_server + "/api/trades?session=2026-11-04")
    assert named["session"] == "2026-11-04" and named["sim_pnl"] == 130
    blank = _json(trades_server + "/api/trades?session=")
    assert blank["session"] == TODAY and blank["sim_pnl"] == 900
    after = {n: os.path.getmtime(os.path.join(base, n)) for n in os.listdir(base)}
    assert after == before


def test_api_trades_header_matches_the_tile(trades_server):
    base = server.DashboardHandler.base_dir
    got = _json(trades_server + "/api/trades")
    assert got["sim_pnl"] == _tile_pnl(base, include_retired=False)
    got = _json(trades_server + "/api/trades?retired=1")
    assert got["sim_pnl"] == _tile_pnl(base, include_retired=True)


@pytest.mark.parametrize("query", [
    "session=nope",
    "session=2026-11-5",
    "session=20261105",
    "session=../2026-11-05",
    "session=2026-11-05x",
    "session=2026-11-05%20",
])
def test_api_trades_bad_session_is_400(trades_server, query):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(trades_server + "/api/trades?" + query)
    assert exc.value.code == 400
    body = json.loads(exc.value.read().decode("utf-8"))
    assert "session" in body["error"]


def test_api_trades_host_check(trades_server):
    assert _json(trades_server + "/api/trades")["session"] == TODAY
    req = urllib.request.Request(trades_server + "/api/trades?session=2026-11-05",
                                 headers={"Host": "attacker.example"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 403


def test_api_trades_cache_key_includes_session_and_retired(trades_server, monkeypatch):
    keys = []
    cache = server.DashboardHandler.cache
    orig = cache.get

    def wrapped(key, build):
        keys.append(key)
        return orig(key, build)

    monkeypatch.setattr(cache, "get", wrapped)
    _json(trades_server + "/api/trades")
    _json(trades_server + "/api/trades?session=2026-11-04")
    _json(trades_server + "/api/trades?retired=1")
    _json(trades_server + "/api/trades?retired=1&session=2026-11-04")
    assert [k for k in keys if str(k).startswith("trades:")] == [
        "trades::0",
        "trades:2026-11-04:0",
        "trades::1",
        "trades:2026-11-04:1",
    ]
