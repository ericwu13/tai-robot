"""Pure quote/reply reconnect machine for issue #157.

No Tk, no COM, no session clock. The host feeds events and a clock in,
and performs the ``BrokerPort`` calls this machine returns to on
``tick``. Event methods only queue flags. Every SKCOM call happens
from ``tick``, which does not sleep and does not block waiting for
3003 or OnComplete. After the process-start login the host calls
``adopt_after_process_login`` and does not call ``start``.

Vendor rules used here (CapitalAPI 2.13.57):

* §4-4-a — do not call EnterMonitor or LeaveMonitor inside OnConnection.
* §4-4-2 — subscribe only after STOCKS_READY (3003).
* §4-4-1 — LeaveMonitor drops every Solace link. Shutdown only.
* §4-3-h — on OnSolaceReplyDisconnect the underlying disconnect is not
  finished. Do not reconnect inside the event. Wait a few seconds,
  then ConnectByID.
* 3033 is the shared Solace session down, so both links go down and
  the reply link is reconnected first.
* 2003 (SK_WARNING_LOGIN_ALREADY) means the login is still valid.
* 9996 (SK_ERROR_UPDATE_API_REQUIRED) means this API build cannot log in.
* OnComplete (§4-3-c) means the reply backfill finished.

The IsConnected()==0 gate, the IsConnectedByID==0 gate, and the
single-in-flight rule are OUR safety design, not vendor rules. The
2.13.57 docs describe those two calls as state queries only.

Login runs once per process. A later login is allowed only after a
call returns a not-logged-in code (1xxx, the 1108 seen on 10-12) and
both links are down and idle. Three login failures, a stuck link, or
9996 enter DEGRADED: stay disconnected, alert, block entries, probe
``IsConnected`` every 60s, and wait for ``manual_reconnect``. While
the reply link is not READY, each degraded tick also reads
``IsConnectedByID`` so an already-up reply is noticed on the next
tick. That read is not the 60s probe. ``IsConnectedByID==1`` after a reply rebuild marks the reply up and
clears the degrade, but positions are not reconciled until OnComplete.
Entries stay blocked. If OnComplete does not arrive within the stuck
limit, the machine degrades again and alerts. ``IsConnectedByID==1``
on the 1108 wedge means the reply survived login: mark it up, keep
entries blocked, alert once that reconcile is still pending, and clear
the degrade and unreconciled clocks so that path does not re-degrade.
Do not call ConnectByID again.
``login_failures`` and ``api_update_required`` are not cleared by a
late OnComplete or by ``IsConnectedByID==1``. This machine never
restarts the process. The vendor note that five login failures
require an API restart is deliberately not followed.
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime, timedelta
from enum import Enum

from src.live.broker_port import BrokerPort


# OnConnection kinds. 3001/3002 are intermediate "up" events, not drops.
KIND_REPLY = 3001
KIND_QUOTE = 3002
KIND_READY = 3003
KIND_CONN_ERROR = 3021
KIND_SOLACE_DOWN = 3033

LOGIN_ALREADY = 2003
API_UPDATE_REQUIRED = 9996


class LinkPhase(Enum):
    IDLE = "idle"
    READY = "ready"
    DOWN = "down"
    CONNECTING = "connecting"


class LoginPhase(Enum):
    NOT_LOGGED_IN = "not_logged_in"
    LOGGED_IN = "logged_in"
    DEGRADED = "degraded"


@dataclass(frozen=True)
class MachineRules:
    """Each flag defaults to the safe rule. One mutant flips one flag.

    The flags are the rules under test. Turning one off makes ``tick``
    or an event method perform the call the fake SKCOM faults on.
    """

    events_flag_only: bool = True
    subscribe_after_3003: bool = True
    solace_3033_both_links_reply_first: bool = True
    leave_monitor_reconnect_forbidden: bool = True
    login_once: bool = True
    logout_forbidden: bool = True
    quote_is_connected_gate: bool = True
    enter_once_while_connecting: bool = True
    reply_settle: bool = True
    reply_is_connected_by_id_gate: bool = True
    one_link_at_a_time: bool = True
    orders_after_complete_and_reconcile: bool = True
    degraded_instead_of_restart: bool = True
    # A finished or degraded 3033 must not authorize the next one.
    reset_3033_episode: bool = True
    # One ConnectByID until OnComplete. No retry while that call is in flight.
    reply_connect_once_until_complete: bool = True
    # 3021 → 1108 → login OK, reply still down, no disconnect event:
    # one settle, then one ConnectByID. Mutant connects immediately.
    stuck_after_login_recovery: bool = True
    # Manual Reconnect restarts the stuck window instead of ConnectByID.
    manual_reconnect_clears_stuck: bool = True
    # Reply still down, and no 3033/1108 clock is running: arm one.
    # Do not ConnectByID while the previous rebuild has no OnComplete.
    manual_reconnect_arms_reply_stuck: bool = True
    # Late OnComplete after degrade marks reply up. No second ConnectByID.
    late_complete_without_reconnect: bool = True
    # IsConnectedByID==1 after degrade marks reply up. No ConnectByID.
    connected_id_without_reconnect: bool = True
    # Manual Reconnect on the login wedge waits out settle, then one connect.
    manual_login_wedge_settles: bool = True
    # 1108 wedge ConnectByID only when IsConnectedByID==0. Same gate as
    # the disconnect path. Mutant connects while the reply link is up.
    login_wedge_id_gate: bool = True
    # IsConnectedByID==1 is not OnComplete. Do not reconcile until then.
    # Mutant reconciles immediately and the fake rejects it.
    id_up_waits_for_complete: bool = True
    # Manual Reconnect restarts the unreconciled stuck window from the
    # press. The clock stays set until OnComplete. Mutant leaves it
    # expired, so the next tick degrades again.
    manual_reconnect_restarts_unreconciled: bool = True
    # 1108 wedge waits out backoff before ConnectByID, same as the
    # disconnect path. Mutant connects during the backoff.
    login_wedge_backoff: bool = True
    # A pending OnComplete on a READY unreconciled reply is reconciled
    # from _honor_unreconciled. Mutant skips that and resumes orders.
    honor_unreconciled_pending: bool = True
    # That OnComplete is not dropped before the reconcile. Mutant clears
    # the clock and the pending flag, then resumes orders.
    honor_unreconciled_keeps_pending: bool = True
    # 1108 wedge and IsConnectedByID==1: the reply survived. Mark it up.
    # Mutant calls ConnectByID again.
    wedge_id_up_without_reconnect: bool = True
    # That surviving reply does not unblock entries before a reconcile.
    # Mutant clears the block and reconciles before OnComplete.
    entries_blocked_until_reconcile: bool = True
    # IsConnectedByID==1 on the 1108 wedge is honored on this tick.
    # Mutant only arms the stuck clock and waits out stuck_limit.
    wedge_id_up_immediate: bool = True


@dataclass
class LinkMachineConfig:
    """Timeouts. The reply settle matches §4-3-h ("a few seconds").

    ``quote_settle_s``, ``connecting_timeout_s``, ``stuck_limit_s`` and
    the probe interval are OUR timing choices. They are not a session
    clock and they do not special-case the open.
    """

    user_id: str = "USER"
    quote_settle_s: float = 5.0
    reply_settle_s: float = 10.0
    connecting_timeout_s: float = 60.0
    stuck_limit_s: float = 300.0
    probe_interval_s: float = 60.0
    login_failure_cap: int = 3
    login_retry_s: float = 5.0


@dataclass
class _Queued:
    name: str
    now: datetime
    kind: int = 0
    code: int = 0


@dataclass
class LinkStateMachine:
    """Quote link, reply link, and login, driven by flags plus ``tick``."""

    port: BrokerPort
    config: LinkMachineConfig = field(default_factory=LinkMachineConfig)
    rules: MachineRules = field(default_factory=MachineRules)

    quote: LinkPhase = LinkPhase.IDLE
    reply: LinkPhase = LinkPhase.IDLE
    login: LoginPhase = LoginPhase.NOT_LOGGED_IN

    degraded: bool = False
    degraded_reason: str = ""
    # Last degraded-probe ``IsConnected`` value. The host's one-shot
    # quote resubscribe reads this. The probe still never calls
    # EnterMonitor, LeaveMonitor, ConnectByID, or Login.
    last_quote_is_connected: int | None = None
    entries_blocked: bool = False
    orders_paused: bool = True
    reply_reconciled: bool = False
    login_failures: int = 0
    alerts: list[str] = field(default_factory=list)

    _started: bool = False
    _shut_down: bool = False
    _login_permitted: bool = False
    _login_recovery: bool = False
    _next_login_at: datetime | None = None
    _backoff_until: datetime | None = None

    _inbox: list[_Queued] = field(default_factory=list)
    _saw_3033: bool = False
    _solace_down_at: datetime | None = None
    _saw_reply_disconnect: bool = False
    _reply_down_at: datetime | None = None
    _quote_down_at: datetime | None = None
    # Host-supplied instant. While ``now`` is earlier, a quote-down
    # does not call EnterMonitor and does not run the stuck timer.
    # This machine has no session clock; the host passes the instant.
    _quote_enter_not_before: datetime | None = None
    # The session open a timeout hold was waiting for. Survives the
    # moment ``_quote_enter_not_before`` is cleared so a later tick can
    # still tell a fresh tick from one that arrived during the gap.
    _quote_hold_open_at: datetime | None = None
    # While ``now`` is earlier, the stuck clock does not run.
    # EnterMonitorLONG is not blocked by this field.
    _quote_stuck_not_before: datetime | None = None
    # Market time of the latest fresh tick, supplied by the host.
    _fresh_tick_at: datetime | None = None
    # One log per READY episode for a repeated 3003.
    _logged_duplicate_3003: bool = False
    # Set only by note_quote_not_ready (the 15s 3002 timeout). Other
    # downs (3021, 3033, watchdog) and manual Reconnect clear it so
    # they keep the in-gap #178 behavior.
    _quote_timeout_hold: bool = False
    _quote_connect_started_at: datetime | None = None
    _reply_connect_started_at: datetime | None = None
    _pending_3003: bool = False
    _pending_complete: bool = False
    _quote_stuck_since: datetime | None = None
    _reply_stuck_since: datetime | None = None
    _last_probe_at: datetime | None = None
    _reply_awaiting_complete: bool = False
    _down_without_reply_event_since: datetime | None = None
    _login_wedge_settle_at: datetime | None = None
    _settle_before_stuck: bool = False
    # Set when IsConnectedByID==1 recovered the reply without OnComplete.
    # Entries stay blocked until OnComplete reconciles, or until this
    # clock hits stuck_limit and we degrade again.
    _unreconciled_since: datetime | None = None
    _reconcile_pending_noted: bool = False
    # A poll of 0 owns the next ConnectByID. ``_kick_reply`` must not
    # send another. Cleared when the reply is ready or OnComplete lands.
    _poller_owns_connect: bool = False

    # ── events: flags only ───────────────────────────────────────────

    def on_connection(self, kind: int, code: int, now: datetime) -> None:
        """Queue an OnConnection kind. Does not call the broker.

        §4-4-a: EnterMonitor and LeaveMonitor must not run here. The
        main loop (`tick`) is the only place that calls them.
        """
        self._inbox.append(_Queued("connection", now, kind, code))
        if not self.rules.events_flag_only:
            # Mutant: call EnterMonitor from the event, which §4-4-a forbids.
            self.port.enter_monitor()

    def on_solace_reply_disconnect(self, now: datetime) -> None:
        """Queue OnSolaceReplyDisconnect. §4-3-h: do not reconnect here."""
        self._inbox.append(_Queued("reply_disconnect", now))

    def on_complete(self, now: datetime) -> None:
        """Queue OnComplete (§4-3-c). Orders stay paused until ``tick``."""
        self._inbox.append(_Queued("complete", now))

    def note_quote_not_ready(
        self,
        now: datetime,
        *,
        enter_not_before: datetime | None = None,
        release_at: datetime | None = None,
    ) -> None:
        """A 3002 was not followed by 3003. The quote is not ready.

        Flags only. No broker call, so this is not a LeaveMonitor, a
        login, or a process restart, and it does not pause orders.
        Exits stay ungated. New entries block because the quote is no
        longer READY (``entries_blocked`` stays set until both links
        are up again).

        The next ``tick`` runs the existing quote-down path: wait out
        ``quote_settle_s``, then EnterMonitorLONG only when
        IsConnected()==0. ``enter_not_before`` is the host's hold.
        Until that instant this tick does not call EnterMonitorLONG
        and does not run the stuck timer, so a closed gap cannot
        reach DEGRADED. Passing None means the settle starts from
        this mark.

        ``release_at`` is set only for an open-session mark-down. A
        fresh tick at or after that instant restores READY. A closed
        gap passes the host's hold: the next open, or max(now, that
        open minus the closed-gap lead) when IsConnected()==0. The
        last minute before the open is separate and still passes the
        open. None only when the host has no next open. A tick before
        the hold cannot restore.
        IsConnected() is not read here.

        Refuses unless the quote is READY. A CONNECTING or DOWN quote
        is a #178 attempt already in progress (or one already marked
        down). This does not clear ``_pending_3003`` or
        ``_quote_connect_started_at``: a late 3003 must still be
        honored, and an in-progress attempt keeps its own clock.
        """
        if self.quote != LinkPhase.READY:
            return
        self.quote = LinkPhase.DOWN
        self._quote_stuck_since = None
        self._quote_down_at = now
        self._quote_enter_not_before = enter_not_before
        # Open session passes release_at=now and no enter_not_before,
        # so the next fresh tick can restore. A closed gap passes the
        # host's hold: the next open, or max(now, open minus the lead).
        # The anchor is the restore state. The other three fields are
        # the enter-hold and the stuck pause; clearing them must not
        # clear a due anchor, and a full end clears all four together.
        self._quote_hold_open_at = enter_not_before or release_at
        self._quote_timeout_hold = True
        self._logged_duplicate_3003 = False
        self.entries_blocked = True

    def hold_quote_enter_until(self, when: datetime) -> None:
        """Pause EnterMonitor and the stuck timer until ``when``.

        Only a quote-down marked by ``note_quote_not_ready``. A 3021,
        3033, or manual Reconnect does not take this hold. A CONNECTING
        attempt keeps its own 3003 wait. Does not clear ``_pending_3003``
        or the connect-start clock. A hold that is already at least
        ``when`` is left alone, including its stuck clock.
        """
        if not self._quote_timeout_hold:
            return
        if self._shut_down or self.quote != LinkPhase.DOWN:
            return
        current = self._quote_enter_not_before
        if current is not None and current >= when:
            return
        self._quote_enter_not_before = when
        self._quote_hold_open_at = when
        self._quote_stuck_since = None

    def start(self, now: datetime) -> None:
        """Process start. One LoginSetQuote. No link calls."""
        if self._started:
            return
        self._started = True
        self._login_permitted = True
        self._attempt_login(now)

    def adopt_after_process_login(self, now: datetime) -> None:
        """Take over a process that already logged in and opened both links.

        ``_do_login`` has already called LoginSetQuote, ConnectByID, and
        EnterMonitorLONG. This does not call ``start`` and does not call
        the port, so it does not log in again.

        The state is what ``start`` plus those two link calls would have
        left, without a second login:

        * logged in, and a later ``start`` is a no-op
        * a later 1xxx recovery may still log in
        * quote CONNECTING (EnterMonitorLONG already issued, waiting for 3003)
        * reply CONNECTING and awaiting OnComplete (ConnectByID already issued)

        Entries stay paused until that OnComplete reconciles. If it never
        arrives, the reply stays paused until ``stuck_limit`` and the
        machine degrades. Recovery is ``manual_reconnect`` or an operator
        restart. A second call does nothing: it must not restart that clock.
        """
        if self._shut_down or self._started:
            return
        self.login = LoginPhase.LOGGED_IN
        self._started = True
        self._login_permitted = True
        self.quote = LinkPhase.CONNECTING
        self._quote_connect_started_at = now
        self.reply = LinkPhase.CONNECTING
        self._reply_connect_started_at = now
        self._reply_awaiting_complete = True
        self._pending_complete = False
        self.orders_paused = True
        self.reply_reconciled = False
        self.entries_blocked = False

    def note_polled_down(self, now: datetime) -> None:
        """IsConnectedByID==0. Same pause as a reply disconnect. No port call.

        The poller asks :meth:`may_poll_connect` before the one
        ConnectByID. An already in-flight rebuild stays in flight so a
        poll of 0 is not permission to call again. Logout is not a
        reply-poll operation.
        """
        inflight = self._reply_awaiting_complete
        started = self._reply_connect_started_at
        self._saw_reply_disconnect = True
        if not inflight:
            self._reply_down_at = now
        self.reply = LinkPhase.DOWN
        self.reply_reconciled = False
        self.orders_paused = True
        self.entries_blocked = True
        self._pending_complete = False
        self._reply_stuck_since = None
        self._down_without_reply_event_since = None
        self._unreconciled_since = None
        self._poller_owns_connect = True
        self._reply_awaiting_complete = inflight
        self._reply_connect_started_at = started if inflight else None

    def note_polled_ready(self, now: datetime) -> None:
        """IsConnectedByID==1. Reply READY, no ConnectByID, no reconcile call.

        The event-driven un-degrade path keeps entries blocked until
        OnComplete, because that callback is what reconciles. This poll
        is the mitigation for a sink that never delivers OnComplete, so
        READY lifts the entry pause (``orders_paused``) without calling
        ``reconcile_positions`` or ``release_orders``. Quote readiness is
        still required before entries actually open.
        """
        del now
        if self._terminal_degrade():
            return
        self.reply = LinkPhase.READY
        self.reply_reconciled = True
        self.orders_paused = False
        self.entries_blocked = False
        self._reply_awaiting_complete = False
        self._reply_connect_started_at = None
        self._pending_complete = False
        self._unreconciled_since = None
        self._reply_down_at = None
        self._poller_owns_connect = False
        # Leave ``degraded`` alone. Quote-stuck (#203) stays degraded
        # until ticks resume; this poll must not clear that. Reply READY
        # still lifts ``orders_paused``. ``entries_allowed`` stays false
        # while the machine is degraded, so a stuck quote is not opened.

    def shutdown(self, now: datetime) -> None:
        """User shutdown. The only ``LeaveMonitor`` call site.

        §4-4-1: LeaveMonitor drops every Solace link, quote and reply.
        Reconnect never reaches this method.
        """
        del now
        if self._shut_down:
            return
        self._shut_down = True
        self.port.leave_monitor()
        self.quote = LinkPhase.DOWN
        self.reply = LinkPhase.DOWN
        self.orders_paused = True
        self._pending_3003 = False

    def manual_reconnect(self, now: datetime) -> None:
        """Leave DEGRADED and re-enter this same machine.

        No LeaveMonitor, no Login, no process restart. The next
        ``tick`` follows the same gates as any other attempt.

        ``entries_blocked`` stays set until both links are up and
        positions have been reconciled. A ConnectByID that is still
        waiting for OnComplete is not sent again. The 1108 wedge,
        which can miss OnSolaceReplyDisconnect, waits out the reply
        settle from this press and then sends one ConnectByID.

        A READY reply that is still waiting for OnComplete keeps
        ``_unreconciled_since``. The press restarts that window from
        now. It does not clear it.
        """
        # Lift the enter-hold so this press is not swallowed, including
        # before DEGRADED. DEGRADED ends the whole timeout episode. A
        # tick-restore anchor that is already due stays. While the quote
        # is DOWN and not DEGRADED, a future anchor stays too, and the
        # stuck-clock pause stays with it.
        self._lift_quote_enter_hold(now)
        if not self.degraded:
            return
        self.degraded = False
        self.degraded_reason = ""
        self._quote_stuck_since = None
        self._reply_stuck_since = None
        self.login_failures = 0
        self._next_login_at = None
        if self.login == LoginPhase.DEGRADED:
            self.login = LoginPhase.NOT_LOGGED_IN
            self._login_permitted = True
        self.orders_paused = not (
            self.reply == LinkPhase.READY and self.reply_reconciled
        )
        if self.quote == LinkPhase.CONNECTING:
            self.quote = LinkPhase.DOWN
            if self._quote_down_at is None:
                self._quote_down_at = now
        # The stuck window that just fired must not still be expired.
        # Restart it from this press. Do not call ConnectByID here.
        if not self.rules.manual_reconnect_clears_stuck:
            self.port.connect_reply(self.config.user_id)
            return
        if self._unreconciled_since is not None:
            if not self.rules.manual_reconnect_restarts_unreconciled:
                # Mutant: leave the expired clock. The next tick
                # re-degrades, and this call hits a reply that is up.
                self.port.connect_reply(self.config.user_id)
                return
            self._unreconciled_since = now
        if self._saw_3033:
            self._solace_down_at = now
        if self._down_without_reply_event_since is not None:
            self._down_without_reply_event_since = now
        self._arm_reply_stuck_after_manual(now)

    def clear_stuck_after_ticks(self) -> str | None:
        """Live ticks after the one recovery attempt. Clears stuck DEGRADED.

        Does not call the broker: no LeaveMonitor, EnterMonitor, Login,
        logout, or ConnectByID. Other degrade reasons stay. A quote that
        was abandoned while ``IsConnected`` was still 1 or 2 is marked
        READY so the next tick does not start another stuck window.
        The 3002 timeout hold and its defer-until timestamp are cleared.
        Entries open only when the reply is already reconciled.
        """
        if not self.degraded or self.degraded_reason != "stuck":
            return None
        self.degraded = False
        self.degraded_reason = ""
        self._quote_stuck_since = None
        # A timeout hold must not survive this recovery. A later
        # non-timeout drop in a closed gap would otherwise wait until
        # the next open.
        self._end_quote_timeout()
        if self.quote != LinkPhase.READY:
            self.quote = LinkPhase.READY
            self._pending_3003 = False
            self._quote_connect_started_at = None
        if (
            self.quote == LinkPhase.READY
            and self.reply == LinkPhase.READY
            and self.reply_reconciled
        ):
            self.entries_blocked = False
            self.orders_paused = False
        alert = "RECOVERED: ticks resumed after quote resubscribe"
        self.alerts.append(alert)
        return alert

    def snapshot(self) -> dict:
        """State a later heartbeat can publish. This method writes nothing."""
        return {
            "quote": self.quote.value,
            "reply": self.reply.value,
            "login": self.login.value,
            "degraded": self.degraded,
            "degraded_reason": self.degraded_reason,
            "entries_blocked": self.entries_blocked,
            "orders_paused": self.orders_paused,
            "login_failures": self.login_failures,
            "alerts": list(self.alerts),
        }

    # ── main loop ────────────────────────────────────────────────────

    def tick(self, now: datetime) -> None:
        """One non-blocking step. At most one link call, unless a mutant
        turns the single-in-flight rule off.
        """
        if self._shut_down:
            return
        self._tick_body(now)
        if not self.degraded:
            self._honor_unreconciled(now)
        if not self.degraded:
            self._maybe_unblock_entries()

    def _tick_body(self, now: datetime) -> None:
        if self.degraded:
            self._drain(now)
            if not self._recover_late_reply(now):
                self._probe(now)
                return

        self._drain(now)
        self._forbidden_reconnect_calls()

        if self._needs_login():
            self._attempt_login(now)
            return

        if self.login != LoginPhase.LOGGED_IN:
            return

        # OUR safety design, not a vendor rule: one SKCOM link
        # transition in flight at a time. A reply rebuild must not
        # overlap EnterMonitorLONG (the 10-12 / 10-22 race).
        if self.reply == LinkPhase.CONNECTING and self.rules.one_link_at_a_time:
            self._service_reply(now)
            return
        # A 3003 is READY even if the quote was marked DOWN, or the
        # pending flag was the only thing left. Do this before another
        # EnterMonitorLONG, which would clear the flag.
        if self._pending_3003:
            self._finish_quote_ready()
            return
        if self.quote == LinkPhase.CONNECTING and self.rules.one_link_at_a_time:
            self._service_quote(now)
            return

        if self.reply in (LinkPhase.IDLE, LinkPhase.DOWN):
            self._kick_reply(now)
            if self.rules.one_link_at_a_time or self.reply == LinkPhase.CONNECTING:
                if self.rules.one_link_at_a_time:
                    return
        if self.quote in (LinkPhase.IDLE, LinkPhase.DOWN):
            self._start_quote(now)

    # ── drain ────────────────────────────────────────────────────────

    def _drain(self, now: datetime) -> None:
        queued = self._inbox
        self._inbox = []
        for event in queued:
            self._apply(event, now)

    def _apply(self, event: _Queued, now: datetime) -> None:
        del now
        if event.name == "reply_disconnect":
            self._saw_reply_disconnect = True
            self._reply_down_at = event.now
            self.reply = LinkPhase.DOWN
            self.reply_reconciled = False
            self.orders_paused = True
            self._pending_complete = False
            self._reply_stuck_since = None
            self._reply_awaiting_complete = False
            self._down_without_reply_event_since = None
            self._unreconciled_since = None
            return
        if event.name == "complete":
            # A 3033 (or a fresh disconnect) already ended the episode.
            # OnComplete from that torn-down ConnectByID is stale: the
            # fake world has not seen it, and reconciling would be a
            # lie. Honor it only for the connect still in flight, or
            # for a READY reply that IsConnectedByID brought up and
            # that still owes a reconcile.
            if self._complete_is_actionable():
                self._pending_complete = True
            return
        if event.name != "connection":
            return
        kind, code, at = event.kind, event.code, event.now
        if kind == KIND_SOLACE_DOWN:
            self._saw_3033 = True
            self.quote = LinkPhase.DOWN
            self._quote_down_at = at
            self._end_quote_timeout()
            self._pending_3003 = False
            self._quote_stuck_since = None
            self._logged_duplicate_3003 = False
            self.orders_paused = True
            # 3033 is the shared Solace session. Both links go down.
            # Reply reconnects first, and only after a fresh
            # OnSolaceReplyDisconnect plus the §4-3-h settle. A disconnect
            # left over from the previous episode does not count.
            if self.rules.reset_3033_episode:
                self._solace_down_at = at
                self._saw_reply_disconnect = False
                self._reply_down_at = None
                self._reply_awaiting_complete = False
                self._down_without_reply_event_since = None
                self._unreconciled_since = None
            elif self._solace_down_at is None:
                self._solace_down_at = at
            if self.rules.solace_3033_both_links_reply_first:
                self.reply = LinkPhase.DOWN
                self.reply_reconciled = False
                self._pending_complete = False
                self._unreconciled_since = None
            return
        if kind == KIND_CONN_ERROR:
            self.quote = LinkPhase.DOWN
            self._quote_down_at = at
            self._end_quote_timeout()
            self._pending_3003 = False
            self._quote_stuck_since = None
            self._logged_duplicate_3003 = False
            # A new quote drop is a new observation. An earlier
            # login-recovery clock must not already be expired.
            if self._down_without_reply_event_since is not None:
                self._down_without_reply_event_since = at
            return
        if kind == KIND_READY and code == 0:
            # A second 3003 on a link that is already READY must not
            # subscribe again. That reruns the host resubscribe and
            # opens another history-replay window.
            if self.quote == LinkPhase.READY:
                if not self._logged_duplicate_3003:
                    self._logged_duplicate_3003 = True
                    self.alerts.append("3003 ignored: quote already READY")
                return
            # Honored on the next tick from any phase, not only CONNECTING.
            self._pending_3003 = True
            return
        if kind == KIND_QUOTE and code == 0:
            # 3002 is intermediate. It is not STOCKS_READY and not a drop.
            if (
                not self.rules.subscribe_after_3003
                and self.quote == LinkPhase.CONNECTING
            ):
                self.port.subscribe_quotes()
            return
        if kind == KIND_REPLY and code == 0:
            # 3001 is intermediate. It is not OnComplete.
            return

    def _forbidden_reconnect_calls(self) -> None:
        if not self._reconnect_in_progress():
            return
        if not self.rules.leave_monitor_reconnect_forbidden:
            self.port.leave_monitor()
        if not self.rules.logout_forbidden:
            self.port.logout()
        if not self.rules.login_once and self.login == LoginPhase.LOGGED_IN:
            self.port.login()

    def _reconnect_in_progress(self) -> bool:
        return (
            self.quote == LinkPhase.DOWN
            or self.reply == LinkPhase.DOWN
            or self._saw_3033
        )

    # ── login ────────────────────────────────────────────────────────

    def _needs_login(self) -> bool:
        if self.login == LoginPhase.LOGGED_IN:
            return False
        idle = (
            self.quote != LinkPhase.CONNECTING
            and self.reply != LinkPhase.CONNECTING
        )
        if not idle:
            return False
        if self._login_recovery:
            both_down = self.quote in (LinkPhase.IDLE, LinkPhase.DOWN) and (
                self.reply in (LinkPhase.IDLE, LinkPhase.DOWN)
            )
            return both_down
        return self._login_permitted and self.login == LoginPhase.NOT_LOGGED_IN

    def _attempt_login(self, now: datetime) -> None:
        if self.login_failures >= self.config.login_failure_cap:
            self._degrade(now, "login_failures")
            return
        if self._next_login_at is not None and now < self._next_login_at:
            return
        code = self.port.login()
        if code in (0, LOGIN_ALREADY):
            # 2003: already logged in. Success. Do not tear anything down.
            self.login = LoginPhase.LOGGED_IN
            self._login_recovery = False
            self._login_permitted = True
            self.login_failures = 0
            self._arm_stuck_if_links_down_without_reply_event(now)
            return
        if code == API_UPDATE_REQUIRED:
            self.login = LoginPhase.DEGRADED
            self._degrade(now, "api_update_required")
            return
        self.login_failures += 1
        self.login = LoginPhase.NOT_LOGGED_IN
        # Vendor: wait 5s between login failures. We stop at 3 and do
        # not restart the process (the vendor's fifth-failure restart
        # is the thing this machine refuses).
        self._next_login_at = now + timedelta(seconds=self.config.login_retry_s)
        if self.login_failures >= self.config.login_failure_cap:
            self.login = LoginPhase.DEGRADED
            self._login_permitted = False
            self._degrade(now, "login_failures")

    def _mark_login_lost(self) -> None:
        self.login = LoginPhase.NOT_LOGGED_IN
        self._login_recovery = True
        self._login_permitted = False
        self.orders_paused = True
        self.reply_reconciled = False
        if self._saw_3033 or self._saw_reply_disconnect or self.reply != LinkPhase.IDLE:
            self.reply = LinkPhase.DOWN
            self.quote = LinkPhase.DOWN
        else:
            self.reply = LinkPhase.IDLE
            self.quote = LinkPhase.IDLE

    # ── reply link ───────────────────────────────────────────────────

    def may_poll_connect(self, now: datetime) -> bool:
        """Whether the poller may send the one ConnectByID. No port call.

        Refuses while a reply rebuild is in flight, while quote
        EnterMonitor is in flight, or before the reply settle has
        elapsed. On permit, records the call as in flight. OnComplete
        or a poll of 1 releases it.
        """
        if self._shut_down or self._reply_awaiting_complete:
            return False
        if self.quote == LinkPhase.CONNECTING:
            return False
        anchor = self._reply_down_at
        if anchor is None:
            return False
        if self.rules.reply_settle:
            elapsed = (now - anchor).total_seconds()
            if elapsed < self.config.reply_settle_s:
                return False
        self._reply_awaiting_complete = True
        self.reply = LinkPhase.CONNECTING
        self._reply_connect_started_at = now
        self._pending_complete = False
        return True

    def note_poll_connect_timeout(self, now: datetime) -> None:
        """The poller's ConnectByID was not released. Degrade. Do not retry."""
        self._degrade(now, "reply_connect_timeout")

    def _kick_reply(self, now: datetime) -> None:
        # The poller owns ConnectByID after a poll of 0. Do not send
        # another from tick. A pending OnComplete still finishes.
        if self._poller_owns_connect:
            if (
                self._reply_awaiting_complete
                and self._pending_complete
            ):
                self._finish_reply()
                self._clear_reply_stuck_clocks()
            return
        # OUR safety design, not a vendor rule: ConnectByID was already
        # accepted and OnComplete has not arrived. Do not call it again.
        if (
            self._reply_awaiting_complete
            and self.rules.reply_connect_once_until_complete
        ):
            if self._pending_complete:
                self._finish_reply()
                self._clear_reply_stuck_clocks()
                return
            self._maybe_stuck_waiting_for_reply_event(now)
            self._maybe_stuck_after_login_recovery(now)
            return
        initial = (
            self.reply == LinkPhase.IDLE
            and not self._saw_reply_disconnect
            and not self._saw_3033
        )
        if not initial:
            if not self._saw_reply_disconnect or self._reply_down_at is None:
                if self._login_wedge_connect(now):
                    return
                self._maybe_stuck_waiting_for_reply_event(now)
                self._maybe_stuck_after_login_recovery(now)
                return
            elapsed = (now - self._reply_down_at).total_seconds()
            # §4-3-h: the disconnect is not finished. Wait out the settle
            # before ConnectByID. The timer is the vendor rule.
            if self.rules.reply_settle and elapsed < self.config.reply_settle_s:
                return
            # OUR safety design, not a vendor rule. §4-3-3 only defines
            # IsConnectedByID as a state query. We refuse ConnectByID
            # while that query is not 0.
            if self.rules.reply_is_connected_by_id_gate:
                state = self.port.is_connected_by_id(self.config.user_id)
                if state != 0:
                    self._track_reply_stuck(now, state)
                    return
                self._reply_stuck_since = None
        if self._backoff_until is not None and now < self._backoff_until:
            return
        code = self.port.connect_reply(self.config.user_id)
        if not self._accept_link_code(code, now):
            return
        self.reply = LinkPhase.CONNECTING
        self._reply_connect_started_at = now
        self._pending_complete = False
        self._reply_awaiting_complete = True
        if not self.rules.one_link_at_a_time:
            # Mutant: start the quote link while ConnectByID is in flight.
            self.port.enter_monitor()

    def _service_reply(self, now: datetime) -> None:
        if self._pending_complete:
            self._finish_reply()
            return
        elapsed = (now - self._reply_connect_started_at).total_seconds()
        state = self.port.is_connected_by_id(self.config.user_id)
        if state in (1, 2):
            self._track_reply_stuck(now, state)
            if self.degraded:
                return
        else:
            self._reply_stuck_since = None
        if self.rules.reply_connect_once_until_complete:
            # Stay in CONNECTING until OnComplete. IsConnectedByID==0
            # is not permission to call ConnectByID again.
            if elapsed >= self.config.stuck_limit_s:
                self._degrade(now, "stuck")
            return
        if elapsed >= self.config.connecting_timeout_s:
            # Mutant: a second ConnectByID while the first is still open.
            self.port.connect_reply(self.config.user_id)

    def _finish_reply(self) -> None:
        if self.rules.orders_after_complete_and_reconcile:
            self.port.reconcile_positions()
            self.port.release_orders()
            self.reply_reconciled = True
            self.orders_paused = False
        else:
            self.port.release_orders()
        self.reply = LinkPhase.READY
        self._pending_complete = False
        self._reply_connect_started_at = None
        self._reply_awaiting_complete = False
        self._reply_stuck_since = None
        self._down_without_reply_event_since = None
        self._login_wedge_settle_at = None
        self._settle_before_stuck = False
        self._unreconciled_since = None
        self._reconcile_pending_noted = False
        self._poller_owns_connect = False
        # A 3003 can finish the quote while this reply is still down.
        # That call cannot clear the 3033 episode. Clear it now that
        # the reply is READY, including when the quote finished first.
        self._maybe_finish_solace_episode()

    def _complete_is_actionable(self) -> bool:
        """OnComplete still belongs to this episode.

        After 3033 clears the in-flight connect, a late OnComplete is
        ignored. A READY reply that came up via IsConnectedByID==1 is
        still waiting for this callback so it can reconcile.
        """
        if self._reply_awaiting_complete or self.reply == LinkPhase.CONNECTING:
            return True
        return self.reply == LinkPhase.READY and not self.reply_reconciled

    def _maybe_stuck_waiting_for_reply_event(self, now: datetime) -> None:
        """3033 with no OnSolaceReplyDisconnect cannot move either link.

        OUR safety design: do not invent a ConnectByID to get unstuck.
        """
        if not self._saw_3033 or self._solace_down_at is None:
            return
        waited = (now - self._solace_down_at).total_seconds()
        if waited >= self.config.stuck_limit_s:
            self._degrade(now, "stuck")

    # ── quote link ───────────────────────────────────────────────────

    def _start_quote(self, now: datetime) -> None:
        if (
            self._saw_3033
            and self.rules.solace_3033_both_links_reply_first
            and self.reply != LinkPhase.READY
        ):
            return
        if self.reply == LinkPhase.DOWN and self.rules.one_link_at_a_time:
            return
        # The host can hold EnterMonitor until a later instant.
        # Do not read IsConnected and do not start
        # the stuck timer before it: stuck_limit across a closed gap
        # would DEGRADE and then wait for a manual Reconnect.
        # EnterMonitor in the minute before that instant is the #157 fault.
        hold = self._quote_enter_not_before
        if hold is not None and now < hold:
            self._quote_stuck_since = None
            return
        # At the open, and on later ticks while this timeout is still
        # held or the stuck clock is running: a fresh tick since the
        # open goes back to READY. IsConnected() is not that signal.
        # Anything else keeps the stuck path below.
        if self._restore_if_feed_healthy(now):
            return
        if hold is not None:
            self._quote_enter_not_before = None
        if self.quote == LinkPhase.DOWN and self._quote_down_at is not None:
            # OUR timing choice, not a vendor requirement. The vendor
            # timer is the reply settle (§4-3-h). Quote waits out its
            # own settle so a drop is not answered inside the event.
            waited = (now - self._quote_down_at).total_seconds()
            if waited < self.config.quote_settle_s:
                return
        # OUR safety design, not a vendor rule. The docs describe
        # IsConnected (§4-4-19, 0 = 斷線) and do not require this gate
        # or forbid re-entry. We call EnterMonitorLONG only when it is 0.
        if self.rules.quote_is_connected_gate:
            state = self.port.is_connected()
            if state != 0:
                self._track_quote_stuck(now, state)
                return
            self._quote_stuck_since = None
        code = self.port.enter_monitor()
        if not self._accept_link_code(code, now):
            return
        self.quote = LinkPhase.CONNECTING
        self._quote_connect_started_at = now
        self._pending_3003 = False
        self._quote_enter_not_before = None
        # A tick from before this call must not restore READY later.
        # The timeout hold and the stuck-clock pause stay while the
        # next open is still ahead, so a closed gap cannot DEGRADE.
        self._fresh_tick_at = None
        pause = self._quote_stuck_not_before
        if pause is None or now >= pause:
            self._end_quote_timeout()

    def _finish_quote_ready(self) -> None:
        """STOCKS_READY (3003). Subscribe and mark the quote READY.

        Runs from any phase. A late 3003 after the quote was marked
        DOWN, or after ``_pending_3003`` was the only record of it,
        still resubscribes. This does not call EnterMonitorLONG.
        """
        self._pending_3003 = False
        self.port.subscribe_quotes()
        self.quote = LinkPhase.READY
        self._quote_stuck_since = None
        self._quote_connect_started_at = None
        self._end_quote_timeout()
        self._logged_duplicate_3003 = False
        self._maybe_finish_solace_episode()

    def note_fresh_tick(self, when: datetime) -> None:
        """Market time of a fresh tick. The hold-release check reads it."""
        self._fresh_tick_at = when

    def pause_stuck_clock_until(self, when: datetime) -> None:
        """Do not run stuck_limit before ``when``.

        Only a quote-down marked by ``note_quote_not_ready``. Does not
        block EnterMonitorLONG. The host passes the next session open.
        """
        if not self._quote_timeout_hold or self._shut_down:
            return
        self._quote_stuck_not_before = when
        self._quote_stuck_since = None

    def _end_quote_timeout(self) -> None:
        """End the 3002 episode. The four fields clear together."""
        self._quote_timeout_hold = False
        self._quote_enter_not_before = None
        self._quote_hold_open_at = None
        self._quote_stuck_not_before = None

    def _lift_quote_enter_hold(self, now: datetime) -> None:
        """Drop the enter-hold and clear the timeout flag.

        A reconnect before DEGRADED keeps a tick-restore anchor that
        is already due. While the quote is DOWN and that anchor is
        not yet due, the anchor and the stuck-clock pause stay. Any
        other future anchor is lifted, and the stuck-clock pause
        with it. DEGRADED ends the episode.
        """
        if self.degraded:
            self._end_quote_timeout()
            return
        anchor = self._quote_hold_open_at
        self._quote_timeout_hold = False
        self._quote_enter_not_before = None
        # DOWN and the anchor is still ahead. Keep the anchor and the
        # stuck-clock pause. The enter-hold is already cleared.
        if (
            self.quote == LinkPhase.DOWN
            and anchor is not None
            and now < anchor
        ):
            return
        self._quote_stuck_not_before = None
        self._quote_hold_open_at = (
            anchor if anchor is not None and now >= anchor else None
        )

    def _restore_if_feed_healthy(self, now: datetime) -> bool:
        """Return to READY when a fresh tick arrived after the anchor.

        The anchor is the restore state. The enter-hold and the stuck
        pause are not a second vote. The release is the next session
        open, or the open-session mark-down itself. The tick is the
        only liveness signal. IsConnected() is not. No subscribe and
        no EnterMonitor. EnterMonitorLONG forgets a tick from before
        that call, so it cannot restore READY later.
        """
        # The anchor is the only restore state. The enter-hold and the
        # stuck pause cannot veto a tick that landed at or after it.
        release = self._quote_hold_open_at
        if release is None or now < release or self.degraded:
            return False
        tick_at = self._fresh_tick_at
        if tick_at is None or tick_at < release:
            return False
        self.quote = LinkPhase.READY
        self._quote_stuck_since = None
        self._end_quote_timeout()
        self._pending_3003 = False
        self._quote_connect_started_at = None
        self._logged_duplicate_3003 = False
        if (
            self.reply == LinkPhase.READY
            and self.reply_reconciled
            and not self.degraded
        ):
            self.entries_blocked = False
        self.alerts.append(
            "READY: quote hold released, tick after the open"
        )
        return True

    def _service_quote(self, now: datetime) -> None:
        if not self.rules.enter_once_while_connecting:
            # Mutant: call EnterMonitorLONG again while waiting for 3003.
            self.port.enter_monitor()
            return
        if not self.rules.subscribe_after_3003 and not self._pending_3003:
            # Mutant: subscribe before STOCKS_READY (§4-4-2).
            self.port.subscribe_quotes()
            return
        if self._pending_3003:
            # §4-4-2: subscribe only now, from the main loop, after 3003.
            self._finish_quote_ready()
            return
        elapsed = (now - self._quote_connect_started_at).total_seconds()
        state = self.port.is_connected()
        if state in (1, 2):
            # Still up or half-up. The only legal next call is another
            # EnterMonitorLONG, and only once IsConnected()==0. Until
            # then we wait. Past stuck_limit we stop and degrade.
            self._track_quote_stuck(now, state)
            return
        self._quote_stuck_since = None
        if elapsed >= self.config.connecting_timeout_s:
            self.quote = LinkPhase.DOWN
            if self._quote_down_at is None:
                self._quote_down_at = self._quote_connect_started_at or now

    # ── shared outcomes ──────────────────────────────────────────────

    def _accept_link_code(self, code: int, now: datetime) -> bool:
        if code in (0, LOGIN_ALREADY):
            return True
        if code == API_UPDATE_REQUIRED:
            self._degrade(now, "api_update_required")
            return False
        if 1000 <= code < 2000:
            self._mark_login_lost()
            return False
        self._backoff_until = now + timedelta(
            seconds=self.config.connecting_timeout_s
        )
        return False

    def _track_quote_stuck(self, now: datetime, state: int) -> None:
        pause = self._quote_stuck_not_before
        if pause is not None and now < pause:
            self._quote_stuck_since = None
            return
        if state not in (1, 2):
            self._quote_stuck_since = None
            return
        if self._quote_stuck_since is None:
            self._quote_stuck_since = now
            return
        held = (now - self._quote_stuck_since).total_seconds()
        if held >= self.config.stuck_limit_s:
            self._degrade(now, "stuck")

    def _track_reply_stuck(self, now: datetime, state: int) -> None:
        if state not in (1, 2):
            self._reply_stuck_since = None
            return
        if self._reply_stuck_since is None:
            self._reply_stuck_since = now
            return
        held = (now - self._reply_stuck_since).total_seconds()
        if held >= self.config.stuck_limit_s:
            self._degrade(now, "stuck")

    def _degrade(self, now: datetime, reason: str) -> None:
        if self.degraded:
            return
        self.degraded = True
        self.degraded_reason = reason
        # The previous episode's probe must not authorise a recovery
        # before this episode has read IsConnected for itself.
        self.last_quote_is_connected = None
        self.entries_blocked = True
        self.orders_paused = True
        self._login_permitted = False
        self._last_probe_at = now
        # Stay disconnected without LeaveMonitor. A half-up quote attempt
        # is abandoned in this machine only; the other link is left as it
        # is so a later manual Reconnect does not invent a reply teardown.
        if self.quote == LinkPhase.CONNECTING:
            self.quote = LinkPhase.DOWN
            if self._quote_down_at is None:
                self._quote_down_at = now
        if self.reply == LinkPhase.CONNECTING:
            self.reply = LinkPhase.DOWN
        self.alerts.append(
            f"DEGRADED {reason}: entries blocked; "
            f"probe IsConnected every {int(self.config.probe_interval_s)}s; "
            "manual Reconnect cannot recover stuck IsConnected!=0; "
            "headless auto-restarts once per open session when flat, "
            "or up to 3 times while holding, otherwise "
            "restart-keep (keeps the position)"
        )
        # This episode failed. A later 3033 has to see a new
        # OnSolaceReplyDisconnect and run the settle path again.
        if self.rules.reset_3033_episode:
            self._saw_reply_disconnect = False
            self._reply_down_at = None
            # Keep _reply_awaiting_complete. The ConnectByID that just
            # timed out is still in flight until OnComplete or a new
            # 3033. Clearing it here is what sent a second ConnectByID.
            self._solace_down_at = None
        if not self.rules.degraded_instead_of_restart:
            # Mutant: relaunch the process instead of staying down.
            self.port.restart_process()

    def _maybe_finish_solace_episode(self) -> None:
        """Both links are back. Forget this 3033 so the next one is new."""
        if not self._saw_3033 or self.reply != LinkPhase.READY:
            return
        if not self.rules.reset_3033_episode:
            return
        self._saw_3033 = False
        self._solace_down_at = None
        self._saw_reply_disconnect = False
        self._reply_down_at = None
        self._reply_awaiting_complete = False
        self._reply_stuck_since = None
        self._down_without_reply_event_since = None
        self._unreconciled_since = None

    def _arm_reply_stuck_after_manual(self, now: datetime) -> None:
        """Reply is down after the press. Arm a clock, and maybe a settle.

        A 3033 already restarted ``_solace_down_at``. A ConnectByID that
        is still waiting for OnComplete is not sent again. Otherwise
        this is the login wedge: the disconnect event may have been
        missed, so wait out the reply settle from this press, then one
        ConnectByID. Not on the press itself.
        """
        if self.reply != LinkPhase.DOWN or self._saw_3033:
            return
        if (
            self._reply_awaiting_complete
            and self.rules.reply_connect_once_until_complete
        ):
            if self._down_without_reply_event_since is not None:
                return
            if self.rules.manual_reconnect_arms_reply_stuck:
                self._down_without_reply_event_since = now
                return
            # Mutant: ConnectByID while that rebuild is still in flight.
            self.port.connect_reply(self.config.user_id)
            return
        if self._down_without_reply_event_since is None:
            self._down_without_reply_event_since = now
        if not self.rules.manual_login_wedge_settles:
            # Mutant: ConnectByID on the button press, inside the settle.
            self.port.connect_reply(self.config.user_id)
            return
        self._login_wedge_settle_at = now
        self._settle_before_stuck = True

    def _arm_stuck_if_links_down_without_reply_event(self, now: datetime) -> None:
        """3021 → EnterMonitor 1108 → login succeeded, reply still down.

        OnSolaceReplyDisconnect can be missed while login is down. Arm
        one reply settle, then one ConnectByID. Also arm the stuck
        clock so a connect that never completes still degrades.
        """
        if self.reply != LinkPhase.DOWN or self._saw_reply_disconnect or self._saw_3033:
            return
        if self.rules.stuck_after_login_recovery:
            if self._login_wedge_settle_at is None:
                self._login_wedge_settle_at = now
            if self._down_without_reply_event_since is None:
                self._down_without_reply_event_since = now
            return
        self.port.connect_reply(self.config.user_id)

    def _login_wedge_connect(self, now: datetime) -> bool:
        """Settle, then one ConnectByID, when the disconnect event was missed.

        Returns True when this tick belongs to that wait or that call.
        """
        if self._login_wedge_settle_at is None or self._saw_3033:
            return False
        if self._saw_reply_disconnect and self._reply_down_at is not None:
            return False
        elapsed = (now - self._login_wedge_settle_at).total_seconds()
        if elapsed < self.config.reply_settle_s:
            # A manual press asked for this connect. Do not declare the
            # link stuck before that one ConnectByID is sent.
            if not self._settle_before_stuck:
                self._maybe_stuck_after_login_recovery(now)
                if self.degraded:
                    return True
            return True
        # OUR safety design, not a vendor rule. The 1108 wedge uses the
        # same one-in-flight, backoff, and IsConnectedByID==0 gates as
        # the disconnect path. A reply link that survived login is not
        # a reason to call ConnectByID again.
        if (
            self._reply_awaiting_complete
            and self.rules.reply_connect_once_until_complete
        ):
            return True
        if self._backoff_until is not None and now < self._backoff_until:
            if self.rules.login_wedge_backoff:
                return True
            # Mutant: ConnectByID during backoff. The scenario holds
            # the reply link up, so this is the re-call crash.
            self.port.connect_reply(self.config.user_id)
            return True
        if self.rules.login_wedge_id_gate:
            state = self.port.is_connected_by_id(self.config.user_id)
            if state == 1:
                # The reply survived login. Same honor as a late
                # IsConnectedByID==1, but OnComplete will not come, so
                # do not park this on _track_reply_stuck and do not
                # ConnectByID.
                if not self.rules.wedge_id_up_without_reconnect:
                    # Mutant: ConnectByID while the reply link is still up.
                    self.port.connect_reply(self.config.user_id)
                    return True
                if not self.rules.wedge_id_up_immediate:
                    # Mutant: only arm the stuck clock. The link stays
                    # DOWN until stuck_limit instead of being marked up.
                    self._track_reply_stuck(now, state)
                    return True
                self._accept_surviving_reply()
                return True
            if state != 0:
                self._track_reply_stuck(now, state)
                return True
            self._reply_stuck_since = None
        self._login_wedge_settle_at = None
        self._settle_before_stuck = False
        code = self.port.connect_reply(self.config.user_id)
        if not self._accept_link_code(code, now):
            return True
        self.reply = LinkPhase.CONNECTING
        self._reply_connect_started_at = now
        self._pending_complete = False
        self._reply_awaiting_complete = True
        if not self.rules.one_link_at_a_time:
            self.port.enter_monitor()
        return True

    def _terminal_degrade(self) -> bool:
        """Login gave up. A later link callback must not clear this."""
        return self.degraded_reason in ("login_failures", "api_update_required")

    def _recover_late_reply(self, now: datetime) -> bool:
        """OnComplete or IsConnectedByID==1 after degrade. No ConnectByID.

        OnComplete reconciles and clears degraded. ``IsConnectedByID``
        is read on every degraded tick while the reply is not READY
        (the 60s probe is ``IsConnected`` only). ``IsConnectedByID==1``
        marks the reply up without reconciling: OnComplete has not
        happened, so a reconcile here would be a lie. Entries stay
        blocked. ``_honor_unreconciled`` degrades again if OnComplete
        never arrives. ``login_failures`` and ``api_update_required``
        stay degraded.
        """
        if self._terminal_degrade():
            return False
        if self._pending_complete:
            if not self.rules.late_complete_without_reconnect:
                self.port.connect_reply(self.config.user_id)
                return True
            self._finish_reply()
            self._clear_reply_stuck_clocks()
            self.degraded = False
            self.degraded_reason = ""
            self.alerts.append("RECOVERED: OnComplete; reply reconciled")
            return True
        if self.reply == LinkPhase.READY:
            return False
        state = self.port.is_connected_by_id(self.config.user_id)
        if state != 1:
            return False
        if not self.rules.connected_id_without_reconnect:
            self.port.connect_reply(self.config.user_id)
            return True
        if not self.rules.id_up_waits_for_complete:
            # Mutant: reconcile before OnComplete has been observed.
            self.port.reconcile_positions()
            return True
        if self._wedge_reply_survived():
            if not self.rules.wedge_id_up_without_reconnect:
                self.port.connect_reply(self.config.user_id)
                return True
            self._accept_surviving_reply()
            return True
        self.reply = LinkPhase.READY
        self._reply_awaiting_complete = False
        self._reply_connect_started_at = None
        self._pending_complete = False
        self._clear_reply_stuck_clocks()
        self._unreconciled_since = now
        self.degraded = False
        self.degraded_reason = ""
        self.alerts.append(
            "REPLY_UP unreconciled: entries blocked until OnComplete"
        )
        return True

    def _wedge_reply_survived(self) -> bool:
        """1108 login left the reply up. ConnectByID was not sent."""
        return (
            self._login_wedge_settle_at is not None
            and not self._reply_awaiting_complete
            and not self._saw_reply_disconnect
            and not self._saw_3033
        )

    def _accept_surviving_reply(self) -> None:
        """IsConnectedByID==1 on the login wedge. Do not ConnectByID.

        OnComplete will not arrive for a link that never dropped, so
        this does not reconcile and does not arm the unreconciled
        re-degrade clock. Entries stay blocked. One alert.
        """
        if not self.rules.entries_blocked_until_reconcile:
            # Mutant: drop the entry block before a position reconcile.
            # ConnectByID is illegal while this reply is still up.
            self.entries_blocked = False
            self.orders_paused = False
            self.port.connect_reply(self.config.user_id)
            return
        self.reply = LinkPhase.READY
        self.entries_blocked = True
        self.orders_paused = True
        self.reply_reconciled = False
        self._pending_complete = False
        self._reply_awaiting_complete = False
        self._reply_connect_started_at = None
        self.degraded = False
        self.degraded_reason = ""
        self._clear_reply_stuck_clocks()
        self._unreconciled_since = None
        self._settle_before_stuck = False
        self._quote_stuck_since = None
        if self._reconcile_pending_noted:
            return
        self._reconcile_pending_noted = True
        self.alerts.append(
            "RECONCILE_PENDING: reply up; entries blocked until positions reconcile"
        )

    def _honor_unreconciled(self, now: datetime) -> None:
        """READY without a reconcile cannot sit there silently.

        OnComplete finishes the reconcile. If it never arrives, degrade
        again once ``stuck_limit`` has passed so entries are not blocked
        forever with no alert.
        """
        if self.reply != LinkPhase.READY or self.reply_reconciled:
            return
        if self._terminal_degrade():
            return
        if self._pending_complete:
            if not self.rules.honor_unreconciled_keeps_pending:
                # Mutant: drop the OnComplete before reconcile.
                self._pending_complete = False
                self._unreconciled_since = None
                self.port.release_orders()
                return
            if not self.rules.honor_unreconciled_pending:
                # Mutant: leave the OnComplete sitting and resume orders.
                self.port.release_orders()
                return
            self._finish_reply()
            self._clear_reply_stuck_clocks()
            return
        if self._unreconciled_since is None:
            return
        waited = (now - self._unreconciled_since).total_seconds()
        if waited >= self.config.stuck_limit_s:
            self._degrade(now, "stuck")

    def _clear_reply_stuck_clocks(self) -> None:
        self._solace_down_at = None
        self._down_without_reply_event_since = None
        self._reply_stuck_since = None
        self._login_wedge_settle_at = None
        self._reply_down_at = None

    def _maybe_unblock_entries(self) -> None:
        """Drop the entry block only when both links are up and reconciled."""
        if self.degraded:
            return
        if (
            self.quote == LinkPhase.READY
            and self.reply == LinkPhase.READY
            and self.reply_reconciled
        ):
            self.entries_blocked = False

    def _maybe_stuck_after_login_recovery(self, now: datetime) -> None:
        if self._down_without_reply_event_since is None:
            return
        waited = (now - self._down_without_reply_event_since).total_seconds()
        if waited >= self.config.stuck_limit_s:
            self._degrade(now, "stuck")

    def _probe(self, now: datetime) -> None:
        """Cheap IsConnected read. Never EnterMonitor, ConnectByID, or Login."""
        if self._last_probe_at is None:
            self._last_probe_at = now
            return
        elapsed = (now - self._last_probe_at).total_seconds()
        if elapsed < self.config.probe_interval_s:
            return
        self.last_quote_is_connected = self.port.is_connected()
        self._last_probe_at = now
