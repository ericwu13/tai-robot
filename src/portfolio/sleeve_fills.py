"""Real net fills on the portfolio's sleeve trades (#432).

The coordinator sends one net order for every real sleeve. A sleeve
trade gets only what is true of it:

* exact: one sleeve's contribution moved, from or to flat (or the close
  half of a reversal, where a sleeve opening the other way moves only in
  the open half), by the order's whole qty; its contribution is its
  whole sim position; and the book before and after the order is the
  sum of the contributions. That sleeve gets the per-bot hooks: the
  order seq when the order is accepted, the deal price when it fills.
* shared: any other order (netted, deduped, scaled, session-gated, two
  sleeves in one order). Its seq goes on each sleeve leg that moved in
  the order's direction and no price does, so ``real_pnl`` lists the
  trade as a real order without a fill price, not as paper. Its first
  deal price is only the stop reference of each still-open entry leg
  (``net_fill_price``, #436 item 2).

The sim trade an exit belongs to has always closed before the order is
sent, and a sim trade can also close before its own entry fill arrives.
A leg names its trade by the entry bar index and time, so a price lands
on that trade whether it is still open or already closed.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ..backtest.broker import OrderSide

# (entry_bar_index, entry_dt) of an open sim position.
EntryId = tuple[int, str]


@dataclass
class LegBook:
    """What the real net book was last aligned to, per real sleeve.

    ``positions`` are the signed sim positions and ``entries`` the entry
    id of each open one. ``weights`` are the integer contributions of
    the plan the book was built on; None when unknown or fractional.
    """

    positions: dict[str, int]
    entries: dict[str, EntryId]
    weights: dict[str, int] | None


@dataclass
class SleeveLeg:
    sleeve_id: str
    action: str             # "entry" | "exit"
    entry_bar_index: int
    entry_dt: str
    exit_bar_index: int = -1
    exact: bool = False


@dataclass
class OrderLegs:
    seq: str
    legs: list[SleeveLeg]
    book_before: LegBook
    priced: bool = False


def _sign(value: int) -> int:
    return (value > 0) - (value < 0)


def signed_position(broker: Any) -> int:
    size = int(getattr(broker, "position_size", 0) or 0)
    if size <= 0:
        return 0
    return -size if getattr(broker, "position_side", None) == OrderSide.SHORT else size


def open_entry_id(broker: Any) -> EntryId | None:
    if int(getattr(broker, "position_size", 0) or 0) <= 0:
        return None
    return (int(getattr(broker, "entry_bar_index", 0) or 0),
            str(getattr(broker, "_entry_dt", "") or ""))


def integer_weights(plan: Any, real_ids: Iterable[str]) -> dict[str, int] | None:
    """Each real sleeve's plan contribution, or None if any is fractional."""
    if plan is None:
        return None
    ids = set(real_ids)
    out = {sid: 0 for sid in ids}
    for c in getattr(plan, "contributions", ()) or ():
        if c.sleeve_id not in ids:
            continue
        weight = float(c.effective_weight)
        whole = round(weight)
        if abs(weight - whole) > 1e-9:
            return None
        out[c.sleeve_id] = int(whole)
    return out


def snapshot(brokers: dict[str, Any], weights: dict[str, int] | None) -> LegBook:
    positions = {sid: signed_position(b) for sid, b in brokers.items()}
    entries = {}
    for sid, b in brokers.items():
        eid = open_entry_id(b)
        if eid is not None:
            entries[sid] = eid
    return LegBook(positions, entries, None if weights is None else dict(weights))


def _closed_trade(broker: Any, entry: EntryId | None, exit_bar_index: int | None = None):
    """The newest closed trade with this entry id (and exit bar, if given)."""
    if entry is None:
        return None
    for trade in reversed(list(getattr(broker, "trades", []) or [])):
        if (int(trade.entry_bar_index) == entry[0]
                and str(trade.entry_dt or "") == entry[1]
                and (exit_bar_index is None or int(trade.exit_bar_index) == exit_bar_index)):
            return trade
    return None


