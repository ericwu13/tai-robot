"""Issue #570: 實單帳本 shows each sleeve's own holding and the bridge gap.

Presentation only. ``trips``, ``today``, ``session``, ``days``, ``period``,
the bridge numbers and ``avg_entry`` stay master's values. The Dec 31
night sequence is driven through ``real_book`` / ``_build_full_book`` /
``leg_index``, not a hand-built payload.
"""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from scripts.dashboard import real_book, server, snapshot
from scripts.dashboard.snapshot import _position
from scripts.monitor.common import TZ_TPE
from src.scorecard import book as score_book
from src.scorecard.book import sleeve_holding
from src.utils import sleeve_book
from src.utils.sleeve_book import SleeveView
from tests.test_dashboard_real_book import (
    NOW as NOW_1209,
    ORDERS_1209,
    _book,
    _order,
    _sleeve_session,
)
from tests.test_issue_544_sleeve_ledger import (
    DAY_NOW,
    DEPV2,
    LONG_ONLY,
    _order as _order_544,
    _trade as _trade_544,
    _write_book,
)

TZ = timezone(timedelta(hours=8))
GOLDENS = Path(__file__).resolve().parent / "fixtures" / "issue_570_master_book_goldens.json"
BYTE_KEYS = ("trips", "today", "session", "days", "period", "bridge", "avg_entry")
WALL_CLOCKS = (
    datetime(2026, 12, 31, 14, 59, tzinfo=TZ),
    datetime(2026, 12, 31, 18, 30, tzinfo=TZ),
    datetime(2026, 12, 22, 14, 59, tzinfo=TZ),
)
V3 = "BbandSmaShortV3"
NIGHT_1830 = datetime(2026, 12, 31, 18, 30, tzinfo=TZ)
NIGHT_2130 = datetime(2026, 12, 31, 21, 30, tzinfo=TZ)


def _freeze_wall(monkeypatch, stamp: datetime) -> None:
    """Pin ``datetime.now`` the way the scorecard clock tests do."""
    real = datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return stamp.replace(tzinfo=None)
            if stamp.tzinfo is None:
                return stamp.replace(tzinfo=tz)
            return stamp.astimezone(tz)

    monkeypatch.setattr("src.scorecard.book.datetime", _Frozen)
    monkeypatch.setattr("scripts.dashboard.snapshot.datetime", _Frozen)
    monkeypatch.setattr("src.live.live_runner.datetime", _Frozen)


def _clear_caches() -> None:
    real_book._orders_cache.clear()
    real_book._full_book_cache.clear()
    snapshot._stat_cache.clear()
    sleeve_book._STAT_CACHE.clear()
    score_book._orders_cache.clear()
    score_book._full_book_cache.clear()
    score_book._stat_cache.clear()


def _keys(payload: dict) -> str:
    return json.dumps({k: payload.get(k) for k in BYTE_KEYS},
                      sort_keys=True, ensure_ascii=False)


def _master_position(broker, point_value, last_close, view=None):
    """Master's ``_position`` body, kept here so the return stays pinned."""
    def _to_int(value, default=0):
        try:
            return int(float(value))
        except (TypeError, ValueError, OverflowError):
            return default

    size = _to_int(broker.get("position_size"))
    side = str(broker.get("position_side") or "")
    sim = _to_int(broker.get("entry_price"))
    real = _to_int(broker.get("real_entry_price"))
    entry_dt = broker.get("_entry_dt") or ""
    source = "session"
    if view is not None and "position" in view.stale:
        size = abs(view.position)
        side = "LONG" if view.position > 0 else "SHORT"
        sim, real, entry_dt, source = 0, 0, "", "book"
    if size <= 0:
        return None
    if real <= 0 and view is not None and view.real_entry:
        real = view.real_entry
    entry = real or sim
    unrealized = None
    if last_close and entry:
        sign = 1 if side.upper() == "LONG" else -1
        unrealized = (last_close - entry) * sign * size * point_value
    return {"side": side, "size": size, "entry_price": sim,
            "real_entry_price": real, "entry_dt": entry_dt,
            "unrealized": unrealized, "source": source}


