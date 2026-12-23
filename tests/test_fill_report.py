"""Tests for OnNewData per-order fill tracking (issue #92).

The known-bad behavior these tests are designed against: real exit prices
used to come from GetFulfillReport(4), which merges fills by commodity into
a day-cumulative average — the second exit of the day was recorded at the
average of ALL the day's sells (44,794) instead of its own fill (45,081 /
44,622). The tracker must return each order's OWN deal price, matched by
seq no, and ignore fills from other bots on the same account.
"""

import pytest

from src.backtest.broker import OrderSide, SimulatedBroker, Trade
from src.live.discord_notify import DiscordNotifier
from src.live.fill_report import (
    RealFillTracker, parse_new_data,
)


def make_row(seq="2315604562747", typ="D", err="N", product="TM0000",
             book="j0224", price="45081.000000", qty="1",
             date="20260723", time="04:16:01"):
    """Build a minimal OnNewData bstrData string (26 comma fields).

    For type-N (order accepted), seq is at field[0] — matches real COM
    behaviour.  For type-D (deal/fill), COM sends empty field[0] with
    seq at field[47] (SeqNo); use ``make_deal_row`` for that case.
    """
    f = [""] * 26
    f[0] = seq
    f[1] = "TF"
    f[2] = typ
    f[3] = err
    f[8] = product
    f[10] = book
    f[11] = price
    f[20] = qty
    f[23] = date
    f[24] = time
    return ",".join(f)


def make_deal_row(seq="2315605184242", price="43632.000000", qty="1",
                  product="TM2608", book="u2967",
                  date="20260727", time="10:46:00"):
    """Build a realistic type-D OnNewData row — empty field[0], seq at [47].

    This matches the actual COM API behaviour observed in production:
    type-N rows carry seq at field[0], type-D rows carry it at field[47]
    (SeqNo), the last of 48 fields on Capital API 2.13.57.
    """
    f = [""] * 48
    f[1] = "TF"
    f[2] = "D"
    f[3] = "N"
    f[8] = product
    f[10] = book
    f[11] = price
    f[20] = qty
    f[23] = date
    f[24] = time
    f[47] = seq
    return ",".join(f)


# ── parse_new_data ──

def test_parse_deal_row():
    row = parse_new_data(make_row())
    assert row is not None
    assert row.seq_no == "2315604562747"
    assert row.row_type == "D"
    assert row.product == "TM0000"
    assert row.price == 45081.0
    assert row.qty == 1
    assert row.is_fill


def test_parse_deal_row_empty_field0_seq_at_end():
    """Type-D rows from COM have empty field[0] and seq at field[47] (SeqNo)."""
    row = parse_new_data(make_deal_row())
    assert row is not None
    assert row.seq_no == "2315605184242"
    assert row.row_type == "D"
    assert row.price == 43632.0
    assert row.qty == 1
    assert row.is_fill


def test_tracker_matches_deal_row_with_empty_field0():
    """End-to-end: type-N registers seq at field[0], type-D arrives with
    empty field[0] and seq at field[47] — tracker must still match."""
    t = RealFillTracker()
    t.register_order("2315605184242", "exit", bar_index=500, sim_price=43670)
    n_row = make_row(seq="2315605184242", typ="N", price="0.0000")
    assert t.on_new_data(n_row) is None  # type-N is not a fill
    d_row = make_deal_row(seq="2315605184242", price="43632.000000")
    fill = t.on_new_data(d_row)
    assert fill is not None
    assert fill.price == 43632
    assert fill.action_type == "exit"
    assert fill.sim_price == 43670


def test_parse_order_accepted_row_is_not_fill():
    row = parse_new_data(make_row(typ="N"))
    assert row is not None
    assert not row.is_fill


def test_parse_error_row_is_not_fill():
    row = parse_new_data(make_row(err="Y"))
    assert row is not None
    assert not row.is_fill


def test_parse_bad_price_is_not_fill():
    row = parse_new_data(make_row(price="garbage"))
    assert row is not None
    assert row.price == 0.0
    assert not row.is_fill


def test_parse_rejects_short_and_empty_input():
    assert parse_new_data("a,b,c") is None
    assert parse_new_data("") is None
    assert parse_new_data(None) is None
    assert parse_new_data(("tuple",)) is None


# ── RealFillTracker ──

