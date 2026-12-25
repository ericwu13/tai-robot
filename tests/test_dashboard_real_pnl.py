"""Real-order P&L on the dashboard (scripts/dashboard/real_pnl.py).

The cases come from the live bots' own trade history (2026-10-28):
pre-#92 exits recorded as day-average prices (off by 500-800 points but
plausible-looking), early rows holding a parsed field instead of a price
(exit "200" on a 45,000 market), clean post-#92 fills within tens of
points, trades with only one fill recorded, and paper trades that still
carry a late real price.
"""

from __future__ import annotations

import json
from datetime import datetime

import pytest

from scripts.dashboard import real_pnl, snapshot
from scripts.monitor.common import TZ_TPE
from tests.test_dashboard import NOW, _alive, make_bot

PV = 10                                   # TMF point value
DAY_START = datetime(2026, 10, 23, 15, 0, tzinfo=TZ_TPE)


def trade(side="SHORT", entry=45000, exit_=44900, real_entry=0, real_exit=0,
          entry_dt="2026-10-20 09:00:00", exit_dt="2026-10-20 13:43:00",
          real_entry_dt="", real_exit_dt="", source="real", qty=1):
    sign = 1 if side == "LONG" else -1
    return {"side": side, "qty": qty, "entry_price": entry, "exit_price": exit_,
            "pnl": (exit_ - entry) * sign * qty * PV, "entry_dt": entry_dt,
            "exit_dt": exit_dt, "real_entry_price": real_entry,
            "real_exit_price": real_exit, "real_entry_dt": real_entry_dt,
            "real_exit_dt": real_exit_dt, "source": source}


def test_clean_post_92_fills_give_real_pnl_and_slippage():
    t = trade(side="SHORT", entry=45000, exit_=44900, real_entry=44980, real_exit=44921,
              real_entry_dt="2026-10-20 09:00:02", real_exit_dt="2026-10-20 13:43:03")
    c = real_pnl.classify(t, PV)
    assert c["status"] == "real"
    assert c["real_pnl"] == (44980 - 44921) * PV          # short: entry - exit
    assert c["slippage"] == c["real_pnl"] - t["pnl"]       # 590 - 1000 = -410


def test_long_side_sign():
    t = trade(side="LONG", entry=45000, exit_=45100, real_entry=45010, real_exit=45090)
    assert real_pnl.classify(t, PV)["real_pnl"] == 80 * PV


def test_pre_92_day_average_exit_is_unreliable_even_when_plausible():
    """An unaudited legacy row (no ``source``) with a pre-#92 price may be a
    paper trade carrying a planted day average: keep it out of totals."""
    t = trade(exit_dt="2026-06-27 04:58:00", real_exit_dt="2026-06-27 04:58:38",
              entry_dt="2026-06-26 15:01:00", real_entry_dt="2026-06-26 15:01:02",
              entry=45100, exit_=45012, real_entry=45104, real_exit=45811, source="")
    c = real_pnl.classify(t, PV)
    assert c["status"] == "unreliable" and "#92" in c["reason"]
    assert c["real_pnl"] is None


def test_confirmed_pre_92_real_order_counts_at_the_sim_prices():
    """A confirmed real order before #92 is real money: its day-average
    prices (45811 here, 799 points off) are replaced by the simulated ones,
    which track the account balance, instead of dropping the trade."""
    t = trade(exit_dt="2026-06-27 04:58:00", real_exit_dt="2026-06-27 04:58:38",
              entry_dt="2026-06-26 15:01:00", real_entry_dt="2026-06-26 15:01:02",
              entry=45100, exit_=45012, real_entry=45104, real_exit=45811, source="real")
    c = real_pnl.classify(t, PV)
    assert c["status"] == "estimated" and "#92" in c["reason"]
    assert c["real_pnl"] == (45100 - 45012) * PV == t["pnl"]
    assert c["slippage"] == 0


