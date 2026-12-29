"""Portfolio quote-zombie restart. The per-bot policy is used as-is.

This module adds the coordinator's pending order and halt, then the same
save / command / relogin-slot / recovery notify the headless bot uses.
A halt alerts once and does not spawn. Auth-expiry (#483) reuses the
same once-per-session keep-position path; if that restart is not
eligible the coordinator halt is persisted. The command never adds
``--allow-unknown-position``, ``--clear-halt``, or ``--confirm-net``.
"""

from __future__ import annotations

import os
import sys
from types import SimpleNamespace

from src.live.degraded_restart import (
    DEFAULT_RELOGIN_WAIT_S,
    PID_WAIT_S,
    AlertOnly,
    Defer,
    RestartDecision,
    acquire_relogin_slot,
    clear_pending_notify,
    holding_real_position,
    load_auto_restart,
    operator_restart_block,
    poll_old_pid_until_exit_or_budget,
    release_relogin_slot,
    restart_count_for_alert,
    save_auto_restart,
    wait_for_old_pid,
)
from src.live.headless import EXIT_BOT_STOPPED, EXIT_OK, EXIT_TIMEOUT, restart_command

RESTART_POLL_MS = 2_000


def observe_portfolio(policy, app, coord, state_dir: str):
    """Per-bot gates, then coordinator fill-pending and halt.

    A halted coordinator alerts once per session and is not spawned.
    ``coord.guard.fill_pending`` and ``coord._pending_order`` defer the
    restart and do not consume the session.
    """
    if getattr(app, "_portfolio_coord", None) is None:
        try:
            app._portfolio_coord = coord
        except Exception:
            pass
    outcome = policy.observe_app(app, bot_dir=state_dir)
    if not isinstance(outcome, RestartDecision):
        return outcome
    if coord.guard.halted:
        return policy._alert_once(outcome.session_key, "halted")
    pending = coord._pending_order is not None or bool(coord.guard.fill_pending)
    if pending:
        return Defer("fill_pending")
    return outcome


def portfolio_restart_command(raw_argv: list[str], *, mode: str, old_pid: int) -> list[str]:
    """Same portfolio argv, plus the headless resume/wait/stagger flags.

    ``keep_confirmed_real_position`` stays false: the child resumes through
    the normal OpenInterest check, not ``--allow-existing-position``.
    ``--resume`` is the flag ``restart_command`` adds; the portfolio start
    already resumes. Mode is the mode already running.
    """
    from src.paths import project_root

    args = [part for part in raw_argv if not part.endswith("run_portfolio.py")]
    script = os.path.join(project_root(), "scripts", "run_portfolio.py")
    return restart_command(
        args,
        frozen=False,
        executable=sys.executable,
        script=script,
        trading_mode=str(mode),
        old_pid=int(old_pid),
        keep_confirmed_real_position=False,
    )


def _coord_app(coord):
    return SimpleNamespace(_portfolio_coord=coord)


def _coord_holding(coord) -> bool:
    if coord is None:
        return False
    return holding_real_position(_coord_app(coord))


def _position_kept(coord) -> str:
    if not _coord_holding(coord):
        return "flat"
    net = int(getattr(coord, "current_real_net_qty", 0) or 0)
    if net != 0:
        side = "LONG" if net > 0 else "SHORT"
        return f"real {side} x{abs(net)} kept"
    spec_by_id = getattr(coord, "_spec_by_id", None) or {}
    sleeves = getattr(coord, "sleeves", None) or {}
    auto = str(getattr(coord, "execution_mode", "") or "") == "auto"
    for sid, runner in getattr(sleeves, "items", lambda: [])():
        spec = spec_by_id.get(sid) if hasattr(spec_by_id, "get") else None
        if auto and (spec is None or str(getattr(spec, "execution_mode", "") or "") != "real"):
            continue
        broker = getattr(runner, "broker", None)
        try:
            size = int(getattr(broker, "position_size", 0) or 0)
        except (TypeError, ValueError):
            continue
        if size <= 0:
            continue
        side = getattr(broker, "position_side", None)
        side_s = getattr(side, "value", side) or ""
        kind = "real" if auto else "sim"
        return f"{kind} {side_s} x{size} kept".strip()
    return "position kept"


