"""迴圈 Loops tab: the curated loop map (``scripts/dashboard/loops.py``).

The map is written by hand, so these tests are what keeps it honest: every
piece of code it cites must exist, and code it calls "never started" must
still have no caller.
"""

import ast
import functools
import json
import os
import re
import shutil
import subprocess
import threading
import urllib.request
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.dashboard import loops, server
from src.portfolio.notices import ORDER_FAILED_REMINDER_S

ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 31, 12, 0, tzinfo=timezone(timedelta(hours=8)))
_CJK = re.compile(r"[\u4e00-\u9fff]")


@functools.lru_cache(maxsize=None)
def symbols(path: str) -> frozenset:
    """``func``, ``Class`` and ``Class.method`` names defined in a module."""
    out = set()
    for node in ast.parse((ROOT / path).read_text(encoding="utf-8")).body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            out.add(node.name)
        if isinstance(node, ast.ClassDef):
            out |= {f"{node.name}.{m.name}" for m in node.body
                    if isinstance(m, (ast.FunctionDef, ast.AsyncFunctionDef))}
    return frozenset(out)


@pytest.fixture
def install(tmp_path):
    """``(base_dir, write_portfolio_yaml)`` of an empty install."""
    base = tmp_path / "data" / "live"
    base.mkdir(parents=True)

    def write(text: str) -> None:
        (tmp_path / "portfolio.yaml").write_text(text, encoding="utf-8")
    return base, write


def by_id(out: dict) -> dict:
    return {row["id"]: row for row in out["loops"]}


# ── the map itself ──────────────────────────────────────────────────────

def test_every_loop_is_a_ring_of_known_edges():
    for loop in loops.LOOPS:
        assert len(set(loop.ring)) == len(loop.ring), loop.id
        for step in loops.ring_edges(loop):
            assert step in loops.EDGES, f"{loop.id}: no edge {step}"


def test_edges_and_routes_use_known_nodes():
    for (src, dst), edge in loops.EDGES.items():
        assert src in loops.NODES and dst in loops.NODES
        assert edge.state in loops.EDGE_STATES
        assert (edge.state == "switch") == bool(edge.switch), (src, dst)
    cells = [(n.col, n.row) for n in loops.NODES.values()]
    assert len(set(cells)) == len(cells), "two nodes share a cell"


def test_every_code_reference_resolves():
    refs = [r for e in loops.EDGES.values() for r in e.code]
    refs += [r for rec in loops.RECORDS for r in rec.code]
    refs += [loop.never_called for loop in loops.LOOPS if loop.never_called]
    assert refs
    for ref in refs:
        path, _, name = ref.partition("::")
        assert (ROOT / path).is_file(), f"{ref}: file is gone, update loops.py"
        assert name in symbols(path), f"{ref}: symbol is gone, update loops.py"


def test_working_steps_cite_code_and_missing_steps_do_not_claim_any():
    for key, edge in loops.EDGES.items():
        if edge.state in ("ok", "partial", "switch"):
            assert edge.code, key
        if edge.state == "missing":
            assert edge.note[0] and edge.note[1], key


def test_code_marked_never_called_still_has_no_caller():
    """When this fails somebody started the loop: update its status."""
    sources = [p for d in ("src", "scripts") for p in (ROOT / d).rglob("*.py")]
    sources += list(ROOT.glob("run_*.py"))
    marked = [loop.never_called for loop in loops.LOOPS if loop.never_called]
    assert marked
    for ref in marked:
        path, _, name = ref.partition("::")
        users = [p.relative_to(ROOT).as_posix() for p in sources
                 if re.search(rf"\b{name}\b", p.read_text(encoding="utf-8", errors="replace"))]
        assert set(users) <= {path, "scripts/dashboard/loops.py"}, users


def test_text_is_present_in_both_languages():
    pairs = [n.label for n in loops.NODES.values()]
    pairs += [p for loop in loops.LOOPS for p in (loop.name, loop.desc)]
    pairs += [p for r in loops.RECORDS for p in (r.name, r.desc)]
    pairs += [e.note for e in loops.EDGES.values() if any(e.note)]
    pairs += [loop.gap for loop in loops.LOOPS if any(loop.gap)]
    pairs += [c.gap for c in loops.CRITICAL.values() if any(c.gap)]
    for zh, en in pairs:
        assert zh and en
        assert not _CJK.search(en), en


def test_halt_texts_give_the_real_reminder_interval():
    """#607: a halt that leaves a real position open is not a single alert."""
    every = ORDER_FAILED_REMINDER_S // 60
    halt = next(loop for loop in loops.LOOPS if loop.id == "halt")
    for zh, en in (loops.EDGES["halt", "guard"].note, halt.gap, loops.CRITICAL["halt"].gap):
        assert f"每 {every} 分鐘" in zh, zh
        assert f"every {every} minutes" in en, en