def _order_night(seq, cur, tgt, price, when):
    delta = tgt - cur
    return {"symbol": "TMF00", "current_net_qty": cur, "target_net_qty": tgt,
            "delta_qty": delta, "buy_sell": "BUY" if delta > 0 else "SELL",
            "qty": abs(delta), "is_risk_reducing": abs(tgt) < abs(cur),
            "price_hint": price, "reason": "bar_close: rebalance",
            "ts": when.replace(" ", "T")[:19] + "+08:00",
            "seq_no": seq, "execution_mode": "auto", "fill_price": price,
            "fill_qty": abs(delta), "fill_time": when, "price_source": "deal"}


def _trade_night(side, entry_dt, sim_in, real_in, seq_in, exit_dt, sim_out,
                 real_out, seq_out):
    return {"tag": side.title(), "side": side, "qty": 1,
            "entry_price": sim_in, "exit_price": sim_out,
            "entry_dt": entry_dt, "exit_dt": exit_dt, "pnl": 0,
            "real_entry_price": real_in, "real_exit_price": real_out,
            "real_entry_dt": entry_dt, "real_exit_dt": exit_dt,
            "real_exit_estimated": False, "source": "real",
            "entry_order_seq": seq_in, "exit_order_seq": seq_out,
            "real_lots": 1, "seq_tracked": True}


def _write_night(tmp_path, *, closed: bool):
    """Dec 31 night: DEPV2 long, V3 hedge, V3 stop, optional DEPV2 exit."""
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
    depv2 = live / "TMF00_depv2"
    v3 = live / "TMF00_v3"
    depv2.mkdir()
    v3.mkdir()
    v3_trade = _trade_night(
        "SHORT", "2026-12-31 17:01", 38752, 38752, "V1701",
        "2026-12-31 18:01", 38885, 38885, "V1801")
    if closed:
        depv2_broker = {
            "position_size": 0, "position_side": None, "point_value": 10,
            "trades": [_trade_night(
                "LONG", "2026-12-31 16:31", 38815, 38815, "D1631",
                "2026-12-31 21:01", 38738, 38738, "D2101")],
        }
        net, avg, updated = 0, 0.0, "2026-12-31T21:01:02+08:00"
        depv2_pos, v3_pos = 0, 0
        orders = [
            _order_night("D1631", 0, 1, 38815, "2026-12-31 16:31:02"),
            _order_night("V1701", 1, 0, 38752, "2026-12-31 17:01:02"),
            _order_night("V1801", 0, 1, 38885, "2026-12-31 18:01:02"),
            _order_night("D2101", 1, 0, 38738, "2026-12-31 21:01:02"),
        ]
    else:
        depv2_broker = {
            "position_size": 1, "position_side": "LONG", "point_value": 10,
            "entry_price": 38815, "real_entry_price": 38815,
            "_entry_dt": "2026-12-31 16:31", "entry_order_seq": "D1631",
            "trades": [],
        }
        net, avg, updated = 1, 38885.0, "2026-12-31T18:01:02+08:00"
        depv2_pos, v3_pos = 1, 0
        orders = [
            _order_night("D1631", 0, 1, 38815, "2026-12-31 16:31:02"),
            _order_night("V1701", 1, 0, 38752, "2026-12-31 17:01:02"),
            _order_night("V1801", 0, 1, 38885, "2026-12-31 18:01:02"),
        ]
    (depv2 / "session.json").write_text(json.dumps({
        "strategy": DEPV2, "symbol": "TMF00", "bot_name": "depv2",
        "point_value": 10, "target_interval": 60, "trading_mode": "auto",
        "saved_at": "2026-12-31T21:02:00" if closed else "2026-12-31T18:02:00",
        "broker": depv2_broker,
    }), encoding="utf-8")
    (v3 / "session.json").write_text(json.dumps({
        "strategy": V3, "symbol": "TMF00", "bot_name": "v3",
        "point_value": 10, "target_interval": 60, "trading_mode": "auto",
        "saved_at": "2026-12-31T21:02:00" if closed else "2026-12-31T18:02:00",
        "broker": {"position_size": 0, "position_side": None, "point_value": 10,
                   "trades": [v3_trade]},
    }), encoding="utf-8")
    state_dir = tmp_path / "data" / "portfolio_state"
    state_dir.mkdir(parents=True)
    (state_dir / "portfolio_state.json").write_text(json.dumps({
        "version": 1, "updated_at": updated, "symbol": "TMF00",
        "execution_mode": "auto", "current_real_net_qty": net,
        "target_net_qty": net, "guard_halted": False, "guard_paused": False,
        "guard_reason": "", "avg_real_entry_price": avg,
        "sleeves": [
            {"sleeve_id": "depv2", "strategy_name": DEPV2,
             "execution_mode": "real", "virtual_position": depv2_pos,
             "trades": 1 if closed else 0},
            {"sleeve_id": "v3", "strategy_name": V3,
             "execution_mode": "real", "virtual_position": v3_pos, "trades": 1},
        ],
        "stats": {}, "trading_guard": {"fill_pending": False},
    }), encoding="utf-8")
    (state_dir / "net_orders.jsonl").write_text(
        "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in orders),
        encoding="utf-8")
    _clear_caches()
    return live


