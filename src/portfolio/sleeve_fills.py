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
  sleeves in one order). Integer ``real_lots`` are allocated at fill
  time from the actual broker-filled qty (#493): entries in
  ``portfolio.yaml`` sleeve order up to each sleeve's requested lots;
  exits first to sleeves that hold ``real_lots > 0``. Allocated legs
  get the deal price. Unallocated legs stay paper, with no seq left
  stamped. The first deal price is still the stop reference of each
  still-open entry leg (``net_fill_price``, #436 item 2), allocated
  or not, so live stops match master.

The sim trade an exit belongs to has always closed before the order is
sent, and a sim trade can also close before its own entry fill arrives.
A leg names its trade by the entry bar index and time, so a price lands
on that trade whether it is still open or already closed.

A same-side handoff (#555) sends no order: one real sleeve goes flat
and another opens the same side and qty on that bar. The transferred
lot keeps the closing sleeve's recorded real entry price in ledger-only
handoff fields, with the ``handoff`` marker. Live ``real_*`` prices and
the stop reference stay as on master. Anything that cannot be priced
that way writes nothing.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Iterable

from ..backtest.broker import OrderSide

# (entry_bar_index, entry_dt) of an open sim position.
EntryId = tuple[int, str]

# Persisted on the handoff sides. ``book.py`` matches it when the seq is empty.
HANDOFF_MARK = "handoff"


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
    lots: int = 1
    # Pre-exit real lots, snapshotted when the order is accepted so a
    # later partial fill cannot shrink the cap (#493).
    hold_lots: int | None = None


@dataclass
class OrderLegs:
    seq: str
    legs: list[SleeveLeg]
    book_before: LegBook
    priced: bool = False
    filled_qty: int = 0
    done: bool = False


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
    # Insertion order is portfolio.yaml sleeve order (the coordinator
    # builds the broker map from specs). Alphabetical sort would give a
    # capped lot to the wrong sleeve (#493).
    sids = list(before)
    for sid in after:
        if sid not in before:
            sids.append(sid)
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
                lots = abs(int(l0)) or abs(int(trade.qty or 1)) or 1
                legs.append(SleeveLeg(sid, "exit", entry[0], entry[1],
                                      int(trade.exit_bar_index), lots=lots))
        if (l1 and (l0 == 0 or flips) and not closing_only
                and _sign(l1) == _sign(delta)):
            entry = open_entry_id(broker)
            if entry is not None and signed_position(broker) * l1 > 0:
                lots = abs(int(l1)) or abs(signed_position(broker)) or 1
                legs.append(SleeveLeg(sid, "entry", entry[0], entry[1], lots=lots))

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


def moves_between(brokers: dict[str, Any], before: LegBook, now: LegBook) -> list[dict[str, Any]]:
    """Sleeve exits, then entries, between two leg books. Reads only.

    Keyed by entry id, so an exit and a re-entry between two books are two
    rows. ``price`` is the sleeve's simulated fill, 0 when not found.
    ``booked`` is the ledger price of a same-side handoff (#555), else 0.
    """
    was, holds, _ = _leg_values(before, now)
    exits: list[dict[str, Any]] = []
    entries: list[dict[str, Any]] = []
    for sid, broker in brokers.items():
        old, new = before.entries.get(sid), now.entries.get(sid)
        if old == new:
            continue
        l0, l1 = int(was.get(sid, 0)), int(holds.get(sid, 0))
        if old is not None and l0:
            trade = _closed_trade(broker, old)
            exits.append({
                "sleeve": sid, "action": "exit",
                "side": "SELL" if l0 > 0 else "BUY", "qty": abs(l0),
                "price": int(getattr(trade, "exit_price", 0) or 0),
                "booked": int(getattr(trade, "exit_handoff_price", 0) or 0),
            })
        if new is not None and l1:
            entries.append({
                "sleeve": sid, "action": "entry",
                "side": "BUY" if l1 > 0 else "SELL", "qty": abs(l1),
                "price": int(getattr(broker, "entry_price", 0) or 0),
                "booked": int(getattr(broker, "entry_handoff_price", 0) or 0),
            })
    return exits + entries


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
    # Seq may already be cleared on a capped-out paper leg; the stop
    # reference is not P&L proof and must still match master.
    if broker.entry_order_seq not in ("", seq):
        return False
    return bool(broker.try_set_net_fill_price(int(price or 0), leg.entry_bar_index))


def _trade_real_lots(trade: Any) -> int | None:
    lots = getattr(trade, "real_lots", None)
    if lots is None:
        return None
    try:
        return int(lots)
    except (TypeError, ValueError):
        return None


def holder_real_lots(broker: Any, leg: SleeveLeg) -> int:
    """Lots this sleeve currently holds as real. Legacy missing field → qty."""
    if leg.action == "exit":
        trade = _closed_trade(broker, (leg.entry_bar_index, leg.entry_dt),
                              leg.exit_bar_index)
        if trade is not None:
            lots = _trade_real_lots(trade)
            if lots is None:
                return max(0, int(getattr(trade, "qty", 0) or 0) or 1)
            return max(0, lots)
    lots = getattr(broker, "real_lots", None)
    if lots is None:
        size = int(getattr(broker, "position_size", 0) or 0)
        return size if size > 0 else max(0, int(leg.lots or 1))
    return max(0, int(lots))


def allocate_real_lots(
    legs: list[SleeveLeg],
    filled_qty: int,
    brokers: dict[str, Any],
    sleeve_order: list[str],
) -> dict[int, int]:
    """``id(leg) → allocated lots``. Sum is ``filled_qty`` when requests cover it.

    Entries walk ``sleeve_order`` and fill each sleeve up to ``leg.lots``.
    Exits give lots first to sleeves whose ``holder_real_lots`` is > 0,
    still capped at ``filled_qty``; leftover filled qty stays unallocated.
    """
    remaining = max(0, int(filled_qty or 0))
    out = {id(leg): 0 for leg in legs}
    by_sid: dict[str, list[SleeveLeg]] = {}
    for leg in legs:
        by_sid.setdefault(leg.sleeve_id, []).append(leg)
    order = [sid for sid in sleeve_order if sid in by_sid]
    for sid in by_sid:
        if sid not in order:
            order.append(sid)

    exit_legs = [leg for sid in order for leg in by_sid[sid] if leg.action == "exit"]
    entry_legs = [leg for sid in order for leg in by_sid[sid] if leg.action == "entry"]

    for leg in exit_legs:
        if remaining <= 0:
            break
        if leg.hold_lots is not None:
            hold = max(0, int(leg.hold_lots))
        else:
            broker = brokers.get(leg.sleeve_id)
            hold = holder_real_lots(broker, leg) if broker is not None else 0
        take = min(remaining, hold, max(0, int(leg.lots or 0) or hold))
        out[id(leg)] = take
        remaining -= take

    # Leftover filled qty after exits goes to same-order entries
    # (exit + opposite entry without crossing flat).
    for leg in entry_legs:
        if remaining <= 0:
            break
        want = max(0, int(leg.lots or 0) or 1)
        take = min(remaining, want)
        out[id(leg)] = take
        remaining -= take
    return out


def stamp_real_lots(broker: Any, leg: SleeveLeg, lots: int) -> None:
    """Write allocated ``real_lots`` on the open position or the closed trade."""
    lots = max(0, int(lots or 0))
    if leg.action == "entry" and _open_matches(broker, leg):
        broker.real_lots = lots
        return
    trade = _closed_trade(
        broker, (leg.entry_bar_index, leg.entry_dt),
        leg.exit_bar_index if leg.action == "exit" else None)
    if trade is not None:
        trade.real_lots = lots
        if lots > 0:
            trade.source = "real"
        elif lots == 0:
            trade.source = "paper"


def mark_unallocated_paper(broker: Any, leg: SleeveLeg, seq: str) -> None:
    """Capped-out leg: paper, 0 real lots, no leftover seq (#493)."""
    stamp_real_lots(broker, leg, 0)
    clear_seq(broker, leg, seq)
    if leg.action == "entry" and _open_matches(broker, leg):
        broker.real_lots = 0
        broker.real_entry_price = 0
        broker.real_entry_dt = ""
        return
    trade = _closed_trade(
        broker, (leg.entry_bar_index, leg.entry_dt),
        leg.exit_bar_index if leg.action == "exit" else None)
    if trade is None:
        return
    trade.real_lots = 0
    trade.source = "paper"
    if leg.action == "entry":
        trade.entry_order_seq = ""
        trade.real_entry_price = 0
        trade.real_entry_dt = ""
    else:
        trade.exit_order_seq = ""
        trade.real_exit_price = 0
        trade.real_exit_dt = ""


def handoff_marked(value) -> bool:
    """True when ``value`` is the persisted same-side handoff marker."""
    return str(value or "").strip() == HANDOFF_MARK


def detect_same_side_handoff(
    book: LegBook, brokers: dict[str, Any],
) -> tuple[str, str, EntryId, int] | None:
    """``(closer, opener, closer entry, qty)`` for one unambiguous handoff.

    Books only when exactly one real sleeve goes from a position to flat
    and exactly one other real sleeve goes from flat to a position, on
    the same side and the same qty, and every other real sleeve is
    unchanged. A size change that is not flat-to-position, two closers
    or two openers, a qty mismatch, or an opposite-side move returns
    None: the handed-off qty cannot be priced from one recorded cost.
    """
    closers: list[tuple[str, int]] = []
    openers: list[tuple[str, int]] = []
    sids = list(book.positions)
    for sid in brokers:
        if sid not in book.positions:
            sids.append(sid)
    for sid in sids:
        before = int(book.positions.get(sid, 0) or 0)
        broker = brokers.get(sid)
        after = signed_position(broker) if broker is not None else 0
        if before == after:
            continue
        if before != 0 and after == 0:
            closers.append((sid, before))
        elif before == 0 and after != 0:
            openers.append((sid, after))
        else:
            return None
    if len(closers) != 1 or len(openers) != 1:
        return None
    closer_id, closer_pos = closers[0]
    opener_id, opener_pos = openers[0]
    if _sign(closer_pos) != _sign(opener_pos):
        return None
    qty = abs(int(closer_pos))
    if qty <= 0 or qty != abs(int(opener_pos)):
        return None
    entry = book.entries.get(closer_id)
    if entry is None:
        return None
    return closer_id, opener_id, entry, qty


def apply_same_side_handoff(
    closer: Any,
    opener: Any,
    entry: EntryId,
    qty: int,
    fill_dt: str,
) -> int:
    """Record the closer's real entry as both ledger handoff prices.

    Returns the price written, or 0 when nothing was written. Does not
    touch ``real_entry_price``, ``real_exit_price``, ``net_fill_price``,
    ``pending_real_exit_price``, ``real_lots``, or source. Never guesses:
    a missing recorded real price, a qty the closer's trade does not
    hold as real, or a side that already has a seq or a marker leaves
    both sleeves unchanged.
    """
    qty = int(qty or 0)
    if qty <= 0 or closer is None or opener is None:
        return 0
    trade = _closed_trade(closer, entry)
    if trade is None or open_entry_id(closer) == entry:
        return 0
    price = int(getattr(trade, "real_entry_price", 0) or 0)
    if price <= 0:
        return 0
    if int(getattr(trade, "qty", 0) or 0) != qty:
        return 0
    lots = _trade_real_lots(trade)
    if lots is not None and lots != qty:
        return 0
    if str(getattr(trade, "exit_order_seq", "") or "").strip():
        return 0
    if handoff_marked(getattr(trade, "exit_handoff", "")):
        return 0
    if int(getattr(trade, "exit_handoff_price", 0) or 0) != 0:
        return 0
    if signed_position(opener) == 0 or abs(signed_position(opener)) != qty:
        return 0
    if str(getattr(opener, "entry_order_seq", "") or "").strip():
        return 0
    if handoff_marked(getattr(opener, "entry_handoff", "")):
        return 0
    if int(getattr(opener, "entry_handoff_price", 0) or 0) != 0:
        return 0
    trade.exit_handoff = HANDOFF_MARK
    trade.exit_handoff_price = price
    opener.entry_handoff = HANDOFF_MARK
    opener.entry_handoff_price = price
    return price
