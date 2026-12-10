"""實單帳本 (scripts/dashboard/real_book.py): the coordinator's account view.

The 2026-12-09 day is the fixture: four broker orders for two sleeves.
At 10:01 DEPV2's long ENTRY was a BUY that, at the broker, closed
ShortOnly's short; at 10:46 DEPV2's EXIT was a SELL that put the short
back. Both are 對沖: the leg's own action is the opposite of what the
order did to the account.
"""

from __future__ import annotations

import json
import os
import threading
import urllib.request
from datetime import datetime

import pytest

from scripts.dashboard import fileio, real_book, server, snapshot
from scripts.monitor.common import TZ_TPE
from src.utils import sleeve_book

NOW = datetime(2026, 12, 9, 14, 0, tzinfo=TZ_TPE)
FAKE_CHANNEL = "1111111111111111111"     # placeholder snowflake
FAKE_ACCOUNT = "F1111111112222"          # placeholder account-id shape

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")


def _order(seq, cur, tgt, price, when, *, source="deal", fill_qty=None,
           reason="bar_close: rebalance", mode="auto"):
    delta = tgt - cur
    return {"symbol": "TMF00", "current_net_qty": cur, "target_net_qty": tgt,
            "delta_qty": delta, "buy_sell": "BUY" if delta > 0 else "SELL",
            "qty": abs(delta), "is_risk_reducing": abs(tgt) < abs(cur),
            "price_hint": price, "reason": reason,
            "ts": when.replace(" ", "T")[:16] + ":00+08:00",
            "seq_no": seq, "execution_mode": mode, "fill_price": price,
            "fill_qty": abs(delta) if fill_qty is None else fill_qty,
            "fill_time": when, "price_source": source,
            "realized_net_pnl_twd": 0.0}


ORDERS_1209 = [
    _order("S0946", 0, -1, 38531, "2026-12-09 09:46:05"),
    _order("S1001", -1, 0, 38886, "2026-12-09 10:01:03"),
    _order("S1046", 0, -1, 38530, "2026-12-09 10:46:02"),
    _order("S1343", -1, 0, 38630, "2026-12-09 13:43:01",
           reason="session_end: flatten"),
]


def _trade(side, entry_dt, sim_in, real_in, seq_in, exit_dt, sim_out, real_out, seq_out):
    return {"tag": side.title(), "side": side, "qty": 1,
            "entry_price": sim_in, "exit_price": sim_out,
            "entry_dt": entry_dt, "exit_dt": exit_dt, "pnl": 0,
            "real_entry_price": real_in, "real_exit_price": real_out,
            "real_exit_estimated": False, "source": "real",
            "entry_order_seq": seq_in, "exit_order_seq": seq_out}


def _sleeve_session(live, sid, trades, broker_extra=None):
    d = live / f"TMF00_{sid}"
    d.mkdir(parents=True)
    broker = {"position_size": 0, "position_side": None, "trades": trades,
              "_cumulative_pnl": 0, "point_value": 10}
    broker.update(broker_extra or {})
    (d / "session.json").write_text(json.dumps({
        "strategy": sid, "symbol": "TMF00", "bot_name": sid, "point_value": 10,
        "target_interval": 60, "trading_mode": "paper", "broker": broker}),
        encoding="utf-8")
    return d