def _existing_fixture_payloads(tmp_path):
    """Rebuild the fixtures whose master goldens this test pins."""
    rows = []

    p = tmp_path / "d1209"
    p.mkdir()
    live, _ = _book(p)
    rows.append(("1209", NOW_1209, live))

    rows.append(("1209_night", datetime(2026, 12, 9, 20, 0, tzinfo=TZ_TPE), live))

    p = tmp_path / "open"
    p.mkdir()
    orders = ORDERS_1209[:1] + [
        _order("", 0, 1, 38600, "2026-12-08 09:30:00", mode="paper", source="paper"),
        _order("S0950", -1, -2, 38500, "2026-12-09 09:50:00", source="estimate")]
    live, _ = _book(p, orders=orders, sessions=False,
                    state_extra={"current_real_net_qty": -2,
                                 "avg_real_entry_price": 38515.5})
    _sleeve_session(live, "short_only", [], {
        "position_size": 1, "position_side": "SHORT", "entry_price": 38495,
        "real_entry_price": 38500, "_entry_dt": "2026-12-09 09:49",
        "entry_order_seq": "S0950"})
    rows.append(("open", NOW_1209, live))

    p = tmp_path / "i1221"
    p.mkdir()
    live, _ = _book(p, orders=[
        _order("D1", 0, 1, 39010, "2026-12-18 17:17:00"),
        _order("D2", 1, 0, 39023, "2026-12-18 23:01:00"),
        _order("D3", 0, 1, 39079, "2026-12-18 23:16:00"),
        _order("D4", 1, 0, 39598, "2026-12-19 04:58:00"),
        _order("D5", 0, 1, 39273, "2026-12-21 09:01:00"),
        _order("D6", 1, 0, 39265, "2026-12-21 09:16:00"),
        _order("D7", 0, 1, 39474, "2026-12-21 09:46:00"),
        _order("D8", 1, 0, 39887, "2026-12-21 13:42:00"),
    ], sessions=False)
    rows.append(("1221", datetime(2026, 12, 21, 14, 0, tzinfo=TZ_TPE), live))

    p = tmp_path / "i544"
    p.mkdir()
    live = _write_book(p, orders=[
        _order_544("D2916", 0, 1, 38645, "2026-12-29 09:16:00"),
        _order_544("D2946", 1, 2, 38725, "2026-12-29 09:46:01"),
        _order_544("D1201", 2, 1, 38868, "2026-12-29 12:01:01"),
        _order_544("D1342", 1, 0, 39095, "2026-12-29 13:42:59",
                   reason="session_end: flatten"),
    ], sleeves=[
        ("depv2", DEPV2, [_trade_544(
            "LONG", "2026-12-29 09:16:00", 38645, 38645, "D2916",
            "2026-12-29 12:01:01", 38868, 38868, "D1201")]),
        ("long_only", LONG_ONLY, [_trade_544(
            "LONG", "2026-12-29 09:46:01", 38725, 38725, "D2946",
            "2026-12-29 13:42:59", 39095, 39095, "D1342")]),
    ])
    rows.append(("544", DAY_NOW, live))
    return rows


