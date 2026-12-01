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

Usage::
    python -m scripts.run_portfolio --config portfolio.yaml --mode replay --replay-csv data/bars_1m.csv
    python -m scripts.run_portfolio --config portfolio.yaml --mode paper
    python -m scripts.run_portfolio --config portfolio.yaml --status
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


def _run_live_single_skcom(
    config_path: str | os.PathLike,
    mode_override: str,
    *,
    login_timeout_s: int = 60,
) -> int:
    """Attach ONE single SKCOM HeadlessBotApp connection to PortfolioCoordinator."""
    import time
    import tkinter as tk
    import run_backtest as rb
    from src.live.account_monitor import FUTURES_OI_MARKET
    from src.live.headless import EXIT_DEPLOY_REFUSED, EXIT_LOGIN, EXIT_OK, HeadlessPolicy
    from src.live.headless_app import HeadlessBotApp, _Driver
    from src.live.trading_guard import TradingGuard
    from src.market_data.bar_builder import BarBuilder
    from src.market_data.models import Tick
    from src.utils.time_utils import combine_sk_datetime

    risk_cfg, _specs, _regime_cfg, opts = load_portfolio_config(config_path)
    sym_cfg = rb.SYMBOL_CONFIG.get(risk_cfg.symbol, {})
    tick_com_symbol = sym_cfg.get("tick_symbol", risk_cfg.symbol)

    class _PortfolioSkcomApp(HeadlessBotApp):
        def __init__(self, root: tk.Tk):
            super().__init__(root, policy=HeadlessPolicy(allow_existing_position=False))
            self._portfolio_coord: PortfolioCoordinator | None = None
            self._portfolio_bar_builder = BarBuilder(risk_cfg.symbol, interval=60)
            self._portfolio_price_scale = 100.0
            self._portfolio_tick_com_symbol = tick_com_symbol
            self._portfolio_history_done = False

        def subscribe_portfolio_ticks(self) -> bool:
            """Subscribe ONE SKCOM tick + Best-5 stream for all sleeves."""
            coord = self._portfolio_coord
            if coord is None or not rb._com_available or not self._quote_connected:
                rb._log("[PORTFOLIO] Cannot subscribe: COM not available or quote not connected")
                return False
            self._portfolio_history_done = False
            coord.set_suppress_strategy(True)
            self._portfolio_bar_builder.reset_stale_tracking()
            try:
                for mkt in (2, 7, 9):
                    rb._broker.request_stock_list(mkt)
            except Exception as exc:
                rb._log(f"[PORTFOLIO] Commodity reload warning: {exc}")
            try:
                res = rb._broker.request_ticks(0, self._portfolio_tick_com_symbol)
                code = res[0] if isinstance(res, (list, tuple)) else res
                if code != 0 and code >= 3000:
                    rb._log(f"[PORTFOLIO] RequestTicks({self._portfolio_tick_com_symbol}) failed: code={code}")
                    return False
                self._live_tick_active = True
                self._tick_watchdog.on_tick()
                self._tick_watchdog.active = True
                self._drain_tick_queue()
                rb._log(
                    f"[PORTFOLIO] Subscribed single SKCOM tick+Best5 feed: "
                    f"{risk_cfg.symbol} (via {self._portfolio_tick_com_symbol})"
                )
                return True
            except Exception as exc:
                rb._log(f"[PORTFOLIO] RequestTicks exception: [{type(exc).__name__}] {exc}")
                return False

        def _on_reconnected(self):
            super()._on_reconnected()
            if self._portfolio_coord is not None:
                rb._log("[PORTFOLIO] SKCOM reconnected — resubscribing single tick feed")
                self.subscribe_portfolio_ticks()

        def send_portfolio_net_order(self, intent: NetOrderIntent) -> str | None:
            if not rb._com_available or rb.skO is None or not self._futures_account:
                rb._log("[PORTFOLIO] Order skipped: COM or futures account unavailable")
                return None
            # Margin check for risk-increasing net orders
            if not intent.is_risk_reducing and self._account_monitor.rights:
                try:
                    available = float(self._account_monitor.rights.get("available", "0"))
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
                import comtypes.gen.SKCOMLib as sk
                o_order = sk.FUTUREORDER()
                o_order.bstrFullAccount = self._futures_account
                o_order.bstrStockNo = self._resolve_order_symbol(intent.symbol)
                o_order.sBuySell = 0 if intent.buy_sell == "BUY" else 1
                o_order.sTradeType = 1   # IOC market for deterministic net rebalance
                o_order.bstrPrice = "M"
                o_order.sDayTrade = 0
                o_order.nQty = max(1, min(int(intent.qty), max(1, risk_cfg.max_net_lots * 2)))
                o_order.sNewClose = 2    # TAIFEX auto open/close netting
                o_order.sReserved = 0
                user_id = self.login_user_var.get().strip()
                msg, code = rb._broker.place_order(user_id, o_order, False)
                rb._log(
                    f"[PORTFOLIO ORDER] {intent.buy_sell} x{o_order.nQty} {o_order.bstrStockNo} "
                    f"code={code} msg={msg}"
                )
                return str(msg) if code == 0 else None
            except Exception as exc:
                rb._log(f"[PORTFOLIO] Order exception: [{type(exc).__name__}] {exc}")
                return None

        def _on_com_tick(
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
            is_fresh = tick_age <= getattr(rb, "HISTORY_STALENESS_SECONDS", 30)
            if is_fresh:
                self._note_fresh_quote_tick()
                self._tick_watchdog.on_tick(live=True)
                if not self._portfolio_history_done and (not is_history or tick_age <= 5.0):
                    self._portfolio_history_done = True
                    coord.set_suppress_strategy(False)
                    rb._log("[PORTFOLIO] History tick catchup complete — live sleeve trading enabled")
            else:
                self._tick_watchdog.on_tick(live=False)

            scale = self._portfolio_price_scale
            px = int(round(close / scale)) if close > 100_000 else int(close)
            b_px = int(round(bid / scale)) if bid > 100_000 else int(bid)
            a_px = int(round(ask / scale)) if ask > 100_000 else int(ask)
            if px <= 0:
                return
            tick = Tick(symbol=risk_cfg.symbol, dt=dt, price=px, qty=qty, bid=b_px, ask=a_px, simulate=False)
            if self._portfolio_history_done and not is_history:
                coord.on_tick(px, qty=qty, bid=b_px, ask=a_px, tick_dt=dt.strftime("%Y-%m-%d %H:%M:%S"))
            bar_1m = self._portfolio_bar_builder.on_tick(tick)
            if bar_1m is not None:
                coord.on_1m_bar(bar_1m)

    root = tk.Tk()
    app = _PortfolioSkcomApp(root)
    driver = _Driver(app)
    coord = build_coordinator_from_config(
        config_path,
        mode_override=mode_override,
        net_broker_executor=app.send_portfolio_net_order if mode_override == "auto" else None,
    )
    app._portfolio_coord = coord
    coord.on("on_status", lambda msg: rb._log(msg))
    coord.on("on_net_order", lambda it: rb._log(
        f"[PORTFOLIO NET ORDER] {it.buy_sell} {it.qty} {it.symbol} "
        f"({it.current_net_qty} -> {it.target_net_qty}) @~{it.price_hint} | {it.reason}"
    ))

    stop_file = Path(opts["state_dir"]) / "STOP"

    def _fast_tick():
        if driver.exit_code is not None:
            return
        if driver._stop_flag or stop_file.exists():
            if stop_file.exists():
                try:
                    stop_file.unlink()
                except OSError:
                    pass
            app._live_tick_active = False
            coord.stop_all(keep_position=False)
            driver.finish(EXIT_OK, "stopped by STOP file or signal")
            return
        coord.on_streaming_poll()
        while not rb._best5_queue.empty():
            try:
                coord.on_best5(rb._best5_queue.get_nowait())
            except Exception:
                break
        root.after(250, _fast_tick)

    def _slow_tick():
        if driver.exit_code is not None:
            return
        coord.on_regime_poll()
        # Sole-owner OI reconciliation on auto mode when account monitor has a snapshot
        if mode_override == "auto" and getattr(app, "_account_monitor", None) is not None:
            prefix = risk_cfg.symbol[:3]
            oi_net = app._account_monitor.get_signed_position(prefix, market=FUTURES_OI_MARKET)
            if oi_net is not None:
                coord.reconcile_account_net(oi_net)
        root.after(30_000, _slow_tick)

    def _start_portfolio():
        n_reloaded = coord.reload_saved_bars()
        if n_reloaded > 0:
            rb._log(f"[PORTFOLIO] Reloaded {n_reloaded} saved 1m bars across sleeves")
        coord.start_all()
        if opts.get("stream_enabled", True):
            coord.attach_streaming_bus(
                host=opts.get("stream_host", "127.0.0.1"),
                port=int(opts.get("stream_port", 18765)),
            )
        if not app.subscribe_portfolio_ticks():
            driver.finish(EXIT_DEPLOY_REFUSED, "SKCOM RequestTicks subscription failed")
            return
        root.after(250, _fast_tick)
        root.after(30_000, _slow_tick)

    def _wait_account():
        if mode_override == "paper":
            _start_portfolio()
            return
        deadline = time.monotonic() + 20.0

        def _poll_acct():
            if driver.exit_code is not None:
                return
            if app._futures_account:
                _start_portfolio()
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
        coord.stop_all(keep_position=False)
    return int(driver.exit_code or 0)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tai-robot single-SKCOM PortfolioCoordinator CLI")
    parser.add_argument("--config", default="portfolio.yaml", help="Path to portfolio.yaml")
    parser.add_argument("--mode", choices=("replay", "paper", "auto"), default="paper")
    parser.add_argument("--replay-csv", default="", help="1-min OHLCV CSV path for --mode replay")
    parser.add_argument("--status", action="store_true", help="Print latest portfolio_state.json and exit")
    parser.add_argument("--login-timeout", type=int, default=60, help="SKCOM login/quote ready timeout (sec)")
    parser.add_argument("--log-level", default="INFO")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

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

    return _run_live_single_skcom(args.config, args.mode, login_timeout_s=args.login_timeout)


if __name__ == "__main__":
    raise SystemExit(main())
