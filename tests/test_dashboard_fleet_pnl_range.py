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
    assert 'makePnlChart($("f-pnl"), null, { zoom: true })' in draw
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