@pytest.mark.parametrize("wall", WALL_CLOCKS)
def test_existing_fixture_totals_are_byte_equal_to_master(tmp_path, monkeypatch, wall):
    _freeze_wall(monkeypatch, wall)
    goldens = json.loads(GOLDENS.read_text(encoding="utf-8"))
    for name, now, live in _existing_fixture_payloads(tmp_path):
        _clear_caches()
        got = real_book.real_book(now, str(live))
        assert _keys(got) == goldens[name], name
        status, path, state = real_book.find_state(str(live))
        assert state is not None, name
        orders_path = os.path.join(os.path.dirname(path), real_book.ORDERS_NAME)
        built = real_book._build_full_book(
            now, str(live), status, path, state, orders_path,
            score_book.trading_day_start(now),
            score_book.session_stat_signature(str(live)),
        )
        assert _keys(built) == goldens[name], name + " _build_full_book"


@pytest.mark.parametrize("wall", WALL_CLOCKS)
def test_position_return_matches_master_byte_for_byte(monkeypatch, wall):
    _freeze_wall(monkeypatch, wall)
    stale = SleeveView(mode="auto", position=-1, stale=("position",), real_entry=44000)
    fallback = SleeveView(mode="auto", position=-1, stale=(), real_entry=38530)
    cases = [
        ({"position_size": 0}, 10, 45000, None),
        ({"position_size": 1, "position_side": "LONG", "entry_price": 45000,
          "real_entry_price": 45010, "_entry_dt": "2026-12-31 16:31"}, 10, 45100, None),
        ({"position_size": 1, "position_side": "SHORT", "entry_price": 38535,
          "real_entry_price": 0, "_entry_dt": "2026-12-09 09:45"}, 10, 45000, fallback),
        ({"position_size": 1, "position_side": "SHORT", "entry_price": 38535,
          "real_entry_price": 38531, "_entry_dt": "2026-12-09 09:45"}, 10, 45000, fallback),
        ({"position_size": 0, "position_side": None, "entry_price": 1,
          "real_entry_price": 2, "_entry_dt": "old"}, 10, 45000, stale),
        ({"position_size": 2, "position_side": "long", "entry_price": "38815.0",
          "real_entry_price": None, "_entry_dt": ""}, 10, None, None),
    ]
    for broker, pv, last, view in cases:
        got = _position(broker, pv, last, view)
        want = _master_position(broker, pv, last, view)
        assert json.dumps(got, sort_keys=True) == json.dumps(want, sort_keys=True)
        held = sleeve_holding(broker, view)
        if want is None:
            assert held is None
        else:
            assert held["side"] == want["side"]
            assert held["size"] == want["size"]
            assert held["entry_price"] == want["entry_price"]
            assert held["real_entry_price"] == want["real_entry_price"]
            assert held["entry_dt"] == want["entry_dt"]
            assert held["source"] == want["source"]


@pytest.mark.parametrize("wall", WALL_CLOCKS)
def test_dec31_night_holdings_bridge_and_flat_close(tmp_path, monkeypatch, wall):
    _freeze_wall(monkeypatch, wall)
    live = _write_night(tmp_path / "open", closed=False)
    at_1830 = real_book.real_book(NIGHT_1830, str(live))
    held = at_1830["open_sleeves"]
    assert len(held) == 1
    row = held[0]
    assert row["strategy"] == DEPV2
    assert row["side"] == "LONG" and row["lots"] == 1
    assert row["entry_price"] == 38815
    assert row["entry_dt"] == "2026-12-31 16:31"
    assert row["stale"] is False
    assert at_1830["net_qty"] == 1 and at_1830["avg_entry"] == 38885
    assert at_1830["bridge"]["session"]["bridge_net"] == 700
    assert at_1830["bridge"]["session"]["account_net"] == -676
    assert at_1830["bridge"]["session"]["strategy_net"] == -1376
    v3 = [r for r in at_1830["sleeve_trips"] if r["strategy"] == V3]
    assert len(v3) == 1
    assert v3[0]["gross_pnl"] == -1330 and v3[0]["net_pnl"] == -1376

    live_closed = _write_night(tmp_path / "closed", closed=True)
    at_2130 = real_book.real_book(NIGHT_2130, str(live_closed))
    assert at_2130["open_sleeves"] == []
    assert at_2130["net_qty"] == 0
    assert at_2130["bridge"]["session"]["bridge_net"] == 0
    assert at_2130["session"]["net_pnl"] == -2192
    strategy_net = sum(r["net_pnl"] for r in at_2130["sleeve_trips"])
    assert strategy_net == -2192


