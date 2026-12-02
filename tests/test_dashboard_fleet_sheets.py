"""Fleet summary sheets (PR-396b, issue #396).

The page has no JS runner. These tests extract the shipped predicates and
run them under node, and a Python mirror of the real-bot count is the
oracle. They fail on a page that still counts every non-paper bot in
``visibleBots()`` and has no sheet.
"""
from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
from datetime import datetime

import pytest

from scripts.dashboard import snapshot
from scripts.monitor.common import TZ_TPE
from tests.test_dashboard import ALIVE_PID, DEAD_PID, NOW, _alive, make_bot
from tests.test_dashboard_i18n import i18n_tables, page_html

# Friday day session. The trading day opened Thursday 2026-11-05 15:00.
DAY_NOW = datetime(2026, 11, 6, 10, 0, tzinfo=TZ_TPE)

# TY's rule: every non-paper bot except stopped (state STOPPED) or retired
# (falsy active, the same check visibleBots uses). HUNG, NO_HEARTBEAT,
# CRASHED, UNKNOWN and a missing state still count.
SHEET_IDS = ["day", "real_bots", "real_pnl"]


def bot_retired(b) -> bool:
    """Python mirror of ``botRetired``: any falsy ``active``, including missing."""
    return not b or not b.get("active")


def counts_as_real_bot(b) -> bool:
    """Python mirror of ``countsAsRealBot``."""
    if bot_retired(b):
        return False
    if b.get("state") == "STOPPED":
        return False
    mode = b.get("trading_mode") or ""
    return bool(mode) and mode != "paper"


def _skip_string(js: str, i: int) -> int:
    q = js[i]
    i += 1
    n = len(js)
    if q != "`":
        while i < n:
            if js[i] == "\\":
                i += 2
                continue
            if js[i] == q:
                return i + 1
            i += 1
        return n
    while i < n:
        if js[i] == "\\":
            i += 2
            continue
        if js[i] == "`":
            return i + 1
        if js[i] == "$" and i + 1 < n and js[i + 1] == "{":
            i += 2
            depth = 1
            while i < n and depth:
                if js[i] in "\"'`":
                    i = _skip_string(js, i)
                    continue
                if js[i] == "{":
                    depth += 1
                elif js[i] == "}":
                    depth -= 1
                i += 1
            continue
        i += 1
    return n


def _fn(html: str, name: str) -> str:
    token = f"function {name}("
    start = html.find(token)
    assert start >= 0, f"{name} missing"
    i = html.find("{", start)
    assert i >= 0, name
    depth = 0
    n = len(html)
    while i < n:
        c = html[i]
        if c in "\"'`":
            i = _skip_string(html, i)
            continue
        if c == "/" and i + 1 < n and html[i + 1] == "/":
            i = html.find("\n", i)
            if i < 0:
                break
            continue
        if c == "/" and i + 1 < n and html[i + 1] == "*":
            i = html.find("*/", i + 2)
            assert i >= 0, name
            i += 2
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                return html[start:i + 1]
        i += 1
    raise AssertionError(f"{name} did not close")


def _const(html: str, name: str):
    m = re.search(rf"const {name} = (\[[^\]]*\]);", html)
    assert m, f"{name} missing"
    return json.loads(m.group(1))


