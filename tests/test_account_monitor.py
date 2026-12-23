"""Tests for AccountMonitor — account tracking, P&L computation, fill parsing.

AccountMonitor is GUI-independent. These tests verify position aggregation,
signed position computation, display formatting, fill dedup, and parsing.
"""

from __future__ import annotations

import pytest

from src.live.account_monitor import (
    AccountMonitor,
    AccountDisplay,
    FillsResult,
    parse_open_interest,
    parse_future_rights,
    fmt_money,
    resume_real_position_ok,
    FUTURES_OI_MARKET,
    close_order_side,
    oi_product_match,
    product_signed_position,
    open_interest_query_rejected,
)


# ── parse_open_interest ──

class TestParseOpenInterest:

    def test_valid(self):
        raw = "F,ACCOUNT,TXF4,B,2,0,22500.0,120,0.0002,USER"
        p = parse_open_interest(raw)
        assert p is not None
        assert p["product"] == "TXF4"
        assert p["side"] == "B"
        assert p["qty"] == 2
        assert p["avg_cost"] == "22500.0"

    def test_short_position(self):
        raw = "F,ACCOUNT,TM04,S,1,0,22300.0,60,0.0002,USER"
        p = parse_open_interest(raw)
        assert p["side"] == "S"
        assert p["qty"] == 1

    def test_error_code_001(self):
        assert parse_open_interest("001,no data") is None

    def test_error_code_970(self):
        assert parse_open_interest("970,error,,,,,,,,,") is None

    def test_error_code_980(self):
        assert parse_open_interest("980,error,,,,,,,,,") is None

    def test_too_few_fields(self):
        assert parse_open_interest("a,b,c") is None

    def test_invalid_qty(self):
        raw = "F,ACCOUNT,TXF4,B,notanum,0,22500.0,120,0.0002,USER"
        assert parse_open_interest(raw) is None

    def test_end_of_data_terminator_rejected(self):
        """Issue #139: Capital sends ``##`` as OI end-of-data after
        ``001,查無資料``. Pre-fix this parsed as qty=0 / empty side
        (dialog: 「空 SHORT x0」). Same sentinel as parse_future_rights.
        """
        raw = "##," + "," * 50
        assert parse_open_interest(raw) is None

    def test_market_code_is_kept(self):
        """Issue #145: field 0 is the market (TF futures, TO options)."""
        opt = parse_open_interest("TO,ACCT,TX146500F6,B,1,0,500.0,15,2,ID")
        assert opt is not None
        assert opt["market"] == "TO"
        assert opt["product"] == "TX146500F6"
        fut = parse_open_interest("TF,ACCT,TM0000,S,1,0,44774.0,15,2,ID")
        assert fut["market"] == "TF"
        assert fut["side"] == "S"
        assert fut["qty"] == 1

    def test_end_of_data_does_not_overlay_flat_snapshot(self):
        """001 set_flat then ## must not append a fake position."""
        m = AccountMonitor()
        m.set_flat()
        parsed = parse_open_interest("##," + "," * 50)
        if parsed:
            m.add_position(parsed)
        assert parsed is None
        assert m.positions == []
        assert m.oi_snapshot_received is True


# ── parse_future_rights ──

class TestParseFutureRights:

    def _make_rights_str(self, **overrides):
        """Build a 35-field comma-separated rights string."""
        fields = ["0"] * 35
        mapping = {
            "balance": 0, "float_pnl": 1, "realized_cost": 2, "tax": 3,
            "equity": 6, "excess_margin": 7, "realized_pnl": 11,
            "unrealized": 12, "orig_margin": 13, "maint_margin": 14,
            "maint_rate": 24, "currency": 25, "available": 31, "risk": 34,
        }
        for k, v in overrides.items():
            fields[mapping[k]] = str(v)
        return ",".join(fields)

    def test_valid(self):
        raw = self._make_rights_str(
            equity="500000", available="300000", float_pnl="-2000",
            realized_pnl="5000", realized_cost="100", tax="50",
            maint_rate="150.5",
        )
        p = parse_future_rights(raw)
        assert p is not None
        assert p["equity"] == "500000"
        assert p["available"] == "300000"
        assert p["float_pnl"] == "-2000"
        assert p["maint_rate"] == "150.5"

    def test_sentinel_hash(self):
        assert parse_future_rights("##,end") is None

    def test_error_970(self):
        raw = "970" + ",0" * 34
        assert parse_future_rights(raw) is None

    def test_too_few_fields(self):
        assert parse_future_rights(",".join(["0"] * 10)) is None


