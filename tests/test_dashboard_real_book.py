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

from scripts.dashboard import fileio, real_book, real_pnl, real_trips, server, snapshot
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
    real_book._full_book_cache.clear()
    snapshot._stat_cache.clear()
    sleeve_book._STAT_CACHE.clear()
    real_trips._trading_date_memo.clear()
    real_trips._pre_cutover_cache.clear()
    yield
    real_trips._trading_date_memo.clear()
    real_trips._pre_cutover_cache.clear()
    real_book._full_book_cache.clear()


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


def test_full_log_is_read_past_two_hundred_lines(tmp_path):
    live, state_dir = _book(tmp_path, orders=None)
    many = [_order(f"S{i:04d}", 0 if i % 2 == 0 else -1, -1 if i % 2 == 0 else 0,
                   38000 + i, "2026-12-09 09:00:00") for i in range(500)]
    path = state_dir / "net_orders.jsonl"
    path.write_text("".join(json.dumps(o) + "\n" for o in many), encoding="utf-8")
    recs = real_book.read_orders(str(path))
    assert len(recs) == 500
    assert recs[-1]["seq_no"] == "S0499" and recs[0]["seq_no"] == "S0000"
    got = real_book.real_book(NOW, str(live))
    assert len(got["orders"]) == 500
    # 250 flat-to-flat shorts: odd index closes the even-index open.
    assert got["period"]["trips"] == 250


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
        monkeypatch.setattr(server, "now_tpe", lambda: NOW)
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
    assert "trips" in got and "period" in got and "today" in got
    assert got["current_trading_day"] == got["trading_day_key"]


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
    assert "this.refreshBook()" in refresh
    book = html[html.index("portfolioUrl(offset)"):html.index("async refreshFleet()")]
    assert "/api/portfolio?range=" in book
    render = html[html.index("renderBook() {"):html.index("newsQuery() {")]
    assert "this.open(" in render and "rb.hedge ?" in render
    assert "filter(Boolean)" in render
    assert "rb-trips" in html and "rb-orders-detail" in html
    assert "this.refreshBook().catch(" in refresh     # optional: no banner


def _trips(got):
    return list(reversed(got["trips"]))


def test_close_round_trip_gross_and_net(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("A1", 0, 1, 39010, "2026-12-09 10:00:00"),
        _order("A2", 1, 0, 39023, "2026-12-09 11:00:00"),
    ], sessions=False)
    got = real_book.real_book(NOW, str(live))
    rows = got["trips"]
    assert len(rows) == 1
    row = rows[0]
    assert (row["side"], row["lots"], row["entry_price"], row["exit_price"]) == (
        "LONG", 1, 39010, 39023)
    assert row["gross_pnl"] == 130 and row["result"] == "win"
    assert row["net_pnl"] == 130 - 46 and row["strategy"] == ""      # 2 × (15 fee + 8 tax)
    assert "source" not in row
    assert got["point_value"] == 10 and got["cost_per_rt_twd"] == 70
    assert got["period"]["gross_pnl"] == 130 and got["period"]["wins"] == 1


def test_flip_closes_one_trip_and_opens_the_next(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("F1", 0, 1, 40000, "2026-12-09 10:00:00"),
        _order("F2", 1, -1, 39900, "2026-12-09 10:30:00"),
        _order("F3", -1, 0, 39800, "2026-12-09 11:00:00"),
    ], sessions=False)
    rows = _trips(real_book.real_book(NOW, str(live)))
    assert [(r["side"], r["gross_pnl"], r["result"]) for r in rows] == [
        ("LONG", -1000, "loss"), ("SHORT", 1000, "win")]


def test_partial_fill_scale_in_and_scale_out(tmp_path):
    orders = [
        _order("P1", 0, 2, 40000, "2026-12-09 10:00:00", fill_qty=1),
        _order("P1", 0, 2, 40100, "2026-12-09 10:00:04", fill_qty=1),
        _order("P2", 2, 3, 40200, "2026-12-09 10:10:00"),
        _order("P3", 3, 1, 40300, "2026-12-09 10:20:00"),
        _order("P4", 1, 0, 40400, "2026-12-09 10:30:00"),
    ]
    live, _ = _book(tmp_path, orders=orders, sessions=False)
    got = real_book.real_book(NOW, str(live))
    assert got["open_episode"] is None
    row = got["trips"][0]
    # Partial fills 40000+40100 average 40050; scale-in 40200 → entry 40100.
    # Exits 40300*2+40400 = 121000 over 3 lots. Gross uses those notionals.
    assert row["lots"] == 3 and row["entry_price"] == 40100
    assert row["exit_price"] == 121000 / 3
    assert row["gross_pnl"] == 7000


def test_open_episode_has_no_row_and_partial_exit_is_held(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("O1", 0, 2, 40000, "2026-12-09 10:00:00"),
        _order("O2", 2, 1, 40100, "2026-12-09 10:10:00"),
    ], sessions=False, state_extra={"current_real_net_qty": 1,
                                    "avg_real_entry_price": 40000.0})
    got = real_book.real_book(NOW, str(live))
    assert got["trips"] == []
    assert got["open_episode"]["lots"] == 1 and got["open_episode"]["partial_exit"] is True
    assert got["period"]["trades"] == 0