def test_tracked_exit_fill_returns_own_price():
    t = RealFillTracker()
    t.register_order("2315604562747", "exit", bar_index=19024, sim_price=45062)
    fill = t.on_new_data(make_row(price="45081.000000"))
    assert fill is not None
    assert fill.action_type == "exit"
    assert fill.price == 45081       # actual deal price, NOT the sim 45062
    assert fill.bar_index == 19024
    assert fill.sim_price == 45062


def test_second_exit_of_day_gets_own_price_not_day_average():
    # The exact issue #92 scenario: two exits in one day. GetFulfillReport(4)
    # would report both at the merged average (44,794); the tracker must not.
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=100, sim_price=44500)
    t.register_order("222", "exit", bar_index=200, sim_price=45062)
    f1 = t.on_new_data(make_row(seq="111", price="44506.000000"))
    f2 = t.on_new_data(make_row(seq="222", price="45081.000000"))
    assert f1.price == 44506
    assert f2.price == 45081


def test_foreign_seq_is_ignored():
    # Another bot (or a manual order) on the same account fills — no match.
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=100, sim_price=44500)
    assert t.on_new_data(make_row(seq="999", price="44506.000000")) is None


def test_non_deal_rows_are_ignored_then_deal_matches():
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=100, sim_price=44500)
    assert t.on_new_data(make_row(seq="111", typ="N")) is None
    fill = t.on_new_data(make_row(seq="111", typ="D"))
    assert fill is not None and fill.price == 45081


def test_duplicate_deal_row_returns_none():
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=100, sim_price=44500)
    assert t.on_new_data(make_row(seq="111")) is not None
    assert t.on_new_data(make_row(seq="111")) is None


def test_entry_order_tracked_with_entry_action():
    t = RealFillTracker()
    t.register_order("333", "entry", bar_index=50, sim_price=44535)
    fill = t.on_new_data(make_row(seq="333", price="44536.000000"))
    assert fill.action_type == "entry"
    assert fill.price == 44536


def test_fill_for_lookup_and_reset():
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=100, sim_price=44500)
    assert t.fill_for("111") is None
    t.on_new_data(make_row(seq="111"))
    assert t.fill_for("111").price == 45081
    t.reset()
    assert t.fill_for("111") is None


def _deal(seq, deal_no, qty="1", msg_no="2120000209785", time="16:46:00",
          price="41720.000000"):
    """A production-shaped D row: [30] message no, [38] deal no."""
    f = make_deal_row(seq=seq, price=price, qty=qty, time=time).split(",")
    f[30] = msg_no
    f[38] = deal_no
    return ",".join(f)


def test_one_lot_order_books_once_and_a_login_replay_is_ignored():
    # Production 2026-12-04: the replay after a login has a new [30] and
    # the same [38].
    t = RealFillTracker()
    t.register_order("2315626931462", "exit", bar_index=1, sim_price=41700)
    first = t.on_new_data(_deal("2315626931462", "0000001133"))
    assert first is not None and first.qty == 1
    replay = _deal("2315626931462", "0000001133", msg_no="2120000011718")
    assert t.on_new_data(replay) is None
    assert t.on_new_data(_deal("2315626931462", "0000009999")) is None


def test_multi_lot_deal_rows_add_up_to_the_registered_qty():
    t = RealFillTracker()
    t.register_order("777", "entry", bar_index=1, sim_price=41700, qty=3)
    a = t.on_new_data(_deal("777", "0000000001", qty="1"))
    b = t.on_new_data(_deal("777", "0000000002", qty="2", price="41721.000000"))
    assert (a.qty, a.price) == (1, 41720)
    assert (b.qty, b.price) == (2, 41721)
    assert t.on_new_data(_deal("777", "0000000003", qty="1")) is None
    assert t.fill_for("777").price == 41721


def test_replay_of_a_partial_deal_is_not_the_second_lot():
    t = RealFillTracker()
    t.register_order("777", "entry", bar_index=1, sim_price=41700, qty=2)
    assert t.on_new_data(_deal("777", "0000000001")).qty == 1
    assert t.on_new_data(_deal("777", "0000000001", msg_no="2120000000001")) is None
    second = t.on_new_data(_deal("777", "0000000002"))
    assert second is not None and second.qty == 1


def test_deal_qty_above_registered_is_refused_not_capped():
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=1, sim_price=41700)
    assert t.on_new_data(_deal("111", "0000000001", qty="2")) is None
    assert t.fill_for("111") is None
    fill = t.on_new_data(_deal("111", "0000000002", qty="1"))
    assert fill is not None and fill.qty == 1