# ── fmt_money ──

class TestFmtMoney:

    def test_integer(self):
        assert fmt_money("50000") == "50,000"

    def test_float(self):
        assert fmt_money("1234.56") == "1,234.56"

    def test_negative(self):
        assert fmt_money("-3000") == "-3,000"

    def test_invalid(self):
        assert fmt_money("--") == "--"

    def test_zero(self):
        assert fmt_money("0") == "0"


# ── AccountMonitor position tracking ──

class TestPositionTracking:

    def test_add_and_get_signed_long(self):
        m = AccountMonitor()
        m.add_position({"product": "TXF4", "side": "B", "qty": 2, "avg_cost": "22500"})
        assert m.get_signed_position("TX") == 2

    def test_add_and_get_signed_short(self):
        m = AccountMonitor()
        m.add_position({"product": "TM04", "side": "S", "qty": 1, "avg_cost": "22300"})
        assert m.get_signed_position("TM") == -1

    def test_flat_no_positions(self):
        m = AccountMonitor()
        assert m.get_signed_position("TX") == 0

    def test_empty_prefix(self):
        m = AccountMonitor()
        m.add_position({"product": "TXF4", "side": "B", "qty": 1, "avg_cost": "22500"})
        assert m.get_signed_position("") == 0

    def test_no_match(self):
        m = AccountMonitor()
        m.add_position({"product": "TXF4", "side": "B", "qty": 1, "avg_cost": "22500"})
        assert m.get_signed_position("TM") == 0

    def test_clear_positions(self):
        m = AccountMonitor()
        m.add_position({"product": "TXF4", "side": "B", "qty": 1, "avg_cost": "22500"})
        m.clear_positions()
        assert m.get_signed_position("TX") == 0
        assert m.positions == []

    def test_set_flat(self):
        m = AccountMonitor()
        m.add_position({"product": "TXF4", "side": "B", "qty": 1, "avg_cost": "22500"})
        m.set_flat()
        assert m.positions == []

    def test_reset(self):
        m = AccountMonitor()
        m.add_position({"product": "TXF4", "side": "B", "qty": 1, "avg_cost": "22500"})
        m.update_rights({"equity": "500000"})
        m.reset()
        assert m.positions == []
        assert m.rights == {}

    def test_multiple_positions_first_match(self):
        """get_signed_position returns the first matching position."""
        m = AccountMonitor()
        m.add_position({"product": "TXF4", "side": "B", "qty": 2, "avg_cost": "22500"})
        m.add_position({"product": "TXG4", "side": "B", "qty": 1, "avg_cost": "22600"})
        assert m.get_signed_position("TX") == 2


# ── has_open_positions (issue #139 — zero-qty Existing Position) ──

class TestHasOpenPositions:
    """Deploy confirm used ``if self._account_monitor.positions:``.

    Confirmed (#139 debug_20260920.log): Capital follows ``001,查無資料``
    with a ``##`` end-of-data terminator. Pre-fix parse_open_interest
    ingested that row as qty=0 / empty side, so the list was truthy and
    the dialog showed 「空 SHORT x0」. Distinct from #107 (ghost
    *non-zero* 持倉 after resume).
    """

    def test_zero_qty_row_is_not_an_open_position(self):
        """Would fail against ``bool(monitor.positions)`` — the inventing path."""
        m = AccountMonitor()
        m.add_position({"product": "TMF00", "side": "S", "qty": 0, "avg_cost": "0"})
        assert m.positions, "pre-fix inventing path: list is truthy"
        assert m.oi_snapshot_received is True
        assert m.has_open_positions() is False

    def test_nonzero_qty_is_an_open_position(self):
        m = AccountMonitor()
        m.add_position({"product": "TMF00", "side": "S", "qty": 1, "avg_cost": "44000"})
        assert m.has_open_positions() is True

    def test_empty_list_is_not_an_open_position(self):
        m = AccountMonitor()
        m.set_flat()
        assert m.has_open_positions() is False

    def test_mixed_rows_any_nonzero(self):
        m = AccountMonitor()
        m.add_position({"product": "TMF00", "side": "S", "qty": 0, "avg_cost": "0"})
        m.add_position({"product": "TXF00", "side": "B", "qty": 1, "avg_cost": "22500"})
        assert m.has_open_positions() is True

    def test_missing_qty_defaults_to_flat(self):
        m = AccountMonitor()
        m.add_position({"product": "TMF00", "side": "S"})
        assert m.has_open_positions() is False

    def test_first_open_position_skips_zero_qty(self):
        """_manual_close must not derive an order from a qty=0 OI row."""
        m = AccountMonitor()
        m.add_position({"product": "TMF00", "side": "S", "qty": 0, "avg_cost": "0"})
        assert m.first_open_position() is None
        m.add_position({"product": "TXF00", "side": "B", "qty": 1, "avg_cost": "22500"})
        pos = m.first_open_position()
        assert pos is not None
        assert pos["qty"] == 1
        assert pos["side"] == "B"


