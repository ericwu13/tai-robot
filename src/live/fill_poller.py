"""Fill confirmation polling: monitors position changes after order submission.

GUI-independent — no Tkinter, no COM. Returns FillPollAction dataclasses
that tell the caller what to do (start polling, confirm, timeout, etc.).
"""

from __future__ import annotations

import logging
import time
from dataclasses import dataclass

from src.live.trading_guard import TradingGuard

logger = logging.getLogger(__name__)


def _position_sign(qty: int) -> int:
    """+1 long, -1 short, 0 flat."""
    if qty > 0:
        return 1
    if qty < 0:
        return -1
    return 0


@dataclass
class FillPollAction:
    """Instruction returned by FillPoller for the GUI to execute."""
    type: str  # "start_polling" | "already_confirmed" | "confirmed" | "timeout" | "poll_again" | "no_com"
    delay_ms: int = 0
    action_type: str = ""  # "entry" | "exit"
    message: str = ""


@dataclass
class FillConfirmResult:
    """Details of a confirmed fill."""
    action_type: str
    message: str


@dataclass
class FillTimeoutResult:
    """Details of a fill timeout."""
    action_type: str
    timeout_seconds: float
    message: str
    new_trading_mode: str = "semi_auto"
    # Seq of the order this poll was watching. ``restorable`` is True only
    # for a live (not resumed) timeout that actually has one: that exact
    # deal row may lift the downgrade. A resumed book must not.
    order_seq: str = ""
    restorable: bool = False
    # Shared book, a limit-exit timeout, or a rejected exit: the fill
    # was not proven. The guard is halted and no fill was assumed.
    position_unknown: bool = False
    unknown_kind: str = ""