def test_late_fill_reprices_the_round_trip(tmp_path):
    orders = [
        _order("L1", 0, 1, 40000, "2026-12-09 10:00:00"),
        _order("L2", 1, 0, 40100, "2026-12-09 11:00:00", source="estimate"),
        {"event": "late_fill", "seq_no": "L2", "fill_price": 40150, "fill_qty": 1,
         "fill_time": "2026-12-09 11:00:05", "price_source": "deal"},
    ]
    live, _ = _book(tmp_path, orders=orders, sessions=False)
    row = real_book.real_book(NOW, str(live))["trips"][0]
    assert row["exit_price"] == 40150 and row["gross_pnl"] == 1500
    assert row["estimated"] is False


def test_missing_price_is_not_guessed(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("M1", 0, 1, 0, "2026-12-09 10:00:00", fill_qty=0),
        _order("M2", 1, 0, 40100, "2026-12-09 11:00:00"),
    ], sessions=False)
    got = real_book.real_book(NOW, str(live))
    row = got["trips"][0]
    assert row["missing"] is True and row["gross_pnl"] is None
    assert got["period"]["missing"] == 1 and got["period"]["trades"] == 0


def test_estimated_price_is_marked_and_counted(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("E1", 0, 1, 40000, "2026-12-09 10:00:00", source="estimate"),
        _order("E2", 1, 0, 40100, "2026-12-09 11:00:00"),
    ], sessions=False)
    got = real_book.real_book(NOW, str(live))
    row = got["trips"][0]
    assert row["estimated"] is True and row["gross_pnl"] == 1000
    assert got["period"]["estimated"] == 1 and got["period"]["trades"] == 1


def test_leg_price_fallback_when_the_match_is_unambiguous(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("S0945", 0, -1, 0, "2026-12-07 09:45:00", fill_qty=0),
        _order("S1343", -1, 0, 0, "2026-12-07 13:43:00", fill_qty=0),
    ], sessions=False)
    _sleeve_session(live, "short_only", [_trade(
        "SHORT", "2026-12-07 09:45", 39300, 39310, "S0945",
        "2026-12-07 13:43", 38900, 38898, "S1343")])
    row = real_book.real_book(NOW, str(live))["trips"][0]
    assert (row["entry_price"], row["exit_price"], row["gross_pnl"]) == (39310, 38898, 4120)
    assert row["missing"] is False


def test_unknown_entry_when_the_log_starts_in_a_position(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("U1", 1, 0, 40100, "2026-12-09 11:00:00"),
    ], sessions=False)
    row = real_book.real_book(NOW, str(live))["trips"][0]
    assert row["missing"] is True and row["entry_price"] is None
    assert row["gross_pnl"] is None


def test_issue_1221_worked_example(tmp_path):
    orders = [
        _order("D1", 0, 1, 39010, "2026-12-18 17:17:00"),
        _order("D2", 1, 0, 39023, "2026-12-18 23:01:00"),
        _order("D3", 0, 1, 39079, "2026-12-18 23:16:00"),
        _order("D4", 1, 0, 39598, "2026-12-19 04:58:00"),
        _order("D5", 0, 1, 39273, "2026-12-21 09:01:00"),
        _order("D6", 1, 0, 39265, "2026-12-21 09:16:00"),
        _order("D7", 0, 1, 39474, "2026-12-21 09:46:00"),
        _order("D8", 1, 0, 39887, "2026-12-21 13:42:00"),
    ]
    live, _ = _book(tmp_path, orders=orders, sessions=False)
    now = datetime(2026, 12, 21, 14, 0, tzinfo=TZ_TPE)
    got = real_book.real_book(now, str(live))
    rows = _trips(got)
    assert [r["gross_pnl"] for r in rows] == [130, 5190, -80, 4130]
    assert sum(r["gross_pnl"] for r in rows) == 9370
    assert got["period"]["wins"] == 3 and got["period"]["losses"] == 1
    # #476: 實單帳本 labels the TAIFEX trading date. Friday night and
    # Monday day share 2026-12-21, so 今天 matches the broker's day.
    by_day = {d["trading_day"]: d for d in got["days"]}
    assert list(by_day) == ["2026-12-21"]
    assert by_day["2026-12-21"]["gross_pnl"] == 9370
    assert by_day["2026-12-21"]["wins"] == 3
    assert got["today"]["trading_day"] == "2026-12-21"
    assert got["today"]["gross_pnl"] == 9370
    assert got["current_trading_day"] == "2026-12-21"