# Short, so a missed market filter cannot hide behind the same side as
# the long futures rows below.
_TO_OPTION = {
    "market": "TO", "product": "TX146500F6", "side": "S", "qty": 1,
}
_TF_TM_LONG = {
    "market": "TF", "product": "TM0000", "side": "B", "qty": 1,
}
_TF_TM_SHORT = {
    "market": "TF", "product": "TM0000", "side": "S", "qty": 1,
}
_TF_TM_ZERO = {
    "market": "TF", "product": "TM0000", "side": "S", "qty": 0,
}
_TF_TX_LONG = {
    "market": "TF", "product": "TXFD0", "side": "B", "qty": 1,
}


class TestCloseOrderSide:
    """Issue #145. Pre-fix, ``first_open_position()`` returned any non-zero
    row, so a TO option picked the close side for a flat futures book.
    """

    def test_foreign_option_is_not_this_product(self):
        assert oi_product_match(_TO_OPTION, "TM", FUTURES_OI_MARKET) is False
        assert product_signed_position([_TO_OPTION], "TM", FUTURES_OI_MARKET) == 0
        assert close_order_side(
            [_TO_OPTION], "TM", 0, last_side=0,
            snapshot_received=True, market=FUTURES_OI_MARKET,
            sim_size=1, sim_side="LONG",
        ) is None

    def test_same_prefix_option_is_not_a_future(self):
        """TX option starts with TX. Prefix-only signed qty is the option."""
        assert product_signed_position([_TO_OPTION], "TX") == -1
        assert product_signed_position(
            [_TO_OPTION], "TX", FUTURES_OI_MARKET) == 0
        assert close_order_side(
            [_TO_OPTION], "TX", 0, last_side=0,
            snapshot_received=True, market=FUTURES_OI_MARKET,
        ) is None

    def test_prefix_only_signed_cannot_invent_a_side(self):
        """Contaminated signed=+1 (option counted) still refuses: no TF row."""
        assert close_order_side(
            [_TO_OPTION], "TX", signed=1, last_side=0,
            snapshot_received=True, market=FUTURES_OI_MARKET,
        ) is None

    def test_matching_future_side_ignores_option_row(self):
        rows = [_TO_OPTION, _TF_TM_LONG]
        signed = product_signed_position(rows, "TM", FUTURES_OI_MARKET)
        assert signed == 1
        assert close_order_side(
            rows, "TM", signed, snapshot_received=True,
            market=FUTURES_OI_MARKET,
        ) == 1  # SELL

    def test_short_future_buys(self):
        signed = product_signed_position([_TF_TM_SHORT], "TM", FUTURES_OI_MARKET)
        assert signed == -1
        assert close_order_side(
            [_TF_TM_SHORT], "TM", signed, snapshot_received=True,
            market=FUTURES_OI_MARKET,
        ) == 0

    def test_tx_future_not_the_option_beside_it(self):
        rows = [_TO_OPTION, _TF_TX_LONG]
        signed = product_signed_position(rows, "TX", FUTURES_OI_MARKET)
        assert signed == 1
        assert close_order_side(
            rows, "TX", signed, snapshot_received=True,
            market=FUTURES_OI_MARKET,
        ) == 1

    def test_zero_qty_does_not_mask_a_later_real_row(self):
        rows = [_TF_TM_ZERO, _TO_OPTION, _TF_TM_LONG]
        signed = product_signed_position(rows, "TM", FUTURES_OI_MARKET)
        assert signed == 1
        assert close_order_side(
            rows, "TM", signed=0, snapshot_received=True,
            market=FUTURES_OI_MARKET,
        ) == 1

    def test_flat_snapshot_refuses_last_side_and_sim(self):
        assert close_order_side(
            [], "TM", 0, last_side=0, snapshot_received=True,
            market=FUTURES_OI_MARKET, sim_size=1, sim_side="LONG",
        ) is None

    def test_unknown_book_reverses_last_side(self):
        assert close_order_side(
            [], "TM", 0, last_side=0, snapshot_received=False,
            market=FUTURES_OI_MARKET,
        ) == 1
        assert close_order_side(
            [], "TM", 0, last_side=1, snapshot_received=False,
            market=FUTURES_OI_MARKET,
        ) == 0

    def test_unknown_book_reverses_sim_side(self):
        assert close_order_side(
            [], "TM", 0, snapshot_received=False, market=FUTURES_OI_MARKET,
            sim_size=1, sim_side="SHORT",
        ) == 0
        assert close_order_side(
            [], "TM", 0, snapshot_received=False, market=FUTURES_OI_MARKET,
            sim_size=1, sim_side="LONG",
        ) == 1

    def test_unknown_book_with_nothing_refuses(self):
        assert close_order_side(
            [], "TM", 0, snapshot_received=False, market=FUTURES_OI_MARKET,
        ) is None

    def test_empty_prefix_matches_nothing(self):
        assert close_order_side(
            [_TF_TM_LONG], "", 0, last_side=0, snapshot_received=True,
            market=FUTURES_OI_MARKET,
        ) is None

    def test_first_open_position_filter(self):
        m = AccountMonitor()
        m.add_position(dict(_TO_OPTION))
        m.add_position(dict(_TF_TM_LONG))
        # Unfiltered still returns the first non-zero row (any product).
        assert m.first_open_position()["product"] == "TX146500F6"
        assert m.first_open_position("TM", FUTURES_OI_MARKET)["product"] == "TM0000"
        assert m.first_open_position("TX", FUTURES_OI_MARKET) is None
        assert m.first_open_position("TX", "TO")["market"] == "TO"

    def test_get_signed_position_market_is_opt_in(self):
        """Prefix-only scan is unchanged for resume / fill-poll."""
        m = AccountMonitor()
        m.add_position(dict(_TO_OPTION))
        m.add_position(dict(_TF_TM_ZERO))
        m.add_position(dict(_TF_TX_LONG))
        assert m.get_signed_position("TX") == -1  # short option, first TX hit
        assert m.get_signed_position("TX", market=FUTURES_OI_MARKET) == 1
        assert m.get_signed_position("TM") == 0  # qty=0 first TM row
        assert m.get_signed_position("TM", market=FUTURES_OI_MARKET) == 0
        m.add_position({
            "market": "TF", "product": "TM0000", "side": "B", "qty": 2,
        })
        assert m.get_signed_position("TM") == 0  # still the qty=0 row
        assert m.get_signed_position("TM", market=FUTURES_OI_MARKET) == 2


