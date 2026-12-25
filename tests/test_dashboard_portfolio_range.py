"""#477: /api/portfolio range filter, pre-cutover cache, gzip JSON, page wiring.

The overview used to download every completed real round trip and every
coordinator order every 5 s, then filter in the page. These tests pin the
server-side range, the pre-cutover session cache, gzip, and the page's
``?range=`` / load-more hooks.
"""

from __future__ import annotations

import gzip
import json
import os
import threading
import urllib.request
from datetime import datetime, timedelta

import pytest

from scripts.dashboard import real_book, real_trips, server, snapshot
from scripts.monitor.common import TZ_TPE
from tests.test_dashboard_real_book import NOW, _book, _order, _sleeve_session, _trade

HTML = os.path.join(os.path.dirname(server.__file__), "static", "index.html")


@pytest.fixture(autouse=True)
def _fresh_range_caches():
    real_book._orders_cache.clear()
    real_book._full_book_cache.clear()
    real_trips._pre_cutover_cache.clear()
    snapshot._stat_cache.clear()
    real_trips._trading_date_memo.clear()
    yield
    real_book._full_book_cache.clear()
    real_trips._pre_cutover_cache.clear()


def _html() -> str:
    return open(HTML, encoding="utf-8").read()


def _shift(iso: str, days: int) -> str:
    dt = datetime.strptime(iso, "%Y-%m-%d") + timedelta(days=days)
    return dt.strftime("%Y-%m-%d")


def _rt(seq_a, seq_b, day, hour_in=10, hour_out=11, px_in=39000, px_out=39010):
    return [
        _order(seq_a, 0, 1, px_in, f"{day} {hour_in:02d}:00:00"),
        _order(seq_b, 1, 0, px_out, f"{day} {hour_out:02d}:00:00"),
    ]


def _history_orders():
    """Round trips on today / 7d edge / 30d-only / older-than-30d, plus filler."""
    orders = []
    orders += _rt("T1", "T2", "2026-12-09")          # today
    orders += _rt("W1", "W2", "2026-12-03")          # 7d start (current-6)
    orders += _rt("W3", "W4", "2026-12-02")          # just outside 7d
    orders += _rt("M1", "M2", "2026-11-10")          # 30d start (current-29)
    orders += _rt("M3", "M4", "2026-11-09")          # just outside 30d
    orders += _rt("O1", "O2", "2026-10-01")          # all-only
    # 52 extra all-only trips so range=all pages at 50.
    for i in range(52):
        day = f"2026-09-{(i % 28) + 1:02d}"
        orders += _rt(f"P{i}A", f"P{i}B", day, px_in=38000 + i, px_out=38010 + i)
    return orders


@pytest.fixture
def book_server(monkeypatch):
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


def _get(url, *, encoding=None):
    req = urllib.request.Request(url)
    if encoding is not None:
        req.add_header("Accept-Encoding", encoding)
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.status, r.headers, r.read()


def _get_json(url):
    status, headers, body = _get(url)
    assert status == 200
    assert headers.get("Content-Type", "").startswith("application/json")
    encoding = (headers.get("Content-Encoding") or "").lower()
    if encoding == "gzip":
        body = gzip.decompress(body)
    return json.loads(body)


def _days(rows, key="trading_day"):
    return [r.get(key) for r in rows]


def _order_days(orders):
    out = []
    for row in orders:
        when = snapshot.parse_tpe(row.get("time"))
        out.append(real_trips.taifex_trading_date(when) if when else "")
    return out


# ── 1. range filter + pagination ────────────────────────────────────────

def test_portfolio_range_7d_default_and_invalid_keep_all_time_period(tmp_path, book_server):
    live, _ = _book(tmp_path, orders=_history_orders(), sessions=False)
    base = book_server(live)
    full = real_book.real_book(NOW, str(live))
    period = full["period"]
    today_sum = full["today"]
    current = full["current_trading_day"]
    assert current == "2026-12-09"
    start_7d = _shift(current, -6)

    for path in ("/api/portfolio?range=7d", "/api/portfolio", "/api/portfolio?range=bogus"):
        got = _get_json(base + path)
        assert got["available"] is True
        assert got["period"] == period
        assert got["today"] == today_sum
        assert got.get("range") == "7d"
        trip_days = _days(got["trips"])
        day_keys = _days(got["days"])
        order_days = _order_days(got["orders"])
        assert trip_days, path
        assert all(start_7d <= d <= current for d in trip_days), (path, trip_days)
        assert all(start_7d <= d <= current for d in day_keys), (path, day_keys)
        assert all(start_7d <= d <= current for d in order_days), (path, order_days)
        assert "2026-12-09" in trip_days and "2026-12-03" in trip_days
        assert "2026-12-02" not in trip_days
        assert "2026-10-01" not in trip_days
        assert got["period"]["trips"] > len(got["trips"])
        for key in ("orders", "trips", "days", "period", "today", "history"):
            assert key in got, key