def test_pre_cutover_real_trades_are_kept_once_and_paper_is_dropped(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("C1", 0, 1, 39000, "2026-12-07 10:00:00"),
        _order("C2", 1, 0, 39010, "2026-12-07 11:00:00"),
    ], sessions=False)
    real_trade = {
        "tag": "Long", "side": "LONG", "qty": 1,
        "entry_price": 38000, "exit_price": 38100,
        "entry_dt": "2026-12-01 10:00", "exit_dt": "2026-12-01 11:00",
        "pnl": 1000, "real_entry_price": 38000, "real_exit_price": 38100,
        "real_exit_estimated": False, "source": "real",
        "entry_order_seq": "OLD1", "exit_order_seq": "OLD2",
    }
    paper = dict(real_trade, source="paper", entry_order_seq="", exit_order_seq="",
                 real_entry_price=0, real_exit_price=0, entry_dt="2026-12-02 10:00",
                 exit_dt="2026-12-02 11:00")
    post = dict(real_trade, entry_dt="2026-12-08 10:00", exit_dt="2026-12-08 11:00",
                entry_order_seq="C1", exit_order_seq="C2")
    _sleeve_session(live, "legacy_bot", [real_trade, paper, post])
    archive = tmp_path / "data" / "archive" / "TMF00_legacy_bot"
    archive.mkdir(parents=True)
    (archive / "session.json").write_text(
        (live / "TMF00_legacy_bot" / "session.json").read_text(encoding="utf-8"),
        encoding="utf-8")
    got = real_book.real_book(NOW, str(live))
    rows = _trips(got)
    pre = [r for r in rows if r["era"] == "pre_cutover"]
    assert len(pre) == 1 and pre[0]["gross_pnl"] == 1000
    assert pre[0]["strategy"] == "legacy_bot"
    assert "TMF00_legacy_bot" not in json.dumps(pre[0])
    assert "source" not in pre[0]
    assert got["history"]["duplicates_dropped"] == 1
    assert got["history"]["coordinator_trips"] == 1
    assert got["period"]["gross_pnl"] == 1100


def test_pre_92_session_price_is_estimated(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("C1", 0, 1, 39000, "2026-12-07 10:00:00"),
        _order("C2", 1, 0, 39010, "2026-12-07 11:00:00"),
    ], sessions=False)
    trade = {
        "side": "SHORT", "qty": 1, "entry_price": 45100, "exit_price": 45012,
        "entry_dt": "2026-06-26 15:01", "exit_dt": "2026-06-27 04:58",
        "pnl": 880, "real_entry_price": 45104, "real_exit_price": 45811,
        "source": "real", "real_entry_dt": "2026-06-26 15:01:02",
        "real_exit_dt": "2026-06-27 04:58:38",
    }
    _sleeve_session(live, "old_real", [trade])
    row = [r for r in real_book.real_book(NOW, str(live))["trips"]
           if r["era"] == "pre_cutover"][0]
    assert row["estimated"] is True and row["gross_pnl"] == 880
    assert (row["entry_price"], row["exit_price"]) == (45100, 45012)


def test_unrounded_partial_fill_pnl_from_the_coordinator_log(tmp_path):
    """1@39000 + 1@39001 closed at 39010 is +190, not +200 after rounding."""
    from src.portfolio.coordinator import PortfolioCoordinator
    from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig

    live, state_dir = _book(tmp_path, orders=None, sessions=False)
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(symbol="TMF00", point_value=10),
        specs=[], sleeves={}, state_dir=state_dir, execution_mode="auto")

    def write(seq, cur, tgt, price, qty, when):
        intent = NetOrderIntent(
            symbol="TMF00", current_net_qty=cur, target_net_qty=tgt,
            delta_qty=tgt - cur, buy_sell="BUY" if tgt > cur else "SELL",
            qty=abs(tgt - cur), is_risk_reducing=abs(tgt) < abs(cur),
            price_hint=price, reason="bar_close: rebalance",
            ts=when.replace(" ", "T") + "+08:00")
        coord._append_net_order_log(
            intent, seq_no=seq, fill_price=price, fill_qty=qty,
            fill_time=when, price_source="deal")

    write("W1", 0, 2, 39000, 1, "2026-12-09 10:00:00")
    write("W1", 0, 2, 39001, 1, "2026-12-09 10:00:04")
    write("W2", 2, 0, 39010, 2, "2026-12-09 10:30:00")
    got = real_book.real_book(NOW, str(live))
    order = [r for r in got["orders"] if r["seq"] == "W1"][0]
    assert order["price"] == 39000.5
    row = got["trips"][0]
    assert row["lots"] == 2 and row["entry_price"] == 39000.5
    assert row["exit_price"] == 39010 and row["gross_pnl"] == 190
    assert row["gross_pnl"] != 200


def test_pre_92_display_prices_match_classify(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("C1", 0, 1, 39000, "2026-12-07 10:00:00"),
        _order("C2", 1, 0, 39010, "2026-12-07 11:00:00"),
    ], sessions=False)
    trade = {
        "side": "LONG", "qty": 1, "entry_price": 45000, "exit_price": 45100,
        "entry_dt": "2026-06-26 15:01", "exit_dt": "2026-06-27 04:58",
        "pnl": 1000, "real_entry_price": 41, "real_exit_price": 133,
        "source": "real", "real_entry_dt": "2026-06-26 15:01:02",
        "real_exit_dt": "2026-06-27 04:58:38",
    }
    _sleeve_session(live, "old_real", [trade])
    row = [r for r in real_book.real_book(NOW, str(live))["trips"]
           if r["era"] == "pre_cutover"][0]
    classified = real_pnl.classify(trade, 10)
    assert classified["status"] == "estimated" and classified["real_pnl"] == 1000
    assert (row["entry_price"], row["exit_price"]) == (45000, 45100)
    assert row["entry_price"] != 41 and row["exit_price"] != 133
    assert row["gross_pnl"] == classified["real_pnl"] and row["estimated"] is True