def test_pre_92_entry_with_a_post_92_exit_keeps_the_trusted_exit():
    t = trade(entry_dt="2026-07-25 21:00:00", real_entry_dt="2026-07-25 21:00:02",
              exit_dt="2026-07-27 09:00:00", real_exit_dt="2026-07-27 09:00:03",
              entry=45000, exit_=44900, real_entry=45300, real_exit=44910)
    c = real_pnl.classify(t, PV)
    assert c["status"] == "estimated" and "entry price recorded before #92" in c["reason"]
    assert c["real_pnl"] == (45000 - 44910) * PV


def test_post_92_implausible_price_is_still_unreliable_on_a_confirmed_order():
    t = trade(side="LONG", entry=46572, exit_=46600, real_entry=46570, real_exit=200,
              source="real")
    assert real_pnl.classify(t, PV)["status"] == "unreliable"


def test_absurd_price_after_92_is_a_data_error_not_slippage():
    t = trade(side="LONG", entry=46572, exit_=46600, real_entry=46570, real_exit=200)
    c = real_pnl.classify(t, PV)
    assert c["status"] == "unreliable" and "implausible" in c["reason"]


def test_genuine_large_slippage_is_kept():
    """A 300-point gap fill is real money lost, not a data error."""
    t = trade(side="SHORT", entry=45000, exit_=44900, real_entry=45000, real_exit=45200)
    c = real_pnl.classify(t, PV)
    assert c["status"] == "real" and c["real_pnl"] == -200 * PV


def test_one_recorded_fill_is_an_estimate_with_the_sim_price():
    t = trade(side="SHORT", entry=45000, exit_=44900, real_entry=44990, real_exit=0)
    c = real_pnl.classify(t, PV)
    assert c["status"] == "estimated" and c["real_pnl"] == (44990 - 44900) * PV
    assert "exit" in c["reason"]


def test_paper_labelled_trade_with_a_real_fill_is_still_a_real_order():
    """The broker relabels a trade "paper" when its ENTRY confirmation was
    lost, even though the order reached the account. A recorded real exit
    proves it went out, so it must not vanish from the real figures."""
    t = trade(source="paper", side="SHORT", entry=45000, exit_=44900, real_exit=44950)
    c = real_pnl.classify(t, PV)
    assert c["status"] == "estimated" and c["real_pnl"] == (45000 - 44950) * PV
    assert real_pnl.classify(trade(source="paper"), PV)["status"] == ""
    s = real_pnl.summarize([t], PV, DAY_START)
    assert s is not None and s["trades"] == 1


def test_unknown_side_is_unreliable_not_short():
    t = trade(side="", real_entry=45000, real_exit=44950)
    c = real_pnl.classify(t, PV)
    assert c["status"] == "unreliable" and "side" in c["reason"]


def test_missing_exit_fill_says_the_position_may_be_open():
    c = real_pnl.classify(trade(real_entry=45000), PV)
    assert c["status"] == "estimated" and "may still be open" in c["reason"]


def test_pre_source_field_trades_count_by_their_prices():
    t = trade(source="", real_entry=45001, real_exit=44899)
    assert real_pnl.classify(t, PV)["status"] == "real"
    assert real_pnl.classify(trade(source=""), PV)["status"] == ""


def test_real_order_without_any_recorded_fill_is_missing():
    assert real_pnl.classify(trade(source="real"), PV)["status"] == "missing"


def test_fill_time_falls_back_to_the_trade_time():
    t = trade(real_entry=45001, real_exit=44899, real_entry_dt="", real_exit_dt="",
              exit_dt="2026-07-10 04:58:00", entry_dt="2026-07-09 15:00:00", source="")
    assert real_pnl.classify(t, PV)["status"] == "unreliable"
    t["source"] = "real"
    assert "before #92" in real_pnl.classify(t, PV)["reason"]


COST = 48      # one TMF round trip near 45,000: 2 × (15 fee + 9 tax)


def test_trade_cost_matches_what_the_broker_charged():
    # 2026-12-25: 4,460 gross over these five trips, 4,230 on the account.
    trips = [(37740, 37636), (37770, 38187), (37936, 38256), (38475, 38542), (38396, 38142)]
    assert sum(real_pnl.trade_cost(10, a, b, 1) for a, b in trips) == 230
    assert real_pnl.trade_cost(10, 45000, 44900, 2) == 2 * COST
    assert real_pnl.trade_cost(50, 45000, 44900, 1) == 175            # no observed fee: configured
    assert real_pnl.trade_cost(50, 45000, 44900, 1, default=70) == 70
    assert real_pnl.trade_cost(1, 45000, 44900, 1) == 0