# ── OpenInterest snapshot flag (resume-reconcile race fix) ──

class TestOiSnapshotFlag:
    """The pre-deploy position check used to wait a fixed 0.5s for the async
    OnOpenInterest callback. When the callback landed later (~4s observed
    live), `positions` was still empty and the code read that as "the real
    account is flat". `oi_snapshot_received` separates "not answered yet"
    from "answered: flat".
    """

    def test_initially_unknown(self):
        m = AccountMonitor()
        assert m.oi_snapshot_received is False

    def test_bare_hash_is_not_an_answered_flat_book(self):
        """Issue #202 QA: a ``##`` with no ``001`` in this generation stays UNKNOWN.

        The evidenced flat sequence is ``001,查無資料`` then ``##`` (#139).
        A bare end marker used to be credited as flat.
        """
        m = AccountMonitor()
        gen = m.begin_oi_query()
        assert m.oi_snapshot_received is False
        assert m.apply_open_interest("##," + "," * 10, generation=gen) == "ignored"
        assert m.oi_snapshot_received is False
        assert m.positions == []
        assert m.has_open_positions() is False

    def test_001_then_hash_is_an_empty_snapshot(self):
        """``001`` followed by ``##`` is the answered empty book."""
        m = AccountMonitor()
        gen = m.begin_oi_query()
        assert m.apply_open_interest("001,查無資料", generation=gen) == "flat"
        assert m.oi_snapshot_received is True
        assert m.apply_open_interest("##", generation=gen) == "flat"
        assert m.oi_snapshot_received is True
        assert m.positions == []
        assert m.has_open_positions() is False

    @pytest.mark.parametrize("code", ["970", "980"])
    def test_error_then_hash_stays_unknown(self, code):
        """Issue #202 QA: an error reply then ``##`` must not read as flat.

        On master the error was ignored and the book stayed UNKNOWN.
        """
        m = AccountMonitor()
        gen = m.begin_oi_query()
        assert m.apply_open_interest(f"{code},error", generation=gen) == "ignored"
        assert m.apply_open_interest("##", generation=gen) == "ignored"
        assert m.oi_snapshot_received is False
        assert m.has_open_positions() is False

    def test_tail_hash_after_generation_bump_is_not_flat(self):
        """Issue #202 QA: a streaming reply's tail ``##`` is not this query's flat.

        The position row was tagged for the previous generation. Deploy
        bumps the generation, then the end marker arrives. That marker
        must leave the new query UNKNOWN (a real TXF book was in the
        earlier row).
        """
        m = AccountMonitor()
        older = m.begin_oi_query()
        row = "TF,ACCT,TXFD0,B,1,0,22500.0,15,2,ID"
        assert m.apply_open_interest(row, generation=older) == "position"
        assert m.has_open_positions() is True
        latest = m.begin_oi_query()
        assert latest != older
        assert m.apply_open_interest("##", generation=latest) == "ignored"
        assert m.oi_snapshot_received is False
        assert m.has_open_positions() is False

    def test_hash_after_rows_does_not_clear_them(self):
        m = AccountMonitor()
        gen = m.begin_oi_query()
        row = "TF,ACCT,TM0000,B,1,0,44774.0,15,2,ID"
        assert m.apply_open_interest(row, generation=gen) == "position"
        assert m.apply_open_interest("##", generation=gen) == "end"
        assert m.has_open_positions() is True
        assert len(m.positions) == 1

    def test_001_after_credited_rows_stays_unknown(self):
        """A later ``001``+``##`` must not wipe rows already in this generation.

        Deploy can credit its position row first. An older fill-poll's
        ``001`` then ``##`` may carry the same generation tag. That pair
        used to call ``set_flat`` and the book read flat while TXF was open.
        """
        m = AccountMonitor()
        gen = m.begin_oi_query()
        row = "TF,ACCT,TXFD0,B,1,0,22500.0,15,2,ID"
        assert m.apply_open_interest(row, generation=gen) == "position"
        assert m.oi_snapshot_received is True
        assert m.has_open_positions() is True

        assert m.apply_open_interest("001,查無資料", generation=gen) == "ignored"
        assert m.oi_snapshot_received is False
        assert m.has_open_positions() is True
        assert m.positions[0]["product"] == "TXFD0"

        assert m.apply_open_interest("##", generation=gen) == "ignored"
        assert m.oi_snapshot_received is False
        assert m.has_open_positions() is True
        assert m.positions[0]["product"] == "TXFD0"

    def test_stale_reply_not_credited_and_clear_keeps_valid_reply(self):
        """Issue #202: credit a reply only to the latest query.

        Pre-fix every query shared one flag, and ``clear_positions`` reset
        it, so a reply that had already answered the current query was
        dropped. A reply tagged for an older query must not complete the
        latest one either.
        """
        m = AccountMonitor()
        old = m.begin_oi_query()
        assert m.apply_open_interest("001,查無資料", generation=old) == "flat"
        assert m.apply_open_interest("##", generation=old) == "flat"
        assert m.oi_snapshot_received is True
        m.clear_positions()
        assert m.oi_snapshot_received is True
        assert m.positions == []

        latest = m.begin_oi_query()
        assert latest != old
        assert m.oi_snapshot_received is False
        assert m.apply_open_interest("001,查無資料", generation=old) == "stale"
        assert m.oi_snapshot_received is False
        assert m.positions == []
        assert m.apply_open_interest("##", generation=latest) == "ignored"
        assert m.oi_snapshot_received is False
        assert m.apply_open_interest("001,查無資料", generation=latest) == "flat"
        assert m.apply_open_interest("##", generation=latest) == "flat"
        assert m.oi_snapshot_received is True
        assert m.has_open_positions() is False

    def test_generation_clock_is_monotonic_across_reset_and_instances(self):
        """A row tagged before reset or on another monitor must not match gen 1."""
        first = AccountMonitor()
        tagged = first.begin_oi_query()
        first.reset()
        assert first.oi_query_generation != tagged
        assert first.oi_snapshot_received is False
        restarted = first.begin_oi_query()
        assert restarted != tagged
        row = "TF,ACCT,TXFD0,B,1,0,22500.0,15,2,ID"
        assert first.apply_open_interest(row, generation=tagged) == "stale"
        assert first.oi_snapshot_received is False

        second = AccountMonitor()
        other = second.begin_oi_query()
        assert other != tagged and other != restarted
        assert second.apply_open_interest(row, generation=tagged) == "stale"
        assert second.apply_open_interest(row, generation=restarted) == "stale"
        assert second.oi_snapshot_received is False

    def test_reset_does_not_rewind_the_generation_clock(self):
        """Successive generations on one monitor only move forward.

        ``reset()`` assigning generation 0, or zeroing the module clock
        before the next allocation, reuses a number already issued.
        """
        m = AccountMonitor()
        issued = [m.oi_query_generation]
        issued.append(m.begin_oi_query())
        m.reset()
        issued.append(m.oi_query_generation)
        issued.append(m.begin_oi_query())
        assert issued == sorted(set(issued))
        assert all(b > a for a, b in zip(issued, issued[1:]))
        row = "TF,ACCT,TXFD0,B,1,0,22500.0,15,2,ID"
        for old in issued[:-1]:
            assert m.apply_open_interest(row, generation=old) == "stale"
        assert m.oi_snapshot_received is False

    def test_new_monitor_does_not_restart_the_generation_clock(self):
        """A new AccountMonitor continues the process-wide clock.

        A per-instance counter restarts near 1 and accepts a row tagged
        on an earlier monitor.
        """
        first = AccountMonitor()
        high = first.oi_query_generation
        high = max(high, first.begin_oi_query())
        first.reset()
        high = max(high, first.oi_query_generation, first.begin_oi_query())
        second = AccountMonitor()
        assert second.oi_query_generation > high
        nxt = second.begin_oi_query()
        assert nxt > high
        row = "TF,ACCT,TXFD0,B,1,0,22500.0,15,2,ID"
        assert second.apply_open_interest(row, generation=high) == "stale"
        assert second.apply_open_interest(
            row, generation=first.oi_query_generation) == "stale"
        assert second.oi_snapshot_received is False

    def test_nonzero_open_interest_code_is_rejected(self):
        """Issue #202: non-zero GetOpenInterestGW means the snapshot will not arrive."""
        assert open_interest_query_rejected(0) is False
        assert open_interest_query_rejected(None) is False
        assert open_interest_query_rejected(1) is True
        assert open_interest_query_rejected(5) is True
        assert open_interest_query_rejected("3") is True

    def test_add_position_marks_received(self):
        m = AccountMonitor()
        m.clear_positions()
        m.add_position({"product": "TXF4", "side": "S", "qty": 1,
                        "avg_cost": "22500"})
        assert m.oi_snapshot_received is True

    def test_set_flat_marks_received(self):
        m = AccountMonitor()
        m.clear_positions()
        m.set_flat()                 # "001" = genuinely no positions
        assert m.oi_snapshot_received is True

    def test_reset_returns_to_unknown(self):
        m = AccountMonitor()
        m.set_flat()
        m.reset()
        assert m.oi_snapshot_received is False