@pytest.mark.parametrize("wall", WALL_CLOCKS)
def test_stale_sleeve_shows_book_lots_without_price_or_time(tmp_path, monkeypatch, wall):
    _freeze_wall(monkeypatch, wall)
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
    sleeve = live / "TMF00_late"
    sleeve.mkdir()
    (sleeve / "session.json").write_text(json.dumps({
        "strategy": "LateSleeve", "symbol": "TMF00", "bot_name": "late",
        "point_value": 10, "trading_mode": "auto",
        "saved_at": "2026-12-31T16:00:00",
        "broker": {"position_size": 0, "position_side": None, "trades": [],
                   "entry_price": 38815, "real_entry_price": 38815,
                   "_entry_dt": "2026-12-31 16:31", "point_value": 10},
    }), encoding="utf-8")
    state_dir = tmp_path / "data" / "portfolio_state"
    state_dir.mkdir(parents=True)
    (state_dir / "portfolio_state.json").write_text(json.dumps({
        "version": 1, "updated_at": "2026-12-31T18:01:02+08:00", "symbol": "TMF00",
        "execution_mode": "auto", "current_real_net_qty": 1, "target_net_qty": 1,
        "avg_real_entry_price": 38885, "guard_halted": False, "guard_paused": False,
        "sleeves": [{"sleeve_id": "late", "strategy_name": "LateSleeve",
                     "execution_mode": "real", "virtual_position": 1, "trades": 0}],
        "stats": {}, "trading_guard": {"fill_pending": False},
    }), encoding="utf-8")
    (state_dir / "net_orders.jsonl").write_text("", encoding="utf-8")
    _clear_caches()
    got = real_book.real_book(NIGHT_1830, str(live))
    assert len(got["open_sleeves"]) == 1
    row = got["open_sleeves"][0]
    assert row["side"] == "LONG" and row["lots"] == 1
    assert row["entry_price"] is None and row["entry_dt"] == ""
    assert row["stale"] is True


def _html():
    return open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()


def test_page_holdings_block_and_bridge_note_match_the_issue_render():
    html = _html()
    assert 'id="rb-hold"' in html
    box = html[html.index('id="rb-box"'):html.index('id="rb-trips"')]
    assert box.index('id="rb-hold"') < box.index('id="rb-range"')
    from tests.test_dashboard_i18n import i18n_tables
    zh, en = i18n_tables(html)
    assert zh["rb.hold_now"] == "目前持有 Holdings now"
    assert zh["rb.hold_none_flat"] == "無 none · 帳戶 Account: 空手 flat"
    assert zh["rb.side_long"] == "多 long" and zh["rb.side_short"] == "空 short"
    assert "rb.bridge_gap" in zh and "rb.bridge_gap" in en
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    helpers = html[html.index("const BOOK_RANGES"):html.index("const App = {")]
    from tests.test_dashboard_i18n import i18n_block
    i18n = i18n_block(html)
    prog = r"""
function fmtInt(v) { return Number(v).toLocaleString("zh-TW"); }
let LANG = "zh";
""" + i18n + r"""
function t(key, params) {
  const table = I18N[LANG] || I18N.zh;
  let s = table[key] || key;
  if (params) for (const k of Object.keys(params)) s = s.split("{" + k + "}").join(String(params[k]));
  return s;
}
""" + helpers + r"""
const open = {
  net_qty: 1, avg_entry: 38885,
  open_sleeves: [{sleeve: "depv2", strategy: "DynamicExitPullbackStrategyV2",
                  side: "LONG", lots: 1, entry_price: 38815,
                  entry_dt: "2026-12-31 16:31", stale: false}],
  bridge: { session: { bridge_net: 700, account_net: -676, strategy_net: -1376 } },
  orders: [{ time: "2026-12-31 18:01:02", price: 38885, net_from: 0, net_to: 1 }],
};
const flat = { net_qty: 0, avg_entry: null, open_sleeves: [],
               bridge: { session: { bridge_net: 0 } }, orders: [] };
const stale = { net_qty: 1, avg_entry: 38885,
  open_sleeves: [{sleeve: "late", strategy: "LateSleeve", side: "LONG", lots: 1,
                  entry_price: null, entry_dt: "", stale: true}],
  bridge: { session: { bridge_net: 0 } }, orders: [] };
LANG = "zh";
const zhOpen = bookHoldingsLines(open);
const zhNote = bookBridgeNote(open);
const zhFlat = bookHoldingsLines(flat);
const zhNoNote = bookBridgeNote(flat);
const zhStale = bookHoldingsLines(stale);
LANG = "en";
const enNote = bookBridgeNote(open);
console.log(JSON.stringify({ zhOpen, zhNote, zhFlat, zhNoNote, zhStale, enNote }));
"""
    # stdin, not -e: the page's text table is past Windows' command-line limit.
    run = subprocess.run([node, "-"], input=prog, capture_output=True, text=True,
                         encoding="utf-8", timeout=20)
    assert run.returncode == 0, run.stderr + run.stdout
    got = json.loads(run.stdout)
    assert got["zhOpen"][0] == "目前持有 Holdings now"
    assert got["zhOpen"][1] == (
        "DynamicExitPullbackStrategyV2  多 long 1  自己進場 own entry 16:31 @38,815")
    assert got["zhOpen"][2] == "帳戶 Account: 多 long 1 · 券商成本 broker cost @38,885"
    assert got["zhNote"] == (
        "時間差：帳戶在 18:01 以 38,885 重新開倉，"
        "DynamicExitPullbackStrategyV2 自己的進場是 38,815。"
        "DynamicExitPullbackStrategyV2 出場後歸零。")
    assert got["zhFlat"] == ["目前持有 Holdings now", "無 none · 帳戶 Account: 空手 flat"]
    assert got["zhNoNote"] == ""
    assert got["zhStale"][1] == "LateSleeve  多 long 1"
    assert "38,815" not in got["zhStale"][1]
    assert "Timing gap:" in got["enNote"]
    assert "38,885" in got["enNote"] and "38,815" in got["enNote"]