def test_paper_coordinator_orders_are_not_round_trips(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("P1", 0, 1, 39000, "2026-12-09 10:00:00", mode="paper", source="paper"),
        _order("P2", 1, 0, 39100, "2026-12-09 11:00:00", mode="paper", source="paper"),
    ], sessions=False)
    got = real_book.real_book(NOW, str(live))
    assert got["trips"] == [] and got["orders"]


def _day_names(html):
    start = html.index("function sessionName(")
    return html[start:html.index("function bdayKey(")]


def test_header_render_never_emits_null_text():
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    helpers = html[html.index("const BOOK_RANGES"):html.index("const App = {")]
    render = html[html.index("  renderBook() {"):html.index("  tripRow(r) {")]
    assert "].filter(Boolean))" in render
    prog = r"""
const kids = [];
const head = { replaceChildren(...xs) { kids.push(...xs); } };
const nodes = { "rb-head": head };
function $(id) {
  if (!nodes[id]) nodes[id] = { hidden: false, textContent: "", open: false, value: "7d",
    tBodies: [{ replaceChildren() {} }], replaceChildren() {}, ontoggle: null };
  return nodes[id];
}
function el(tag, props, ...ch) { return { tag, ch: ch.filter(c => c != null).map(String) }; }
function t(k) { return k; }
function money(v) { return String(v); }
function modeBadge() { return "mode"; }
function signedLots(n) { return String(n); }
function fmtInt(v) { return String(v); }
function signedText(v) { return String(v); }
""" + _day_names(html) + helpers + r"""
const App = {
  book: { available: true, guard: {}, net_qty: 0, avg_entry: null,
          pending_target_net: null, broker_loss_current: true, broker_loss_today: 0,
          updated_at: "2026-12-17 17:42:00", today: { gross_pnl: 0, net_pnl: 0, trades: 0, wins: 0, losses: 0 },
          period: { gross_pnl: 0, net_pnl: 0, trades: 0, wins: 0, losses: 0 },
          trips: [], days: [], orders: [], orders_file: true, history: { notes: [] } },
  bookAll: false, bookOrdersOpen: false, bookRange: "7d",
""" + render + r"""
};
App.renderBook();
const text = kids.map(k => typeof k === "string" ? k : (k && k.ch ? k.ch.join("") : String(k))).join(" ");
if (kids.some(k => k == null) || /\bnull\b/.test(text)) {
  console.error(JSON.stringify({ kids, text }));
  process.exit(1);
}
console.log("ok");
"""
    run = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr + run.stdout
    assert "ok" in run.stdout


def test_single_strategy_coordinator_round_trip_shows_name_once(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("A1", 0, 1, 39010, "2026-12-09 10:00:00"),
        _order("A2", 1, 0, 39023, "2026-12-09 11:00:00"),
    ], sessions=False)
    _sleeve_session(live, "depv2", [_trade(
        "LONG", "2026-12-09 10:00", 39010, 39010, "A1",
        "2026-12-09 11:00", 39023, 39023, "A2")])
    row = real_book.real_book(NOW, str(live))["trips"][0]
    assert row["strategy"] == "DEPV2"
    assert row["strategy"].count("DEPV2") == 1
    assert "source" not in row


def test_merged_coordinator_round_trip_lists_distinct_strategies(tmp_path):
    live, _ = _book(tmp_path)
    rows = _trips(real_book.real_book(NOW, str(live)))
    assert [r["strategy"] for r in rows] == [
        "ShortOnly, DEPV2", "DEPV2, ShortOnly"]
    assert all("source" not in r for r in rows)


def test_flip_assigns_exit_strategy_to_the_closed_trip(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("F1", 0, 1, 40000, "2026-12-09 10:00:00"),
        _order("F2", 1, -1, 39900, "2026-12-09 10:30:00"),
        _order("F3", -1, 0, 39800, "2026-12-09 11:00:00"),
    ], sessions=False)
    _sleeve_session(live, "depv2", [_trade(
        "LONG", "2026-12-09 10:00", 40000, 40000, "F1",
        "2026-12-09 10:30", 39900, 39900, "F2")])
    _sleeve_session(live, "short_only", [_trade(
        "SHORT", "2026-12-09 10:30", 39900, 39900, "F2",
        "2026-12-09 11:00", 39800, 39800, "F3")])
    rows = _trips(real_book.real_book(NOW, str(live)))
    assert [r["strategy"] for r in rows] == ["DEPV2", "ShortOnly"]