# ── resume_real_position_ok ──

class TestResumeRealPositionOk:
    """Issue #79 follow-up: the resume reconcile used a direction-agnostic
    `get_signed_position(prefix) != 0`. A real SHORT would confirm a sim
    LONG, and the auto close (sNewClose=2) would then be sent in the wrong
    direction — adding to the real book instead of closing it.
    """

    def test_long_matches_long(self):
        assert resume_real_position_ok(1, "LONG", True) == (True, "match")

    def test_short_matches_short(self):
        assert resume_real_position_ok(-1, "SHORT", True) == (True, "match")

    def test_real_short_does_not_confirm_sim_long(self):
        assert resume_real_position_ok(-1, "LONG", True) == (False, "opposite")

    def test_real_long_does_not_confirm_sim_short(self):
        assert resume_real_position_ok(1, "SHORT", True) == (False, "opposite")

    def test_flat_long(self):
        assert resume_real_position_ok(0, "LONG", True) == (False, "flat")

    def test_flat_short(self):
        assert resume_real_position_ok(0, "SHORT", True) == (False, "flat")

    @pytest.mark.parametrize("signed", [-2, -1, 0, 1, 2])
    @pytest.mark.parametrize("side", ["LONG", "SHORT"])
    def test_no_snapshot_is_never_confirmed(self, signed, side):
        """No snapshot = unknown, regardless of what the stale list says."""
        assert resume_real_position_ok(signed, side, False) == (False, "unknown")

    def test_unknown_sim_side_is_not_confirmed(self):
        """Direction cannot be compared → never confirm."""
        assert resume_real_position_ok(1, "", True) == (False, "unknown")

    def test_side_is_case_insensitive(self):
        assert resume_real_position_ok(3, "long", True) == (True, "match")


