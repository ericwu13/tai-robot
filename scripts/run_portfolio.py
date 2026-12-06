"""Single-SKCOM Multi-Sleeve Portfolio Coordinator CLI.

Runs N strategy sleeves inside ONE process on ONE market-data stream:
  - ``--mode replay --replay-csv <bars.csv>``:
      Deterministic historical simulation proving internal netting, same-strategy
      dedup, Mode B Regime Overlay, estimated round-trip cost savings, and
      per-sleeve vs consolidated net P&L.
  - ``--mode paper|auto``:
      Live single-SKCOM runner hooking ONE Capital API quote/reply/order session
      (via ``HeadlessBotApp``) to ``PortfolioCoordinator`` so 1 login replaces
      N separate bot processes.
  - ``--status``:
      Print the latest atomic ``portfolio_state.json`` snapshot.
  - ``--clear-halt --confirm-net N``:
      Offline only. A halt is saved and survives restarts. After checking
      the broker account, stop the portfolio and run this with the net
      position you saw. It refuses while any sleeve .lock names a live
      pid, appends who/when/reason to ``halt_clears.jsonl`` beside the
      state file, and saves N as the net. The next ``--mode auto`` start
      halts again unless OpenInterest equals N.

Usage::
    python -m scripts.run_portfolio --config portfolio.yaml --mode replay --replay-csv data/bars_1m.csv
    python -m scripts.run_portfolio --config portfolio.yaml --mode paper
    python -m scripts.run_portfolio --config portfolio.yaml --status
    python -m scripts.run_portfolio --config portfolio.yaml --clear-halt --confirm-net 0
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.ai.code_sandbox import load_strategy_from_source
from src.backtest.data_loader import load_bars_from_csv
from src.live.live_runner import LiveRunner
from src.portfolio.config_loader import load_portfolio_config
from src.portfolio.coordinator import STATE_FILENAME, PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, SleeveSpec

logger = logging.getLogger("tai_robot.run_portfolio")


def build_strategy_catalog(strategies_dir: str | os.PathLike = "") -> dict[str, type]:
    """Build class-name & display-name catalog from built-ins + strategies/*.py."""
    import importlib
    from src.backtest.engine import BacktestStrategy

    catalog: dict[str, type] = {}

    def _register(cls: type) -> None:
        catalog[cls.__name__] = cls
        dn = getattr(cls, "display_name", "")
        if dn:
            catalog[dn] = cls

    # 1. Built-in DEPV2
    try:
        from dynamic_exit_pullback_strategy_v2 import DynamicExitPullbackStrategyV2
        _register(DynamicExitPullbackStrategyV2)
    except Exception:
        pass

    # 2. Built-in BacktestStrategy examples (src/strategy/examples/*.py)
    examples_dir = _REPO_ROOT / "src" / "strategy" / "examples"
    if examples_dir.is_dir():
        for p in sorted(examples_dir.glob("*.py")):
            if p.name.startswith("_"):
                continue
            try:
                mod = importlib.import_module(f"src.strategy.examples.{p.stem}")
                for obj in vars(mod).values():
                    if (
                        isinstance(obj, type)
                        and issubclass(obj, BacktestStrategy)
                        and obj is not BacktestStrategy
                    ):
                        _register(obj)
            except Exception:
                continue

    # 3. External strategies/*.py directory
    if strategies_dir and os.path.isdir(strategies_dir):
        for p in sorted(Path(strategies_dir).glob("*.py")):
            if p.name.startswith("_"):
                continue
            try:
                cls = load_strategy_from_source(p.read_text(encoding="utf-8"))
                _register(cls)
            except Exception:
                continue
    return catalog


def build_coordinator_from_config(
    config_path: str | os.PathLike,
    *,
    mode_override: str = "",
    strategy_catalog: dict[str, type] | None = None,
    net_broker_executor=None,
) -> PortfolioCoordinator:
    """Instantiate all configured sleeves and return a ready PortfolioCoordinator."""
    risk_cfg, specs, regime_cfg, opts = load_portfolio_config(config_path)
    catalog = strategy_catalog if strategy_catalog is not None else build_strategy_catalog(
        opts.get("strategies_dir", "")
    )
    log_dir = opts["log_dir"]
    state_dir = opts["state_dir"]
    exec_mode = mode_override or opts.get("execution_mode", "paper")

    sleeves: dict[str, LiveRunner] = {}
    for spec in specs:
        cls = catalog.get(spec.strategy_name)
        if cls is None:
            raise ValueError(
                f"Sleeve '{spec.sleeve_id}' references unknown strategy '{spec.strategy_name}'"
            )
        strat = cls(**spec.strategy_kwargs)
        runner = LiveRunner(
            strategy=strat,
            symbol=spec.symbol or risk_cfg.symbol,
            point_value=risk_cfg.point_value,
            log_dir=log_dir,
            bot_name=spec.sleeve_id,
            strategy_display_name=getattr(strat, "display_name", "") or cls.__name__,
        )
        sleeves[spec.sleeve_id] = runner

    coord = PortfolioCoordinator(
        risk_config=risk_cfg,
        specs=specs,
        sleeves=sleeves,
        state_dir=state_dir,
        execution_mode=exec_mode,
        net_broker_executor=net_broker_executor,
        regime_config=regime_cfg,
        signal_path=opts.get("signal_path", ""),
        events_path=opts.get("events_path", ""),
        regime_vote_path=opts.get("regime_vote_path", ""),
        calendar_min_severity=opts.get("calendar_min_severity", "high"),
        max_signal_age_sec=int(opts.get("max_signal_age_sec", 900)),
    )
    return coord


def run_replay(
    config_path: str | os.PathLike,
    csv_path: str | os.PathLike,
    *,
    strategy_catalog: dict[str, type] | None = None,
) -> dict[str, Any]:
    """Replay historical 1-min bars through PortfolioCoordinator and return summary."""
    coord = build_coordinator_from_config(
        config_path,
        mode_override="paper",
        strategy_catalog=strategy_catalog,
    )
    bars = load_bars_from_csv(str(csv_path))
    coord.start_all()
    for bar in bars:
        coord.on_1m_bar(bar, now=bar.dt)
        # Poll regime overlay periodically on session boundaries
        hhmm = bar.dt.hour * 100 + bar.dt.minute
        if hhmm in (458, 459, 500, 1344, 1345):
            coord.on_regime_poll(now=bar.dt)
    snap = coord.stop_all(keep_position=False, now=bars[-1].dt if bars else None)
    return snap.to_dict()


def portfolio_order_prefix(symbol: str) -> str:
    """Same 2-character order-symbol prefix ``BacktestApp._get_signed_position`` uses."""
    import run_backtest as rb
    order_symbol = rb.resolve_order_symbol(symbol)
    return order_symbol[:2] if order_symbol else ""


def auto_start_block_reason(monitor, symbol: str) -> str:
    """Refuse auto only when the OpenInterest snapshot has not arrived.

    A non-zero book is not a refuse: start compares it to the persisted
    net and either resumes or halts. ``symbol`` is unused here; the
    compare lives in ``resume_real_book``.
    """
    del symbol
    if not getattr(monitor, "oi_snapshot_received", False):
        return "OpenInterest snapshot not received — refusing auto start"
    return ""


def raise_order_send_floor(coord, monitor) -> int:
    """Floor rises to the OpenInterest generation already in hand when we send."""
    gen = int(monitor.oi_query_generation)
    coord.note_book_change(gen)
    return gen


def deal_row_floor_gen(monitor) -> int:
    """Generation stamped on an own fill from the monitor that saw the row."""
    return int(monitor.oi_query_generation)


def portfolio_fill_poll_query(
    monitor,
    broker,
    *,
    com_available: bool,
    futures_account: str,
    user_id: str,
):
    """Start a fresh OpenInterest query, then ask the broker.

    ``begin_oi_query`` runs before ``get_open_interest`` so the reply is
    tagged with a generation newer than the book we already hold.
    """
    if not (com_available and broker is not None and futures_account):
        return None
    gen = monitor.begin_oi_query()
    broker.get_open_interest(user_id, futures_account, 1)
    return gen


def observe_portfolio_broker_loss(coord, monitor, baseline, now):
    """Feed ``loss_today`` the way ``BacktestApp._observe_loss_baseline`` does.

    Returns None when there is no tracker or no rights dict. Simulated
    P&L is not passed to the guard.
    """
    rights = getattr(monitor, "rights", None)
    if baseline is None or not isinstance(rights, dict) or not rights:
        return None
    try:
        view = baseline.observe(rights, now)
    except Exception:
        return None
    coord.note_broker_loss(view.loss_today, day_key=view.day_key)
    return int(view.loss_today)


def real_mode_ack_error(mode: str, ack: str) -> str:
    """``--mode auto`` requires the dashboard ``實單`` token. Paper does not."""
    from scripts.dashboard.control import REAL_ACK

    if str(mode) != "auto":
        return ""
    if ack != REAL_ACK:
        return f"--mode auto requires --real-ack {REAL_ACK}"
    return ""


def auto_discord_error(mode: str, discord) -> str:
    """``--mode auto`` runs unattended, so it needs Discord. Paper does not."""
    if str(mode) != "auto":
        return ""
    if discord is None or not getattr(discord, "enabled", False):
        return ("--mode auto refused: Discord alerts are off. Set discord_bot_token "
                "and discord_channel_id in settings.yaml (halt, STOP and exit alerts "
                "go there)")
    return ""


def portfolio_driver(app):
    """``_Driver`` whose non-OK ``finish`` sends a priority alert first.

    A login failure, a refused start, no OpenInterest snapshot, a lock
    conflict and a failed tick subscription all exit through ``finish``.
    The alert is queued before the main loop quits; the exit path then
    flushes the notifier. Only the first ``finish`` counts, as in the base.
    """
    import run_backtest as rb
    from src.live.headless import EXIT_OK
    from src.live.headless_app import _Driver

    class _PortfolioDriver(_Driver):
        def finish(self, code: int, message: str = "") -> None:
            if self.exit_code is None and code != EXIT_OK:
                try:
                    portfolio_discord_alert(
                        getattr(rb, "_discord", None),
                        f"[PORTFOLIO] EXIT {code}: {message or 'no reason given'}",
                        priority=True,
                    )
                except Exception as exc:
                    rb._log(f"[PORTFOLIO] exit alert failed: [{type(exc).__name__}] {exc}")
            super().finish(code, message)

    return _PortfolioDriver(app)


def service_operator_stop(coord, *, now: float, deadline: float) -> str:
    """Drive one STOP tick. ``wait``, ``done``, or ``expired``.

    An in-flight order is waited out until ``deadline`` (the fill-poll
    timeout). When it resolves and the bot is not halted, the net is read
    again and the flatten is sent, then that flatten is waited out too. A
    halt at the end of the wait sends nothing and alerts. On expiry, or
    when the flatten is still unconfirmed, the pending target is saved
    beside the current net. ``deadline`` is that existing timeout; this
    adds no setting.
    """
    halted = bool(getattr(getattr(coord, "guard", None), "halted", False))
    net = int(getattr(coord, "current_real_net_qty", 0) or 0)
    if (
        getattr(coord, "_pending_order", None) is None
        and not halted
        and net != 0
        and not getattr(coord, "_operator_stop_flatten_sent", False)
    ):
        coord._operator_stop_flatten_sent = True
        coord.flatten_for_operator_stop()
        if getattr(coord, "_pending_order", None) is not None:
            # A flatten sent now gets its own fill wait: the caller moves
            # the deadline when it sees the new seq. Checking the old
            # deadline here would expire a flatten sent at that moment.
            return "wait"
    pending = getattr(coord, "_pending_order", None)
    net = int(getattr(coord, "current_real_net_qty", 0) or 0)
    # One deadline check. A pending order that has reached it saves its
    # target; a declined flatten with no order does not.
    if now >= deadline and (pending is not None or (net != 0 and not halted)):
        if pending is not None:
            coord.note_unconfirmed_pending_target()
        else:
            coord.persist_state()
        return "expired"
    if pending is not None:
        return "wait"
    if halted:
        coord.persist_state()
        return "done"
    if net != 0:
        return "wait"
    coord.persist_state()
    return "done"


def step_operator_stop(coord, stop_wait: dict, *, now: float, timeout: float) -> str:
    """One STOP tick plus the deadline bookkeeping. Same states as above.

    ``stop_wait`` holds ``deadline`` and ``seen_seq``. A pending seq not
    seen before (the flatten just sent) gets a full ``timeout`` from now.
    """
    state = service_operator_stop(coord, now=now, deadline=stop_wait["deadline"])
    pending = getattr(coord, "_pending_order", None) or {}
    seq = pending.get("seq")
    if state == "wait" and seq and seq != stop_wait.get("seen_seq"):
        stop_wait["deadline"] = now + timeout
    stop_wait["seen_seq"] = seq
    return state


def begin_operator_stop(app, coord) -> None:
    """Freeze trading for STOP. The sleeves keep running, and their locks.

    No tick drain, no tick resubscribe on reconnect, no sleeve entries.
    ``service_operator_stop`` sends the one flatten.
    """
    app._live_tick_active = False
    app._portfolio_stopping = True
    coord.set_suppress_strategy(True)


def finish_operator_stop(coord) -> None:
    """Stop the sleeves once the STOP flatten is confirmed or timed out.

    ``LiveRunner.stop`` deletes each .lock, so the sleeve dirs stay ours
    for the whole flatten wait. The flatten is not sent again here.

    A book that is not confirmed flat sends a priority alert: an open
    book (a declined flatten), an order still unconfirmed (the deadline
    passed), or a halt (nothing was sent). The process exits next.
    """
    import run_backtest as rb

    for runner in coord.sleeves.values():
        try:
            coord._stop_sleeve(runner, keep_position=False)
        except Exception as exc:
            rb._log(f"[PORTFOLIO] Error stopping sleeve {runner.bot_name}: {exc}")
    net = int(getattr(coord, "current_real_net_qty", 0) or 0)
    pending = getattr(coord, "_pending_order", None)
    guard = getattr(coord, "guard", None)
    halted = bool(getattr(guard, "halted", False))
    coord.persist_state()
    if net == 0 and pending is None and not halted:
        return
    parts = [f"book {net:+d}"]
    if pending is not None:
        parts.append(
            f"order seq={pending.get('seq') or '?'} to {int(pending.get('target') or 0):+d} "
            "not confirmed")
    if halted:
        parts.append(f"HALTED: {getattr(guard, 'halt_reason', '') or '?'}")
    msg = (
        "[PORTFOLIO] STOP exit with the broker position UNCONFIRMED ("
        + "; ".join(parts)
        + "). Check the account and close by hand if needed."
    )
    rb._log(msg)
    notify = getattr(coord, "_notify_priority", None)
    if callable(notify):
        notify(msg)


def begin_portfolio(coord, lifecycle: dict, *, broker_net_qty: int | None = None) -> str:
    """``start_all``. Returns "" or the refusal text.

    ``lifecycle["started"]`` says whether exit may stop the sleeves. A
    refusal is checked before any lock is taken, so the sleeve files
    belong to the other live process and stay untouched.
    """
    from src.portfolio.coordinator import PortfolioStartRefused

    lifecycle["started"] = True
    try:
        if broker_net_qty is None:
            coord.start_all()
        else:
            coord.start_all(broker_net_qty=int(broker_net_qty), oi_known=True)
    except PortfolioStartRefused as exc:
        lifecycle["started"] = False
        return str(exc)
    return ""


def end_portfolio(coord, lifecycle: dict) -> None:
    """Exit keeps the position. Nothing is saved or released before a start.

    ``LiveRunner.stop`` writes session.json from memory and deletes .lock.
    Before ``start_all`` no session was restored and no lock is ours.
    """
    if lifecycle.get("started"):
        coord.stop_all(keep_position=True)


def portfolio_broker_net(monitor, symbol: str) -> int:
    from src.live.account_monitor import FUTURES_OI_MARKET

    return int(monitor.get_signed_position(
        portfolio_order_prefix(symbol), market=FUTURES_OI_MARKET) or 0)


# The base account poll period (``_start_account_polling``).
ACCOUNT_POLL_MS = 30_000


def query_portfolio_open_interest(app) -> str:
    """Pre-start GetOpenInterestGW, as the per-bot pre-deploy query does.

    Capital wants 5s between GetOpenInterestGW calls and answers a closer
    one with a non-zero code (1019). Wait out the gap, query, retry once
    after one full gap, then wait for the reply. FutureRights is asked
    after the accepted query; it is not on that clock. Returns "" or why
    the real position is UNKNOWN (a non-zero code: no reply is coming).
    """
    import run_backtest as rb
    from src.live.account_monitor import (
        OI_QUERY_MIN_INTERVAL_S, open_interest_query_rejected,
        sleep_open_interest_interval, wait_open_interest_spacing,
    )

    user_id = app.login_user_var.get().strip()
    account = app._futures_account
    monitor = app._account_monitor
    try:
        wait_open_interest_spacing()
        monitor.begin_oi_query()
        code = rb._broker.get_open_interest(user_id, account, 1)
        rb._log(f"[PORTFOLIO] Pre-start GetOpenInterestGW: code={code}")
        if open_interest_query_rejected(code):
            rb._log(
                f"[PORTFOLIO] Pre-start GetOpenInterestGW rejected: code={code} "
                f"— retry once after {OI_QUERY_MIN_INTERVAL_S:.0f}s")
            sleep_open_interest_interval()
            monitor.begin_oi_query()
            code = rb._broker.get_open_interest(user_id, account, 1)
            rb._log(f"[PORTFOLIO] Pre-start GetOpenInterestGW retry: code={code}")
        if open_interest_query_rejected(code):
            return f"pre-start GetOpenInterestGW code={code} — real position UNKNOWN"
    except Exception as exc:
        return f"pre-start position check failed: [{type(exc).__name__}] {exc}"
    try:
        rb._broker.get_future_rights(user_id, account, 1)  # 1=TWD
    except Exception as exc:
        rb._log(f"[PORTFOLIO] Pre-start GetFutureRights error: {exc}")
    app._wait_oi_snapshot_blocking()
    return ""


def start_auto_after_book(app, symbol: str, *, refuse, start) -> None:
    """Query the book, read the broker net, then start auto with it.

    The net is read before anything can start another OpenInterest
    query: ``begin_oi_query`` clears the positions, so a read after the
    first account poll is always 0. The first poll runs one period later,
    not right behind this query (Capital answers back-to-back queries
    with 1019). ``refuse(reason)`` ends the run; ``start(broker_net)``
    runs start_all.
    """
    unknown = query_portfolio_open_interest(app)
    if unknown:
        refuse(unknown)
        return
    reason = auto_start_block_reason(app._account_monitor, symbol)
    if reason:
        refuse(reason)
        return
    broker_net = portfolio_broker_net(app._account_monitor, symbol)
    app._portfolio_reconcile = True
    app._real_account_poll_id = app.root.after(ACCOUNT_POLL_MS, app._start_account_polling)
    start(broker_net)


def reconcile_fresh_open_interest(coord, monitor, symbol: str):
    """Reconcile only a received snapshot. An empty unread book is not flat."""
    from src.live.account_monitor import FUTURES_OI_MARKET

    if not getattr(monitor, "oi_snapshot_received", False):
        return None
    oi_net = monitor.get_signed_position(
        portfolio_order_prefix(symbol), market=FUTURES_OI_MARKET)
    return coord.reconcile_account_net(
        oi_net, reply_gen=int(monitor.oi_query_generation))


def release_portfolio_fill_wait(coord, poller, *, was_pending: bool) -> bool:
    """Stop the fill poll once the pending order is gone.

    Shared by the deal-row path and the OpenInterest path. Returns True
    when the wait ended, so the caller can cancel its timer.
    """
    if not was_pending or coord is None or getattr(coord, "_pending_order", None) is not None:
        return False
    if poller is not None and getattr(poller, "active", False):
        poller.reset()
    return True


def apply_portfolio_account_replies(app, symbol: str, clock) -> None:
    """After the base UI queue: the loss figure, then the OpenInterest reconcile.

    Both wait for ``_portfolio_book_taken`` (start_all took the book).
    The pre-start wait runs the UI queue, and a refused start leaves the
    coordinator at net 0: a loss persist or a reconcile halt then saves
    0 over the saved net, and the next start halts on a book it holds.
    An early rights reply is not marked seen, so the first pass after
    the start observes it. ``clock()`` is Taipei now.
    """
    coord = getattr(app, "_portfolio_coord", None)
    if coord is None or not getattr(app, "_portfolio_book_taken", False):
        return
    monitor = app._account_monitor
    baseline = getattr(app, "_portfolio_loss_baseline", None)
    seq = int(getattr(monitor, "rights_seq", 0) or 0)
    if (
        baseline is not None
        and getattr(monitor, "rights", None)
        and seq != getattr(app, "_portfolio_rights_seen", -1)
    ):
        app._portfolio_rights_seen = seq
        observe_portfolio_broker_loss(coord, monitor, baseline, clock())
    if not getattr(app, "_portfolio_reconcile", False):
        return
    pending = coord._pending_order is not None
    reconcile_fresh_open_interest(coord, monitor, symbol)
    if release_portfolio_fill_wait(coord, app._portfolio_fill_poller, was_pending=pending):
        app._cancel_portfolio_fill_poll()


def advance_portfolio_fill_poll(coord, poller, *, now: float | None = None) -> tuple[str, int]:
    """One FillPoller step. An inactive poller cannot time out into a halt."""
    if poller is None or coord is None or not getattr(poller, "active", False):
        return "idle", 0
    action = poller.check_poll(now=now)
    if action.type == "timeout":
        result = poller.timeout()
        was_halted = bool(coord.guard.halted)
        if not coord.release_unconfirmed_session_flatten(result.order_seq):
            coord.guard.on_position_unknown(
                f"{result.action_type} fill not confirmed seq={result.order_seq or '?'}"
            )
        if not was_halted:
            # #421: the order's own late fill, then a matching OpenInterest
            # read, lifts this halt. A halt that was already there stays.
            coord.arm_late_fill_recovery(result.order_seq)
        return "timeout", 0
    return "again", int(getattr(action, "delay_ms", 0) or 0)


def feed_strategy_on_tick(history_done: bool, is_history: bool) -> bool:
    """After the live transition, a tick still runs the strategy if COM labels it history.

    Issue #105: the is_history flag stays True for a live stream. Age already
    decided drop vs keep in ``classify_tick``.
    """
    del is_history
    return bool(history_done)


def portfolio_live_tick(
    *,
    tick_age_seconds: float,
    is_history: bool,
    history_done: bool,
    dt,
    close: int,
    bid: int,
    ask: int,
    symbol: str,
) -> tuple[str, tuple[int, int, int] | None]:
    """Master's tick gates. Scaled prices are None when the tick must not build a bar.

    ``drop`` is a stale tick after the live transition. A closed-market tick
    (``is_market_open`` false) also returns no prices. Otherwise prices are
    ``close // tick_divisor``.
    """
    from src.live.live_runner import is_market_open
    from src.live.tick_classifier import classify_tick
    from src.market_data.kline_config import SYMBOL_CONFIG

    verdict = classify_tick(tick_age_seconds, is_history, history_done)
    if verdict == "drop":
        return "drop", None
    if not is_market_open(dt):
        return verdict, None
    cfg = SYMBOL_CONFIG.get(symbol, {})
    try:
        divisor = int(cfg.get("tick_divisor", 1) or 1)
    except (TypeError, ValueError):
        divisor = 1
    if divisor <= 0:
        divisor = 1
    return verdict, (int(close) // divisor, int(bid) // divisor, int(ask) // divisor)


def portfolio_bar_builder_for_replay(builder, symbol: str):
    """The bar builder a (re)subscription feeds.

    RequestTicks replays the session. A partial bar held from before the
    gap would be closed by the first replay tick as a short bar, and
    ``on_1m_bar`` then drops the full replayed bar with the same time
    (#98). The partial bar is dropped instead; the replay rebuilds it
    whole. With no partial bar only the out-of-order guard resets (#78).
    """
    from src.market_data.bar_builder import BarBuilder

    if builder is not None and builder.current_bar is None:
        builder.reset_stale_tracking()
        return builder
    return BarBuilder(symbol, interval=60)


def emit_portfolio_bar(app, coord, bar) -> None:
    """Feed one built 1m bar, first restoring a partial bar a resubscribe dropped.

    The replay usually rebuilds the dropped bar whole (same dt): then the
    held copy is discarded. When the first bar after it is later (the
    replay did not cover it, e.g. the session's last bar before a
    closed-gap reconnect), the held bar is fed first if the coordinator
    has not seen its minute.
    """
    held = getattr(app, "_portfolio_held_bar", None)
    if held is not None and bar.dt >= held.dt:
        app._portfolio_held_bar = None
        if bar.dt > held.dt:
            bars = getattr(coord, "_bars_1m", None) or []
            if not bars or bars[-1].dt < held.dt:
                coord.on_1m_bar(held)
    coord.on_1m_bar(bar)


def portfolio_tick_request_ok(code) -> bool:
    """The base subscribe test: a code of 3000 or more is a failure."""
    return code is not None and not (code != 0 and code >= 3000)


def request_portfolio_ticks(app, symbol: str, *, first: bool, retry: int = 0):
    """RequestTicks for the one portfolio feed. The code, or None when not called.

    ``first`` is the start subscription. It starts the watchdog clock and
    names the order symbol, as the base deploy does (settlement-day
    close). A resubscribe only records the attempt (``on_resubscribe``
    and a 30s grace), as the base ``_resubscribe_ticks`` does: a zombie
    feed that accepts RequestTicks but sends no tick must still climb to
    the reconnect. A rejected resubscribe retries on the connection
    monitor's ladder. The drain starts only when it was stopped, so a
    resubscribe does not add a second drain loop.
    """
    import time

    import run_backtest as rb

    coord = getattr(app, "_portfolio_coord", None)
    if coord is None:
        return None
    if first and (not rb._com_available or not app._quote_connected):
        rb._log("[PORTFOLIO] Cannot subscribe: COM not available or quote not connected")
        return None
    app._portfolio_history_done = False
    coord.set_suppress_strategy(True)
    held = getattr(app._portfolio_bar_builder, "current_bar", None)
    if held is not None:
        app._portfolio_held_bar = held
    app._portfolio_bar_builder = portfolio_bar_builder_for_replay(
        app._portfolio_bar_builder, symbol)
    try:
        for mkt in (2, 7, 9):
            rb._broker.request_stock_list(mkt)
    except Exception as exc:
        rb._log(f"[PORTFOLIO] Commodity reload warning: {exc}")
    com_symbol = app._portfolio_tick_com_symbol
    app._ticks_requested_at = time.time()
    app._first_tick_after_request_logged = False
    try:
        res = rb._broker.request_ticks(0, com_symbol)
        code = res[0] if isinstance(res, (list, tuple)) else res
        if not portfolio_tick_request_ok(code):
            rb._log(f"[PORTFOLIO] RequestTicks({com_symbol}) failed: code={code}")
            retry_action = (
                None if first else app._conn_monitor.should_retry_resubscribe(retry))
            if retry_action:
                rb._log(f"[PORTFOLIO] {retry_action.message}")
                nxt = retry + 1
                app.root.after(retry_action.delay_seconds * 1000,
                               lambda r=nxt: app._resubscribe_ticks(r))
            return code
        was_active = bool(app._live_tick_active)
        app._live_tick_active = True
        wd = app._tick_watchdog
        if first:
            wd.on_tick()
            wd.order_symbol = rb.resolve_order_symbol(symbol)
        else:
            wd.on_resubscribe()
            wd.set_grace(30)
        wd.active = True
        if not was_active:
            app._drain_tick_queue()
        rb._log(
            f"[PORTFOLIO] {'Subscribed' if first else 'Resubscribed'} single SKCOM "
            f"tick feed: {symbol} (via {com_symbol})"
        )
        note = getattr(app, "_on_portfolio_ticks_live", None)
        if callable(note):
            note()
        return code
    except Exception as exc:
        rb._log(f"[PORTFOLIO] RequestTicks exception: [{type(exc).__name__}] {exc}")
        return None


def mirror_link_entries_blocked(app) -> None:
    coord, guard = getattr(app, "_portfolio_coord", None), getattr(app, "_trading_guard", None)
    if coord is not None and guard is not None:
        coord.guard.link_entries_blocked = bool(guard.link_entries_blocked)


def maybe_clear_portfolio_quote_stuck(app, *, is_history: bool, tick_age: float) -> None:
    import run_backtest as rb
    if not is_history and tick_age <= rb.HISTORY_STALENESS_SECONDS:
        app._clear_quote_stuck_if_ticks_resumed()


def portfolio_quote_stuck_resubscribe(app) -> None:
    """Base one-shot refuses without ``_live_runner``. This feed stands in for it."""
    import run_backtest as rb
    sentinel = None
    if getattr(app, "_live_runner", None) is None and getattr(app, "_portfolio_coord", None) is not None:
        sentinel = app._portfolio_coord
        app._live_runner = sentinel
    try:
        rb.BacktestApp._maybe_quote_stuck_resubscribe(app)
    finally:
        if sentinel is not None:
            app._live_runner = None


def pause_portfolio_feed(app) -> None:
    if getattr(app, "_portfolio_coord", None) is None or not getattr(app, "_live_tick_active", False):
        return
    if getattr(app, "_portfolio_stopping", False):
        return
    app._live_tick_active = False
    import run_backtest as rb
    rb._log("[PORTFOLIO] Connection lost — pausing tick feed")


def clear_stale_portfolio_stop(state_dir, log) -> None:
    from src.live.headless import clear_stop_file
    if not (Path(state_dir) / "STOP").exists():
        return
    log("[PORTFOLIO] warning: removing stale STOP from an earlier run")
    clear_stop_file(str(state_dir))


def arm_portfolio_debug_log(state_dir) -> None:
    import run_backtest as rb
    state = str(state_dir)
    for name, fn in (
        ("log handlers", rb.attach_app_log_handlers),
        ("debug log", lambda: rb._open_debug_log(state)),
        ("faulthandler", lambda: rb.enable_reconnect_faulthandler(state)),
    ):
        try:
            fn()
        except Exception as exc:
            rb._log(f"[PORTFOLIO] {name} not armed: [{type(exc).__name__}] {exc}")


def resubscribe_portfolio_ticks(app, symbol: str, retry: int = 0):
    """The portfolio ``_resubscribe_ticks``. Same return as the base.

    The base needs ``_live_runner`` and returns None without one, so the
    watchdog's resubscribe, the session-open resubscribe and the
    reconnect all reach this instead. A STOP in progress sends nothing:
    no ticks, so no new orders. Before start_all has taken the book
    (login's first quote-ready reconnect) nothing is sent either: a bar
    then would persist net 0 over the saved net. The start subscribes.
    """
    if (getattr(app, "_portfolio_coord", None) is None
            or getattr(app, "_portfolio_stopping", False)
            or not getattr(app, "_portfolio_book_taken", False)):
        return None
    return request_portfolio_ticks(app, symbol, first=False, retry=retry)


# The base checks the tick watchdog on its 30s status poll
# (``_STATUS_POLL_INTERVAL_S``), which needs ``_live_runner``.
TICK_WATCHDOG_MS = 30_000


def check_portfolio_tick_watchdog(app) -> None:
    """One base ``_check_tick_watchdog`` pass. None while a STOP is in progress."""
    if getattr(app, "_portfolio_stopping", False):
        return
    app._check_tick_watchdog()


def portfolio_loop(name: str, body, *, every_ms: int, after, alive, on_error):
    """A ``root.after`` loop that a raise does not end.

    ``body`` runs once per call. A raise goes to ``on_error(name, exc)``.
    The next run is scheduled while ``alive()`` is true, also after a
    raise. Returns the step; the caller schedules the first run.
    """

    def _step() -> None:
        if not alive():
            return
        try:
            body()
        except Exception as exc:
            on_error(name, exc)
        finally:
            if alive():
                after(every_ms, _step)

    return _step


class PortfolioLoopErrors:
    """``on_error`` for the portfolio loops. One priority alert per distinct error.

    Distinct is the same loop, exception type and raising line. The first
    one is logged with its traceback; a repeat goes to the debug log, so
    a loop that raises every 250ms floods neither the log nor Discord.
    """

    def __init__(self, log, debug, alert) -> None:
        self._log = log
        self._debug = debug
        self._alert = alert
        self._seen: set[tuple[str, str, str]] = set()

    def __call__(self, loop: str, exc: BaseException) -> None:
        import traceback

        frames = traceback.extract_tb(exc.__traceback__)
        where = (f"{os.path.basename(frames[-1].filename)}:{frames[-1].lineno}"
                 if frames else "?")
        key = (loop, type(exc).__name__, where)
        msg = f"[PORTFOLIO] {loop} raised at {where}: [{type(exc).__name__}] {exc}"
        if key in self._seen:
            self._debug(msg)
            return
        self._seen.add(key)
        tb = "".join(traceback.format_exception(type(exc), exc, exc.__traceback__))
        self._log(f"{msg}\n{tb.rstrip()}")
        try:
            self._alert(f"{msg}. The loop keeps running; check the log.")
        except Exception as alert_exc:
            self._log(f"[PORTFOLIO] loop error alert failed: "
                      f"[{type(alert_exc).__name__}] {alert_exc}")


def run_portfolio_guarded(name: str, fn, on_error, *args) -> None:
    """``fn(*args)``; a raise goes to ``on_error(name, exc)``, not the caller.

    The base tick drain reschedules itself only after ``_on_com_tick``
    returns, so a raise in the portfolio tick path would end the drain.
    """
    try:
        fn(*args)
    except Exception as exc:
        on_error(name, exc)


def portfolio_discord_alert(discord, msg: str, priority: bool = False) -> None:
    """One portfolio line through the process notifier. ``priority`` is threaded."""
    if discord is None or not getattr(discord, "enabled", False):
        return
    discord.notify(msg, priority=priority)


def open_portfolio_discord(symbol: str):
    """``rb._discord`` from settings.yaml, the way a headless deploy builds it.

    None when the token or channel is not set. Halt, hang and STOP alerts
    all go through this one notifier.
    """
    from src.live.headless_app import _resolve_discord

    return _resolve_discord(bot="portfolio", symbol=symbol)


def flush_portfolio_discord() -> bool:
    """Let queued alerts post before the process exits (daemon worker)."""
    import run_backtest as rb
    from src.live.discord_notify import FLUSH_EXIT_TIMEOUT_S
    from src.live.headless_app import _log_discord_flush

    return _log_discord_flush(getattr(rb, "_discord", None), FLUSH_EXIT_TIMEOUT_S)


def portfolio_link_state(app, coord, mode: str) -> dict | None:
    """Heartbeat ``link`` for the portfolio: the app's link snapshot, with the
    mode and the open book taken from the coordinator, not ``_live_runner``."""
    host = getattr(app, "_link_host", None)
    if host is None:
        return None
    snap = host.snapshot()
    snap["mode"] = "REAL" if mode == "auto" else "paper"
    snap["position_open"] = int(coord.current_real_net_qty) != 0
    return snap


def portfolio_loss_state(coord) -> dict:
    """Dashboard PAUSED badge fields from the coordinator's own guard."""
    return {
        "loss_paused": bool(coord.guard.paused),
        "loss_net": int(getattr(coord, "_broker_loss_today", 0) or 0),
        "loss_limit": int(coord.guard.daily_loss_limit),
        "loss_day": str(getattr(coord, "_broker_loss_day_key", "") or ""),
    }


class PortfolioHeartbeat:
    """heartbeat.json in every sleeve dir, written from the Tk main loop.

    ``main_heartbeat`` has one writer and one hang watchdog per process.
    The first sleeve dir gets both: inflight COM stamps, hang.json and the
    P1 HUNG alert (#157, #233, #354). Each other sleeve dir gets a copy of
    the same ts/pid/link on every tick, so the dashboard and check_bots
    read every sleeve from its own file and a stalled loop is HUNG there
    too. There is one P1 per process, not one per sleeve.
    """

    def __init__(self, bot_dirs, *, alert_fn=None, log_fn=None):
        self.dirs: list[str] = []
        for raw in bot_dirs:
            text = str(raw or "")
            if text and text not in self.dirs:
                self.dirs.append(text)
        self._alert_fn = alert_fn
        self._log_fn = log_fn
        self._writer = None
        self._mirrors: list = []
        self.active = False

    def start(self) -> None:
        from src.live import main_heartbeat as hb

        if self.active or not self.dirs:
            return
        if self._log_fn is not None:
            hb.set_replace_failure_logger(self._log_fn)
        try:
            self._writer = hb.start(self.dirs[0], alert_fn=self._alert_fn)
        except Exception as exc:
            # Same as the per-bot deploy: no heartbeat, trading continues.
            self._log(f"[HEARTBEAT] start failed: [{type(exc).__name__}] {exc}")
            return
        err = getattr(self._writer, "initial_write_error", None)
        if err is not None:
            self._log(f"[HEARTBEAT] first write failed: [{type(err).__name__}] {err}")
        self._mirrors = [hb.HeartbeatWriter(d) for d in self.dirs[1:]]
        self.active = True
        self._write_mirrors()

    def tick(self) -> None:
        """One write per dir. ``link``/``loss`` come from ``set_link_state``."""
        from src.live import main_heartbeat as hb

        if not self.active:
            return
        try:
            hb.tick()
        except Exception as exc:
            if not getattr(exc, "hb_logged", False):
                hb.note_heartbeat_failure(
                    f"[HEARTBEAT] tick failed: [{type(exc).__name__}] {exc}")
        self._write_mirrors()

    def _write_mirrors(self) -> None:
        from src.live import main_heartbeat as hb

        primary = self._writer
        for mirror in self._mirrors:
            mirror.link_state = getattr(primary, "link_state", None)
            mirror.loss_state = getattr(primary, "loss_state", None)
            try:
                mirror.write()
            except Exception as exc:
                if not getattr(exc, "hb_logged", False):
                    hb.note_heartbeat_failure(
                        f"[HEARTBEAT] {mirror.path} failed: [{type(exc).__name__}] {exc}")

    def stop(self) -> None:
        """Delete every heartbeat.json and idle the watchdog (clean stop)."""
        from src.live import main_heartbeat as hb

        if not self.active:
            return
        self.active = False
        for mirror in self._mirrors:
            try:
                mirror.delete()
            except Exception:
                pass
        try:
            hb.stop()
        except Exception as exc:
            self._log(f"[HEARTBEAT] stop failed: [{type(exc).__name__}] {exc}")

    def _log(self, msg: str) -> None:
        if self._log_fn is not None:
            self._log_fn(msg)
        else:
            logger.warning("%s", msg)


def bind_portfolio_rejection(coord, tracker, poller) -> None:
    """OnNewData C/Y rows: FillPoller clears the gate; the net book stays put.

    The tracker reports only seqs this process sent, once per order. A
    reject for an order that is no longer pending (already filled,
    rejected, or booked from OpenInterest) is only logged: a reject adds
    no position, and the next OpenInterest read still checks the book.
    """

    def _reject(rej) -> None:
        reason = f"type={rej.row_type} err={rej.order_err}"
        pending = getattr(coord, "_pending_order", None)
        if pending is None or pending.get("seq") != rej.seq_no:
            logger.warning(
                "[PORTFOLIO] reject seq=%s (%s) for an order that is not "
                "pending; ignored", rej.seq_no or "?", reason,
            )
            if poller is not None and getattr(poller, "_order_seq", "") == rej.seq_no:
                poller.reset()
            return
        if int(pending.get("filled") or 0) > 0:
            # IOC remainder cancel after a partial fill: book what filled.
            # The poller's exit-reject halt is for an order that did not fill.
            if poller is not None and getattr(poller, "_order_seq", "") == rej.seq_no:
                poller.reset()
            coord.note_order_rejected(rej.seq_no)
            return
        tracked = False
        if poller is not None:
            tracked = poller.on_order_rejected(rej.seq_no, reason) is not None
        if not tracked:
            coord.guard.on_position_unknown(
                f"order rejected seq={getattr(rej, 'seq_no', '') or '?'} "
                f"not tracked by fill poller: {reason}"
            )
            return
        coord.note_order_rejected(rej.seq_no)

    # #411 stores the callback on the tracker. There is no setter.
    tracker._on_order_rejected = _reject


def log_portfolio_new_data(raw: str, account: str) -> None:
    """The raw OnNewData row, masked the way the base ``_on_new_data`` logs it.

    The seq, price, qty and deal number (field [38]) stay readable, so
    the deal-row matching can be checked from the production log.
    """
    import run_backtest as rb

    rb._log(f"回報 OnNewData: {rb.mask_new_data_row(raw, account or '')}")


def handle_portfolio_new_data(
    coord, tracker, poller, raw: str, *, oi_gen: int | None = None,
) -> None:
    """Seq-matched deal row. Rejects are delivered by the tracker's callback."""
    fill = tracker.on_new_data(raw)
    if fill is None:
        return
    if not coord.note_seq_fill(fill.seq_no, fill.price, oi_gen=oi_gen, qty=fill.qty):
        logger.warning(
            "[PORTFOLIO] own fill seq=%s x%d @%d not booked: no pending order "
            "(OpenInterest booked it, or the order was already closed)",
            fill.seq_no, fill.qty, fill.price,
        )
        return
    if getattr(coord, "_pending_order", None) is not None:
        return
    if poller is None or not poller.active:
        return
    if fill.action_type != poller.action_type:
        return
    if poller.on_deal_confirmed(fill.action_type) is not None:
        poller.confirm()


def portfolio_order_new_close(current_net_qty: int, target_net_qty: int) -> int:
    """sNewClose for one net order. Master's constants, not a new knob.

    Any reduce is close-only (1): a target of 0, and a same-side reduce
    such as +2 -> +1. Master sends 1 for ``FORCE_CLOSE``, the stop-close
    and the manual flatten, because 2 (auto) opens a naked position when
    the account does not hold what the book says. Close-only is rejected
    instead. Adding exposure is new (0), an entry. A sign change stays 2;
    ``rebalance`` never sends one (it closes to flat first).
    """
    current = int(current_net_qty)
    target = int(target_net_qty)
    if target == 0:
        return 1
    if current == 0:
        return 0
    if (current > 0) == (target > 0):
        return 0 if abs(target) > abs(current) else 1
    return 2


def place_portfolio_net_order(
    intent: NetOrderIntent,
    *,
    futures_account: str,
    user_id: str,
    max_net_lots: int,
    broker,
    order_factory,
    com_available: bool = True,
    account_monitor=None,
    tracker=None,
    poller=None,
) -> str | None:
    """Send one net order. ``resolve_order_symbol`` is not inside the COM try.

    A missing symbol helper propagates. A broker/COM failure returns None
    so the coordinator does not treat it as an accept.
    """
    import run_backtest as rb
    from src.live.trading_guard import TradingGuard

    if not com_available or broker is None or not futures_account:
        rb._log("[PORTFOLIO] Order skipped: COM or futures account unavailable")
        return None
    order_symbol = rb.resolve_order_symbol(intent.symbol)
    rights = getattr(account_monitor, "rights", None) if account_monitor is not None else None
    if not intent.is_risk_reducing and rights:
        try:
            available = float(rights.get("available", "0"))
            cfg = rb.SYMBOL_CONFIG.get(intent.symbol, {})
            req_one, margin_src = rb._margin_table.initial_margin(
                cfg.get("taifex_id", ""),
                path=rb._margin_table.default_cache_path(),
                fallback=cfg.get("init_margin", 0),
            )
            allowed, reason = TradingGuard.check_margin(available, req_one * intent.qty)
            if not allowed:
                rb._log(f"[PORTFOLIO] Margin block ({margin_src}): {reason}")
                return None
        except (ValueError, TypeError):
            pass
    try:
        o_order = order_factory()
        o_order.bstrFullAccount = futures_account
        o_order.bstrStockNo = order_symbol
        o_order.sBuySell = 0 if intent.buy_sell == "BUY" else 1
        o_order.sTradeType = 1   # IOC market for deterministic net rebalance
        o_order.bstrPrice = "M"
        o_order.sDayTrade = 0
        o_order.nQty = max(1, min(int(intent.qty), max(1, max_net_lots * 2)))
        o_order.sNewClose = portfolio_order_new_close(
            intent.current_net_qty, intent.target_net_qty,
        )
        o_order.sReserved = 0
        msg, code = broker.place_order(user_id, o_order, False)
        rb._log(
            f"[PORTFOLIO ORDER] {intent.buy_sell} x{o_order.nQty} {o_order.bstrStockNo} "
            f"code={code} msg={msg}"
        )
        if code != 0:
            return None
        seq = str(msg).strip()
    except Exception as exc:
        rb._log(f"[PORTFOLIO] Order exception: [{type(exc).__name__}] {exc}")
        return None
    if not seq:
        return None
    action = "exit" if intent.is_risk_reducing else "entry"
    if tracker is not None:
        tracker.register_order(
            seq, action, 0, int(intent.price_hint or 0),
            product=order_symbol,
            side="B" if intent.buy_sell == "BUY" else "S",
            new_close="O" if action == "exit" else "N",
            qty=int(intent.qty),
        )
    if poller is not None:
        poller.start(
            action, int(intent.current_net_qty),
            com_available=True, order_seq=seq,
        )
    return seq


def _argv_flag(argv, name: str) -> str:
    for i, arg in enumerate(argv):
        if arg == name and i + 1 < len(argv):
            return str(argv[i + 1])
        if str(arg).startswith(name + "="):
            return str(arg).split("=", 1)[1]
    return ""


def portfolio_restart_hold(coord, stop_active: bool = False, *,
                           stop_flag: bool = False, stop_file=None) -> str:
    """Why a fired restart must not spawn. Halt alerts; the others only defer.

    STOP is the same test the fast tick uses: the file is already there,
    a signal set ``_stop_flag``, or that tick has started the flatten.
    """
    file_there = stop_file is not None and Path(stop_file).exists()
    if stop_active or stop_flag or file_there or coord._operator_stop_flatten_sent:
        return "stop"
    pending = coord._pending_order
    if pending is not None:
        intent = pending.get("intent") if isinstance(pending, dict) else None
        reason = str(getattr(intent, "reason", "") or "")
        return "session_end" if reason.startswith("session_end") else "fill_pending"
    if coord.guard.fill_pending:
        return "fill_pending"
    return "halted" if coord.guard.halted else ""


def portfolio_replacement_command(raw, *, mode, old_pid, frozen, executable, script):
    """Same ``--config`` / ``--mode`` / ``--real-ack``, plus ``--wait-for-pid``.

    Frozen is ``[executable, flags]`` (no ``.py``). Source inserts ``script``.
    """
    flags = ["--config", _argv_flag(raw, "--config") or "portfolio.yaml",
             "--mode", str(mode)]
    ack = _argv_flag(raw, "--real-ack")
    if ack:
        flags += ["--real-ack", ack]
    flags += ["--wait-for-pid", str(int(old_pid))]
    return [executable, *flags] if frozen else [executable, script, *flags]


def _discord_restart(name: str, **kwargs) -> None:
    import run_backtest as rb
    discord = getattr(rb, "_discord", None)
    fn = getattr(discord, name, None)
    if not callable(fn) or not getattr(discord, "enabled", False):
        return
    try:
        fn(**kwargs)
    except Exception as exc:
        rb._log(f"[PORTFOLIO] {name} failed: [{type(exc).__name__}] {exc}")


def portfolio_restart_poll(app, coord, *, mode, raw_argv, stop_active, frozen,
                           executable, script, stop_flag: bool = False,
                           stop_file=None):
    """``observe_app`` plus portfolio holds. ``"restart"`` or None. No flatten."""
    from src.live.degraded_restart import (
        AlertOnly, DegradedRestartPolicy, RestartDecision, save_auto_restart,
    )
    if not getattr(app, "_portfolio_book_taken", False):
        return None
    if getattr(app, "_portfolio_stopping", False):
        return None
    policy = getattr(app, "_restart_policy", None) or DegradedRestartPolicy()
    app._restart_policy = policy
    outcome = policy.observe_app(app, bot_dir=str(coord.state_dir))
    hold = portfolio_restart_hold(
        coord, stop_active, stop_flag=stop_flag, stop_file=stop_file)
    if isinstance(outcome, RestartDecision) and hold:
        if hold == "halted":
            alert = policy._alert_once(outcome.session_key, "halted")
            if isinstance(alert, AlertOnly):
                _discord_restart(
                    "degraded_restart_skipped", bot="portfolio",
                    session_key=outcome.session_key, mode=mode, reason="halted")
        return None
    if isinstance(outcome, RestartDecision):
        save_auto_restart(str(coord.state_dir), outcome.session_key, old_pid=os.getpid())
        net = int(coord.current_real_net_qty)
        kept = "flat" if not net else (
            f"real {'LONG' if net > 0 else 'SHORT'} x{abs(net)} kept")
        app._pending_restart_cmd = portfolio_replacement_command(
            raw_argv, mode=mode, old_pid=os.getpid(), frozen=frozen,
            executable=executable, script=script)
        _discord_restart(
            "degraded_restart_starting", bot="portfolio",
            session_key=outcome.session_key, mode=mode, position_kept=kept,
            old_pid=os.getpid(), strategy="portfolio")
        return "restart"
    if isinstance(outcome, AlertOnly):
        _discord_restart(
            "degraded_restart_skipped", bot="portfolio",
            session_key=outcome.session_key, mode=mode, reason=outcome.reason)
    return None


def portfolio_wait_parent(pid, slot_dir: str, state_dir: str, symbol: str = ""):
    """``wait_for_old_pid`` (60s) then the shared relogin slot. ``(code, release)``."""
    from src.live.degraded_restart import (
        PID_WAIT_S, acquire_relogin_slot, clear_pending_notify, release_relogin_slot,
        wait_for_old_pid,
    )
    from src.live.headless import EXIT_OK, EXIT_TIMEOUT
    from src.live.headless_app import _resolve_discord
    # Before boot, open_portfolio_discord has not run. Same as the per-bot child.
    _resolve_discord(bot="portfolio", symbol=symbol)
    if not wait_for_old_pid(int(pid), timeout_s=PID_WAIT_S):
        _discord_restart(
            "degraded_restart_failed", reason="old process still alive",
            detail=f"pid {pid}", bot="portfolio")
        clear_pending_notify(state_dir)
        return EXIT_TIMEOUT, None
    if not acquire_relogin_slot(slot_dir):
        _discord_restart(
            "degraded_restart_failed", reason="relogin slot timed out",
            detail=str(slot_dir), bot="portfolio")
        clear_pending_notify(state_dir)
        return EXIT_TIMEOUT, None
    return EXIT_OK, (lambda: release_relogin_slot(slot_dir))


def note_portfolio_restart_live(app) -> None:
    """Release the relogin slot and post one recovery line."""
    from src.live.degraded_restart import clear_pending_notify, load_auto_restart
    release = getattr(app, "_release_relogin_slot", None)
    if callable(release):
        try:
            release()
        except Exception:
            pass
        app._release_relogin_slot = None
    state_dir = str(getattr(app, "_portfolio_state_dir", "") or "")
    data = load_auto_restart(state_dir) if state_dir else None
    if not isinstance(data, dict) or data.get("pending_notify") is not True:
        return
    coord = getattr(app, "_portfolio_coord", None)
    net = int(getattr(coord, "current_real_net_qty", 0) or 0) if coord is not None else 0
    kept = "flat" if not net else f"{'LONG' if net > 0 else 'SHORT'} x{abs(net)}"
    _discord_restart(
        "degraded_restart_recovered", strategy="portfolio", position=kept,
        mode=str(getattr(app, "_trading_mode", "") or ""),
        session_key=str(data.get("session_key") or ""))
    clear_pending_notify(state_dir)


def _run_live_single_skcom(
    config_path: str | os.PathLike,
    mode_override: str,
    *,
    login_timeout_s: int = 60,
    wait_for_pid: int = 0,
    raw_argv: list[str] | None = None,
) -> int:
    """Attach ONE single SKCOM HeadlessBotApp connection to PortfolioCoordinator."""
    import time
    import tkinter as tk
    import run_backtest as rb
    from src.live.fill_poller import FillPoller
    from src.live.fill_report import RealFillTracker
    from src.live.headless import (
        EXIT_DEPLOY_REFUSED, EXIT_LOGIN, EXIT_OK, EXIT_USAGE, HeadlessPolicy,
    )
    from src.live.headless_app import HeadlessBotApp, _boot, _teardown
    from src.live.main_heartbeat import HEARTBEAT_INTERVAL_MS
    from src.market_data.bar_builder import BarBuilder
    from src.market_data.models import Tick
    from src.utils.time_utils import combine_sk_datetime

    risk_cfg, _specs, _regime_cfg, opts = load_portfolio_config(config_path)
    sym_cfg = rb.SYMBOL_CONFIG.get(risk_cfg.symbol, {})
    tick_com_symbol = sym_cfg.get("tick_symbol", risk_cfg.symbol)
    raw_argv = list(sys.argv[1:] if raw_argv is None else raw_argv)
    relogin_release = None
    if wait_for_pid:
        slot_dir = str(opts["state_dir"])
        if _specs:
            slot_dir = LiveRunner.bot_dir_for(
                opts["log_dir"], risk_cfg.symbol, _specs[0].sleeve_id)
        waited, relogin_release = portfolio_wait_parent(
            wait_for_pid, slot_dir, str(opts["state_dir"]), symbol=risk_cfg.symbol)
        if waited:
            return waited

    class _PortfolioSkcomApp(HeadlessBotApp):
        def __init__(self, root: tk.Tk, policy: HeadlessPolicy | None = None):
            super().__init__(
                root, policy=policy or HeadlessPolicy(allow_existing_position=False))
            self._portfolio_coord: PortfolioCoordinator | None = None
            self._portfolio_bar_builder = BarBuilder(risk_cfg.symbol, interval=60)
            self._portfolio_tick_com_symbol = tick_com_symbol
            self._portfolio_history_done = False
            self._portfolio_fill_poller = None
            self._portfolio_fill_tracker = None
            self._portfolio_reconcile = False
            self._portfolio_book_taken = False
            self._portfolio_held_bar = None
            self._portfolio_fill_poll_id = None
            self._portfolio_stopping = False
            self._trading_mode = mode_override or "paper"
            # Replaced by the process's PortfolioLoopErrors once it exists.
            self._portfolio_loop_errors = lambda name, exc: rb._log(
                f"[PORTFOLIO] {name} raised: [{type(exc).__name__}] {exc}")

        def subscribe_portfolio_ticks(self) -> bool:
            """Subscribe ONE SKCOM tick stream for all sleeves (the start)."""
            return portfolio_tick_request_ok(
                request_portfolio_ticks(self, risk_cfg.symbol, first=True))

        def _resubscribe_ticks(self, _retry: int = 0):
            # Watchdog, session open and reconnect. The clock is not reset.
            return resubscribe_portfolio_ticks(self, risk_cfg.symbol, _retry)

        def _publish_link_heartbeat(self) -> None:
            # The base reads _live_runner and _trading_mode, which this
            # process never sets. Publish the coordinator's book and guard.
            coord = self._portfolio_coord
            if coord is None:
                return
            from src.live.main_heartbeat import set_link_state, set_loss_state
            try:
                set_loss_state(portfolio_loss_state(coord))
                set_link_state(portfolio_link_state(self, coord, mode_override))
            except Exception as exc:
                rb._log_debug(
                    f"[HEARTBEAT] portfolio link snapshot skipped: "
                    f"[{type(exc).__name__}] {exc}")

        def _apply_link_gate(self) -> None:
            super()._apply_link_gate()
            mirror_link_entries_blocked(self)

        def _maybe_quote_stuck_resubscribe(self) -> None:
            portfolio_quote_stuck_resubscribe(self)

        def _on_disconnected(self, *, from_event: bool = False):
            super()._on_disconnected(from_event=from_event)
            pause_portfolio_feed(self)

        def _on_reconnected(self):
            super()._on_reconnected()
            # A STOP in progress stays frozen: no ticks, so no new orders.
            if self._portfolio_coord is not None and not self._portfolio_stopping:
                rb._log("[PORTFOLIO] SKCOM reconnected — resubscribing single tick feed")
                self._resubscribe_ticks()

        def send_portfolio_net_order(self, intent: NetOrderIntent) -> str | None:
            def _order():
                import comtypes.gen.SKCOMLib as sk
                return sk.FUTUREORDER()

            seq = place_portfolio_net_order(
                intent,
                futures_account=self._futures_account,
                user_id=self.login_user_var.get().strip(),
                max_net_lots=risk_cfg.max_net_lots,
                broker=rb._broker,
                order_factory=_order,
                com_available=bool(rb._com_available and rb.skO is not None),
                account_monitor=self._account_monitor,
                tracker=self._portfolio_fill_tracker,
                poller=self._portfolio_fill_poller,
            )
            coord = self._portfolio_coord
            if seq and coord is not None:
                raise_order_send_floor(coord, self._account_monitor)
                poller = self._portfolio_fill_poller
                if poller is not None and poller.active:
                    self._schedule_portfolio_fill_poll(poller.INITIAL_POLL_DELAY_MS)
            return seq

        def _on_new_data(self, raw: str) -> None:
            coord = self._portfolio_coord
            tracker = self._portfolio_fill_tracker
            if coord is None or tracker is None:
                return super()._on_new_data(raw)
            log_portfolio_new_data(raw, self._futures_account)
            pending = coord._pending_order is not None
            handle_portfolio_new_data(
                coord, tracker, self._portfolio_fill_poller, raw,
                oi_gen=deal_row_floor_gen(self._account_monitor),
            )
            if release_portfolio_fill_wait(
                coord, self._portfolio_fill_poller, was_pending=pending,
            ):
                self._cancel_portfolio_fill_poll()

        def _process_ui_queue(self) -> None:
            super()._process_ui_queue()
            # The base UI drain reschedules only after this returns.
            run_portfolio_guarded(
                "account replies", apply_portfolio_account_replies,
                self._portfolio_loop_errors, self, risk_cfg.symbol, rb._taipei_now,
            )

        def _cancel_portfolio_fill_poll(self) -> None:
            if self._portfolio_fill_poll_id:
                try:
                    self.root.after_cancel(self._portfolio_fill_poll_id)
                except Exception:
                    pass
                self._portfolio_fill_poll_id = None

        def _schedule_portfolio_fill_poll(self, delay_ms: int) -> None:
            self._cancel_portfolio_fill_poll()
            self._portfolio_fill_poll_id = self.root.after(delay_ms, self._poll_portfolio_fill)

        def _poll_portfolio_fill(self) -> None:
            self._portfolio_fill_poll_id = None
            poller = self._portfolio_fill_poller
            outcome, delay = advance_portfolio_fill_poll(self._portfolio_coord, poller)
            if outcome != "again":
                if outcome == "timeout":
                    rb._log("[PORTFOLIO] fill poll timed out — position unknown")
                return
            try:
                if rb._com_available and rb.skO is not None and self._futures_account:
                    portfolio_fill_poll_query(
                        self._account_monitor,
                        rb._broker,
                        com_available=True,
                        futures_account=self._futures_account,
                        user_id=self.login_user_var.get().strip(),
                    )
            except Exception as exc:
                rb._log(f"[PORTFOLIO] FILL POLL GetOpenInterestGW error: {exc}")
            self._portfolio_fill_poll_id = self.root.after(
                delay or poller.POLL_INTERVAL_MS, self._poll_portfolio_fill)

        def _on_com_tick(
            self, date: int, time_hms: int, time_millismicros: int,
            bid: int, ask: int, close: int, qty: int, simulate: int,
            is_history: bool = False,
        ):
            # A raise must not end the base drain loop that calls this.
            run_portfolio_guarded(
                "tick path", self._portfolio_on_com_tick, self._portfolio_loop_errors,
                date, time_hms, time_millismicros, bid, ask, close, qty, simulate,
                is_history,
            )

        def _portfolio_on_com_tick(
            self, date: int, time_hms: int, time_millismicros: int,
            bid: int, ask: int, close: int, qty: int, simulate: int,
            is_history: bool = False,
        ):
            coord = self._portfolio_coord
            if coord is None or simulate:
                return
            try:
                dt_aware = combine_sk_datetime(date, time_hms, time_millismicros)
                dt = dt_aware.replace(tzinfo=None) if dt_aware.tzinfo else dt_aware
            except Exception:
                return
            now_naive = rb._taipei_now().replace(tzinfo=None)
            tick_age = (now_naive - dt).total_seconds()
            maybe_clear_portfolio_quote_stuck(
                self, is_history=is_history, tick_age=tick_age)
            verdict, scaled = portfolio_live_tick(
                tick_age_seconds=tick_age,
                is_history=is_history,
                history_done=self._portfolio_history_done,
                dt=dt,
                close=close,
                bid=bid,
                ask=ask,
                symbol=risk_cfg.symbol,
            )
            if verdict != "drop":
                # Base watchdog bookkeeping: the zombie-feed log line and
                # the IsConnected warn count (a real tick resets both).
                self._first_tick_after_request_logged = True
                self._warn_disconnect_count = 0
            if verdict == "transition":
                self._note_fresh_quote_tick()
                self._tick_watchdog.on_tick(live=True)
                self._portfolio_history_done = True
                coord.set_suppress_strategy(False)
                rb._log("[PORTFOLIO] History tick catchup complete — live sleeve trading enabled")
            elif verdict == "keep":
                if tick_age <= rb.HISTORY_STALENESS_SECONDS:
                    self._note_fresh_quote_tick()
                    self._tick_watchdog.on_tick(live=True)
                else:
                    self._tick_watchdog.on_tick(live=False)
            if scaled is None:
                return
            px, b_px, a_px = scaled
            if px <= 0:
                return
            tick = Tick(symbol=risk_cfg.symbol, dt=dt, price=px, qty=qty, bid=b_px, ask=a_px, simulate=False)
            if feed_strategy_on_tick(self._portfolio_history_done, is_history):
                coord.on_tick(px, qty=qty, bid=b_px, ask=a_px, tick_dt=dt.strftime("%Y-%m-%d %H:%M:%S"))
            bar_1m = self._portfolio_bar_builder.on_tick(tick)
            if bar_1m is not None:
                emit_portfolio_bar(self, coord, bar_1m)

    # Same boot as the per-bot headless deploy: process flag, SKCOM COM
    # objects, event sinks, then the app. No COM is EXIT_NO_COM.
    app, boot_code = _boot(
        HeadlessPolicy(allow_existing_position=False), need_com=True,
        app_cls=_PortfolioSkcomApp,
    )
    if app is None:
        if callable(relogin_release):
            relogin_release()
        return boot_code
    root = app.root
    app._portfolio_state_dir = str(opts["state_dir"])
    app._pending_restart_cmd = None
    if callable(relogin_release):
        app._release_relogin_slot = relogin_release
    app._on_portfolio_ticks_live = lambda: note_portfolio_restart_live(app)
    discord = open_portfolio_discord(risk_cfg.symbol)
    rb._log(
        "[PORTFOLIO] Discord alerts "
        + ("on" if discord is not None and discord.enabled else
           "OFF (discord_bot_token / discord_channel_id not set)")
    )
    discord_err = auto_discord_error(mode_override, discord)
    if discord_err:
        rb._log(f"[PORTFOLIO] {discord_err}")
        print(discord_err, file=sys.stderr)
        _teardown(app)
        if callable(relogin_release):
            relogin_release()
        return EXIT_USAGE
    from src.live.loss_baseline import DailyLossBaseline
    app._portfolio_loss_baseline = DailyLossBaseline(
        str(Path(opts["state_dir"]) / "loss_baseline.json"),
        str(opts.get("state_dir") or "portfolio"),
    )
    app._portfolio_rights_seen = -1
    try:
        app._portfolio_loss_baseline.load(rb._taipei_now())
    except Exception:
        pass
    driver = portfolio_driver(app)
    try:
        coord = build_coordinator_from_config(
            config_path,
            mode_override=mode_override,
            net_broker_executor=app.send_portfolio_net_order if mode_override == "auto" else None,
        )
    except Exception as exc:
        try:
            portfolio_discord_alert(
                getattr(rb, "_discord", None),
                f"[PORTFOLIO] EXIT: config failed: [{type(exc).__name__}] {exc}",
                priority=True,
            )
        except Exception:
            rb._log("[PORTFOLIO] exit alert failed")
        _teardown(app)
        flush_portfolio_discord()
        raise
    app._portfolio_coord = coord
    app._portfolio_fill_poller = FillPoller(coord.guard)
    app._portfolio_fill_tracker = RealFillTracker()
    bind_portfolio_rejection(coord, app._portfolio_fill_tracker, app._portfolio_fill_poller)
    def _discord_alert(msg: str, priority: bool = False) -> None:
        try:
            portfolio_discord_alert(getattr(rb, "_discord", None), msg, priority=priority)
        except Exception:
            rb._log("[PORTFOLIO] Discord alert failed")
            raise

    coord._discord_notify = _discord_alert

    loop_errors = PortfolioLoopErrors(
        rb._log, rb._log_debug, lambda msg: _discord_alert(msg, priority=True))
    app._portfolio_loop_errors = loop_errors

    def _hang_alert(message: str) -> None:
        # Watchdog thread. Same P1 path as the per-bot _start_main_heartbeat.
        rb._log(message)
        notifier = getattr(rb, "_discord", None)
        if notifier is not None and getattr(notifier, "enabled", False):
            notifier.notify(message, priority=True)

    heartbeat = PortfolioHeartbeat(
        [getattr(r, "bot_dir", "") for r in coord.sleeves.values()],
        alert_fn=_hang_alert, log_fn=rb._log,
    )

    def _heartbeat_tick():
        if not heartbeat.active:
            return
        try:
            app._publish_link_heartbeat()
            heartbeat.tick()
        finally:
            if heartbeat.active:
                root.after(HEARTBEAT_INTERVAL_MS, _heartbeat_tick)

    coord.on("on_status", lambda msg: rb._log(msg))
    coord.on("on_net_order", lambda it: rb._log(
        f"[PORTFOLIO NET ORDER] {it.buy_sell} {it.qty} {it.symbol} "
        f"({it.current_net_qty} -> {it.target_net_qty}) @~{it.price_hint} | {it.reason}"
    ))

    stop_file = Path(opts["state_dir"]) / "STOP"
    stop_wait = {"active": False, "deadline": 0.0}

    def _running() -> bool:
        return driver.exit_code is None

    def _fast_tick():
        # One body run. fast_loop reschedules it, also after a raise.
        if not stop_wait["active"] and (driver._stop_flag or stop_file.exists()):
            # Flatten first. The sleeves stop, and drop their locks, only
            # after the flatten is confirmed or the deadline passes.
            begin_operator_stop(app, coord)
            stop_wait["active"] = True
            # Deleted only now: a raise in begin_operator_stop keeps it.
            if stop_file.exists():
                try:
                    stop_file.unlink()
                except OSError:
                    pass
            stop_wait["deadline"] = time.monotonic() + FillPoller.FILL_POLL_TIMEOUT
            pending = getattr(coord, "_pending_order", None) or {}
            stop_wait["seen_seq"] = pending.get("seq")
        if stop_wait["active"]:
            state = step_operator_stop(
                coord, stop_wait, now=time.monotonic(),
                timeout=FillPoller.FILL_POLL_TIMEOUT,
            )
            if state == "wait":
                return
            try:
                finish_operator_stop(coord)
            finally:
                driver.finish(EXIT_OK, "stopped by STOP file or signal")
            return
        coord.on_streaming_poll()

    def _slow_tick():
        # No regime rebalance while a STOP flatten is in flight.
        if stop_wait["active"]:
            return
        coord.on_regime_poll()

    from src.paths import project_root
    _restart_script = os.path.join(project_root(), "scripts", "run_portfolio.py")

    def _restart_tick():
        if driver.exit_code is not None:
            return
        try:
            fired = portfolio_restart_poll(
                app, coord, mode=mode_override, raw_argv=raw_argv,
                stop_active=bool(stop_wait["active"]),
                stop_flag=bool(driver._stop_flag),
                stop_file=stop_file,
                frozen=bool(getattr(sys, "frozen", False)),
                executable=sys.executable, script=_restart_script)
            if fired == "restart":
                # Keep-position exit is the finally end_portfolio, not a flatten.
                driver.finish(EXIT_OK, "degraded auto-restart")
        except Exception as exc:
            rb._log(f"[PORTFOLIO] degraded-restart check failed: "
                    f"[{type(exc).__name__}] {exc}")
        if driver.exit_code is None:
            root.after(2000, _restart_tick)

    # After driver.finish nothing is rescheduled.
    fast_loop = portfolio_loop(
        "fast tick", _fast_tick, every_ms=250, after=root.after,
        alive=_running, on_error=loop_errors,
    )
    slow_loop = portfolio_loop(
        "regime poll", _slow_tick, every_ms=30_000, after=root.after,
        alive=lambda: _running() and not stop_wait["active"], on_error=loop_errors,
    )

    lifecycle = {"started": False}

    def _start_portfolio(broker_net: int | None = None):
        # ``broker_net`` is the pre-start OpenInterest read (auto only).
        n_reloaded = coord.reload_saved_bars()
        if n_reloaded > 0:
            rb._log(f"[PORTFOLIO] Reloaded {n_reloaded} saved 1m bars across sleeves")
        try:
            refusal = begin_portfolio(coord, lifecycle, broker_net_qty=broker_net)
        except Exception as exc:
            driver.finish(
                EXIT_DEPLOY_REFUSED,
                f"portfolio start failed: [{type(exc).__name__}] {exc}",
            )
            return
        if refusal:
            driver.finish(EXIT_DEPLOY_REFUSED, f"portfolio start refused: {refusal}")
            return
        # start_all took the book: account replies may move it from here.
        app._portfolio_book_taken = True
        clear_stale_portfolio_stop(opts["state_dir"], rb._log)
        arm_portfolio_debug_log(opts["state_dir"])
        root.after(2000, _restart_tick)
        try:
            app._apply_link_gate()
        except Exception as exc:
            rb._log(f"[PORTFOLIO] link gate skipped: [{type(exc).__name__}] {exc}")
        # The sleeve locks are ours now. Before the tick subscription, so a
        # COM call on this thread is stamped (as the per-bot deploy does).
        heartbeat.start()
        app._publish_link_heartbeat()
        root.after(HEARTBEAT_INTERVAL_MS, _heartbeat_tick)
        if not app.subscribe_portfolio_ticks():
            driver.finish(EXIT_DEPLOY_REFUSED, "SKCOM RequestTicks subscription failed")
            return
        root.after(TICK_WATCHDOG_MS, portfolio_loop(
            "tick watchdog", lambda: check_portfolio_tick_watchdog(app),
            every_ms=TICK_WATCHDOG_MS, after=root.after,
            alive=_running, on_error=loop_errors,
        ))
        try:
            portfolio_discord_alert(
                getattr(rb, "_discord", None),
                f"[PORTFOLIO] started mode={mode_override} sleeves={len(coord.sleeves)} "
                f"book {int(coord.current_real_net_qty):+d}"
                + (f" HALTED: {coord.guard.halt_reason}" if coord.guard.halted else ""),
            )
        except Exception as exc:
            rb._log(f"[PORTFOLIO] Discord start line failed: [{type(exc).__name__}] {exc}")
        root.after(250, fast_loop)
        root.after(30_000, slow_loop)

    def _start_auto_after_book():
        # Query OpenInterest and FutureRights before any order. The 30s poll
        # is the same ``_start_account_polling`` the GUI deploy uses.
        def _refuse(reason: str) -> None:
            rb._log(f"[PORTFOLIO] {reason}")
            driver.finish(EXIT_DEPLOY_REFUSED, reason)

        start_auto_after_book(
            app, risk_cfg.symbol, refuse=_refuse, start=_start_portfolio)

    def _wait_account():
        if mode_override == "paper":
            _start_portfolio()
            return
        deadline = time.monotonic() + 20.0

        def _poll_acct():
            if driver.exit_code is not None:
                return
            if app._futures_account:
                _start_auto_after_book()
            elif time.monotonic() > deadline:
                driver.finish(EXIT_LOGIN, "futures account not received — refusing auto mode")
            else:
                root.after(500, _poll_acct)

        _poll_acct()

    root.after(100, lambda: driver.login(login_timeout_s, _wait_account))
    try:
        root.mainloop()
    finally:
        app._live_tick_active = False
        try:
            # Crash / mainloop exit keeps the position. Only the STOP file flattens.
            end_portfolio(coord, lifecycle)
        finally:
            heartbeat.stop()
            # LeaveMonitor, COM release and root.destroy, as headless deploy.
            # Sleeve locks were released by end_portfolio above.
            _teardown(app)
            release = getattr(app, "_release_relogin_slot", None)
            if callable(release):
                release()
            rb._close_debug_log()
            flush_portfolio_discord()
    code = int(driver.exit_code or 0)
    cmd = getattr(app, "_pending_restart_cmd", None)
    if cmd:
        from src.live.headless import EXIT_BOT_STOPPED, cli_stdout_path, spawn_detached
        from src.paths import project_root as _root
        try:
            proc = spawn_detached(
                cmd, cli_stdout_path(str(opts["state_dir"])), cwd=_root())
            rb._log(f"[PORTFOLIO] spawned replacement pid={proc.pid}")
        except OSError as exc:
            _discord_restart(
                "degraded_restart_failed", reason="spawn failed",
                detail=f"{type(exc).__name__}: {exc}", bot="portfolio")
            code = EXIT_BOT_STOPPED
    return code


HALT_CLEAR_LOG = "halt_clears.jsonl"


def _operator_name() -> str:
    try:
        import getpass
        return getpass.getuser()
    except Exception:
        return os.environ.get("USERNAME") or os.environ.get("USER") or "?"


def clear_portfolio_halt(config_path: str | os.PathLike, confirm_net: int) -> tuple[int, str]:
    """Offline halt clear. Returns (exit code, message).

    Refused while any sleeve .lock names a live pid. ``confirm_net`` is
    the broker net the operator checked; it becomes the saved net, so the
    next auto start still halts unless OpenInterest matches it. Each clear
    is appended to ``halt_clears.jsonl`` beside the state file, with who
    and when, before the state file changes.
    """
    import socket
    from datetime import datetime

    from src.portfolio.coordinator import _atomic_write_json

    risk_cfg, specs, _regime_cfg, opts = load_portfolio_config(config_path)
    for spec in specs:
        bot_dir = os.path.join(
            opts["log_dir"], f"{spec.symbol or risk_cfg.symbol}_{spec.sleeve_id}")
        locked, pid = LiveRunner.check_lock(bot_dir)
        if locked:
            return 1, (f"refused: {bot_dir} is locked by live pid {pid}. "
                       f"Stop the portfolio first.")
    net = int(confirm_net)
    if abs(net) > int(risk_cfg.max_net_lots):
        return 1, (f"refused: --confirm-net {net:+d} is over max_net_lots "
                   f"{int(risk_cfg.max_net_lots)}")
    st_path = Path(opts["state_dir"]) / STATE_FILENAME
    try:
        raw = json.loads(st_path.read_text(encoding="utf-8"))
    except (OSError, ValueError) as exc:
        return 1, f"refused: cannot read {st_path}: {exc}"
    if not isinstance(raw, dict):
        return 1, f"refused: {st_path} is not a JSON object"
    reason = str(raw.get("guard_reason") or "")
    # Same test as PortfolioCoordinator._restore_persisted_halt.
    if raw.get("guard_halted") is not True or reason in ("", "daily_loss_limit"):
        return 1, f"not halted ({reason or 'no halt reason'}); nothing changed"
    entry = {
        "cleared_at": datetime.now().astimezone().isoformat(timespec="seconds"),
        "user": _operator_name(),
        "host": socket.gethostname(),
        "pid": os.getpid(),
        "halt_reason": reason,
        "saved_net": raw.get("current_real_net_qty"),
        "pending_target_net": raw.get("pending_target_net"),
        "confirmed_net": net,
    }
    log_path = st_path.parent / HALT_CLEAR_LOG
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(json.dumps(entry, ensure_ascii=False) + "\n")
    except OSError as exc:
        return 1, f"refused: cannot write {log_path}: {exc}"
    try:
        saved_net = int(raw.get("current_real_net_qty"))
    except (TypeError, ValueError):
        saved_net = None
    avg_dropped = saved_net != net
    if avg_dropped:
        # The saved average belongs to the saved net, not to N. 0.0 is
        # "unknown", and a top-level key hides the stats fallback.
        raw["avg_real_entry_price"] = 0.0
    raw["guard_halted"] = False
    raw["guard_reason"] = "daily_loss_limit" if raw.get("guard_paused") else ""
    raw["current_real_net_qty"] = net
    raw.pop("pending_target_net", None)
    guard = raw.get("trading_guard")
    if isinstance(guard, dict):
        guard["fill_pending"] = False
        guard["fill_pending_type"] = ""
    try:
        _atomic_write_json(st_path, raw)
    except OSError as exc:
        return 1, f"FAILED to write {st_path}: {exc} (logged in {log_path}, still halted)"
    msg = (f"halt cleared by {entry['user']}@{entry['host']}: {reason}. "
           f"Saved net {net:+d}. The next auto start halts again unless "
           f"OpenInterest is {net:+d}.")
    if net != 0:
        msg += " The first rebalance then moves the book to the sleeves' target."
    if avg_dropped and net != 0:
        msg += (" The saved average entry was dropped (unknown), so the "
                "close of this book books no simulated P&L.")
    logger.warning("[PORTFOLIO] %s", msg)
    return 0, msg


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tai-robot single-SKCOM PortfolioCoordinator CLI")
    parser.add_argument("--config", default="portfolio.yaml", help="Path to portfolio.yaml")
    parser.add_argument("--mode", choices=("replay", "paper", "auto"), default="paper")
    parser.add_argument("--replay-csv", default="", help="1-min OHLCV CSV path for --mode replay")
    parser.add_argument("--status", action="store_true", help="Print latest portfolio_state.json and exit")
    parser.add_argument("--login-timeout", type=int, default=60, help="SKCOM login/quote ready timeout (sec)")
    parser.add_argument("--real-ack", default="", help="Required with --mode auto: 實單")
    parser.add_argument(
        "--clear-halt", action="store_true",
        help="Offline: clear a saved halt and exit. Needs --confirm-net. "
             "Refused while the portfolio is running.")
    parser.add_argument(
        "--confirm-net", type=int, default=None,
        help="With --clear-halt: the broker net position you checked (e.g. 0)")
    parser.add_argument("--log-level", default="INFO")
    parser.add_argument("--wait-for-pid", type=int, default=0, help=argparse.SUPPRESS)
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    if args.clear_halt:
        if args.confirm_net is None:
            parser.error("--clear-halt requires --confirm-net N (the broker net you checked)")
        code, msg = clear_portfolio_halt(args.config, args.confirm_net)
        print(msg, file=sys.stderr if code else sys.stdout)
        return code

    ack_err = real_mode_ack_error(args.mode, args.real_ack)
    if ack_err:
        print(ack_err, file=sys.stderr)
        return 2

    if args.status:
        _, _, _, opts = load_portfolio_config(args.config)
        st_path = Path(opts["state_dir"]) / STATE_FILENAME
        if not st_path.is_file():
            print(json.dumps({"error": f"state file not found: {st_path}"}))
            return 1
        print(st_path.read_text(encoding="utf-8"))
        return 0

    if args.mode == "replay":
        if not args.replay_csv:
            parser.error("--replay-csv is required when --mode replay")
        res = run_replay(args.config, args.replay_csv)
        print(json.dumps(res, ensure_ascii=False, indent=2))
        return 0

    raw = list(sys.argv[1:] if argv is None else argv)
    return _run_live_single_skcom(
        args.config, args.mode, login_timeout_s=args.login_timeout,
        wait_for_pid=int(args.wait_for_pid or 0), raw_argv=raw)


if __name__ == "__main__":
    raise SystemExit(main())