def test_coordinator_round_trip_without_matched_legs_has_empty_strategy(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("A1", 0, 1, 39010, "2026-12-09 10:00:00"),
        _order("A2", 1, 0, 39023, "2026-12-09 11:00:00"),
    ], sessions=False)
    row = real_book.real_book(NOW, str(live))["trips"][0]
    assert row["strategy"] == ""
    dumped = json.dumps(row)
    assert "null" not in dumped and "undefined" not in dumped
    assert "net_orders.jsonl" not in dumped
    assert ".json" not in (row["strategy"] or "")


def test_coordinator_trip_uses_log_contributors_when_legs_are_unmatched(tmp_path):
    open_ = _order("C1", 0, 1, 39010, "2026-12-09 10:00:00")
    close = _order("C2", 1, 0, 39023, "2026-12-09 11:00:00")
    open_["contributions"] = [
        {"sleeve_id": "depv2", "strategy_name": "DEPV2",
         "execution_mode": "real", "raw_position": 1, "effective_weight": 1.0},
        {"sleeve_id": "flat", "strategy_name": "Idle",
         "execution_mode": "real", "raw_position": 0, "effective_weight": 0.0},
    ]
    close["contributors"] = [{"sleeve": "depv2", "strategy": "DEPV2"}]
    live, _ = _book(tmp_path, orders=[open_, close], sessions=False)
    row = real_book.real_book(NOW, str(live))["trips"][0]
    assert row["strategy"] == "DEPV2"


def test_blank_state_strategy_falls_back_to_session_label(tmp_path):
    live, state_dir = _book(tmp_path, orders=[
        _order("A1", 0, 1, 39010, "2026-12-09 10:00:00"),
        _order("A2", 1, 0, 39023, "2026-12-09 11:00:00"),
    ], sessions=False)
    _sleeve_session(live, "depv2", [_trade(
        "LONG", "2026-12-09 10:00", 39010, 39010, "A1",
        "2026-12-09 11:00", 39023, 39023, "A2")])
    state = json.loads((state_dir / "portfolio_state.json").read_text(encoding="utf-8"))
    for row in state["sleeves"]:
        if row["sleeve_id"] == "depv2":
            row["strategy_name"] = ""
    (state_dir / "portfolio_state.json").write_text(json.dumps(state), encoding="utf-8")
    sleeve_book._STAT_CACHE.clear()
    snapshot._stat_cache.clear()
    got = real_book.real_book(NOW, str(live))
    assert got["trips"][0]["strategy"] == "depv2"
    assert got["orders"][0]["legs"][0]["strategy"] == "depv2"


def test_pre_cutover_trip_shows_session_strategy_not_filename(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("C1", 0, 1, 39000, "2026-12-07 10:00:00"),
        _order("C2", 1, 0, 39010, "2026-12-07 11:00:00"),
    ], sessions=False)
    trade = {
        "tag": "Long", "side": "LONG", "qty": 1,
        "entry_price": 38000, "exit_price": 38100,
        "entry_dt": "2026-12-01 10:00", "exit_dt": "2026-12-01 11:00",
        "pnl": 1000, "real_entry_price": 38000, "real_exit_price": 38100,
        "real_exit_estimated": False, "source": "real",
        "entry_order_seq": "OLD1", "exit_order_seq": "OLD2",
    }
    named = live / "TMF00_named_bot"
    named.mkdir()
    (named / "session.json").write_text(json.dumps({
        "strategy": "NamedPullback", "symbol": "TMF00", "bot_name": "named_bot",
        "point_value": 10, "broker": {"position_size": 0, "trades": [trade]},
    }), encoding="utf-8")
    blank = live / "TMF00_blank_bot"
    blank.mkdir()
    blank_trade = dict(trade, entry_dt="2026-12-02 10:00", exit_dt="2026-12-02 11:00",
                       entry_order_seq="OLD3", exit_order_seq="OLD4")
    (blank / "session.json").write_text(json.dumps({
        "strategy": "", "symbol": "TMF00", "bot_name": "blank_bot",
        "point_value": 10, "broker": {"position_size": 0, "trades": [blank_trade]},
    }), encoding="utf-8")
    rows = [r for r in real_book.real_book(NOW, str(live))["trips"]
            if r["era"] == "pre_cutover"]
    by_entry = {r["entry_time"][:10]: r for r in rows}
    assert by_entry["2026-12-01"]["strategy"] == "NamedPullback"
    assert by_entry["2026-12-02"]["strategy"] == ""
    dumped = json.dumps(rows)
    assert "TMF00_named_bot" not in dumped and "TMF00_blank_bot" not in dumped
    assert "session.json" not in dumped
    assert all("source" not in r for r in rows)


def test_trip_strategy_is_redacted(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("A1", 0, 1, 39010, "2026-12-09 10:00:00"),
        _order("A2", 1, 0, 39023, "2026-12-09 11:00:00"),
    ], sessions=False, state_extra={"sleeves": [
        {"sleeve_id": "depv2", "strategy_name": f"DEPV2 {FAKE_ACCOUNT}",
         "execution_mode": "real", "virtual_position": 0, "trades": 1},
    ]})
    _sleeve_session(live, "depv2", [_trade(
        "LONG", "2026-12-09 10:00", 39010, 39010, "A1",
        "2026-12-09 11:00", 39023, 39023, "A2")])
    body = json.dumps(real_book.real_book(NOW, str(live)), ensure_ascii=False)
    assert FAKE_ACCOUNT not in body
    assert "F***2222" in real_book.real_book(NOW, str(live))["trips"][0]["strategy"]