def test_summary_totals_today_and_exclusions():
    trades = [
        trade(real_entry=45000, real_exit=44950, exit_dt="2026-10-20 13:43:00"),   # +500
        trade(real_entry=45000, real_exit=44900, exit_dt="2026-10-26 09:30:00",    # +1000, today
              entry_dt="2026-10-26 09:00:00"),
        trade(real_entry=45000, real_exit=0, exit_dt="2026-10-26 10:00:00",        # est +1000, today
              entry_dt="2026-10-26 09:40:00"),
        trade(real_entry=45000, real_exit=45811, exit_dt="2026-06-27 04:58:00",    # unreliable
              entry_dt="2026-06-26 15:00:00", source=""),
        trade(source="real"),                                                      # missing
        trade(source="paper", real_exit=44000),                                    # real order, absurd exit
        trade(source="paper"),                                                     # not real
    ]
    s = real_pnl.summarize(trades, PV, DAY_START)
    assert s["pnl_total"] == 500 + 1000 + 1000 - 3 * COST
    assert (s["pnl_today"], s["trades_today"]) == (2000 - 2 * COST, 2)
    assert (s["trades"], s["estimated"], s["unreliable"], s["missing"]) == (3, 1, 2, 1)
    assert s["sim_pnl_same_trades"] == 3 * 1000
    assert s["slippage_total"] == s["pnl_total"] + 3 * COST - s["sim_pnl_same_trades"]     # prices only


def test_today_real_excludes_the_estimated_trade_that_pnl_today_counts():
    """今日實單 is real-ONLY, so it must differ from ``pnl_today`` here.

    Same fixture as the totals test: today holds one clean real trade
    (+1000) and one estimate (+1000, exit price never recorded). The
    running 實單累計 counts both by design; a two-trade day would be half
    invented if the day column did the same.
    """
    trades = [
        trade(real_entry=45000, real_exit=44900, exit_dt="2026-10-26 09:30:00",
              entry_dt="2026-10-26 09:00:00"),                        # real, today
        trade(real_entry=45000, real_exit=0, exit_dt="2026-10-26 10:00:00",
              entry_dt="2026-10-26 09:40:00"),                        # estimated, today
    ]
    s = real_pnl.summarize(trades, PV, DAY_START)
    assert (s["pnl_today"], s["trades_today"]) == (2000 - 2 * COST, 2)
    assert (s["pnl_today_real"], s["trades_today_real"]) == (1000 - COST, 1)


@pytest.mark.parametrize("exit_dt, counted", [
    ("2026-10-23 15:00:00", True),    # exactly the night open — the day starts here
    ("2026-10-23 14:59:00", False),   # one minute before it
    ("2026-10-24 04:58:00", True),    # after midnight, still the same trading day
])
def test_today_window_starts_at_the_night_open(exit_dt, counted):
    s = real_pnl.summarize(
        [trade(real_entry=45000, real_exit=44900, exit_dt=exit_dt,
               entry_dt="2026-10-23 09:00:00")], PV, DAY_START)
    assert s["trades_today_real"] == (1 if counted else 0)
    assert s["pnl_today_real"] == (1000 - COST if counted else 0)


def test_today_real_is_zero_when_only_untrusted_trades_closed_today():
    """The page renders 「—」 off ``trades_today_real``, not off the sum."""
    trades = [
        trade(real_entry=45000, real_exit=200, exit_dt="2026-10-26 09:30:00",
              entry_dt="2026-10-26 09:00:00"),                        # unreliable
        trade(source="real", exit_dt="2026-10-26 10:00:00",
              entry_dt="2026-10-26 09:40:00"),                        # missing
    ]
    s = real_pnl.summarize(trades, PV, DAY_START)
    assert (s["pnl_today_real"], s["trades_today_real"]) == (0, 0)