# ── AccountMonitor.compute_display ──

class TestComputeDisplay:

    def _make_monitor(self, positions=None, rights=None):
        m = AccountMonitor()
        for p in (positions or []):
            m.add_position(p)
        if rights:
            m.update_rights(rights)
        return m

    def test_no_data(self):
        d = AccountMonitor().compute_display()
        assert d.position_text == ""
        assert d.equity == "--"
        assert not d.valid

    def test_positions_only(self):
        m = self._make_monitor(
            positions=[{"product": "TXF4", "side": "B", "qty": 1, "avg_cost": "22500"}])
        d = m.compute_display()
        assert "LONG x1 TXF4 @22500" in d.position_text
        assert not d.valid  # no rights

    def test_full_display(self):
        m = self._make_monitor(
            positions=[{"product": "TXF4", "side": "S", "qty": 1, "avg_cost": "22500"}],
            rights={
                "equity": "500000", "available": "300000",
                "float_pnl": "-2000", "realized_pnl": "5000",
                "realized_cost": "100", "tax": "50",
                "maint_rate": "150.5",
            },
        )
        d = m.compute_display()
        assert "SHORT x1" in d.position_text
        assert d.equity == "500,000"
        assert d.available == "300,000"
        assert d.valid
        # net = 5000 - 100 - 50 + (-2000) = 2850
        assert d.net_pnl_int == 2850
        assert d.net_pnl == "+2,850"
        assert "150" in d.fees  # 100+50=150

    def test_malformed_rights(self):
        """Non-numeric rights values produce invalid display gracefully."""
        m = self._make_monitor(rights={
            "equity": "500000", "available": "300000",
            "float_pnl": "bad", "realized_pnl": "5000",
            "realized_cost": "100", "tax": "50",
            "maint_rate": "150",
        })
        d = m.compute_display()
        assert not d.valid
        assert d.net_pnl == "--"

    def test_maint_rate(self):
        m = self._make_monitor(rights={"maint_rate": "200.3"})
        d = m.compute_display()
        assert d.maint_rate == "200.3%"