def test_page_round_trip_table_uses_strategy_not_source():
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    table = html[html.index('<table id="rb-trips">'):html.index('<table id="rb-days">')]
    assert 'data-i18n="rb.strategy"' in table
    assert 'data-i18n="rb.source"' not in table
    assert "來源" not in table
    trip = html[html.index("  tripRow(r) {"):html.index("  bookRow(o) {")]
    assert 't("rb.strategy")' in trip and "r.strategy" in trip
    assert 't("rb.source")' not in trip and "r.source" not in trip
    from tests.test_dashboard_i18n import i18n_tables
    zh, en = i18n_tables(html)
    assert zh["rb.strategy"] == "策略" and en["rb.strategy"] == "Strategy"
    assert "rb.source" not in zh and "rb.source" not in en


def test_current_trading_day_is_the_taifex_trading_date(tmp_path):
    # #476: 實單帳本 follows the broker trading date, not trading_day_key's
    # night-open date. Guard / broker_loss_current still use trading_day_key.
    live, _ = _book(tmp_path)
    day = real_book.real_book(NOW, str(live))
    night = datetime(2026, 12, 9, 20, 0, tzinfo=TZ_TPE)
    night_book = real_book.real_book(night, str(live))
    assert day["current_trading_day"] == "2026-12-09"
    assert night_book["current_trading_day"] == "2026-12-10"
    assert day["trading_day_key"] == day["current_trading_day"]
    from src.live.trading_guard import trading_day_key
    assert trading_day_key(NOW) == "2026-12-08"
    assert day["broker_loss_current"] is True


def _tpe(text):
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ_TPE)


@pytest.mark.parametrize("when", [
    "2026-12-18 17:17",
    "2026-12-19 04:58",
    "2026-12-21 09:16",
    "2026-12-21 13:42",
])
def test_friday_night_and_monday_day_share_monday_trading_date(when):
    assert real_trips.taifex_trading_date(_tpe(when)) == "2026-12-21"


def test_monday_today_includes_friday_night_and_monday_day_trips(tmp_path):
    orders = [
        _order("D1", 0, 1, 39010, "2026-12-18 17:17:00"),
        _order("D2", 1, 0, 39023, "2026-12-18 23:01:00"),
        _order("D3", 0, 1, 39079, "2026-12-18 23:16:00"),
        _order("D4", 1, 0, 39598, "2026-12-19 04:58:00"),
        _order("D5", 0, 1, 39273, "2026-12-21 09:01:00"),
        _order("D6", 1, 0, 39265, "2026-12-21 09:16:00"),
        _order("D7", 0, 1, 39474, "2026-12-21 09:46:00"),
        _order("D8", 1, 0, 39887, "2026-12-21 13:42:00"),
    ]
    live, _ = _book(tmp_path, orders=orders, sessions=False)
    now = datetime(2026, 12, 21, 13, 42, tzinfo=TZ_TPE)
    got = real_book.real_book(now, str(live))
    rows = _trips(got)
    assert [r["trading_day"] for r in rows] == ["2026-12-21"] * 4
    assert got["current_trading_day"] == "2026-12-21"
    assert got["today"]["trading_day"] == got["current_trading_day"]
    assert got["today"]["gross_pnl"] == 9370
    assert got["today"]["trades"] == 4
    # Friday night and Monday's day session share a trading day, but the
    # page leads with the session: Monday's alone.
    assert (got["session"]["gross_pnl"], got["session"]["trades"]) == (4050, 2)
    assert got["current_night"] == "2026-12-18" and got["days"][0]["night"] == "2026-12-18"


def test_session_total_on_a_holiday_is_the_last_night(tmp_path):
    live, _ = _book(tmp_path, orders=[
        _order("H1", 0, 1, 37936, "2026-12-24 09:01:00"), _order("H2", 1, 0, 38256, "2026-12-24 13:43:00"),
        _order("H3", 0, 1, 38475, "2026-12-24 22:46:00"), _order("H4", 1, 0, 38542, "2026-12-24 23:46:00"),
        _order("H5", 0, 1, 38396, "2026-12-25 01:46:00"), _order("H6", 1, 0, 38142, "2026-12-25 03:31:00"),
    ], sessions=False)
    got = real_book.real_book(_tpe("2026-12-25 10:19"), str(live))
    assert (got["session"]["gross_pnl"], got["session"]["net_pnl"]) == (-1870, -1962)
    assert got["today"]["net_pnl"] == -1962 and got["current_night"] == "2026-12-24"
    # Same trading day, next session: the lead starts again from zero.
    got = real_book.real_book(_tpe("2026-12-28 08:45"), str(live))
    assert got["session"]["trades"] == 0 and got["today"]["net_pnl"] == -1962