def test_fleet_row_carries_the_today_real_fields(tmp_path):
    d = make_bot(tmp_path, trades=[
        trade(real_entry=45000, real_exit=44900, exit_dt="2026-10-26 09:30:00",
              entry_dt="2026-10-26 09:00:00")])
    s = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
    assert s["real"]["trades_today_real"] == 1
    json.dumps(s["real"])                                     # serialisable for the page


def test_real_session_leaves_out_the_night_before():
    trades = [trade(real_entry=45000, real_exit=44900, exit_dt="2026-10-23 16:30:00", entry_dt="2026-10-23 15:30:00"),
              trade(real_entry=45000, real_exit=44950, exit_dt="2026-10-26 09:30:00", entry_dt="2026-10-26 09:00:00")]
    s = real_pnl.summarize(trades, PV, DAY_START, real_pnl._parse("2026-10-26 08:45:00"))
    assert (s["pnl_today_real"], s["trades_today_real"]) == (1500 - 2 * COST, 2)
    assert (s["pnl_session_real"], s["trades_session_real"]) == (500 - COST, 1)


def test_bot_that_never_placed_a_real_order_has_no_real_block():
    assert real_pnl.summarize([trade(source="paper")], PV, DAY_START) is None


def test_fleet_and_detail_carry_real_pnl(tmp_path):
    trades = [trade(real_entry=45000, real_exit=44950, exit_dt="2026-10-20 13:43:00"),
              trade(real_entry=45000, real_exit=200, exit_dt="2026-10-20 13:43:00")]
    d = make_bot(tmp_path, trades=trades)
    s = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
    assert s["real"]["pnl_total"] == 500 - COST and s["real"]["unreliable"] == 1
    rows = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["trades"]
    assert sorted(r["real_status"] for r in rows) == ["real", "unreliable"]
    json.dumps(rows)                                          # serialisable for the page


def test_paper_only_bot_shows_no_real_column_value(tmp_path):
    d = make_bot(tmp_path, trades=[trade(source="paper")])
    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)["real"] is None


def _index_html() -> str:
    import os

    from scripts.dashboard import server
    return open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()


def test_today_real_column_is_wired_into_the_fleet_row():
    html = _index_html()
    # 今日 is banned as a label: the window is one session, named by its open
    # date (test_figures_are_named_by_session_never_by_a_day_to_come).
    assert "今日" not in html
    from tests.test_dashboard_i18n import i18n_tables
    zh, _en = i18n_tables(html)
    assert zh["col.day_real"] == "{p0} 實單"
    assert 'id="th-session"' in html and '$("th-session").textContent = label' in html
    # Real money while the page shows real money, simulated on 模擬.
    assert 'td(shownSession(this.fleet), real ? realDayCell(r) : money(b.pnl_session), "num")' in html
    assert 'const real = maybeReal(b.trading_mode) && this.leadBook() === "real";' in html
    assert "pnl_session_real" in html and "trades_session_real" in html


def test_empty_fleet_colspan_matches_the_header_count():
    """Adding a column without bumping the colspan leaves a short empty row."""
    import re

    html = _index_html()
    start = html.index('<table id="fleet">')
    thead = html[start:html.index("</thead>", start)]
    columns = len(re.findall(r"<th[\s>]", thead))      # not <thead>
    assert columns == 6, thead
    span = re.search(r'colspan: "(\d+)", class: "empty" \}, t\("fleet.empty"\)', html)
    assert span and int(span.group(1)) == columns, (span and span.group(1), columns)
    from tests.test_dashboard_i18n import i18n_tables
    assert i18n_tables(html)[0]["fleet.empty"] == "目前沒有機器人"


def test_trade_list_groups_today_separately():
    html = _index_html()
    assert "tradeRows(d)" in html, "detail trade table no longer uses the grouper"
    from tests.test_dashboard_i18n import i18n_tables
    zh, _en = i18n_tables(html)
    assert 'head(t("trades.today_n"' in html and 'head(t("trades.older"))' in html
    assert zh["trades.today_n"].startswith("{p0}（") and zh["trades.older"] == "先前"
    assert "tr.grp td" in html, "group header has no style"


