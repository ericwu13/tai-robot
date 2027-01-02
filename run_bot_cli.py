"""Headless CLI for tai-robot — deploy, stop and inspect live bots, run backtests.

Runs the same live-bot machinery as run_backtest.py (the Tk workbench)
on a hidden window, so nothing about order handling, fill tracking,
reconnects or session-end close differs between a GUI bot and a CLI bot.

Examples (source / oreopie):
  python run_bot_cli.py strategies
  python run_bot_cli.py deploy --symbol TMF00 --bot night1 --strategy "H4 Bollinger" --mode paper
  python run_bot_cli.py deploy --symbol TMF00 --bot regime1 --regime \\
      --long-strategy "H4 Bollinger Long" --short-strategy "AI: SomeShort" --news
  python run_bot_cli.py stop --symbol TMF00 --bot night1 --wait 60
  python run_bot_cli.py restart-keep --symbol TMF00 --bot night1
  python run_bot_cli.py restart-keep --config ../portfolio.yaml
  python run_bot_cli.py list
  python run_bot_cli.py status --symbol TMF00 --bot night1 --json
  python run_bot_cli.py backtest --symbol TX00 --strategy "1m SMA" --start 20260101 --end 20260301
  python run_bot_cli.py evolve-portfolio --config ../portfolio.yaml --dry-run --no-discord
  python run_bot_cli.py scorecard --config ../portfolio.yaml --day 2026-12-21
  python run_bot_cli.py monthly-netting --config ../portfolio.yaml --month 2026-12
  python run_bot_cli.py news-outcome --config ../portfolio.yaml --news-log data/news/news_log.jsonl

Packaged EXE (no Python on PATH), from the install folder:
  tai_backtest.exe list
  tai_backtest.exe deploy --symbol TMF00 --bot night1 --strategy "H4 Bollinger" \\
      --mode paper --detach --wait-ready 240

Exit codes: 0 ok · 1 usage · 2 login/connection · 3 COM unavailable ·
4 deploy refused · 5 bot stopped on its own · 6 timeout · 7 backtest failed.
"""

from __future__ import annotations

import os
import sys

# Source CLI is __main__ for `python run_bot_cli.py`. A spawn child of that
# process must run freeze_support and exit before headless imports the bot.
# The frozen EXE enters through run_backtest.py instead; this guard is the
# source-shaped counterpart and uses the same helper.
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    from src.paths import is_multiprocessing_child
    if is_multiprocessing_child():
        raise SystemExit(0)

import time

# Same roots as the GUI (src.paths): frozen → EXE dir + _MEIPASS, source →
# repo root. dirname(__file__) is inside the bundle when frozen and must
# not be used for data/live, strategies, or the detach cwd.
from src.paths import bundle_root, project_root

for _path in (project_root(), bundle_root()):
    if _path and _path not in sys.path:
        sys.path.insert(0, _path)

from src.live.headless import (  # noqa: E402
    EXIT_BOT_STOPPED, EXIT_OK, EXIT_TIMEOUT, EXIT_USAGE, HeadlessConfigError,
    bot_info, bots_as_json, build_parser, child_command, cli_stdout_path,
    format_bot_table, list_bots, parse_yyyymmdd, request_restart_keep,
    request_stop, spawn_detached, tail_lines, wait_for_ready,
)


def _base_dir() -> str:
    return os.path.join(project_root(), "data", "live")


def _strategies_dir() -> str:
    return os.path.join(project_root(), "strategies")


def cmd_list(args) -> int:
    bots = list_bots(_base_dir(), args.symbol)
    print(bots_as_json(bots) if args.json else format_bot_table(bots))
    return EXIT_OK


def cmd_status(args) -> int:
    info = bot_info(_base_dir(), args.symbol, args.bot)
    if args.json:
        print(bots_as_json([info]))
    else:
        print(format_bot_table([info]))
        print(f"dir: {info.bot_dir}")
    return EXIT_OK


def cmd_restart_keep(args) -> int:
    """Write RESTART so the live process resumes and keeps the position."""
    config = str(getattr(args, "config", "") or "")
    symbol = str(getattr(args, "symbol", "") or "")
    bot = str(getattr(args, "bot", "") or "")
    if config:
        from src.portfolio.config_loader import load_portfolio_config
        _risk, _specs, _regime, opts = load_portfolio_config(config)
        state_dir = str(opts["state_dir"])
        path = request_restart_keep(state_dir, "cli restart-keep portfolio")
        print(f"restart-keep requested for portfolio: {path}")
        print("keeps the open position; does not write STOP and does not flatten")
        return EXIT_OK
    if not symbol or not bot:
        print("error: restart-keep needs --symbol and --bot, or --config",
              file=sys.stderr)
        return EXIT_USAGE
    info = bot_info(_base_dir(), symbol, bot)
    if not info.running:
        print(f"{symbol}_{bot} is not running (no live .lock)")
        return EXIT_USAGE
    path = request_restart_keep(info.bot_dir)
    print(f"restart-keep requested for {symbol}_{bot} (PID {info.pid}): {path}")
    print("keeps the open position; does not write STOP and does not flatten")
    return EXIT_OK