# ── status ──────────────────────────────────────────────────────────────

def test_status_without_a_portfolio_file(install):
    base, _ = install
    rows = by_id(loops.loops(NOW, str(base), None, "zh"))
    assert {k: r["status"] for k, r in rows.items()} == {
        "position": "closed", "daily_loss": "closed",
        "evolution": "partial", "memory": "partial",
        "inv_vol": "off", "dd_throttle": "off",
        "news_score": "broken", "scorecard": "broken", "regime_params": "broken",
        "broker_check": "broken", "risk_off": "broken",
        "order_result": "closed", "halt": "partial", "liveness": "partial",
    }
    assert rows["inv_vol"]["switch_unread"] is True


def test_broken_loops_come_first(install):
    base, _ = install
    order = [r["status"] for r in loops.loops(NOW, str(base), None)["loops"]]
    assert order == sorted(order, key=loops.LOOP_STATUSES.index)
    assert order[0] == "broken"


def test_switches_follow_the_install(install):
    base, write = install
    write("risk:\n  enable_inv_vol_weights: true\n  dd_throttle_enabled: false\n")
    rows = by_id(loops.loops(NOW, str(base), None))
    assert rows["inv_vol"]["status"] == "closed"
    assert rows["dd_throttle"]["status"] == "off"
    assert rows["dd_throttle"]["switch_unread"] is False


def test_an_absent_key_is_off_not_unread(install):
    """The coordinator's own default for a missing key is off."""
    base, write = install
    write("risk: {}\n")
    row = by_id(loops.loops(NOW, str(base), None))["inv_vol"]
    assert (row["status"], row["switch_unread"]) == ("off", False)


@pytest.mark.parametrize("text", ["risk: [", "- a\n", "risk: nope\n", ""])
def test_a_malformed_portfolio_file_reads_as_off(install, text):
    base, write = install
    write(text)
    assert by_id(loops.loops(NOW, str(base), None))["inv_vol"]["status"] == "off"


def test_a_missing_step_wins_over_a_switch(install):
    base, write = install
    write("regime_overlay:\n  enabled: true\n")
    assert by_id(loops.loops(NOW, str(base), None))["news_score"]["status"] == "broken"


# ── critical outputs ────────────────────────────────────────────────────

def test_every_critical_output_names_the_loop_that_corrects_it():
    rings = {loop.id: loop.ring for loop in loops.LOOPS}
    for node, crit in loops.CRITICAL.items():
        assert node in loops.NODES
        assert node in rings[crit.loop], f"{node} is not in its loop {crit.loop}"


def test_critical_outputs_carry_their_loops_status(install):
    base, write = install
    write("risk:\n  dd_throttle_enabled: true\n")
    out = loops.loops(NOW, str(base), None)
    rows, crit = by_id(out), {c["node"]: c for c in out["critical"]}
    assert set(crit) == set(loops.CRITICAL)
    assert all(c["status"] == rows[c["loop"]]["status"] for c in crit.values())
    assert crit["broker_check"]["status"] == "broken" and crit["broker_check"]["gap"]
    # A closed loop has no gap to report, whatever the text for the open case says.
    assert (crit["dd"]["status"], crit["dd"]["gap"]) == ("closed", "")
    order = [c["status"] for c in out["critical"]]
    assert order == sorted(order, key=loops.LOOP_STATUSES.index)


def test_blocks_name_the_steps_where_a_loop_stops(install):
    base, _ = install
    out = loops.loops(NOW, str(base), None)
    state = {(e["from"], e["to"]): e["state"] for e in out["edges"]}
    for row in out["loops"]:
        ring = row["ring"]
        stops = [i for i, node in enumerate(ring)
                 if state[node, ring[(i + 1) % len(ring)]] in ("missing", "off")]
        assert row["blocks"] == stops
        assert bool(stops) == (row["status"] in ("broken", "off"))


# ── data age ────────────────────────────────────────────────────────────

def test_node_age_is_the_newest_matching_file(install):
    base, _ = install
    for name, age in (("TMF00_a", 7200), ("TMF00_b", 60)):
        (base / name).mkdir()
        f = base / name / "session.json"
        f.write_text("{}", encoding="utf-8")
        at = NOW.timestamp() - age
        os.utime(f, (at, at))
    nodes = {n["id"]: n for n in loops.loops(NOW, str(base), None)["nodes"]}
    assert nodes["trades"]["age_s"] == 60
    assert nodes["scorecard"]["age_s"] is None