def notify_restart_starting(coord, mode: str, session_key: str) -> None:
    import run_backtest as rb

    kept = _position_kept(coord)
    rb._log(f"[PORTFOLIO] degraded auto-restart session={session_key} "
            f"mode={mode} {kept} pid={os.getpid()}")
    discord = getattr(rb, "_discord", None)
    method = getattr(discord, "degraded_restart_starting", None)
    if not callable(method) or not getattr(discord, "enabled", False):
        return
    try:
        method(bot="portfolio", session_key=session_key, mode=mode,
               position_kept=kept, old_pid=os.getpid(), strategy="portfolio",
               holding=_coord_holding(coord),
               restart_count=restart_count_for_alert(
                   str(getattr(coord, "state_dir", "") or ""), session_key))
    except Exception as exc:
        rb._log(f"[PORTFOLIO] restart-starting alert failed: "
                f"[{type(exc).__name__}] {exc}")


def notify_restart_skipped(mode: str, session_key: str, reason: str,
                           *, coord=None, state_dir: str = "") -> None:
    import run_backtest as rb

    rb._log(f"[PORTFOLIO] degraded auto-restart skipped ({reason}) "
            f"session={session_key} mode={mode}")
    discord = getattr(rb, "_discord", None)
    method = getattr(discord, "degraded_restart_skipped", None)
    if not callable(method) or not getattr(discord, "enabled", False):
        return
    holding = _coord_holding(coord) if coord is not None else False
    try:
        method(bot="portfolio", session_key=session_key, mode=mode, reason=reason,
               holding=holding,
               restart_count=restart_count_for_alert(state_dir, session_key)
               if state_dir else None)
    except Exception as exc:
        rb._log(f"[PORTFOLIO] restart-skipped alert failed: "
                f"[{type(exc).__name__}] {exc}")


def maybe_portfolio_operator_restart(app, coord, driver, *, mode: str,
                                     raw_argv: list[str]) -> None:
    """Honour ``RESTART`` in the portfolio state dir. Never writes STOP."""
    from src.live.degraded_restart import DegradedRestartPolicy
    from src.live.headless import clear_restart_keep, restart_keep_requested

    if getattr(driver, "exit_code", None) is not None:
        return
    if not getattr(app, "_portfolio_book_taken", False):
        return
    if getattr(app, "_portfolio_stopping", False):
        return
    state_dir = str(coord.state_dir)
    if not restart_keep_requested(state_dir):
        return
    policy = getattr(app, "_restart_policy", None)
    if policy is None:
        policy = DegradedRestartPolicy()
        app._restart_policy = policy
    session_key = policy._session_for(policy._now_dt())
    watchdog = getattr(app, "_tick_watchdog", None)
    order_symbol = getattr(watchdog, "order_symbol", None) if watchdog else None
    try:
        mins_left = policy._minutes_left(order_symbol)
    except TypeError:
        mins_left = policy._minutes_left()
    if getattr(app, "_portfolio_coord", None) is None:
        try:
            app._portfolio_coord = coord
        except Exception:
            pass
    blocked = operator_restart_block(
        app, session_key=session_key, mins_left=mins_left)
    if not blocked:
        pending = coord._pending_order is not None or bool(coord.guard.fill_pending)
        if pending:
            blocked = "fill_pending"
        elif coord.guard.halted:
            blocked = "halted"
    if blocked == "fill_pending":
        import run_backtest as rb
        rb._log("[PORTFOLIO] restart-keep deferred (fill_pending)")
        return
    if blocked:
        clear_restart_keep(state_dir)
        notify_restart_skipped(
            mode, str(session_key or ""), blocked,
            coord=coord, state_dir=state_dir)
        return
    clear_restart_keep(state_dir)
    cmd = portfolio_restart_command(
        list(raw_argv), mode=mode, old_pid=os.getpid())
    save_auto_restart(
        state_dir, str(session_key), old_pid=os.getpid(), operator=True)
    notify_restart_starting(coord, mode, str(session_key))
    app._pending_restart_cmd = cmd
    _flush_auth_discord()
    driver.finish(EXIT_OK, "operator restart-keep")