def _book(tmp_path, *, orders=ORDERS_1209, state_extra=None, sessions=True):
    """data/live/TMF00_<sleeve> + data/portfolio_state (production layout)."""
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
    if sessions:
        _sleeve_session(live, "short_only", [_trade(
            "SHORT", "2026-12-09 09:45", 38525, 38531, "S0946",
            "2026-12-09 13:43", 38625, 38630, "S1343")])
        _sleeve_session(live, "depv2", [_trade(
            "LONG", "2026-12-09 10:00", 38880, 38886, "S1001",
            "2026-12-09 10:45", 38535, 38530, "S1046")])
    state_dir = tmp_path / "data" / "portfolio_state"
    state_dir.mkdir(parents=True)
    state = {
        "version": 1, "updated_at": "2026-12-09T13:43:01+08:00", "symbol": "TMF00",
        "execution_mode": "auto", "current_real_net_qty": 0, "target_net_qty": 0,
        "guard_halted": False, "guard_paused": False, "guard_reason": "",
        "sleeves": [
            {"sleeve_id": "short_only", "strategy_name": "ShortOnly",
             "execution_mode": "real", "virtual_position": 0, "trades": 1},
            {"sleeve_id": "depv2", "strategy_name": "DEPV2",
             "execution_mode": "real", "virtual_position": 0, "trades": 1},
        ],
        "stats": {}, "trading_guard": {"fill_pending": False},
        "broker_loss_today": -1250, "broker_loss_day_key": "2026-12-08",
        "avg_real_entry_price": 0.0,
    }
    state.update(state_extra or {})
    (state_dir / "portfolio_state.json").write_text(json.dumps(state), encoding="utf-8")
    if orders is not None:
        (state_dir / "net_orders.jsonl").write_text(
            "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in orders),
            encoding="utf-8")
    return live, state_dir


@pytest.fixture(autouse=True)
def _fresh_caches():
    real_book._orders_cache.clear()
    snapshot._stat_cache.clear()
    sleeve_book._STAT_CACHE.clear()
    yield


def _legs(row):
    return [(leg["sleeve"], leg["action"], leg["real_price"], leg["hedge"]) for leg in row["legs"]]


# ── the 12/09 day ───────────────────────────────────────────────────────

def test_1209_orders_join_their_sleeve_legs_and_flag_the_netting(tmp_path):
    live, _ = _book(tmp_path)
    got = real_book.real_book(NOW, str(live))
    assert got["available"] is True and got["status"] == "ok"
    assert got["net_qty"] == 0 and got["avg_entry"] is None
    rows = got["orders"]
    assert [r["time"][11:16] for r in rows] == ["13:43", "10:46", "10:01", "09:46"]
    assert [(r["side"], r["net_from"], r["net_to"], r["price"]) for r in rows] == [
        ("BUY", -1, 0, 38630), ("SELL", 0, -1, 38530),
        ("BUY", -1, 0, 38886), ("SELL", 0, -1, 38531)]
    assert [r["effect"] for r in rows] == ["close", "open", "close", "open"]
    assert _legs(rows[0]) == [("short_only", "exit", 38630, False)]
    assert _legs(rows[1]) == [("depv2", "exit", 38530, True)]
    assert _legs(rows[2]) == [("depv2", "entry", 38886, True)]
    assert _legs(rows[3]) == [("short_only", "entry", 38531, False)]
    assert [r["hedge"] for r in rows] == [False, True, True, False]
    assert all(r["matched"] and r["today"] for r in rows)
    assert got["orders_today"] == 4
    leg = rows[2]["legs"][0]
    assert leg["bot_id"] == "TMF00_depv2" and leg["strategy"] == "DEPV2"
    assert leg["side"] == "LONG" and leg["sim_price"] == 38880
    assert rows[0]["price_source"] == "deal" and rows[0]["estimated"] is False


def test_open_position_and_unmatched_order(tmp_path):
    orders = ORDERS_1209[:1] + [
        _order("", 0, 1, 38600, "2026-12-08 09:30:00", mode="paper", source="paper"),
        _order("S0950", -1, -2, 38500, "2026-12-09 09:50:00", source="estimate")]
    live, _ = _book(tmp_path, orders=orders, sessions=False,
                    state_extra={"current_real_net_qty": -2,
                                 "avg_real_entry_price": 38515.5})
    _sleeve_session(live, "short_only", [], {
        "position_size": 1, "position_side": "SHORT", "entry_price": 38495,
        "real_entry_price": 38500, "_entry_dt": "2026-12-09 09:49",
        "entry_order_seq": "S0950"})
    got = real_book.real_book(NOW, str(live))
    assert (got["net_qty"], got["avg_entry"]) == (-2, 38515)
    new, older, first = got["orders"][0], got["orders"][1], got["orders"][2]
    assert new["seq"] == "S0950" and new["estimated"] is True
    assert _legs(new) == [("short_only", "entry", 38500, False)]
    assert new["legs"][0]["open"] is True
    assert first["seq"] == "S0946" and first["matched"] is False and first["legs"] == []
    assert older["matched"] is False and older["today"] is False
    assert older["price_source"] == "paper"
    assert got["orders_today"] == 2