def test_portfolio_today_and_30d_match_taifex_trading_day_bounds(tmp_path, book_server):
    live, _ = _book(tmp_path, orders=_history_orders(), sessions=False)
    base = book_server(live)
    current = "2026-12-09"
    start_30d = _shift(current, -29)

    today = _get_json(base + "/api/portfolio?range=today")
    assert today["range"] == "today"
    assert today["period"]["trips"] > today["today"]["trips"]
    assert set(_days(today["trips"])) == {current}
    assert set(_days(today["days"])) == {current}
    assert set(_order_days(today["orders"])) == {current}

    month = _get_json(base + "/api/portfolio?range=30d")
    assert month["range"] == "30d"
    trip_days = _days(month["trips"])
    assert all(start_30d <= d <= current for d in trip_days)
    assert "2026-11-10" in trip_days
    assert "2026-11-09" not in trip_days
    assert "2026-10-01" not in trip_days
    assert month["period"] == today["period"]


def test_portfolio_range_all_pages_trips(tmp_path, book_server):
    live, _ = _book(tmp_path, orders=_history_orders(), sessions=False)
    base = book_server(live)
    first = _get_json(base + "/api/portfolio?range=all")
    assert first["range"] == "all"
    assert first["limit"] == 50
    assert first["offset"] == 0
    assert first["trips_total"] > 50
    assert len(first["trips"]) == 50
    assert first["has_more"] is True
    assert first["period"]["trips"] == first["trips_total"]
    assert "revision" in first or "mtime_ns" in first

    second = _get_json(base + "/api/portfolio?range=all&limit=50&offset=50")
    assert second["offset"] == 50
    assert second["limit"] == 50
    assert second["trips_total"] == first["trips_total"]
    assert len(second["trips"]) == first["trips_total"] - 50
    assert second["has_more"] is False
    first_keys = [(t["entry_time"], t["exit_time"], t["gross_pnl"]) for t in first["trips"]]
    second_keys = [(t["entry_time"], t["exit_time"], t["gross_pnl"]) for t in second["trips"]]
    assert not set(first_keys) & set(second_keys)

    clamped = _get_json(base + "/api/portfolio?range=all&limit=-3&offset=-9")
    assert clamped["offset"] == 0
    assert clamped["limit"] == 50
    assert len(clamped["trips"]) == 50


# ── 2. pre-cutover cache ────────────────────────────────────────────────

def _pre_cutover_book(tmp_path):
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
    path = _sleeve_session(live, "legacy_bot", [real_trade])
    return live, path / "session.json"


def test_pre_cutover_trips_cache_skips_unchanged_session_reads(tmp_path, monkeypatch):
    live, session_path = _pre_cutover_book(tmp_path)
    orders = real_book.group_orders(real_book.read_orders(
        str(tmp_path / "data" / "portfolio_state" / "net_orders.jsonl")))
    boundary = real_trips.coordinator_boundary(orders)
    reads = {"n": 0}
    real_read = snapshot.read_session

    def counted(bot_dir, *, fresh=False):
        reads["n"] += 1
        return real_read(bot_dir, fresh=fresh)

    monkeypatch.setattr(snapshot, "read_session", counted)
    first, meta = real_trips.pre_cutover_trips(
        str(live), orders, point_value=10, cost_rt=70.0, boundary=boundary)
    assert first and meta["pre_cutover_trips"] == 1
    after_first = reads["n"]
    assert after_first >= 1

    first[0]["gross_pnl"] = -999
    second, meta2 = real_trips.pre_cutover_trips(
        str(live), orders, point_value=10, cost_rt=70.0, boundary=boundary)
    assert reads["n"] == after_first
    assert meta2["pre_cutover_trips"] == 1
    assert second[0]["gross_pnl"] == 1000

    st = session_path.stat()
    os.utime(session_path, ns=(st.st_atime_ns, st.st_mtime_ns + 1_000_000))
    third, _ = real_trips.pre_cutover_trips(
        str(live), orders, point_value=10, cost_rt=70.0, boundary=boundary)
    assert reads["n"] > after_first
    assert third[0]["gross_pnl"] == 1000

    after_mtime = reads["n"]
    payload = json.loads(session_path.read_text(encoding="utf-8"))
    payload["broker"]["trades"].append(dict(
        payload["broker"]["trades"][0],
        entry_dt="2026-11-20 10:00", exit_dt="2026-11-20 11:00",
        entry_order_seq="OLD3", exit_order_seq="OLD4"))
    session_path.write_text(json.dumps(payload), encoding="utf-8")
    fourth, meta4 = real_trips.pre_cutover_trips(
        str(live), orders, point_value=10, cost_rt=70.0, boundary=boundary)
    assert reads["n"] > after_mtime
    assert meta4["pre_cutover_trips"] == 2
    assert len(fourth) == 2