HOLD = "BollingerBreakoutATR_LongOnly"
OTHER = "BbandSmaShortV3"


def _write_reduce(tmp_path):
    """12/28: older short to -1, add to -2, cover back to -1 while one sleeve holds."""
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
    v3 = live / "TMF00_v3"
    hold = live / "TMF00_hold"
    v3.mkdir()
    hold.mkdir()
    (v3 / "session.json").write_text(json.dumps({
        "strategy": OTHER, "symbol": "TMF00", "bot_name": "v3",
        "point_value": 10, "target_interval": 60, "trading_mode": "auto",
        "saved_at": "2026-12-28T10:40:00",
        "broker": {"position_size": 0, "position_side": None, "point_value": 10,
                   "trades": [_trade_night(
                       "SHORT", "2026-12-22 11:46", 39383, 39383, "V1146",
                       "2026-12-28 10:39", 38249, 38249, "V1039")]},
    }), encoding="utf-8")
    (hold / "session.json").write_text(json.dumps({
        "strategy": HOLD, "symbol": "TMF00", "bot_name": "hold",
        "point_value": 10, "target_interval": 60, "trading_mode": "auto",
        "saved_at": "2026-12-28T10:40:00",
        "broker": {"position_size": 1, "position_side": "SHORT", "point_value": 10,
                   "entry_price": 38180, "real_entry_price": 38180,
                   "_entry_dt": "2026-12-28 09:20", "entry_order_seq": "H0920",
                   "trades": []},
    }), encoding="utf-8")
    state_dir = tmp_path / "data" / "portfolio_state"
    state_dir.mkdir(parents=True)
    (state_dir / "portfolio_state.json").write_text(json.dumps({
        "version": 1, "updated_at": "2026-12-28T10:39:02+08:00", "symbol": "TMF00",
        "execution_mode": "auto", "current_real_net_qty": -1, "target_net_qty": -1,
        "avg_real_entry_price": 38249, "guard_halted": False, "guard_paused": False,
        "guard_reason": "",
        "sleeves": [
            {"sleeve_id": "v3", "strategy_name": OTHER, "execution_mode": "real",
             "virtual_position": 0, "trades": 1},
            {"sleeve_id": "hold", "strategy_name": HOLD, "execution_mode": "real",
             "virtual_position": -1, "trades": 0},
        ],
        "stats": {}, "trading_guard": {"fill_pending": False},
    }), encoding="utf-8")
    orders = [
        _order_night("V1146", 0, -1, 39383, "2026-12-22 11:46:02"),
        _order_night("H0920", -1, -2, 38180, "2026-12-28 09:20:02"),
        _order_night("V1039", -2, -1, 38249, "2026-12-28 10:39:02"),
    ]
    (state_dir / "net_orders.jsonl").write_text(
        "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in orders),
        encoding="utf-8")
    _clear_caches()
    return live