def cmd_stop(args) -> int:
    info = bot_info(_base_dir(), args.symbol, args.bot)
    if not info.running:
        print(f"{args.symbol}_{args.bot} is not running (no live .lock)")
        return EXIT_USAGE
    path = request_stop(info.bot_dir)
    print(f"STOP requested for {args.symbol}_{args.bot} (PID {info.pid}): {path}")
    print("note: only headless bots (run_bot_cli.py, or tai_backtest.exe "
          "<command>) poll the STOP file; a GUI-deployed bot must be "
          "stopped from the workbench")
    if not args.wait:
        return EXIT_OK
    deadline = time.monotonic() + args.wait
    while time.monotonic() < deadline:
        time.sleep(1)
        if not bot_info(_base_dir(), args.symbol, args.bot).running:
            print("bot stopped")
            return EXIT_OK
    print(f"bot still running after {args.wait}s", file=sys.stderr)
    return EXIT_TIMEOUT


def cmd_strategies(args) -> int:
    import run_backtest as rb
    from src.ai.strategy_store import StrategyStore
    rb.load_saved_ai_strategies(StrategyStore(_strategies_dir()))
    for name, cls in rb.STRATEGIES.items():
        note = "  (news-only, not a regime leg)" if name in rb.NEWS_ONLY_STRATEGIES else ""
        print(f"{name}    [type={cls.kline_type} min={cls.kline_minute}]{note}")
    return EXIT_OK


def cmd_deploy(args) -> int:
    if args.detach:
        return launch_detached(args)
    from src.live.headless_app import run_deploy
    return run_deploy(args)


def launch_detached(args) -> int:
    """Re-run this deploy command as a detached child and (optionally) wait
    until it is live. The child owns the bot; this process only reports."""
    from src.live.live_runner import LiveRunner
    root = project_root()
    bot_dir = LiveRunner.bot_dir_for(_base_dir(), args.symbol, args.bot)
    stdout_path = cli_stdout_path(bot_dir)
    frozen = bool(getattr(sys, "frozen", False))
    cmd = child_command(
        args._raw_argv,
        frozen=frozen,
        executable=sys.executable,
        script=os.path.abspath(__file__),
    )
    os.makedirs(bot_dir, exist_ok=True)
    offset = os.path.getsize(stdout_path) if os.path.exists(stdout_path) else 0
    proc = spawn_detached(cmd, stdout_path, cwd=root)
    import subprocess
    if frozen:
        shown = subprocess.list2cmdline(cmd)
    else:
        shown = "run_bot_cli.py " + subprocess.list2cmdline(cmd[2:])
    print(f"spawned PID {proc.pid}: {shown}")
    print(f"stdout: {stdout_path}")
    if not args.wait_ready:
        return EXIT_OK
    state, code = wait_for_ready(proc.poll, bot_dir, stdout_path, args.wait_ready,
                                 proc.pid, start_offset=offset)
    tail = tail_lines(stdout_path, 15, start_offset=offset)
    if state == "ready":
        print(f"READY: {args.symbol}_{args.bot} is live (PID {proc.pid}, lock acquired, "
              "tick subscription active)")
        print("\n".join(tail))
        return EXIT_OK
    if state == "exited":
        print(f"EXITED: bot process ended with code {code} before becoming ready",
              file=sys.stderr)
        print("\n".join(tail), file=sys.stderr)
        return code if code else EXIT_BOT_STOPPED
    print(f"TIMEOUT: PID {proc.pid} still running but not ready after {args.wait_ready}s "
          "(long warmup/CSV reload?) — check `status` and the stdout log", file=sys.stderr)
    print("\n".join(tail), file=sys.stderr)
    return EXIT_TIMEOUT


def cmd_evolve_portfolio(args) -> int:
    # Offline: imports neither COM nor a Tk root, and never logs in.
    from src.evolution.portfolio_job import main as evolve_main
    return evolve_main(args)


def cmd_scorecard(args) -> int:
    # Offline: files only. Never imports COM, never logs in.
    from src.scorecard.generate import cli_main
    return cli_main(args)


def cmd_monthly_netting(args) -> int:
    # Offline: files only. Never imports COM, never logs in.
    from src.scorecard.monthly_netting import cli_main
    return cli_main(args)


def cmd_news_outcome(args) -> int:
    # Offline: files only. Never imports COM, never logs in.
    from src.scorecard.news_outcome import cli_main
    return cli_main(args)


def cmd_backtest(args) -> int:
    parse_yyyymmdd(args.start)
    parse_yyyymmdd(args.end)
    from src.live.headless_app import run_backtest
    return run_backtest(args)


COMMANDS = {
    "deploy": cmd_deploy,
    "stop": cmd_stop,
    "restart-keep": cmd_restart_keep,
    "list": cmd_list,
    "status": cmd_status,
    "strategies": cmd_strategies,
    "backtest": cmd_backtest,
    "evolve-portfolio": cmd_evolve_portfolio,
    "scorecard": cmd_scorecard,
    "monthly-netting": cmd_monthly_netting,
    "news-outcome": cmd_news_outcome,
}


def main(argv: list[str] | None = None) -> int:
    # Strategy names and log lines are bilingual; a cp950 console would
    # otherwise mojibake them (or raise on redirect).
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(encoding="utf-8", errors="replace")
        except (AttributeError, ValueError):
            pass
    raw_argv = list(argv) if argv is not None else sys.argv[1:]
    args = build_parser().parse_args(raw_argv)
    args._raw_argv = raw_argv  # launch_detached re-issues the same command
    try:
        return COMMANDS[args.command](args)
    except HeadlessConfigError as e:
        print(f"error: {e}", file=sys.stderr)
        return EXIT_USAGE


if __name__ == "__main__":
    # freeze_support() already ran above, before headless imported Tk.
    # Do not import run_backtest here. list/status never loaded it, and
    # a cold import would pull in tkinter on every subcommand.
    _code = main()
    if "run_backtest" in sys.modules:
        sys.modules["run_backtest"].note_return_from_main()
    sys.exit(_code)