# ── 3. gzip JSON ────────────────────────────────────────────────────────

def test_json_gzip_when_accepted_and_body_is_large(tmp_path, book_server):
    live, _ = _book(tmp_path, orders=_history_orders(), sessions=False)
    url = book_server(live) + "/api/portfolio?range=all&limit=50"
    status, headers, plain = _get(url)
    assert status == 200
    assert len(plain) >= 512
    assert not headers.get("Content-Encoding")

    status, headers, packed = _get(url, encoding="gzip, deflate")
    assert status == 200
    assert headers.get("Content-Encoding") == "gzip"
    assert "Accept-Encoding" in (headers.get("Vary") or "")
    assert int(headers.get("Content-Length")) == len(packed)
    assert gzip.decompress(packed) == plain
    assert len(packed) < len(plain)


def test_json_stays_plain_without_gzip_accept_or_below_512(tmp_path, book_server):
    live = tmp_path / "data" / "live"
    _sleeve_session(live, "alpha", [])
    url = book_server(live) + "/api/portfolio"
    status, headers, body = _get(url, encoding="gzip")
    assert status == 200
    assert len(body) < 512
    assert not headers.get("Content-Encoding")
    assert json.loads(body) == {"available": False, "status": "missing"}

    status, headers, body = _get(url, encoding="identity")
    assert status == 200
    assert not headers.get("Content-Encoding")
    json.loads(body)


# ── 4. frontend wiring ──────────────────────────────────────────────────

def test_page_portfolio_range_query_refetch_and_all_load_more():
    html = _html()
    refresh = html[html.index("async refreshFleet()"):html.index("renderHeader() {")]
    assert "this.refreshBook()" in refresh
    book = html[html.index("portfolioUrl(offset)"):html.index("async refreshFleet()")]
    assert "/api/portfolio?range=" in book
    assert "this.bookRange" in book
    assert "limit=50" in book

    render = html[html.index("  renderBook() {"):html.index("  tripRow(r) {")]
    assert 'id="rb-range"' in html
    assert "rangeSel.onchange" in render
    # Changing the range must fetch, not only re-filter the last payload.
    onchange = render[render.index("rangeSel.onchange"):]
    onchange = onchange[:onchange.index("};") + 2]
    assert "refresh" in onchange or "getJson" in onchange or "loadBook" in onchange

    assert "has_more" in html
    assert "revision" in html
    assert 'id="rb-trips-more"' in html
    from tests.test_dashboard_i18n import i18n_tables
    zh, en = i18n_tables(html)
    assert "rb.trips_more" in zh and "rb.trips_more" in en
    assert zh["rb.trips_more"] and en["rb.trips_more"]
    assert 'bookRange: "7d"' in html
    for value in ("today", "7d", "30d", "all"):
        assert f'value="{value}"' in html
    assert "_bookReqSeq" in html
    assert "next.range !== this.bookRange" in html or "next.range === this.bookRange" in html
    assert "seq !== this._bookReqSeq" in html
    assert "this.book = book" not in refresh
    load_more = html[html.index("async loadMoreBookTrips()"):html.index("async refreshFleet()")]
    assert "_loadingMoreBook" in load_more
    assert "next.offset === (this.book.trips || []).length" in load_more
    assert 'this.bookRange !== "all"' in load_more or 'this.bookRange === "all"' in load_more


# ── 5. review follow-ups ────────────────────────────────────────────────