@pytest.mark.parametrize("a,b,want", [
    (0, -1, "open"), (-1, 0, "close"), (1, 2, "open"), (2, 1, "close"),
    (1, -1, "flip"), (-2, 1, "flip"), (3, 3, "")])
def test_effect(a, b, want):
    assert real_book.effect(a, b) == want


def test_flip_is_not_flagged(tmp_path):
    live, _ = _book(tmp_path, orders=[_order("S1001", -1, 1, 38886, "2026-12-09 10:01:03")])
    row = real_book.real_book(NOW, str(live))["orders"][0]
    assert row["effect"] == "flip" and row["matched"] and row["hedge"] is False


def test_partial_fill_and_late_fill_make_one_order(tmp_path):
    orders = [
        _order("S2", 0, -2, 38500, "2026-12-09 09:00:00", fill_qty=1),
        _order("S2", 0, -2, 38510, "2026-12-09 09:00:04", fill_qty=1, source="estimate"),
        {"event": "late_fill", "symbol": "TMF00", "seq_no": "S2", "fill_price": 38506,
         "fill_qty": 1, "fill_time": "2026-12-09 09:00:09", "price_source": "deal"},
        {"event": "late_fill", "seq_no": "gone", "fill_price": 1, "fill_qty": 1},
    ]
    live, _ = _book(tmp_path, orders=orders)
    rows = real_book.real_book(NOW, str(live))["orders"]
    assert len(rows) == 1
    row = rows[0]
    assert (row["qty"], row["filled"], row["price"]) == (2, 2, 38503)
    assert row["price_source"] == "deal" and row["estimated"] is False
    assert row["time"] == "2026-12-09 09:00:00"


def test_estimated_fill_stays_flagged_without_a_late_fill(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("S9", 0, 1, 38600, "2026-12-09 09:00:00", source="estimate")])
    row = real_book.real_book(NOW, str(live))["orders"][0]
    assert row["estimated"] is True and row["price"] == 38600


# ── the jsonl tail ──────────────────────────────────────────────────────

def test_torn_last_line_and_malformed_lines_are_skipped(tmp_path):
    live, state_dir = _book(tmp_path, orders=None)
    good = [json.dumps(o).encode("utf-8") for o in ORDERS_1209[:2]]
    torn = json.dumps(ORDERS_1209[2]).encode("utf-8")[:40]   # mid-append
    (state_dir / "net_orders.jsonl").write_bytes(
        good[0] + b"\n{not json\n[1, 2]\n\xff\xfe\n\n" + good[1] + b"\n" + torn)
    rows = real_book.real_book(NOW, str(live))["orders"]
    assert [r["seq"] for r in rows] == ["S1001", "S0946"]


def test_tail_is_bounded_and_drops_the_cut_first_line(tmp_path, monkeypatch):
    live, state_dir = _book(tmp_path, orders=None)
    many = [_order(f"S{i:04d}", 0 if i % 2 == 0 else -1, -1 if i % 2 == 0 else 0,
                   38000 + i, "2026-12-09 09:00:00") for i in range(500)]
    path = state_dir / "net_orders.jsonl"
    path.write_text("".join(json.dumps(o) + "\n" for o in many), encoding="utf-8")
    recs = real_book.read_orders(str(path))
    assert len(recs) == real_book.TAIL_LINES
    assert recs[-1]["seq_no"] == "S0499" and recs[0]["seq_no"] == "S0300"
    real_book._orders_cache.clear()
    monkeypatch.setattr(real_book, "TAIL_BYTES", 1000)
    recs = real_book.read_orders(str(path))
    assert recs and recs[-1]["seq_no"] == "S0499"
    assert all(isinstance(r, dict) and r["seq_no"].startswith("S") for r in recs)