def _period(now="2026-12-25 10:19", **over):
    """The 12-24 and 12-28 trading days as the account traded them."""
    book = {"broker_loss_current": True, "broker_loss_today": 4230, "current_night": "2026-12-24",
            "net_qty": 0, "avg_entry": None, "point_value": 10, "orders": [{"time": "2026-12-25 03:31:07"}],
            "today": {"net_pnl": -1962, "trades": 2, "missing": 0},
            "days": [{"trading_day": "2026-12-28", "net_pnl": -1962, "missing": 0},
                     {"trading_day": "2026-12-24", "net_pnl": 6192, "missing": 0}], **over}
    return real_book._broker_period(book, _tpe(now), last_price=over.pop("last_price", 38000))


@pytest.mark.parametrize("raw, removed", [(4230, 6192), (-1962, 0)])
def test_broker_figure_covers_the_same_sessions_before_and_after_its_reset(raw, removed):
    got = _period(broker_loss_today=raw)
    assert (got["value"], got["removed"], got["diff"], got["agrees"]) == (-1962, removed, 0, True)
    assert got["raw"] == raw


def test_broker_figure_says_when_it_does_not_agree():
    # A manual trade outside the bots, before and after the reset.
    for raw in (4230 - 846, -1962 - 846):
        got = _period(broker_loss_today=raw)
        assert (got["diff"], got["agrees"]) == (-846, False), raw


def test_broker_figure_is_not_judged_when_it_cannot_be():
    assert _period("2026-12-25 03:32")["agrees"] is None              # the fill may be newer than the poll
    assert _period(today={"net_pnl": 0, "trades": 1, "missing": 1})["agrees"] is None
    held = _period(net_qty=1, avg_entry=38000, broker_loss_today=-1950)
    assert held["open"] is True and held["agrees"] is None and held["value"] == -1950
    assert _period(net_qty=1, avg_entry=None) is None                 # open P&L unknown
    assert _period(broker_loss_current=False) is None
    assert _period("2026-12-28 05:25", broker_loss_today=0) is None   # zero while the reset runs
    # The previous day is not known in full, so it is not taken out.
    days = [{"trading_day": "2026-12-24", "net_pnl": 6192, "missing": 1}]
    assert _period(days=days)["removed"] == 0
    # Its last trades were two trading days ago: the broker cleared them already.
    days = [{"trading_day": "2026-12-23", "net_pnl": 6192, "missing": 0}]
    assert _period(days=days)["removed"] == 0


@pytest.mark.parametrize("when", [
    "2026-12-21 15:00",
    "2026-12-22 10:00",
])
def test_monday_night_opens_tuesday_trading_date(when):
    assert real_trips.taifex_trading_date(_tpe(when)) == "2026-12-22"


def test_pre_holiday_night_session_buckets_to_next_open_day():
    # Thu 2026-12-31 night; Fri 2027-01-01 is a TAIFEX holiday.
    assert real_trips.taifex_trading_date(_tpe("2026-12-31 20:00")) == "2027-01-04"


def test_calendar_unavailable_fallback_skips_weekend(monkeypatch):
    def _boom(*_a, **_k):
        raise RuntimeError("calendar unavailable")

    monkeypatch.setattr(snapshot, "trading_day_start", _boom)
    monkeypatch.setattr("src.regime.switch_logic.latest_night_session", _boom)
    monkeypatch.setattr("src.regime.switch_logic._is_closed_day", _boom)
    real_trips._trading_date_memo.clear()
    assert real_trips.taifex_trading_date(_tpe("2026-12-18 17:17")) == "2026-12-21"
    assert real_trips.taifex_trading_date(_tpe("2026-12-19 04:58")) == "2026-12-21"
    assert real_trips.taifex_trading_date(_tpe("2026-12-21 09:16")) == "2026-12-21"
    assert real_trips.taifex_trading_date(_tpe("2026-12-21 15:00")) == "2026-12-22"
    assert real_trips.taifex_trading_date(_tpe("2026-12-20 10:00")) == "2026-12-21"


def test_page_round_trip_range_filter_defaults_and_i18n():
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    box = html[html.index('id="rb-box"'):html.index('id="rb-trips"')]
    assert 'id="rb-range"' in box
    assert 'value="7d"' in box and "selected" in box
    for value in ("today", "7d", "30d", "all"):
        assert f'value="{value}"' in box
    from tests.test_dashboard_i18n import i18n_tables
    zh, en = i18n_tables(html)
    assert "rb.range_today" not in zh      # named by its sessions, filled in at render
    assert 'id="rb-range-today"' in box
    assert zh["rb.range_7d"] == "近 7 天" and en["rb.range_7d"] == "Last 7 days"
    assert zh["rb.range_30d"] == "近 30 天" and en["rb.range_30d"] == "Last 30 days"
    assert zh["rb.range_all"] == "全部" and en["rb.range_all"] == "All"
    assert "全期累計" in zh["rb.period"] and en["rb.period"].startswith("All-time")
    render = html[html.index("  renderBook() {"):html.index("  tripRow(r) {")]
    assert "this.bookRange" in render
    assert "rb.no_trips_range" in render
    assert "rb.range_sum" in render and "rb.period" in render
    assert 'bookRange: "7d"' in html