def test_revision_ignores_heartbeat_stats_and_tracks_orders_log(tmp_path):
    live, state_dir = _book(tmp_path, orders=_history_orders(), sessions=False)
    session = _sleeve_session(live, "legacy_bot", [_trade(
        "LONG", "2026-12-09 10:00", 39000, 39000, "T1",
        "2026-12-09 11:00", 39010, 39010, "T2")])
    first = real_book.real_book(NOW, str(live), book_range="all")
    revision = first["revision"]
    mtime_ns = first["mtime_ns"]

    session_path = session / "session.json"
    st = session_path.stat()
    os.utime(session_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
    session_path.write_text(session_path.read_text(encoding="utf-8") + "\n", encoding="utf-8")

    state_path = state_dir / "portfolio_state.json"
    state = json.loads(state_path.read_text(encoding="utf-8"))
    state["updated_at"] = "2026-12-09T14:00:01+08:00"
    state_path.write_text(json.dumps(state), encoding="utf-8")

    second = real_book.real_book(NOW, str(live), book_range="all")
    assert second["revision"] == revision
    assert second["mtime_ns"] == mtime_ns

    orders_path = state_dir / "net_orders.jsonl"
    with open(orders_path, "a", encoding="utf-8") as fh:
        fh.write(json.dumps(_order("Z1", 0, 1, 39100, "2026-12-09 13:50:00")) + "\n")
        fh.write(json.dumps(_order("Z2", 1, 0, 39110, "2026-12-09 13:55:00")) + "\n")
    third = real_book.real_book(NOW, str(live), book_range="all")
    assert third["revision"] != revision
    assert third["mtime_ns"] != mtime_ns
    assert third["trips_total"] == first["trips_total"] + 1


def test_gzip_q0_stays_plain_and_uppercase_gzip_compresses(tmp_path, book_server):
    live, _ = _book(tmp_path, orders=_history_orders(), sessions=False)
    url = book_server(live) + "/api/portfolio?range=all&limit=50"
    status, headers, plain = _get(url)
    assert status == 200 and len(plain) >= 512

    status, headers, body = _get(url, encoding="gzip;q=0")
    assert status == 200
    assert not headers.get("Content-Encoding")
    assert body == plain

    status, headers, body = _get(url, encoding="gzip;q=0.0")
    assert status == 200
    assert not headers.get("Content-Encoding")
    assert body == plain

    status, headers, packed = _get(url, encoding="GZIP")
    assert status == 200
    assert headers.get("Content-Encoding") == "gzip"
    assert gzip.decompress(packed) == plain


def test_portfolio_yaml_stat_invalidates_full_book_cache(tmp_path, monkeypatch):
    monkeypatch.setattr("scripts.dashboard.real_pnl.FEE_PER_SIDE", {})   # the configured cost is the fallback
    live, _ = _book(tmp_path, orders=[
        _order("A1", 0, 1, 39010, "2026-12-09 10:00:00"),
        _order("A2", 1, 0, 39023, "2026-12-09 11:00:00"),
    ], sessions=False)
    yaml_path = tmp_path / "portfolio.yaml"
    yaml_path.write_text("risk:\n  cost_per_rt_twd: 70\n", encoding="utf-8")
    first = real_book.real_book(NOW, str(live))
    assert first["cost_per_rt_twd"] == 70
    assert first["trips"][0]["net_pnl"] == 60

    yaml_path.write_text("risk:\n  cost_per_rt_twd: 40\n", encoding="utf-8")
    st = yaml_path.stat()
    os.utime(yaml_path, ns=(st.st_atime_ns, st.st_mtime_ns + 2_000_000))
    second = real_book.real_book(NOW, str(live))
    assert second["cost_per_rt_twd"] == 40
    assert second["trips"][0]["net_pnl"] == 90


def test_mutating_cached_book_or_pre_cutover_rows_does_not_stick(tmp_path):
    live, session_path = _pre_cutover_book(tmp_path)
    orders = real_book.group_orders(real_book.read_orders(
        str(tmp_path / "data" / "portfolio_state" / "net_orders.jsonl")))
    boundary = real_trips.coordinator_boundary(orders)
    trips, meta = real_trips.pre_cutover_trips(
        str(live), orders, point_value=10, cost_rt=70.0, boundary=boundary)
    trips[0]["gross_pnl"] = -1
    trips.append({"gross_pnl": 0})
    meta["pre_cutover_trips"] = 0
    again, meta2 = real_trips.pre_cutover_trips(
        str(live), orders, point_value=10, cost_rt=70.0, boundary=boundary)
    assert again[0]["gross_pnl"] == 1000
    assert meta2["pre_cutover_trips"] == 1
    assert len(again) == 1

    got = real_book.real_book(NOW, str(live), book_range="7d")
    if got["orders"] and got["orders"][0].get("legs") is not None:
        got["orders"][0]["legs"].append({"mutated": True})
    notes = got["history"].setdefault("notes", [])
    notes.append("mutated")
    got["trips"].append({"mutated": True})
    fresh = real_book.real_book(NOW, str(live), book_range="7d")
    assert "mutated" not in (fresh["history"].get("notes") or [])
    assert all(not row.get("mutated") for row in fresh["trips"])
    if fresh["orders"]:
        assert all(not leg.get("mutated") for leg in fresh["orders"][0].get("legs") or [])
    assert session_path.is_file()


def test_cache_key_locks_stay_bounded_across_many_offsets():
    cache = server._Cache(60.0)
    for i in range(80):
        key = f"portfolio:all:{i}:50"
        assert cache.get(key, lambda i=i: str(i).encode()) == str(i).encode()
    assert len(cache._items) <= server.CACHE_MAX_KEYS
    assert len(cache._key_locks) <= server.CACHE_MAX_KEYS + 1