def _node(src: str, data):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    prog = src + (
        "\nconst input = JSON.parse(process.argv[1]);\n"
        "console.log(JSON.stringify(run(input)));\n"
    )
    run = subprocess.run(
        [node, "-e", prog, json.dumps(data)],
        capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _mode(bot_dir, mode: str) -> None:
    path = bot_dir / "session.json"
    data = json.loads(path.read_text(encoding="utf-8"))
    data["trading_mode"] = mode
    path.write_text(json.dumps(data), encoding="utf-8")


def _retire(bot_dir) -> None:
    old = NOW.timestamp() - 30 * 86400
    for dirpath, dirnames, files in os.walk(bot_dir):
        for name in dirnames + files:
            os.utime(os.path.join(dirpath, name), (old, old))
        os.utime(dirpath, (old, old))


def _fleet_dirs(base):
    """One of each state. Stopped and retired auto bots are not real-order
    bots. Hung, no-heartbeat and crashed auto bots are."""
    specs = [
        ("TMF00_run", "auto", dict(lock_pid=ALIVE_PID, hb_age_s=3.0)),
        ("TMF00_lag", "semi_auto", dict(lock_pid=ALIVE_PID, hb_age_s=60.0)),
        ("TMF00_stop", "auto", dict(lock_pid=None, hb_age_s=None)),
        ("TMF00_old", "auto", dict(lock_pid=None, hb_age_s=None)),
        ("TMF00_hung", "auto", dict(lock_pid=ALIVE_PID, hb_age_s=130.0)),
        ("TMF00_nohb", "auto", dict(lock_pid=ALIVE_PID, hb_age_s=None)),
        ("TMF00_paper", "paper", dict(lock_pid=ALIVE_PID, hb_age_s=3.0)),
        ("TMF00_blank", "", dict(lock_pid=ALIVE_PID, hb_age_s=3.0)),
        ("TMF00_crash", "auto", dict(lock_pid=DEAD_PID, hb_age_s=3.0)),
    ]
    for name, mode, kw in specs:
        bot = make_bot(base, name, **kw)
        _mode(bot, mode)
        if name == "TMF00_old":
            _retire(bot)


def _fleet_tiles(html: str) -> str:
    """The summary-tile block inside ``renderFleet``, before the table rows.

    Row clicks that open a bot live further down the method and are not
    tile taps. The first ``renderFleet()`` in the file is a call site.
    """
    start = html.index("\n  renderFleet() {")
    end = html.index('const body = $("fleet")', start)
    return html[start:end]


def _js_counts(html: str, bots) -> list[str]:
    src = _fn(html, "botRetired") + "\n" + _fn(html, "countsAsRealBot") + """
function run(input) {
  return input.bots.filter(countsAsRealBot).map((b) => b.id).sort();
}
"""
    return _node(src, {"bots": bots})


# ── real-bot count ─────────────────────────────────────────────────────

def test_real_bot_count_ignores_stopped_and_retired(tmp_path):
    live = tmp_path / "live"
    _fleet_dirs(live)
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    by_id = {b["id"]: b for b in bots}
    assert by_id["TMF00_run"]["state"] == "RUNNING" and by_id["TMF00_run"]["active"] is True
    assert by_id["TMF00_lag"]["state"] == "LAGGING"
    assert by_id["TMF00_stop"]["state"] == "STOPPED" and by_id["TMF00_stop"]["active"] is True
    assert by_id["TMF00_old"]["state"] == "STOPPED" and by_id["TMF00_old"]["active"] is False
    assert by_id["TMF00_hung"]["state"] == "HUNG"
    assert by_id["TMF00_nohb"]["state"] == "NO_HEARTBEAT"
    assert by_id["TMF00_crash"]["state"] == "CRASHED"
    assert by_id["TMF00_paper"]["trading_mode"] == "paper"
    assert by_id["TMF00_blank"]["trading_mode"] == ""

    # Full fleet, the list visibleBots() returns when 顯示已停用 is checked.
    # Stopped and retired non-paper bots are in that list and must not count.
    expect = sorted(b["id"] for b in bots if counts_as_real_bot(b))
    assert expect == ["TMF00_crash", "TMF00_hung", "TMF00_lag", "TMF00_nohb", "TMF00_run"]
    html = page_html()
    assert "REAL_BOT_STATES" not in html
    assert '["RUNNING", "LAGGING"].includes(b.state)' in _fleet_tiles(html)
    assert _js_counts(html, bots) == expect
    missing = {"id": "TMF00_nostate", "active": True, "trading_mode": "auto"}
    assert _js_counts(html, [missing]) == ["TMF00_nostate"]

    ghost = {"id": "TMF00_ghost", "state": "RUNNING", "active": False,
             "trading_mode": "auto"}
    assert counts_as_real_bot(ghost) is False
    assert _js_counts(html, [ghost]) == []

    block = _fleet_tiles(html)
    assert "countsAsRealBot" in block
    assert "this.fleet.bots" in block
    assert "visibleBots().filter(countsAsRealBot)" not in html
    assert 'filter((b) => b.trading_mode && b.trading_mode !== "paper")' not in html


def _js_pair(html: str, bots, show_retired: bool = False):
    """Run the page's shared retired predicate and ``countsAsRealBot``."""
    assert "function botRetired(" in html, "shared retired predicate missing"
    src = _fn(html, "botRetired") + "\n" + _fn(html, "countsAsRealBot") + """
function run(input) {
  const showRetired = input.showRetired;
  const visible = input.bots.filter((b) => showRetired || !botRetired(b))
    .map((b) => b.id).sort();
  const counted = input.bots.filter(countsAsRealBot).map((b) => b.id).sort();
  const one = input.one;
  return {
    visible: visible,
    counted: counted,
    retired: one ? botRetired(one) : null,
    oneCounted: one ? countsAsRealBot(one) : null,
  };
}
"""
    return _node(src, {"bots": bots, "showRetired": show_retired, "one": None})


def _one(html: str, bot: dict):
    assert "function botRetired(" in html, "shared retired predicate missing"
    src = _fn(html, "botRetired") + "\n" + _fn(html, "countsAsRealBot") + """
function run(input) {
  const b = input.bot;
  const showRetired = input.showRetired;
  return {
    retired: botRetired(b),
    counted: countsAsRealBot(b),
    shownOff: !botRetired(b),
    shownOn: true,
  };
}
"""
    return _node(src, {"bot": bot, "showRetired": True})


def _state_src(html: str) -> str:
    m = re.search(r"const STATE = \{[\s\S]*?\n\};", html)
    assert m, "STATE table missing"
    return m.group(0)


def _js_watch(html: str, bots) -> list[str]:
    src = (_state_src(html) + "\n" + _fn(html, "botRetired") + "\n"
           + _fn(html, "countsAsRealBot") + "\n" + _fn(html, "realBotUnsettled") + """
function run(input) {
  return input.bots.filter(realBotUnsettled).map((b) => b.id).sort();
}
""")
    return _node(src, {"bots": bots})


def test_hung_real_bot_is_counted(tmp_path):
    live = tmp_path / "live"
    _fleet_dirs(live)
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    hung = next(b for b in bots if b["id"] == "TMF00_hung")
    assert hung["state"] == "HUNG" and hung["trading_mode"] == "auto"
    assert hung["active"] is True
    html = page_html()
    assert "TMF00_hung" in _js_pair(html, bots)["counted"]
    # s-bad / s-warn except LAGGING: hung, no heartbeat, crashed, unknown.
    assert _js_watch(html, bots) == ["TMF00_crash", "TMF00_hung", "TMF00_nohb"]
    unknown = {"id": "TMF00_unknown", "state": "UNKNOWN", "active": True,
               "trading_mode": "auto"}
    lag = {"id": "TMF00_lag2", "state": "LAGGING", "active": True,
           "trading_mode": "auto"}
    assert _js_watch(html, [unknown, lag, hung]) == ["TMF00_hung", "TMF00_unknown"]


def test_no_heartbeat_real_bot_is_counted(tmp_path):
    live = tmp_path / "live"
    _fleet_dirs(live)
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    row = next(b for b in bots if b["id"] == "TMF00_nohb")
    assert row["state"] == "NO_HEARTBEAT" and row["trading_mode"] == "auto"
    html = page_html()
    assert "TMF00_nohb" in _js_pair(html, bots)["counted"]


def test_retired_real_bot_is_not_counted_with_show_retired_on_or_off(tmp_path):
    """Retired is the same falsy ``active`` visibleBots already uses.

    The checkbox shows those rows. It does not put them in the count.
    """
    live = tmp_path / "live"
    _fleet_dirs(live)
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    old = next(b for b in bots if b["id"] == "TMF00_old")
    assert old["trading_mode"] == "auto" and old["active"] is False
    html = page_html()
    vis = html[html.index("\n  visibleBots()"):html.index("\n  renderFleet()")]
    assert "botRetired" in vis
    hidden = _js_pair(html, bots, False)
    shown = _js_pair(html, bots, True)
    assert "TMF00_old" not in hidden["visible"]
    assert "TMF00_old" in shown["visible"]
    assert "TMF00_old" not in hidden["counted"]
    assert "TMF00_old" not in shown["counted"]


def test_stopped_real_bot_is_not_counted(tmp_path):
    live = tmp_path / "live"
    _fleet_dirs(live)
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    stopped = next(b for b in bots if b["id"] == "TMF00_stop")
    assert stopped["state"] == "STOPPED" and stopped["active"] is True
    assert stopped["trading_mode"] == "auto"
    html = page_html()
    body = _fn(html, "countsAsRealBot")
    assert 'b.state === "STOPPED"' in body
    assert "REAL_BOT_STATES" not in body
    got = _js_pair(html, bots)
    assert "TMF00_stop" not in got["counted"]
    # The same fleet's hung real bot is in the count. Stopped is the exclusion.
    assert "TMF00_hung" in got["counted"]


def test_undefined_active_is_retired_for_both_predicates():
    """visibleBots treats any falsy active as retired. The count must too."""
    html = page_html()
    bare = {"id": "TMF00_bare", "state": "RUNNING", "trading_mode": "auto"}
    assert "active" not in bare
    got = _one(html, bare)
    assert got["retired"] is True
    assert got["counted"] is False
    assert got["shownOff"] is False
    vis = html[html.index("\n  visibleBots()"):html.index("\n  renderFleet()")]
    assert "!botRetired(b)" in vis


def test_only_three_tiles_have_tap_handlers():
    html = page_html()
    assert _const(html, "FLEET_SHEET_IDS") == SHEET_IDS
    block = _fleet_tiles(html)
    called = re.findall(r'fleetTile\("([^"]+)"', block)
    assert called == [
        "running", "attention", "holding", "real_bots", "unreal",
        "day", "sim", "real_pnl",
    ]
    assert [i for i in called if i in SHEET_IDS] == ["real_bots", "day", "real_pnl"]
    # The handler lives in fleetTile, so a fourth tile cannot grow an
    # inline onclick without this slice noticing.
    assert "onclick" not in block
    # News tiles stay plain tiles. fillSelect() runs before them, so the
    # slice starts at the tile container rather than at renderNews().
    news = html[html.index('$("n-tiles")'):html.index('const body = $("news")')]
    assert "fleetTile(" not in news
    assert "tile(" in news

    src = (
        "function el(tag, props) { return { tag: tag, props: props || {} }; }\n"
        + "const FLEET_SHEET_IDS = " + json.dumps(SHEET_IDS) + ";\n"
        + _fn(html, "fleetTile")
        + """
function run(input) {
  return input.ids.filter((id) => {
    const n = fleetTile(id, "k", "v");
    return !!(n.props && typeof n.props.onclick === "function");
  });
}
"""
    )
    ids = ["running", "attention", "holding", "real_bots", "unreal",
           "day", "sim", "real_pnl", "nope"]
    assert _node(src, {"ids": ids}) == ["real_bots", "day", "real_pnl"]


# ── cumulative tile and its sheet ──────────────────────────────────────

def _tile_real_total(bots) -> int:
    return sum(int(((b.get("real") or {}).get("pnl_total")) or 0) for b in bots)


def test_real_pnl_subline_uses_the_split_and_the_sheet_matches_the_tile():
    html = page_html()
    zh, en = i18n_tables(html)
    assert en["tile.real_split"] == "real {p0} / estimated {p1}"
    assert zh["tile.real_split"]
    assert "本交易日" not in zh["tile.real_split"]
    model_src = _fn(html, "realPnlSheetModel")
    for field in ("pnl_real_only", "pnl_estimated", "pnl_total", "unreliable", "missing"):
        assert field in model_src
    split = _fn(html, "realSplitText")
    assert 't("tile.real_split"' in split
    block = _fleet_tiles(html)
    assert "realSplitText(split.real, split.estimated)" in block
    assert "money(split.total)" in block
    # The tile value stays the counted total. The fees note stays under the split.
    assert 't("real.fees")' in block

    bots = [
        {"id": "b", "bot_name": "Bee", "real": {
            "pnl_total": -200, "pnl_real_only": -200, "pnl_estimated": 0,
            "unreliable": 0, "missing": 0, "trades": 1}},
        {"id": "a", "bot_name": "Aye", "real": {
            "pnl_total": 1500, "pnl_real_only": 500, "pnl_estimated": 1000,
            "unreliable": 1, "missing": 2, "trades": 2}},
        {"id": "c", "bot_name": "See", "real": None},
        {"id": "d", "bot_name": "Dee"},
    ]
    src = model_src + """
function run(input) { return realPnlSheetModel(input.bots); }
"""
    got = _node(src, {"bots": bots})
    assert got["total"] == _tile_real_total(bots) == 1300
    assert got["real"] == 300
    assert got["estimated"] == 1000
    assert got["real"] + got["estimated"] == got["total"]
    # Excluded is a count (unreliable + missing), not an amount in the tile.
    assert got["excluded"] == 3
    assert [r["id"] for r in got["rows"]] == ["a", "b"]
    assert sum(r["total"] for r in got["rows"]) == got["total"]


# ── trading-day sheet ──────────────────────────────────────────────────

def _trade(exit_dt, pnl, **extra):
    row = {"side": "LONG", "qty": 1, "entry_price": 45000,
           "exit_price": 45000 + pnl // 10, "entry_dt": exit_dt,
           "exit_dt": exit_dt, "pnl": pnl, "exit_tag": "tp", "source": "paper",
           "strategy": extra.pop("strategy", "Demo")}
    row.update(extra)
    return row


def _write_bot(base, name, trades, *, mode="paper", retired=False):
    bot = make_bot(base, name, lock_pid=None, hb_age_s=None, trades=trades)
    _mode(bot, mode)
    if retired:
        _retire(bot)
    return bot


def _pnl_today(base, *, include_retired: bool) -> int:
    total = 0
    for d in snapshot.discover_bot_dirs(str(base)):
        summary = snapshot.bot_summary(DAY_NOW, d, pid_alive_fn=_alive)
        if include_retired or summary.get("active", True):
            total += summary["pnl_today"]
    return total


def test_day_sheet_matches_the_tile_and_marks_duplicates(tmp_path):
    live = tmp_path / "live"
    _write_bot(live, "TMF00_live", [
        _trade("2026-11-06 09:30", 1000, strategy="LongLeg"),
        _trade("2026-11-05 10:00", 50, strategy="OldLeg"),  # previous trading day
    ], mode="auto")
    _write_bot(live, "TXF00_stop", [
        _trade("2026-11-06 11:00", -300, strategy="DemoStrat"),
    ], mode="paper")
    _write_bot(live, "TMF00_old", [
        _trade("2026-11-05 18:00", 5000, strategy="Gone"),
    ], mode="auto", retired=True)

    html = page_html()
    assert '$("show-retired").checked ? "?retired=1" : ""' in html
    assert 'this.getJson("/api/trades" + retired)' in html
    assert "this.tradeRow(row)" in html
    # The first "tradeRows(d)" is the call in tradeListRows, above the method.
    trade_row = html[html.index("\n  tradeRow(row)"):html.index("\n  tradeRows(d)")]
    assert "tradeRealCell(row)" in trade_row
    day_fn = html[html.index("\n  daySheet(data)"):html.index("\n  realBotsSheet()")]
    assert "daySheetModel" in day_fn and "money(model.sim)" in day_fn
    assert "fleetTradeRow" in day_fn

    src = _fn(html, "daySheetModel") + """
function run(input) { return daySheetModel(input.trades); }
"""
    for retired in (False, True):
        payload = snapshot.fleet_trades(
            DAY_NOW, str(live), include_retired=retired, pid_alive_fn=_alive)
        got = _node(src, {"trades": payload["trades"]})
        assert got["count"] == len(payload["trades"])
        assert got["sim"] == payload["sim_pnl"] == _pnl_today(live, include_retired=retired)
        assert got["sim"] == sum(t["pnl"] for t in payload["trades"])

    # Same strategy, same entry and exit, two bots: marked, not collapsed.
    # Win/loss follows sim pnl. The short is a sim loss even though its
    # trusted real pnl is positive.
    dup = [
        {"strategy": "Pull", "side": "LONG", "entry_dt": "2026-12-01 21:00",
         "entry_price": 100, "exit_dt": "2026-12-01 21:05", "exit_price": 110,
         "pnl": 50, "real_status": "real", "real_pnl": 40, "bot_id": "A"},
        {"strategy": "Pull", "side": "LONG", "entry_dt": "2026-12-01 21:00",
         "entry_price": 100, "exit_dt": "2026-12-01 21:05", "exit_price": 110,
         "pnl": 50, "real_status": "estimated", "real_pnl": 50, "bot_id": "B"},
        {"strategy": "Pull", "side": "SHORT", "entry_dt": "2026-12-01 22:00",
         "entry_price": 100, "exit_dt": "2026-12-01 22:10", "exit_price": 90,
         "pnl": -20, "real_status": "real", "real_pnl": 5, "bot_id": "A"},
        {"strategy": "Other", "side": "LONG", "entry_dt": "2026-12-01 23:00",
         "entry_price": 1, "exit_dt": "2026-12-01 23:05", "exit_price": 1,
         "pnl": 0, "real_status": "missing", "real_pnl": None, "bot_id": "C"},
    ]
    got = _node(src, {"trades": dup})
    assert got["count"] == 4
    assert got["sim"] == 80
    assert got["realOnly"] == 45
    assert [g["strategy"] for g in got["groups"]] == ["Pull", "Other"]
    pull, other = got["groups"]
    assert [r["bot_id"] for r in pull["win"]] == ["A", "B"]
    assert all(r["duplicate"] for r in pull["win"])
    assert sum(r["pnl"] for r in pull["win"]) == 100
    assert len(pull["loss"]) == 1 and pull["loss"][0]["pnl"] == -20
    assert pull["loss"][0]["real_pnl"] == 5
    assert pull["loss"][0]["duplicate"] is False
    assert len(pull["flat"]) == 0
    assert len(other["flat"]) == 1 and other["flat"][0]["duplicate"] is False
    assert pull["count"] + other["count"] == got["count"]


def test_trading_day_label_count_is_unchanged():
    """No new zh copy of 本交易日. After #403 the file contains the
    substring 8 times (5 table values + 3 comments). PR #405 pins the
    same number; this PR must not bump it."""
    html = page_html()
    assert html.count("本交易日") == 8
    zh, en = i18n_tables(html)
    assert zh["col.day"] == "本交易日"
    assert en["col.day"] == "Trading day (sim)"
    # Exact zh. Dropping or editing either string used to stay green.
    assert zh["trades.no_real"] == "　本交易日無可信實單"
    assert zh["real.day_title"] == "{p0} 筆實單於本交易日平倉（雙邊皆有可信成交價）"
    assert "今日" not in html
    assert "Today" not in html
    # Bucket labels are passed as variables, so the t("...") scan does not
    # see them. They still have to exist in both tables.
    for key in ("sheet.win", "sheet.loss", "sheet.flat", "sheet.dup",
                "sheet.strategy_n", "tile.real_split", "col.trusted",
                "col.estimated", "col.excluded"):
        assert key in zh and key in en
        assert re.findall(r"\{[A-Za-z_][A-Za-z0-9_]*\}", zh[key]) == re.findall(
            r"\{[A-Za-z_][A-Za-z0-9_]*\}", en[key])