class FillPoller:
    """Tracks fill confirmation via position change monitoring.

    After a real order is sent, monitors position changes from
    OpenInterest callbacks to confirm the fill actually occurred.

    No Tkinter, no COM dependencies.
    """

    # Last-resort alarm: OnNewData deal rows confirm in <1s (issue #103)
    # and OI polling in 2-6s, so reaching this means both broker report
    # channels are silent — alert the user fast rather than wait.
    FILL_POLL_TIMEOUT: float = 10.0  # seconds
    INITIAL_POLL_DELAY_MS: int = 2000  # first poll after 2s
    POLL_INTERVAL_MS: int = 3000  # subsequent polls every 3s

    def __init__(self, guard: TradingGuard, timeout: float | None = None,
                 cancel_order_fn=None) -> None:
        self._guard = guard
        if timeout is not None:
            self.FILL_POLL_TIMEOUT = timeout
        self._cancel_order_fn = cancel_order_fn
        self._active: bool = False
        self._action_type: str = ""
        self._pos_before: int = 0
        self._pos_current: int | None = None
        self._start_time: float = 0
        # Snapshot of broker.entry_bar_index at the moment the real
        # entry order was sent. Used by the GUI's _on_fill_confirmed
        # guard to reject a late entry-fill callback that arrives
        # AFTER the original trade already closed (issue #45 race).
        self._entry_bar_index: int = 0
        # Resume only. +1 long, -1 short, None = any non-zero (a live
        # order that was not a resumed book). timeout() must not assume
        # a resumed entry filled unless this sign was actually seen.
        self._expected_sign: int | None = None
        self._resumed: bool = False
        # Seq returned by SendFutureOrderCLR for this poll. Empty when
        # the caller has none (a resumed book, or a poll started
        # without one). timeout() copies it onto the result.
        self._order_seq: str = ""
        # Resting ROD limit (a take-profit exit). A timeout must cancel
        # it and must not assume the fill.
        self._is_limit_order: bool = False
        # Shared book: another position (another bot, a manual order) is
        # on this product, so the account's one net row cannot tell this
        # order's fill from someone else's. Only this order's own deal
        # row confirms, and a timeout assumes nothing.
        self._shared_book: bool = False

    def reset(self) -> None:
        """Clear all state."""
        self._active = False
        self._action_type = ""
        self._pos_before = 0
        self._pos_current = None
        self._start_time = 0
        self._entry_bar_index = 0
        self._expected_sign = None
        self._resumed = False
        self._order_seq = ""
        self._is_limit_order = False
        self._shared_book = False

    @property
    def active(self) -> bool:
        return self._active

    @property
    def shared_book(self) -> bool:
        return self._shared_book

    @property
    def action_type(self) -> str:
        return self._action_type

    @property
    def pos_before(self) -> int:
        return self._pos_before

    @property
    def pos_current(self) -> int | None:
        return self._pos_current

    @property
    def entry_bar_index(self) -> int:
        """Broker bar index at which the real entry order was sent.

        Used to match a late entry-fill confirmation to the trade
        that actually triggered it (issue #45).
        """
        return self._entry_bar_index

    # ── Start polling ──

    def start(self, action_type: str, current_position: int,
              com_available: bool = True,
              entry_bar_index: int = 0,
              expected_sign: int | None = None,
              resumed: bool = False,
              order_seq: str = "",
              shared_book: bool = False,
              is_limit_order: bool = False) -> FillPollAction:
        """Begin monitoring for a fill.

        Args:
            action_type: "entry" or "exit"
            current_position: signed position qty before the order
            com_available: False if COM is unavailable (auto-confirm)
            entry_bar_index: broker bar index at order-send time;
                stored so _on_fill_confirmed can verify a late
                confirmation still belongs to the current trade
                (issue #45)
            expected_sign: +1 long / -1 short for a resumed entry.
                None keeps the historical "any non-zero" entry check.
            resumed: True when this poll continues an order from the
                previous process. ``timeout()`` will not assume that
                entry filled unless ``expected_sign`` was seen.
            order_seq: SendFutureOrderCLR seq for this order. A live
                timeout with a non-empty seq is restorable (issue #319).
            shared_book: True when the account net is not this bot's
                alone. OpenInterest then never confirms (not even
                "exit already flat"); only :meth:`on_deal_confirmed`
                does, and :meth:`timeout` assumes nothing.
            is_limit_order: True when the order is a resting ROD limit.
                An exit timeout then cancels it and halts. It never
                assumes the limit filled.

        Returns FillPollAction telling the caller what to do next.
        """
        self._expected_sign = expected_sign
        self._resumed = resumed
        self._order_seq = str(order_seq).strip()
        self._shared_book = bool(shared_book)
        self._is_limit_order = bool(is_limit_order)
        if not com_available:
            # Auto-confirm immediately when COM unavailable
            self._guard.on_fill_confirmed()
            if action_type == "entry":
                self._guard.on_entry_sent()
            elif action_type == "exit":
                self._guard.on_exit_sent()
            return FillPollAction(
                type="no_com",
                action_type=action_type,
                message="COM unavailable — fill auto-confirmed",
            )

        self._active = True
        self._action_type = action_type
        self._pos_before = current_position
        self._pos_current = None
        self._start_time = time.monotonic()
        self._entry_bar_index = entry_bar_index

        # Exit already flat — IOC filled before we could even read position.
        # On a shared book a flat net can be two bots on opposite sides.
        if (action_type == "exit" and current_position == 0
                and not self._shared_book):
            return FillPollAction(
                type="already_confirmed",
                action_type=action_type,
                message=f"exit already flat — confirming immediately "
                        f"(position={current_position:+d})",
            )

        return FillPollAction(
            type="start_polling",
            delay_ms=self.INITIAL_POLL_DELAY_MS,
            action_type=action_type,
            message=f"等待成交確認 Waiting for {action_type} fill confirmation "
                    f"(position={current_position:+d})",
        )

    # ── Position update from OI callback ──

    def on_position_update(self, signed_position: int) -> FillPollAction | None:
        """Called when OpenInterest callback reports a matching position.

        Uses target-state checking (NOT before/after delta):
          - entry: position != 0, and when ``expected_sign`` was set
            the sign must match (a real short must not confirm a
            resumed long)
          - exit:  position == 0 (we're flat now)

        On a shared book the net may be another bot's position, so it is
        recorded for the log and never confirms.

        Returns FillPollAction("confirmed") if fill detected, else None.
        """
        if not self._active:
            return None

        self._pos_current = signed_position
        if self._shared_book:
            return None

        confirmed = False
        if self._action_type == "entry":
            if self._expected_sign is None:
                confirmed = signed_position != 0
            else:
                confirmed = _position_sign(signed_position) == self._expected_sign
        elif self._action_type == "exit":
            confirmed = signed_position == 0

        if confirmed:
            elapsed = time.monotonic() - self._start_time
            return FillPollAction(
                type="confirmed",
                action_type=self._action_type,
                message=f"position {self._pos_before} -> {signed_position} "
                        f"({elapsed:.1f}s)",
            )
        return None

    # ── Deal confirmation from OnNewData ──

    def on_deal_confirmed(self, action_type: str) -> FillPollAction | None:
        """Called when an OnNewData deal row confirms a fill.

        OnNewData deal rows are the definitive proof that an order filled —
        they carry per-order price/qty keyed by the seq no from
        SendFutureOrderCLR.  When a matched deal arrives while fill polling
        is active, this is a faster confirmation path than waiting for the
        OpenInterest position to update (issue #103).

        Args:
            action_type: "entry" or "exit" — must match the pending poll

        Returns FillPollAction("confirmed") if the deal matches, else None.
        """
        if not self._active:
            return None
        if action_type != self._action_type:
            return None

        elapsed = time.monotonic() - self._start_time
        return FillPollAction(
            type="confirmed",
            action_type=self._action_type,
            message=f"confirmed via OnNewData deal row ({elapsed:.1f}s)",
        )

    # ── Poll tick (called on timer) ──

    def check_poll(self, now: float | None = None) -> FillPollAction:
        """Called on each poll tick to check timeout or schedule next poll.

        Args:
            now: monotonic time (injectable for testing)

        Returns:
            FillPollAction with type "timeout" or "poll_again"
        """
        if now is None:
            now = time.monotonic()

        # Compare ``now`` against the deadline directly rather than computing
        # ``elapsed = now - start`` and comparing to the timeout.  IEEE-754
        # subtraction can lose a ULP for certain monotonic values
        # (e.g. ``(7.9 + 10.0) - 7.9 == 9.999999999999998``), which made the
        # boundary test ``now == start + timeout`` flake on fresh-boot CI
        # runners where ``time.monotonic()`` returns small values.  The
        # additive form is exact whenever both sides are derived from the
        # same start + timeout, so the boundary check is deterministic.
        deadline = self._start_time + self.FILL_POLL_TIMEOUT
        elapsed = now - self._start_time

        if now >= deadline:
            return FillPollAction(
                type="timeout",
                action_type=self._action_type,
                message=f"TIMEOUT after {elapsed:.1f}s, "
                        f"position: {self._pos_before} -> {self._pos_current}",
            )

        return FillPollAction(
            type="poll_again",
            delay_ms=self.POLL_INTERVAL_MS,
            action_type=self._action_type,
            message=f"pending... position={self._pos_current} "
                    f"(baseline={self._pos_before}, {elapsed:.1f}s elapsed)",
        )

    # ── Finalize ──

    def confirm(self) -> FillConfirmResult:
        """Finalize fill confirmation. Updates TradingGuard state.

        Must be called after on_position_update() returns "confirmed"
        or after start() returns "already_confirmed".
        """
        action_type = self._action_type

        self._guard.on_fill_confirmed()
        if action_type == "entry":
            self._guard.on_entry_sent()
        elif action_type == "exit":
            self._guard.on_exit_sent()

        self._active = False
        return FillConfirmResult(
            action_type=action_type,
            message=f"成交已確認 {action_type.upper()} fill confirmed",
        )

    def _resumed_entry_may_confirm(self) -> bool:
        """True when a resumed entry's book shows the expected sign.

        A live (non-resume) poll has no expected sign and may assume
        the fill. A resumed entry may not: timeout used to call
        ``on_entry_sent`` after 10s, and the deferred close then sold
        into a real short.
        """
        if not self._resumed or self._expected_sign is None:
            return True
        observed = (self._pos_current
                    if self._pos_current is not None else self._pos_before)
        return _position_sign(observed) == self._expected_sign

    def on_order_rejected(self, seq_no: str, reason: str = "") -> FillTimeoutResult | None:
        """Fail fast on an OnNewData cancel ('C') or error ('Y') for our order.

        An entry is not assumed filled: ``fill_pending`` is cleared and
        ``real_entry_confirmed`` stays false. An exit halts via
        ``on_position_unknown`` because the real lot may still be open.
        A foreign seq is ignored. A row that arrives after this poller
        is inactive is a no-op.
        """
        if not self._active:
            return None
        seq = str(seq_no or "").strip()
        ours = str(self._order_seq or "").strip()
        # A blank poller seq is not "match anything". Only our known seq.
        if not ours or seq != ours:
            logger.warning(
                "ignored cancel/error row seq=%s ours=%s",
                seq or "?", ours or "?")
            return None
        action_type = self._action_type
        self._active = False
        self._guard.fill_pending = False
        self._guard.fill_pending_type = ""
        self._guard._deferred_close = None
        if action_type == "exit":
            self._guard.on_position_unknown(
                f"exit order rejected/cancelled seq={seq or '?'}: {reason}")
            return FillTimeoutResult(
                action_type=action_type,
                timeout_seconds=0.0,
                message=(f"出場委託失敗/取消 Exit order rejected/cancelled "
                         f"seq={seq or '?'} ({reason}) — 持倉未知，實單已停止 "
                         f"Position UNKNOWN, real orders halted."),
                new_trading_mode="semi_auto",
                order_seq=seq or self._order_seq,
                restorable=False,
                position_unknown=True,
                unknown_kind="rejected_exit",
            )
        return FillTimeoutResult(
            action_type=action_type,
            timeout_seconds=0.0,
            message=(f"進場委託取消/未成交 Entry order cancelled/rejected "
                     f"seq={seq or '?'} ({reason}) — 未進場 entry NOT confirmed."),
            new_trading_mode="semi_auto",
            order_seq=seq or self._order_seq,
            restorable=False,
            position_unknown=False,
        )

    def _maybe_cancel_resting_limit(self) -> bool:
        """Cancel a timed-out resting limit exit. True only when acked.

        False when this is not a limit exit, there is no seq, there is
        no cancel callback, the callback raises, or it does not report
        success. ``_cancel_attempted`` is True only when the callback
        was invoked. The caller halts either way and does not assume a fill.
        """
        self._cancel_attempted = False
        if (self._action_type != "exit" or not self._is_limit_order
                or not self._order_seq):
            return False
        fn = self._cancel_order_fn
        if not callable(fn):
            return False
        self._cancel_attempted = True
        try:
            result = fn(self._order_seq)
        except Exception:
            logger.exception(
                "limit cancel failed seq=%s", self._order_seq)
            return False
        if result is True:
            return True
        if isinstance(result, tuple) and len(result) >= 2:
            try:
                return int(result[1]) == 0
            except (TypeError, ValueError):
                return False
        return False

    def _halt_position_unknown(
            self, action_type: str, *, reason: str, message: str,
            kind: str = "",
    ) -> FillTimeoutResult:
        """Shared-book timeout and a limit exit. Assume nothing."""
        self._active = False
        self._guard.on_position_unknown(reason)
        return FillTimeoutResult(
            action_type=action_type,
            timeout_seconds=self.FILL_POLL_TIMEOUT,
            message=message,
            new_trading_mode="semi_auto",
            order_seq=self._order_seq,
            restorable=False,
            position_unknown=True,
            unknown_kind=kind,
        )

    def timeout(self) -> FillTimeoutResult:
        """Handle fill timeout. Clears pending state, returns downgrade info.

        Assumes the order DID fill (conservative for position safety):
          - entry timeout: assume we have a position → allow exits
          - exit timeout:  assume we closed → prevent double exits

        A resumed entry whose side was not seen is not assumed filled.
        The gate stays up so the deferred close cannot be replayed.

        Nothing is assumed on a shared book, or on a limit exit. A limit
        exit is cancelled when a callback and seq exist. If the cancel
        cannot be attempted or is not acked, the guard still halts. The
        order is never treated as filled.
        """
        action_type = self._action_type
        cancel_acked = self._maybe_cancel_resting_limit()

        if self._shared_book or (action_type == "exit" and self._is_limit_order):
            timeout_s = self.FILL_POLL_TIMEOUT
            seq = self._order_seq or "?"
            if self._shared_book:
                reason = (
                    f"shared book: {action_type} seq={seq} "
                    f"has no own fill row after {timeout_s:.0f}s")
                message = (
                    f"成交超時 Fill timeout: {action_type} seq={seq} "
                    f"無本機器人成交回報 no own fill row after "
                    f"{timeout_s:.0f}s. 帳戶有其他部位 Another position is "
                    f"on this product, so the account net cannot confirm "
                    f"it. 持倉未知，實單已停止 Position UNKNOWN, real orders "
                    f"halted. 請人工核對 Check the account by hand.")
            elif cancel_acked:
                reason = f"limit exit cancel sent, not confirmed seq={seq}"
                message = (
                    f"成交超時 Fill timeout: limit exit seq={seq} "
                    f"cancel sent but not confirmed after {timeout_s:.0f}s. "
                    f"持倉未知，實單已停止 Position UNKNOWN, real orders "
                    f"halted. 請人工核對 Check the account by hand.")
            else:
                reason = f"limit exit timeout seq={seq} cancel not acked"
                message = (
                    f"成交超時 Fill timeout: limit exit seq={seq} "
                    f"cancel not confirmed after {timeout_s:.0f}s. "
                    f"持倉未知，實單已停止 Position UNKNOWN, real orders "
                    f"halted. 請人工核對 Check the account by hand.")
            if self._shared_book:
                kind = ""
            elif self._cancel_attempted:
                kind = "limit_exit"
            else:
                kind = "limit_exit_no_send"
            return self._halt_position_unknown(
                action_type, reason=reason, message=message, kind=kind)

        if (action_type == "entry" and self._resumed
                and not self._resumed_entry_may_confirm()):
            self._active = False
            timeout_s = self.FILL_POLL_TIMEOUT
            return FillTimeoutResult(
                action_type=action_type,
                timeout_seconds=timeout_s,
                message=(f"成交超時 Fill timeout: resumed entry side did not "
                         f"match after {timeout_s:.0f}s — 未確認進場 "
                         f"entry NOT confirmed. 降級為半自動 downgraded to "
                         f"semi-auto. 請人工核對持倉 Manual review required."),
                new_trading_mode="semi_auto",
                order_seq=self._order_seq,
                restorable=False,
            )

        # Clear fill pending state — do NOT halt.
        # Any timeout that drops the gate also drops the deferred close,
        # whether the order was an entry or an exit. This is the only
        # timeout path the app uses (_on_fill_timeout).
        # TradingGuard.on_fill_timeout discards the close, but the app
        # never calls it. The close belonged to the order that just
        # timed out. The next entry confirm pops whatever is left, and
        # after the downgrade to semi-auto that confirm only happens
        # once the operator switches back to auto. An exit timeout had
        # the same leak before #171. The resumed-mismatch return above
        # keeps the gate up and does not reach here.
        self._guard.fill_pending = False
        self._guard.fill_pending_type = ""
        self._guard._deferred_close = None

        # Conservative assumption: order filled. A resumed entry is
        # the exception — assuming it filled lets _on_fill_confirmed
        # replay a deferred close into the wrong real book (issue #168).
        if action_type == "entry":
            if self._resumed_entry_may_confirm():
                self._guard.on_entry_sent()
        elif action_type == "exit":
            self._guard.on_exit_sent()

        self._active = False
        timeout_s = self.FILL_POLL_TIMEOUT
        return FillTimeoutResult(
            action_type=action_type,
            timeout_seconds=timeout_s,
            message=(f"成交超時 Fill timeout: {action_type} not confirmed after "
                     f"{timeout_s:.0f}s — 降級為半自動 downgraded to semi-auto. "
                     f"策略仍可出場 Strategy exits still active, "
                     f"新進場需手動確認 new entries require confirmation."),
            new_trading_mode="semi_auto",
            order_seq=self._order_seq,
            restorable=bool((not self._resumed) and self._order_seq),
        )