def _leg_values(book: LegBook, now: LegBook) -> tuple[dict[str, int], dict[str, int], bool]:
    """Contributions before and after: plan weights when both are known."""
    if book.weights is not None and now.weights is not None:
        return book.weights, now.weights, True
    return book.positions, now.positions, False


def plan_order_legs(
    brokers: dict[str, Any],
    book: LegBook,
    now: LegBook,
    *,
    current_net: int,
    target_net: int,
    plan_target: int,
) -> tuple[list[SleeveLeg], LegBook]:
    """Legs one accepted order moves, and the leg book after it.

    ``target_net`` is the order's target and ``plan_target`` the plan's.
    They differ only for the close half of a reversal. It leaves at 0 in
    the new book each sleeve that reversed, and each sleeve that opened
    from flat in the new direction (one sleeve exits while another enters
    the other way), so the open that follows is that sleeve's entry. Such
    an opening sleeve has not moved in the close half.
    """
    delta = int(target_net) - int(current_net)
    before, after, by_weight = _leg_values(book, now)
    closing_only = int(target_net) != int(plan_target)
    sids = sorted(set(before) | set(after))
    moved = [sid for sid in sids if before.get(sid, 0) != after.get(sid, 0)]

    # The book after this order: reversed and newly opened sleeves stay 0
    # until the open half.
    new_pos = dict(now.positions)
    new_entries = dict(now.entries)
    new_weights = None if now.weights is None else dict(now.weights)
    deferred: set[str] = set()
    if closing_only:
        for sid in sids:
            l0, l1 = before.get(sid, 0), after.get(sid, 0)
            flips = bool(l0 and l1 and _sign(l0) != _sign(l1))
            opens = bool(l1 and not l0 and _sign(l1) == _sign(plan_target))
            if flips or opens:
                new_pos[sid] = 0
                new_entries.pop(sid, None)
                if new_weights is not None:
                    new_weights[sid] = 0
            if opens:
                deferred.add(sid)
    moved = [sid for sid in moved if sid not in deferred]
    if new_weights is not None and sum(new_weights.values()) != int(target_net):
        new_weights = None
    after_book = LegBook(new_pos, new_entries, new_weights)
    if delta == 0:
        return [], after_book

    legs: list[SleeveLeg] = []
    for sid in moved:
        broker = brokers.get(sid)
        if broker is None:
            continue
        l0, l1 = before.get(sid, 0), after.get(sid, 0)
        flips = bool(l0 and l1 and _sign(l0) != _sign(l1))
        if l0 and (l1 == 0 or flips) and -_sign(l0) == _sign(delta):
            entry = book.entries.get(sid)
            trade = _closed_trade(broker, entry)
            if trade is not None and open_entry_id(broker) != entry:
                legs.append(SleeveLeg(sid, "exit", entry[0], entry[1],
                                      int(trade.exit_bar_index)))
        if (l1 and (l0 == 0 or flips) and not closing_only
                and _sign(l1) == _sign(delta)):
            entry = open_entry_id(broker)
            if entry is not None and signed_position(broker) * l1 > 0:
                legs.append(SleeveLeg(sid, "entry", entry[0], entry[1]))

    if len(moved) == 1 and len(legs) == 1:
        leg = legs[0]
        sid = moved[0]
        l0, l1 = before.get(sid, 0), after.get(sid, 0)
        pos0, pos1 = book.positions.get(sid, 0), now.positions.get(sid, 0)
        whole = (not by_weight) or (
            (leg.action == "exit" and l0 == pos0)
            or (leg.action == "entry" and l1 == pos1)
        )
        qty_ok = delta == (-l0 if leg.action == "exit" else l1)
        if by_weight:
            book_ok = after_book.weights is not None
        else:
            book_ok = sum(after_book.positions.values()) == int(target_net)
        book_ok = book_ok and sum(before.values()) == int(current_net)
        leg.exact = whole and qty_ok and book_ok
    return legs, after_book