# ── AccountMonitor.parse_fills ──

class TestParseFills:

    def _make_fill_line(self, side="B", price="22500.0", qty="1",
                        new_close="N", date="20260324"):
        """Build a 24-field comma-separated fill line."""
        fields = [""] * 24
        fields[15] = side
        fields[19] = price
        fields[20] = qty
        fields[21] = new_close
        fields[23] = date
        return ",".join(fields)

    def test_single_fill(self):
        m = AccountMonitor()
        raw = self._make_fill_line()
        r = m.parse_fills(raw, "成交")
        assert r.count == 1
        assert "BUY" in r.entries[0]
        assert "22,500.0" in r.entries[0]

    def test_sell_close_fill(self):
        m = AccountMonitor()
        raw = self._make_fill_line(side="S", new_close="O")
        r = m.parse_fills(raw, "成交")
        assert "SELL" in r.entries[0]
        assert "\u5e73" in r.entries[0]  # 平

    def test_multiple_fills(self):
        m = AccountMonitor()
        line1 = self._make_fill_line(price="22500.0")
        line2 = self._make_fill_line(side="S", price="22600.0")
        raw = line1 + "\n" + line2
        r = m.parse_fills(raw, "成交")
        assert r.count == 2

    def test_new_fill_detection(self):
        """Second parse call only reports new fills."""
        m = AccountMonitor()
        line1 = self._make_fill_line(price="22500.0")
        r1 = m.parse_fills(line1, "成交")
        assert len(r1.new_entries) == 1

        # Second call with 2 fills — only the new one is reported
        line2 = self._make_fill_line(price="22600.0")
        raw = line1 + "\n" + line2
        r2 = m.parse_fills(raw, "成交")
        assert r2.count == 2
        assert len(r2.new_entries) == 1
        assert "22,600.0" in r2.new_entries[0]

    def test_no_new_fills(self):
        """Same data twice — no new fills."""
        m = AccountMonitor()
        raw = self._make_fill_line()
        m.parse_fills(raw, "成交")
        r2 = m.parse_fills(raw, "成交")
        assert r2.new_entries == []

    def test_empty_raw(self):
        m = AccountMonitor()
        r = m.parse_fills("", "成交")
        assert r.count == 0

    def test_tuple_input(self):
        """COM may return (string, code) tuple."""
        m = AccountMonitor()
        raw = self._make_fill_line()
        r = m.parse_fills((raw, 0), "成交")
        assert r.count == 1

    def test_error_code_001(self):
        m = AccountMonitor()
        r = m.parse_fills("001,no data", "成交")
        assert r.count == 0

    def test_sentinel_hash(self):
        m = AccountMonitor()
        r = m.parse_fills("##,end", "成交")
        assert r.count == 0

    def test_separate_labels_track_independently(self):
        """Different labels have independent fill counters."""
        m = AccountMonitor()
        raw = self._make_fill_line()
        m.parse_fills(raw, "委託(已成)")
        r = m.parse_fills(raw, "成交(同商品)")
        assert len(r.new_entries) == 1  # first time for this label


