"""Simulated broker for backtesting: order matching, position tracking, trade recording."""

from __future__ import annotations

import logging
from dataclasses import dataclass, field
from enum import Enum

logger = logging.getLogger(__name__)


class OrderSide(Enum):
    LONG = "LONG"
    SHORT = "SHORT"


# Round-trip commission and slippage, TWD per lot. unsourced; owner sets.
TMF_COMMISSION_RT: int = 16
TMF_SLIPPAGE_RT: int = 36
MTX_COMMISSION_RT: int = 40
MTX_SLIPPAGE_RT: int = 90
TX_COMMISSION_RT: int = 90
TX_SLIPPAGE_RT: int = 160

# Transaction tax is 0.002% of notional per side, in whole TWD.
_TAX_NUMERATOR = 2
_TAX_DENOMINATOR = 100_000

VALID_AMBIGUOUS_BAR_POLICIES: tuple[str, ...] = ("limit_first", "stop_first")


def round_half_up(value) -> int:
    """Round a non-negative amount half away from zero to whole TWD."""
    if isinstance(value, bool) or value is None:
        return 0
    if isinstance(value, int):
        return value if value > 0 else 0
    try:
        from decimal import Decimal, ROUND_HALF_UP
        dec = Decimal(str(value))
    except Exception:
        return 0
    if not dec.is_finite() or dec <= 0:
        return 0
    return int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def tax_side(price, point_value) -> int:
    """``round_half_up(price × point_value × 0.00002)`` in TWD.

    Integer arithmetic (``price * point_value * 2 / 100000``, half up)
    so the tax does not depend on binary float rounding.
    """
    if isinstance(price, bool) or isinstance(point_value, bool):
        return 0
    try:
        px = int(price)
        pv = int(point_value)
    except (TypeError, ValueError):
        return 0
    if px <= 0 or pv <= 0:
        return 0
    numer = px * pv * _TAX_NUMERATOR
    return (numer + _TAX_DENOMINATOR // 2) // _TAX_DENOMINATOR


def commission_slippage_rt(point_value) -> tuple[int, int]:
    """``(commission_rt, slippage_rt)`` for one lot.

    ``pv <= 0`` is ``(0, 0)``. ``pv <= 10`` is TMF, ``pv <= 50`` is MTX,
    and anything above that is TX.
    """
    try:
        pv = float(point_value or 0.0)
    except (TypeError, ValueError):
        return (0, 0)
    if isinstance(point_value, bool) or pv <= 0.0:
        return (0, 0)
    if pv <= 10.0:
        return (TMF_COMMISSION_RT, TMF_SLIPPAGE_RT)
    if pv <= 50.0:
        return (MTX_COMMISSION_RT, MTX_SLIPPAGE_RT)
    return (TX_COMMISSION_RT, TX_SLIPPAGE_RT)


def round_trip_cost(entry_price, exit_price, point_value, qty: int = 1) -> int:
    """Tax on each side plus commission and slippage, times ``qty`` lots."""
    try:
        lots = int(qty)
    except (TypeError, ValueError):
        return 0
    if isinstance(qty, bool) or lots <= 0:
        return 0
    commission, slippage = commission_slippage_rt(point_value)
    per_lot = (tax_side(entry_price, point_value)
               + tax_side(exit_price, point_value)
               + commission + slippage)
    return per_lot * lots


def _opt_lots(value) -> int | None:
    """Persisted ``real_lots``: None when absent/invalid, else the integer."""
    if value is None or isinstance(value, bool):
        return None
    try:
        return int(value)
    except (TypeError, ValueError):
        return None


def _opt_price(value) -> int | None:
    """Coerce a persisted price to a positive int, or None if absent/invalid."""
    if value is None or isinstance(value, bool):
        return None
    try:
        price = int(round(float(value)))
    except (TypeError, ValueError):
        return None
    return price if price > 0 else None


def _orders_from_dicts(raw) -> list:
    """Rebuild exit orders from a session list. Junk rows are skipped."""
    if not isinstance(raw, list):
        return []
    orders = []
    for item in raw:
        if not isinstance(item, dict):
            continue
        side_raw = item.get("side")
        try:
            side = OrderSide(side_raw) if side_raw else OrderSide.LONG
        except ValueError:
            side = OrderSide.LONG
        try:
            qty = int(item.get("qty") or 0)
        except (TypeError, ValueError):
            qty = 0
        orders.append(Order(
            tag=str(item.get("tag") or ""),
            side=side,
            qty=qty,
            limit=_opt_price(item.get("limit")),
            stop=_opt_price(item.get("stop")),
            from_entry=str(item.get("from_entry") or ""),
        ))
    return orders


def _mode_to_source(mode: str) -> str:
    """Map a trading mode to a trade source tag."""
    if mode in ("semi_auto", "auto"):
        return "real"
    if mode == "paper":
        return "paper"
    return "backtest"


@dataclass
class Order:
    tag: str
    side: OrderSide
    qty: int = 1
    limit: int | float | None = None
    stop: int | float | None = None
    from_entry: str = ""


@dataclass
class Trade:
    tag: str
    side: OrderSide
    qty: int
    entry_price: int
    exit_price: int
    entry_bar_index: int
    exit_bar_index: int
    pnl: int = 0
    exit_tag: str = ""
    entry_dt: str = ""   # ISO format datetime string
    exit_dt: str = ""    # ISO format datetime string
    # Real-order fill data (issue #45). Populated only in auto/semi_auto
    # mode when the real broker confirms a fill. 0 / "" mean "not filled /
    # paper mode / fill race dropped". See SimulatedBroker.real_entry_price.
    real_entry_price: int = 0
    real_entry_dt: str = ""
    real_exit_price: int = 0    # from OnNewData deal rows (issue #92)
    real_exit_dt: str = ""
    # Issue #218: the exit retry ended without a broker fill. The sim
    # exit price is kept and real_exit_price stays 0. The dashboard
    # shows "est." next to the real P&L.
    real_exit_estimated: bool = False
    source: str = ""            # "backtest", "paper", or "real"
    # Broker-filled lots allocated to this sleeve (#493). None = legacy
    # row written before the field existed; 0 = this leg stayed paper.
    real_lots: int | None = None
    # SendFutureOrderCLR seq no of the real order sent for each leg, stamped
    # when the broker accepted the order (REAL ORDER OK). "" = no real order
    # was sent for that leg. Unlike ``source`` this does not wait for a fill
    # confirmation, so a real order whose confirm was lost is still provable
    # from the trade alone.
    entry_order_seq: str = ""
    exit_order_seq: str = ""
    # Same-side sleeve handoff (#555): "handoff" when that side passed the
    # open broker lot with no order. Empty otherwise. The ledger matches
    # this marker when the seq is empty; a guessed price is never used.
    entry_handoff: str = ""
    exit_handoff: str = ""
    # Ledger-only handoff prices (#555 option B). Not read by
    # effective_entry_price(), stops, the guard, or any order path.
    entry_handoff_price: int = 0
    exit_handoff_price: int = 0
    # True when the position was opened by a build that stamps the seqs, so
    # an empty seq really means "no real order". False on trades restored
    # from older session files: there an empty seq says nothing and the
    # dashboard keeps its legacy price rule (#258 review P2).
    seq_tracked: bool = False
    # Display name of the strategy whose signal OPENED this trade. In
    # regime mode one bot's restored history spans several strategies
    # (manual redeploys on regime switches), so per-trade attribution
    # can't be derived from the session-level strategy name.
    strategy: str = ""
    # Tax + commission + slippage deducted from pnl (TWD). 0 when cost is off.
    cost: int = 0


class BrokerContext:
    """Strategy-facing API that mirrors TradingView's strategy.entry()/exit().

    Strategies call entry() and exit() here; actual order matching
    is done by SimulatedBroker after on_bar() returns.
    """

    def __init__(self, broker: SimulatedBroker):
        self._broker = broker

    @property
    def position_size(self) -> int:
        return self._broker.position_size

    @property
    def trades(self) -> list:
        """Read-only access to completed trades (for loss counting, etc.)."""
        return list(self._broker.trades)

    @property
    def entry_price(self) -> int:
        """Simulated entry price of the current open position (0 if flat).

        The exact value depends on the broker's fill_mode:

        - ``on_close`` backtest: signal bar's close (the price the strategy
          decided at; process_orders_on_close=true semantics).
        - ``next_open`` backtest: the FILL bar's open — i.e. the bar AFTER
          the signal bar. Under this mode the signal-bar close is NOT the
          entry price, so any caching of ``bar.close`` at signal time as
          a proxy will be off by one bar of price movement.
        - live mode: a transient placeholder until the real exchange fill
          confirms, then overwritten by ``try_set_real_entry_price``.

        For stop-loss calculations always prefer :meth:`effective_entry_price`
        so the stop tracks the REAL fill price when available and the fill
        bar's open otherwise. Read it from within the ``if position_size > 0``
        branch, one bar after you queued the entry — by then the fill has
        happened and ``entry_price`` reflects the actual fill price.
        """
        return self._broker.entry_price

    @property
    def real_entry_price(self) -> int:
        """Real broker-confirmed entry price (0 if paper/unconfirmed).

        Populated only in auto/semi_auto mode when OpenInterest
        reports the position avg_cost. Use :meth:`effective_entry_price`
        instead of reading this directly — it handles the fallback
        to simulated entry price cleanly.
        """
        return self._broker.real_entry_price

    def effective_entry_price(self) -> int:
        """Best-available stop reference: real if confirmed, else simulated.

        Use this in strategies for entry-relative stop calculations::

            def on_bar(self, bar, data_store, broker):
                if broker.position_size > 0:
                    stop = broker.effective_entry_price() - 50
                    broker.exit("exit", "Long", stop=stop)

        In paper mode, during the pre-confirmation window, or if the
        fill confirmation never arrives, this falls back to the
        simulated ``entry_price`` — so the call is safe in all modes.
        """
        return self._broker.effective_entry_price()

    def entry(self, tag: str, side: OrderSide, qty: int = 1) -> None:
        self._broker.queue_entry(Order(tag=tag, side=side, qty=qty))

    def exit(
        self,
        tag: str,
        from_entry: str,
        limit: int | None = None,
        stop: int | None = None,
    ) -> None:
        self._broker.queue_exit(Order(
            tag=tag, side=OrderSide.LONG, qty=0,
            limit=limit, stop=stop,
            from_entry=from_entry,
        ))

    def close(self, from_entry: str, tag: str = "close") -> None:
        """Market-close the position from the given entry. Fills at current bar's close.

        Use this instead of exit() when you want an immediate close without
        setting limit/stop prices (like TradingView's strategy.close()).
        """
        self._broker.queue_market_close(tag, from_entry)


class SimulatedBroker:
    """Order matching engine used by both backtest and live-runner.

    The ``fill_mode`` ctor arg means different things in the two contexts:

    ``"on_close"`` (default)
        BACKTEST: TradingView process_orders_on_close=true semantics.
            Bar N: strategy queues entry -> entry fills at bar N's close.
            Bar N+1 onward: exits checked against each bar's OHLC.
            Minimum trade lifetime: 1 bar. Same-bar enter+exit NOT possible.
            Legacy mode; tests pin behavior here via the default.

        LIVE: NOT a fill model — a synchronous placeholder mechanism.
            on_bar_close creates the simulated position immediately at the
            bar's close price, giving the rest of the system consistent
            state (position_size, entry_bar_index, entry_tag) the moment
            the strategy decides. ~50ms later the real Capital API fill
            confirms via OpenInterest and try_set_real_entry_price
            overwrites the placeholder with the actual exchange fill price
            (see issue #45 and effective_entry_price).

            next_open would break this: the simulated position wouldn't
            exist until the next bar arrives (up to 4 hours later for H4),
            so try_set_real_entry_price would be rejected by the
            position_size==0 guard and the real fill price would never be
            recorded. Live therefore stays on on_close regardless of
            whether TradingView parity is the goal.

    ``"next_open"`` (BACKTEST only)
        TradingView process_orders_on_close=false semantics. Bar N: strategy
        queues entry. Bar N+1: entry fills at bar N+1's OPEN, then check_exits
        runs against bar N+1's OHLC — so a TP/SL hit on bar N+1 closes the
        trade on the same bar it opened (same-bar enter+exit). entry_price
        reflects the fill bar's open, not the signal bar's close. Used by
        BacktestEngine when the GUI runs a backtest.

        Do NOT use in live: see the on_close/LIVE note above.

    Common semantics (both modes):
    - Ambiguous bar (both SL and TP hit): ``limit_first`` (default) uses
      the open (at or through the stop fills the stop, otherwise the
      limit). ``stop_first`` fills the stop unless the open gapped
      through the limit.
    - End of data: force-close any open position at last bar's close
    - ``broker.close()`` market-on-close exits always fill at the current bar's
      close (a market-on-close order is close-fill by definition)
    - Unknown fill_mode values degrade to close-fill (on_bar_close fills
      entries whenever fill_mode != "next_open"), so a typo can't silently
      drop all entry fills.
    """

    def __init__(
        self,
        point_value: int = 1,
        fill_mode: str = "on_close",
        cost_enabled: bool = False,
        ambiguous_bar_policy: str = "limit_first",
    ):
        if ambiguous_bar_policy not in VALID_AMBIGUOUS_BAR_POLICIES:
            raise ValueError(
                f"ambiguous_bar_policy must be one of {VALID_AMBIGUOUS_BAR_POLICIES}, "
                f"got {ambiguous_bar_policy!r}"
            )
        self.fill_mode = fill_mode
        self.point_value = point_value
        self.cost_enabled: bool = bool(cost_enabled)
        self.ambiguous_bar_policy: str = ambiguous_bar_policy
        self.position_size: int = 0
        self.position_side: OrderSide | None = None
        self.entry_price: int = 0
        self.entry_tag: str = ""
        self.entry_bar_index: int = 0
        self._entry_dt: str = ""
        self._current_bar_dt: str = ""
        # Real-fill tracking for the CURRENT open position (issue #45).
        # Set by the GUI's _on_fill_confirmed when the real broker confirms
        # an entry fill. 0 means "not confirmed yet / paper mode / no real
        # order". Copied into Trade.real_entry_price on close, then reset.
        self.real_entry_price: int = 0
        self.real_entry_dt: str = ""
        # Deal price of a shared portfolio net order that carried this
        # open entry (#436 item 2). Stop reference only, never P&L.
        self.net_fill_price: int = 0
        # Broker-filled lots on the open position (#493). None = not yet
        # allocated / legacy restore; 0 = capped out, this sleeve is paper.
        self.real_lots: int | None = None

        self.trades: list[Trade] = []
        self.equity_curve: list[int] = []
        self._cumulative_pnl: int = 0

        self._pending_entries: list[Order] = []
        self._pending_exits: list[Order] = []
        self._pending_market_closes: list[tuple[str, str]] = []  # (tag, from_entry)
        self._bar_index: int = 0
        self._exit_bar_index: int = -1  # last bar an exit filled on

        # Trade source tag stamped on every Trade created by this broker.
        # Set by the caller (LiveRunner / BacktestEngine) after construction.
        self.trade_source: str = ""

        # Strategy attribution. strategy_label is the CURRENTLY deployed
        # strategy (set by LiveRunner / BacktestEngine, like trade_source);
        # entry_strategy is snapshotted from it when a position opens so a
        # strategy switch mid-position can't mislabel the open trade.
        self.strategy_label: str = ""
        self.entry_strategy: str = ""
        # Seq no of the real entry order for the open position (see
        # Trade.entry_order_seq); snapshotted into the Trade on close.
        self.entry_order_seq: str = ""
        # Handoff marker for the open position's entry (#555). Copied onto
        # the Trade at close, then cleared.
        self.entry_handoff: str = ""
        self.entry_handoff_price: int = 0
        # Whether the open position was opened by this (seq-stamping) code;
        # False for a position restored from an older session file.
        self.entry_seq_tracked: bool = False
        # Seq of a real EXIT the stop-close or manual-flatten path sent
        # for the still-open position, before the sim force-close.
        # note_real_order_sent parks it here only when open_position=True.
        # A fill for this seq is held in pending_real_exit_price (None
        # until one arrives) and both are copied onto the Trade at close.
        # A same-bar re-entry does not use this slot.
        self.pending_exit_order_seq: str = ""
        self.pending_real_exit_price: int | None = None
        self.pending_real_exit_dt: str = ""
        # Seqs already logged as an unattributed exit fill. One warning each.
        self._unattributed_exit_warned: set[str] = set()

        # Last exit metadata — read by live_runner to determine real order type
        self.last_exit_type: str = ""  # "limit", "stop", "close", "force_close"
        self.last_exit_limit: int | None = None  # strategy's original limit price

    @property
    def context(self) -> BrokerContext:
        return BrokerContext(self)

    def queue_entry(self, order: Order) -> None:
        self._pending_entries.append(order)

    def queue_exit(self, order: Order) -> None:
        # Replace existing exit with same from_entry (TradingView semantics)
        self._pending_exits = [
            o for o in self._pending_exits if o.from_entry != order.from_entry
        ]
        # Auto-round float prices to int (TAIFEX prices are integers).
        # AI-generated strategies sometimes pass raw float calculations
        # like limit=35307.30 which should be 35307.
        if order.limit is not None:
            order.limit = int(round(order.limit))
        if order.stop is not None:
            order.stop = int(round(order.stop))
        self._pending_exits.append(order)

    def queue_market_close(self, tag: str, from_entry: str) -> None:
        """Queue a market close — fills at current bar's close."""
        self._pending_market_closes.append((tag, from_entry))

    def on_bar_open(self, bar_index: int, open_: int, bar_dt: str = "") -> None:
        """Fill pending entry orders at this bar's open (next_open mode only).

        In ``fill_mode="next_open"`` the engine calls this at the START of
        each bar, BEFORE check_exits, so a position opened at this bar's
        open can be closed intra-bar via TP/SL on the same bar — enabling
        same-bar entry+exit, matching TradingView strategy.entry() default.

        In ``fill_mode="on_close"`` this is a no-op; entries are filled by
        on_bar_close at the signal bar's close instead.
        """
        self._bar_index = bar_index
        self._current_bar_dt = bar_dt
        if self.fill_mode == "next_open":
            self._fill_pending_entries(bar_index, open_, bar_dt)

    def on_bar_close(self, bar_index: int, close: int, bar_dt: str = "",
                     entry_fill_price: int | None = None) -> None:
        """Process pending market closes and (in on_close mode) entry orders.

        Market closes ALWAYS fill at this bar's close in both modes —
        ``broker.close()`` is a market-on-close order by definition.
        ``entry_fill_price`` never affects market closes.

        In ``fill_mode="on_close"`` this also fills pending entries at
        the bar's close (legacy semantics; same-bar re-entry supported:
        exit fills intra-bar at TP/SL, entry fills at bar close).
        ``entry_fill_price`` (when truthy) overrides the entry fill price
        only — LiveRunner passes the NEXT bar's open here so the live
        placeholder fill matches backtest ``next_open`` semantics instead
        of the signal bar's close, which at a session boundary can be
        75+ minutes stale (day close 44,930 vs night open 44,774).

        In ``fill_mode="next_open"`` entries are NOT filled here; the
        engine calls on_bar_open(bar_index+1, ...) on the next bar to
        fill them at the next bar's open instead.
        """
        self._bar_index = bar_index
        self._current_bar_dt = bar_dt

        # Process market closes first (fills at this bar's close — both modes)
        for tag, from_entry in self._pending_market_closes:
            if self.position_size > 0 and self.entry_tag == from_entry:
                self.last_exit_type = "close"
                self.last_exit_limit = None
                self._close_position(tag, close, bar_index)
                break
        self._pending_market_closes.clear()

        # Legacy close-fill: fill pending entries at this bar's close.
        # Written as `!= "next_open"` (not `== "on_close"`) so an unknown
        # fill_mode value safely degrades to close-fill instead of silently
        # dropping all entries — the only branch that opts OUT of filling
        # here is the explicit next_open mode.
        if self.fill_mode != "next_open":
            fill = entry_fill_price if entry_fill_price else close
            self._fill_pending_entries(bar_index, fill, bar_dt)

    def _fill_pending_entries(self, bar_index: int, price: int, bar_dt: str) -> None:
        """Fill all pending entry orders at the given price.

        Shared by on_bar_open (next_open mode) and on_bar_close (on_close
        mode). Only the first pending entry takes effect when flat — once
        a position is open, subsequent pending entries are dropped (matches
        TradingView's pyramiding=1 default).
        """
        for order in self._pending_entries:
            if self.position_size == 0:
                self.position_size = order.qty
                self.position_side = order.side
                self.entry_price = price
                self.entry_tag = order.tag
                self.entry_bar_index = bar_index
                self._entry_dt = bar_dt
                self.entry_strategy = self.strategy_label
                # Clear stale exit metadata from previous trade
                self.last_exit_type = ""
                self.last_exit_limit = None
                # Belt-and-braces reset of real-fill state for the new
                # position. Normally _close_position already cleared these
                # when the previous trade closed, but a late OpenInterest
                # callback for the previous trade could have slipped past
                # the _on_fill_confirmed guard and planted a stale value.
                # Clearing here guarantees the new trade starts clean
                # (issue #45 late-arrival race).
                self.real_entry_price = 0
                self.real_entry_dt = ""
                self.net_fill_price = 0
                self.real_lots = None
                self.entry_order_seq = ""
                self.entry_handoff = ""
                self.entry_handoff_price = 0
                self.entry_seq_tracked = True
                self.pending_exit_order_seq = ""
        self._pending_entries.clear()

    def check_exits(self, bar_index: int, open_: int, high: int, low: int, close: int, bar_dt: str = "") -> None:
        """Check pending exit orders against this bar's OHLC."""
        self._bar_index = bar_index
        self._current_bar_dt = bar_dt
        if self.position_size == 0 or not self._pending_exits:
            return

        for order in self._pending_exits:
            if self.position_size == 0:
                break

            limit = order.limit
            stop = order.stop

            if limit is None and stop is None:
                continue

            fill_price = self._resolve_exit(
                open_, high, low, limit, stop, self.position_side,
            )
            if fill_price is not None:
                # Determine if this was a limit (TP) or stop (SL) fill
                if limit is not None and stop is None:
                    self.last_exit_type = "limit"
                elif stop is not None and limit is None:
                    self.last_exit_type = "stop"
                else:
                    # Both set — check which side the fill is on
                    if self.position_side == OrderSide.LONG:
                        self.last_exit_type = "stop" if fill_price <= stop else "limit"
                    else:
                        self.last_exit_type = "stop" if fill_price >= stop else "limit"
                self.last_exit_limit = int(limit) if limit is not None else None
                self._close_position(order.tag, fill_price, bar_index)
                break

    def _resolve_exit(
        self,
        open_: int,
        high: int,
        low: int,
        limit: int | None,
        stop: int | None,
        side: OrderSide | None,
    ) -> int | None:
        """Determine if and at what price an exit fills on this bar.

        For LONG positions:
          - limit (take profit) fills at limit if high >= limit; at open if open >= limit (gap up)
          - stop (stop loss) fills at stop if low <= stop; at open if open <= stop (gap down)
        For ambiguous bars (both hit), use open to disambiguate:
          - if open <= stop: stop fills first (gap down)
          - else: limit fills first
        """
        if side == OrderSide.LONG:
            limit_hit = limit is not None and high >= limit
            stop_hit = stop is not None and low <= stop
            stop_fill = min(open_, stop) if (stop_hit and stop is not None and open_ <= stop) else stop
            limit_fill = max(open_, limit) if (limit_hit and limit is not None and open_ >= limit) else limit
        else:  # SHORT
            limit_hit = limit is not None and low <= limit
            stop_hit = stop is not None and high >= stop
            stop_fill = max(open_, stop) if (stop_hit and stop is not None and open_ >= stop) else stop
            limit_fill = min(open_, limit) if (limit_hit and limit is not None and open_ <= limit) else limit

        if limit_hit and stop_hit:
            if self.ambiguous_bar_policy == "stop_first":
                # Conservative: assume stop fills before limit on ambiguous bars,
                # unless the bar gapped directly to/past the limit at the open.
                if side == OrderSide.LONG:
                    return limit_fill if (open_ >= limit and open_ > stop) else stop_fill
                else:
                    return limit_fill if (open_ <= limit and open_ < stop) else stop_fill
            if side == OrderSide.LONG:
                return stop_fill if open_ <= stop else limit_fill
            else:
                return stop_fill if open_ >= stop else limit_fill
        elif stop_hit:
            return stop_fill
        elif limit_hit:
            return limit_fill
        return None

    def _close_position(self, tag: str, exit_price: int | float, bar_index: int) -> None:
        exit_price = int(round(exit_price))  # TAIFEX prices are integers
        if self.position_side == OrderSide.LONG:
            gross_pnl = (exit_price - self.entry_price) * self.position_size * self.point_value
        else:
            gross_pnl = (self.entry_price - exit_price) * self.position_size * self.point_value

        if self.cost_enabled:
            cost = round_trip_cost(
                self.entry_price, exit_price, self.point_value, self.position_size)
            pnl = gross_pnl - cost
        else:
            cost = 0
            pnl = gross_pnl

        # "real" means the trade was ACTUALLY EXECUTED at the broker, not
        # merely "the bot was in semi_auto/auto mode". In semi_auto the
        # order-confirm dialog can be declined or time out, and in auto an
        # order can fail — the simulated trade still closes, but it never
        # touched the real account. No confirmed real entry fill → paper.
        source = self.trade_source
        if self.real_lots == 0:
            source = "paper"
        elif source == "real" and self.real_entry_price == 0:
            source = "paper"

        trade = Trade(
            tag=self.entry_tag,
            side=self.position_side,
            qty=self.position_size,
            entry_price=self.entry_price,
            exit_price=exit_price,
            entry_bar_index=self.entry_bar_index,
            exit_bar_index=bar_index,
            pnl=pnl,
            exit_tag=tag,
            entry_dt=self._entry_dt,
            exit_dt=self._current_bar_dt,
            # Snapshot the real-fill state for this position before reset.
            # In paper mode or if the real fill never confirmed, these are
            # 0/"" and the Trades tab will render them as "--".
            real_entry_price=self.real_entry_price,
            real_entry_dt=self.real_entry_dt,
            real_exit_price=int(self.pending_real_exit_price or 0),
            real_exit_dt=(self.pending_real_exit_dt
                          if self.pending_real_exit_price else ""),
            # A price stored for the parked seq is the broker fill, not
            # an estimate. No price yet stays unestimated.
            real_exit_estimated=False,
            source=source,
            strategy=self.entry_strategy,
            entry_order_seq=self.entry_order_seq,
            exit_order_seq=self.pending_exit_order_seq,
            entry_handoff=self.entry_handoff,
            exit_handoff="",
            entry_handoff_price=int(self.entry_handoff_price or 0),
            exit_handoff_price=0,
            seq_tracked=self.entry_seq_tracked,
            cost=cost,
            real_lots=self.real_lots,
        )
        self.trades.append(trade)
        self._cumulative_pnl += pnl
        self.equity_curve.append(self._cumulative_pnl)

        self.position_size = 0
        self.position_side = None
        self.entry_price = 0
        self.entry_tag = ""
        self.entry_strategy = ""
        # Reset real-fill state so the next trade starts clean. The
        # late-arrival guard in _on_fill_confirmed also rejects writes
        # when position_size == 0, so two layers of defense (issue #45).
        self.real_entry_price = 0
        self.real_entry_dt = ""
        self.net_fill_price = 0
        self.real_lots = None
        self.entry_order_seq = ""
        self.entry_handoff = ""
        self.entry_handoff_price = 0
        self.entry_seq_tracked = False
        self.pending_exit_order_seq = ""
        self.pending_real_exit_price = None
        self.pending_real_exit_dt = ""
        self._pending_exits.clear()
        self._exit_bar_index = bar_index

    def has_open_position(self) -> bool:
        return self.position_size > 0

    def effective_entry_price(self) -> int:
        """Return the best-available stop-reference price.

        Returns 0 when flat. Otherwise the real fill price if it has
        been confirmed for the current position, else the deal price
        of the shared portfolio order that carried the entry
        (``net_fill_price``), else the simulated entry price.

        Strategies that place stops relative to the entry should use
        this rather than ``self.entry_price`` directly so the stop
        naturally tracks where the order REALLY filled in auto mode
        (issue #45), while degrading gracefully in paper mode or
        during the pre-confirmation window.
        """
        if self.position_size == 0:
            return 0
        if self.real_entry_price > 0:
            return self.real_entry_price
        if self.net_fill_price > 0:
            return self.net_fill_price
        return self.entry_price

    def try_set_net_fill_price(self, price: int, entry_bar_index: int) -> bool:
        """Guarded write of ``net_fill_price``, like ``try_set_real_entry_price``.

        Rejects ``price <= 0``, a flat book, a price already set (the first
        deal wins) and a different ``entry_bar_index``.
        """
        if price <= 0 or self.position_size == 0 or self.net_fill_price != 0:
            return False
        if self.entry_bar_index != entry_bar_index:
            return False
        self.net_fill_price = int(price)
        return True

    def try_set_real_entry_price(
        self,
        price: int,
        entry_bar_index: int,
        fill_dt: str = "",
    ) -> bool:
        """Guarded write of the real (broker-confirmed) entry fill price.

        Race guard for issue #45. Rejects the write when any of the
        following hold, leaving ``real_entry_price`` unchanged:

        - position is flat (stale callback for an already-closed trade)
        - ``real_entry_price`` already set (double confirmation / replay)
        - ``entry_bar_index`` doesn't match the current position's
          (late callback for a previous trade whose ``_close_position``
          has already run)
        - ``price <= 0`` (bad parse upstream)

        Returns True if the write was accepted, False otherwise. Call
        sites should log a ``FILL_RACE_SKIP`` diagnostic when rejected.
        """
        if price <= 0:
            return False
        if self.position_size == 0:
            return False
        if self.real_entry_price != 0:
            return False
        if self.entry_bar_index != entry_bar_index:
            return False
        self.real_entry_price = int(price)
        self.real_entry_dt = fill_dt
        return True

    def try_set_real_exit_price(
        self,
        price: int,
        exit_bar_index: int,
        fill_dt: str = "",
        seq: str | None = None,
    ) -> bool:
        """Guarded write of the real (broker-confirmed) exit fill price.

        ``seq`` is the SendFutureOrderCLR seq of the fill. A seq that
        matches the parked exit (stop-close or manual flatten, still
        open) is stored on that parked record and copied onto its Trade
        at close. A seq that matches ``trades[-1].exit_order_seq`` is
        that closed trade's own late fill and is written there even
        while another exit is parked.

        The bar-match fallback runs only when nothing is parked and
        ``trades[-1].exit_order_seq`` is empty or equal to this fill's
        seq. A seq that matches neither record, with nothing parked, is
        not written. That refusal is logged once at WARNING with the
        seq and the price.

        Other rejections: ``price <= 0``, no trade to update, or a
        price already stored for that leg (the first fill wins).

        Returns True if the write was accepted, False otherwise.
        """
        if price <= 0:
            return False
        seq_s = str(seq).strip() if seq is not None else ""
        if seq_s and seq_s == self.pending_exit_order_seq:
            if self.pending_real_exit_price is not None:
                return False
            self.pending_real_exit_price = int(price)
            self.pending_real_exit_dt = fill_dt
            return True
        if (seq_s and self.trades
                and self.trades[-1].exit_order_seq == seq_s):
            last = self.trades[-1]
            if last.real_exit_price != 0:
                return False
            last.real_exit_price = int(price)
            last.real_exit_dt = fill_dt
            last.real_exit_estimated = False
            return True
        # A parked exit must not be priced onto the previous trade.
        if self.pending_exit_order_seq:
            return False
        if not self.trades:
            return False
        last = self.trades[-1]
        owned = str(last.exit_order_seq or "")
        # Bar match only when this trade has no exit seq, or the fill
        # is that seq. Anything else is unattributed: log once, write nothing.
        if owned and owned != seq_s:
            if seq_s and seq_s not in self._unattributed_exit_warned:
                self._unattributed_exit_warned.add(seq_s)
                logger.warning(
                    "unattributed exit fill seq=%s price=%s", seq_s, int(price))
            return False
        if last.real_exit_price != 0:
            return False
        if last.exit_bar_index != exit_bar_index:
            return False
        last.real_exit_price = int(price)
        last.real_exit_dt = fill_dt
        last.real_exit_estimated = False
        return True

    def exit_price_for_seq(self, seq: str | None) -> int:
        """Real exit price on the record that owns ``seq``.

        A parked seq is owned by ``pending_real_exit_price``. Any other
        seq is owned by ``trades[-1]``, and a price there counts only
        when that trade's exit seq is empty or equal to ``seq``. A price
        that sits only on the other record is 0.
        """
        seq_s = str(seq).strip() if seq is not None else ""
        if seq_s and seq_s == self.pending_exit_order_seq:
            return int(self.pending_real_exit_price or 0)
        if not self.trades:
            return 0
        last = self.trades[-1]
        owned = str(last.exit_order_seq or "")
        if seq_s and owned and owned != seq_s:
            return 0
        return int(last.real_exit_price or 0)

    def note_real_order_sent(self, action_type: str, seq: str, bar_index: int,
                             open_position: bool = False) -> bool:
        """Stamp the seq no of a real order the broker accepted.

        ``bar_index`` is the snapshot the caller took when the order went
        out (the entry bar of the open position, or the exit bar of the
        latest trade). The stamp is dropped, returning False, when it no
        longer matches: flat / no trade, a different bar index, or a seq
        already stamped for that leg (a retry keeps the first order's seq).

        With ``open_position=False`` (every exit except stop-close) the seq
        is written on ``trades[-1]`` when ``exit_bar_index`` matches, and
        the first seq wins. ``open_position=True`` parks the seq in
        ``pending_exit_order_seq`` only when a position is open and nothing
        is parked yet; otherwise it returns False. The parked seq lands on
        that position's Trade at close. A same-bar re-entry must not use
        this flag: the closed trade is identified by its exit bar.
        """
        seq = str(seq or "").strip()
        if not seq:
            return False
        if action_type == "entry":
            if (self.position_size == 0 or self.entry_order_seq
                    or self.entry_bar_index != bar_index):
                return False
            self.entry_order_seq = seq
            return True
        if open_position:
            if self.position_size == 0 or self.pending_exit_order_seq:
                return False
            self.pending_exit_order_seq = seq
            self.pending_real_exit_price = None
            self.pending_real_exit_dt = ""
            return True
        if not self.trades:
            return False
        last = self.trades[-1]
        if last.exit_order_seq or last.exit_bar_index != bar_index:
            return False
        last.exit_order_seq = seq
        return True

    def mark_real_exit_estimated(self) -> bool:
        """The exit-fill retry ended without a broker price.

        Keeps the simulated exit price and leaves ``real_exit_price``
        at 0. A later confirmed fill still writes through
        ``try_set_real_exit_price`` and clears the flag.

        A parked exit belongs to the still-open position, not to
        ``trades[-1]``. That previous trade is left alone.
        """
        if self.pending_exit_order_seq:
            return False
        if not self.trades:
            return False
        last = self.trades[-1]
        if last.real_exit_price != 0:
            return False
        last.real_exit_estimated = True
        return True

    def force_close(self, bar_index: int, close: int, bar_dt: str = "") -> None:
        """Force-close any open position at end of data."""
        if self.position_size > 0:
            self._current_bar_dt = bar_dt
            self.last_exit_type = "force_close"
            self.last_exit_limit = None
            self._close_position("force_close", close, bar_index)

    def reopen_unaccepted_exit(self) -> bool:
        """Undo the last sim close when that exit never got a real order.

        LiveRunner closes the sim book before ``SendFutureOrderCLR``. If
        that send is rejected, the trade stays in history with an empty
        ``exit_order_seq`` and the real lot is still open. An auth-expiry
        restart has to put the sim position back so ``--resume`` manages
        the same lot. A close that already carries an exit seq was
        accepted by the broker and is left closed.
        """
        if self.position_size > 0 or not self.trades:
            return False
        trade = self.trades[-1]
        if str(getattr(trade, "exit_order_seq", "") or "").strip():
            return False
        try:
            qty = int(trade.qty or 0)
        except (TypeError, ValueError):
            return False
        if qty <= 0 or trade.side is None:
            return False
        closed_pnl = self._cumulative_pnl
        self.trades.pop()
        self._cumulative_pnl -= int(trade.pnl or 0)
        if self.equity_curve and self.equity_curve[-1] == closed_pnl:
            self.equity_curve.pop()
        self.position_size = qty
        self.position_side = trade.side
        self.entry_price = trade.entry_price
        self.entry_tag = trade.tag
        self.entry_bar_index = trade.entry_bar_index
        self._entry_dt = trade.entry_dt
        self.entry_strategy = trade.strategy
        self.real_entry_price = int(trade.real_entry_price or 0)
        self.real_entry_dt = trade.real_entry_dt or ""
        self.real_lots = trade.real_lots
        self.entry_order_seq = str(trade.entry_order_seq or "")
        self.entry_handoff = str(getattr(trade, "entry_handoff", "") or "")
        self.entry_handoff_price = int(getattr(trade, "entry_handoff_price", 0) or 0)
        self.entry_seq_tracked = bool(trade.seq_tracked)
        if trade.source:
            self.trade_source = trade.source
        return True

    def record_equity(self) -> None:
        """Record equity point for bars without trades."""
        if len(self.equity_curve) == 0 or self.equity_curve[-1] != self._cumulative_pnl:
            pass  # equity only changes on trade close

    def to_dict(self) -> dict:
        """Serialize broker state for session persistence."""
        return {
            "point_value": self.point_value,
            "fill_mode": self.fill_mode,
            "cost_enabled": self.cost_enabled,
            "ambiguous_bar_policy": self.ambiguous_bar_policy,
            "position_size": self.position_size,
            "position_side": self.position_side.value if self.position_side else None,
            "entry_price": self.entry_price,
            "entry_tag": self.entry_tag,
            "entry_bar_index": self.entry_bar_index,
            "_entry_dt": self._entry_dt,
            "entry_strategy": self.entry_strategy,
            "real_entry_price": self.real_entry_price,
            "real_entry_dt": self.real_entry_dt,
            "net_fill_price": self.net_fill_price,
            "real_lots": self.real_lots,
            "entry_order_seq": self.entry_order_seq,
            "entry_handoff": self.entry_handoff,
            "entry_handoff_price": self.entry_handoff_price,
            "entry_seq_tracked": self.entry_seq_tracked,
            "pending_exit_order_seq": self.pending_exit_order_seq,
            "pending_real_exit_price": self.pending_real_exit_price,
            "pending_real_exit_dt": self.pending_real_exit_dt,
            "trades": [
                {
                    "tag": t.tag, "side": t.side.value, "qty": t.qty,
                    "entry_price": t.entry_price, "exit_price": t.exit_price,
                    "entry_bar_index": t.entry_bar_index,
                    "exit_bar_index": t.exit_bar_index,
                    "pnl": t.pnl, "exit_tag": t.exit_tag,
                    "entry_dt": t.entry_dt, "exit_dt": t.exit_dt,
                    "real_entry_price": t.real_entry_price,
                    "real_entry_dt": t.real_entry_dt,
                    "real_exit_price": t.real_exit_price,
                    "real_exit_dt": t.real_exit_dt,
                    "real_exit_estimated": t.real_exit_estimated,
                    "source": t.source,
                    "strategy": t.strategy,
                    "entry_order_seq": t.entry_order_seq,
                    "exit_order_seq": t.exit_order_seq,
                    "entry_handoff": t.entry_handoff,
                    "exit_handoff": t.exit_handoff,
                    "entry_handoff_price": t.entry_handoff_price,
                    "exit_handoff_price": t.exit_handoff_price,
                    "seq_tracked": t.seq_tracked,
                    "cost": t.cost,
                    "real_lots": t.real_lots,
                }
                for t in self.trades
            ],
            "equity_curve": list(self.equity_curve),
            "_cumulative_pnl": self._cumulative_pnl,
            "_bar_index": self._bar_index,
            "_exit_bar_index": self._exit_bar_index,
            # Issue #168: exit orders live only in memory unless persisted.
            # A restart otherwise restores the position with no stop/TP.
            "pending_exits": [
                {
                    "tag": o.tag,
                    "side": o.side.value if o.side else None,
                    "qty": o.qty,
                    "limit": o.limit,
                    "stop": o.stop,
                    "from_entry": o.from_entry,
                }
                for o in self._pending_exits
            ],
        }

    @classmethod
    def from_dict(cls, data: dict) -> "SimulatedBroker":
        """Restore broker state from a serialized dict.

        All new fields use ``.get()`` with safe defaults so old session
        files (before issue #45, and before pending exits in #168) load
        without error.
        """
        policy = data.get("ambiguous_bar_policy", "limit_first")
        if policy not in VALID_AMBIGUOUS_BAR_POLICIES:
            policy = "limit_first"
        cost_enabled = data.get("cost_enabled", False)
        if not isinstance(cost_enabled, bool):
            cost_enabled = False
        broker = cls(
            point_value=data.get("point_value", 1),
            fill_mode=data.get("fill_mode", "on_close"),
            cost_enabled=cost_enabled,
            ambiguous_bar_policy=policy,
        )
        broker.position_size = data.get("position_size", 0)
        side = data.get("position_side")
        broker.position_side = OrderSide(side) if side else None
        broker.entry_price = data.get("entry_price", 0)
        broker.entry_tag = data.get("entry_tag", "")
        broker.entry_bar_index = data.get("entry_bar_index", 0)
        broker._entry_dt = data.get("_entry_dt", "")
        broker.entry_strategy = data.get("entry_strategy", "")
        broker.real_entry_price = data.get("real_entry_price", 0)
        broker.real_entry_dt = data.get("real_entry_dt", "")
        broker.net_fill_price = (
            int(data.get("net_fill_price", 0) or 0)
            if broker.position_size != 0 else 0
        )
        if broker.position_size != 0 and "real_lots" in data and data.get("real_lots") is not None:
            try:
                broker.real_lots = int(data.get("real_lots"))
            except (TypeError, ValueError):
                broker.real_lots = None
        else:
            broker.real_lots = None
        broker.entry_order_seq = str(data.get("entry_order_seq", "") or "")
        broker.entry_handoff = str(data.get("entry_handoff", "") or "")
        try:
            broker.entry_handoff_price = int(data.get("entry_handoff_price", 0) or 0)
        except (TypeError, ValueError):
            broker.entry_handoff_price = 0
        broker.entry_seq_tracked = bool(data.get("entry_seq_tracked", False))
        broker.pending_exit_order_seq = str(data.get("pending_exit_order_seq", "") or "")
        # Older files have no parked price. 0 / "" are the same as unset.
        raw_px = data.get("pending_real_exit_price", None)
        if not broker.pending_exit_order_seq or raw_px in (None, "", 0):
            broker.pending_real_exit_price = None
            broker.pending_real_exit_dt = ""
        else:
            try:
                broker.pending_real_exit_price = int(raw_px)
            except (TypeError, ValueError):
                broker.pending_real_exit_price = None
            broker.pending_real_exit_dt = (
                str(data.get("pending_real_exit_dt", "") or "")
                if broker.pending_real_exit_price else "")
        broker.trades = [
            Trade(
                tag=t["tag"], side=OrderSide(t["side"]), qty=t["qty"],
                entry_price=t["entry_price"], exit_price=t["exit_price"],
                entry_bar_index=t["entry_bar_index"],
                exit_bar_index=t["exit_bar_index"],
                pnl=t["pnl"], exit_tag=t.get("exit_tag", ""),
                entry_dt=t.get("entry_dt", ""), exit_dt=t.get("exit_dt", ""),
                real_entry_price=t.get("real_entry_price", 0),
                real_entry_dt=t.get("real_entry_dt", ""),
                real_exit_price=t.get("real_exit_price", 0),
                real_exit_dt=t.get("real_exit_dt", ""),
                real_exit_estimated=bool(t.get("real_exit_estimated", False)),
                source=t.get("source", ""),
                strategy=t.get("strategy", ""),
                entry_order_seq=str(t.get("entry_order_seq", "") or ""),
                exit_order_seq=str(t.get("exit_order_seq", "") or ""),
                entry_handoff=str(t.get("entry_handoff", "") or ""),
                exit_handoff=str(t.get("exit_handoff", "") or ""),
                entry_handoff_price=int(t.get("entry_handoff_price", 0) or 0),
                exit_handoff_price=int(t.get("exit_handoff_price", 0) or 0),
                seq_tracked=bool(t.get("seq_tracked", False)),
                cost=round_half_up(t.get("cost", 0)),
                real_lots=_opt_lots(t.get("real_lots")) if "real_lots" in t else None,
            )
            for t in data.get("trades", [])
        ]
        broker.equity_curve = list(data.get("equity_curve", []))
        broker._cumulative_pnl = data.get("_cumulative_pnl", 0)
        broker._bar_index = data.get("_bar_index", 0)
        broker._exit_bar_index = data.get("_exit_bar_index", -1)
        # Issue #168: a flat book must not inherit exits. A stale SL left
        # in the session would close the NEXT trade (check_exits and
        # check_tick_exit both walk _pending_exits, and nothing else
        # clears them after from_dict).
        pending = _orders_from_dicts(data.get("pending_exits"))
        try:
            size = int(broker.position_size or 0)
        except (TypeError, ValueError):
            size = 0
        if size <= 0:
            pending = []
        broker._pending_exits = pending
        return broker
