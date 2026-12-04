"""Trading safety guard: pre-trade checks for semi-auto and auto modes.

Encapsulates all safety logic in a GUI-independent class so it can be
unit-tested without Tkinter or COM dependencies.
"""

from __future__ import annotations

from datetime import datetime, timedelta

# Default real-order daily loss limit, NT$. Distinct from
# ``risk.max_daily_loss`` (``src/risk/rules.py``), which gates the
# backtest/ExecutionEngine layer and never sees a real order.
DEFAULT_DAILY_LOSS_LIMIT_NTD = 20000


def trading_day_key(now: datetime) -> str:
    """TAIFEX trading-day open date as ``YYYY-MM-DD``.

    The day rolls at 15:00 TPE (night-session open), so 2026-11-04 20:00
    and 2026-11-05 04:58 are the same trading day, keyed ``2026-11-04``.
    Matches the repo's session identity convention (open date, not the
    calendar date at poll time).

    Deliberately pure arithmetic: no holiday calendar. A weekend or
    holiday has no session, so a key that advances there is harmless —
    and importing the calendar would make the loss gate inherit the
    weekend-only degradation of issue #155.
    """
    local = now.date() if now.hour >= 15 else (now - timedelta(days=1)).date()
    return local.isoformat()


class TradingGuard:
    """Validates orders against safety rules before they are sent.

    Tracks real position state, daily P&L, fill confirmation, and margin.
    All mutating methods return a (allowed: bool, reason: str) tuple.
    """

    def __init__(self, daily_loss_limit: int = DEFAULT_DAILY_LOSS_LIMIT_NTD):
        self.daily_loss_limit: int = daily_loss_limit
        self.real_entry_confirmed: bool = False
        self.paused: bool = False  # True when daily loss limit hit
        self._last_net_pnl: int = 0
        # Trading day the pause belongs to (``trading_day_key``). The
        # pause is a latch: before this, only reset() on a fresh deploy
        # cleared it, so a limit hit on 2026-11-04 12:55 was still
        # blocking entries on 11-05 12:46 on a bot that had been up
        # since 08-28. Cleared when the 15:00 TPE boundary is crossed.
        self._pause_day_key: str = ""

        # Fill confirmation gate (auto mode only)
        self.fill_pending: bool = False
        self.fill_pending_type: str = ""  # "entry" or "exit"
        # The order this in-flight poll is watching. Empty / False on a
        # session written before these keys existed.
        self.order_seq: str = ""
        self.is_limit_order: bool = False
        self.halted: bool = False
        self.halt_reason: str = ""
        # Process-level link gate (#157 P2). Not cleared by reset(): a
        # deploy must not reopen entries while the reply is unreconciled.
        self.link_entries_blocked: bool = False

        # Deferred close (issue #50). When a TRADE_CLOSE is blocked by
        # BLOCK_FILL_PENDING, the decision is stored here. When
        # _on_fill_confirmed("entry") fires, the caller pops and replays
        # the deferred close so the real exit order isn't permanently lost.
        self._deferred_close: dict | None = None

    def to_dict(self) -> dict:
        """Snapshot the in-flight fill gate for session.json (issue #168).

        Only the fields resume must not forget. ``real_entry_confirmed``
        stays with :meth:`restore_confirmed_position` so a stale snapshot
        cannot un-confirm a position the #79 reconcile just accepted.
        """
        # A deferred close is only replayed when the ENTRY it was waiting
        # on confirms. Saving it after that entry has timed out (or beside
        # an in-flight exit) lets the next entry confirm send it.
        deferred = self._deferred_close
        keep_close = (
            bool(self.fill_pending)
            and self.fill_pending_type == "entry"
            and isinstance(deferred, dict)
        )
        return {
            "fill_pending": bool(self.fill_pending),
            "fill_pending_type": self.fill_pending_type if self.fill_pending else "",
            "deferred_close": dict(deferred) if keep_close else None,
            "order_seq": str(self.order_seq or ""),
            "is_limit_order": bool(self.is_limit_order),
        }

    def restore_inflight(self, data: dict) -> None:
        """Put a persisted in-flight fill back after resume (issue #168).

        ``reset()`` on deploy and :meth:`restore_confirmed_position` both
        clear ``fill_pending`` and the deferred close. An exit that was
        already sent, and not yet confirmed, has to stay pending so resume
        does not send a second one. Does not touch ``real_entry_confirmed``.
        """
        if not isinstance(data, dict):
            return
        pending = bool(data.get("fill_pending", False))
        kind = str(data.get("fill_pending_type") or "")
        self.fill_pending = pending
        self.fill_pending_type = kind if pending else ""
        # Same gate as to_dict. restore_confirmed_position() has already
        # cleared a stale close on the open-and-matching branch; putting
        # the snapshot back unconditionally undoes that clear. A file
        # written before this gate (fill_pending false, close still set)
        # must not come back either.
        deferred = data.get("deferred_close")
        if pending and kind == "entry" and isinstance(deferred, dict):
            self._deferred_close = dict(deferred)
        else:
            self._deferred_close = None
        # Missing keys (sessions from before this snapshot) stay blank.
        self.order_seq = str(data.get("order_seq") or "").strip()
        self.is_limit_order = data.get("is_limit_order") is True

    def reset(self) -> None:
        """Reset all state (called on new deploy)."""
        self.real_entry_confirmed = False
        self.paused = False
        self._pause_day_key = ""
        self._last_net_pnl = 0
        self.fill_pending = False
        self.fill_pending_type = ""
        self.order_seq = ""
        self.is_limit_order = False
        self.halted = False
        self.halt_reason = ""
        self._deferred_close = None

    def arm_for_live_switch(self, daily_loss_limit: int) -> None:
        """Prepare for a live paper -> auto switch on a verified-flat book.

        Deploy gets this from ``reset()``. A live switch must not inherit
        a ``real_entry_confirmed`` left by an earlier real-mode stint: with
        it set, the next sim exit is SEND_EXIT and sNewClose=2 can open a
        naked position on a flat account. ``paused`` / ``halted`` /
        ``link_entries_blocked`` are kept — the switch refuses on them.
        """
        self.daily_loss_limit = int(daily_loss_limit)
        self.real_entry_confirmed = False
        self._deferred_close = None

    # ── Entry / exit gating ──

    def check_entry(self, trading_mode: str) -> tuple[bool, str]:
        """Check if an entry order should proceed.

        Returns (allowed, reason).
        """
        if self.link_entries_blocked:
            return False, "link down: entries blocked until reply reconcile"
        if self.paused:
            return False, f"daily loss limit reached ({self.daily_loss_limit:,} NTD)"
        return True, ""

    def check_exit(self, action: str) -> tuple[bool, str]:
        """Check if an exit order should proceed.

        Exits are only sent if we confirmed a real entry.  This prevents
        sending close orders when there is no real position (the bug that
        caused issue #17).

        Returns (allowed, reason).
        """
        if not self.real_entry_confirmed:
            return False, f"{action.lower()} — no real entry was confirmed"
        return True, ""

    # ── State updates ──

    def on_entry_sent(self) -> None:
        """Called when a real entry order is confirmed filled."""
        self.real_entry_confirmed = True

    def on_exit_sent(self) -> None:
        """Called when a real exit order is confirmed filled."""
        self.real_entry_confirmed = False

    def on_entry_skipped(self) -> None:
        """Called when user skips/times out on entry confirmation."""
        # real_entry_confirmed stays False — exits won't auto-send
        pass

    # ── Fill confirmation gate ──

    def on_fill_pending(self, action_type: str) -> None:
        """Called after a real order is accepted (code==0) in auto mode.

        Blocks all new real orders until fill is confirmed or timeout.
        """
        self.fill_pending = True
        self.fill_pending_type = action_type

    def on_fill_confirmed(self) -> None:
        """Called when OpenInterest confirms the position change."""
        self.fill_pending = False
        self.fill_pending_type = ""

    def on_fill_timeout(self) -> None:
        """Called when fill is not confirmed within the timeout.

        Enters HALTED state — all orders permanently blocked until
        manual intervention via clear_halt().
        """
        self.halted = True
        self.halt_reason = f"{self.fill_pending_type} fill not confirmed"
        self.fill_pending = False
        self.fill_pending_type = ""
        self._deferred_close = None  # discard — system is halting

    def on_position_unknown(self, reason: str) -> None:
        """Shared book, a limit-exit timeout, or a rejected exit: the fill
        was not proven either way.

        Blocks every real order. ``real_entry_confirmed`` is cleared, so
        not even a FORCE_CLOSE (which bypasses ``halted``) can send a
        close that might offset another bot's position. Cleared by a new
        deploy (``reset()``), :meth:`clear_halt` after a person has
        checked the account, or :meth:`clear_halt_for_reason` when this
        same reason's own late fill proves the position.
        """
        self.halted = True
        self.halt_reason = reason
        self.real_entry_confirmed = False
        self.fill_pending = False
        self.fill_pending_type = ""
        self._deferred_close = None

    # ── Deferred close (issue #50) ──

    def defer_close(self, decision: dict) -> None:
        """Store a close decision that was blocked by fill_pending.

        Called when a TRADE_CLOSE is rejected with BLOCK_FILL_PENDING.
        The caller retrieves it via pop_deferred_close() after the
        entry fill is confirmed, so the exit order isn't permanently
        lost.
        """
        self._deferred_close = decision

    def pop_deferred_close(self) -> dict | None:
        """Retrieve and clear the stored deferred close, if any."""
        d = self._deferred_close
        self._deferred_close = None
        return d

    def clear_halt(self) -> None:
        """Manual reset of halted state after human verification."""
        self.halted = False
        self.halt_reason = ""

    def clear_halt_for_reason(self, reason: str) -> bool:
        """Clear the halt only when ``halt_reason`` is still ``reason``.

        Returns True when this call cleared it. A different reason stays
        halted. The fill-timeout recovery path is the only caller.
        """
        if self.halt_reason != reason:
            return False
        self.halted = False
        self.halt_reason = ""
        return True

    # ── Session resume reconciliation (issue #79) ──

    def restore_confirmed_position(self) -> bool:
        """Reconcile guard state for a position inherited from a prior session.

        On session resume the bot re-adopts an open position it opened in a
        previous run (restored via ``broker.from_dict``). That entry was
        already confirmed last session — no fresh ``on_fill_confirmed`` will
        arrive from the COM reconnect. Without this reconciliation the guard
        (which was ``reset()`` on deploy) still believes no real entry exists:

          * ``real_entry_confirmed`` stays False, so every exit / force-close
            is SKIP_EXIT'd ("no real entry was confirmed") and the live
            position is stuck open until the user manually switches modes
            (issue #79 — the reported "平倉單沒帶入" symptom).
          * any stale ``fill_pending`` (auto mode) would BLOCK_FILL_PENDING the
            exit and defer it forever, because the entry fill it is waiting on
            already happened in the previous session.

        Returns True if a stale ``fill_pending`` was cleared (for logging).
        """
        had_pending = self.fill_pending
        self.fill_pending = False
        self.fill_pending_type = ""
        self.real_entry_confirmed = True
        self._deferred_close = None
        return had_pending

    # ── Margin check ──

    @staticmethod
    def check_margin(available: float, required: int) -> tuple[bool, str]:
        """Check if available margin is sufficient for a new position.

        Only applies to entries. Exits bypass this check.
        Returns (allowed, reason).
        """
        if required > 0 and available < required:
            return False, f"insufficient margin: available {available:,.0f} < required {required:,}"
        return True, ""

    # ── Daily loss limit ──

    def roll_day(self, day_key: str) -> bool:
        """Release a pause set on an earlier trading day.

        The release fires only on a key CHANGE, never on every poll, so a
        pause cannot be cleared mid-session. A pause set without a key is
        never released here (its day is unknown). Returns True if released.
        """
        if day_key and self.paused and self._pause_day_key                 and day_key != self._pause_day_key:
            self.paused = False
            self._pause_day_key = ""
            return True
        return False

    def update_pnl(self, net_pnl: int, day_key: str = "") -> bool:
        """Update daily P&L and check loss limit.

        ``day_key`` is the caller's ``trading_day_key(now)``. A pause from
        an earlier trading day is released first (:meth:`roll_day`), then
        the limit is re-checked against this ``net_pnl`` in the same call —
        so if the broker figure (``GetFutureRights`` net) has not rolled
        over yet, the guard re-pauses immediately, keyed to the new day,
        and no entry can open in between. Fail closed: the release is only
        as early as the broker's own reset. Omitting ``day_key`` keeps the
        old latch behaviour.

        Returns True if the limit was JUST triggered (for one-time logging).
        """
        self.roll_day(day_key)
        self._last_net_pnl = net_pnl
        if (self.daily_loss_limit > 0
                and net_pnl < -self.daily_loss_limit
                and not self.paused):
            self.paused = True
            self._pause_day_key = day_key
            return True  # just triggered
        return False

    # ── Decision engine ──

    # Decision constants
    BLOCK_ENTRY = "block_entry"              # daily loss limit
    SKIP_EXIT = "skip_exit"                  # no real position to close
    SEND_EXIT = "send_exit"                  # auto-send exit order
    SEND_ENTRY = "send_entry"                # auto-send entry (auto mode)
    CONFIRM_ENTRY = "confirm_entry"          # show dialog (semi-auto mode)
    BLOCK_FILL_PENDING = "block_fill_pending"  # waiting for prior fill
    BLOCK_HALTED = "block_halted"            # system halted after fill timeout
    BLOCK_LINK = "block_link"                # quote/reply not reconciled (#157)

    def decide(self, trading_mode: str, action: str, side: str) -> tuple[str, dict]:
        """Decide what to do with a simulated fill.

        This is the core decision function that _handle_semi_auto_order calls.
        Returns (decision, details) where decision is one of the constants above
        and details contains buy_sell, action_type, new_close.

        Args:
            trading_mode: "semi_auto" or "auto"
            action: "ENTRY_FILL", "TRADE_CLOSE", or "FORCE_CLOSE"
            side: "LONG" or "SHORT"
        """
        # Determine order direction
        if action == "ENTRY_FILL":
            buy_sell = 0 if side == "LONG" else 1
            action_type = "entry"
        else:
            buy_sell = 1 if side == "LONG" else 0  # reverse to close
            action_type = "exit"

        # Force-close: use sNewClose=1 (explicit close) instead of 2 (auto).
        # We KNOW a position exists (caller checked position_side), and auto
        # can misclassify close as open, causing error 980 (insufficient margin).
        if action == "FORCE_CLOSE":
            new_close = 1
        else:
            new_close = self.order_params(action_type)["new_close"]

        details = {
            "buy_sell": buy_sell,
            "action_type": action_type,
            "new_close": new_close,
        }

        # Fill confirmation gate (blocks entries and normal exits)
        # FORCE_CLOSE bypasses — user's emergency exit must not be blocked
        if action != "FORCE_CLOSE":
            if self.halted:
                details["reason"] = f"system halted: {self.halt_reason}"
                return self.BLOCK_HALTED, details

            if self.fill_pending:
                details["reason"] = (
                    f"waiting for {self.fill_pending_type} fill confirmation")
                return self.BLOCK_FILL_PENDING, details

        # Entry: link gate, then daily loss limit. Exits are not link-gated.
        # FORCE_CLOSE and TRADE_CLOSE keep the #168/#171 policy.
        if action == "ENTRY_FILL" and self.link_entries_blocked:
            details["reason"] = "link down: entries blocked until reply reconcile"
            return self.BLOCK_LINK, details

        if action == "ENTRY_FILL":
            allowed, reason = self.check_entry(trading_mode)
            if not allowed:
                details["reason"] = reason
                return self.BLOCK_ENTRY, details

            if trading_mode == "auto":
                return self.SEND_ENTRY, details
            return self.CONFIRM_ENTRY, details

        # Exit: check if real position exists
        allowed, reason = self.check_exit(action)
        if not allowed:
            details["reason"] = reason
            return self.SKIP_EXIT, details

        return self.SEND_EXIT, details

    # ── Order parameters ──

    @staticmethod
    def order_params(action_type: str) -> dict:
        """Return order parameters based on action type.

        - entry: IOC (cancel if no immediate fill), sNewClose=0 (new only)
        - exit:  ROD (stay until filled), sNewClose=2 (auto — avoids 980 if already flat)
        """
        if action_type == "entry":
            return {"trade_type": 1, "new_close": 0}  # IOC, new
        else:
            return {"trade_type": 0, "new_close": 2}  # ROD, auto (exchange decides)


def apply_resume_guard(
    guard: TradingGuard,
    *,
    position_open: bool,
    real_ok: bool,
    persisted: dict | None,
) -> dict:
    """Reconcile the guard on resume (issues #79 and #168).

    Returns ``{"cleared_stale": bool, "kept_inflight": bool}``.

    #79: an inherited open position whose real entry already happened must
    set ``real_entry_confirmed``, otherwise every exit is SKIP_EXIT. That
    reconcile also clears ``fill_pending`` — correct only when nothing
    in-flight was saved.

    #168: a persisted in-flight ``fill_pending`` / deferred close is put
    back afterwards. ``reset()`` at deploy has already wiped them; without
    the put-back an exit that was sent last session is sent again.
    Legacy sessions (``persisted is None``) keep the #79 clear.
    """
    cleared = False
    if position_open and real_ok:
        cleared = bool(guard.restore_confirmed_position())
    kept = False
    if isinstance(persisted, dict):
        guard.restore_inflight(persisted)
        kept = bool(persisted.get("fill_pending"))
        if kept:
            cleared = False
    return {"cleared_stale": cleared, "kept_inflight": kept}
