"""Fleet P&L chart: range presets, true cumulative values, zoom/pan restore.

The page has no JS runner, so these tests read ``index.html`` the same way
the other dashboard source tests do, and run the shipped helpers under node.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile

import pytest

from scripts.dashboard import server
from tests.test_dashboard_i18n import i18n_tables, page_html
from tests.test_dashboard_pnl_history import _function_src, _method_body


def _html() -> str:
    return open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()


def _helpers_src() -> str:
    html = _html()
    start = html.index("const FLEET_PNL_RANGE_DAYS")
    end = html.index("function readFleetPnlRange")
    # Include readFleetPnlRange itself.
    depth = 0
    i = html.index("{", end)
    while i < len(html):
        if html[i] == "{":
            depth += 1
        elif html[i] == "}":
            depth -= 1
            if depth == 0:
                return _function_src("bdayKey") + "\n" + html[start:i + 1]
        i += 1
    raise AssertionError("readFleetPnlRange did not close")


def _node(prog: str, arg=None) -> dict | list:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page fleet P&L helpers")
    fd, name = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prog)
        cmd = [node, name]
        if arg is not None:
            cmd.append(json.dumps(arg))
        run = subprocess.run(cmd, capture_output=True, text=True, encoding="utf-8",
                             timeout=30)
    finally:
        os.remove(name)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _sessions(n: int, start="2026-08-03") -> list[dict]:
    """``n`` weekday sessions starting at ``start``, cumulative +100 each day."""
    from datetime import date, timedelta
    d = date.fromisoformat(start)
    out = []
    i = 0
    while len(out) < n:
        if d.weekday() < 5:
            i += 1
            out.append({
                "session": d.isoformat(), "sim_cumulative": i * 100,
                "real_cumulative": i * 40, "real_est_cumulative": i * 40,
                "sim_pnl": 100, "real_pnl": 40, "real_est_pnl": 40,
                "trades": 1, "real": 1, "estimated": 0, "unreliable": 0,
                "missing": 0, "is_current": False,
            })
        d += timedelta(days=1)
    out[-1]["is_current"] = True
    return out


# ── markup + i18n ──────────────────────────────────────────────────────

def test_fleet_pnl_header_has_range_selector_and_reset():
    html = page_html()
    box = html[html.index('id="f-pnl-box"'):html.index('id="f-pnl-empty"')]
    assert 'id="f-pnl-range"' in box
    assert 'data-range="7d"' in box and 'data-range="30d"' in box
    assert 'data-range="90d"' in box and 'data-range="all"' in box
    assert 'data-range="30d" class="on"' in box
    assert 'id="f-pnl-reset"' in box and "hidden" in box[box.index('id="f-pnl-reset"') - 40:]
    zh, en = i18n_tables(html)
    assert zh["pnl.range_7d"] == "近 7 天" and en["pnl.range_7d"] == "Last 7 days"
    assert zh["pnl.range_30d"] == "近 30 天" and en["pnl.range_30d"] == "Last 30 days"
    assert zh["pnl.range_90d"] == "近 90 天" and en["pnl.range_90d"] == "Last 90 days"
    assert zh["pnl.range_all"] == "全部" and en["pnl.range_all"] == "All"
    assert zh["pnl.reset"] == "重置" and en["pnl.reset"] == "Reset"
    assert 'data-i18n="pnl.range_7d"' in box
    assert 'data-i18n="pnl.reset"' in box
    # Bot detail chart stays without the fleet range controls.
    detail = html[html.index('id="d-pnl"') - 400:html.index('id="d-pnl-empty"')]
    assert "f-pnl-range" not in detail and "pnl.range_30d" not in detail


def test_fleet_chart_enables_wheel_zoom_and_keeps_autoscale():
    """#f-pnl gets wheel zoom + drag pan. 4.1.3 autoscales with autoScale:true;
    the series autoscaleInfoProvider keeps the visible window's own min/max."""
    html = _html()
    make = html[html.index("makePnlChart(container, onClick"):]
    make = make[:make.index("fillPnl(box, points")]
    assert "opts && opts.zoom" in make
    assert "mouseWheel: true" in make
    assert "pressedMouseMove: true" in make
    assert "autoScale: true" in make
    assert ".setAutoScale(" not in html
    assert "autoscaleInfoProvider" in make
    assert "priceRange: a.priceRange" in make
    draw = _method_body("drawFleetPnl")
    assert 'makePnlChart($("f-pnl"), null, { zoom: true, day: $("f-pnl-day") })' in draw
    # Bot chart still click-filters a day and does not take the zoom path.
    bot = _method_body("drawPnl")
    assert 'makePnlChart($("d-pnl")' in bot
    assert "zoom: true" not in bot
    fill = html[html.index("fillPnl(box, points"):html.index("pnlHover(box, key)")]
    assert "p.sim_cumulative" in fill and "p.real_cumulative" in fill
    assert "keepView" in fill
    # No rebase of the visible start to 0.
    assert "sim_cumulative -" not in fill and "-= points[0]" not in fill


# ── range window ───────────────────────────────────────────────────────