def maybe_portfolio_degraded_restart(app, coord, driver, *, mode: str,
                                     raw_argv: list[str]) -> None:
    """One keep-position restart per open session, or one alert.

    Does not flatten and does not write STOP. The process exit saves
    sleeve sessions with the position still open.
    """
    from src.live.degraded_restart import DegradedRestartPolicy

    if getattr(driver, "exit_code", None) is not None:
        return
    if not getattr(app, "_portfolio_book_taken", False):
        return
    if getattr(app, "_portfolio_stopping", False):
        return
    policy = getattr(app, "_restart_policy", None)
    if policy is None:
        policy = DegradedRestartPolicy()
        app._restart_policy = policy
    state_dir = str(coord.state_dir)
    outcome = observe_portfolio(policy, app, coord, state_dir)
    halted = bool(
        getattr(app, "_auth_expired_halted", False)
        or getattr(coord.guard, "halted", False)
    )
    if isinstance(outcome, RestartDecision) and not halted:
        cmd = portfolio_restart_command(
            list(raw_argv), mode=mode, old_pid=os.getpid())
        save_auto_restart(
            state_dir, outcome.session_key, old_pid=os.getpid(),
            operator=getattr(outcome, "reason", "") == "operator_restart",
        )
        notify_restart_starting(coord, mode, outcome.session_key)
        app._pending_restart_cmd = cmd
        _flush_auth_discord()
        driver.finish(EXIT_OK, "degraded auto-restart")
        return
    if isinstance(outcome, RestartDecision) and halted:
        outcome = AlertOnly(outcome.session_key, "halted")
    if isinstance(outcome, AlertOnly):
        notify_restart_skipped(
            mode, outcome.session_key, outcome.reason,
            coord=coord, state_dir=state_dir)
    from src.live.degraded_restart import auth_restart_refused
    if getattr(app, "_auth_expired", False) and auth_restart_refused(outcome):
        fail = getattr(app, "_fail_closed_auth_expired", None)
        reason = str(getattr(outcome, "reason", "") or "restart_ineligible")
        if callable(fail):
            fail(reason)
        else:
            _fail_closed_portfolio_auth(coord, reason)


def _flush_auth_discord() -> None:
    import run_backtest as rb
    discord = getattr(rb, "_discord", None)
    flush = getattr(discord, "flush", None)
    if not callable(flush):
        return
    try:
        from src.live.discord_notify import FLUSH_EXIT_TIMEOUT_S
        flush(FLUSH_EXIT_TIMEOUT_S)
    except Exception as exc:
        rb._log(f"[PORTFOLIO] auth-expiry discord flush failed: "
                f"[{type(exc).__name__}] {exc}")


def _fail_closed_portfolio_auth(coord, reason: str) -> None:
    """Persist the coordinator halt after an auth-expiry restart is refused."""
    import run_backtest as rb

    halt_reason = (
        f"auth_expired code={getattr(coord, '_auth_expired_code', '')} "
        f"({reason})"
    )
    if not getattr(coord.guard, "halted", False):
        coord.guard.on_position_unknown(halt_reason)
    try:
        coord.persist_state()
    except Exception as exc:
        rb._log(f"[PORTFOLIO] auth-expiry halt persist failed: "
                f"[{type(exc).__name__}] {exc}")
    rb._log(f"[PORTFOLIO] auth-expiry fail-closed: {halt_reason}")
    _flush_auth_discord()