def test_cancel_after_partial_fill_reports_once_with_filled_qty():
    seen = []
    t = RealFillTracker(on_order_rejected=seen.append)
    t.register_order("777", "exit", bar_index=1, sim_price=41700, qty=2)
    assert t.on_new_data(_deal("777", "0000000001")).qty == 1
    assert t.on_new_data(make_row(seq="777", typ="C", price="0", qty="1")) is None
    assert len(seen) == 1
    assert seen[0].seq_no == "777" and seen[0].filled_qty == 1
    # A second C or Y row for the same order is not reported again.
    assert t.on_new_data(make_row(seq="777", typ="C", price="0", qty="1")) is None
    assert t.on_new_data(make_row(seq="777", typ="N", err="Y", price="0")) is None
    assert len(seen) == 1


def test_cancel_after_complete_fill_is_ignored():
    seen = []
    t = RealFillTracker(on_order_rejected=seen.append)
    t.register_order("111", "exit", bar_index=1, sim_price=41700)
    assert t.on_new_data(_deal("111", "0000000001")) is not None
    assert t.on_new_data(make_row(seq="111", typ="C", price="0", qty="0")) is None
    assert seen == []


def test_cancel_row_with_order_seq_in_last_field_matches():
    # A P row (2026-08-18) has its own request seq at [0] and the order's
    # seq at [47], the last field on 2.13.57. A C row in that layout
    # still belongs to the order.
    seen = []
    t = RealFillTracker(on_order_rejected=seen.append)
    t.register_order("2315609131848", "entry", bar_index=1, sim_price=41700)
    f = make_deal_row(seq="2315609131848", price="0.0000", qty="1").split(",")
    f[0] = "2315609134133"
    f[2] = "C"
    assert t.on_new_data(",".join(f)) is None
    assert len(seen) == 1 and seen[0].seq_no == "2315609131848"


def test_order_book_is_bounded():
    t = RealFillTracker()
    for i in range(40):
        t.register_order(str(i), "exit", bar_index=i, sim_price=0)
    # Oldest evicted, newest still tracked
    assert t.on_new_data(make_row(seq="0")) is None
    assert t.on_new_data(make_row(seq="39")) is not None


# ── Broker integration: guarded write with the tracked fill ──

def _closed_trade(exit_bar_index: int) -> Trade:
    return Trade(tag="Long", side=OrderSide.LONG, qty=1,
                 entry_price=44535, exit_price=45062,
                 entry_bar_index=19000, exit_bar_index=exit_bar_index,
                 pnl=5270)


def test_tracked_fill_writes_real_exit_price():
    broker = SimulatedBroker(point_value=10)
    broker.trades.append(_closed_trade(exit_bar_index=19024))
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=19024, sim_price=45062)
    fill = t.on_new_data(make_row(seq="111", price="45081.000000"))
    assert broker.try_set_real_exit_price(
        fill.price, exit_bar_index=fill.bar_index, fill_dt="2026-07-23 04:16:02")
    assert broker.trades[-1].real_exit_price == 45081


def test_late_fill_for_previous_trade_is_rejected():
    # A late ROD fill whose bar-index snapshot doesn't match the latest
    # trade must be dropped (issue #45 guard family).
    broker = SimulatedBroker(point_value=10)
    broker.trades.append(_closed_trade(exit_bar_index=20000))
    t = RealFillTracker()
    t.register_order("111", "exit", bar_index=19024, sim_price=45062)
    fill = t.on_new_data(make_row(seq="111"))
    assert not broker.try_set_real_exit_price(
        fill.price, exit_bar_index=fill.bar_index, fill_dt="")
    assert broker.trades[-1].real_exit_price == 0


def test_deal_qty_above_remaining_books_nothing(monkeypatch, caplog):
    import logging

    import run_backtest as rb

    alerts: list[tuple[str, bool]] = []

    class _Discord:
        enabled = True

        def notify(self, message, *, priority=False):
            alerts.append((message, priority))

    monkeypatch.setattr(rb, "_discord", _Discord())
    t = RealFillTracker()
    t.register_order("2315605184242", "entry", bar_index=1, sim_price=43630, qty=1)
    with caplog.at_level(logging.WARNING, logger="src.live.fill_report"):
        assert t.on_new_data(make_deal_row(qty="2")) is None
    assert any("qty 2 > remaining 1" in m for m in caplog.messages)
    assert alerts and alerts[0][1] is True
    assert "booked nothing" in alerts[0][0]
    # The refused row was not booked: a real 1-lot row still fills.
    fill = t.on_new_data(make_deal_row(qty="1", time="10:46:02"))
    assert fill is not None and fill.qty == 1