def test_orders_file_reopened_only_when_it_changes(tmp_path, monkeypatch):
    live, state_dir = _book(tmp_path)
    opens = []
    real = fileio.open_shared
    monkeypatch.setattr(fileio, "open_shared", lambda p: opens.append(p) or real(p))
    for _ in range(3):
        real_book.real_book(NOW, str(live))
    assert sum(1 for p in opens if p.endswith("net_orders.jsonl")) == 1
    with open(state_dir / "net_orders.jsonl", "a", encoding="utf-8") as f:
        f.write(json.dumps(_order("S1500", 0, 1, 38700, "2026-12-09 15:00:00")) + "\n")
    rows = real_book.real_book(NOW, str(live))["orders"]
    assert rows[0]["seq"] == "S1500"
    assert sum(1 for p in opens if p.endswith("net_orders.jsonl")) == 2


def test_state_and_sessions_are_not_reopened_when_unchanged(tmp_path, monkeypatch):
    live, _ = _book(tmp_path)
    book_opens, sess_opens = [], []
    real_open = sleeve_book._open_book
    real_json = fileio.read_json
    monkeypatch.setattr(sleeve_book, "_open_book",
                        lambda p, share: book_opens.append(p) or real_open(p, share))
    monkeypatch.setattr(fileio, "read_json", lambda p: sess_opens.append(p) or real_json(p))
    for _ in range(3):
        real_book.real_book(NOW, str(live))
    assert len(book_opens) == 1
    assert sorted(os.path.basename(os.path.dirname(p)) for p in sess_opens) == [
        "TMF00_depv2", "TMF00_short_only"]


@windows_only
def test_coordinator_append_and_delete_while_dashboard_reads(tmp_path):
    """The reader shares write and delete: the coordinator's append and a
    cleanup delete both go through while a read handle is open."""
    _live, state_dir = _book(tmp_path)
    path = state_dir / "net_orders.jsonl"
    with fileio.open_shared(str(path)) as f:
        with open(path, "a", encoding="utf-8") as w:
            w.write("{}\n")
        f.read()
        os.remove(path)
    assert not path.exists()


@windows_only
def test_no_handle_is_held_after_a_read(tmp_path):
    live, state_dir = _book(tmp_path)
    real_book.real_book(NOW, str(live))
    state = state_dir / "portfolio_state.json"
    nxt = state_dir / "portfolio_state.json.tmp"
    nxt.write_text(state.read_text(encoding="utf-8"), encoding="utf-8")
    os.replace(nxt, state)                       # coordinator's atomic save
    os.remove(state_dir / "net_orders.jsonl")


# ── availability, privacy, no writes ────────────────────────────────────

def test_per_bot_install_is_not_available(tmp_path):
    live = tmp_path / "data" / "live"
    _sleeve_session(live, "alpha", [])
    assert real_book.real_book(NOW, str(live)) == {"available": False, "status": "missing"}
    assert real_book.real_book(NOW, str(tmp_path / "nowhere"))["available"] is False


def test_missing_orders_file_still_shows_the_account(tmp_path):
    live, _ = _book(tmp_path, orders=None, state_extra={
        "current_real_net_qty": -1, "avg_real_entry_price": 38531.0,
        "guard_paused": True, "guard_reason": "daily_loss_limit"})
    got = real_book.real_book(NOW, str(live))
    assert got["available"] and got["orders_file"] is False and got["orders"] == []
    assert (got["net_qty"], got["avg_entry"]) == (-1, 38531)
    assert got["guard"] == {"halted": False, "paused": True,
                            "reason": "daily_loss_limit", "fill_pending": False}
    assert got["broker_loss_today"] == -1250 and got["broker_loss_current"] is True