def _open_matches(broker: Any, leg: SleeveLeg) -> bool:
    return open_entry_id(broker) == (leg.entry_bar_index, leg.entry_dt)


def stamp_seq(broker: Any, leg: SleeveLeg, seq: str) -> bool:
    """Write the order seq on the leg's trade, the per-bot way. First seq wins."""
    if leg.action == "entry":
        if _open_matches(broker, leg):
            return bool(broker.note_real_order_sent("entry", seq, leg.entry_bar_index))
        trade = _closed_trade(broker, (leg.entry_bar_index, leg.entry_dt))
        if trade is not None and not trade.entry_order_seq:
            trade.entry_order_seq = seq
            return True
        return False
    trade = _closed_trade(broker, (leg.entry_bar_index, leg.entry_dt), leg.exit_bar_index)
    if trade is None:
        return False
    trades = getattr(broker, "trades", [])
    if trades and trades[-1] is trade:
        return bool(broker.note_real_order_sent("exit", seq, leg.exit_bar_index))
    if trade.exit_order_seq:
        return False
    trade.exit_order_seq = seq
    return True


def clear_seq(broker: Any, leg: SleeveLeg, seq: str) -> bool:
    """Undo ``stamp_seq`` for an order that never filled."""
    if leg.action == "entry":
        if _open_matches(broker, leg) and broker.entry_order_seq == seq:
            broker.entry_order_seq = ""
            return True
        trade = _closed_trade(broker, (leg.entry_bar_index, leg.entry_dt))
        if trade is not None and trade.entry_order_seq == seq:
            trade.entry_order_seq = ""
            return True
        return False
    trade = _closed_trade(broker, (leg.entry_bar_index, leg.entry_dt), leg.exit_bar_index)
    if trade is not None and trade.exit_order_seq == seq:
        trade.exit_order_seq = ""
        return True
    return False


def apply_price(broker: Any, leg: SleeveLeg, seq: str, price: int, fill_dt: str) -> bool:
    """Write the deal price on the leg's trade. The first price wins."""
    price = int(price or 0)
    if price <= 0:
        return False
    if leg.action == "entry":
        if _open_matches(broker, leg):
            if broker.entry_order_seq not in ("", seq):
                return False
            if not broker.entry_order_seq:
                broker.note_real_order_sent("entry", seq, leg.entry_bar_index)
            return bool(broker.try_set_real_entry_price(price, leg.entry_bar_index, fill_dt))
        # The sim trade closed before this fill. It closed as paper because
        # no real entry price was known yet.
        trade = _closed_trade(broker, (leg.entry_bar_index, leg.entry_dt))
        if trade is None or trade.entry_order_seq not in ("", seq) or trade.real_entry_price:
            return False
        trade.entry_order_seq = seq
        trade.real_entry_price = price
        trade.real_entry_dt = fill_dt
        if getattr(broker, "trade_source", "") == "real":
            trade.source = "real"
        return True
    trade = _closed_trade(broker, (leg.entry_bar_index, leg.entry_dt), leg.exit_bar_index)
    if trade is None:
        return False
    trades = getattr(broker, "trades", [])
    if trades and trades[-1] is trade:
        return bool(broker.try_set_real_exit_price(
            price, leg.exit_bar_index, fill_dt, seq=seq))
    if trade.exit_order_seq != seq or trade.real_exit_price:
        return False
    trade.real_exit_price = price
    trade.real_exit_dt = fill_dt
    trade.real_exit_estimated = False
    return True


def apply_stop_ref(broker: Any, leg: SleeveLeg, seq: str, price: int) -> bool:
    """A shared order's deal price as the open entry leg's stop reference."""
    if leg.action != "entry" or not _open_matches(broker, leg):
        return False
    if broker.entry_order_seq != seq:
        return False
    return bool(broker.try_set_net_fill_price(int(price or 0), leg.entry_bar_index))