@pytest.mark.parametrize("folder", ["live/_portfolio", "portfolio_state"])
def test_portfolio_ages_are_found_in_both_state_folders(install, folder):
    """The example config keeps state under data/live, production beside it."""
    base, _ = install
    state = base.parent / folder
    state.mkdir(parents=True)
    at = NOW.timestamp() - 120
    for name in ("net_orders.jsonl", "portfolio_state.json", "loss_baseline.json", "regime_state.json"):
        (state / name).write_text("{}", encoding="utf-8")
        os.utime(state / name, (at, at))
    nodes = {n["id"]: n["age_s"] for n in loops.loops(NOW, str(base), None)["nodes"]}
    assert {nodes[n] for n in ("orders", "fills", "book", "sizing", "account", "regime")} == {120}


def test_news_nodes_use_the_configured_paths(install, tmp_path):
    base, _ = install
    state = tmp_path / "bridge" / "rss_state.json"
    state.parent.mkdir()
    state.write_text("{}", encoding="utf-8")
    at = NOW.timestamp() - 300
    os.utime(state, (at, at))
    nodes = {n["id"]: n for n in loops.loops(
        NOW, str(base), {"rss_state_file": str(state)})["nodes"]}
    assert nodes["news_score"]["age_s"] == 300
    assert nodes["votes"]["age_s"] is None


def test_a_missing_data_folder_still_renders(tmp_path):
    out = loops.loops(NOW, str(tmp_path / "none" / "live"), None)
    assert out["nodes"] and all(n["age_s"] is None for n in out["nodes"])


# ── payload ─────────────────────────────────────────────────────────────

def test_english_payload_has_no_chinese_and_no_host_path(install, tmp_path):
    base, _ = install
    text = json.dumps(loops.loops(NOW, str(base), None, "en"), ensure_ascii=False)
    assert not _CJK.search(text)
    assert tmp_path.name not in text


@pytest.fixture
def http(install, monkeypatch):
    base, _ = install
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(base))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server.DashboardHandler, "news_paths", None)
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


@pytest.mark.parametrize("lang,name", [("zh", "新聞評分"), ("en", "News score")])
def test_endpoint(http, lang, name):
    with urllib.request.urlopen(f"{http}/api/loops?lang={lang}", timeout=10) as r:
        assert r.status == 200
        data = json.load(r)
    assert name in [n["label"] for n in data["nodes"]]
    assert {s["id"] for s in data["statuses"]} == set(loops.LOOP_STATUSES)


def test_page_has_the_tab():
    html = (ROOT / "scripts/dashboard/static/index.html").read_text(encoding="utf-8")
    assert 'data-view="loops"' in html and 'id="lp-view"' in html
    assert "/api/loops" in html


def _page_node(code: str):
    """Run page functions under node; the program goes in on stdin."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    run = subprocess.run([node, "-"], input=code, capture_output=True, text=True,
                         encoding="utf-8", timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _html() -> str:
    return (ROOT / "scripts/dashboard/static/index.html").read_text(encoding="utf-8")


def test_break_mark_sits_halfway_along_a_bent_line():
    html = _html()
    code = html[html.index("function lpSpans"):html.index("function svgEl")]
    assert _page_node(code + """
      const p = [[0, 0], [10, 0], [10, 30]];
      console.log(JSON.stringify([lpAlong(p, .5), lpAlong(p, 0), lpAlong(p, 1),
        p.filter((q) => lpBefore(p, q, .5)).length]));
    """) == [[10, 10], [0, 0], [10, 30], 2]


def test_what_a_click_on_the_map_selects(install):
    """One owner opens it, a shared step offers its loops, a critical output opens its own."""
    base, _ = install
    html = _html()
    method = html[html.index("  lpClick(node, edge) {"):html.index("  renderLoops() {")]
    data = json.dumps(loops.loops(NOW, str(base), None, "en"))
    got = _page_node("const lp = " + data + ";\nconst A = { lp, lpSel: null, lpSelect(s) { this.lpSel = s; },\n" + method + """};
      const click = (from, ...a) => { A.lpSel = from; A.lpClick(...a); return A.lpSel; };
      console.log(JSON.stringify({
        one: click(null, undefined, "broker_check>halt"),
        shared: click(null, undefined, "orders>fills"),
        critical: click(null, "book"),
        input: click(null, "articles"),
        inside: click({ loop: "position" }, "fills"),
        again: click({ loop: "position", node: "fills" }, "fills"),
      }));
    """)
    assert got == {
        "one": {"loop": "broker_check", "edge": "broker_check>halt"},
        "shared": {"edge": "orders>fills"},
        "critical": {"loop": "position", "node": "book"},
        "input": {"node": "articles"},
        "inside": {"loop": "position", "node": "fills"},
        "again": {"loop": "position"},
    }
