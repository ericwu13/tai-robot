"""損益走勢: cumulative P&L per trading session, sim vs real-only.

A trade belongs to the trading day it exited in (night open 15:00 TPE, on
the TAIFEX calendar). The real-only line counts ``classify() == "real"``
trades only; estimated / unreliable / missing ones are reported beside it.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import tempfile
import threading
import time
import urllib.error
import urllib.request
from datetime import datetime

import pytest

from scripts.dashboard import pnl_history, server, snapshot
from scripts.monitor.common import TZ_TPE

PV = 10                                         # TMF point value
NOW = datetime(2026, 11, 6, 10, 0, tzinfo=TZ_TPE)   # Fri day session → day opened Thu 11-05 15:00


def _trade(exit_dt, pnl, *, real=None, side="LONG", entry=45000, exit_=None,
           real_entry=0, real_exit=0, source="paper"):
    """``real``: None = paper, "real" / "estimated" / "unreliable" / "missing"."""
    exit_ = exit_ if exit_ is not None else entry + (pnl // PV if side == "LONG" else -(pnl // PV))
    t = {"side": side, "entry_dt": exit_dt, "entry_price": entry, "exit_dt": exit_dt,
         "exit_price": exit_, "pnl": pnl, "qty": 1, "source": source}
    if real == "real":
        t.update(source="real", real_entry_price=real_entry or entry,
                 real_exit_price=real_exit or exit_)
    elif real == "estimated":
        t.update(source="real", real_entry_price=real_entry or entry, real_exit_price=0)
    elif real == "unreliable":
        t.update(source="real", real_entry_price=entry, real_exit_price=exit_ + 5000)
    elif real == "missing":
        t.update(source="real")
    return t


def _bot(base, name, trades, *, retired=False, mode="auto"):
    d = base / name
    d.mkdir(parents=True)
    (d / "session.json").write_text(json.dumps({
        "strategy": "Demo", "symbol": name.split("_")[0], "bot_name": name.split("_", 1)[1],
        "point_value": PV, "target_interval": 900, "trading_mode": mode,
        "broker": {"trades": trades, "position_size": 0}}), encoding="utf-8")
    if retired:
        # The age must be relative to the pinned NOW, not the real clock, or the test becomes a date bomb.
        old = NOW.timestamp() - 30 * 86400
        for f in d.iterdir():
            os.utime(f, (old, old))
    return d


def _never_alive(pid):
    return False


# ── session assignment ─────────────────────────────────────────────────

@pytest.mark.parametrize("exit_dt, session", [
    ("2026-11-04 20:30", "2026-11-04"),     # Wed night
    ("2026-11-05 02:10", "2026-11-04"),     # after midnight: same trading day
    ("2026-11-05 10:00", "2026-11-04"),     # Thu day session closes Wed's trading day
    ("2026-11-05 15:05", "2026-11-05"),     # Thu night opens the next one
    ("2026-11-07 03:00", "2026-11-06"),     # Fri night into Sat
    ("2026-11-09 09:00", "2026-11-06"),     # Mon day session: no weekend nights
    ("2026-10-27 10:00", "2026-10-23"),     # Tue after the 10-26 holiday (光復節 observed)
])
def test_trade_is_assigned_to_the_trading_day_it_exited_in(exit_dt, session):
    assert pnl_history._SessionOf()(exit_dt) == session


# ── per-bot cumulative sums ────────────────────────────────────────────

COST = 48      # one TMF round trip near 45,000: 2 × (15 fee + 9 tax)


def test_bot_history_cumulates_sim_and_real_only(tmp_path):
    d = _bot(tmp_path, "TMF00_alpha", [
        _trade("2026-11-04 21:00", 1000, real="real"),                  # real +1000
        _trade("2026-11-05 09:30", -300),                               # paper only
        _trade("2026-11-05 16:00", 500, real="real", real_exit=45040),  # real +400 (slippage)
        _trade("2026-11-05 20:00", 200, real="estimated"),              # NOT on the real line
        _trade("2026-11-06 09:00", -700, real="unreliable"),            # NOT on the real line
        _trade("2026-11-06 09:30", 100, real="missing"),                # NOT on the real line
    ])
    pts = pnl_history.bot_history(NOW, str(d))
    assert [(p["session"], p["trading_day"]) for p in pts] == [
        ("2026-11-04", "2026-11-05"), ("2026-11-05", "2026-11-06")]
    first, second = pts
    assert (first["sim_pnl"], first["sim_cumulative"]) == (700, 700)
    assert (first["real_pnl"], first["real_cumulative"]) == (1000 - COST,) * 2
    assert (second["sim_pnl"], second["sim_cumulative"]) == (100, 800)
    # real-only: the slipped real trade counts at its REAL price (+400);
    # estimated / unreliable / missing do not move the line.
    assert (second["real_pnl"], second["real_cumulative"]) == (400 - COST, 1400 - 2 * COST)
    assert second["real_est_cumulative"] == 1000 + 400 + 200 - 3 * COST
    assert (second["real"], second["estimated"], second["unreliable"], second["missing"]) == (1, 1, 1, 1)
    assert second["trades"] == 4
    assert [p["is_current"] for p in pts] == [False, True]


def test_real_only_line_excludes_estimated_and_unreliable(tmp_path):
    d = _bot(tmp_path, "TMF00_beta", [
        _trade("2026-11-05 16:00", 900, real="estimated"),
        _trade("2026-11-05 17:00", -400, real="unreliable"),
    ])
    [p] = pnl_history.bot_history(NOW, str(d))
    assert p["sim_cumulative"] == 500
    assert p["real_cumulative"] == 0 and p["real"] == 0
    assert p["real_est_cumulative"] == 900 - COST           # estimated only, never unreliable


def test_paper_bot_has_no_real_line(tmp_path):
    d = _bot(tmp_path, "TMF00_paper", [_trade("2026-11-05 16:00", 300)])
    [p] = pnl_history.bot_history(NOW, str(d))
    assert (p["sim_cumulative"], p["real_cumulative"], p["real"]) == (300, 0, 0)


def test_undated_trades_are_skipped_and_empty_bot_is_empty(tmp_path):
    d = _bot(tmp_path, "TMF00_gamma", [_trade("garbage", 999)])
    assert pnl_history.bot_history(NOW, str(d)) == []


# ── fleet ──────────────────────────────────────────────────────────────

def test_fleet_sums_bots_per_session_and_skips_retired(tmp_path):
    _bot(tmp_path, "TMF00_a", [_trade("2026-11-04 21:00", 100, real="real"),
                              _trade("2026-11-05 16:00", 50)])
    _bot(tmp_path, "TXF00_b", [_trade("2026-11-05 17:00", 1000, real="real")])
    _bot(tmp_path, "TMF00_old", [_trade("2026-11-05 18:00", -9999)], retired=True)

    pts = pnl_history.fleet_history(NOW, str(tmp_path), pid_alive_fn=_never_alive)
    assert [(p["session"], p["sim_cumulative"], p["real_cumulative"]) for p in pts] == [
        ("2026-11-04", 100, 100 - COST), ("2026-11-05", 1150, 1100 - 2 * COST)]

    all_ = pnl_history.fleet_history(NOW, str(tmp_path), include_retired=True,
                                     pid_alive_fn=_never_alive)
    assert all_[-1]["sim_cumulative"] == 1150 - 9999


def test_fleet_real_only_drops_only_paper_bots(tmp_path):
    _bot(tmp_path, "TMF00_real", [_trade("2026-11-05 16:00", 100, real="real")], mode="real")
    _bot(tmp_path, "TMF00_auto", [_trade("2026-11-05 16:30", 20)], mode="auto")
    _bot(tmp_path, "TMF00_paper", [_trade("2026-11-05 17:00", 5000)], mode="paper")
    _bot(tmp_path, "TMF00_nomode", [_trade("2026-11-05 17:30", 7000)], mode="")
    _bot(tmp_path, "TMF00_oldreal", [_trade("2026-11-05 18:00", -9999)],
         retired=True, mode="real")

    def last(**kw):
        return pnl_history.fleet_history(NOW, str(tmp_path), pid_alive_fn=_never_alive,
                                         **kw)[-1]["sim_cumulative"]

    assert last() == 100 + 20 + 5000 + 7000
    # No mode (unreadable) is kept: it may be a real bot.
    assert last(real_only=True) == 100 + 20 + 7000
    assert last(real_only=True, include_retired=True) == 100 + 20 + 7000 - 9999


def test_fleet_survives_a_broken_bot(tmp_path):
    _bot(tmp_path, "TMF00_a", [_trade("2026-11-05 16:00", 10)])
    bad = tmp_path / "TMF00_bad"
    bad.mkdir()
    (bad / "session.json").write_text("{not json", encoding="utf-8")
    pts = pnl_history.fleet_history(NOW, str(tmp_path), pid_alive_fn=_never_alive)
    assert [p["sim_cumulative"] for p in pts] == [10]


def test_bot_detail_trades_carry_their_session(tmp_path):
    d = _bot(tmp_path, "TMF00_alpha", [_trade("2026-11-05 02:10", 10)])
    detail = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_never_alive)
    assert detail["trades"][0]["session"] == "2026-11-04"


# ── endpoints ──────────────────────────────────────────────────────────

@pytest.fixture
def pnl_server(tmp_path, monkeypatch):
    _bot(tmp_path, "TMF00_alpha", [_trade("2026-11-04 21:00", 1000, real="real"),
                                  _trade("2026-11-05 16:00", 200, real="estimated")])
    _bot(tmp_path, "TXF00_beta", [_trade("2026-11-05 17:00", -300)])
    _bot(tmp_path, "TMF00_old", [_trade("2026-11-05 18:00", 5000)], retired=True)
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(tmp_path))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server, "now_tpe", lambda: NOW)
    monkeypatch.setattr(snapshot, "pid_alive", _never_alive)
    monkeypatch.setattr(pnl_history.snapshot, "pid_alive", _never_alive)
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        assert r.headers.get("Content-Type").startswith("application/json")
        return json.loads(r.read())


def test_bot_endpoint(pnl_server):
    pts = _get(pnl_server + "/pnl-history/TMF00_alpha")
    assert [(p["session"], p["sim_cumulative"], p["real_cumulative"], p["real_est_cumulative"])
            for p in pts] == [("2026-11-04", 1000, 1000 - COST, 1000 - COST), ("2026-11-05", 1200, 1000 - COST, 1200 - 2 * COST)]
    assert set(pts[0]) >= {"session", "sim_cumulative", "real_cumulative"}


def test_fleet_endpoint_and_retired_toggle(pnl_server):
    pts = _get(pnl_server + "/pnl-history/fleet")
    assert [(p["session"], p["sim_cumulative"]) for p in pts] == [
        ("2026-11-04", 1000), ("2026-11-05", 900)]
    pts = _get(pnl_server + "/pnl-history/fleet?retired=1")
    assert pts[-1]["sim_cumulative"] == 900 + 5000


def test_fleet_endpoint_real_only(pnl_server, tmp_path):
    _bot(tmp_path, "TMF00_paperbot", [_trade("2026-11-05 19:00", 777)], mode="paper")
    pts = _get(pnl_server + "/pnl-history/fleet")
    assert pts[-1]["sim_cumulative"] == 900 + 777
    pts = _get(pnl_server + "/pnl-history/fleet?real=1")
    assert pts[-1]["sim_cumulative"] == 900
    pts = _get(pnl_server + "/pnl-history/fleet?real=1&retired=1")
    assert pts[-1]["sim_cumulative"] == 900 + 5000


@pytest.mark.parametrize("path", ["/pnl-history/nope", "/pnl-history/", "/pnl-history/..%2Fx"])
def test_unknown_bot_is_404(pnl_server, path):
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(pnl_server + path, timeout=10)
    assert exc.value.code == 404


def test_page_has_both_charts(pnl_server):
    with urllib.request.urlopen(pnl_server + "/", timeout=10) as r:
        page = r.read().decode("utf-8")
    assert 'id="f-pnl"' in page and 'id="d-pnl"' in page and "/pnl-history/" in page
    assert "今日" not in page


def _method_body(name: str) -> str:
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    m = re.search(rf"\n  {name}\(", html)
    assert m, f"{name}() not found in index.html"
    start = html.find("{", m.start())
    depth = 0
    for i in range(start, len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                return html[start + 1:i]
    raise AssertionError(f"{name}() body did not close")


def _function_src(name: str) -> str:
    """A top-level ``function name(...) {...}`` of the page, verbatim."""
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    start = html.find(f"\nfunction {name}(")
    assert start >= 0, f"function {name} not found in index.html"
    depth = 0
    for i in range(html.find("{", start), len(html)):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                return html[start + 1:i + 1]
    raise AssertionError(f"function {name} did not close")


def _zh_i18n_runtime() -> str:
    """The page's table and ``t()``, pinned to zh for the legend harness."""
    from tests.test_dashboard_i18n import _skip_string, i18n_block
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    start = html.index("function t(key, params)")
    i = html.index("{", start)
    depth = 0
    while i < len(html):
        c = html[i]
        if c in "\"'`":
            i = _skip_string(html, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                fn = html[start:i + 1]
                break
        i += 1
    else:
        raise AssertionError("function t did not close")
    return i18n_block(html) + "\nlet LANG = \"zh\";\n" + fn + "\n"


def _pnl_legend(points: list[dict], market: dict | None = None, show_market: bool = True) -> dict:
    """Run the shipped ``fillPnl`` + ``pnlHover`` under node and read the legend.

    The chart library is stubbed. What comes back is the legend text and
    whether the solid real series received points — the two decisions the
    legend P3s are about — plus what the 台指期 overlay drew (``market`` is
    an ``/api/pnl-market`` answer; None = not loaded).
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page legend")
    # Legend copy goes through t(). Run it in zh so the phrases below stay
    # the ones the page shows when 中文 is selected (the same strings as before).
    prog = (
        _zh_i18n_runtime()
        +
        "function el(tag, attrs, ...kids) {\n"
        "  const titles = [];\n"
        "  if (attrs && attrs.title) titles.push(attrs.title);\n"
        "  const parts = [];\n"
        "  for (const k of kids) {\n"
        "    if (k == null || k === false) continue;\n"
        "    if (typeof k === 'string' || typeof k === 'number') parts.push(String(k));\n"
        "    else { parts.push(k.text || ''); if (k.titles) titles.push(...k.titles); }\n"
        "  }\n"
        "  return { text: parts.join(''), titles };\n"
        "}\n"
        "function signed(v) {\n"
        "  const n = Math.round(Number(v) || 0);\n"
        "  return { text: (n > 0 ? '+' : '') + String(n), titles: [] };\n"
        "}\n"
        "function fmtInt(n) { return String(Math.round(Number(n) || 0)); }\n"
        f"{_function_src('fillPnlDays')}\n"
        "const nodes = {};\n"
        "function $(id) {\n"
        "  if (!nodes[id]) nodes[id] = { hidden: false, children: [],\n"
        "    replaceChildren(...xs) { this.children = xs; } };\n"
        "  return nodes[id];\n"
        "}\n"
        "const self = {\n"
        "  css(n) { return n === '--up' ? '#00aa00' : n === '--down' ? '#aa0000' : '#888888'; },\n"
        "  rgba(hex, a) { return hex + '/' + a; },\n"
        f"  pnlHover(box, key) {{{_method_body('pnlHover')}\n}},\n"
        f"  fillPnl(box, points, legendId, emptyId, chartId, selected) {{{_method_body('fillPnl')}\n}},\n"
        "};\n"
        "globalThis.requestAnimationFrame = () => 0;\n"
        "const [points, market, showMkt] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const series = () => ({ data: null, markers: null,\n"
        "  setData(d) { this.data = d; }, setMarkers(m) { this.markers = m; } });\n"
        "const opts = {};\n"
        "const box = { sim: series(), real: series(), mkt: series(), market, showMkt,\n"
        "  chart: { timeScale() { return { fitContent() {} }; },\n"
        "           applyOptions(o) { Object.assign(opts, o); } } };\n"
        "self.fillPnl(box, points, 'legend', 'empty', 'chart', null);\n"
        "const kids = nodes.legend.children || [];\n"
        "console.log(JSON.stringify({\n"
        "  sim: box.sim.data || [], mkt: box.mkt.data || [],\n"
        "  leftAxis: !!(opts.leftPriceScale && opts.leftPriceScale.visible),\n"
        "  markers: (box.real.markers || []).concat(box.sim.markers || []),\n"
        "  realPoints: (box.real.data || []).length,\n"
        "  realMarkers: (box.real.markers || []).length,\n"
        "  simMarkers: (box.sim.markers || []).length,\n"
        "  text: kids.map((k) => k.text).join('\\n'),\n"
        "  titles: kids.flatMap((k) => k.titles || []),\n"
        "}));\n"
    )
    # node always writes UTF-8; without encoding= Windows decodes with the
    # locale code page (cp950 on zh-TW) and stdout comes back None.
    # A temp file, not node -e: the language table is larger than Windows'
    # command-line limit.
    fd, name = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prog)
        run = subprocess.run([node, name, json.dumps([points, market, show_market])],
                             capture_output=True, text=True, encoding="utf-8",
                             timeout=30)
    finally:
        os.remove(name)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _legend_point(**over) -> dict:
    point = {
        "session": "2026-11-04", "sim_cumulative": 1000, "real_cumulative": 0,
        "real_est_cumulative": 0, "sim_pnl": 1000, "real_pnl": 0, "real_est_pnl": 0,
        "trades": 1, "real": 0, "estimated": 0, "unreliable": 0, "missing": 0,
        "is_current": True,
    }
    point.update(over)
    return point


def test_pnl_legend_says_cumulative_is_since_this_deploy():
    """The 累計 label is this deploy's session.json, not the bot's whole life."""
    from tests.test_dashboard_i18n import i18n_tables, page_html
    html = page_html()
    assert 'data-i18n="detail.pnl_title" data-i18n-title="detail.pnl_hint"' in html
    assert i18n_tables(html)[0]["detail.pnl_hint"].startswith("自本次部署起")
    # The estimate is named only when it differs from the real line.
    got = _pnl_legend([_legend_point(real=1, real_cumulative=1000, real_est_cumulative=1000)])
    assert "含估算" not in got["text"]


@pytest.mark.parametrize("counts, solid_line, phrase", [
    ({"real": 2, "real_cumulative": 400, "real_est_cumulative": 400}, True, "實單 "),
    ({"estimated": 1, "real_est_cumulative": 80}, False, "含估算"),
    ({"unreliable": 1}, False, "未計入實單線"),
    ({"missing": 1}, False, "未計入實單線"),
    ({}, False, "模擬 "),
])
def test_pnl_legend_keys_on_any_real_fill_not_only_trusted_prices(counts, solid_line, phrase):
    """Estimated / unreliable / missing fills are real orders with no trusted price.

    The solid line stays gated on ``real > 0``. The legend keys on
    real + estimated + unreliable + missing, and a bot with none of those
    shows its simulated line only.
    """
    got = _pnl_legend([_legend_point(**counts)])
    assert (got["realPoints"] > 0) is solid_line
    assert (got["realMarkers"] > 0) is solid_line
    assert phrase in got["text"]
    if not solid_line:
        assert "無實單交易" not in got["text"]
    if not counts:
        assert "實單" not in got["text"]


# ── 台指期 overlay (/api/pnl-market) ───────────────────────────────────

def _bars(bot_dir, rows: list[str]):
    """1-min bars ``"YYYY-MM-DD HH:MM,o,h,l,c"`` into per-calendar-day files."""
    by_day: dict[str, list[str]] = {}
    for r in rows:
        by_day.setdefault(r[:10].replace("-", ""), []).append(r + ",1")
    for day, lines in by_day.items():
        (bot_dir / f"bars_1m_{day}.csv").write_text(
            "datetime,open,high,low,close,volume\n" + "\n".join(lines) + "\n", encoding="utf-8")


# Tue's trading day ends Wed 13:45; Wed's runs Wed 15:00 → Thu 13:45, and so on.
WEEK = [
    "2026-11-04 13:44,99,100,98,100",        # Tue 11-03's close: the first change's baseline
    "2026-11-04 15:00,101,102,100,101",      # Wed night open
    "2026-11-04 23:00,104,106,104,105",
    "2026-11-05 02:00,104,104,103,103",      # after midnight: still Wed's trading day
    "2026-11-05 09:00,103,110,103,109",
    "2026-11-05 13:44,109,109,107,108",      # Wed's close
    "2026-11-05 15:00,108,109,108,109",      # Thu night open
    "2026-11-06 13:44,119,121,118,120",      # Thu's close
    "2026-11-06 15:00,121,121,120,121",      # Fri night ...
    "2026-11-07 04:59,120,120,119,119",      # ... into Sat
    "2026-11-09 13:44,124,126,124,125",      # ... closes Mon 13:45: no weekend nights
]


def _days(base, since="2026-11-04", symbol=""):
    return pnl_history.market(NOW, str(base), symbol, since)


def test_market_trading_day_runs_night_open_to_day_close(tmp_path):
    _bars(_bot(tmp_path, "TMF00_a", []), WEEK)
    got = _days(tmp_path)
    assert got["symbol"] == "TMF00"
    assert [(d["session"], d["open"], d["high"], d["low"], d["close"], d["change"])
            for d in got["days"]] == [
        ("2026-11-04", 101, 110, 100, 108, 8),     # 108 vs Tue's 100, read from before `since`
        ("2026-11-05", 108, 121, 108, 120, 12),
        ("2026-11-06", 121, 126, 119, 125, 5),     # Fri night + Mon day
    ]
    assert got["days"][0]["change_pct"] == 8.0
    # NOW is Fri 10:00: Thu night's trading day is the one in progress.
    assert [d["session"] for d in got["days"] if d["is_current"]] == ["2026-11-05"]


def test_market_labels_match_the_pnl_points():
    """Every exit time and every bar inside one trading day share its label."""
    of = pnl_history._SessionOf()
    for row in WEEK[1:]:
        assert of(row[:16]) == pnl_history._SessionOf().of(
            datetime.strptime(row[:16], "%Y-%m-%d %H:%M"))


def test_market_change_spans_a_weekend_and_a_holiday(tmp_path):
    _bars(_bot(tmp_path, "TX00_a", []), [
        "2026-10-23 13:44,199,200,199,200",     # Thu 10-22's close
        "2026-10-23 15:00,201,202,201,201",     # Fri night; Mon 10-26 is closed (光復節 observed)
        "2026-10-27 13:44,209,210,209,210",     # ... so it closes Tue 13:45
        "2026-10-27 15:00,211,211,211,211",
        "2026-10-28 13:44,214,215,214,215",
    ])
    got = _days(tmp_path, since="2026-10-23")["days"]
    assert [(d["session"], d["close"], d["change"]) for d in got] == [
        ("2026-10-23", 210, 10), ("2026-10-27", 215, 5)]


def test_market_change_is_unknown_after_a_day_with_no_bars(tmp_path):
    """A gap is not a one-day move: no change rather than a multi-day one."""
    _bars(_bot(tmp_path, "TMF00_a", []), [r for r in WEEK if not (
        "2026-11-05 15:00" <= r[:16] < "2026-11-06 15:00")])     # Thu's trading day missing
    got = {d["session"]: d for d in _days(tmp_path)["days"]}
    assert "2026-11-05" not in got
    assert got["2026-11-06"]["change"] is None and got["2026-11-06"]["change_pct"] is None
    assert got["2026-11-06"]["close"] == 125


def test_market_merges_bots_on_one_symbol_and_prefers_the_asked_one(tmp_path):
    _bars(_bot(tmp_path, "TMF00_a", []), WEEK[:6])          # stopped Thu
    _bars(_bot(tmp_path, "TMF00_b", []), WEEK[5:])          # deployed Thu
    _bars(_bot(tmp_path, "TX00_c", []), ["2026-11-05 09:00,1,1,1,1"])
    got = _days(tmp_path, symbol="TMF00")
    assert got["symbol"] == "TMF00"
    assert [d["close"] for d in got["days"]] == [108, 120, 125]
    assert _days(tmp_path, symbol="TX00")["symbol"] == "TX00"
    assert _days(tmp_path, symbol="NOPE")["symbol"] == "TMF00"   # most days wins
    assert _days(tmp_path, since="2026-13-40")["days"] == []


def test_market_endpoint(pnl_server, tmp_path):
    _bars(tmp_path / "TMF00_alpha", WEEK)
    got = _get(pnl_server + "/api/pnl-market?since=2026-11-04&symbol=TMF00")
    assert got["symbol"] == "TMF00" and len(got["days"]) == 3
    for bad in ("", "?since=2026-11-4", "?since=2026-11-04&symbol=TMF-00",
                "?since=2026-11-04%2F..&symbol="):
        with pytest.raises(urllib.error.HTTPError) as exc:
            urllib.request.urlopen(pnl_server + "/api/pnl-market" + bad, timeout=10)
        assert exc.value.code == 400


MARKET = {"symbol": "TMF00", "days": [
    {"session": "2026-11-04", "open": 101, "high": 110, "low": 100, "close": 108,
     "change": 8, "change_pct": 8.0, "is_current": False},
    {"session": "2026-11-05", "open": 108, "high": 121, "low": 108, "close": 120,
     "change": 12, "change_pct": 11.11, "is_current": False},
    {"session": "2026-11-06", "open": 121, "high": 126, "low": 119, "close": 117,
     "change": -3, "change_pct": -2.5, "is_current": False},
    {"session": "2026-11-09", "open": 117, "high": 118, "low": 110, "close": 112,
     "change": None, "change_pct": None, "is_current": True},
]}


def test_overlay_draws_every_market_day_and_carries_pnl_flat():
    pts = [_legend_point(session="2026-11-04", sim_cumulative=1000, is_current=False),
           _legend_point(session="2026-11-06", sim_cumulative=700, sim_pnl=-300, is_current=False)]
    got = _pnl_legend(pts, MARKET)
    assert [(p["time"], p["value"]) for p in got["sim"]] == [
        ("2026-11-04", 1000), ("2026-11-05", 1000), ("2026-11-06", 700), ("2026-11-09", 700)]
    assert [c["time"] for c in got["mkt"]] == ["2026-11-04", "2026-11-05", "2026-11-06", "2026-11-09"]
    assert got["leftAxis"] is True
    # The current-day marker moves to the quiet day the market says is current.
    assert [m["time"] for m in got["markers"] if m["shape"] == "circle"] == ["2026-11-09"]
    # Not hovering: the newest day; a missing previous close shows no change.
    assert "TMF00" in got["text"] and "112" in got["text"] and "漲跌 —" in got["text"]


def test_switching_the_colours_recolours_the_charts_that_stay():
    """The K line and P&L charts are built once, so their series must take the new colours."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    prog = (
        "const series = () => ({ got: null, applyOptions(o) { this.got = o; } });\n"
        "const box = (day) => ({ mkt: series(), sim: series(), real: series(), day });\n"
        "const app = {\n"
        "  chart: {}, candles: series(), equity: series(), pnlChart: box(null), fleetPnlChart: box({}), redrawn: 0,\n"
        "  css(n) { return { '--up': 'UP', '--down': 'DOWN' }[n]; },\n"
        "  rgba(c, a) { return c + a; },\n"
        "  onLangChange() { this.redrawn += 1; },\n"
        f"  candleColors(body = 1, wick = body) {{{_method_body('candleColors')}\n}},\n"
        f"  signColors(a = 1) {{{_method_body('signColors')}\n}},\n"
        f"  onRiseChange() {{{_method_body('onRiseChange')}\n}},\n"
        "};\n"
        "app.onRiseChange();\n"
        "const b = app.pnlChart, f = app.fleetPnlChart;\n"
        "console.log(JSON.stringify([app.candles.got, app.equity.got, b.mkt.got, b.sim.got, b.real.got,\n"
        "  f.mkt.got, f.sim.got, f.real.got, app.redrawn]));\n"
    )
    run = subprocess.run([node, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    candles, equity, mkt, sim, real, fleet_mkt, fleet_sim, fleet_real, redrawn = json.loads(run.stdout)
    assert candles == {"upColor": "UP1", "downColor": "DOWN1", "wickUpColor": "UP1", "wickDownColor": "DOWN1"}
    assert equity == real == {"topLineColor": "UP1", "bottomLineColor": "DOWN1"}
    assert sim == {"topLineColor": "UP0.45", "bottomLineColor": "DOWN0.45"}
    assert mkt == fleet_mkt == {"upColor": "UP0.28", "downColor": "DOWN0.28",
                                "wickUpColor": "UP0.4", "wickDownColor": "DOWN0.4"}
    assert fleet_sim is None and fleet_real is None      # drawn as water
    assert redrawn == 1


def test_overlay_candle_colour_follows_the_change_not_the_open():
    """A gap-down open that rallies yet still closes below yesterday is a 跌
    day: the candle is red, matching the legend's -3, not its open→close."""
    day = dict(MARKET["days"][2], open=110, close=117, change=-3, change_pct=-2.5)
    got = _pnl_legend([_legend_point(session="2026-11-06")], {"symbol": "TX00", "days": [day]})
    assert got["mkt"][0]["color"] == got["mkt"][0]["wickColor"] == "#aa0000/0.28"
    assert "-3" in got["text"]
    # No previous close: the day's own open→close decides.
    got = _pnl_legend([_legend_point(session="2026-11-06")],
                      {"symbol": "TX00", "days": [dict(day, change=None, change_pct=None)]})
    assert got["mkt"][0]["color"] == "#00aa00/0.28"


def test_overlay_off_or_unloaded_leaves_the_chart_as_before():
    pts = [_legend_point(session="2026-11-04"), _legend_point(session="2026-11-06")]
    for market, on in ((MARKET, False), (None, True), ({"symbol": "", "days": []}, True)):
        got = _pnl_legend(pts, market, on)
        assert [p["time"] for p in got["sim"]] == ["2026-11-04", "2026-11-06"]
        assert got["mkt"] == [] and got["leftAxis"] is False
        assert "收 " not in got["text"]


def test_pnl_lines_keep_their_own_range_despite_the_marker():
    """lightweight-charts reserves room above and below any series with a
    marker (本交易日, even inBar), sized from the bar spacing; on the demo
    data that turned a -350..6,690 line into a -9,044..15,595 axis. Both P&L
    series replace that margin with a fixed few pixels and keep the range."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page chart setup")
    prog = (
        "const made = [];\n"
        "const chart = { addCandlestickSeries(o) { made.push(['candle', o]); return {}; },\n"
        "  addBaselineSeries(o) { made.push(['baseline', o]); return {}; },\n"
        "  subscribeCrosshairMove() {}, subscribeClick() {}, timeScale() { return { fitContent() {} }; } };\n"
        "globalThis.LightweightCharts = { createChart() { return chart; } };\n"
        "globalThis.window = { LightweightCharts: true };\n"
        "globalThis.document = { body: {} };\n"
        "globalThis.getComputedStyle = () => ({ fontFamily: 'x' });\n"
        "const self = { css() { return '#888888'; }, rgba(h, a) { return h; }, candleColors() { return {}; }, signColors() { return {}; }, pnlHover() {},\n"
        f"  makePnlChart(container, onClick, opts) {{{_method_body('makePnlChart')}\n}} }};\n"
        "self.makePnlChart({}, null);\n"
        "const wide = () => ({ priceRange: { minValue: -350, maxValue: 6690 }, margins: { above: 60, below: 60 } });\n"
        "console.log(JSON.stringify(made.map(([kind, o]) => [kind, o.priceScaleId || 'right',\n"
        "  o.autoscaleInfoProvider ? [o.autoscaleInfoProvider(wide), o.autoscaleInfoProvider(() => null)] : null])));\n"
    )
    run = subprocess.run([node, "-e", prog], capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    made = json.loads(run.stdout)
    assert [k for k, _, _ in made] == ["candle", "baseline", "baseline"]   # market drawn under
    assert made[0][1] == "left" and made[0][2] is None
    for _, scale, (capped, empty) in made[1:]:
        assert scale == "right"
        assert capped == {"priceRange": {"minValue": -350, "maxValue": 6690},
                          "margins": {"above": 8, "below": 8}}
        assert empty is None


def test_fleet_points_carry_the_account_books_own_net_and_dates(tmp_path):
    """The chart's account figures are 實單帳本's: same days, same net."""
    from scripts.dashboard import real_book
    from tests.test_dashboard_real_book import NOW as BOOK_NOW, _book, _order
    orders = [
        _order("A1", 0, 1, 39000, "2026-12-04 20:00:00"),      # Fri night = Mon 12-07
        _order("A2", 1, 0, 39100, "2026-12-04 21:00:00"),
        _order("B1", 0, -1, 38531, "2026-12-09 09:46:05"),
        _order("B2", -1, 0, 38630, "2026-12-09 13:43:01", source="estimate"),
    ]
    live, _ = _book(tmp_path, orders=orders, sessions=False)
    book = real_book.real_book(BOOK_NOW, str(live))
    pts = pnl_history.fleet_history(BOOK_NOW, str(live))
    assert {p["trading_day"]: p["acct_pnl"] for p in pts} == \
        {d["trading_day"]: d["net_pnl"] for d in book["days"]}
    assert [p["session"] for p in pts] == ["2026-12-04", "2026-12-08"]
    assert [p["trading_day"] for p in pts] == ["2026-12-07", "2026-12-09"]
    assert pts[-1]["acct_cumulative"] == book["period"]["net_pnl"]
    assert pts[-1]["acct_pnl"] == book["today"]["net_pnl"] and pts[-1]["is_current"]
    assert pts[-1]["acct_estimated"] == 1 and pts[-1]["real_pnl"] == 0