def on_portfolio_ticks_live(app, symbol: str) -> None:
    """Drop the relogin slot and post one recovery line. Failures do not abort."""
    import run_backtest as rb

    release = getattr(app, "_release_relogin_slot", None)
    if callable(release):
        try:
            release()
        except Exception as exc:
            rb._log(f"[PORTFOLIO] relogin slot release failed: "
                    f"[{type(exc).__name__}] {exc}")
        app._release_relogin_slot = None
    state_dir = str(getattr(app, "_portfolio_state_dir", "") or "")
    if not state_dir:
        return
    data = load_auto_restart(state_dir)
    if not isinstance(data, dict) or data.get("pending_notify") is not True:
        return
    session_key = str(data.get("session_key") or "")
    coord = getattr(app, "_portfolio_coord", None)
    kept = _position_kept(coord) if coord is not None else "flat"
    mode = str(getattr(app, "_trading_mode", "") or "")
    rb._log(f"[PORTFOLIO] resumed after degraded restart: {symbol} "
            f"session={session_key}")
    discord = getattr(rb, "_discord", None)
    method = getattr(discord, "degraded_restart_recovered", None)
    if callable(method) and getattr(discord, "enabled", False):
        try:
            method(strategy="portfolio", position=kept, mode=mode,
                   session_key=session_key)
        except Exception as exc:
            rb._log(f"[PORTFOLIO] recovered notify failed: "
                    f"[{type(exc).__name__}] {exc}")
            return
    clear_pending_notify(state_dir)


def wait_portfolio_predecessor(slot_dir: str, *, state_dir: str, old_pid: int,
                               symbol: str, stagger: bool) -> tuple[int, object]:
    """Pid wait then the shared relogin slot. ``(0, release)`` or an exit code.

    ``release`` is None when this process does not hold the slot. A timeout
    clears ``pending_notify`` the same way a per-bot replacement does.
    """
    import run_backtest as rb
    from src.live.headless_app import (
        _emit_restart_failed, _emit_restart_still_waiting,
    )
    from src.market_data.kline_config import resolve_order_symbol

    old_pid = int(old_pid or 0)
    if old_pid > 0:
        rb.attach_app_log_handlers()
        rb._safe_log(f"[PORTFOLIO] pid-wait start old={old_pid}")
        if not wait_for_old_pid(old_pid, timeout_s=PID_WAIT_S):
            order_symbol = resolve_order_symbol(symbol) if symbol else symbol
            _emit_restart_still_waiting(
                old_pid, PID_WAIT_S, bot="portfolio", symbol=symbol,
                order_symbol=order_symbol)
            outcome, mins_left = poll_old_pid_until_exit_or_budget(
                old_pid, order_symbol)
            if outcome == "budget":
                _emit_restart_failed(
                    "old process still alive",
                    detail=f"pid {old_pid} still alive order={order_symbol} "
                           f"mins_left={mins_left}",
                    bot="portfolio", symbol=symbol)
                clear_pending_notify(state_dir)
                return EXIT_TIMEOUT, None
            rb._safe_log(f"[PORTFOLIO] old pid {old_pid} exited")
    release = None
    if stagger:
        if not acquire_relogin_slot(slot_dir, wait_s=DEFAULT_RELOGIN_WAIT_S):
            _emit_restart_failed(
                "relogin stagger timed out",
                detail=f"could not lock .relogin.slot within "
                       f"{int(DEFAULT_RELOGIN_WAIT_S)}s",
                bot="portfolio", symbol=symbol)
            clear_pending_notify(state_dir)
            return EXIT_TIMEOUT, None

        def _release(directory=slot_dir) -> None:
            release_relogin_slot(directory)

        release = _release
    return EXIT_OK, release


def spawn_portfolio_replacement(cmd: list[str], state_dir: str):
    """Start the one replacement. Caller has already torn the old process down."""
    import run_backtest as rb
    from src.live.headless import cli_stdout_path, spawn_detached
    from src.live.headless_app import _emit_restart_failed
    from src.paths import project_root

    try:
        proc = spawn_detached(cmd, cli_stdout_path(state_dir), cwd=project_root())
    except OSError as exc:
        _emit_restart_failed(
            "spawn failed", detail=f"{type(exc).__name__}: {exc}",
            bot="portfolio", symbol="")
        clear_pending_notify(state_dir)
        rb._log(f"[PORTFOLIO] spawn failed: [{type(exc).__name__}] {exc}")
        return EXIT_BOT_STOPPED
    rb._log(f"[PORTFOLIO] spawned replacement pid={proc.pid}")
    _flush_auth_discord()
    return EXIT_OK