def test_deal_row_with_zero_or_unreadable_qty_books_nothing(caplog):
    import logging

    t = RealFillTracker()
    t.register_order("2315605184242", "entry", bar_index=1, sim_price=43630, qty=2)
    with caplog.at_level(logging.WARNING, logger="src.live.fill_report"):
        assert t.on_new_data(make_deal_row(qty="0")) is None
        assert t.on_new_data(make_deal_row(qty="x", time="10:46:01")) is None
    warned = [r.getMessage() for r in caplog.records if r.name == "src.live.fill_report"]
    assert len(warned) == 2 and all("booked 0 of 2 remaining" in m for m in warned)
    # Nothing was booked: a real 1-lot row still books 1, then 1 more.
    fill = t.on_new_data(make_deal_row(qty="1", time="10:46:02"))
    assert fill is not None and fill.qty == 1
    fill = t.on_new_data(make_deal_row(qty="1", time="10:46:03"))
    assert fill is not None and fill.qty == 1
    assert t.on_new_data(make_deal_row(qty="1", time="10:46:04")) is None


@pytest.mark.parametrize("qty", ["0", "", "x"])
def test_one_lot_deal_row_with_zero_or_unreadable_qty_is_the_fill(qty, caplog):
    # Per-bot orders are 1 lot. Before #420 such a row was the fill.
    import logging

    t = RealFillTracker()
    t.register_order("2315605184242", "exit", bar_index=7, sim_price=43630)
    with caplog.at_level(logging.WARNING, logger="src.live.fill_report"):
        fill = t.on_new_data(make_deal_row(qty=qty, price="43632.000000"))
    assert fill is not None
    assert (fill.qty, fill.price, fill.action_type, fill.bar_index) == (
        1, 43632, "exit", 7)
    assert t.fill_for("2315605184242") is fill
    assert any("booked as the 1-lot fill" in m for m in caplog.messages)
    # The order is complete: a replay or a second row books nothing.
    assert t.on_new_data(make_deal_row(qty=qty, price="43632.000000")) is None
    assert t.on_new_data(make_deal_row(qty="1", time="10:46:05")) is None


def _per_bot_app(monkeypatch):
    """``run_backtest._on_new_data`` with a real broker and a ledger spy."""
    from tests.test_fill_timeout_restore import _make_app

    app = _make_app(monkeypatch)
    broker = SimulatedBroker(point_value=10)
    broker.trade_source = "real"
    app._live_runner.broker = broker
    app._ledger_calls = []

    class _Ledger:
        def record_fill(self, seq, price, **kwargs):
            app._ledger_calls.append((seq, price, kwargs.get("qty")))

    app._position_ledger = _Ledger()
    app._confirms = []
    app._on_fill_confirmed = lambda: app._confirms.append(
        app._fill_poller.action_type)
    return app


def test_per_bot_qty0_exit_row_writes_real_price_and_confirms(monkeypatch):
    seq = "2315605184242"
    app = _per_bot_app(monkeypatch)
    app._live_runner.broker.trades.append(_closed_trade(exit_bar_index=19024))
    app._fill_tracker.register_order(seq, "exit", bar_index=19024, sim_price=45062)
    app._trading_guard.on_fill_pending("exit")
    app._fill_poller.start("exit", 1, com_available=True, order_seq=seq)

    app._on_new_data(make_deal_row(seq=seq, price="45081.000000", qty="0"))

    assert app._live_runner.broker.trades[-1].real_exit_price == 45081
    assert ("REAL_EXIT_CONFIRMED", f"price=45081 seq={seq}") in app._decisions
    assert app._confirms == ["exit"]                 # #103: the deal row confirms
    assert app._ledger_calls == [(seq, 45081, 1)]


def test_per_bot_qty0_entry_row_writes_real_entry_price(monkeypatch):
    seq = "2315605184243"
    app = _per_bot_app(monkeypatch)
    broker = app._live_runner.broker
    broker.position_size = 1
    broker.entry_bar_index = 50
    app._fill_tracker.register_order(seq, "entry", bar_index=50, sim_price=44535)
    app._trading_guard.on_fill_pending("entry")
    app._fill_poller.start("entry", 0, com_available=True, order_seq=seq)

    app._on_new_data(make_deal_row(seq=seq, price="44536.000000", qty=""))

    assert broker.real_entry_price == 44536
    assert ("REAL_ENTRY_CONFIRMED", f"price=44536 seq={seq}") in app._decisions
    assert app._confirms == ["entry"]
    assert app._ledger_calls == [(seq, 44536, 1)]