def _group_trades_under_node(day_start, exit_dts):
    """Run the page's own day-partition over ``exit_dts``.

    ``bot_detail`` only reverses the stored list, so the grouper must not
    assume the history is sorted by close time. Counting matches and then
    slicing by that count put a 3-day-old trade in the first group while the
    header count still read correctly — caught on the rendered page, so
    the partition is pinned here.
    """
    import re
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page grouper")
    html = _index_html()
    body = html[html.index("  tradeRows(d) {"):]
    body = body[:body.index("\n  },")]
    pick = re.search(r"(const inDay = [\s\S]*?const older = [^;]+;)", body)
    assert pick, body[:400]
    prog = (f"const dayStart = {json.dumps(day_start)};\n"
            f"const trades = JSON.parse(process.argv[1]);\n"
            f"{pick.group(1)}\n"
            "console.log(JSON.stringify({today: today.map(t => t.exit_dt),"
            " older: older.map(t => t.exit_dt)}));\n")
    run = subprocess.run([node, "-e", prog,
                          json.dumps([{"exit_dt": d} for d in exit_dts])],
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_day_grouping_survives_an_unsorted_history():
    out = _group_trades_under_node("2026-11-02 15:00", [
        "2026-10-30 15:00",    # older, but FIRST in the list
        "2026-11-02 18:00",    # today
        "2026-11-02 17:00",    # today
    ])
    assert out["today"] == ["2026-11-02 18:00", "2026-11-02 17:00"]
    assert out["older"] == ["2026-10-30 15:00"]


def test_day_grouping_boundary_is_the_night_open():
    out = _group_trades_under_node("2026-11-02 15:00", [
        "2026-11-02 15:00",    # exactly the open — counts
        "2026-11-02 14:59",    # one minute before — does not
        "2026-11-03 04:58",    # after midnight, same trading day
    ])
    assert out["today"] == ["2026-11-02 15:00", "2026-11-03 04:58"]
    assert out["older"] == ["2026-11-02 14:59"]


def test_one_bot_leads_with_the_money_it_makes_now():
    """Real first for a bot on real orders, simulated first on paper; the other
    record stays below, and fills left out of the total are always named."""
    from tests.test_dashboard_fleet_pnl_range import _fns, _node
    prog = (
        _fns("isRealMode", "maybeReal", "pnlTiles") +
        "const text = (k) => (k == null ? '' : typeof k === 'object' ? k.text : String(k));\n"
        "const el = (tag, props, ...kids) => ({ text: kids.map(text).join('') });\n"
        "const t = (k, p) => k + (p ? '(' + Object.values(p).join(',') + ')' : ''), fmtInt = String;\n"
        "const money = (v) => ({ text: String(v) });\n"
        "const tile = (k, v, sub) => [k, text(v), [].concat(sub || []).map(text).join('')];\n"
        "console.log(JSON.stringify(JSON.parse(process.argv[process.argv.length - 1]).map((b) => pnlTiles(b, 'S'))));\n")
    real = {"trades": 3, "trades_session": 1, "pnl_session": -7, "pnl_total": 90, "estimated": 0, "unreliable": 0,
            "missing": 0, "slippage_total": -5, "sim_pnl_same_trades": 95, "trusted_from": "2026-07-26"}
    bot = {"pnl_session": 11, "pnl_total": 220, "trading_mode": "auto", "real": real}
    on, paper, was, bad = _node(prog, [bot, dict(bot, trading_mode="paper", real=None), dict(bot, trading_mode="paper"),
                                       dict(bot, real=dict(real, trades=0, unreliable=2))])
    assert on[0] == ["col.day_real(S)", "-7", "pnl.sim11"] and on[1] == ["tile.real_pnl", "90", "pnl.sim220"]
    assert on[2][:2] == ["tile.slip", "-5"]
    assert paper == [["S", "11", ""], ["tile.sim_pnl", "220", ""]]
    assert was[1] == ["tile.sim_pnl", "220", "pnl.real90"]
    assert bad[0][1] == "—" and bad[1][1] == "real.no_trusted" and "real.bad_price(2" in bad[1][2] and len(bad) == 2