def _note_under_node(payload):
    html = _html()
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    helpers = html[html.index("const BOOK_RANGES"):html.index("const App = {")]
    from tests.test_dashboard_i18n import i18n_block
    prog = r"""
function fmtInt(v) { return Number(v).toLocaleString("zh-TW"); }
let LANG = "zh";
""" + i18n_block(html) + r"""
function t(key, params) {
  const table = I18N[LANG] || I18N.zh;
  let s = table[key] || key;
  if (params) for (const k of Object.keys(params)) s = s.split("{" + k + "}").join(String(params[k]));
  return s;
}
""" + helpers + r"""
const book = JSON.parse(process.argv[2]);
console.log(JSON.stringify({ note: bookBridgeNote(book),
  newest: (book.orders || [])[0] || null, avg: book.avg_entry, net: book.net_qty }));
"""
    run = subprocess.run([node, "-", json.dumps(payload)], input=prog,
                         capture_output=True, text=True, encoding="utf-8", timeout=20)
    assert run.returncode == 0, run.stderr + run.stdout
    return json.loads(run.stdout)


def test_reduce_to_net_note_uses_the_newest_order_and_avg_entry(tmp_path):
    live = _write_reduce(tmp_path)
    now = datetime(2026, 12, 28, 10, 41, tzinfo=TZ)
    got = real_book.real_book(now, str(live), book_range="7d")
    assert got["net_qty"] == -1 and got["avg_entry"] == 38249
    assert got["bridge"]["session"]["bridge_net"]
    assert got["orders"][0]["time"].startswith("2026-12-28 10:39")
    assert got["orders"][0]["net_from"] == -2 and got["orders"][0]["net_to"] == -1
    assert any(o["time"].startswith("2026-12-22 11:46") for o in got["orders"])
    note = _note_under_node(got)["note"]
    assert "10:39" in note and "38,249" in note
    assert "11:46" not in note and "39,383" not in note
    assert "減倉至目前部位" in note
    assert HOLD in note


def test_range_filter_hides_the_note_instead_of_an_older_order(tmp_path):
    live = _write_reduce(tmp_path)
    now = datetime(2026, 12, 28, 10, 41, tzinfo=TZ)
    week = real_book.real_book(now, str(live), book_range="7d")
    assert "10:39" in _note_under_node(week)["note"]
    later = datetime(2026, 12, 29, 10, 0, tzinfo=TZ)
    today = real_book.real_book(later, str(live), book_range="today")
    assert all(not str(o.get("time") or "").startswith("2026-12-28 10:39")
               for o in today["orders"])
    assert _note_under_node(today)["note"] == ""
    # The order that set the current net is gone; 12/22 must not come back.
    stripped = dict(week, orders=[o for o in week["orders"]
                                  if not str(o.get("time") or "").startswith("2026-12-28 10:39")])
    assert stripped["orders"] and stripped["orders"][0]["net_to"] != stripped["net_qty"]
    assert any(str(o.get("time") or "").startswith("2026-12-22 11:46")
               for o in stripped["orders"])
    assert _note_under_node(stripped)["note"] == ""


def test_dec31_note_still_matches_the_issue_render(tmp_path):
    live = _write_night(tmp_path, closed=False)
    got = real_book.real_book(NIGHT_1830, str(live), book_range="7d")
    note = _note_under_node(got)["note"]
    assert note == (
        "時間差：帳戶在 18:01 以 38,885 重新開倉，"
        "DynamicExitPullbackStrategyV2 自己的進場是 38,815。"
        "DynamicExitPullbackStrategyV2 出場後歸零。")