# ── AccountMonitor.update_fill_poll_position ──

class TestFillPollPosition:

    def test_matching_position(self):
        m = AccountMonitor()
        parsed = {"product": "TXF4", "side": "B", "qty": 1}
        result = m.update_fill_poll_position("raw", parsed, "TX")
        assert result == 1

    def test_matching_short(self):
        m = AccountMonitor()
        parsed = {"product": "TM04", "side": "S", "qty": 2}
        result = m.update_fill_poll_position("raw", parsed, "TM")
        assert result == -2

    def test_no_match(self):
        m = AccountMonitor()
        parsed = {"product": "TXF4", "side": "B", "qty": 1}
        result = m.update_fill_poll_position("raw", parsed, "TM")
        assert result is None

    def test_flat_001(self):
        m = AccountMonitor()
        result = m.update_fill_poll_position("001,no data", None, "TX")
        assert result == 0

    def test_none_parsed_non_001(self):
        m = AccountMonitor()
        result = m.update_fill_poll_position("##,sentinel", None, "TX")
        assert result is None


# ── Capital API 2.13.58 / 2.13.59 OnOpenInterest layouts (#489) ──
# 群益 manual 4-2-d: 2.13.59 appends 商品－下單代碼 as field 11, and
# since 2.13.58 an empty book answers ``001,查無資料,帳號``.

def test_capital_2_13_59_open_interest_row_with_order_code_parses_the_same():
    old = parse_open_interest("TF,ACCT,TM01,S,2,0,38630.00,,,ID")
    new = parse_open_interest("TF,ACCT,TM01,S,2,0,38630.00,,,ID,FITM")
    assert new == old
    assert (new["market"], new["product"], new["side"], new["qty"]) == (
        "TF", "TM01", "S", 2)
    assert new["avg_cost"] == "38630.00"


def test_capital_2_13_58_empty_book_with_account_is_flat():
    assert parse_open_interest("001,查無資料,ACCT") is None
    m = AccountMonitor()
    gen = m.begin_oi_query()
    assert m.apply_open_interest("001,查無資料,ACCT", generation=gen) == "flat"
    assert m.apply_open_interest("##", generation=gen) == "flat"
    assert m.oi_snapshot_received is True
    assert m.positions == []
    assert m.update_fill_poll_position("001,查無資料,ACCT", None, "TX") == 0