def test_two_state_files_are_ambiguous(tmp_path):
    live, state_dir = _book(tmp_path)
    copy = tmp_path / "data" / "portfolio_state_copy"
    copy.mkdir()
    (copy / "portfolio_state.json").write_text(
        (state_dir / "portfolio_state.json").read_text(encoding="utf-8"), encoding="utf-8")
    assert real_book.real_book(NOW, str(live)) == {"available": False, "status": "ambiguous"}


def test_free_text_is_redacted(tmp_path):
    live, _ = _book(tmp_path, orders=[_order(
        "S1", 0, 1, 38600, "2026-12-09 09:00:00",
        reason=f"bar_close: acct {FAKE_ACCOUNT} channel={FAKE_CHANNEL}")],
        state_extra={"guard_halted": True,
                     "guard_reason": f"Account net OI mismatch on {FAKE_ACCOUNT}"})
    got = real_book.real_book(NOW, str(live))
    body = json.dumps(got, ensure_ascii=False)
    assert FAKE_ACCOUNT not in body and FAKE_CHANNEL not in body
    assert got["guard"]["halted"] is True
    assert "F***2222" in got["guard"]["reason"]
    assert got["orders"][0]["reason"].startswith("bar_close: acct F***2222")


def test_snapshot_never_modifies_anything(tmp_path):
    live, _ = _book(tmp_path)

    def tree():
        out = {}
        for root, _dirs, files in os.walk(tmp_path):
            for name in files:
                p = os.path.join(root, name)
                st = os.stat(p)
                out[p] = (st.st_size, st.st_mtime_ns)
        return out

    before = tree()
    real_book.real_book(NOW, str(live))
    real_book.real_book(NOW, str(live))
    assert tree() == before


# ── API and page ────────────────────────────────────────────────────────

@pytest.fixture
def book_server(tmp_path, monkeypatch):
    def start(base):
        monkeypatch.setattr(server.DashboardHandler, "base_dir", str(base))
        monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
        srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        servers.append(srv)
        return f"http://127.0.0.1:{srv.server_address[1]}"

    servers = []
    yield start
    for srv in servers:
        srv.shutdown()
        srv.server_close()


def _get_json(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        assert r.status == 200
        assert r.headers.get("Content-Type").startswith("application/json")
        return json.loads(r.read())


def test_api_portfolio_shape(tmp_path, book_server):
    live, _ = _book(tmp_path)
    got = _get_json(book_server(live) + "/api/portfolio")
    assert got["available"] is True
    for key in ("symbol", "execution_mode", "updated_at", "net_qty", "avg_entry",
                "pending_target_net", "guard", "broker_loss_today",
                "broker_loss_current", "orders", "orders_today", "orders_file",
                "trading_day_start"):
        assert key in got, key
    row = got["orders"][2]
    for key in ("seq", "time", "side", "qty", "filled", "net_from", "net_to",
                "effect", "price", "price_source", "estimated", "reason",
                "legs", "matched", "hedge", "today"):
        assert key in row, key
    assert row["hedge"] is True and row["legs"][0]["bot_id"] == "TMF00_depv2"


def test_api_portfolio_on_a_per_bot_install(tmp_path, book_server):
    live = tmp_path / "data" / "live"
    _sleeve_session(live, "alpha", [])
    assert _get_json(book_server(live) + "/api/portfolio") == {
        "available": False, "status": "missing"}


def test_page_polls_the_book_with_the_fleet_and_links_sleeves():
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    assert 'id="rb-box"' in html
    refresh = html[html.index("async refreshFleet()"):html.index("renderHeader() {")]
    assert '"/api/portfolio"' in refresh
    render = html[html.index("renderBook() {"):html.index("newsQuery() {")]
    assert "this.open(" in render and "rb.hedge ?" in render
    assert 'getJson("/api/portfolio").catch(' in refresh     # optional: no banner