def test_per_bot_qty0_row_lifts_the_fill_timeout_downgrade(monkeypatch):
    # #319: the timed-out order's own deal row restores auto.
    from tests.test_fill_timeout_restore import _timeout

    seq = "2315605184244"
    app = _per_bot_app(monkeypatch)
    app._live_runner.broker.trades.append(_closed_trade(exit_bar_index=19024))
    _timeout(app, "exit", seq)
    assert app._trading_mode == "semi_auto"
    assert app._fill_timeout_restore_marker == (seq, "exit")
    app._fill_tracker.register_order(seq, "exit", bar_index=19024, sim_price=45062)

    app._on_new_data(make_deal_row(seq=seq, price="45081.000000", qty="0"))

    assert app._trading_mode == "auto"
    assert app._fill_timeout_restore_marker is None
    assert app._live_runner.broker.trades[-1].real_exit_price == 45081


# ── Discord correction message ──

def test_fill_price_correction_message_shape():
    n = DiscordNotifier("token", "channel", bot_name="0422", symbol="TMF00")
    sent = []
    n._send = lambda content, **_kw: sent.append(content)
    n.fill_price_correction("exit", 44622, 44589,
                            strategy="AI: DynamicExitPullbackStrategyV2")
    assert len(sent) == 1
    msg = sent[0]
    assert "成交價更正 Fill Price Correction" in msg
    assert "(exit)" in msg
    assert "44,622" in msg          # the real price, prominent
    assert "44,589" in msg          # the previously-notified estimate
    assert "DynamicExitPullbackStrategyV2" in msg


# GetFulfillReport(1) layout and matching moved to tests/test_issue_218.py.
# The synthetic 24-field fixture that used to live here pinned the wrong
# indices (issue #218).


# ── Capital API 2.13.59 OnNewData layout (#489) ──
# 群益 manual 4-3-g: SeqNo stays at [47]; 2.13.59 appends OFSTPFlag [48]
# and Timefff [49] (HH:mm:ss.fff). The last field is no longer the seq.

def _v2_13_59(row, timefff="10:46:00.123"):
    """Widen a 48-field 2.13.57 row to the 50-field 2.13.59 layout."""
    f = row.split(",")
    assert len(f) == 48
    return ",".join(f + ["", timefff])


def test_capital_2_13_59_deal_row_reads_seq_from_field_47():
    row = parse_new_data(_v2_13_59(_deal("2315626931462", "0000001133")))
    assert row is not None
    assert row.seq_no == "2315626931462"
    assert row.order_seq == "2315626931462"
    assert row.deal_no == "0000001133"
    assert row.time == "16:46:00"
    assert row.is_fill


def test_capital_2_13_57_and_2_13_59_rows_parse_the_same():
    old = _deal("2315626931462", "0000001133")
    assert parse_new_data(_v2_13_59(old)) == parse_new_data(old)
    p_row = make_deal_row(seq="2315609131848", price="0.0000").split(",")
    p_row[0] = "2315609134133"
    p_row[2] = "P"
    p_row = ",".join(p_row)
    assert parse_new_data(_v2_13_59(p_row)) == parse_new_data(p_row)


def test_capital_2_13_59_deal_row_books_once_and_replay_is_ignored():
    t = RealFillTracker()
    t.register_order("2315626931462", "exit", bar_index=1, sim_price=41700)
    first = t.on_new_data(_v2_13_59(_deal("2315626931462", "0000001133")))
    assert first is not None and (first.qty, first.price) == (1, 41720)
    replay = _deal("2315626931462", "0000001133", msg_no="2120000011718")
    assert t.on_new_data(_v2_13_59(replay, "16:46:05.001")) is None


def test_capital_2_13_59_cancel_row_matches_the_order_seq():
    seen = []
    t = RealFillTracker(on_order_rejected=seen.append)
    t.register_order("2315609131848", "entry", bar_index=1, sim_price=41700)
    f = make_deal_row(seq="2315609131848", price="0.0000", qty="1").split(",")
    f[0] = "2315609134133"
    f[2] = "C"
    assert t.on_new_data(_v2_13_59(",".join(f))) is None
    assert len(seen) == 1 and seen[0].seq_no == "2315609131848"