def test_range_window_uses_calendar_days_and_keeps_short_series():
    pts = _sessions(80, start="2026-08-03")
    short = _sessions(5, start="2026-11-02")
    one = _sessions(1, start="2026-11-04")
    prog = (
        _helpers_src()
        + "const [pts, short, one] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "console.log(JSON.stringify({\n"
        "  d7: fleetPnlWindow(pts, '7d'),\n"
        "  d30: fleetPnlWindow(pts, '30d'),\n"
        "  d90: fleetPnlWindow(pts, '90d'),\n"
        "  all: fleetPnlWindow(pts, 'all'),\n"
        "  bad: fleetPnlWindow(pts, 'nope'),\n"
        "  short30: fleetPnlWindow(short, '30d'),\n"
        "  short90: fleetPnlWindow(short, '90d'),\n"
        "  one: fleetPnlWindow(one, '7d'),\n"
        "  empty: fleetPnlWindow([], '30d'),\n"
        "  last: pts[pts.length - 1].session,\n"
        "  first: pts[0].session,\n"
        "}));\n"
    )
    got = _node(prog, [pts, short, one])
    last = pts[-1]["session"]
    assert got["all"] == {"from": pts[0]["session"], "to": last}
    assert got["d30"]["to"] == last and got["d7"]["to"] == last and got["d90"]["to"] == last
    # Inclusive calendar window: last-6 / last-29 / last-89.
    from datetime import date, timedelta
    end = date.fromisoformat(last)
    assert got["d7"]["from"] >= (end - timedelta(days=6)).isoformat()
    assert got["d30"]["from"] >= (end - timedelta(days=29)).isoformat()
    assert got["d90"]["from"] >= (end - timedelta(days=89)).isoformat()
    assert got["d7"]["from"] > got["d30"]["from"] > got["d90"]["from"]
    assert got["d90"]["from"] >= pts[0]["session"]
    # Unknown key falls back to the 30d default.
    assert got["bad"] == got["d30"]
    # Five trading days: 30d and 90d show the whole short series.
    assert got["short30"] == {"from": short[0]["session"], "to": short[-1]["session"]}
    assert got["short90"] == got["short30"]
    assert got["one"] == {"from": one[0]["session"], "to": one[0]["session"]}
    assert got["empty"] is None


def test_window_does_not_rebase_cumulative_values():
    pts = _sessions(40)
    win = None
    prog = (
        _helpers_src()
        + "const pts = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const win = fleetPnlWindow(pts, '7d');\n"
        "const visible = pts.filter((p) => p.session >= win.from && p.session <= win.to);\n"
        "console.log(JSON.stringify({\n"
        "  win, firstVisible: visible[0].sim_cumulative,\n"
        "  lastVisible: visible[visible.length - 1].sim_cumulative,\n"
        "  firstAll: pts[0].sim_cumulative,\n"
        "  plotted: pts.map((p) => p.sim_cumulative),\n"
        "}));\n"
    )
    got = _node(prog, pts)
    assert got["firstAll"] == 100
    # The visible start keeps the true running total, not 0.
    assert got["firstVisible"] > 100
    assert got["lastVisible"] == pts[-1]["sim_cumulative"]
    assert got["plotted"] == [p["sim_cumulative"] for p in pts]


# ── zoom / refresh / reset ─────────────────────────────────────────────

def _view_prog() -> str:
    methods = [
        "autoscaleFleetPnl", "syncFleetPnlUi", "applyFleetPnlView",
        "onFleetPnlViewChange", "setFleetPnlRange", "resetFleetPnlView",
        "fillPnl",
    ]
    body = "".join(
        f"  {name}({_method_sig(name)}) {{{_method_body(name)}}},\n"
        for name in methods
    )
    return (
        _helpers_src() + "\n"
        "function t(k) { return k; }\n"
        "function fmtInt(n) { return String(n); }\n"
        "function el() { return { text: '', titles: [] }; }\n"
        "function signed(v) { return { text: String(v), titles: [] }; }\n"
        "function fillPnlDays(points) { return points; }\n"
        "const nodes = {\n"
        "  'f-pnl-reset': { hidden: true },\n"
        "  'f-pnl-range': { children: [\n"
        "    { dataset: { range: '7d' }, classList: { toggle() {} } },\n"
        "    { dataset: { range: '30d' }, classList: { toggle() {} } },\n"
        "    { dataset: { range: '90d' }, classList: { toggle() {} } },\n"
        "    { dataset: { range: 'all' }, classList: { toggle() {} } },\n"
        "  ]},\n"
        "  legend: { replaceChildren() {} },\n"
        "  empty: { hidden: false },\n"
        "  chart: { hidden: false },\n"
        "};\n"
        "function $(id) { return nodes[id] || { hidden: false, replaceChildren() {} }; }\n"
        "const rafQ = [];\n"
        "globalThis.requestAnimationFrame = (fn) => { rafQ.push(fn); return rafQ.length; };\n"
        "function flushRaf() { while (rafQ.length) rafQ.shift()(); }\n"
        "function syncVisible(state, pts) {\n"
        "  if (!state.logical || !pts.length) { state.visible = null; return; }\n"
        "  const i0 = Math.max(0, Math.min(pts.length - 1, Math.floor(state.logical.from + 1e-9)));\n"
        "  const i1 = Math.max(0, Math.min(pts.length - 1, Math.ceil(state.logical.to - 1e-9)));\n"
        "  state.visible = { from: pts[i0].session, to: pts[i1].session };\n"
        "}\n"
        "function makeBox() {\n"
        "  const state = { visible: null, logical: null, fits: 0, scales: [] };\n"
        "  const series = () => ({ data: [], setData(d) { this.data = d; }, setMarkers() {} });\n"
        "  const chart = {\n"
        "    timeScale() { return {\n"
        "      fitContent() {\n"
        "        state.fits += 1;\n"
        "        const pts = box.points || [];\n"
        "        state.logical = pts.length ? { from: -0.5, to: pts.length - 0.5 } : null;\n"
        "        syncVisible(state, pts);\n"
        "      },\n"
        "      setVisibleRange(r) {\n"
        "        const pts = box.points || [];\n"
        "        const i0 = Math.max(0, pts.findIndex((p) => p.session === r.from));\n"
        "        let i1 = pts.findIndex((p) => p.session === r.to);\n"
        "        if (i1 < 0) i1 = pts.length - 1;\n"
        "        state.logical = { from: i0, to: i1 };\n"
        "        syncVisible(state, pts);\n"
        "      },\n"
        "      setVisibleLogicalRange(r) {\n"
        "        state.logical = { from: r.from, to: r.to };\n"
        "        syncVisible(state, box.points || []);\n"
        "      },\n"
        "      getVisibleRange() { return state.visible; },\n"
        "      getVisibleLogicalRange() { return state.logical; },\n"
        "      subscribeVisibleLogicalRangeChange() {},\n"
        "    }; },\n"
        "    priceScale(id) { return { applyOptions(o) { state.scales.push([id, o]); } }; },\n"
        "    applyOptions() {},\n"
        "  };\n"
        "  const box = { chart, sim: series(), real: series(), mkt: null, points: [],\n"
        "    market: null, showMkt: false, keepView: true, state };\n"
        "  return box;\n"
        "}\n"
        "const self = {\n"
        "  fleetPnlRange: '30d', fleetPnlCustom: false, fleetPnlSavedLogical: null,\n"
        "  fleetPnlPresetLogical: null, fleetPnlSavedLen: 0, fleetPnlSavedFirst: null,\n"
        "  css() { return '#888888'; }, rgba(h, a) { return h; },\n"
        "  pnlHover() {},\n"
        + body +
        "};\n"
        "const pts = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const box = makeBox();\n"
        "self.fleetPnlChart = box;\n"
        "self.fillPnl(box, pts, 'legend', 'empty', 'chart', null);\n"
        "self.applyFleetPnlView(box);\n"
        "flushRaf();\n"
        "const afterDefault = { range: self.fleetPnlRange, visible: box.state.visible,\n"
        "  custom: self.fleetPnlCustom, resetHidden: nodes['f-pnl-reset'].hidden,\n"
        "  sim: box.sim.data.map((p) => p.value) };\n"
        "self.setFleetPnlRange('7d');\n"
        "flushRaf();\n"
        "const after7 = { range: self.fleetPnlRange, visible: box.state.visible,\n"
        "  custom: self.fleetPnlCustom };\n"
        "// User zooms into a custom window, then a refresh redraws the series.\n"
        "box.ignoreViewChange = false;\n"
        "box.chart.timeScale().setVisibleRange({ from: pts[pts.length-5].session, to: pts[pts.length-2].session });\n"
        "self.onFleetPnlViewChange(box);\n"
        "const afterZoom = { custom: self.fleetPnlCustom, saved: self.fleetPnlSavedLogical,\n"
        "  resetHidden: nodes['f-pnl-reset'].hidden, visible: box.state.visible };\n"
        "self.fillPnl(box, pts, 'legend', 'empty', 'chart', null);\n"
        "self.applyFleetPnlView(box);\n"
        "flushRaf();\n"
        "const afterRefresh = { range: self.fleetPnlRange, custom: self.fleetPnlCustom,\n"
        "  visible: box.state.visible, resetHidden: nodes['f-pnl-reset'].hidden,\n"
        "  sim: box.sim.data.map((p) => p.value) };\n"
        "self.resetFleetPnlView();\n"
        "flushRaf();\n"
        "const afterReset = { range: self.fleetPnlRange, custom: self.fleetPnlCustom,\n"
        "  visible: box.state.visible, resetHidden: nodes['f-pnl-reset'].hidden };\n"
        "self.setFleetPnlRange('all');\n"
        "flushRaf();\n"
        "const afterAll = { visible: box.state.visible, custom: self.fleetPnlCustom };\n"
        "self.fillPnl(box, [], 'legend', 'empty', 'chart', null);\n"
        "self.applyFleetPnlView(box);\n"
        "flushRaf();\n"
        "const afterEmpty = { custom: self.fleetPnlCustom, resetHidden: nodes['f-pnl-reset'].hidden };\n"
        "console.log(JSON.stringify({ afterDefault, after7, afterZoom, afterRefresh,\n"
        "  afterReset, afterAll, afterEmpty, scales: box.state.scales }));\n"
    )


def _method_sig(name: str) -> str:
    html = _html()
    m = __import__("re").search(rf"\n  {name}\(([^)]*)\)", html)
    assert m, name
    return m.group(1)


def test_refresh_keeps_range_and_custom_zoom_reset_restores_preset():
    pts = _sessions(50)
    got = _node(_view_prog(), pts)
    last = pts[-1]["session"]
    # Default 30d window, true cumulative values, Reset hidden.
    assert got["afterDefault"]["range"] == "30d"
    assert got["afterDefault"]["visible"]["to"] == last
    assert got["afterDefault"]["custom"] is False
    assert got["afterDefault"]["resetHidden"] is True
    assert got["afterDefault"]["sim"] == [p["sim_cumulative"] for p in pts]
    assert got["afterDefault"]["sim"][0] == 100
    # Switching to 7d fits that preset and clears custom zoom.
    assert got["after7"]["range"] == "7d"
    assert got["after7"]["visible"]["to"] == last
    assert got["after7"]["visible"]["from"] > got["afterDefault"]["visible"]["from"]
    assert got["after7"]["custom"] is False
    # Custom zoom shows Reset and survives a data refresh.
    assert got["afterZoom"]["custom"] is True
    assert got["afterZoom"]["resetHidden"] is False
    assert got["afterRefresh"]["range"] == "7d"
    assert got["afterRefresh"]["custom"] is True
    assert got["afterRefresh"]["visible"] == got["afterZoom"]["visible"]
    assert got["afterRefresh"]["resetHidden"] is False
    assert got["afterRefresh"]["sim"][0] == 100
    # Reset restores the selected 7d preset and hides the button.
    assert got["afterReset"]["custom"] is False
    assert got["afterReset"]["visible"] == got["after7"]["visible"]
    assert got["afterReset"]["resetHidden"] is True
    # All fits the whole series; empty series hides Reset.
    assert got["afterAll"]["visible"] == {"from": pts[0]["session"], "to": last}
    assert got["afterEmpty"]["custom"] is False
    assert got["afterEmpty"]["resetHidden"] is True
    assert any(scale == "right" and opts.get("autoScale") is True
               for scale, opts in got["scales"])


def test_short_series_and_single_point_fit_the_available_sessions():
    short = _sessions(5, start="2026-11-02")
    one = _sessions(1)
    prog = (
        _helpers_src() + "\n"
        "function $(id) { return { hidden: false, children: [], classList: { toggle() {} } }; }\n"
        "const rafQ = [];\n"
        "globalThis.requestAnimationFrame = (fn) => { rafQ.push(fn); return rafQ.length; };\n"
        "function flushRaf() { while (rafQ.length) rafQ.shift()(); }\n"
        "function makeBox(pts) {\n"
        "  const state = { visible: null, logical: null };\n"
        "  const box = { points: pts, ignoreViewChange: false, state,\n"
        "    chart: { timeScale() { return {\n"
        "      fitContent() {\n"
        "        state.logical = pts.length ? { from: -0.5, to: pts.length - 0.5 } : null;\n"
        "        state.visible = pts.length ? { from: pts[0].session, to: pts[pts.length-1].session } : null;\n"
        "      },\n"
        "      setVisibleRange(r) { state.visible = { from: r.from, to: r.to }; },\n"
        "      setVisibleLogicalRange(r) { state.logical = { from: r.from, to: r.to }; },\n"
        "      getVisibleRange() { return state.visible; },\n"
        "      getVisibleLogicalRange() { return state.logical; },\n"
        "    }; }, priceScale() { return { applyOptions() {} }; } } };\n"
        "  return box;\n"
        "}\n"
        "const self = {\n"
        "  fleetPnlRange: '30d', fleetPnlCustom: false, fleetPnlSavedLogical: null,\n"
        "  fleetPnlPresetLogical: null, fleetPnlSavedLen: 0, fleetPnlSavedFirst: null,\n"
        f"  syncFleetPnlUi() {{{_method_body('syncFleetPnlUi')}\n}},\n"
        f"  autoscaleFleetPnl(box) {{{_method_body('autoscaleFleetPnl')}\n}},\n"
        f"  applyFleetPnlView(box, forcePreset) {{{_method_body('applyFleetPnlView')}\n}},\n"
        "};\n"
        "const [short, one] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const a = makeBox(short); self.applyFleetPnlView(a); flushRaf();\n"
        "self.fleetPnlRange = '90d';\n"
        "const b = makeBox(short); self.applyFleetPnlView(b); flushRaf();\n"
        "self.fleetPnlRange = '7d';\n"
        "const c = makeBox(one); self.applyFleetPnlView(c); flushRaf();\n"
        "console.log(JSON.stringify({\n"
        "  short30: a.state.visible, short90: b.state.visible, one: c.state.visible,\n"
        "}));\n"
    )
    got = _node(prog, [short, one])
    full = {"from": short[0]["session"], "to": short[-1]["session"]}
    assert got["short30"] == full and got["short90"] == full
    assert got["one"] == {"from": one[0]["session"], "to": one[0]["session"]}


def test_fractional_zoom_keeps_same_edge_dates_but_survives_refresh():
    """A small wheel zoom can keep the same first/last visible dates.

    lightweight-charts reports those edge dates from getVisibleRange(), so
    comparing only calendar bounds misses the zoom and the 60 s refresh
    snaps back to the preset. Logical range is fractional and must be kept.
    """
    html = _html()
    apply = _method_body("applyFleetPnlView")
    change = _method_body("onFleetPnlViewChange")
    assert "setVisibleLogicalRange" in apply
    assert "getVisibleLogicalRange" in apply and "getVisibleLogicalRange" in change
    assert "fleetPnlLogicalClose" in change
    assert 'bookRange: "7d"' in html
    assert "fleetPnlSavedLogical" in html

    pts = _sessions(50)
    setup = _view_prog().split("const afterDefault", 1)[0]
    prog = (
        setup
        + "const presetLogical = { ...box.state.logical };\n"
        "const presetDates = { ...box.state.visible };\n"
        "box.ignoreViewChange = false;\n"
        "box.chart.timeScale().setVisibleLogicalRange({\n"
        "  from: presetLogical.from + 0.25, to: presetLogical.to - 0.25 });\n"
        "self.onFleetPnlViewChange(box);\n"
        "const afterFrac = { custom: self.fleetPnlCustom,\n"
        "  resetHidden: nodes['f-pnl-reset'].hidden,\n"
        "  logical: { ...box.state.logical }, visible: { ...box.state.visible } };\n"
        "self.fillPnl(box, pts, 'legend', 'empty', 'chart', null);\n"
        "self.applyFleetPnlView(box);\n"
        "flushRaf();\n"
        "const afterRefresh = { custom: self.fleetPnlCustom,\n"
        "  resetHidden: nodes['f-pnl-reset'].hidden,\n"
        "  logical: { ...box.state.logical } };\n"
        "self.resetFleetPnlView();\n"
        "flushRaf();\n"
        "const afterReset = { custom: self.fleetPnlCustom,\n"
        "  resetHidden: nodes['f-pnl-reset'].hidden,\n"
        "  logical: { ...box.state.logical }, preset: { ...self.fleetPnlPresetLogical } };\n"
        "console.log(JSON.stringify({ presetLogical, presetDates, afterFrac,\n"
        "  afterRefresh, afterReset }));\n"
    )
    got = _node(prog, pts)
    assert got["afterFrac"]["visible"] == got["presetDates"]
    assert got["afterFrac"]["logical"]["from"] == got["presetLogical"]["from"] + 0.25
    assert got["afterFrac"]["logical"]["to"] == got["presetLogical"]["to"] - 0.25
    assert got["afterFrac"]["custom"] is True
    assert got["afterFrac"]["resetHidden"] is False
    assert got["afterRefresh"]["custom"] is True
    assert got["afterRefresh"]["resetHidden"] is False
    assert got["afterRefresh"]["logical"] == got["afterFrac"]["logical"]
    assert got["afterReset"]["custom"] is False
    assert got["afterReset"]["resetHidden"] is True
    assert got["afterReset"]["logical"] == got["presetLogical"]
    assert got["afterReset"]["preset"] == got["presetLogical"]


# ── one book at a time, daily bars, window summary ─────────────────────

def _fns(*names: str) -> str:
    return "".join(_function_src(n) + "\n" for n in names)


def test_fleet_chart_draws_one_book_so_sim_cannot_flatten_real():
    """Sim (every bot) and real (one account) shared an axis: sim at 65,920
    drew a real line that moved 2,000..4,300 as a flat one."""
    pts = _sessions(5)
    for i, p in enumerate(pts):
        p.update(acct_pnl=30 - i, acct_cumulative=30 * (i + 1), acct_trips=1)
    setup = _view_prog().split("self.fleetPnlChart = box;", 1)[0]
    prog = (
        _fns("fleetPnlKeys") + setup
        + "const bars = { data: [], setData(d) { this.data = d; } };\n"
        "box.day = { series: bars, chart: { applyOptions() {} } };\n"
        "for (const s of [box.sim, box.real]) s.applyOptions = function (o) { Object.assign(this, o); };\n"
        "const run = (book, points) => {\n"
        "  box.book = book;\n"
        "  self.fillPnl(box, points, 'legend', 'empty', 'chart', null);\n"
        "  const shown = (s) => (s.visible ? s.data.map((p) => p.value) : []);\n"
        "  return { real: shown(box.real), sim: shown(box.sim), bars: bars.data.map((p) => p.value),\n"
        "    today: bars.data.filter((p) => p.current).length };\n"
        "};\n"
        "const own = pts.map(({ acct_pnl, acct_cumulative, acct_trips, ...p }) => p);\n"
        "console.log(JSON.stringify({ book: run('real', pts), sim: run('sim', pts), own: run('real', own) }));\n"
    )
    got = _node(prog, pts)
    # The account's net figures with a book, trusted real fills without one.
    assert got["book"] == {"real": [p["acct_cumulative"] for p in pts], "sim": [],
                           "bars": [p["acct_pnl"] for p in pts], "today": 1}
    assert got["own"] == {"real": [p["real_cumulative"] for p in pts], "sim": [],
                          "bars": [p["real_pnl"] for p in pts], "today": 1}
    assert got["sim"] == {"real": [], "sim": [p["sim_cumulative"] for p in pts],
                          "bars": [p["sim_pnl"] for p in pts], "today": 1}


def _pnl_day(session: str, **over) -> dict:
    point = {
        "session": session, "sim_cumulative": 0, "real_cumulative": 0,
        "real_est_cumulative": 0, "sim_pnl": 0, "real_pnl": 0, "real_est_pnl": 0,
        "trades": 0, "real": 0, "estimated": 0, "unreliable": 0, "missing": 0,
        "is_current": False,
    }
    point.update(over)
    return point


def test_fill_pnl_days_zeros_coordinator_acct_on_a_quiet_day():
    """A filled quiet day must not inherit the prior day's per-day acct_*.

    Overlaying 台指期 copies ``last`` onto a market day with no P&L point.
    Cumulative account figures stay; that day's own acct_* go to 0 so bars,
    hover, window totals and missing/estimated counts do not double-count.
    """
    pts = [
        _pnl_day("2026-12-07", acct_pnl=1000, acct_gross=1100, acct_trips=2,
                 acct_estimated=1, acct_missing=1, acct_cumulative=1000,
                 acct_gross_cumulative=1100),
        _pnl_day("2026-12-09", acct_pnl=200, acct_gross=250, acct_trips=1,
                 acct_estimated=0, acct_missing=0, acct_cumulative=1200,
                 acct_gross_cumulative=1350, is_current=True),
    ]
    days = [{"session": "2026-12-07"}, {"session": "2026-12-08"},
            {"session": "2026-12-09", "is_current": True}]
    prog = (
        _fns("fillPnlDays", "fleetPnlKeys", "fleetPnlStats")
        + "const [pts, days] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const filled = fillPnlDays(pts, days);\n"
        "const quiet = filled.find((p) => p.session === '2026-12-08');\n"
        "console.log(JSON.stringify({ quiet, total: fleetPnlStats(filled, 'acct_pnl').total,\n"
        "  keys: fleetPnlKeys('real', filled), sessions: filled.map((p) => p.session) }));\n"
    )
    got = _node(prog, [pts, days])
    quiet = got["quiet"]
    assert got["sessions"] == ["2026-12-07", "2026-12-08", "2026-12-09"]
    assert quiet["acct_pnl"] == 0
    assert quiet["acct_gross"] == 0
    assert quiet["acct_trips"] == 0
    assert quiet["acct_estimated"] == 0
    assert quiet["acct_missing"] == 0
    assert quiet["acct_cumulative"] == 1000
    assert quiet["acct_gross_cumulative"] == 1100
    assert quiet["filled"] is True
    assert got["total"] == 1200
    assert got["keys"] == {"day": "acct_pnl", "cum": "acct_cumulative", "net": True}


def test_fill_pnl_days_leaves_acct_undefined_on_a_per_bot_install():
    """A per-bot series has no acct_*. Filling a quiet day must not invent
    ``acct_pnl: 0``, or fleetPnlKeys would treat the install as a coordinator
    and draw the real chart from the wrong fields."""
    pts = [
        _pnl_day("2026-12-07", real_pnl=400, real_cumulative=400, real=1, trades=1),
        _pnl_day("2026-12-09", real_pnl=80, real_cumulative=480, real=1, trades=1,
                 is_current=True),
    ]
    days = [{"session": "2026-12-07"}, {"session": "2026-12-08"},
            {"session": "2026-12-09", "is_current": True}]
    prog = (
        _fns("fillPnlDays", "fleetPnlKeys", "fleetPnlStats")
        + "const [pts, days] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const filled = fillPnlDays(pts, days);\n"
        "const quiet = filled.find((p) => p.session === '2026-12-08');\n"
        "console.log(JSON.stringify({ quiet, hasAcct: Object.prototype.hasOwnProperty.call(quiet, 'acct_pnl'),\n"
        "  keys: fleetPnlKeys('real', filled), total: fleetPnlStats(filled, 'real_pnl').total }));\n"
    )
    got = _node(prog, [pts, days])
    quiet = got["quiet"]
    assert got["hasAcct"] is False
    assert "acct_pnl" not in quiet
    assert quiet["filled"] is True
    assert quiet["real_pnl"] == 0
    assert quiet["real_cumulative"] == 400
    assert got["keys"] == {"day": "real_pnl", "cum": "real_cumulative", "net": False}
    assert got["total"] == 480


def test_window_summary_and_real_detection():
    pts = _sessions(6)
    for p, v in zip(pts, [500, -200, 0, 900, -700, 100]):
        p["real_pnl"] = v
    prog = (
        _fns("fleetPnlVisible", "fleetPnlStats", "fleetPnlFromPeak", "fleetPnlHasReal", "onTradingDay")
        + "const pts = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const s = (r) => { const x = fleetPnlStats(fleetPnlVisible(pts, r), 'real_pnl');\n"
        "  return [x.total, x.wins, x.losses]; };\n"
        "const peak = (...v) => fleetPnlFromPeak(v.map((c) => ({ c })), 'c');\n"
        "const paper = { real: 0, real_pnl: 0, real_est_pnl: 0 };\n"
        "console.log(JSON.stringify({ all: s(null), last3: s({ from: 2.5, to: 5.5 }), none: s({ from: 2, to: 2 }),\n"
        "  peak: [peak(100, 900, 400), peak(100, 900), peak(-300), peak()],\n"
        "  day: onTradingDay([{ session: '2026-12-18', trading_day: '2026-12-21' }, { session: 'x' }]).map((p) => [p.session, p.night || '']),\n"
        "  paper: fleetPnlHasReal([paper]), book: fleetPnlHasReal([{ ...paper, real_pnl: -120 }]) }));\n"
    )
    got = _node(prog, pts)
    assert got["all"] == [600, 3, 2]
    assert got["last3"] == [300, 2, 1]
    assert got["none"] == [0, 0, 0]
    assert got["peak"] == [-500, 0, -300, 0]       # an account that only lost is below its start
    assert got["day"] == [["2026-12-21", "2026-12-18"], ["x", ""]]
    # The coordinator's round trips carry P&L without a per-sleeve real count.
    assert got["paper"] is False and got["book"] is True


# ── the lead figure and the strip: unknown is not zero, quiet is earned ──

_BOOK = {"available": True, "execution_mode": "auto", "net_qty": 2, "avg_entry": 45000,
         "guard": {}, "pending_target_net": None, "updated_at": "2026-12-24 09:00:00",
         "cost_per_rt_twd": 70, "open_episode": False,
         "session": {"net_pnl": 1400, "gross_pnl": 1470, "trades": 1, "wins": 1, "losses": 0,
                   "missing": 0, "estimated": 0}}


def _bot(name="A", mode="auto", state="RUNNING", **over):
    return {"id": name, "bot_name": name, "active": True, "trading_mode": mode, "state": state,
            "pnl_session": -50, "pnl_today": -50, "trading_day_start": "2026-12-23 15:00", "position": None, "real": None, "loss": None, "error": "",
            "session_stale": False, "last_decision": None, **over}


def _hero(bots, book=None, **app) -> dict:
    html = _html()
    states = html[html.index("const STATE = {"):html.index("const STATE_ORDER")]
    methods = "".join(f"  {n}({_method_sig(n)}) {{{_method_body(n)}}},\n"
                      for n in ("leadBook", "fleetIssues", "renderHero"))
    prog = (
        _fns("isRealMode", "guardChips", "bookAgeMin", "fleetPnlHasReal", "drops", "sessionName", "shownSession", "brokerLine") + states +
        "const text = (k) => (k == null ? '' : typeof k === 'object' ? k.text : String(k));\n"
        "const BOOK_QUIET_MIN = 60;\n"
        # Hover text counts as said: it is where the detail went.
        "function el(tag, props, ...kids) { const tip = (props && props.title) || '';\n"
        "  return { text: kids.map(text).join('') + (tip ? `[${tip}]` : ''), props }; }\n"
        "function t(k, p) { return k + (p ? '(' + Object.values(p).join(',') + ')' : ''); }\n"
        "const ACTION = {}; function mapLabel(tab, k) { return k; }\n"
        "function money(v) { return { text: v == null ? '—' : String(v) }; }\n"
        "function fmtInt(v) { return String(v); } function signedLots(v) { return String(v); }\n"
        "function staleText() { return ''; }\n"
        "const nodes = {}; function $(id) { return nodes[id] || (nodes[id] = { hidden: false,\n"
        "  parentNode: { classList: { toggle() {} } },\n"
        "  replaceChildren(...k) { this.text = k.map(text).join('|'); } }); }\n"
        "const [bots, book, app] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const App = { fleet: { bots, now: '2026-12-24 09:02:00', market: { session: 'DAY', shown: { date: '2026-12-24', slot: 'DAY' } } }, book, fleetPnl: null, fleetPnlBook: '', bookFailed: false, ...app,\n"
        + methods + "};\nApp.renderHero();\n"
        "console.log(JSON.stringify(Object.fromEntries(Object.entries(nodes).map(([k, n]) =>\n"
        "  [k, n.hidden ? null : n.text]))));\n"
    )
    return _node(prog, [bots, book, app])


def test_lead_figure_marks_what_it_leaves_out():
    got = _hero([_bot()], _BOOK)
    assert "hero.today_net(sess.day(12/24))|1400[" in got["h-today"] and "hero.gross 1470" in got["h-today"]
    assert "rb.excluded" not in got["h-today"] and "hero.open_part" not in got["h-today"]
    # A closed trip with no price: unknown, not zero.
    today = dict(_BOOK["session"], net_pnl=0, gross_pnl=0, trades=0, wins=0, missing=1)
    got = _hero([_bot()], dict(_BOOK, session=today, open_episode=True))["h-today"]
    assert "|—|" in got and "rb.excluded(1)" in got and "hero.open_part" in got
    # No book, today's only real trade estimated.
    real = {"trades": 1, "trades_session": 1, "trades_session_real": 0, "pnl_session_real": 0, "pnl_today_real": 0}
    got = _hero([_bot(real=real)])["h-today"]
    assert "hero.today_net(sess.day(12/24))|—|" in got and "hero.est_out(1)" in got


def test_real_loss_stays_after_the_bot_is_switched_to_paper():
    real = {"trades": 1, "trades_session": 1, "trades_session_real": 1, "pnl_session_real": -3100, "pnl_today_real": -3100}
    got = _hero([_bot(mode="paper", real=real)])["h-today"]
    assert "hero.today_net(sess.day(12/24))|-3100|" in got
    assert "hero.today_sim(sess.day(12/24))|-50|" in _hero([_bot(mode="paper")])["h-today"]


def test_a_day_session_also_says_its_total_with_the_night_before():
    """The chart's last bar holds both sessions, so the figure above it would
    otherwise look wrong (+1,030 over a bar at -980)."""
    got = _hero([_bot()], dict(_BOOK, today={"net_pnl": -980}))["h-today"]
    assert "hero.with_night(sess.night(12/23))-980" in got
    assert "hero.with_night" not in _hero([_bot()], dict(_BOOK, today={"net_pnl": 1400}))["h-today"]
    assert "-7" in _hero([_bot(pnl_today=-7, mode="paper")])["h-today"]


def test_broker_figure_sits_under_the_lead_and_names_a_gap():
    ok = {"value": -1962, "raw": 4230, "removed": 6192, "diff": 0, "open": False, "agrees": True}
    got = _hero([_bot()], dict(_BOOK, broker_period=ok))["h-today"]
    assert "rb.loss -1962 ✓[rb.loss_title(4230" in got.replace("+", "") and "rb.loss_cut" in got and "rb.loss_off" not in got
    off = _hero([_bot()], dict(_BOOK, broker_period=dict(ok, value=-2808, diff=-846, agrees=False)))["h-today"]
    assert "rb.loss -2808 rb.loss_off(-846)" in off and "✓" not in off
    held = _hero([_bot()], dict(_BOOK, broker_period=dict(ok, open=True, agrees=None)))["h-today"]
    assert "rb.loss_open" in held and "✓" not in held and "rb.loss_off" not in held
    assert "rb.loss" not in _hero([_bot()], dict(_BOOK, broker_period=None))["h-today"]


def test_a_day_is_labelled_by_its_sessions_and_never_ahead_of_time():
    prog = (_fns("sessionName", "shownSession", "dayOpened", "dayName") +
            "const t = (k, p) => k + (p ? '(' + Object.values(p).join(',') + ')' : '');\n"
            "const day = (now) => dayName('2026-12-24', '2026-12-28', now);\n"
            "console.log(JSON.stringify([day('2026-12-25 10:19:00'), day('2026-12-28 08:44:59'), day('2026-12-28 08:45:00'),\n"
            "  dayName('', '2026-12-28', ''), dayName('', '', ''), shownSession({ market: { shown: null } }), shownSession(null)]));\n")
    night, both = "sess.night(12/24)", "sess.both(sess.night(12/24),sess.day(12/28))"
    assert _node(prog) == [night, night, both, "2026-12-28", "—", "sess.latest", "sess.latest"]


def test_all_healthy_only_when_everything_is():
    assert "hero.all_ok" in _hero([_bot()], _BOOK)["h-bots"]
    assert _hero([_bot()], _BOOK)["alerts"] is None
    assert "hero.all_ok" not in _hero([], _BOOK)["h-bots"]
    stopped = _hero([_bot(), _bot("B", state="STOPPED")], _BOOK)["h-bots"]
    assert "1 / 2" in stopped and "hero.stopped(1)" in stopped and "hero.all_ok" not in stopped
    for bad in ({"state": "HUNG"}, {"error": "x"}, {"session_stale": True},
                {"loss": {"paused": True}}, {"last_decision": {"action": "REAL_ORDER_BLOCKED", "reason": "margin"}}):
        got = _hero([_bot(**bad)], _BOOK)
        assert "hero.need_look(1)" in got["h-bots"] and got["alerts"], bad


def test_strip_says_when_the_position_is_paper_or_old():
    """The book is folded by default, so its guard, mode and age are here."""
    html = _html()
    assert " open" not in html[html.index('id="rb-box"') - 40:html.index('id="rb-box"') + 40]
    got = _hero([_bot()], _BOOK)
    assert "hero.paper_book" not in got["h-net"]
    assert got["h-guard"] is None            # running normally says nothing
    old = _hero([_bot()], dict(_BOOK, updated_at="2026-12-24 07:50:00"))["h-guard"]
    assert "rb.guard_ok" in old and "12-24 07:50" in old
    assert "acct.updated" in _hero([_bot()], dict(_BOOK, updated_at=""))["h-guard"]
    assert "hero.paper_book" in _hero([_bot()], dict(_BOOK, execution_mode="paper"))["h-net"]
    assert "issue.book_old(12-24 09:00)" in _hero([_bot()], _BOOK, bookFailed=True)["alerts"]
    got = _hero([_bot()], dict(_BOOK, guard={"halted": True, "reason": "why"}))
    assert "rb.guard_halted" in got["h-guard"] and "rb.guard_haltedwhy" in got["alerts"].replace("[why]", "").replace(" ", "")
    assert "hero.all_ok" not in got["h-bots"]     # a stopped account is not "all healthy"
    got = _hero([_bot()], dict(_BOOK, guard={"paused": True, "fill_pending": True}, pending_target_net=-1))
    assert all(k in got["h-guard"] for k in ("rb.guard_paused", "rb.fill_pending", "rb.pending(-1)"))
    assert _hero([_bot()])["h-guard"] is None


def test_quiet_day_under_the_overlay_does_not_repeat_the_account_pnl():
    """With the TX overlay every market day gets a point. A day that closed no
    trip carries the running total only, never the day before's own figures."""
    acct = {"acct_gross": 1070, "acct_trips": 1, "acct_estimated": 1, "acct_missing": 1}
    book = [{"session": "2026-12-07", "acct_pnl": 1000, "acct_cumulative": 1000, **acct},
            {"session": "2026-12-09", "acct_pnl": 200, "acct_cumulative": 1200, **acct}]
    own = [{"session": p["session"], "real_pnl": p["acct_pnl"], "real_cumulative": p["acct_cumulative"]}
           for p in book]
    days = [{"session": f"2026-12-0{d}"} for d in (7, 8, 9)]
    prog = (
        _fns("fillPnlDays", "fleetPnlKeys", "fleetPnlStats")
        + "const [book, own, days] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const run = (pts) => { const f = fillPnlDays(pts, days), k = fleetPnlKeys('real', f);\n"
        "  return { key: k.day, total: fleetPnlStats(f, k.day).total, quiet: f[1] }; };\n"
        "console.log(JSON.stringify([run(book), run(own)]));\n")
    got, per_bot = _node(prog, [book, own, days])
    assert got["key"] == "acct_pnl" and got["total"] == 1200
    assert got["quiet"]["acct_cumulative"] == 1000
    assert all(got["quiet"][k] == 0 for k in ("acct_pnl", *acct))
    # No account book: the filled day must not make the page think there is one.
    assert per_bot["key"] == "real_pnl" and per_bot["total"] == 1200
    assert "acct_pnl" not in per_bot["quiet"]


def test_water_level_is_a_real_ratio_and_moves_only_when_the_figure_does():
    prog = (
        "let reads = 0; const cls = new Set();\n"
        "const w = { dataset: {}, props: {}, className: '', get offsetWidth() { reads++; return 1; },\n"
        "  classList: { add(c) { w.className += ' ' + c; } }, style: { setProperty(k, v) { w.props[k] = v; } } };\n"
        "function $(id) { return id === 'w' ? w : null; }\n"
        + _fns("setWater") +
        "const out = [], step = (...a) => { setWater('w', ...a); out.push([w.className, w.props['--level'], reads]); };\n"
        "step(0.8, ''); step(0.8, ''); step(1.7, 'up'); step(null, ''); setWater('gone', 1, '');\n"
        "console.log(JSON.stringify(out));\n"
    )
    full, same, over, unknown = _node(prog)
    assert full == ["water moving", "0.8", 1]
    assert same == full                       # an unchanged refresh starts no animation
    assert over[0] == "water up moving" and over[1] == "1"
    assert "dry" in unknown[0] and "moving" not in unknown[0]   # unknown is not zero


def test_on_paper_the_table_is_simulated_and_adds_up_to_the_chart():
    """207,460 in the table against 415,310 on the chart: the paper section
    left out the simulated record of the bots that send real orders."""
    bots = [_bot("R", pnl_total=207850, pnl_session=-5, real={"trades": 3, "pnl_total": 90000}),
            _bot("P", mode="paper", pnl_total=207460, pnl_session=7)]
    methods = "".join(f"  {n}({_method_sig(n)}) {{{_method_body(n)}}},\n" for n in ("leadBook", "renderFleet"))
    prog = (
        _fns("isRealMode", "maybeReal", "fleetPnlHasReal", "sessionName", "shownSession") +
        "const text = (k) => (k == null ? '' : typeof k === 'object' ? k.text : String(k));\n"
        "const el = (tag, props, ...kids) => ({ text: kids.map(text).join('|') });\n"
        "const td = (label, kid) => ({ text: text(kid) }), t = (k) => k, money = (v) => ({ text: String(v) });\n"
        "let rows = []; const $ = () => ({ tBodies: [{ replaceChildren(...k) { rows = k.map(text); } }] });\n"
        "const [bots, book] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "const App = { fleet: { bots }, book, fleetPnl: null, visibleBots: () => bots, renderHero() {},\n"
        "  fleetRow: (b) => 'row ' + b.id,\n" + methods + "};\n"
        "const out = {}; for (const v of ['', 'sim']) { App.fleetPnlBook = v; App.renderFleet(); out[v || 'real'] = rows; }\n"
        "console.log(JSON.stringify(out));\n")
    got = _node(prog, [bots, {"available": True, "period": {"net_pnl": 1}}])
    assert "207850" not in got["real"][0] and "90000" not in got["real"][0]   # the account nets them
    assert "207850" in got["sim"][0] and "207460" in got["sim"][2]
    assert "207460" in got["real"][2]