def test_book_range_filter_js_uses_trading_day_window():
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    helpers = html[html.index("const BOOK_RANGES"):html.index("const App = {")]
    prog = helpers + r"""
const current = "2026-12-20";
if (shiftIsoDay(current, -6) !== "2026-12-14") throw new Error("7d start");
if (shiftIsoDay(current, -29) !== "2026-11-21") throw new Error("30d start");
if (!dayInBookRange("2026-12-20", current, "today")) throw new Error("today in");
if (dayInBookRange("2026-12-19", current, "today")) throw new Error("today out");
if (!dayInBookRange("2026-12-14", current, "7d")) throw new Error("7d edge");
if (dayInBookRange("2026-12-13", current, "7d")) throw new Error("7d before");
if (!dayInBookRange("2026-11-21", current, "30d")) throw new Error("30d edge");
if (dayInBookRange("2026-11-20", current, "30d")) throw new Error("30d before");
if (!dayInBookRange("2026-01-01", current, "all")) throw new Error("all");
if (dayInBookRange("", current, "7d")) throw new Error("blank day");
const sum = summarizeBookTrips([
  { gross_pnl: 130, net_pnl: 60, result: "win", missing: false, estimated: false },
  { gross_pnl: -80, net_pnl: -150, result: "loss", missing: false, estimated: true },
  { gross_pnl: null, net_pnl: null, result: "", missing: true, estimated: false },
]);
if (sum.trades !== 2 || sum.wins !== 1 || sum.losses !== 1) throw new Error(JSON.stringify(sum));
if (sum.gross_pnl !== 50 || sum.missing !== 1 || sum.estimated !== 1) throw new Error(JSON.stringify(sum));
console.log("ok");
"""
    run = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr + run.stdout
    assert "ok" in run.stdout


def test_book_range_survives_refresh_and_empty_range_keeps_all_time_summary():
    import shutil
    import subprocess
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    helpers = html[html.index("const BOOK_RANGES"):html.index("const App = {")]
    render = html[html.index("  renderBook() {"):html.index("  tripRow(r) {")]
    prog = r"""
const kids = [];
const sumKids = [];
const tripRows = [];
const nodes = {};
function $(id) {
  if (!nodes[id]) nodes[id] = {
    hidden: false, textContent: "", open: false, value: "7d",
    tBodies: [{ replaceChildren(...xs) { if (id === "rb-trips") tripRows.push(...xs); } }],
    replaceChildren(...xs) { if (id === "rb-sum") { sumKids.length = 0; sumKids.push(...xs); } },
    ontoggle: null, onchange: null,
  };
  return nodes[id];
}
function el(tag, props, ...ch) { return { tag, props, ch: ch.filter(c => c != null) }; }
function t(k, p) { return p ? k + JSON.stringify(p) : k; }
function money(v) { return String(v); }
function modeBadge() { return "mode"; }
function signedLots(n) { return String(n); }
function fmtInt(v) { return String(v); }
function signedText(v) { return String(v); }
function td() { return {}; }
""" + _day_names(html) + helpers + r"""
const App = {
  book: { available: true, guard: {}, net_qty: 0, avg_entry: null,
          pending_target_net: null, broker_loss_current: false, broker_loss_today: 0,
          updated_at: "", today: { gross_pnl: 0, net_pnl: 0, trades: 0, wins: 0, losses: 0 },
          period: { gross_pnl: 9370, net_pnl: 9090, trades: 4, wins: 3, losses: 1, missing: 0, estimated: 0 },
          current_trading_day: "2026-12-20", trading_day_key: "2026-12-20",
          trips: [{ trading_day: "2026-12-01", gross_pnl: 1000, net_pnl: 930, result: "win" }],
          days: [{ trading_day: "2026-12-01", gross_pnl: 1000, net_pnl: 930, trades: 1, wins: 1, losses: 0 }],
          orders: [], orders_file: true, history: { notes: [] }, cost_per_rt_twd: 70 },
  bookAll: false, bookOrdersOpen: false, bookRange: "today",
  tripRow(r) { return { trip: r.trading_day }; },
""" + render + r"""
};
App.renderBook();
if (App.bookRange !== "today") throw new Error("range reset");
if ($("rb-range").value !== "today") throw new Error("select not restored");
const empty = JSON.stringify(tripRows);
if (!empty.includes("rb.no_trips_range")) throw new Error(empty);
const sumText = JSON.stringify(sumKids);
if (!sumText.includes("rb.range_sum") || !sumText.includes("rb.period")) throw new Error(sumText);
App.bookRange = "all";
tripRows.length = 0;
App.renderBook();
if (!JSON.stringify(tripRows).includes("2026-12-01")) throw new Error("all hid trip");
if ($("rb-range").value !== "all") throw new Error("all not kept");
console.log("ok");
"""
    run = subprocess.run([node, "-e", prog], capture_output=True, text=True, timeout=20)
    assert run.returncode == 0, run.stderr + run.stdout
    assert "ok" in run.stdout
