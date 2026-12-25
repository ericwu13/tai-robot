"""AI Strategy Workbench: Chat with Claude to generate, backtest, and export strategies.

Two backtest buttons:
  - API Backtest — fetches from Capital API (logs in on first use)
  - TV Backtest  — local CSV first, then TradingView download as fallback

Multi-symbol support via SYMBOL_CONFIG (TX00, MTX00).

Usage:
  python run_backtest.py                 # GUI workbench
  python run_backtest.py list            # headless CLI (see run_bot_cli.py)
"""

from version import APP_VERSION

import atexit
import csv
import faulthandler
import logging
import os
import sys

# Frozen EXE spawn children re-execute this file as __main__. This has
# to run before Tk, COM, or the Capital API are imported and before
# main() starts a bot. freeze_support() is first so a Windows frozen
# child can run its payload and exit. Classification uses
# src.paths.skips_gui_and_com, the same helper as the comtypes hook, so
# a spawn child and the grid-smoke parent never reach the CLI router.
# The headless entry is run_bot_cli.py.
if __name__ == "__main__":
    import multiprocessing
    multiprocessing.freeze_support()
    from src.paths import dispatch_entry
    _kind, _routed = dispatch_entry(sys.argv)
    if _kind == "spawn":
        raise SystemExit(0)
    if _kind == "grid_smoke":
        # ``--grid-subprocess-smoke`` (anywhere in argv). grid_smoke.main
        # owns --payload-bytes and the non-GridOutcome exit 1.
        from src.evolution.grid_smoke import main as _grid_smoke_main
        raise SystemExit(_grid_smoke_main(sys.argv))

import inspect
import queue
import threading
import time
import traceback
import tkinter as tk
from collections import deque
from tkinter import ttk, filedialog, simpledialog, messagebox
from datetime import datetime, time as dt_time, timedelta
from pathlib import Path

# Ensure src is importable — handle PyInstaller frozen EXE.
# The frozen check lives in src.paths so the GUI and the headless CLI
# share one definition (install dir for data/live, _MEIPASS for the bundle).
from src.paths import bundle_root as _bundle_root, project_root as _project_root

project_root = _project_root()
bundle_root = _bundle_root()

if project_root not in sys.path:
    sys.path.insert(0, project_root)
if bundle_root not in sys.path:
    sys.path.insert(0, bundle_root)

try:
    import yaml
except ImportError:
    yaml = None

from src.market_data.models import Bar, Tick
from src.market_data.bar_builder import BarBuilder
from src.utils.time_utils import combine_sk_datetime
from src.utils.log_redact import (
    redact_acct as _redact_acct,
    redact_open_interest as _redact_open_interest,
    redact_future_rights as _redact_future_rights,
)
from src.backtest.engine import BacktestEngine
from src.backtest.broker import _mode_to_source
from src import updater

# Trade.source → display label for the Trades tab and exports
_SOURCE_LABELS = {"real": "實單 Real", "paper": "模擬 Paper", "backtest": "回測 BT"}
from src.backtest.report import format_report, export_trades_csv, live_trading_period
from src.backtest.metrics import calculate_metrics
from src.backtest.strategy import BacktestStrategy
from src.backtest.chart import plot_backtest, LiveChart, _LWC_AVAILABLE

from src.strategy.examples.h4_bollinger_long import H4BollingerLongStrategy
from src.strategy.examples.h4_bollinger_atr_long import H4BollingerAtrLongStrategy
from src.strategy.examples.daily_bollinger_long import DailyBollingerLongStrategy
from src.strategy.examples.h4_midline_touch_long import H4MidlineTouchLongStrategy
from src.strategy.examples.m1_bollinger_atr_long import M1BollingerAtrLongStrategy
from src.strategy.examples.m1_sma_cross import M1SmaCrossStrategy
from src.strategy.examples.news_event import (
    NEWS_LONG_DISPLAY, NEWS_SHORT_DISPLAY, NewsEventLong, NewsEventShort,
)

# AI modules
from src.ai.chat_client import (
    ChatClient, PROVIDER_ANTHROPIC, PROVIDER_GOOGLE, DEFAULT_MODELS,
    GOOGLE_MODEL_PRO, GOOGLE_MODEL_ULTRA,
    model_for_tier, resolve_ultra_mode,
)
from src.ai.prompts import STRATEGY_SYSTEM_PROMPT, STRATEGY_CODE_CONTEXT, CODE_GEN_SYSTEM_PROMPT, CHAT_RECAP_PROMPT
from src.ai.code_sandbox import (
    extract_python_code, load_strategy_from_source,
    CodeValidationError, CodeExecutionError,
)
from src.ai.strategy_store import StrategyStore
from src.ai.pine_exporter import export_to_pine
from src.ai import review_payload

# Code generation max output tokens.  Strategies are typically <300 lines,
# so 16K output tokens is plenty.  Lower cap keeps the per-call price low
# (Gemini bills generous output token budgets even when the response is short).
_CODE_GEN_MAX_TOKENS = 16384

# Live trading modules
from src.live.live_runner import LiveRunner, LiveState, arm_headless_file_guard, is_market_open, seconds_until_market_open, minutes_until_session_close, should_defer_session_end_report, select_freshest_price, _next_session_open, _taipei_now, _TZ_TAIPEI
from src.live.trading_guard import TradingGuard, apply_resume_guard
from src.live.position_log import PositionLedger
from src.live import shared_book as _shared_book
from src.live import margin_table as _margin_table
from src.utils import fileio as _fileio
from src.live.tick_watchdog import TickWatchdog
from src.live.main_heartbeat import call_com, set_com_return_logger
from src.live.tick_classifier import classify_tick, HISTORY_STALENESS_SECONDS
from src.live.account_monitor import (
    AccountMonitor, parse_open_interest, parse_future_rights,
    resume_real_position_ok, close_order_side, FUTURES_OI_MARKET,
    OI_QUERY_MIN_INTERVAL_S, open_interest_query_rejected,
    sleep_open_interest_interval, wait_open_interest_spacing,
)
from src.live.account_balance import persist_from_rights as _persist_account_balance
from src.live.connection_monitor import ConnectionMonitor
from src.live.broker_port import DEFAULT_BROKER_MODE, require_inprocess
from src.live.com_broker_port import ComBrokerPort
from src.live.link_host import adopt_after_process_login
from src.live.link_state_machine import KIND_CONN_ERROR, KIND_READY, LinkPhase
from src.live.reply_link_poller import (
    REPLY_POLL_S, ReplyLinkPoller, format_event_sink,
)
from src.live.reply_watch import (
    ReplyChannelWatch, cert_verify_succeeded, extract_auth_expired_code,
    extract_cert_not_verified_code, format_return_code,
    mark_reply_arrived,
)
from src.live.quote_stuck_recovery import QuoteStuckRecovery
from src.live.fill_poller import FillPoller
from src.live.fill_report import (
    RealFillTracker, parse_fulfill_report, parse_new_data,
    is_fulfill_rate_limited, next_exit_fill_retry, mask_new_data_row,
    FR_MIN_GAP_MS, FR_RETRY_WINDOW_MS,
)
from src.live.bug_reporter import build_bug_report
from src.live.session_store import load_session, session_summary
from src.live.deploy_request import DeployRequest
from src.live import mode_request as _mreq
from src.live import trading_guard as _tg
from src.live import skcom_sign_log as _skcom_sign_log
from src.market_data.kline_config import (
    TV_INTERVALS, INTERVAL_SECONDS, SYMBOL_CONFIG, CACHE_SUFFIXES,
    LIVE_CHART_TIMEFRAMES, resolve_order_symbol, get_near_month_symbol,
    get_cache_file, should_reuse_bars, filter_bars_by_date,
)
from src.market_data.kchart_fetcher import (
    KChartFetcher, resolve_kline_symbol, resolve_tv_symbol,
    tv_dataframe_to_bars, fetch_tv_dataframe,
    tv_dataframe_to_kline_strings,
)

# TAIFEX public data (no API key needed)
from src.ui.theme import (
    CHAT_TAGS, EPISODE_TAGS, FONTS, LOG_TAGS, PALETTE, ROW_TONE, S,
    STATUS_LEVEL_STYLES, TONE, apply_window_theme, enable_dpi_awareness,
    init_theme,
)
from src.ui.widgets import (
    FlowFrame, ScrollableFrame, StatCard, StatusDot, TagTextLog,
    attach_tooltip, composer_value, enable_row_hover,
    install_composer_placeholder, place_dialog, refresh_composer_placeholder,
    scrolled_tree, status_strip_padding, themed_scrolled_text,
    window_resize_insets,
)
from src.ui.labels import CHAT_PLACEHOLDER, READY, REPORT_EMPTY
from src.data_sources.taifex import fetch_futures_daily, parse_taifex_csv
from src.data_sources.cache import (
    get_cache_path, save_bars_csv, load_bars_csv, cache_covers_range,
)

# TradingView data feed (optional, for longer history)
try:
    from tvDatafeed import Interval as TvInterval
    _tv_available = True
except ImportError:
    _tv_available = False


# How long the pre-deploy position check waits for the asynchronous
# OnOpenInterest callback before giving up. Replies have been observed
# ~10s after GetOpenInterestGW; 15s is that plus 50% margin. The old
# fixed 0.5s sleep raced it.
OI_SNAPSHOT_TIMEOUT_S = 15.0

# Real/auto entries stay held until the first valid GetFutureRights
# reply has gone through TradingGuard.update_pnl. If that reply has
# not arrived by this bound, keep holding and alert once. Longer than
# warmup (30s) plus one rights round-trip so a normal start does not page.
EQUITY_ENTRY_HOLD_TIMEOUT_S = 90.0

# A rejected GetFutureRights clears the sent flag. The UI drain calls
# the gate every 100 ms, so without this gap a persistent reject would
# query about 10 times a second. Not a settings key.
EQUITY_REFRESH_RETRY_S = 5.0


def _configure_equity_entry_hold(app, hold: bool) -> None:
    """Arm or clear the real/auto startup entry hold.

    Attribute writes only, so a deploy stand-in that is not a
    ``BacktestApp`` can run the same path. The entries-held alert
    latch resets on both arms and releases. There is one latch:
    the 90s note and a failed GetFutureRights share it.
    """
    if hold:
        app._equity_refresh_owed = True
        app._equity_refresh_sent = False
        app._equity_hold_since = time.monotonic()
        app._equity_refresh_retry_at = None
        app._equity_refresh_held_alerted = False
    else:
        app._equity_refresh_owed = False
        app._equity_hold_since = None
        app._equity_refresh_held_alerted = False
        app._equity_refresh_retry_at = None

# Registry of available backtest strategies
STRATEGIES: dict[str, type[BacktestStrategy]] = {
    "1分K均線交叉 1m SMA Cross": M1SmaCrossStrategy,
    "H4 布林多單 H4 Bollinger Long": H4BollingerLongStrategy,
    "H4 布林ATR多單 H4 Bollinger ATR Long": H4BollingerAtrLongStrategy,
    "日線布林多單 Daily Bollinger Long": DailyBollingerLongStrategy,
    "H4 中線戰法多單 H4 Midline Touch Long": H4MidlineTouchLongStrategy,
    "1分K布林ATR多單 1m Bollinger ATR Long": M1BollingerAtrLongStrategy,
    # 新聞斷路器專用 — 部署由 src.news 斷路器觸發，不判斷型態。
    # News circuit-breaker only: deployed by src.news on an external
    # signal, enters unconditionally once. Backtestable so the user can
    # inspect the stop/time-stop behaviour, but excluded from the regime
    # leg dropdowns via NEWS_ONLY_STRATEGIES below.
    NEWS_SHORT_DISPLAY: NewsEventShort,
    NEWS_LONG_DISPLAY: NewsEventLong,
}

def load_saved_ai_strategies(store: StrategyStore) -> int:
    """Register every saved AI strategy in ``store`` into STRATEGIES.

    Shared by the GUI startup and the headless CLI so both see the same
    ``AI: <ClassName>`` entries. Returns the number newly loaded.
    """
    loaded = 0
    for entry in store.list_strategies():
        class_name = entry["class_name"]
        name = f"AI: {class_name}"
        if name in STRATEGIES:
            continue  # already loaded
        source = store.load_source(class_name)
        if not source:
            continue
        try:
            STRATEGIES[name] = load_strategy_from_source(source)
            loaded += 1
        except Exception:
            _log(f"Failed to auto-load strategy: {class_name}")
    return loaded


# Strategies that must never be offered as a regime long/short leg: they
# enter unconditionally and never re-enter, so a regime session would get
# exactly one forced trade and then a dead bot.
NEWS_ONLY_STRATEGIES: set[str] = {NEWS_SHORT_DISPLAY, NEWS_LONG_DISPLAY}

# ── COM setup (only if not using CSV mode) ──
_com_available = False
skC = skQ = skR = skO = None

def _init_com():
    """Initialise Capital API COM objects (SKCOM).

    DLL search path handling is critical for PyInstaller frozen EXEs:
      - PyInstaller's bootloader calls SetDllDirectoryW(_MEIPASS), which
        overrides the Windows DLL search order.
      - COM's CoCreateInstance uses LoadLibrary (NOT LoadLibraryEx), so it
        respects SetDllDirectoryW but ignores os.add_dll_directory().
      - We must call SetDllDirectoryW(libs_path) so COM can find SKCOM.dll's
        sibling DLLs, then restore with SetDllDirectoryW(None) so SKCOM's
        runtime network calls can find system DLLs (WinHTTP, Schannel, etc.).
    """
    global _com_available, skC, skQ, skR, skO
    try:
        import ctypes
        import comtypes
        import comtypes.client

        frozen = getattr(sys, 'frozen', False)

        # Locate DLL directory: bundled libs first (deployed EXE), SDK fallback (dev)
        bundled_libs = os.path.join(bundle_root, "libs")
        sdk_libs = os.path.abspath(os.path.join(
            project_root,
            "CapitalAPI_2.13.57", "CapitalAPI_2.13.57_PythonExample",
            "SKDLLPythonTester", "libs",
        ))

        if frozen and os.path.isdir(bundled_libs):
            libs_path = bundled_libs
        elif os.path.isdir(sdk_libs):
            libs_path = sdk_libs
        elif os.path.isdir(bundled_libs):
            libs_path = bundled_libs
        else:
            print("COM not available: no SDK or bundled libs found")
            return

        # ── Phase 1: Configure DLL search paths ──
        os.environ["PATH"] = libs_path + os.pathsep + os.environ.get("PATH", "")
        try:
            os.add_dll_directory(libs_path)
        except (OSError, AttributeError):
            pass
        # SetDllDirectoryW — this is what COM's LoadLibrary actually uses.
        # In frozen EXEs, PyInstaller set it to _MEIPASS; override to libs.
        kernel32 = ctypes.windll.kernel32
        kernel32.SetDllDirectoryW(libs_path)

        # ── Phase 2: Load typelib and create COM objects ──
        dll_path = os.path.join(libs_path, "SKCOM.dll")
        comtypes.client.GetModule(dll_path)
        import comtypes.gen.SKCOMLib as sk

        try:
            skC = comtypes.client.CreateObject(sk.SKCenterLib, interface=sk.ISKCenterLib)
        except OSError:
            # COM not registered — register from libs_path (requires admin once)
            import subprocess
            print(f"COM not registered. Attempting regsvr32 from: {libs_path}")
            reg_ok = True
            for dll_name in ("SKCOM.dll", "CTSecuritiesATL.dll"):
                dll_to_reg = os.path.join(libs_path, dll_name)
                if os.path.isfile(dll_to_reg):
                    r = subprocess.run(
                        ["regsvr32", "/s", dll_to_reg],
                        capture_output=True, text=True,
                    )
                    if r.returncode != 0:
                        print(f"  regsvr32 FAILED for {dll_name} (code {r.returncode})")
                        reg_ok = False
                    else:
                        print(f"  regsvr32 OK: {dll_name}")
                else:
                    print(f"  WARNING: {dll_name} not found in {libs_path}")
                    reg_ok = False
            if not reg_ok:
                print("COM registration failed — right-click the EXE > Run as administrator")
            try:
                skC = comtypes.client.CreateObject(sk.SKCenterLib, interface=sk.ISKCenterLib)
            except OSError:
                print("COM CreateObject failed after registration attempt.")
                print("Fix: right-click tai_backtest.exe > Run as administrator (once)")
                raise

        skQ = comtypes.client.CreateObject(sk.SKQuoteLib, interface=sk.ISKQuoteLib)
        skR = comtypes.client.CreateObject(sk.SKReplyLib, interface=sk.ISKReplyLib)
        skO = comtypes.client.CreateObject(sk.SKOrderLib, interface=sk.ISKOrderLib)

        # ── Phase 3: Restore default DLL search order ──
        # None = default Windows search (app dir → System32 → Windows → PATH).
        # This lets SKCOM's internal network calls find WinHTTP, Schannel, etc.
        kernel32.SetDllDirectoryW(None)

        _com_available = True
    except Exception as e:
        print(f"COM not available: {e}")
        traceback.print_exc()
        _com_available = False


def _resolve_news_path(path: str, base_dir: str | None = None) -> str:
    """Absolutise a configured news path against ``base_dir``/``project_root``.

    n8n usually writes absolute paths, but a relative one in
    settings.yaml must not resolve against whatever cwd a frozen EXE
    happens to be launched from.
    """
    if not path:
        return ""
    if os.path.isabs(path):
        return path
    return os.path.join(base_dir if base_dir is not None else project_root, path)


def _resolve_news_config(
    settings: dict,
    *,
    regime_enabled: bool,
    news_enabled: bool,
    tier2_enabled: bool,
    suppress_scope: str = "both",
    base_dir: str | None = None,
):
    """Resolve THIS deploy's NewsConfig, or None when news must stay off.

    News enablement is PER-BOT, not global: the whole point of the
    rollout is a news-enabled paper bot running beside an untouched
    baseline, and a global switch would have one ``risk_off`` flatten
    both. So the settings file supplies only paths + defaults; the
    dialog checkboxes for this deploy decide.

    Precedence:

    - ``regime_enabled`` False → None. The breaker rides
      ``RegimeSwitchingRunner.on_status_poll``; a plain LiveRunner has
      nowhere to hang it.
    - ``news_enabled`` False → None (this deploy opted out).
    - otherwise a NewsConfig whose paths/age/severity come from
      settings.yaml and whose ``tier2_enabled`` / ``suppress_scope``
      come from THIS deploy's checkboxes — forced-entry and
      directional gating are per-bot risk decisions.

    Returning None rather than a disabled NewsConfig keeps the runner's
    "no news config → never touch the filesystem" path the default.
    """
    if not regime_enabled or not news_enabled:
        return None
    from src.config.settings import NewsConfig
    _defaults = NewsConfig()
    return NewsConfig(
        enabled=True,
        signal_path=_resolve_news_path(
            settings.get("news_signal_path", ""), base_dir),
        events_path=_resolve_news_path(
            settings.get("news_events_path", ""), base_dir),
        ledger_path=_resolve_news_path(
            settings.get("news_ledger_path", ""), base_dir),
        # Must stay wired: with "" here the runner's _read_regime_vote
        # is inert and W2/W3/W4 vote files expire unread.
        regime_vote_path=_resolve_news_path(
            settings.get("news_regime_vote_path", ""), base_dir),
        max_signal_age_sec=int(settings.get("news_max_signal_age_sec", 900)),
        tier2_enabled=bool(tier2_enabled),
        suppress_scope=("conflicting_leg"
                        if suppress_scope == "conflicting_leg" else "both"),
        calendar_min_severity=str(
            settings.get("news_calendar_min_severity", "high")),
        # Same regression class as regime_vote_path above: a knob that
        # never reaches NewsConfig is a knob the runner cannot honour.
        nightly_vote_max_age_h=_normalize_vote_max_age(
            settings.get("news_nightly_vote_max_age_h"),
            _defaults.nightly_vote_max_age_h),
        w2_hot_lane_enabled=bool(settings.get(
            "news_w2_hot_lane_enabled", _defaults.w2_hot_lane_enabled)),
        w2_hot_lane_admit_max_age_h=_coerce_hot_lane_admit_age(
            settings.get("news_w2_hot_lane_admit_max_age_h"),
            _defaults.w2_hot_lane_admit_max_age_h),
    )


def _coerce_hot_lane_admit_age(raw, default: float) -> float:
    """Coerce ``news.w2_hot_lane_admit_max_age_h`` to a non-negative float."""
    if raw is None:
        return float(default)
    try:
        val = float(raw)
    except (TypeError, ValueError):
        return float(default)
    return val if val >= 0 else float(default)


def _normalize_vote_max_age(raw, default: dict) -> dict:
    """Coerce ``news.nightly_vote_max_age_h`` into ``{SOURCE: hours}``.

    Not a dict (missing / junk) → the NewsConfig default. An explicit
    empty mapping means "no age gate at all" and is honoured. Keys are
    upper-cased to the bridge stem the votes self-label with; unusable
    values are dropped rather than crashing a deploy.
    """
    if not isinstance(raw, dict):
        return dict(default)
    out: dict = {}
    for key, val in raw.items():
        try:
            out[str(key).strip().upper()] = float(val)
        except (TypeError, ValueError):
            continue
    return out


def _default_loss_limit(settings: dict) -> int:
    """Deploy-dialog pre-fill for the real-order daily loss limit (NT$)."""
    try:
        value = int(settings.get("daily_loss_limit_ntd",
                                 _tg.DEFAULT_DAILY_LOSS_LIMIT_NTD))
    except (TypeError, ValueError):
        return _tg.DEFAULT_DAILY_LOSS_LIMIT_NTD
    return value if value >= 0 else _tg.DEFAULT_DAILY_LOSS_LIMIT_NTD


def parse_deploy_loss_limit(raw) -> int:
    """NT$ limit from a deploy field.

    Blank or non-numeric falls back to ``DEFAULT_DAILY_LOSS_LIMIT_NTD``.
    An explicit 0 is kept, which turns the limit off. Negatives clamp
    to 0, same as the previous ``max(0, int(...))``.
    """
    try:
        return max(0, int(raw))
    except (ValueError, TypeError):
        return _tg.DEFAULT_DAILY_LOSS_LIMIT_NTD


def loss_limit_for_gui_resume(session: dict | None, default: str) -> str:
    """Loss-limit text when a saved bot row is selected.

    An explicit ``daily_loss_limit``, including 0, replaces the dialog
    default. A missing or null value leaves ``default`` in place.
    """
    if not isinstance(session, dict):
        return default
    saved = session.get("daily_loss_limit")
    if saved is None:
        return default
    return str(saved)


def _evolution_setting_bool(value) -> bool:
    """Boolean evolution flag, including a quoted YAML ``false``/``true``.

    ``bool("false")`` is True. ``_strict_bool`` accepts real bools and
    those two strings; anything else (``0``, ``1``) keeps ``bool(value)``.
    """
    from src.evolution.history import _strict_bool
    parsed = _strict_bool(value)
    return bool(value) if parsed is None else parsed


def _load_settings():
    cfg = {"user_id": "", "password": "", "authority_flag": 0}
    # Check user-writable project_root first, then parent dir (for dist/), then bundle
    search_paths = [
        os.path.join(project_root, "settings.yaml"),
        os.path.join(project_root, "settings.example.yaml"),
    ]
    if getattr(sys, 'frozen', False):
        parent = os.path.dirname(project_root)
        search_paths.insert(1, os.path.join(parent, "settings.yaml"))
    search_paths.append(os.path.join(bundle_root, "settings.example.yaml"))
    for path in search_paths:
        if os.path.exists(path) and yaml:
            with open(path, "r", encoding="utf-8") as f:
                data = yaml.safe_load(f) or {}
            creds = data.get("credentials", {})
            cfg["user_id"] = creds.get("user_id", "")
            cfg["password"] = creds.get("password", "")
            cfg["authority_flag"] = creds.get("authority_flag", 0)
            # AI settings
            ai = data.get("ai", {})
            cfg["ai_provider"] = ai.get("provider", PROVIDER_ANTHROPIC)
            cfg["anthropic_api_key"] = ai.get("anthropic_api_key", "")
            cfg["google_api_key"] = ai.get("google_api_key", "")
            cfg["ai_model"] = ai.get("model", "")
            cfg["ai_max_tokens"] = ai.get("max_tokens", 16384)
            cfg["recap_token_gate"] = ai.get("recap_token_gate", 30)
            # ultra_mode: settings.yaml ai.ultra_mode (default False); env
            # ULTRA_MODE=1 overrides at runtime.  When ON, "heavy" tier callers
            # (codegen, trade review, pine export) get the ultra model instead
            # of gemini-2.5-pro.
            cfg["ultra_mode"] = resolve_ultra_mode(ai.get("ultra_mode", False))
            if cfg["ultra_mode"]:
                print(f"[AI] ultra_mode=ON — heavy tier using {GOOGLE_MODEL_ULTRA}")
            else:
                print(f"[AI] ultra_mode=OFF — heavy tier using {GOOGLE_MODEL_PRO}")
            # Notifications
            notif = data.get("notifications", {})
            cfg["discord_bot_token"] = notif.get("discord_bot_token", "")
            cfg["discord_channel_id"] = notif.get("discord_channel_id", "")
            # Optional dedicated channels; empty → fall back to the main
            # channel inside DiscordNotifier.
            cfg["discord_evolution_channel_id"] = str(
                notif.get("discord_evolution_channel_id", "") or "")
            cfg["discord_daily_report_channel_id"] = str(
                notif.get("discord_daily_report_channel_id", "") or "")
            cfg["discord_regime_channel_id"] = str(
                notif.get("discord_regime_channel_id", "") or "")
            # Trading
            trading = data.get("trading", {})
            cfg["allow_live_override"] = trading.get("allow_live_override", False)
            # Per-bot dashboard auto. Only boolean true opts in. A loss
            # ceiling may lower the confirmed cap and never raises it.
            cfg["dashboard_auto_opt_in"] = _mreq.parse_dashboard_auto_opt_in(
                trading.get("dashboard_auto_opt_in"))
            cfg["mode_switch_max_loss_ntd"] = _mreq.parse_mode_switch_loss_caps(
                trading.get("mode_switch_max_loss_ntd"))
            # Per-bot: other real bots trade this product on this account,
            # so the account net never confirms this bot's fills. Same
            # rule as the opt-in above: only boolean true counts.
            cfg["shared_book_opt_in"] = _mreq.parse_dashboard_auto_opt_in(
                trading.get("shared_book_opt_in"))
            # TAIFEX margin download for the entry gate. Only boolean
            # false turns it off (src/live/margin_table.py).
            cfg["taifex_margin_sync"] = (
                trading.get("taifex_margin_sync", True) is not False)
            # Pre-fill for the deploy dialog / CLI. The real-order gate
            # is per deploy (persisted in session.json); this is only the
            # default offered. Distinct from risk.max_daily_loss, which
            # gates the backtest ExecutionEngine and never sends an order.
            cfg["daily_loss_limit_ntd"] = trading.get(
                "daily_loss_limit_ntd", _tg.DEFAULT_DAILY_LOSS_LIMIT_NTD)
            # Evolution: "weekly" (default) = fitness/improvement check only
            # on the trading week's last session (Sat AM close); "daily" =
            # every session end (the pre-2.12 behavior).
            evo = data.get("evolution", {})
            cfg["evolution_cadence"] = evo.get("cadence", "weekly")
            # auto_pipeline: 🧬 runs plan → codegen → A/B validation →
            # auto-save on PASS. false = plan-only (the old behavior).
            cfg["evolution_auto_pipeline"] = evo.get("auto_pipeline", True)
            # validation: "deep" (SEE spec — 90/90-day walk-forward + Monte
            # Carlo, data fetched via Capital API when available) or
            # "simple" (single-window A/B on whatever data is at hand).
            cfg["evolution_validation"] = evo.get("validation", "deep")
            # holdout_days: the most recent N days of trade evidence are
            # WITHHELD from the AI's design and used as the unseen
            # validation window (walk-forward discipline).
            cfg["evolution_holdout_days"] = evo.get("holdout_days", 14)
            # capital_base_twd: starting equity the evolution drawdown
            # PERCENTAGE is measured against (fitness composite + the
            # validation backtests). Without it, dd% is drawdown over the
            # peak of cumulative P&L — 0.00% for a window that never goes
            # positive, hundreds of percent for a tiny peak (issue #119).
            # 0 / negative / junk falls back to the default: a zero base
            # is exactly the bug.
            try:
                _cap_base = int(evo.get("capital_base_twd", 100000) or 0)
            except (TypeError, ValueError):
                _cap_base = 0
            cfg["evolution_capital_base_twd"] = (
                _cap_base if _cap_base > 0 else 100000)
            # min_design_trades: Saturday/automatic runs skip the AI plan
            # call while the design window is smaller than this. Default
            # is fitness.MIN_TRADES (30). The manual Evolve button is
            # exempt. 0 disables the check. The import is guarded so a
            # failure here cannot skip idle_warn_days or the settings
            # that follow (news, regime, …).
            try:
                from src.evolution.fitness import MIN_TRADES as _min_trades_default
            except Exception as exc:
                _min_trades_default = 30
                try:
                    _log("evolution.min_design_trades default import failed: "
                         f"[{type(exc).__name__}] {exc}")
                except Exception:
                    pass
            cfg["evolution_min_design_trades"] = _nonneg_int(
                evo.get("min_design_trades", _min_trades_default),
                _min_trades_default)
            # idle_warn_days: on a watermark skip, append an idle line
            # once the last exit is at least this many calendar days ago.
            # 0 disables the line entirely.
            cfg["evolution_idle_warn_days"] = _nonneg_int(
                evo.get("idle_warn_days", 7), 7)
            # Raw evolution mapping for the P1 gate parser. This section
            # has no credentials. Parsing (and the absolute-real coerce)
            # lives in src.evolution.paper_gate.
            cfg["evolution_gate_raw"] = dict(evo) if isinstance(evo, dict) else {}
            # D1: classes with fewer than 2 rewritable grid knobs are
            # excluded from the weekly run. "none" (default) does not
            # codegen. "structural_lane" is reserved for a later monthly
            # lane and also does not enable weekly codegen. Any other
            # value, including "codegen", is treated as "none".
            from src.evolution.knobs import normalize_knob_ineligible_fallback
            cfg["evolution_knob_ineligible_fallback"] = (
                normalize_knob_ineligible_fallback(
                    evo.get("knob_ineligible_fallback", "none")))
            # P6 / structural lane. A missing saturday_mode is propose.
            # "promote" is an explicit opt-in. A missing structural_lane
            # block leaves the lane on. It still only proposes: the pool
            # guard is unchanged. Boolean false is the off switch.
            # A failure here must not drop news/regime settings below.
            # The exception fallback leaves the lane off so a broken
            # parser cannot start a structural run.
            try:
                from src.evolution.structural_lane import settings_from_evolution
                _lane_settings = settings_from_evolution(
                    evo if isinstance(evo, dict) else {})
                cfg.update(_lane_settings)
                _lane_warnings = (
                    (_lane_settings.get("evolution_structural_lane") or {})
                    .get("warnings") or [])
                for _lane_warning in _lane_warnings:
                    _log(f"EVO structural lane config: {_lane_warning}")
            except Exception as exc:
                cfg["evolution_saturday_mode"] = "propose"
                cfg["evolution_structural_lane"] = {"enabled": False}
                try:
                    _log("evolution structural lane config failed: "
                         f"[{type(exc).__name__}] {exc}")
                except Exception:
                    pass
            # Phase 2-3 & TradingAgents research hooks (default safe / recommend-only)
            cfg["evolution_backtest_design_fallback"] = _evolution_setting_bool(
                evo.get("backtest_design_fallback", True)
            )
            cfg["evolution_forward_memory_enabled"] = _evolution_setting_bool(
                evo.get("forward_memory_enabled", True)
            )
            cfg["evolution_research_team_enabled"] = _evolution_setting_bool(
                evo.get("research_team_enabled", False)
            )
            cfg["evolution_research_holdout_days"] = _nonneg_int(
                evo.get("research_holdout_days", 56), 56
            ) or 56
            _rpm = str(evo.get("research_proposal_mode", "patch") or "patch").strip().lower()
            cfg["evolution_research_proposal_mode"] = (
                _rpm if _rpm in ("patch", "new_family") else "patch"
            )
            # News/event framework (src.news). Paths are written by an
            # external n8n workflow; empty paths keep the feature inert.
            # Defaults mirror src.config.settings.NewsConfig exactly.
            # NOTE: `enabled` / `tier2_enabled` are only the DEPLOY DIALOG'S
            # remembered defaults — actual enablement is per-bot, decided by
            # the dialog checkboxes (see _resolve_news_config).
            news = data.get("news", {}) or {}
            cfg["news_enabled"] = bool(news.get("enabled", False))
            cfg["news_signal_path"] = str(news.get("signal_path", "") or "")
            cfg["news_events_path"] = str(news.get("events_path", "") or "")
            cfg["news_ledger_path"] = str(news.get("ledger_path", "") or "")
            cfg["news_regime_vote_path"] = str(
                news.get("regime_vote_path", "") or "")
            # W3 scorer state (regime tab liveness display only)
            cfg["news_rss_state_file"] = str(
                news.get("rss_state_file", "") or "")
            cfg["news_max_signal_age_sec"] = int(
                news.get("max_signal_age_sec", 900) or 900)
            cfg["news_tier2_enabled"] = bool(news.get("tier2_enabled", False))
            # Dialog default only, like enabled/tier2 — the per-bot
            # checkbox decides ("conflicting_leg" ⇔ ticked).
            cfg["news_suppress_scope"] = str(
                news.get("suppress_scope", "both") or "both")
            cfg["news_calendar_min_severity"] = str(
                news.get("calendar_min_severity", "high") or "high")
            # Per-source vote age gate for the nightly lane (hours).
            # Absent → None → _resolve_news_config falls back to the
            # NewsConfig default; an explicit {} disables the gate.
            _vote_age = news.get("nightly_vote_max_age_h", None)
            cfg["news_nightly_vote_max_age_h"] = (
                _vote_age if isinstance(_vote_age, dict) else None)
            cfg["news_w2_hot_lane_enabled"] = bool(
                news.get("w2_hot_lane_enabled", False))
            try:
                cfg["news_w2_hot_lane_admit_max_age_h"] = float(
                    news.get("w2_hot_lane_admit_max_age_h", 4.0) or 4.0)
            except (TypeError, ValueError):
                cfg["news_w2_hot_lane_admit_max_age_h"] = 4.0
            regime = data.get("regime", {}) or {}
            cfg["regime_long_strategy"] = regime.get("long_strategy", "")
            cfg["regime_short_strategy"] = regime.get("short_strategy", "")
            cfg["regime_adx_enter"] = float(regime.get("adx_enter", 25.0) or 25.0)
            cfg["regime_adx_exit"] = float(regime.get("adx_exit", 20.0) or 20.0)
            cfg["regime_adx_strong"] = float(regime.get("adx_strong", 30.0) or 30.0)
            cfg["regime_confirm_sessions"] = int(regime.get("confirm_sessions", 2) or 2)
            cfg["regime_flip_pause_sessions"] = int(regime.get("flip_pause_sessions", 5) or 5)
            cfg["regime_max_flips_in_window"] = int(regime.get("max_flips_in_window", 3) or 3)
            cfg["regime_flip_window_sessions"] = int(regime.get("flip_window_sessions", 10) or 10)
            cfg["regime_classify_interval"] = int(regime.get("classify_interval", 3600) or 3600)
            # Asymmetric vote quorum — how many agreeing external votes
            # accelerate a confirm / open a range-bound probe.
            cfg["regime_vote_quorum_up"] = max(
                0, int(regime.get("vote_quorum_up", 2) or 0))
            cfg["regime_vote_quorum_down"] = max(
                0, int(regime.get("vote_quorum_down", 1) or 0))
            # May votes open a half-size probe from a flat range? Off by
            # default — external signals may only add in the direction the
            # regime leg already holds.
            cfg["regime_vote_range_probe"] = bool(
                regime.get("vote_range_probe", False))
            # Flip-pause / streak semantics. Defaults are the current
            # rules; True on any of them restores the legacy behaviour
            # (see RegimeConfig / CLAUDE.md "Regime Switching").
            cfg["regime_pause_freezes_exits"] = bool(
                regime.get("pause_freezes_exits", False))
            cfg["regime_exits_count_as_flips"] = bool(
                regime.get("exits_count_as_flips", False))
            cfg["regime_transitional_resets_streak"] = bool(
                regime.get("transitional_resets_streak", False))
            _rba = str(regime.get("range_bias_action", "sit_out") or "sit_out")
            cfg["regime_range_bias_action"] = (
                _rba if _rba in ("sit_out", "short_half", "long_half", "both_half")
                else "sit_out")
            break
    return cfg


def _save_ai_settings(provider: str = "", anthropic_key: str = "",
                      google_key: str = "", model: str = "", max_tokens: int = 0,
                      ultra_mode: bool | None = None):
    """Persist AI settings to settings.yaml."""
    if not yaml:
        return
    path = os.path.join(project_root, "settings.yaml")
    data = {}
    if os.path.exists(path):
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
    ai = data.setdefault("ai", {})
    if provider:
        ai["provider"] = provider
    if anthropic_key:
        ai["anthropic_api_key"] = anthropic_key
    if google_key:
        ai["google_api_key"] = google_key
    if model:
        ai["model"] = model
    if max_tokens:
        ai["max_tokens"] = max_tokens
    # bool needs an explicit None-check — `if ultra_mode:` could never
    # persist False, leaving a stale `true` in settings.yaml forever.
    if ultra_mode is not None:
        ai["ultra_mode"] = bool(ultra_mode)
    with open(path, "w", encoding="utf-8") as f:
        yaml.dump(data, f, default_flow_style=False, allow_unicode=True)


def _evolution_omitted_count(total_trades: int, watermark: dict | None) -> int:
    """How many leading trades a previous evolution run already covered.

    Clamped to ``total_trades`` so a stale watermark from a longer
    earlier session (or a reset session reusing the bot dir) can never
    produce a negative window.
    """
    if not watermark:
        return 0
    return min(int(watermark.get("trade_count", 0) or 0), total_trades)


def _deployed_constructor_params(runner) -> dict | None:
    """Kwargs the live strategy was deployed with, or None if unknown.

    A saved dict under ``constructor_params``, ``strategy_params``, or
    ``deploy_params`` wins. Otherwise the attributes on the live instance
    that match its constructor parameters. No instance and no saved dict
    is unknown — the class defaults are not substituted.
    """
    if runner is None:
        return None
    from src.live.session_store import load_session
    path = getattr(runner, "_session_path", None)
    if not path:
        bot_dir = getattr(runner, "bot_dir", None)
        if bot_dir:
            path = os.path.join(os.fspath(bot_dir), "session.json")
    session = load_session(os.fspath(path)) if path else None
    if isinstance(session, dict):
        for key in ("constructor_params", "strategy_params", "deploy_params"):
            raw = session.get(key)
            if isinstance(raw, dict):
                return dict(raw)
    strat = getattr(runner, "strategy", None)
    if strat is None:
        return None
    import inspect
    from src.evolution.evaluator import (
        _kwargs_get_numeric_defaults, _signature_numeric_defaults)
    cls = type(strat)
    names = set(_kwargs_get_numeric_defaults(cls))
    names.update(_signature_numeric_defaults(cls))
    if not names:
        try:
            sig = inspect.signature(cls.__init__)
        except (TypeError, ValueError):
            return {}
        missing = [
            name for name, param in sig.parameters.items()
            if name != "self"
            and param.default is inspect.Parameter.empty
            and param.kind in (
                param.POSITIONAL_OR_KEYWORD, param.KEYWORD_ONLY)
        ]
        return None if missing else {}
    out = {}
    for name in names:
        if not hasattr(strat, name):
            return None
        out[name] = getattr(strat, name)
    return out


def saturday_sample_decision(*, auto_run, live_trades, min_design, fallback_on,
                             has_strategy, structural_only, lane_on, memory_on):
    """D12 fill, forward memory, and lane launch. Otherwise master."""
    thin = min_design > 0 and live_trades < min_design
    defer_d12 = thin and fallback_on and has_strategy and not structural_only
    master_skip = thin and auto_run and not defer_d12
    launch = (auto_run and not defer_d12 and not master_skip
              and (structural_only or lane_on))
    return {
        "defer_d12": bool(defer_d12),
        "run_memory": bool(memory_on and not master_skip),
        "master_skip": bool(master_skip),
        "launch": bool(launch),
    }


def _design_floor_text(n, minimum, *, manual=False) -> str:
    if manual:
        return (
            "🧬 EVO: 手動演化不受設計窗樣本門檻限制，仍呼叫 AI 計畫。"
            f"below min_design_trades ({n}/{minimum}), manual override")
    return (
        f"🧬 EVO: 設計窗只有 {n} 筆交易，未達 "
        f"min_design_trades={minimum}，本次不呼叫 AI，水位線不變。\n"
        f"waiting for sample: {n}/{minimum}\n"
        f"Design window has {n} trades, below "
        f"min_design_trades={minimum}. No AI plan call; watermark unchanged.")


def _refresh_offthread_sample(*, context: str, source_section: str,
                              preamble: str, snapshot: dict | None) -> dict:
    """D12 backtest and forward-memory refresh. Evolution worker only.

    The Tk thread passes a copy of the bars, the holdout cut, and the
    settings. This function is what actually calls
    ``design_trades_with_backtest_fallback`` and
    ``update_bot_evolution_memory``.
    """
    out = {"context": context, "notes": [], "skip": None, "status": None}
    if not snapshot:
        return out
    preamble_now = preamble
    lines = list(snapshot.get("sent_lines") or [])
    changed = False

    d12 = snapshot.get("d12")
    if d12:
        from src.evolution.paper_gate import design_trades_with_backtest_fallback
        from src.evolution.pipeline import plan_sample_rule
        try:
            trades, origin = design_trades_with_backtest_fallback(
                d12["live_trades"],
                d12["strategy_cls"],
                d12["bars"],
                min_design_trades=d12["min_design_trades"],
                holdout_days=d12["holdout_days"],
                point_value=d12["point_value"],
                param_overrides=d12["param_overrides"],
                require_deployed_params=True,
            )
        except Exception as exc:
            _log(f"EVO D12 backtest design fallback skipped: {exc}")
            trades, origin = list(d12["live_trades"]), "live"
        min_design = int(d12["min_design_trades"])
        used = origin == "backtest_fallback" and len(trades) >= min_design
        sample_n = len(trades) if used else int(d12["live_count"])
        if min_design > 0 and sample_n < min_design:
            manual = not d12.get("auto_run")
            text = _design_floor_text(sample_n, min_design, manual=manual)
            if manual:
                out["notes"].append(text)
            else:
                out["skip"] = text
                out["status"] = (
                    f"🧬 EVO: waiting for sample: {sample_n}/{min_design}")
                return out
        if used:
            lines = review_payload.trade_lines(trades)
            new_rule = plan_sample_rule(len(trades), len(lines))
            old_rule = snapshot.get("sample_rule") or ""
            if old_rule and old_rule in preamble_now:
                preamble_now = preamble_now.replace(old_rule, new_rule, 1)
            d_eq, d_cum = [], 0
            for trade in trades:
                d_cum += trade.pnl
                d_eq.append(d_cum)
            new_report = format_report(
                snapshot.get("report_title")
                or "設計窗 design window (holdout excluded)",
                calculate_metrics(
                    trades, d_eq,
                    initial_balance=int(snapshot.get("capital_base") or 0)))
            old_report = snapshot.get("report") or ""
            if old_report and old_report in preamble_now:
                preamble_now = preamble_now.replace(old_report, new_report, 1)
            out["notes"].append(
                "🧬 EVO (D12): 實盤設計窗樣本不足，改用回測設計窗交易 "
                f"({len(trades)} trades).")
            changed = True

    memory = snapshot.get("memory")
    if memory and memory.get("bars") and memory.get("bot_dir"):
        hist = os.path.join(os.fspath(memory["bot_dir"]), "evolution_history.jsonl")
        if os.path.isfile(hist):
            try:
                from src.evolution.memory import (
                    format_ledger_discord_summary, update_bot_evolution_memory)
                bars = list(memory["bars"])
                cut = memory.get("holdout_cut")
                if cut is not None:
                    bars = [b for b in bars if b.dt < cut]
                _md, summary, _scores = update_bot_evolution_memory(
                    memory["bot_dir"], bars,
                    point_value=int(memory.get("point_value") or 10),
                )
                line = format_ledger_discord_summary(summary)
                if line:
                    out["notes"].append(line)
                if _md:
                    marker = "## Required output structure"
                    block = (
                        "## Evolution Forward Memory "
                        "(Do NOT repeat failed ideas)\n"
                        f"{_md}\n\n")
                    if marker in preamble_now:
                        preamble_now = preamble_now.replace(
                            marker, block + marker, 1)
                    else:
                        preamble_now = preamble_now + "\n" + block
                    changed = True
            except Exception as exc:
                _log(f"EVO forward memory refresh skipped: {exc}")

    if changed:
        out["context"] = (
            preamble_now
            + f"交易明細 Trade Details ({len(lines)} trades):\n"
            + "\n".join(lines)
            + source_section
        )
    return out


def _persist_evolution_history(bot_dir, **fields) -> None:
    """Append one evolution-history line. Never raises and never logs success.

    A missing ``bot_dir`` is a no-op (no per-bot file). Write failures
    are logged inside the helper.
    """
    try:
        from src.evolution.history import record_evolution_attempt
        record_evolution_attempt(bot_dir, log=_log, **fields)
    except Exception as exc:
        try:
            _log("evolution history append failed: "
                 f"[{type(exc).__name__}] {exc}")
        except Exception:
            pass
    # One history line per attempt = the attempt reached an end. Close the
    # persisted Saturday slot unless that end is a retryable infrastructure
    # failure (pipeline_error, grid_failed, no_chat_client).
    try:
        from src.evolution.notify import finish_weekly_slot_for
        finish_weekly_slot_for(bot_dir, str(fields.get("reason_kind") or ""))
    except Exception as exc:
        try:
            _log("evolution weekly slot close failed: "
                 f"[{type(exc).__name__}] {exc}")
        except Exception:
            pass


def _evolution_bot_dir(app) -> str | None:
    """Live bot directory, or None when evolution is not on a running bot."""
    runner = getattr(app, "_live_runner", None)
    if runner is None or getattr(runner, "state", None) == LiveState.IDLE:
        return None
    return getattr(runner, "bot_dir", None) or None


_evolution_guard_lock = threading.Lock()
_evolution_in_progress: set[str] = set()


def _evolution_run_key(app, bot_dir=None) -> str:
    """Identity of one bot's evolution run.

    A live bot is its directory. Two bots do not share a key. A run
    with no bot directory is keyed by the app object, so two workbench
    windows do not block each other. This is not the process ``.lock``.
    """
    directory = bot_dir if bot_dir else _evolution_bot_dir(app)
    if directory:
        try:
            return "dir:" + os.path.normcase(os.path.abspath(os.fspath(directory)))
        except (TypeError, ValueError, OSError):
            pass
    return f"app:{id(app)}"


def _evolution_try_begin(key: str) -> bool:
    """Mark ``key`` in progress. False when a run already holds it."""
    with _evolution_guard_lock:
        if key in _evolution_in_progress:
            return False
        _evolution_in_progress.add(key)
        return True


def _evolution_end(key: str) -> None:
    """Drop ``key``. A second release is a no-op."""
    with _evolution_guard_lock:
        _evolution_in_progress.discard(key)


def _evolution_running(key: str) -> bool:
    """True while a run holds ``key`` (the offline portfolio job waits on it)."""
    with _evolution_guard_lock:
        return key in _evolution_in_progress


def _evolution_guard_clear() -> None:
    """Drop every in-progress mark. Tests only."""
    with _evolution_guard_lock:
        _evolution_in_progress.clear()


def _refuse_overlapping_evolution(app, *, auto_run: bool) -> None:
    """Log and, on the paths that talk to the operator, say why we skipped.

    A manual Evolve click and the Saturday auto run share one process,
    so the second one must not start a second worker. The bot process
    ``.lock`` is left alone.
    """
    which = "手動演化 manual Evolve" if not auto_run else "自動演化 weekly auto"
    msg = (
        f"🧬 EVO: 這個機器人已有一輪演化在執行，{which} 本次略過。"
        f"Evolution already running for this bot — {which} was skipped."
    )
    try:
        _log(msg)
    except Exception:
        pass
    try:
        app.set_status(msg)
    except Exception:
        pass
    try:
        app._append_chat("system", msg)
    except Exception:
        pass
    if _discord is not None and getattr(_discord, "enabled", False):
        try:
            _discord.notify_evolution(msg)
        except Exception:
            pass


def _notify_margin_change(msg: str) -> None:
    """Discord notice for a TAIFEX margin change (margin-sync thread).

    Only the bot holding the host margin-sync lock sends it, once per change.
    """
    discord = _discord
    if discord is not None and getattr(discord, "enabled", False):
        discord.notify(msg, priority=True)


def _evolution_history_sealed() -> None:
    """No-op after the validation history row is stored.

    A raise here enters the pipeline-error handler. That handler
    records a row only when this attempt has not already stored one.
    """
    return None


def _evolution_class_name(app, strategy_cls=None) -> str:
    """Class name for a history row. Empty when no strategy is in hand."""
    if strategy_cls is not None:
        return getattr(strategy_cls, "__name__", "") or ""
    runner = getattr(app, "_live_runner", None)
    strategy = getattr(runner, "strategy", None) if runner is not None else None
    if strategy is not None:
        return type(strategy).__name__
    return ""


def _nonneg_int(value, default: int) -> int:
    """Parse ``value`` as an int >= 0. Junk and negatives use ``default``.

    ``0`` is kept. Callers treat it as off: it disables the automatic
    design-trade plan skip, and it disables the idle line.
    """
    try:
        n = int(value)
    except (TypeError, ValueError):
        return default
    return n if n >= 0 else default


def _parse_exit_stamp(text: str) -> datetime | None:
    """Trade exit stamp → naive datetime. Accepts the engine's two shapes."""
    if not text:
        return None
    raw = str(text).strip()
    for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16),
                   ("%Y-%m-%d", 10)):
        try:
            return datetime.strptime(raw[:n], fmt)
        except ValueError:
            continue
    return None


def _evolution_idle_notice(trades, now: datetime, warn_days: int) -> str:
    """``idle N days since last exit YYYY-MM-DD``, or ``""``.

    Calendar days on ``now``'s clock face (Taipei wall time; a tz is
    stripped, not converted). Empty when ``warn_days`` is 0 (the line
    is disabled), the last exit is missing, unparseable, in the future,
    or strictly younger than ``warn_days``. ``N >= warn_days`` includes
    the boundary day.
    """
    if warn_days <= 0:
        return ""
    latest = ""
    for t in trades or []:
        ed = getattr(t, "exit_dt", "") or ""
        if ed > latest:
            latest = ed
    exit_dt = _parse_exit_stamp(latest)
    if exit_dt is None:
        return ""
    now_naive = now.replace(tzinfo=None) if getattr(now, "tzinfo", None) else now
    days = (now_naive.date() - exit_dt.date()).days
    if days < warn_days:
        return ""
    return f"idle {days} days since last exit {exit_dt.strftime('%Y-%m-%d')}"


def _read_persisted_ultra_mode() -> bool:
    """The settings.yaml ai.ultra_mode value — the durable DEFAULT.

    Distinct from the session value in self._settings["ultra_mode"],
    which the 🚀 header button flips without persisting. The AI Settings
    dialog must show this persisted default, NOT the session value —
    otherwise a session-only toggle followed by saving unrelated AI
    settings would silently persist ultra mode.
    """
    if not yaml:
        return False
    path = os.path.join(project_root, "settings.yaml")
    if not os.path.exists(path):
        return False
    try:
        with open(path, "r", encoding="utf-8") as f:
            data = yaml.safe_load(f) or {}
        return bool((data.get("ai") or {}).get("ultra_mode", False))
    except Exception:
        return False


def _ultra_toggle_decision(current: bool, confirm) -> bool | None:
    """Guard logic for the Ultra Mode toggle button.

    Turning OFF is immediate (never calls ``confirm``); turning ON
    requires confirmation because the ultra model costs significantly
    more. Returns the new state, or None when the user cancelled.
    Pure function so the guard is testable without Tk.
    """
    if current:
        return False
    return True if confirm() else None


_CACHE_DIR = os.path.join(project_root, "data")

_app = None
_debug_log_file = None  # file handle for bot debug log
_discord = None  # DiscordNotifier instance (set on deploy)
# Kept alive for the process lifetime so faulthandler can write a native
# dump if LeaveMonitor faults inside SKCOM/ntdll (issue #157).
_faulthandler_log = None


def enable_reconnect_faulthandler(bot_dir: str) -> None:
    """Arm faulthandler at deploy, writing to ``bot_dir/faulthandler.log``.

    The handle is stored on a module global. Closing it would silently
    disable the dump. A failure to open the file is a warning: diagnostics
    must not abort the deploy.
    """
    global _faulthandler_log
    if _faulthandler_log is not None and not _faulthandler_log.closed:
        return
    handle = None
    try:
        path = os.path.join(bot_dir, "faulthandler.log")
        handle = open(path, "a", encoding="utf-8")
        faulthandler.enable(file=handle, all_threads=True)
    except Exception as e:
        if handle is not None and not handle.closed:
            handle.close()
        _log(
            f"[RECONNECT] faulthandler not armed: [{type(e).__name__}] {e}")
        return
    _faulthandler_log = handle


def _log_reconnect_call(name: str) -> None:
    """Debug line immediately before a reconnect-path broker call."""
    _log_debug(
        f"[RECONNECT] about to call {name} tid={threading.get_ident()}")


def _open_debug_log(bot_dir: str) -> None:
    """Open the per-deploy debug log in the bot directory.

    The filename uses the Taipei date when this deploy opens the file.
    A later date does not rotate it: the same file keeps every line.
    """
    global _debug_log_file
    _close_debug_log()
    tpe = _taipei_now()
    filename = f"debug_{tpe.strftime('%Y%m%d')}.log"
    path = os.path.join(bot_dir, filename)
    _debug_log_file = open(path, "a", encoding="utf-8")
    _debug_log_file.write(f"\n{'='*60}\n")
    _debug_log_file.write(f"Session started at {tpe.strftime('%Y-%m-%d %H:%M:%S')}\n")
    _debug_log_file.write(f"{'='*60}\n")
    # Login / ConnectByID / adopt ran before this file existed.
    pending = list(_boot_log_lines)
    _boot_log_lines.clear()
    for earlier in pending:
        _debug_log_file.write(earlier + "\n")
    _debug_log_file.flush()


def _close_debug_log() -> None:
    """Close the debug log file if open."""
    global _debug_log_file
    if _debug_log_file:
        try:
            tpe = _taipei_now()
            _debug_log_file.write(f"{'='*60}\n")
            _debug_log_file.write(f"Session ended at {tpe.strftime('%Y-%m-%d %H:%M:%S')}\n")
            _debug_log_file.write(f"{'='*60}\n\n")
            _debug_log_file.close()
        except Exception:
            pass
        _debug_log_file = None


# Thread-safe queue for COM tick callbacks → main thread.
# COM callbacks fire on background threads; touching Tkinter or most Python objects
# from those threads crashes the GIL in Python 3.13. We put raw tick tuples into
# this queue and drain them on the main thread via root.after().
_tick_queue: queue.Queue = queue.Queue()
# Thread-safe queue for COM connection/UI events → main thread.
# OnConnection fires on a true COM background thread (unlike KLine callbacks
# which fire synchronously on the main thread). Neither Tkinter calls NOR
# root.after() are safe from COM threads — only queue.put_nowait() is safe.
_ui_queue: queue.Queue = queue.Queue()


def _live_com_libs():
    """COM objects, read on each call so a test can replace the globals."""
    return skC, skQ, skR, skO


def _live_com_call(name, fn, *args, **kwargs):
    """Late-bind ``call_com`` so a monkeypatch of this module is seen."""
    return call_com(name, fn, *args, **kwargs)


def _app_broker_credentials() -> tuple[str, str]:
    """The app port does not log in. The link machine has its own port.

    Raising means ``_broker.login()`` cannot send empty credentials.
    Process-start login uses ``login_set_quote`` and never calls this.
    """
    raise RuntimeError(
        "the app broker has no credentials; "
        "process-start login uses login_set_quote")


def _build_inprocess_broker() -> ComBrokerPort:
    """The one in-process port. ``broker_mode`` other than inprocess raises.

    The mode is the code constant. ``_load_settings`` does not store it,
    and settings.yaml is not read for it.
    """
    require_inprocess(DEFAULT_BROKER_MODE)
    return ComBrokerPort(
        call=_live_com_call,
        libs=_live_com_libs,
        credentials=_app_broker_credentials,
        on_subscribe=lambda: None,
        on_reconcile=lambda: None,
        on_release=lambda: None,
        ui_queue=lambda: _ui_queue,
        tick_queue=lambda: _tick_queue,
    )


_broker = _build_inprocess_broker()







# Lines emitted before deploy opens the per-bot debug file. Login and
# ConnectByID run first; the file opens when the bot is deployed.
_BOOT_LOG_NEEDLES = (
    "LOGIN OK",
    "Logging in",
    "登入中",
    "登入成功",
    "ConnectByID",
    "OnComplete",
    "link machine adopted",
    "event-sink",
)
_boot_log_lines: list[str] = []
_BOOT_LOG_CAP = 200


def _remember_boot_line(line: str) -> None:
    """Keep early-boot lines until the debug file exists. Never raises."""
    if _debug_log_file is not None:
        return
    if not any(needle in line for needle in _BOOT_LOG_NEEDLES):
        return
    if len(_boot_log_lines) >= _BOOT_LOG_CAP:
        return
    _boot_log_lines.append(line)


def _log(msg):
    tpe = _taipei_now()
    local = datetime.now()
    ts_tpe = tpe.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]  # milliseconds
    ts_local = local.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if ts_tpe[:19] == ts_local[:19]:
        line = f"[{ts_tpe}] {msg}"
    else:
        line = f"[{ts_tpe} TPE / {ts_local} local] {msg}"
    print(line, flush=True)
    _remember_boot_line(line)
    if _debug_log_file:
        try:
            _debug_log_file.write(line + "\n")
            _debug_log_file.flush()
        except Exception:
            pass
    _route_to_log_widget(line, "info")


def _safe_log(msg: str) -> None:
    try:
        _log(msg)
    except Exception:
        pass


class _AppLogHandler(logging.Handler):
    """Routes Python logging records into the app's _log() function."""
    def emit(self, record):
        try:
            _log(self.format(record))
        except Exception:
            pass


_APP_LOG_NAMES = (
    "src.live.discord_notify",
    "src.live.live_runner",
    "src.live.regime_switching_runner",
    "src.live.tick_watchdog",
    "src.market_data.holidays",
    "src.live.quote_stuck_recovery",
    "src.live.host_stall",
    "src.live.main_heartbeat",
    "src.live.loss_baseline",
    "src.live.position_log",
    "src.live.degraded_restart",
    "src.live.leftover_sweep",
    "src.live.fill_report",
)


def attach_app_log_handlers(names=_APP_LOG_NAMES) -> None:
    """Route these logs through ``_log``. Idempotent."""
    for logger_name in names:
        mod_logger = logging.getLogger(logger_name)
        if any(isinstance(h, _AppLogHandler) for h in mod_logger.handlers):
            mod_logger.setLevel(logging.DEBUG)
            continue
        handler = _AppLogHandler()
        handler.setFormatter(logging.Formatter("[%(name)s] %(message)s"))
        mod_logger.addHandler(handler)
        mod_logger.setLevel(logging.DEBUG)


def _log_debug(msg):
    """DEBUG-level log for reconnect / watchdog / tick-subscription diagnostics.

    Always captured to the per-session debug log file with both Taipei and
    local wall-clock timestamps. Printed to console with a ``[DEBUG]`` prefix
    so it can be filtered with ``grep -v '[DEBUG]'``. NOT pushed to the
    Tkinter live-event widget so it doesn't drown out user-facing messages.

    Use one of the structured tag prefixes inside ``msg`` to make later
    triage easier: ``[CONN]``, ``[RECONNECT]``, ``[TICKS]``, ``[WATCHDOG]``,
    ``[STATE]``.
    """
    tpe = _taipei_now()
    local = datetime.now()
    ts_tpe = tpe.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    ts_local = local.strftime("%Y-%m-%d %H:%M:%S.%f")[:-3]
    if ts_tpe[:19] == ts_local[:19]:
        line = f"[{ts_tpe}] [DEBUG] {msg}"
    else:
        line = f"[{ts_tpe} TPE / {ts_local} local] [DEBUG] {msg}"
    print(line, flush=True)
    _remember_boot_line(line)
    if _debug_log_file:
        try:
            _debug_log_file.write(line + "\n")
            _debug_log_file.flush()
        except Exception:
            pass
    _route_to_log_widget(line, "debug")


_COM_CODE_NAMES = ("EnterMonitorLONG", "LoginSetQuote", "LeaveMonitor")
_last_is_connected = None


def _log_com_return(name: str, elapsed_ms: float, failed: bool, code=None) -> None:
    """P0 duration. Selected SKCOM codes are a suffix on that one line.

    Logging only. The caller already invoked the COM method; this does
    not make another one and does not branch on the elapsed time or the
    code. ``code`` is omitted when the call raised. Names in
    ``_COM_CODE_NAMES`` always include it. IsConnected includes it only
    when the value changes. Every other name stays duration-only.
    """
    global _last_is_connected
    status = "raised" if failed else "returned"
    detail = ""
    if code is not None and not failed:
        if name in _COM_CODE_NAMES:
            detail = f" code={code}"
        elif name == "IsConnected" and code != _last_is_connected:
            _last_is_connected = code
            detail = f" code={code}"
    _log_debug(
        f"[COM] {name} {status} in {elapsed_ms:.0f} ms{detail} "
        f"tid={threading.get_ident()}")


def _log_reply_link_state(value, *, where: str) -> None:
    """Log a reply-link value the caller already holds.

    Does not call SKCOM. Reconnect does not call this helper: nothing
    on the pre-#158 path reads the reply link, and a probe would change
    the call sequence under investigation.
    """
    _log_debug(
        f"[RECONNECT] reply-link IsConnectedByID={value} at {where} "
        f"tid={threading.get_ident()}")


_reply_logger = logging.getLogger("tai.reply_watch")


def _log_reply_error(msg: str) -> None:
    """ERROR line for the reply-channel diagnostic. Never raises.

    The logging record is ERROR so a log scrape can filter on level.
    ``_log`` also writes it into the session debug file operators grep.
    """
    try:
        _reply_logger.error("%s", msg)
    except Exception:
        pass
    try:
        _log(msg)
    except Exception:
        pass


def _notify_news(message: str) -> None:
    """Discord line for a news-breaker action. Never raises.

    Flatten, entries held or released, and a breaker action that failed
    are position risk. A regime recommendation uses ``notify_regime``
    without this flag and stays droppable.
    """
    try:
        discord = _discord
        if discord is None or not getattr(discord, "enabled", False):
            return
        discord.notify_regime(message, priority=True)
    except Exception as exc:
        _log(f"[NEWS] discord alert failed: [{type(exc).__name__}] {exc}")


def _notify_reply_silent(message: str) -> None:
    """One Discord alert via the deploy notifier. Never raises.

    The notifier is read at send time. Deploy builds it after login, and
    the watchdog fires 60s after login, so the instance may not exist yet
    when the timer is armed.
    """
    try:
        discord = _discord
        if discord is None or not getattr(discord, "enabled", False):
            return
        discord.notify(message, priority=True)
    except Exception as exc:
        _log_reply_error(
            f"[CONN] discord alert failed: [{type(exc).__name__}] {exc}")


def _stamped_return_lookup(code):
    """Vendor text for an unknown code. Stamped, and only when asked.

    Known codes never reach this. The port resolves the attribute and
    stamps ``GetReturnCodeMessage``. A missing center does not call SKCOM.
    """
    return _broker.return_code_message(code)


def _return_code_text(code) -> str:
    """Static table first. Unknown codes may ask SKCOM through call_com."""
    return format_return_code(code, _stamped_return_lookup)


def _maybe_note_sk_return(app, source, value, detail="") -> bool:
    """Route one SKOrderLib return or callback into auth/cert handling.

    507/101/1109 latch ``_on_auth_expired``. 1038 tries one in-process
    ``ReadCertByID`` per reconnect episode, then latches the same handler
    when that re-read fails or 1038 returns. Partial test apps may not
    define the handler. A raise here must not drop the caller's existing
    error path.
    """
    try:
        code = extract_auth_expired_code(value)
        if code is None and detail not in ("", None):
            code = extract_auth_expired_code(detail)
        if code is not None:
            handler = getattr(app, "_on_auth_expired", None)
            if callable(handler):
                handler(source, code, detail if detail not in ("", None) else value)
            else:
                app._auth_expired = True
                app._auth_expired_code = code
            return True
        cert_code = extract_cert_not_verified_code(value)
        if cert_code is None and detail not in ("", None):
            cert_code = extract_cert_not_verified_code(detail)
        if cert_code is None:
            return False
        handler = getattr(app, "_on_cert_not_verified", None)
        if callable(handler):
            return bool(handler(
                source, cert_code,
                detail if detail not in ("", None) else value))
        return False
    except Exception:
        return False


def _log_connect_by_id_result(code) -> None:
    """Log the ConnectByID return code. Never raises into login.

    Static table only. 0 is SK_SUCCESS. Anything else unnamed is the
    raw code. This does not call SKCOM.
    """
    try:
        text = format_return_code(code)
        _log(f"[CONN] ConnectByID returned {text}")
    except Exception:
        try:
            _log(f"[CONN] ConnectByID returned {code}")
        except Exception:
            pass


set_com_return_logger(_log_com_return)


def _route_to_log_widget(line: str, level: str = "info") -> None:
    """Append a formatted line to the Log tab. Off-thread callers enqueue.

    COM already posts ``("log", raw)`` / ``("log_debug", raw)`` and the
    drain calls ``_log`` / ``_log_debug`` on the Tk thread. Background
    Python threads that call those helpers directly must not touch Tk —
    they enqueue a widget-only ``log_ui`` item so print/file stay
    immediate and the widget update is not dropped.
    """
    if not _app or not hasattr(_app, "log_text"):
        return
    if threading.current_thread() is not threading.main_thread():
        try:
            _ui_queue.put_nowait(("log_ui", (level, line)))
        except Exception:
            pass
        return
    try:
        widget = _app.log_text
        if hasattr(widget, "append"):
            widget.append(line, level)
        else:
            widget.config(state=tk.NORMAL)
            widget.insert(tk.END, line + "\n")
            widget.see(tk.END)
            widget.config(state=tk.DISABLED)
    except Exception:
        pass


def _safe_event_put(item) -> None:
    """Queue one COM event. A full queue must not raise into the sink."""
    try:
        _broker.enqueue_ui(item)
    except Exception as exc:
        _log_reply_error(
            f"[CONN] event queue failed: [{type(exc).__name__}] {exc}")


def _log_event_failure(method: str, exc: BaseException) -> None:
    _log_reply_error(
        f"[CONN] {method} handler failed: [{type(exc).__name__}] {exc}")


# ── COM Event handlers ──
# Every sink method takes the vendor arguments plus ``*_extra``. An
# arity drift must not raise inside the COM callback (issue #230).
# The flag is queued before any log line. No broker calls here.

class SKQuoteLibEvents:
    def OnNotifyStockList(self, sMarketNo, bstrStockData, *_extra):
        _safe_event_put(("stock_list", (sMarketNo, bstrStockData)))

    def OnConnection(self, nKind, nCode, *_extra):
        try:
            kind = int(nKind)
            code = int(nCode)
        except (TypeError, ValueError):
            kind, code = nKind, nCode
        # Flag first. The main-thread drain calls the link machine.
        _safe_event_put(("link", ("connection", kind, code)))
        try:
            kind_names = {3001: "Reply", 3002: "Quote", 3003: "Ready",
                          3021: "ConnError", 3033: "Abnormal"}
            kind_label = kind_names.get(kind, str(kind))
            # Only queue.put_nowait() is safe from COM background threads.
            # root.after() is NOT safe — it calls into Tcl/Tk C code which
            # is not thread-safe and corrupts the GIL in Python 3.13.
            _safe_event_put(("log", f"報價連線 QUOTE CONN: {kind_label} code={code}"))
            meaning = {
                3001: "Reply — order/reply channel up (intermediate, NOT fully connected)",
                3002: "Quote — quote channel up (intermediate, waiting for Ready 3003)",
                3003: "Ready — fully connected, marking quote_connected=True",
                3021: "ConnError — connection error, triggering disconnect",
                3033: "Abnormal — abnormal disconnect, triggering disconnect",
            }.get(kind, f"unknown kind={kind}")
            _safe_event_put((
                "log_debug",
                f"[CONN] kind={kind} {kind_label} code={code} — {meaning}"))
            if kind == 3003 and code == 0:
                _safe_event_put(("conn", "ready"))
            elif kind == 3002 and code == 0:
                _safe_event_put(("conn", "quote"))
            elif kind in (3021, 3033):
                _safe_event_put(("conn", "disconnected"))
        except Exception as exc:
            _log_event_failure("OnConnection", exc)

    def OnNotifyKLineData(self, bstrStockNo, bstrData, *_extra):
        try:
            if not _app:
                return
            if _app._live_warmup_mode:
                _app._live_warmup_data.append(bstrData)
            elif _app._live_polling:
                _app._live_poll_data.append(bstrData)
            else:
                # A timed-out evolution fetch poisons the fetcher. Data for
                # that abandoned request is dropped and the buffer cleared.
                # A manual fetch has no request token and is unchanged.
                if (getattr(_app, "_evo_fetch_poisoned", False)
                        and getattr(_app, "_evo_fetch_req_token", None)
                        is not None):
                    _app._fetcher.reset()
                    return
                _app._fetcher.on_kline_data(bstrData)
                n = _app._fetcher.total_bar_count
                if n <= 3:
                    _log(f"K線原始資料 Raw KLine [{n}]: {bstrData!r}")
        except Exception as exc:
            _log_event_failure("OnNotifyKLineData", exc)

    def OnKLineComplete(self, nCode, *_extra):
        try:
            if not _app:
                return
            if _app._live_warmup_mode:
                _log(f"暖機完成 Warmup KLine complete: {len(_app._live_warmup_data)} bars, code={nCode}")
                _broker.schedule_on_main(
                    _app.root, 100, _app._on_live_warmup_complete)
            elif _app._live_polling:
                _log(f"即時輪詢完成 Live poll complete: {len(_app._live_poll_data)} bars, code={nCode}")
                _broker.schedule_on_main(
                    _app.root, 100, _app._on_live_poll_complete)
            else:
                chunk_n = _app._fetcher.chunk_bar_count
                total_n = _app._fetcher.total_bar_count
                _log(f"K線完成 KLine complete: chunk={chunk_n} bars, total={total_n}, code={nCode}")
                # The request token is read when this event fires. The
                # KLine event carries no token, so this is whatever the
                # app has stored at that moment. A newer evolution fetch
                # would overwrite it and a late event would look current;
                # this read is not what rejects that. A timeout poisons
                # the fetcher instead. A manual fetch stores None.
                app = _app
                token = getattr(app, "_evo_fetch_req_token", None)
                if (getattr(app, "_evo_fetch_poisoned", False)
                        and token is not None):
                    app._fetcher.reset()
                _broker.schedule_on_main(
                    app.root, 100,
                    lambda tok=token, app=app: app._on_chunk_complete(tok))
        except Exception as exc:
            _log_event_failure("OnKLineComplete", exc)

    def OnNotifyQuoteLONG(self, sMarketNo, nStockIdx, *_extra):
        return None

    def OnNotifyHistoryTicksLONG(self, sMarketNo, nStockIdx, nPtr,
                                lDate, lTimehms, lTimemillismicros,
                                nBid, nAsk, nClose, nQty, nSimulate, *_extra):
        # Minimal work on COM thread — just enqueue raw data.
        # Accessing Python objects (like _app) from COM thread crashes GIL in 3.13.
        try:
            _broker.enqueue_tick((lDate, lTimehms, lTimemillismicros,
                                  nBid, nAsk, nClose, nQty, nSimulate, True))
        except Exception as exc:
            _log_event_failure("OnNotifyHistoryTicksLONG", exc)

    def OnNotifyTicksLONG(self, sMarketNo, nStockIdx, nPtr,
                          lDate, lTimehms, lTimemillismicros,
                          nBid, nAsk, nClose, nQty, nSimulate, *_extra):
        try:
            _broker.enqueue_tick((lDate, lTimehms, lTimemillismicros,
                                  nBid, nAsk, nClose, nQty, nSimulate, False))
        except Exception as exc:
            _log_event_failure("OnNotifyTicksLONG", exc)

    def OnNotifyBest5LONG(self, *args):
        return None

    def OnNotifyServerTime(self, sHour, sMinute, sSecond, nTotal, *_extra):
        return None


class SKReplyLibEvent:
    def OnReplyMessage(self, bstrUserID, bstrMessage, *_extra):
        _safe_event_put(("log", f"回報 REPLY: {bstrMessage}"))
        return -1

    def OnConnect(self, bstrUserID, nErrorCode, *_extra):
        # Queue only. after_cancel runs on the main thread when this drains.
        _safe_event_put(("reply_seen", "OnConnect"))
        try:
            _safe_event_put(("log", f"回報連線 REPLY CONN: code={nErrorCode}"))
            mark_reply_arrived("OnConnect")
        except Exception as exc:
            _log_event_failure("OnConnect", exc)

    def OnComplete(self, bstrUserID, *_extra):
        del bstrUserID
        _safe_event_put(("link", ("complete",)))
        _safe_event_put(("reply_seen", "OnComplete"))
        try:
            _safe_event_put((
                "log_debug", "[CONN] OnComplete — reply backfill finished"))
            mark_reply_arrived("OnComplete")
        except Exception as exc:
            _log_event_failure("OnComplete", exc)

    def OnSolaceReplyDisconnect(self, bstrUserID, nErrorCode=None, *_extra):
        """§4-3-h. Flag only. 3002 = clean, 3033 = session down.

        The link flag is queued before the code is logged. Do not
        reconnect from this callback.
        """
        del bstrUserID
        _safe_event_put(("link", ("reply_disconnect",)))
        try:
            _safe_event_put((
                "log", f"回報斷線 REPLY DISCONNECT code={nErrorCode}"))
            _safe_event_put((
                "log_debug",
                f"[CONN] OnSolaceReplyDisconnect code={nErrorCode}"))
        except Exception as exc:
            _log_event_failure("OnSolaceReplyDisconnect", exc)

    def OnSolaceReplyConnection(self, bstrUserID, nErrorCode=None, *_extra):
        """Log-only. The reply sink saw the Solace session come up."""
        del bstrUserID
        _safe_event_put(("reply_seen", "OnSolaceReplyConnection"))
        try:
            _safe_event_put((
                "log_debug",
                f"[CONN] OnSolaceReplyConnection code={nErrorCode}"))
            mark_reply_arrived("OnSolaceReplyConnection")
        except Exception as exc:
            _log_event_failure("OnSolaceReplyConnection", exc)

    def OnNewData(self, bstrUserID, bstrData, *_extra):
        # Real-time per-order report — the only per-fill price source in
        # the Capital API (issue #92). Enqueued like every other COM event.
        # OnNewData is a reply event for the silent-sink watchdog.
        _safe_event_put(("new_data", bstrData))
        _safe_event_put(("reply_seen", "OnNewData"))
        try:
            mark_reply_arrived("OnNewData")
        except Exception as exc:
            _log_event_failure("OnNewData", exc)


class SKOrderLibEvents:
    def OnAccount(self, bstrLogInID, bstrAccountData, *_extra):
        _safe_event_put(("account", bstrAccountData))

    def OnAsyncOrder(self, nThreadID, nCode, bstrMessage, *_extra):
        _safe_event_put(("order_result", (nCode, bstrMessage)))

    def OnOpenInterest(self, bstrData, *_extra):
        # Tag the row with the query that is in flight NOW. A reply that
        # was already queued under an older generation must not complete
        # a later GetOpenInterestGW (issue #202). The API has no request
        # id; enqueue time is the correlation we have.
        try:
            payload: str | tuple = bstrData
            app = _app
            monitor = getattr(app, "_account_monitor", None) if app is not None else None
            generation = getattr(monitor, "oi_query_generation", None) if monitor is not None else None
            if isinstance(generation, int) and not isinstance(generation, bool):
                payload = (bstrData, generation)
        except Exception as exc:
            _log_event_failure("OnOpenInterest", exc)
            payload = bstrData
        _safe_event_put(("open_interest", payload))

    def OnFutureRights(self, bstrData, *_extra):
        _safe_event_put(("future_rights", bstrData))


_parse_open_interest = parse_open_interest  # re-export from account_monitor
_parse_future_rights = parse_future_rights  # re-export from account_monitor


def _split_open_interest_event(data) -> tuple[str, int | None]:
    """Return ``(raw, generation)`` for one queued OnOpenInterest event.

    The callback tags the row with the query generation current when the
    row was enqueued. An untagged string is credited to whatever query is
    current when the queue is processed.
    """
    if (
        isinstance(data, tuple)
        and len(data) == 2
        and isinstance(data[1], int)
        and not isinstance(data[1], bool)
    ):
        raw = data[0]
        if not isinstance(raw, str):
            raw = "" if raw is None else str(raw)
        return raw, data[1]
    if isinstance(data, str):
        return data, None
    return ("" if data is None else str(data)), None


def _bot_process_alive(bot_dir: str) -> bool:
    """The pid in ``<bot_dir>/.lock`` is running. Read-only.

    Not ``LiveRunner.check_lock``: that deletes a stale lock, and this is
    a read of another bot's directory.
    """
    text = _fileio.read_text(os.path.join(bot_dir, ".lock"))
    try:
        pid = int((text or "").strip())
    except ValueError:
        return False
    return LiveRunner._pid_alive(pid)


def _resumed_broker_open(resume_session) -> bool:
    """True when a resume restores a positive ``broker.position_size``.

    ``SimulatedBroker.to_dict`` writes that size into ``session.json``.
    The pre-deploy shared-book check may count this bot's own journal
    only then. A missing broker, a missing size, or a non-numeric size
    is flat: this process would not manage that lot, so the orphan
    prompt stays.
    """
    if not isinstance(resume_session, dict):
        return False
    broker = resume_session.get("broker")
    if not isinstance(broker, dict):
        return False
    size = broker.get("position_size", 0)
    if isinstance(size, bool) or not isinstance(size, (int, float)):
        return False
    return size > 0


def _session_end_close_due_minutes(runner, normal_minutes: int,
                                   settlement_minutes: int) -> int | None:
    """Minutes left when the session-end force close is due, else None.

    Same test as ``_check_session_end_close``: ``minutes_until_session_close``
    is not None and at or under the threshold. The threshold is
    ``settlement_minutes`` for a front-month on settlement day, otherwise
    ``normal_minutes`` (a holiday-lookup failure uses the normal buffer).
    After the session ends the minute count is None, so this is None.
    """
    if runner is None:
        return None
    order_sym = resolve_order_symbol(runner.symbol)
    mins = minutes_until_session_close(order_sym)
    if mins is None:
        return None
    try:
        from src.market_data.holidays import is_settlement_day, is_front_month_contract
        is_settlement = (is_settlement_day(_taipei_now())
                         and is_front_month_contract(order_sym, _taipei_now()))
    except Exception as e:
        _log(f"結算日判斷失敗 Settlement check failed (ignored): "
             f"[{type(e).__name__}] {e}")
        is_settlement = False
    limit = settlement_minutes if is_settlement else normal_minutes
    if mins > limit:
        return None
    return mins


# One deadline for an evolution Capital-API KLine fetch (issue #94).
# Not an evolution threshold: no gate, fitness cutoff, or settings key
# reads it, and a manual GUI fetch never arms it.
#
# Sizing: _on_chunk_complete waits 500 ms between chunks. The deep
# window is 194 days (90 train + 90 test + 14) and splits into at most
# 33 chunks (1-minute bars, chunk_days=5 via compute_chunk_ranges).
# Spacing is 33 * 0.5 s. request_kline blocks the Tk thread, and an
# overdue after() fires as soon as it returns, so the slack has to
# cover the requests themselves. The warmup fetch allows 30 s for one
# request; the slack is that allowance for every chunk plus one extra
# 30 s (the 100 ms OnKLineComplete delay sits in the extra).
# 33 * 0.5 + 34 * 30 = 1036.5 s.
EVO_FETCH_TIMEOUT_S = 33 * 0.5 + 34 * 30


class BacktestApp:
    def __init__(self, root: tk.Tk):
        global _app
        _app = self

        self.root = root
        # Last bot this process deployed. _stop_live does not clear it:
        # _shutdown_link writes .exiting here after the runner is gone.
        self._exit_marker_dir = None
        # HeadlessBotApp sets ``policy`` before delegating here. Headless
        # bots get no theme at all: widget construction stays identical to
        # the unthemed app and the live path does zero extra work.
        self._headless = getattr(self, "policy", None) is not None
        self.root.title(f"tai-robot AI 策略工作台 AI Strategy Workbench v{APP_VERSION}")
        # Build hidden, reveal once complete (see end of __init__): the
        # window never paints half-constructed, and headless bots never
        # flash one at all.
        self.root.withdraw()
        init_theme(self.root, minimal=self._headless)
        self.root.geometry(f"{S(1400)}x{S(850)}")
        self.root.minsize(S(1100), S(650))

        self._settings = _load_settings()
        self._fetcher = KChartFetcher()
        self._logged_in = False
        self._quote_connected = False

        # AI state
        self._chat_client: ChatClient | None = None
        self._ai_strategy_source: str = ""
        self._ai_strategy_cls: type[BacktestStrategy] | None = None
        self._strategy_store = StrategyStore(os.path.join(project_root, "strategies"))

        self._status_history: deque = deque(maxlen=20)
        # iid -> (values, tag) currently shown in the Trades tab; lets
        # _sync_trade_tree skip rows that did not change.
        self._trade_rows: dict = {}
        # True while the GUI waits (async) for the pre-deploy OI snapshot.
        self._deploy_pending: bool = False
        self._report_render_pending: bool = False
        self._report_render_last: float = 0.0
        self._report_render_latest = None
        self._build_ui()
        self._load_saved_strategies()
        # Chat auto-load removed — user must explicitly use "Load Chat"

        self.set_status(READY)

        # Auto-save chat on window close
        self.root.protocol("WM_DELETE_WINDOW", self._on_closing)

        # Start draining COM UI events on the main thread
        self._drain_ui_queue()

        # Self-update: clean up any leftover temp folders from a prior update,
        # then check GitHub for a newer release in the background (non-blocking
        # so it never delays startup).
        try:
            updater.cleanup_stale_updates()
        except Exception:
            pass
        threading.Thread(target=self._check_for_updates_bg, daemon=True).start()

        if not self._headless:
            self.root.deiconify()
            try:
                self.root.state("zoomed")  # start maximized (Windows)
            except tk.TclError:
                pass
            # The caption bar only exists once the window is mapped.
            apply_window_theme(self.root, caption=PALETTE["bg_raised"])

    # ══════════════════════════════════════════════════════════════
    #  COM → UI QUEUE DRAIN (main thread)
    # ══════════════════════════════════════════════════════════════

    def _process_ui_queue(self):
        """Drain queued COM/UI events once. Does not reschedule.

        Split out of ``_drain_ui_queue`` so the headless OI-wait loop can
        consume the snapshot without stacking another ``after(100, …)``
        pump on every 100 ms poll.
        """
        try:
            while True:
                kind, data = _ui_queue.get_nowait()
                if kind == "log":
                    _log(data)
                elif kind == "log_debug":
                    _log_debug(data)
                elif kind == "log_ui":
                    level, line = data
                    _route_to_log_widget(line, level)
                elif kind == "link":
                    self._apply_link_flag(data)
                elif kind == "reply_seen":
                    self._note_reply_channel(data)
                elif kind == "conn":
                    if data == "ready":
                        # Ready (3003) is the only state we treat as fully
                        # connected. Cancel any pending "Quote → Ready"
                        # watchdog since Ready arrived.
                        self._cancel_quote_ready_timer("ready_received")
                        self._set_quote_connected(True, "OnConnection(Ready)")
                        self._disconnect_cleanup_done = False
                        self.btn_api.config(state=tk.NORMAL)
                        self.btn_deploy.config(state=tk.NORMAL)
                        self.btn_login.config(state=tk.DISABLED)
                        self.btn_reconnect.config(state=tk.NORMAL)
                        self.set_status("已連線 Connected - Ready", "ok")
                        self._set_conn_dot("ok")
                        self.login_status_var.set("已連線 Connected")
                        # Resubscribe is the machine's subscribe_quotes,
                        # which runs on the following tick after 3003.
                    elif data == "quote":
                        # Quote (3002) is intermediate. Arm the 15s timer
                        # only when the machine still says READY: an
                        # unexpected 3002 on a link we believed was up.
                        # A handshake 3002 after EnterMonitorLONG (quote
                        # CONNECTING or DOWN) must not arm it. Only Ready
                        # (3003) cancels an armed timer.
                        self._set_conn_dot("warn")
                        self._on_quote_intermediate()
                    elif data == "disconnected":
                        self._on_disconnected(from_event=True)
                elif kind == "account":
                    # Parse account data: "TF,branch,,account,..." format
                    parts = data.split(",") if isinstance(data, str) else []
                    if len(parts) >= 4 and parts[0] == "TF":
                        acct = parts[1] + parts[3]
                        self._futures_account = acct
                        _log(f"期貨帳號 Futures account: {_redact_acct(acct)}")
                elif kind == "stock_list":
                    market_no, stock_data = data
                    if market_no in (2, 7, 9):  # futures markets
                        raw = stock_data or ""
                        if self._live_runner:
                            cfg = SYMBOL_CONFIG.get(self._live_runner.symbol, {})
                            pid = cfg.get("taifex_id", "")
                            if pid and pid in raw:
                                # Log raw entries containing the product ID
                                entries = [e.strip() for e in raw.split(";") if e.strip()]
                                matches = [e for e in entries if pid in e]
                                if matches:
                                    _log(f"期貨商品(mkt={market_no}) '{pid}': {matches[:20]}")
                        else:
                            entries = [e.strip() for e in raw.split(";") if e.strip()]
                            _log(f"期貨商品列表(mkt={market_no}): {len(entries)} symbols")
                elif kind == "open_interest":
                    raw, oi_generation = _split_open_interest_event(data)
                    _maybe_note_sk_return(self, "OnOpenInterest", raw)
                    outcome = self._account_monitor.apply_open_interest(
                        raw, generation=oi_generation)
                    parsed = _parse_open_interest(raw) if outcome == "position" else None
                    if outcome == "position":
                        # Position text only. Rights here are the cached
                        # reply; a fresh FutureRights observe is the baseline.
                        shown = self._account_monitor.compute_display()
                        if shown.position_text:
                            self.real_pos_var.set(shown.position_text)
                    elif outcome == "flat":
                        self.real_pos_var.set("Flat (無持倉)")
                    _log(f"未平倉 OpenInterest: {_redact_open_interest(raw)}")
                    if outcome in ("end", "flat") and self._live_runner:
                        self._position_log(
                            "on_oi_complete",
                            getattr(getattr(self, "_account_monitor", None), "oi_query_generation", None),
                            self._position_log_net())
                    # Fill polling: track position from OI callbacks.
                    # A stale row belongs to an older query and must not
                    # confirm a fill (issue #202).
                    if (outcome != "stale"
                            and self._trading_guard.fill_pending
                            and self._live_runner):
                        self._update_fill_poll_position(raw, parsed)
                    # #173's late-resume recheck belongs on a credited row.
                    # The methods are absent until that PR lands; keep this
                    # call (and drop a second insert) when resolving the
                    # _process_ui_queue conflict.
                    if outcome != "stale":
                        _recheck = getattr(self, "_recheck_resume_after_snapshot", None)
                        _settles = getattr(self, "_oi_row_settles_resume_recheck", None)
                        if _recheck is not None and _settles is not None:
                            _recheck(settled=_settles(raw, parsed))
                elif kind == "future_rights":
                    _maybe_note_sk_return(self, "OnFutureRights", data)
                    parsed = _parse_future_rights(data)
                    if parsed:
                        self._account_monitor.update_rights(parsed)
                        applied = False
                        try:
                            applied = bool(self._update_real_account_display())
                        except Exception as e:
                            _log(f"帳戶顯示錯誤 Account display error: {e}")
                        _log(f"帳戶資料 Account: equity={parsed.get('equity')} "
                             f"available={parsed.get('available')} "
                             f"float_pnl={parsed.get('float_pnl')}")
                        # Entries stay held until this reply has gone
                        # through update_pnl. A parsed-but-unusable
                        # payload does not open them. daily_loss_limit 0
                        # still runs update_pnl, so a valid reply ends
                        # the hold and the shared alert latch.
                        if applied and getattr(self, "_equity_refresh_owed", False):
                            self._release_equity_entry_hold()
                            self._equity_refresh_held_alerted = False
                            self._equity_refresh_retry_at = None
                            self._apply_link_gate()
                    _log(f"權益數 FutureRights: {_redact_future_rights(data)}")
                    # Dashboard snapshot only. Runs after update_pnl and
                    # the entry-hold release; persist_from_rights never
                    # raises, and this guard keeps a future bug off the
                    # UI queue.
                    try:
                        _persist_account_balance(parsed)
                    except Exception:
                        pass
                elif kind == "new_data":
                    try:
                        self._on_new_data(data)
                    except Exception as e:
                        _log(f"OnNewData 處理錯誤 handler error: {e}")
                elif kind == "order_result":
                    code, msg = data
                    if code == 0:
                        _log(f"委託回報 Order OK: {msg}")
                        if self._live_runner:
                            self._live_log_msg(f"實單成功 Order OK: {msg}", "entry")
                    else:
                        err = _return_code_text(code)
                        _log(f"委託失敗 Order FAILED: code={code} {err} {msg}")
                        self.set_status(f"委託失敗 Order FAILED: {err}", "error")
                        if self._live_runner:
                            self._live_log_msg(f"實單失敗 Order FAILED: {err}", "exit")
        except queue.Empty:
            pass

    def _drain_ui_queue(self):
        """Drain COM connection/UI events on the main thread.

        COM callbacks (OnConnection, OnReplyMessage, etc.) fire on background
        threads. Neither Tkinter calls NOR root.after() are safe from those
        threads. The only safe primitive is queue.put_nowait(). This method
        runs on the main thread via root.after() and processes queued events.
        """
        self._process_ui_queue()
        self._link_host_tick()
        self.root.after(100, self._drain_ui_queue)

    def set_status(self, msg, level: str = "info") -> None:
        """Update the bottom status strip, keep a last-20 history deque."""
        if not hasattr(self, "status_var"):
            return
        self.status_var.set(msg)
        ts = _taipei_now().strftime("%H:%M:%S")
        if not hasattr(self, "_status_history"):
            self._status_history = deque(maxlen=20)
        self._status_history.append((ts, level, str(msg)))
        style = STATUS_LEVEL_STYLES.get(level, "StatusStrip.Dim.TLabel")
        label = getattr(self, "_status_msg_label", None)
        if label is not None:
            try:
                label.configure(style=style)
            except tk.TclError:
                pass

    _CONN_LABELS = {
        "off": "未連線 Offline",
        "ok": "已連線 Connected",
        "warn": "連線中 Connecting",
        "err": "斷線 Disconnected",
    }

    def _set_conn_dot(self, state: str) -> None:
        dot = getattr(self, "_conn_dot", None)
        if dot is not None:
            try:
                dot.set_label(self._CONN_LABELS.get(state, self._CONN_LABELS["off"]))
                dot.set_state(state)
            except tk.TclError:
                pass

    def _show_status_history(self) -> None:
        """Click-to-open popover of the last 20 status messages."""
        dlg = tk.Toplevel(self.root)
        dlg.title("狀態紀錄 Status History")
        dlg.transient(self.root)
        apply_window_theme(dlg)
        body = ttk.Frame(dlg, padding=S(14))
        body.pack(fill=tk.BOTH, expand=True)
        ttk.Button(body, text="關閉 Close", command=dlg.destroy).pack(
            side=tk.BOTTOM, anchor="e", pady=S(10, 0))
        log = TagTextLog(body, show_toolbar=False, max_lines=20)
        log.pack(fill=tk.BOTH, expand=True)
        tag_for = {"info": "info", "ok": "entry", "warn": "status", "error": "exit"}
        for ts, level, msg in self._status_history:
            log.append(f"[{ts}] {msg}", tag_for.get(level, "info"))
        place_dialog(dlg, self.root, 620, 360)

    def _build_status_strip(self, parent) -> None:
        """Bottom strip: latest status message + last-20 history button.

        The connection dot lives in the top bar (``_build_top_bar``).

        Win10/11 thick frames report HTBOTTOM / HTBOTTOMRIGHT over the
        outer client pixels. Buttons packed against that edge miss hover
        and start a window drag — the sluggish History / Report Issue /
        Check for Updates targets (issue #139 item 3). Padding clears
        that band; the ghost buttons themselves get a taller hit box.
        """
        strip = ttk.Frame(
            parent, style="StatusStrip.TFrame",
            padding=status_strip_padding(window_resize_insets()))
        strip.pack(side=tk.BOTTOM, fill=tk.X)
        self._status_strip = strip
        # Packed after the strip so the hairline sits *above* it (pack BOTTOM).
        ttk.Separator(parent, orient=tk.HORIZONTAL).pack(side=tk.BOTTOM, fill=tk.X)
        self.status_var = tk.StringVar(value="初始化中 Initializing...")
        self._status_msg_label = ttk.Label(
            strip, textvariable=self.status_var, style="StatusStrip.Dim.TLabel")
        self._status_msg_label.pack(side=tk.LEFT, fill=tk.X, expand=True)
        hit = dict(style="Bar.Ghost.TButton", padding=S(12, 8), cursor="hand2")
        self.btn_update = ttk.Button(
            strip, text="檢查更新 Check for Updates",
            command=self._start_update, **hit)
        self.btn_update.pack(side=tk.RIGHT)
        attach_tooltip(self.btn_update,
                       "請先停止所有機器人\nStop all running bots first")
        self.btn_report = ttk.Button(
            strip, text="回報問題 Report Issue",
            command=self._report_issue, **hit)
        self.btn_report.pack(side=tk.RIGHT)
        ttk.Button(strip, text="紀錄 History",
                   command=self._show_status_history, **hit).pack(side=tk.RIGHT)

    def _oi_wait_must_block(self) -> bool:
        """Headless (or unmapped) roots cannot pump an after() OI poll.

        ``HeadlessBotApp`` calls ``_deploy_live_from`` synchronously and
        inspects the bool + ``_live_runner`` before returning — the
        after-poll chain would return too early. Detect via the policy
        attribute (set before ``BacktestApp.__init__``) or an unmapped
        window; do not import ``headless_app`` (cycle).
        """
        if getattr(self, "policy", None) is not None:
            return True
        try:
            return not bool(self.root.winfo_viewable())
        except tk.TclError:
            return True

    def _wait_oi_snapshot_blocking(self, *, pump=None) -> None:
        """Poll the UI queue for the OI snapshot without spinning Tk."""
        deadline = time.time() + OI_SNAPSHOT_TIMEOUT_S
        while time.time() < deadline:
            self._process_ui_queue()
            if self._account_monitor.oi_snapshot_received:
                break
            if pump is None:
                time.sleep(0.1)
            else:
                pump()

    # ══════════════════════════════════════════════════════════════
    #  CONNECTION MONITORING & RECONNECTION
    # ══════════════════════════════════════════════════════════════

    def _set_quote_connected(self, value: bool, caller: str) -> None:
        """Assign self._quote_connected with a [STATE] debug log line.

        Centralising the mutation makes every transition visible in the
        debug log so a future reconnect-failure post-mortem can see who
        flipped the flag and when.
        """
        old = self._quote_connected
        if old != value:
            _log_debug(
                f"[STATE] _quote_connected: {old!r} -> {value!r} (caller={caller})")
        self._quote_connected = value

    def _quote_machine_phase(self):
        """Link-machine quote phase, or None before adopt."""
        host = getattr(self, "_link_host", None)
        machine = getattr(host, "machine", None) if host is not None else None
        if machine is None:
            return None
        return machine.quote

    def _on_quote_intermediate(self) -> None:
        """Handle Quote (3002). It is not Ready (3003).

        Arm the 15s timer only when the machine's quote is READY: this
        3002 is unexpected on a link we believed was up. A handshake
        3002 while the quote is CONNECTING or DOWN is the #178 attempt
        already in progress; that attempt keeps its own wait and
        ``stuck_limit``. A second 3002 does not re-arm or reset the
        timer. OnSolaceReplyConnection and OnComplete do not cancel
        it. Only Ready (3003) does.

        ``_quote_connected`` left True by an earlier 3003 is not proof
        that this 3002 was followed by 3003. If the timer fires while
        the quote is still READY, the quote is marked down and the
        #178 path runs: 5s settle, then EnterMonitorLONG only when
        IsConnected()==0. No LeaveMonitor, no re-login, no process restart.
        """
        phase = self._quote_machine_phase()
        if phase != LinkPhase.READY:
            _log_debug(
                "[CONN] Quote (3002) while quote is "
                f"{getattr(phase, 'value', phase)} — not arming the Ready "
                "timer; a #178 attempt keeps its own wait")
            return
        if self._quote_ready_timer_id:
            _log_debug(
                "[CONN] Quote (3002) while the Ready timer is already "
                "armed — not re-arming")
            return
        self._quote_intermediate_seen_at = time.time()
        # A new 3002 starts a new deferral window. A stamp left by an
        # earlier episode must not shorten this one.
        self._quote_timeout_deferred_since = 0.0
        _log_debug(
            "[CONN] Quote (3002) on a READY link — waiting up to 15s for "
            "Ready (3003); a stale _quote_connected is not Ready")
        self._quote_ready_timer_id = self.root.after(
            15000, self._on_quote_ready_timeout)

    def _on_quote_ready_timeout(self) -> None:
        """15s after an unexpected 3002 with no 3003.

        Act only if the quote is still READY. A #178 attempt that
        moved the quote to CONNECTING or DOWN keeps its own wait and
        ``stuck_limit``; this timeout does not mark it down and does
        not clear ``_pending_3003`` or the connect-start clock.

        When it does act: log, clear ``_quote_connected``, and start
        the #178 quote-down path (see ``_mark_quote_down_for_recovery``).
        EnterMonitorLONG only when IsConnected()==0. No LeaveMonitor,
        no re-login, no process restart.

        During a closed session the quote is marked down. When
        IsConnected()==0, EnterMonitorLONG runs at
        max(now, next open − ``CLOSED_GAP_ENTER_LEAD``). The minute
        before that open is #157 and is unchanged: EnterMonitorLONG
        waits until the open. When IsConnected() is anything else, no
        SKCOM call is made during the gap. EnterMonitorLONG waits
        until the open. The stuck timer does not run until the next
        open, so the link does not go DEGRADED while the session is
        closed.

        An open session with a subscribed runner stays READY when a
        fresh tick arrived in the last 30s. IsConnected() is not that
        signal. The timer is cleared so a later 3002 can arm it again.
        No fresh tick marks the quote down, and a later tick restores
        READY before stuck_limit. DEGRADED after stuck_limit, with
        still no tick, is the end state for that case.

        An open session with nothing subscribed cannot produce a tick,
        so this timeout does not mark the quote down. The same hold
        covers a closed gap when nothing is subscribed and
        IsConnected() is not 0: no mark-down and no further SKCOM call.
        IsConnected()==0 in that gap still starts the quote-down path.
        EnterMonitorLONG runs at max(now, next open − the closed-gap
        lead). The 3002 stays
        pending until Ready (3003), a disconnect, manual Reconnect, a
        fresh tick, or the next subscription's 15s window.
        """
        self._quote_ready_timer_id = None
        waited = time.time() - (self._quote_intermediate_seen_at or time.time())
        if self._quote_machine_phase() != LinkPhase.READY:
            _log_debug(
                f"[CONN] Ready (3003) timeout after {waited:.1f}s — "
                "quote is no longer READY; leaving the #178 attempt alone"
            )
            return
        if self._quote_timeout_defer_for_deploy():
            return
        if self._quote_timeout_ticks_are_fresh():
            self._resolve_unresolved_3002()
            _log(
                "報價仍跳動 Quote (3002) without Ready (3003) "
                f"after {waited:.0f}s, but ticks are flowing — staying READY"
            )
            return
        if self._quote_timeout_idle_unsubscribed():
            return
        _log(
            "報價未就緒 Quote (3002) seen but Ready (3003) did not arrive "
            f"after {waited:.0f}s — quote marked down "
            "(no re-login, no LeaveMonitor)"
        )
        _log_debug(
            f"[CONN] Ready (3003) timeout after {waited:.1f}s — "
            "stale _quote_connected is not a 3003; starting quote-down"
        )
        self._mark_quote_down_for_recovery(reason="_on_quote_ready_timeout")

    QUOTE_TIMEOUT_DEPLOY_DEFER_S = 5.0
    QUOTE_TIMEOUT_DEPLOY_DEFER_MAX_S = 60.0
    # Closed-gap #267 quote-down. EnterMonitorLONG no earlier than this
    # long before the next open. Not a settings key.
    CLOSED_GAP_ENTER_LEAD = timedelta(minutes=15)

    def _quote_timeout_defer_for_deploy(self) -> bool:
        """Hold the 15s timeout while a deploy has not subscribed ticks.

        Warmup and an IDLE or WARMING_UP runner cannot produce a fresh
        tick, so judging now would clear ``_quote_connected`` and abort
        the deploy. Re-check every 5s. The cap is 60s from the 3002.
        When the runner is RUNNING, arm one full 15s window and then
        use the ordinary fresh-tick rule. No IsConnected read and no
        SKCOM call.
        """
        in_flight = self._quote_timeout_deploy_in_flight()
        first = float(getattr(self, "_quote_timeout_deferred_since", 0.0) or 0.0)
        if in_flight:
            now = time.time()
            if not first:
                first = float(self._quote_intermediate_seen_at or now)
                self._quote_timeout_deferred_since = first
            if now - first < self.QUOTE_TIMEOUT_DEPLOY_DEFER_MAX_S:
                _log_debug(
                    "[CONN] Ready (3003) timeout deferred: deploy in "
                    "progress, ticks not subscribed yet")
                self._quote_ready_timer_id = self.root.after(
                    int(self.QUOTE_TIMEOUT_DEPLOY_DEFER_S * 1000),
                    self._on_quote_ready_timeout)
                return True
            self._quote_timeout_deferred_since = 0.0
            return False
        if first:
            self._quote_timeout_deferred_since = 0.0
            # The 3002 timestamp stays. The 15s window starts now, and
            # a tick counts only when it is after that 3002.
            self._quote_ready_timer_id = self.root.after(
                15000, self._on_quote_ready_timeout)
            return True
        return False

    def _quote_timeout_deploy_in_flight(self) -> bool:
        """True while a deploy has not finished subscribing ticks."""
        runner = getattr(self, "_live_runner", None)
        return (
            bool(getattr(self, "_deploy_pending", False))
            or bool(getattr(self, "_live_warmup_mode", False))
            or (
                runner is not None
                and getattr(runner, "state", None) in (
                    LiveState.IDLE, LiveState.WARMING_UP)
            )
        )

    def _quote_timeout_idle_unsubscribed(self) -> bool:
        """Leave a 3002 pending when nothing is subscribed.

        No RequestTicks means a missing tick proves nothing. Do not
        clear ``_quote_connected``. An open session does not read
        IsConnected(). A closed gap reads it once: 0 still starts the
        quote-down path, and any other reading stays pending with no
        further SKCOM call.
        The 3002 timestamp stays until Ready (3003), a disconnect,
        manual Reconnect, a fresh tick, or the 15s window armed at the
        next subscription. A deploy still in flight is the round-6
        deferral, not this path. A subscribed runner is not this path.
        """
        if self._quote_timeout_deploy_in_flight():
            return False
        runner = getattr(self, "_live_runner", None)
        if runner is not None and getattr(runner, "state", None) == LiveState.RUNNING:
            return False
        if not is_market_open(_taipei_now()) and self._closed_gap_quote_is_down():
            return False
        _log(
            "報價待確認 Quote (3002) without Ready (3003), no subscribed "
            "runner — leaving the quote connected until the next "
            "subscription's 15s window"
        )
        self.set_status("Quote unverified — waiting for ticks", "ok")
        self._set_conn_dot("ok")
        return True

    def _closed_gap_quote_is_down(self) -> bool:
        """True only when a closed-gap IsConnected() read is 0.

        One broker-port read. A probe error is not 0, so the idle hold
        stands and this gap makes no further SKCOM call. Not used in
        an open session.
        """
        host = getattr(self, "_link_host", None)
        machine = getattr(host, "machine", None) if host is not None else None
        port = getattr(machine, "port", None) if machine is not None else None
        if port is None:
            return False
        try:
            return int(port.is_connected()) == 0
        except Exception as exc:
            _log_debug(
                "[CONN] IsConnected probe on an idle closed-gap 3002 failed: "
                f"[{type(exc).__name__}] {exc}"
            )
            return False

    def _resolve_unresolved_3002(self) -> None:
        """A 3003 or a fresh tick has answered the pending 3002."""
        self._quote_intermediate_seen_at = 0.0
        self._quote_timeout_deferred_since = 0.0
        token = getattr(self, "_quote_ready_timer_id", None)
        if not token:
            return
        try:
            self.root.after_cancel(token)
        except Exception:
            pass
        self._quote_ready_timer_id = None

    def _arm_quote_window_from_subscription(self) -> None:
        """Give an unresolved 3002 a full 15s window from this subscribe.

        The 3002 timestamp is kept, so a tick from before it still does
        not count. No IsConnected read and no other SKCOM call.
        """
        seen = float(getattr(self, "_quote_intermediate_seen_at", 0.0) or 0.0)
        if seen <= 0.0:
            return
        if self._quote_machine_phase() != LinkPhase.READY:
            return
        token = self._quote_ready_timer_id
        if token:
            try:
                self.root.after_cancel(token)
            except Exception:
                pass
            self._quote_ready_timer_id = None
        self._quote_timeout_deferred_since = 0.0
        self._quote_ready_timer_id = self.root.after(
            15000, self._on_quote_ready_timeout)
        _log_debug(
            "[CONN] unresolved 3002: 15s fresh-tick window from "
            "tick subscription")

    def _mark_quote_down_for_recovery(self, *, reason: str) -> None:
        """Arm the existing #178 quote-down path. Flags, then one tick.

        Does not call LeaveMonitor, Login, or restart the process.
        Orders are not paused: exits stay ungated. New entries block
        because the quote is no longer READY. Refuses while the quote
        is CONNECTING or DOWN: that is a #178 attempt already in
        progress, and this path must not clear its 3003 wait.

        Closed session, IsConnected()==0: EnterMonitorLONG runs at
        max(now, next open − ``CLOSED_GAP_ENTER_LEAD``). The stuck
        clock still waits until the next open. The minute before the
        open is #157 and is not part of that max: EnterMonitorLONG
        waits until the open, and the gap makes no further SKCOM call
        for any other IsConnected reading, including a probe error.
        Open session: the same 5s settle, then EnterMonitorLONG only
        if IsConnected()==0.
        """
        if self._quote_machine_phase() != LinkPhase.READY:
            _log_debug(
                f"[CONN] quote-down ({reason}) skipped — quote is not READY; "
                "not clearing the in-progress 3003 wait")
            return
        # #178 is about to run (_start_quote on the next tick). The
        # deploy deferral for this 3002 is over.
        self._quote_timeout_deferred_since = 0.0
        self._set_quote_connected(False, reason)
        host = getattr(self, "_link_host", None)
        if host is None:
            _log_debug(
                f"[CONN] quote-down ({reason}) not started — "
                "link machine not adopted")
            return
        now = _taipei_now()
        hold = None
        stuck_until = None
        open_session = is_market_open(now)
        if not open_session:
            nxt = _next_session_open(now)
            stuck_until = nxt
            hold = self._closed_gap_enter_hold(now, nxt)
        host.machine.note_quote_not_ready(
            now,
            enter_not_before=hold,
            release_at=now if open_session else None,
        )
        if stuck_until is not None:
            host.machine.pause_stuck_clock_until(stuck_until)
        if hold is not None and hold > now:
            _log(
                "報價未就緒 Quote not ready during a closed session — "
                "EnterMonitorLONG deferred until "
                f"{hold.strftime('%Y-%m-%d %H:%M')} TPE"
            )
        else:
            _log_debug(
                f"[CONN] quote-down ({reason}) — "
                f"settle {host.machine.config.quote_settle_s:.0f}s then "
                "EnterMonitorLONG only if IsConnected()==0"
            )
        self._link_host_tick(force=True)
        # After the gate. A quote-timeout block is not "waiting for
        # reply reconcile".
        self.set_status("報價未就緒 Quote not ready — waiting for ticks", "warn")
        self._set_conn_dot("warn")

    def _note_fresh_quote_tick(self) -> None:
        """Wall clock of the latest fresh tick. The 3002 timeout reads it.

        Also tells the link machine the market time, so a closed-gap
        hold can tell a tick after the open from one during the gap.
        """
        self._last_fresh_tick_at = time.time()
        host = getattr(self, "_link_host", None)
        machine = getattr(host, "machine", None) if host is not None else None
        note = getattr(machine, "note_fresh_tick", None)
        if note is not None:
            note(_taipei_now())
        # A tick after the 3002, while the quote is still READY, answers
        # that 3002. A tick after the quote was marked down is the
        # restore signal instead, and must not clear the machine hold.
        if (
            self._quote_machine_phase() == LinkPhase.READY
            and float(getattr(self, "_quote_intermediate_seen_at", 0.0) or 0.0) > 0.0
            and self._quote_timeout_ticks_are_fresh()
        ):
            self._resolve_unresolved_3002()

    # A tick newer than this is the only open-session proof the quote
    # is alive. Same wall clock the tick watchdog stores in
    # ``last_tick_time``; only a fresh tick writes it.
    FRESH_TICK_LIVENESS_S = 30.0

    def _quote_timeout_ticks_are_fresh(self) -> bool:
        """True when an open session has had a fresh tick in the last 30s.

        ``_last_fresh_tick_at`` is that tick's wall clock. IsConnected()
        is not a liveness signal: it can read 1 while the quote is dead.
        A closed session never counts, because no live tick can arrive.
        """
        if not is_market_open(_taipei_now()):
            return False
        tick_at = float(getattr(self, "_last_fresh_tick_at", 0.0) or 0.0)
        if tick_at <= 0.0:
            return False
        # A tick from before this 3002 is not evidence the quote
        # survived the missing 3003. A tick at the 3002 instant counts.
        seen = float(getattr(self, "_quote_intermediate_seen_at", 0.0) or 0.0)
        if seen and tick_at < seen:
            return False
        return (time.time() - tick_at) <= self.FRESH_TICK_LIVENESS_S

    def _closed_gap_enter_hold(self, now, nxt):
        """When EnterMonitorLONG may run during a closed session.

        IsConnected()==0 returns max(now, ``nxt`` − ``CLOSED_GAP_ENTER_LEAD``).
        The minute before the open is #157 and is not folded into that
        max: it still returns ``nxt``. Any other reading, including a
        probe error, waits for the open and the gap makes no further
        SKCOM call. ``nxt`` None returns None. The read is the broker port.
        """
        if nxt is None:
            return None
        if (nxt - now) <= timedelta(minutes=1):
            return nxt
        host = getattr(self, "_link_host", None)
        machine = getattr(host, "machine", None) if host is not None else None
        port = getattr(machine, "port", None) if machine is not None else None
        if port is None:
            return nxt
        try:
            state = int(port.is_connected())
        except Exception as exc:
            _log_debug(
                "[CONN] IsConnected probe on closed-gap quote-down failed: "
                f"[{type(exc).__name__}] {exc}"
            )
            return nxt
        if state == 0:
            return max(now, nxt - self.CLOSED_GAP_ENTER_LEAD)
        return nxt

    def _quote_down_if_resubscribe_disconnected(self, code) -> None:
        """Q4: RequestTicks==0 and IsConnected()==0 starts #178 now.

        The warn ladder would wait about 120s and then a second bad
        read (~150s) before treating the quote as down. A quote that is
        already disconnected at the session open does not need that
        wait. Any other IsConnected value keeps the ladder.
        """
        if code != 0:
            return
        host = getattr(self, "_link_host", None)
        if host is None:
            return
        try:
            state = int(host.machine.port.is_connected())
        except Exception as exc:
            _log_debug(
                "[WATCHDOG] IsConnected probe after session resubscribe "
                f"failed: [{type(exc).__name__}] {exc}")
            return
        if state != 0:
            return
        if host.machine.quote != LinkPhase.READY:
            _log_debug(
                "[WATCHDOG] session resubscribe RequestTicks=0 and "
                f"IsConnected()={state} — quote is {host.machine.quote.value}; "
                "not restarting an in-progress attempt")
            return
        _log(
            "[WATCHDOG] session resubscribe RequestTicks=0 and "
            "IsConnected()=0 — starting quote-down now "
            "(not waiting for the 120s warn)"
        )
        self._mark_quote_down_for_recovery(reason="session_resubscribe")

    def _cancel_quote_ready_timer(self, reason: str) -> None:
        """Drop a pending 3002, and cancel its timer when one is armed.

        Ready (3003), a disconnect (3021/3033), and manual Reconnect
        all answer the 3002. An idle hold has no timer, so the stamps
        are cleared even when ``_quote_ready_timer_id`` is None.
        """
        if self._quote_ready_timer_id:
            try:
                self.root.after_cancel(self._quote_ready_timer_id)
            except Exception:
                pass
            _log_debug(f"[CONN] Quote→Ready timer cancelled (reason={reason})")
            self._quote_ready_timer_id = None
        self._quote_intermediate_seen_at = 0.0
        self._quote_timeout_deferred_since = 0.0

    def _on_disconnected(self, *, from_event: bool = False):
        """Handle connection loss: pause the feed. The link machine reconnects.

        ``from_event`` is an OnConnection 3021/3033 that was already queued.
        The watchdog path is not, so it flags a quote-down for the machine.
        Neither path calls LeaveMonitor or LoginSetQuote.

        A 3002 timeout clears ``_quote_connected`` without this cleanup.
        A later 3021/3033 must still pause the tick feed, update status,
        and tell the connection monitor. The latch, not the flag, is
        what suppresses a second pass.
        """
        already_down = not self._quote_connected
        self._cancel_quote_ready_timer("disconnected")
        self._set_quote_connected(False, "_on_disconnected")
        if already_down and getattr(self, "_disconnect_cleanup_done", False):
            _log_debug(
                "[STATE] _on_disconnected called but cleanup already ran — "
                "skipping (already handling disconnect)")
            return
        self._disconnect_cleanup_done = True
        self.set_status("斷線 Disconnected", "error")
        self._set_conn_dot("err")
        self.login_status_var.set("斷線 Disconnected")
        # The process-start login stays. A second Login button press would
        # call LoginSetQuote again. Reconnect is the machine's button.
        if getattr(self, "_link_host", None) is None:
            self.btn_login.config(state=tk.NORMAL)
        else:
            self.btn_login.config(state=tk.DISABLED)
            if not from_event:
                self._link_host.note_connection(
                    KIND_CONN_ERROR, 0, _taipei_now())
        self.btn_reconnect.config(state=tk.NORMAL)
        _log("斷線 Connection lost")

        # Pause live tick feed (keep runner state intact)
        if self._live_runner and self._live_tick_active:
            self._live_tick_active = False
            self._live_log_msg("斷線 Connection lost — pausing tick feed", "status")

        # Start auto-reconnect
        self._conn_monitor.on_disconnected()
        _log_debug(
            f"[STATE] ConnectionMonitor: is_active=True, attempt=0 "
            f"(caller=_on_disconnected)")
        self._schedule_reconnect()

    def _manual_reconnect(self):
        """Manual Reconnect button. Calls the machine, then one tick.

        While the machine is not DEGRADED, ``manual_reconnect`` is the
        no-op the machine already defines (no second teardown). There is
        no LeaveMonitor and no LoginSetQuote on this path.
        """
        if self._reconnect_timer_id:
            self.root.after_cancel(self._reconnect_timer_id)
            self._reconnect_timer_id = None
        self._cancel_quote_ready_timer("manual_reconnect")

        self.btn_reconnect.config(state=tk.DISABLED)
        action = self._conn_monitor.on_manual_reconnect()
        self.set_status(action.message, "warn")
        self._set_conn_dot("warn")
        self.login_status_var.set("重連中 Reconnecting...")
        _log("手動重連 Manual reconnect — link machine")
        _log_debug(
            "[STATE] ConnectionMonitor: is_active=True, attempt=0 "
            "(caller=_manual_reconnect)")
        host = getattr(self, "_link_host", None)
        if host is None:
            _log("手動重連 Manual reconnect: link machine not adopted yet")
            self.btn_reconnect.config(state=tk.NORMAL)
            return
        try:
            alerts = host.manual_reconnect(_taipei_now())
        except Exception as e:
            _log(f"[RECONNECT] manual reconnect raised: [{type(e).__name__}] {e}")
            alerts = []
        self._apply_link_gate()
        for alert in alerts:
            # A duplicate 3003 while READY is logged on the tick path
            # and is not an operator alert. Do not warn or Discord it.
            if str(alert).startswith("3003 ignored"):
                _log(str(alert))
                continue
            self._on_link_alert(alert)
        self._publish_link_heartbeat()
        self.btn_reconnect.config(state=tk.NORMAL)

    def _schedule_reconnect(self):
        """Schedule the next reconnection attempt via ConnectionMonitor."""
        action = self._conn_monitor.schedule_next(
            has_live_runner=bool(self._live_runner),
            market_open=is_market_open(),
            secs_until_open=seconds_until_market_open(),
        )
        self._execute_reconnect_action(action)

    def _execute_reconnect_action(self, action):
        """Thin dispatcher: execute a ReconnectAction from ConnectionMonitor."""
        self.set_status(action.message, "warn")
        _log(action.message)

        if action.type == "give_up":
            self.btn_reconnect.config(state=tk.NORMAL)
            if self._live_runner:
                self._live_log_msg(action.message, "status")
            return

        if action.type in ("defer_to_market", "attempt", "rest_cycle"):
            if action.type in ("defer_to_market", "rest_cycle"):
                self.btn_reconnect.config(state=tk.NORMAL)
            if self._live_runner:
                self._live_log_msg(action.message, "status")
            self._reconnect_timer_id = self.root.after(
                action.delay_seconds * 1000, self._attempt_reconnect)
            return

    def _attempt_reconnect(self):
        """One link-machine tick, scheduled by ConnectionMonitor for UI backoff.

        The steady pump is ``_drain_ui_queue``. This method does not call
        the broker. Process-start login stays in ``_do_login``.
        """
        self._reconnect_timer_id = None
        host = getattr(self, "_link_host", None)
        if host is None:
            _log_debug(
                "[RECONNECT] tick skipped — link machine not adopted "
                "(process-start login has not completed)")
            return
        _log_debug("[RECONNECT] link machine tick")
        self._link_host_tick(force=True)

    def _sk_libs(self):
        return skC, skQ, skR, skO

    def _link_credentials(self) -> tuple[str, str]:
        return (
            self.login_user_var.get().strip(),
            self.login_pass_var.get().strip(),
        )

    def _adopt_link_machine(self) -> None:
        """One machine per process, after a successful ``_do_login``.

        See ``adopt_after_process_login``. A second call is a no-op.
        Flags that arrived before the machine existed are applied now.
        """
        if getattr(self, "_link_host", None) is not None:
            return
        user_id = self.login_user_var.get().strip()
        self._link_host = adopt_after_process_login(
            ComBrokerPort(
                call=call_com,
                libs=self._sk_libs,
                credentials=self._link_credentials,
                on_subscribe=self._on_reconnected,
                on_reconcile=self._on_machine_reconcile,
                on_release=self._on_machine_release_orders,
                before_call=_log_reconnect_call,
            ),
            now=_taipei_now(),
            user_id=user_id,
        )
        _log_debug(
            "[RECONNECT] link machine adopted after process-start login "
            "(one per app process; start() not called)")
        pending = list(getattr(self, "_link_flags_pending", []) or [])
        self._link_flags_pending = []
        for item in pending:
            self._dispatch_link_flag(item)

    def _apply_link_flag(self, data) -> None:
        """Main thread. Queues a machine flag. No broker call."""
        if getattr(self, "_link_host", None) is None:
            self._link_flags_pending.append(data)
            return
        self._dispatch_link_flag(data)

    def _dispatch_link_flag(self, data) -> None:
        host = self._link_host
        if host is None:
            return
        now = _taipei_now()
        name = data[0] if data else ""
        if name == "connection":
            _name, kind, code = data
            host.note_connection(int(kind), int(code), now)
            if int(kind) == KIND_READY and int(code) == 0:
                self._poll_reply_link("3003")
        elif name == "reply_disconnect":
            host.note_reply_disconnect(now)
        elif name == "complete":
            host.note_complete(now)

    def _hold_quote_down_across_close(self, now) -> None:
        """Do not let a *timeout* quote-down DEGRADE across a close.

        Only ``note_quote_not_ready`` sets the hold flag. A 3021, 3033,
        watchdog drop, or manual Reconnect clears it and reconnects
        in the gap. The stuck clock stays paused until the next open.
        Outside the last minute, an EnterMonitorLONG hold already
        earlier than the open stays there. Inside the last minute the
        hold is the open. That minute is #157 and is not changed.
        """
        if is_market_open(now):
            return
        host = getattr(self, "_link_host", None)
        if host is None:
            return
        machine = host.machine
        if not machine._quote_timeout_hold:
            return
        nxt = _next_session_open(now)
        if nxt is None:
            return
        machine.pause_stuck_clock_until(nxt)
        # #157, unchanged: inside the last minute, hold until the open.
        if (nxt - now) <= timedelta(minutes=1):
            machine.hold_quote_enter_until(nxt)
            return
        current = machine._quote_enter_not_before
        # Outside that minute, a lead earlier than the open stays.
        # hold_quote_enter_until(nxt) would push it out to the open.
        if current is not None and current < nxt:
            return
        if current is not None:
            machine.hold_quote_enter_until(nxt)

    def _link_host_tick(self, *, force: bool = False) -> None:
        host = getattr(self, "_link_host", None)
        if host is None:
            return
        now = _taipei_now()
        self._hold_quote_down_across_close(now)
        try:
            alerts = host.tick(now) if force else host.maybe_tick(now)
        except Exception as e:
            _log(f"[RECONNECT] link machine tick raised: "
                 f"[{type(e).__name__}] {e}")
            return
        self._apply_link_gate()
        for alert in alerts:
            text = str(alert)
            if text.startswith("READY:"):
                self._set_quote_connected(True, "hold_release")
                # Same as the UI Ready (3003) path: a later 3021 must
                # still pause the feed. The latch, not the flag, is
                # what suppresses that cleanup.
                self._disconnect_cleanup_done = False
                self._resolve_unresolved_3002()
                self._repaint_after_quote_restore()
                _log(f"[RECONNECT] {text}")
                continue
            if text.startswith("3003 ignored"):
                _log(text)
                continue
            self._on_link_alert(alert)
        if alerts or force:
            self._publish_link_heartbeat()
        self._maybe_quote_stuck_resubscribe()

    def _maybe_quote_stuck_resubscribe(self) -> None:
        """One recovery attempt per open session while quote-stuck.

        The decision fires once. ``_resubscribe_ticks`` may still retry
        RequestTicks when the return code is >= 3000. LeaveMonitor,
        EnterMonitor, login, and logout are not called.
        The link machine stays DEGRADED until a live tick or a manual
        Reconnect. A closed session, including a holiday or a closures
        file date, does not consume the session key.
        """
        host = getattr(self, "_link_host", None)
        recovery = getattr(self, "_quote_stuck", None)
        if host is None or recovery is None:
            return
        machine = host.machine
        decision = recovery.consider(
            degraded=machine.degraded,
            reason=machine.degraded_reason,
            quote_state=machine.last_quote_is_connected,
            now=_taipei_now(),
        )
        if decision != "resubscribe":
            return
        _log(
            f"[QUOTE-STUCK] one resubscribe for {recovery.attempted_key} "
            f"(IsConnected={machine.last_quote_is_connected}); no reconnect"
        )
        if not getattr(self, "_live_runner", None):
            _log("[QUOTE-STUCK] resubscribe not sent — no live runner; "
                 "staying DEGRADED")
            return
        self._resubscribe_ticks()
        _log("[QUOTE-STUCK] RequestTicks sent; waiting for ticks")

    def _clear_quote_stuck_if_ticks_resumed(self) -> None:
        """A live tick after the one-shot. Clears stuck DEGRADED only.

        Also clears ``_disconnect_cleanup_done``, matching Ready (3003)
        and hold-release recovery, so a later 3021 still cleans up.
        """
        recovery = getattr(self, "_quote_stuck", None)
        if recovery is None or not recovery.on_live_tick():
            return
        host = getattr(self, "_link_host", None)
        if host is None:
            _log("[QUOTE-STUCK] ticks resumed; link machine absent; "
                 "staying DEGRADED")
            return
        alert = host.machine.clear_stuck_after_ticks()
        if not alert:
            _log("[QUOTE-STUCK] ticks resumed; DEGRADED already clear")
            return
        # Tick recovery has no 3003. The timeout cleared this flag, and
        # a later deploy in this process treats False as not connected.
        # Clear the disconnect latch too, the same way Ready (3003) does,
        # so a later 3021 still pauses the feed.
        self._set_quote_connected(True, "_clear_quote_stuck_if_ticks_resumed")
        self._disconnect_cleanup_done = False
        _log(f"[RECONNECT] {alert}")
        self._repaint_after_quote_restore()
        self._publish_link_heartbeat()

    def _repaint_after_quote_restore(self) -> None:
        """Paint Connected, unless the gate still has a real block.

        The quote-timeout latch is dropped first so a reply-reconcile
        or equity hold can speak for itself. A quote that is merely
        waiting for ticks is not that reason.
        """
        self._link_gate_latched = False
        self._apply_link_gate()
        if getattr(self, "_link_gate_latched", False):
            return
        host = getattr(self, "_link_host", None)
        if host is not None and host.machine.degraded:
            return
        self.set_status("已連線 Connected", "ok")
        self._set_conn_dot("ok")

    def _apply_link_gate(self) -> None:
        host = getattr(self, "_link_host", None)
        guard = getattr(self, "_trading_guard", None)
        if host is None or guard is None:
            return
        blocked = self._account_query_blocked()
        was_blocked = bool(getattr(self, "_equity_query_was_blocked", False))
        self._equity_query_was_blocked = blocked
        if blocked:
            # Rights go stale while the periodic poll is held. Entries
            # stay shut until a fresh equity read follows the release.
            fresh = not getattr(self, "_equity_refresh_owed", False)
            self._equity_refresh_owed = True
            self._equity_refresh_sent = False
            self._equity_refresh_held_alerted = False
            self._equity_refresh_retry_at = None
            if fresh:
                self._equity_hold_since = time.monotonic()
        elif was_blocked and getattr(self, "_equity_refresh_owed", False):
            # The outage may already be longer than the 90s bound.
            # Start that bound when a rights query can actually go out.
            self._equity_hold_since = time.monotonic()
        if (
            not blocked
            and getattr(self, "_equity_refresh_owed", False)
            and host.entries_allowed()
        ):
            if getattr(self, "_trading_mode", "paper") not in ("semi_auto", "auto"):
                self._release_equity_entry_hold()
                self._equity_refresh_held_alerted = False
                self._equity_refresh_retry_at = None
            else:
                self._refresh_equity_before_entries()
        allowed = (
            host.entries_allowed()
            and not getattr(self, "_equity_refresh_owed", False)
        )
        guard.link_entries_blocked = not allowed
        if allowed:
            if getattr(self, "_link_gate_latched", False):
                self._link_gate_latched = False
                self.set_status("已連線 Connected — entries open", "ok")
                self._set_conn_dot("ok")
            return
        if host.machine.degraded:
            return
        if not getattr(self, "_link_gate_latched", False):
            self._link_gate_latched = True
            self.set_status(
                "進場暫停 Entries blocked until reply reconcile", "warn")
            self._set_conn_dot("warn")

    def _on_link_alert(self, alert: str) -> None:
        _log(f"[RECONNECT] {alert}")
        level = "error" if str(alert).startswith("DEGRADED") else "warn"
        self.set_status(alert, level)
        if str(alert).startswith("DEGRADED"):
            self._set_conn_dot("err")
            if hasattr(self, "login_status_var"):
                self.login_status_var.set("降級 DEGRADED — 手動重連")
            if hasattr(self, "btn_reconnect"):
                self.btn_reconnect.config(state=tk.NORMAL)
            timer = getattr(self, "_reconnect_timer_id", None)
            if timer is not None:
                try:
                    self.root.after_cancel(timer)
                except Exception:
                    pass
                self._reconnect_timer_id = None
        if _discord is not None and _discord.enabled:
            try:
                _discord.notify(f"⚠️ {alert}", priority=True)
            except Exception as e:
                _log(f"[RECONNECT] discord alert failed: [{type(e).__name__}] {e}")

    def _on_machine_reconcile(self) -> None:
        """Refresh open interest. The machine clears the gate in this tick.

        The OnOpenInterest callback is async. The entry gate follows the
        machine (OnComplete + this call), not that later callback.
        A reconnect also re-reads the order certificate: 群益's daily
        reset can drop the in-process verify (issue #486). This does
        not call ``SKOrderLib_Initialize``.
        """
        self._cert_1038_retried = False
        self._cert_1038_reverified = False
        if not _com_available or skO is None:
            return
        user_id = self.login_user_var.get().strip()
        account = getattr(self, "_futures_account", "") or ""
        verify = getattr(self, "_verify_order_cert", None)
        if user_id and callable(verify):
            try:
                verify("reconnect", user_id)
            except Exception as e:
                try:
                    from src.utils.log_redact import scrub_ids
                    safe = scrub_ids(str(e))
                except Exception:
                    safe = type(e).__name__
                _log(f"[RECONNECT] ReadCertByID raised: [{type(e).__name__}] {safe}")
        if not user_id or not account:
            _log_debug("[RECONNECT] reconcile skipped — no futures account yet")
            return
        try:
            # A new query, same as the account refresh. The generation
            # moves forward so this reply cannot complete a later deploy.
            self._account_monitor.begin_oi_query()
            code = _broker.get_open_interest(user_id, account, 1)
            _maybe_note_sk_return(self, "GetOpenInterestGW", code)
        except Exception as e:
            _log(f"[RECONNECT] reconcile raised: [{type(e).__name__}] {e}")

    def _on_machine_release_orders(self) -> None:
        _log_debug("[RECONNECT] orders released after OnComplete reconcile")

    def _publish_loss_heartbeat(self) -> None:
        """Copy the loss guard onto the next heartbeat write.

        ``loss_paused`` / ``loss_net`` / ``loss_limit`` sit beside the
        link snapshot. They do not rename ``orders_paused`` or
        ``entries_allowed``.
        """
        from src.live.main_heartbeat import set_loss_state
        guard = getattr(self, "_trading_guard", None)
        if guard is None:
            set_loss_state(None)
            return
        try:
            net = int(getattr(guard, "_last_net_pnl", 0))
        except (TypeError, ValueError):
            net = 0
        try:
            limit = int(getattr(guard, "daily_loss_limit", 0))
        except (TypeError, ValueError):
            limit = 0
        state = {
            "loss_paused": bool(getattr(guard, "paused", False)),
            "loss_net": net,
            "loss_limit": limit,
        }
        view = getattr(self, "_loss_view", None)
        if view is not None:
            try:
                state["loss_net"] = int(view.loss_today)
                state["loss_account_net"] = int(view.account_net)
            except (TypeError, ValueError):
                pass
            state["loss_day"] = str(getattr(view, "day_key", "") or "")
            state["loss_basis"] = str(getattr(view, "basis", "") or "")
        set_loss_state(state)

    def _publish_link_heartbeat(self) -> None:
        try:
            self._publish_loss_heartbeat()
        except Exception as e:
            _log_debug(
                f"[HEARTBEAT] loss snapshot skipped: [{type(e).__name__}] {e}")
        host = getattr(self, "_link_host", None)
        if host is None:
            return
        from src.live.main_heartbeat import set_link_state
        try:
            snap = host.snapshot()
            mode = getattr(self, "_trading_mode", "paper") or "paper"
            snap["mode"] = "REAL" if mode in ("auto", "semi_auto") else "paper"
            runner = getattr(self, "_live_runner", None)
            broker = getattr(runner, "broker", None) if runner is not None else None
            try:
                size = int(getattr(broker, "position_size", 0) or 0)
            except (TypeError, ValueError):
                size = 0
            snap["position_open"] = size > 0
            snap["auth_expired"] = bool(getattr(self, "_auth_expired", False))
            snap["auth_expired_code"] = getattr(self, "_auth_expired_code", None)
            set_link_state(snap)
        except Exception as e:
            _log_debug(
                f"[RECONNECT] link heartbeat skipped: [{type(e).__name__}] {e}")

    def _cancel_reply_poll(self) -> None:
        """Stop the reply poll and its backoff timer.

        Window close and headless teardown both call ``_shutdown_link``.
        Capital API 2.13.57 has no LogOut; this is the logout path.
        A timer that already fired must not schedule another.
        """
        for name in ("_reply_poll_token", "_reply_backoff_token"):
            token = getattr(self, name, None)
            if token is None:
                continue
            try:
                self.root.after_cancel(token)
            except Exception:
                pass
            setattr(self, name, None)
        poller = getattr(self, "_reply_poller", None)
        if poller is not None:
            try:
                poller.stop()
            except Exception:
                pass
        watch = getattr(self, "_reply_watch", None)
        if watch is not None:
            try:
                watch.note_reply("shutdown")
            except Exception:
                pass

    def _shutdown_link(self) -> None:
        """User shutdown. The only LeaveMonitor the live host asks for.

        Then arm the exit dump and release COM. ``_stop_live`` does not
        call this: a GUI Stop Bot keeps the process and its COM alive.
        The exit marker names ``_exit_marker_dir`` (the last deploy).
        Unset means this process never deployed, so nothing is written.
        """
        try:
            from src.live.leftover_sweep import write_exiting_marker
            write_exiting_marker(getattr(self, "_exit_marker_dir", None))
        except Exception:
            pass
        self._cancel_reply_poll()
        host = getattr(self, "_link_host", None)
        if host is not None:
            try:
                host.shutdown(_taipei_now())
            except Exception as e:
                _safe_log(
                    f"[RECONNECT] shutdown raised: [{type(e).__name__}] {e}")
            self._link_host = None
        # LeaveMonitor (or the skip) has returned. Arm while the
        # apartment is still alive, then Unadvise, then drop the refs.
        try:
            arm_process_exit_diagnostics()
            release_com_connections()
        except Exception as e:
            _safe_log(f"[HEADLESS] COM release failed: [{type(e).__name__}] {e}")

    def _on_reconnected(self):
        """Resubscribe after the machine has seen quote READY (3003).

        Called from ``ComBrokerPort.subscribe_quotes`` only. The 3003 UI
        branch updates buttons and does not subscribe by itself.
        """
        self._conn_monitor.on_connected()
        _log_debug(
            "[STATE] ConnectionMonitor: is_active=False, attempt=0 "
            "(caller=_on_reconnected)")
        # A successful Ready resets the Bug C warn ladder — any earlier
        # transient IsConnected!=1 reads are irrelevant once we're back up.
        self._warn_disconnect_count = 0
        if self._reconnect_timer_id:
            self.root.after_cancel(self._reconnect_timer_id)
            self._reconnect_timer_id = None

        if self._live_runner and self._live_runner.state == LiveState.RUNNING:
            self._live_log_msg("已重連 Reconnected — resubscribing ticks", "status")
            _log("已重連 Reconnected — resubscribing ticks for live bot")
            # Reload commodity data before resubscribing — required after fresh login
            # (without this, RequestTicks succeeds but no ticks arrive)
            if _com_available and skQ:
                try:
                    for mkt in (2, 7, 9):
                        _broker.request_stock_list(mkt)
                except Exception as e:
                    _log(f"商品資料重載失敗 Commodity reload failed: {e}")
            self._resubscribe_ticks()

    def _resubscribe_ticks(self, _retry: int = 0):
        """Re-subscribe to tick feed after reconnection.

        Returns the RequestTicks code, or None when the call was not
        made. Callers that only need the subscription ignore it. The
        session-open watchdog uses 0 plus IsConnected()==0 to start
        the #178 quote-down path immediately.
        """
        if not self._live_runner:
            return None
        # Use the stored COM tick symbol (e.g. TX00 for MTX00/TMF00)
        com_symbol = getattr(self, '_live_tick_com_symbol', self._live_runner.symbol)

        # Reset history tracking so the history→live transition fires again
        # and suppress_strategy gets re-enabled then cleared properly.
        self._live_history_done = False
        self._live_tick_count = 0
        self._live_history_tick_count = 0
        self._live_stale_drops = 0
        self._live_runner.suppress_strategy = True
        # Issue #79: reconnect re-enters the history-replay window — ignore
        # mode overrides until the history→live transition clears the flag.
        self._live_runner._is_reloading = True
        # Issue #78: the replay burst can carry ticks/bars whose timestamps go
        # backwards relative to what we already processed. Reset the
        # out-of-order guards so the first tick/bar after the gap is accepted,
        # then let the monotonicity checks drop the stale remainder of the burst.
        #
        # Issue #98: only clear the dedup set when the BarBuilder actually
        # held a partial bar that was force-finalized into a truncated bar.
        # Without a held bar (session gap, double-resubscribe), the last
        # dedup entry is a GOOD bar — popping it causes duplicate CSV rows.
        bar_was_truncated = (self._live_bar_builder is not None
                             and self._live_bar_builder.current_bar is not None)
        if self._live_bar_builder is not None:
            self._live_bar_builder.reset_stale_tracking()
        self._live_runner.reset_bar_monotonicity(
            bar_was_truncated=bar_was_truncated)
        # Track when this RequestTicks fired so we can log latency to first tick
        # (and detect zombie subscriptions where no tick arrives).
        self._ticks_requested_at = time.time()
        self._first_tick_after_request_logged = False

        try:
            result = _broker.request_ticks(0, com_symbol)
            code = result[0] if isinstance(result, (list, tuple)) else result
            _log_debug(
                f"[TICKS] RequestTicks({com_symbol}) returned {code} — "
                f"subscription sent (retry={_retry})")
            if code != 0 and code >= 3000:
                msg = _return_code_text(code)
                self._live_log_msg(f"重新訂閱失敗 Resubscribe failed: {msg}", "status")
                _log_debug(
                    f"[TICKS] RequestTicks FAILED: code={code} msg={msg}")
                retry_action = self._conn_monitor.should_retry_resubscribe(_retry)
                if retry_action:
                    self._live_log_msg(retry_action.message, "status")
                    next_retry = _retry + 1
                    self.root.after(retry_action.delay_seconds * 1000,
                                   lambda r=next_retry: self._resubscribe_ticks(r))
                return code

            self._live_tick_active = True
            # Record the resubscribe attempt (not a real tick). on_tick()
            # must NOT be called here — it would reset last_tick_time and
            # prevent the watchdog from ever escalating to reconnect when
            # the quote session is zombie (RequestTicks succeeds but no
            # ticks ever arrive). Only set_grace so we don't warn during
            # the startup window after resubscribe.
            self._tick_watchdog.on_resubscribe()
            self._tick_watchdog.set_grace(30)
            orig = getattr(self, '_live_tick_symbol', com_symbol)
            label = f"{com_symbol} (for {orig})" if orig and orig != com_symbol else com_symbol
            self._live_log_msg(f"已重新訂閱 Tick resubscription active for {label}", "status")
            # Restart tick drain if not already running
            self._drain_tick_queue()
            return code
        except Exception as e:
            self._live_log_msg(f"重新訂閱異常 Resubscribe error: {e}", "status")
            _log_debug(
                f"[TICKS] RequestTicks raised: [{type(e).__name__}] {e}")
            return None

    # ══════════════════════════════════════════════════════════════
    #  UI BUILD
    # ══════════════════════════════════════════════════════════════

    def _build_ui(self):
        # Status strip packs BOTTOM and the context bar TOP first, so the
        # paned workbench fills whatever is left.
        self._build_status_strip(self.root)
        self._build_top_bar(self.root)

        # Main horizontal split
        paned = ttk.PanedWindow(self.root, orient=tk.HORIZONTAL)
        paned.pack(fill=tk.BOTH, expand=True, padx=S(14), pady=S(12, 10))

        # Left: Chat panel
        left = ttk.Frame(paned)
        paned.add(left, weight=2)
        self._build_chat_panel(left)

        # Right: Control panel + results notebook
        right = ttk.Frame(paned)
        paned.add(right, weight=3)
        self._build_control_panel(right)
        self._build_results_notebook(right)

        self._last_result = None
        self._last_review_metrics: dict | None = None  # {pf, dd_pct} from previous AI Review
        self._last_bars: list[Bar] = []
        self._raw_bars: list[Bar] = []  # unfiltered bars from any source, for re-running
        self._raw_bars_key: tuple = ()  # (symbol, kline_type, kline_minute) of stored raw bars
        self._data_source: str = ""  # tracks where data came from for report
        self._pending_api_fetch: bool = False  # triggers fetch after login completes
        # When set, the API chunk-fetch loop calls this (with success bool)
        # at its terminus INSTEAD of running a backtest — lets the
        # evolution pipeline borrow the fetch machinery for validation data.
        self._evo_fetch_cb = None  # Callable[[bool], None] | None
        self._evo_fetch_timer_id = None
        # Generation of the in-flight evolution fetch. Expiry bumps it;
        # a completion still carrying the old value is ignored.
        self._evo_fetch_token = 0
        self._evo_fetch_req_token = None
        # Set for the rest of the process when an evolution fetch times
        # out. Later evolution fetches fail closed. A manual fetch does
        # not take that path.
        self._evo_fetch_poisoned = False
        # (ISO year, week) of the last weekly auto-evolution run — the 30s
        # poll fires the post-close pipeline exactly once per week.
        self._weekly_evo_done: str | None = None  # TPE ISO week key

        # Live trading state
        self._live_chart: LiveChart | None = None
        self._live_runner: LiveRunner | None = None
        self._regime_manager = None  # regime shadow mode (Phase 1)
        # Real trading state
        self._trading_mode: str = "paper"  # "paper" or "semi_auto"
        self._futures_account: str = ""  # full account for order submission
        self._order_confirm_dlg = None  # active confirmation dialog
        self._order_confirm_timer_id = None  # countdown timer
        self._trading_guard = TradingGuard()  # safety checks for real orders
        # SKOrderLib auth-expiry latch (#483). In-memory only until a
        # restart is refused; persisting a halt first would boot the
        # replacement child halted.
        self._auth_expired = False
        self._auth_expired_code = None
        self._auth_expired_source = ""
        self._auth_expired_at = 0.0
        self._auth_expired_alerted = False
        self._auth_expired_halted = False
        self._auth_expired_halt_alerted = False
        # One reactive ReadCertByID per reconnect episode (#486).
        self._cert_1038_retried = False
        self._cert_1038_reverified = False
        self._last_cert_code = None
        # Reconnection state
        self._conn_monitor = ConnectionMonitor()
        self._reconnect_timer_id = None
        # One link machine per app process. None until _do_login succeeds.
        self._link_host = None
        self._link_flags_pending: list = []
        self._link_gate_latched = False
        # Bug A: timer that fires if Ready (3003) doesn't arrive after Quote (3002)
        self._quote_ready_timer_id = None
        self._quote_intermediate_seen_at: float = 0.0
        self._quote_timeout_deferred_since: float = 0.0
        # Wall clock of the latest fresh tick. The 15s 3002 timeout
        # stays READY when this is at or after the 3002 and IsConnected
        # is 1. Stale replay does not update it.
        self._last_fresh_tick_at: float = 0.0
        # Bug C: consecutive IsConnected()!=1 readings from the watchdog "warn"
        # path. Two in a row (30s apart) before we force a disconnect — one
        # transient bad read shouldn't bypass the resubscribe → reconnect ladder.
        self._warn_disconnect_count = 0
        # Track whether the first tick after the latest RequestTicks has
        # arrived — used to log resubscribe latency / zombie subscriptions.
        self._ticks_requested_at: float = 0.0
        self._first_tick_after_request_logged: bool = False
        self._tick_watchdog = TickWatchdog()  # tick health monitoring
        # One recovery attempt per session while quote-stuck DEGRADED.
        # _resubscribe_ticks may retry a >=3000 code on its own.
        # The key lives here for the process; a restart may try again.
        self._quote_stuck = QuoteStuckRecovery()
        self._live_poll_id = None  # root.after() id for cancellation
        self._last_status_poll_wall: float = 0.0  # freeze/wake detection (issue #98)
        self._live_warmup_mode: bool = False
        self._live_warmup_data: list[str] = []
        self._warmup_timeout_id = None
        self._live_polling: bool = False
        self._live_poll_data: list[str] = []
        # Tick-based live data feed
        self._live_tick_active: bool = False
        self._live_bar_builder: BarBuilder | None = None
        self._live_tick_symbol: str = ""
        self._live_tick_com_symbol: str = ""
        self._live_last_tick_price: int = 0
        # Timestamp (naive Taipei) of the tick behind _live_last_tick_price, so
        # select_freshest_price can reject a stale-but-nonzero tick after a
        # silent feed stall (issue #61 follow-up).
        self._live_last_tick_dt: datetime | None = None
        self._last_real_order_side: int | None = None  # 0=BUY, 1=SELL, None=unknown
        # Real position tracking and safety checks live in self._trading_guard
        # Real account data from API
        self._account_monitor = AccountMonitor()
        self._real_account_poll_id = None
        # Fill confirmation polling (auto mode) — uses OpenInterest position change
        self._fill_poller = FillPoller(
            self._trading_guard,
            cancel_order_fn=self._cancel_resting_order_by_seq,
        )
        self._fill_poll_timer_id = None
        # One (order seq, action) while a FILL_TIMEOUT_DOWNGRADE from auto
        # is still the mode in force. The matching OnNewData D row lifts
        # it. Not saved: a restart comes back in the CLI --mode.
        self._fill_timeout_restore_marker: tuple[str, str] | None = None
        # Per-order real fill prices from OnNewData (issue #92)
        self._fill_tracker = RealFillTracker(
            on_order_rejected=self._on_real_order_rejected,
        )
        self._real_fill_count: int = 0
        # Per-bot position log (data collection only; see position_log.py).
        # Created per deploy; every call goes through _position_log().
        self._position_ledger: PositionLedger | None = None
        self._last_exit_order_seq: str = ""
        # Seq no of the exit whose Discord notice went out with the
        # estimated price — a late OnNewData fill triggers a correction.
        self._est_notified_exit_seq: str = ""
        # Issue #92: a session-end force-close was triggered and its REAL
        # exit fill (OnNewData deal row) has not been recorded yet. Holds
        # off the session-end daily report so it doesn't snapshot
        # real_exit_price=0 (the report debounce would then freeze the
        # stale price into the report JSON and session.json).
        self._session_end_exit_pending: bool = False
        # Backoff retry state for exit fill price polling (issue #92).
        self._exit_fill_retry_timer: int | None = None
        self._exit_fill_retry_ctx: dict | None = None
        self._exit_fill_stopped: bool = False
        self._live_history_done: bool = False
        self._live_tick_count: int = 0
        self._live_history_tick_count: int = 0
        self._live_stale_drops: int = 0

    def _build_top_bar(self, parent) -> None:
        """Full-width context bar: brand, symbol/strategy, connection + login.

        A FlowFrame, so the login group drops to a second row on narrow
        windows instead of clipping.
        """
        bar = ttk.Frame(parent, style="Bar.TFrame", padding=S(16, 10, 16, 10))
        bar.pack(side=tk.TOP, fill=tk.X)
        ttk.Separator(parent, orient=tk.HORIZONTAL).pack(side=tk.TOP, fill=tk.X)
        flow = FlowFrame(bar, gap=18, row_gap=8, style="Bar.TFrame")
        flow.pack(fill=tk.X)

        def group(gap: int = 18):
            frame = ttk.Frame(flow, style="Bar.TFrame")
            flow.add(frame, gap=gap)
            return frame

        brand = group(gap=28)
        ttk.Label(brand, text="tai-robot", style="Bar.Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(brand, text=f"v{APP_VERSION}", style="Bar.Dim.TLabel").pack(
            side=tk.LEFT, padx=S(8, 0), pady=S(3, 0))

        g = group()
        ttk.Label(g, text="商品 Symbol", style="Bar.Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.symbol_var = tk.StringVar(value="TX00")
        self.symbol_combo = ttk.Combobox(
            g, textvariable=self.symbol_var, width=8, state="readonly",
            values=list(SYMBOL_CONFIG.keys()), style="Bar.TCombobox")
        self.symbol_combo.pack(side=tk.LEFT)
        self.symbol_combo.bind("<<ComboboxSelected>>", lambda e: self._on_symbol_changed())

        g = group()
        ttk.Label(g, text="策略 Strategy", style="Bar.Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.strategy_var = tk.StringVar(value=list(STRATEGIES.keys())[0])
        self.strategy_combo = ttk.Combobox(
            g, textvariable=self.strategy_var, width=30, state="readonly",
            values=list(STRATEGIES.keys()), style="Bar.TCombobox")
        self.strategy_combo.pack(side=tk.LEFT)
        ttk.Button(g, text="原始碼 Source", style="Bar.Ghost.TButton",
                   command=self._show_strategy_source).pack(side=tk.LEFT, padx=S(4, 0))

        flow.add_spacer()

        g = group(gap=14)
        self._conn_dot = StatusDot(g, text=self._CONN_LABELS["off"], surface="raised")
        self._conn_dot.pack(side=tk.LEFT)

        g = group(gap=0)
        ttk.Label(g, text="帳號 User ID", style="Bar.Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.login_user_var = tk.StringVar(value=self._settings.get("user_id", ""))
        ttk.Entry(g, textvariable=self.login_user_var, width=14,
                  style="Bar.TEntry").pack(side=tk.LEFT, padx=S(0, 12))
        ttk.Label(g, text="密碼 Password", style="Bar.Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.login_pass_var = tk.StringVar(value=self._settings.get("password", ""))
        ttk.Entry(g, textvariable=self.login_pass_var, width=14, show="•",
                  style="Bar.TEntry").pack(side=tk.LEFT, padx=S(0, 12))
        self.btn_login = ttk.Button(g, text="登入 Login", style="Bar.Accent.TButton",
                                    command=self._manual_login)
        self.btn_login.pack(side=tk.LEFT, padx=S(0, 6))
        self.btn_reconnect = ttk.Button(g, text="重新連線 Reconnect", style="Bar.TButton",
                                        command=self._manual_reconnect, state=tk.DISABLED)
        self.btn_reconnect.pack(side=tk.LEFT)
        self.login_status_var = tk.StringVar(value="")
        ttk.Label(g, textvariable=self.login_status_var,
                  style="Bar.Dim.TLabel").pack(side=tk.LEFT, padx=S(10, 0))

    def _build_chat_panel(self, parent):
        parent.configure(padding=S(0, 0, 6, 0))

        # ── Header (wraps when the pane is dragged narrow) ──
        header = FlowFrame(parent, gap=0, row_gap=2)
        header.pack(fill=tk.X, pady=S(0, 8))
        self._chat_header = header
        header.add(ttk.Label(header, text="AI 策略工作台", style="Section.TLabel"),
                   gap=12)
        header.add_spacer()
        self.btn_ultra = header.add(ttk.Button(
            header, style="Ghost.TButton", command=self._toggle_ultra_mode))
        self._update_ultra_button()
        for text, command in (
                ("Settings", self._show_api_key_dialog),
                ("Save Chat", self._save_chat_session),
                ("Load Chat", self._load_chat_session),
                ("New Chat", self._reset_chat)):
            header.add(ttk.Button(header, text=text, style="Ghost.TButton",
                                  command=command))

        # ── Chat display: prose in the UI font, code in mono ──
        # No transcript placeholder. A hint centered in this well
        # (rely=0.42) sits far above the caret on a tall pane — the
        # anti-ergonomic prompt in issue #139 item 4. The hint lives in
        # the composer, on the first line, next to Send.
        self.chat_display = TagTextLog(
            parent, tags=CHAT_TAGS, show_toolbar=False,
            font=FONTS.get("body") or ("", 10),
        )
        self.chat_display.config(spacing1=S(1), spacing3=S(1))
        self.chat_display.tag_configure(
            "user", foreground=CHAT_TAGS["user"]["foreground"],
            font=FONTS.get("body_bold") or ("", 10, "bold"))
        self.chat_display.tag_configure(
            "code", foreground=CHAT_TAGS["code"]["foreground"],
            font=FONTS.get("mono_small") or ("Consolas", 9))

        # ── Composer: hint on the caret line, Send on the same row ──
        composer = ttk.Frame(parent)
        self._chat_composer = composer
        input_well, self.chat_input = themed_scrolled_text(
            composer, height=4, font=FONTS.get("body") or ("", 10),
            focus_ring=True, scrollbar=False)
        self._chat_input_well = input_well
        install_composer_placeholder(self.chat_input, CHAT_PLACEHOLDER)
        self.chat_input.bind("<Return>", self._on_chat_enter)
        self.chat_input.bind("<Shift-Return>", lambda e: None)  # allow newline
        input_well.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        self.btn_send = ttk.Button(
            composer, text="Send", style="Accent.TButton",
            command=self._send_chat)
        self.btn_send.pack(side=tk.RIGHT, fill=tk.Y, padx=S(8, 0))

        # ── Secondary actions (Send is on the composer row) ──
        btn_frame = ttk.Frame(parent)
        self.btn_generate = ttk.Button(btn_frame, text="Generate Strategy",
                                       command=self._generate_strategy, state=tk.NORMAL)
        self.btn_generate.pack(side=tk.LEFT, padx=S(0, 6))
        self.btn_pine = ttk.Button(btn_frame, text="Export Pine",
                                   command=self._export_pine, state=tk.DISABLED)
        self.btn_pine.pack(side=tk.LEFT, padx=S(0, 6))
        self.btn_save_strategy = ttk.Button(btn_frame, text="Save Strategy",
                                            command=self._save_strategy, state=tk.DISABLED)
        self.btn_save_strategy.pack(side=tk.LEFT)

        # ── Saved strategies ──
        saved_frame = ttk.Frame(parent)
        ttk.Label(saved_frame, text="已儲存 Saved", style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.saved_var = tk.StringVar()
        self.saved_combo = ttk.Combobox(saved_frame, textvariable=self.saved_var,
                                        state="readonly", width=30)
        self.saved_combo.pack(side=tk.LEFT, fill=tk.X, expand=True, padx=S(0, 6))
        self.saved_combo.bind("<<ComboboxSelected>>", lambda e: self._load_saved_strategy())
        ttk.Button(saved_frame, text="Load",
                   command=self._load_saved_strategy).pack(side=tk.LEFT, padx=S(0, 6))
        ttk.Button(saved_frame, text="匯入 Import",
                   command=self._import_strategy_file).pack(side=tk.LEFT, padx=S(0, 6))
        ttk.Button(saved_frame, text="Delete", style="Ghost.TButton",
                   command=self._delete_saved_strategy).pack(side=tk.LEFT)

        # Fixed rows claim their space bottom-up; the transcript gets the
        # rest, so a short window shrinks the chat, never the controls.
        saved_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=S(8, 0))
        btn_frame.pack(side=tk.BOTTOM, fill=tk.X, pady=S(8, 0))
        composer.pack(side=tk.BOTTOM, fill=tk.X, pady=S(8, 0))
        self.chat_display.pack(side=tk.TOP, fill=tk.BOTH, expand=True)

    def _build_control_panel(self, parent):
        parent.configure(padding=S(6, 0, 0, 0))
        ctrl = ttk.Frame(parent)
        ctrl.pack(fill=tk.X)

        # ── Toolbar: grouped actions, wraps on narrow windows ──
        bar = FlowFrame(ctrl, gap=6, row_gap=6)
        bar.pack(fill=tk.X)
        self._toolbar = bar

        self.btn_tv = bar.add(ttk.Button(
            bar, text="TV 回測 Backtest", command=self._do_fetch_tv))
        self.btn_api = bar.add(ttk.Button(
            bar, text="API 回測 Backtest", command=self._do_fetch_api,
            state=tk.DISABLED))
        self.btn_taifex = bar.add(ttk.Button(
            bar, text="TAIFEX 回測 Backtest", command=self._do_fetch_taifex),
            gap=10)
        bar.add_separator()

        self.btn_deploy = bar.add(ttk.Button(
            bar, text="部署機器人 Deploy Bot", style="Accent.TButton",
            command=self._toggle_live, state=tk.DISABLED), gap=10)
        bar.add_separator()

        self.btn_chart_all = bar.add(ttk.Button(
            bar, text="K線圖 K Chart", command=self._show_chart_all,
            state=tk.DISABLED))
        tf_frame = ttk.Frame(bar)
        ttk.Label(tf_frame, text="Chart TF", style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 6))
        self.chart_tf_var = tk.StringVar(value="Native")
        self.chart_tf_combo = ttk.Combobox(
            tf_frame, textvariable=self.chart_tf_var,
            values=list(LIVE_CHART_TIMEFRAMES.keys()),
            state=tk.DISABLED, width=7,
        )
        self.chart_tf_combo.pack(side=tk.LEFT)
        bar.add(tf_frame)
        self.btn_export = bar.add(ttk.Button(
            bar, text="匯出交易 Export Trades", command=self._do_export,
            state=tk.DISABLED), gap=10)
        bar.add_separator()

        self.btn_review = bar.add(ttk.Button(
            bar, text="AI檢視 AI Review", command=self._review_trades,
            state=tk.DISABLED))
        self.btn_evolution = bar.add(ttk.Button(
            bar, text="🧬 進化 Evolution", command=self._bot_evolution,
            state=tk.DISABLED), gap=10)
        bar.add_separator()

        self.btn_toggle_settings = bar.add(ttk.Button(
            bar, text="▶ 設定 Settings", style="Ghost.TButton",
            command=self._toggle_settings))
        # App-level actions (report issue / update) live in the status strip.

        # Non-blocking "update available" banner — only takes up a row
        # while it has something to say. Populated by _on_update_available.
        self.update_banner_var = tk.StringVar(value="")
        self._update_banner = ttk.Label(
            ctrl, textvariable=self.update_banner_var,
            style="Status.Ok.TLabel", cursor="hand2")
        self._update_banner.bind("<Button-1>", lambda _e: self._start_update())

        def _sync_banner(*_args):
            if self.update_banner_var.get():
                self._update_banner.pack(fill=tk.X, pady=S(8, 0))
            else:
                self._update_banner.pack_forget()
        self.update_banner_var.trace_add("write", _sync_banner)
        # Latest release discovered by the startup check (set in bg thread).
        self._latest_release: "updater.ReleaseInfo | None" = None

        # ── Collapsible backtest settings ──
        self._settings_visible = False
        self._settings_frame = ttk.LabelFrame(ctrl, text="回測參數 Backtest Settings")
        # Hidden by default — toggled by _toggle_settings
        sf = self._settings_frame

        row_a = ttk.Frame(sf)
        row_a.pack(fill=tk.X)
        ttk.Label(row_a, text="初始資金 Balance", style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.balance_var = tk.StringVar(value="1000000")
        ttk.Entry(row_a, textvariable=self.balance_var, width=12).pack(
            side=tk.LEFT, padx=S(0, 18))
        ttk.Label(row_a, text="每點價值 Pt Value", style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.pv_var = tk.StringVar(value="200")
        ttk.Entry(row_a, textvariable=self.pv_var, width=6).pack(
            side=tk.LEFT, padx=S(0, 18))
        ttk.Label(row_a, text="起始 Start", style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        default_start = (datetime.now() - timedelta(days=365)).strftime("%Y%m%d")
        self.start_var = tk.StringVar(value=default_start)
        ttk.Entry(row_a, textvariable=self.start_var, width=10).pack(
            side=tk.LEFT, padx=S(0, 18))
        ttk.Label(row_a, text="結束 End", style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.end_var = tk.StringVar(value=datetime.now().strftime("%Y%m%d"))
        ttk.Entry(row_a, textvariable=self.end_var, width=10).pack(
            side=tk.LEFT, padx=S(0, 18))
        for label, days in [("3月", 90), ("6月", 180), ("1年", 365), ("2年", 730), ("4年", 1461)]:
            ttk.Button(row_a, text=label, style="Ghost.TButton",
                       command=lambda d=days: self._set_period(d)).pack(side=tk.LEFT)

    def _build_results_notebook(self, parent):
        notebook = ttk.Notebook(parent)
        notebook.pack(fill=tk.BOTH, expand=True, pady=S(8, 0))
        page_pad = S(2, 10, 2, 2)

        # ── Report tab ──
        metrics_frame = ttk.Frame(notebook, padding=page_pad)
        notebook.add(metrics_frame, text="績效報告 Report")
        report_bar = ttk.Frame(metrics_frame)
        report_bar.pack(fill=tk.X, pady=S(0, 8))
        ttk.Label(report_bar, text="檢視 View", style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        self.report_filter_var = tk.StringVar(value="全部 All")
        self.report_filter_combo = ttk.Combobox(
            report_bar, textvariable=self.report_filter_var,
            values=["全部 All", "實單 Real"], state="readonly", width=12)
        self.report_filter_combo.pack(side=tk.LEFT)
        self.report_filter_combo.bind(
            "<<ComboboxSelected>>", lambda e: self._on_report_filter_changed())
        # Card-based report body inside the blessed ScrollableFrame (view
        # model: src/backtest/report_view.py; format_report text stays for
        # Discord/console/export).
        report_scroll = ScrollableFrame(metrics_frame)
        report_scroll.pack(fill=tk.BOTH, expand=True)
        self.report_canvas = report_scroll.canvas
        self.report_body = report_scroll.body
        ttk.Label(self.report_body, text=REPORT_EMPTY,
                  style="Empty.TLabel").pack(padx=S(8), pady=S(24))

        # ── Trades tab ──
        trades_frame = ttk.Frame(notebook, padding=page_pad)
        notebook.add(trades_frame, text="交易明細 Trades")
        columns = ("num", "tag", "side", "entry_time", "entry_price", "real_entry",
                   "exit_time", "exit_price", "real_exit",
                   "pnl", "bars_held", "source", "strategy")
        tree_wrap, self.trade_tree = scrolled_tree(
            trades_frame, columns=columns, show="headings", height=20)
        tree_wrap.pack(fill=tk.BOTH, expand=True)
        self._trade_sort_col = None
        self._trade_sort_reverse = False
        for col, text, w in [
            ("num", "#", 44), ("tag", "標籤 Tag", 90), ("side", "方向 Side", 70),
            ("entry_time", "進場時間 Entry Time", 140), ("entry_price", "進場價 Entry", 90),
            ("real_entry", "實進場 Real Entry", 100),
            ("exit_time", "出場時間 Exit Time", 140), ("exit_price", "出場價 Exit", 90),
            ("real_exit", "實出場 Real Exit", 100),
            ("pnl", "損益 P&L", 100), ("bars_held", "持倉K棒 Bars", 80),
            ("source", "來源 Source", 90), ("strategy", "策略 Strategy", 160),
        ]:
            anchor = tk.E if col not in ("tag", "source", "strategy") else tk.W
            self.trade_tree.heading(col, text=text, anchor=anchor,
                                    command=lambda c=col: self._sort_trade_tree(c))
            self.trade_tree.column(col, width=S(w), minwidth=S(40), anchor=anchor)
        self.trade_tree.bind("<Control-c>", self._copy_trade_selection)
        enable_row_hover(self.trade_tree)

        # ── Live tab ──
        live_frame = ttk.Frame(notebook, padding=page_pad)
        notebook.add(live_frame, text="即時 Live")

        # Bot identity + hot mode switch
        bot_name_frame = ttk.Frame(live_frame)
        bot_name_frame.pack(fill=tk.X, pady=S(0, 10))
        self.bot_name_var = tk.StringVar(value="(未設定 Not set)")
        self.bot_name_label = ttk.Label(bot_name_frame, textvariable=self.bot_name_var,
                                        style="Section.TLabel")
        self.bot_name_label.pack(side=tk.LEFT)
        self.trading_mode_var = tk.StringVar(value="--")
        self._mode_combo_values = ["模擬 Paper", "半自動 Semi-Auto", "全自動 Auto"]
        self._mode_combo_to_key = {
            "模擬 Paper": "paper", "半自動 Semi-Auto": "semi_auto", "全自動 Auto": "auto",
        }
        self._mode_key_to_combo = {v: k for k, v in self._mode_combo_to_key.items()}
        self.mode_combo = ttk.Combobox(
            bot_name_frame, textvariable=self.trading_mode_var,
            values=self._mode_combo_values, state=tk.DISABLED, width=18,
        )
        self.mode_combo.pack(side=tk.RIGHT)
        self.mode_combo.bind("<<ComboboxSelected>>", self._on_mode_combo_changed)
        ttk.Label(bot_name_frame, text="模式 Mode", style="Dim.TLabel").pack(
            side=tk.RIGHT, padx=S(0, 8))

        # Stat cards
        self.live_state_var = tk.StringVar(value="IDLE")
        self.live_pos_var = tk.StringVar(value="Flat")
        self.live_pnl_var = tk.StringVar(value="0")
        self.live_bars_var = tk.StringVar(value="0 / 0")
        self.live_market_var = tk.StringVar(value="--")
        stats = ttk.Frame(live_frame)
        stats.pack(fill=tk.X)
        stat_specs = [
            ("狀態 State", self.live_state_var, False),
            ("持倉 Position", self.live_pos_var, False),
            ("損益 P&L", self.live_pnl_var, True),
            ("K棒 即時/總計 Bars", self.live_bars_var, False),
            ("盤勢 Market", self.live_market_var, False),
        ]
        stat_cards = []
        for i, (caption, var, signed) in enumerate(stat_specs):
            stats.columnconfigure(i, weight=1, uniform="stat")
            card = StatCard(stats, caption, variable=var, signed=signed)
            card.grid(row=0, column=i, sticky="nsew",
                      padx=(0, S(10) if i < len(stat_specs) - 1 else 0))
            stat_cards.append(card)

        def _tint_state(*_args, card=stat_cards[0]):
            running = str(self.live_state_var.get()).upper().startswith("RUNNING")
            card.set_tone("good" if running else None)
        self.live_state_var.trace_add("write", _tint_state)

        # Regime (shadow-mode) status line — updated on each daily report.
        self.live_regime_var = tk.StringVar(value="[Regime] 停用 disabled")
        ttk.Label(live_frame, textvariable=self.live_regime_var,
                  font=FONTS.get("mono_small") or ("Consolas", 9),
                  foreground=PALETTE["info"]).pack(anchor="w", pady=S(8, 0))

        # Manual order + real account, side by side
        mid = ttk.Frame(live_frame)
        mid.pack(fill=tk.X, pady=S(10, 0))

        order_frame = ttk.Frame(mid, style="Card.TFrame", padding=S(14, 10, 14, 12))
        order_frame.pack(side=tk.LEFT, fill=tk.Y, padx=S(0, 10))
        ttk.Label(order_frame, text="手動下單 Manual Order",
                  style="Card.Dim.TLabel").pack(anchor="w", pady=S(0, 8))
        order_btns = ttk.Frame(order_frame, style="CardBody.TFrame")
        order_btns.pack(anchor="w")
        self.btn_manual_buy = ttk.Button(order_btns, text="買進 BUY",
                                         style="Card.Success.TButton",
                                         command=lambda: self._manual_order(0))
        self.btn_manual_buy.pack(side=tk.LEFT, padx=S(0, 6))
        self.btn_manual_sell = ttk.Button(order_btns, text="賣出 SELL",
                                          style="Card.Danger.TButton",
                                          command=lambda: self._manual_order(1))
        self.btn_manual_sell.pack(side=tk.LEFT, padx=S(0, 6))
        self.btn_manual_close = ttk.Button(order_btns, text="平倉 CLOSE",
                                           style="Card.TButton",
                                           command=self._manual_close)
        self.btn_manual_close.pack(side=tk.LEFT)
        # Disable until live bot is running with semi-auto
        for btn in (self.btn_manual_buy, self.btn_manual_sell, self.btn_manual_close):
            btn.config(state=tk.DISABLED)

        acct_frame = ttk.Frame(mid, style="Card.TFrame", padding=S(14, 10, 14, 12))
        acct_frame.pack(side=tk.LEFT, fill=tk.BOTH, expand=True)
        acct_head = ttk.Frame(acct_frame, style="CardBody.TFrame")
        acct_head.pack(fill=tk.X, pady=S(0, 6))
        ttk.Label(acct_head, text="實帳戶 Real Account",
                  style="Card.Dim.TLabel").pack(side=tk.LEFT)
        ttk.Button(acct_head, text="刷新 Refresh", style="Card.Ghost.TButton",
                   command=self._query_real_account).pack(side=tk.RIGHT)

        self.real_pos_var = tk.StringVar(value="--")
        self.real_equity_var = tk.StringVar(value="--")
        self.real_available_var = tk.StringVar(value="--")
        self.real_pnl_var = tk.StringVar(value="--")
        self.real_realized_var = tk.StringVar(value="--")
        self.real_fees_var = tk.StringVar(value="--")
        self.real_net_var = tk.StringVar(value="--")
        self.real_maint_var = tk.StringVar(value="--")
        self.real_fills_var = tk.StringVar(value="--")
        self.real_loss_limit_var = tk.StringVar(value="--")

        acct_grid = ttk.Frame(acct_frame, style="CardBody.TFrame")
        acct_grid.pack(fill=tk.X)
        acct_rows = [
            [("持倉 Pos", self.real_pos_var),
             ("浮動 Float", self.real_pnl_var),
             ("平倉損益 Realized", self.real_realized_var),
             ("費用 Fee+Tax", self.real_fees_var),
             ("淨損益 Net", self.real_net_var)],
            [("權益 Equity", self.real_equity_var),
             ("可用 Avail", self.real_available_var),
             ("維持率 Maint%", self.real_maint_var),
             ("虧損上限 Loss Limit", self.real_loss_limit_var),
             ("今日成交 Trades", self.real_fills_var)],
        ]
        for r, cells in enumerate(acct_rows):
            for c, (caption, var) in enumerate(cells):
                acct_grid.columnconfigure(c, weight=1, uniform="acct")
                cell = ttk.Frame(acct_grid, style="CardBody.TFrame")
                cell.grid(row=r, column=c, sticky="w", pady=(S(6) if r else 0, 0))
                ttk.Label(cell, text=caption, style="Card.Dim.TLabel").pack(anchor="w")
                ttk.Label(cell, textvariable=var, style="Card.TLabel",
                          font=FONTS.get("mono_bold") or ("Consolas", 10, "bold")).pack(
                    anchor="w")

        # Live event log
        self.live_log = TagTextLog(
            live_frame, tags=LOG_TAGS, show_toolbar=False,
            font=FONTS.get("mono_small") or ("Consolas", 9),
        )
        self.live_log.pack(fill=tk.BOTH, expand=True, pady=S(10, 0))

        # ── Regime tab — status cards, external vote status (W2/W3/W4), and
        # the switching history grouped into regime episodes. Content is
        # rebuilt from disk on each view (tab select or Refresh) — data
        # shaping lives in src/news/vote_status.py + src/regime/episodes.py.
        regime_frame = ttk.Frame(notebook, padding=page_pad)
        notebook.add(regime_frame, text="多空 Regime")

        cards = ttk.Frame(regime_frame)
        cards.pack(fill=tk.X)
        self._regime_card_vars = {}
        regime_cards = (("active", "現行 Active"),
                        ("regime", "趨勢 Regime"),
                        ("rec", "最新建議 Recommendation"))
        for i, (key, title) in enumerate(regime_cards):
            cards.columnconfigure(i, weight=1, uniform="regime")
            main = tk.StringVar(value="—")
            sub = tk.StringVar(value="")
            card = StatCard(cards, title, variable=main, sub_variable=sub, small=True)
            card.grid(row=0, column=i, sticky="nsew",
                      padx=(0, S(10) if i < len(regime_cards) - 1 else 0))
            self._regime_card_vars[key] = (main, sub, card.value_label)

        votes_head = ttk.Frame(regime_frame)
        votes_head.pack(fill=tk.X, pady=S(12, 4))
        ttk.Label(votes_head, text="外部投票 External Votes",
                  style="Small.Dim.TLabel").pack(side=tk.LEFT)
        ttk.Button(votes_head, text="刷新 Refresh", style="Ghost.TButton",
                   command=self._refresh_regime_tab).pack(side=tk.RIGHT)
        votes_lf = ttk.Frame(regime_frame, style="Card.TFrame",
                             padding=S(14, 10, 14, 10))
        votes_lf.pack(fill=tk.X)
        self._votes_grid = ttk.Frame(votes_lf, style="CardBody.TFrame")
        self._votes_grid.pack(fill=tk.X)
        self.regime_consumed_var = tk.StringVar(value="")
        consumed_lbl = ttk.Label(votes_lf, textvariable=self.regime_consumed_var,
                                 style="Card.Dim.TLabel")

        def _sync_consumed(*_args):
            if self.regime_consumed_var.get():
                consumed_lbl.pack(anchor="w", pady=S(4, 0))
            else:
                consumed_lbl.pack_forget()
        self.regime_consumed_var.trace_add("write", _sync_consumed)

        ttk.Label(regime_frame, text="切換紀錄 Switching Log",
                  style="Small.Dim.TLabel").pack(anchor="w", pady=S(12, 4))
        cols = ("session", "trend", "decision", "votes", "pnl", "trades")
        hist_wrap, tree = scrolled_tree(regime_frame, columns=cols,
                                        show="tree headings")
        hist_wrap.pack(fill=tk.BOTH, expand=True)
        tree.heading("#0", text="段落 Episode", anchor="w")
        tree.column("#0", width=S(250), stretch=False)
        for cid, text, width, anchor, stretch in (
                ("session", "時段 Session", 115, "w", False),
                ("trend", "趨勢 Trend", 200, "w", True),
                ("decision", "決策 Decision", 140, "w", True),
                ("votes", "投票 Votes", 100, "w", False),
                ("pnl", "P&L", 95, "e", False),
                ("trades", "筆數", 60, "e", False)):
            tree.heading(cid, text=text, anchor=anchor)
            tree.column(cid, width=S(width), anchor=anchor, stretch=stretch)
        # Episode band colors keyed by leg; DAY rows dimmed (they carry
        # only P&L — no classification happens during the day session).
        for tag_name, opts in EPISODE_TAGS.items():
            tree.tag_configure(tag_name, **opts)
        self.regime_tree = tree
        self._regime_tab_frame = regime_frame
        self.results_notebook = notebook
        notebook.bind("<<NotebookTabChanged>>", self._on_results_tab_changed)

        # ── Log tab ──
        log_frame = ttk.Frame(notebook, padding=page_pad)
        notebook.add(log_frame, text="紀錄 Log")
        self.log_text = TagTextLog(
            log_frame, levels=("info", "debug"), show_toolbar=True,
            max_lines=5000,
            font=FONTS.get("mono_small") or ("Consolas", 9),
        )
        self.log_text.pack(fill=tk.BOTH, expand=True)

    # ══════════════════════════════════════════════════════════════
    #  CHAT / AI METHODS
    # ══════════════════════════════════════════════════════════════

    def _ensure_chat_client(self) -> bool:
        """Initialize ChatClient if needed. Returns True if ready."""
        if self._chat_client is not None:
            return True

        provider = self._settings.get("ai_provider", PROVIDER_ANTHROPIC)
        if provider == PROVIDER_GOOGLE:
            api_key = self._settings.get("google_api_key", "")
        else:
            api_key = self._settings.get("anthropic_api_key", "")

        if not api_key:
            self._show_api_key_dialog()
            # Re-read after dialog
            provider = self._settings.get("ai_provider", PROVIDER_ANTHROPIC)
            if provider == PROVIDER_GOOGLE:
                api_key = self._settings.get("google_api_key", "")
            else:
                api_key = self._settings.get("anthropic_api_key", "")
            if not api_key:
                self._append_chat("error", "API key not set. Click Settings to configure.")
                return False

        model = self._settings.get("ai_model", "") or DEFAULT_MODELS.get(provider, "")
        max_tokens = self._settings.get("ai_max_tokens", 16384)
        self._chat_client = ChatClient(api_key, provider=provider, model=model, max_tokens=max_tokens)
        self._chat_client.set_system_prompt(STRATEGY_SYSTEM_PROMPT)
        self.set_status(f"AI: {provider} / {model}")
        return True

    def _on_chat_enter(self, event):
        """Handle Enter key in chat input — send message (Shift+Enter for newline)."""
        if not event.state & 0x1:  # not Shift
            self._send_chat()
            return "break"

    def _send_chat(self):
        """Send chat message to Claude in a background thread."""
        text = composer_value(self.chat_input)
        if not text:
            refresh_composer_placeholder(self.chat_input)
            return
        if not self._ensure_chat_client():
            return

        self.chat_input.delete("1.0", tk.END)
        refresh_composer_placeholder(self.chat_input)
        self._append_chat("user", text)

        # Disable send while waiting
        self.btn_send.config(state=tk.DISABLED)
        self._append_chat("system", "Thinking...", transient=True)

        chat_model = model_for_tier(
            self._settings.get("ai_provider", PROVIDER_ANTHROPIC), "light")

        def _worker():
            try:
                response = self._chat_client.send_message(
                    text, call_site="chat", model=chat_model)
                self.root.after(0, lambda: self._on_chat_response(response))
            except Exception as e:
                _log(f"Chat error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                err_msg = str(e)
                self.root.after(0, lambda: self._on_chat_error(err_msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_chat_response(self, response: str):
        """Handle Claude's response on the main thread."""
        # Remove "Thinking..." line
        self._remove_last_system_line()
        self._append_chat("assistant", response)
        self.btn_send.config(state=tk.NORMAL)

    def _on_chat_error(self, error: str):
        """Handle API error on the main thread."""
        self._remove_last_system_line()
        self._append_chat("error", f"Error: {error}")
        self.btn_send.config(state=tk.NORMAL)
        self.btn_generate.config(state=tk.NORMAL)

    def _append_chat(self, role: str, text: str, *, transient: bool = False):
        """Append a styled message to the chat display.

        Transient system lines (Thinking…, Generating code…, …) are
        wrapped in a ``transient_start`` / ``transient_end`` mark pair so
        ``_remove_last_system_line`` can delete by range instead of
        searching the buffer.
        """
        self.chat_display.config(state=tk.NORMAL)

        provider = self._settings.get("ai_provider", PROVIDER_ANTHROPIC)
        ai_name = "Gemini" if provider == PROVIDER_GOOGLE else "Claude"
        prefix_map = {
            "user": "You: ",
            "assistant": f"{ai_name}: ",
            "error": "Error: " if not text.startswith("Error:") else "",
            "system": "",
            "code": "",
        }
        prefix = prefix_map.get(role, "")

        if transient:
            self.chat_display.mark_set("transient_start", tk.END)
            self.chat_display.mark_gravity("transient_start", tk.LEFT)
        self.chat_display.insert(tk.END, prefix + text + "\n\n", role)
        if transient:
            self.chat_display.mark_set("transient_end", tk.END)
            self.chat_display.mark_gravity("transient_end", tk.LEFT)
        self.chat_display.see(tk.END)
        self.chat_display.config(state=tk.DISABLED)

    def _remove_last_system_line(self):
        """Remove the last transient system line by its mark range."""
        self.chat_display.config(state=tk.NORMAL)
        try:
            start = self.chat_display.index("transient_start")
            end = self.chat_display.index("transient_end")
            self.chat_display.delete(start, end)
        except tk.TclError:
            pass
        try:
            self.chat_display.mark_unset("transient_start")
            self.chat_display.mark_unset("transient_end")
        except tk.TclError:
            pass
        self.chat_display.config(state=tk.DISABLED)

    def _generate_strategy(self):
        """Ask AI to generate strategy code based on the conversation so far.

        Uses a SEPARATE one-shot API call with only a condensed summary of the
        conversation, not the full chat history.  This avoids output truncation
        when the conversation is long.
        """
        if not self._ensure_chat_client():
            return

        if not self._chat_client.conversation:
            self._append_chat("error", "Chat with the AI first to discuss a strategy idea.")
            return

        self._codegen_conversation_summary = ChatClient.build_summary(
            self._chat_client.conversation)

        gen_msg = (
            "Based on this strategy discussion, write the complete strategy code.\n\n"
            "## Conversation Summary\n"
            + self._codegen_conversation_summary + "\n\n"
            + STRATEGY_CODE_CONTEXT
        )

        self._append_chat("user", "Generate Strategy")
        self.btn_send.config(state=tk.DISABLED)
        self.btn_generate.config(state=tk.DISABLED)
        self._append_chat("system", "Generating code...", transient=True)

        # Use a one-shot API call (not the chat conversation) to avoid bloat
        client = self._chat_client
        codegen_model = model_for_tier(
            self._settings.get("ai_provider", PROVIDER_ANTHROPIC), "heavy",
            ultra_mode=self._settings.get("ultra_mode", False))

        def _worker():
            try:
                response = client.one_shot(
                    gen_msg, system_prompt=CODE_GEN_SYSTEM_PROMPT,
                    max_tokens=_CODE_GEN_MAX_TOKENS,
                    call_site="codegen", model=codegen_model,
                )
                self.root.after(0, lambda: self._on_generate_response(response))
            except Exception as e:
                _log(f"Generate error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                err_msg = str(e)
                self.root.after(0, lambda: self._on_chat_error(err_msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_generate_response(self, response: str, retries_left: int = 2):
        """Handle code generation response — extract, validate, load.

        On any error (missing code block, validation, execution), auto-retry
        by sending the error back to the AI with code context, up to retries_left times.
        """
        self._remove_last_system_line()
        self._append_chat("assistant", response)
        self.btn_send.config(state=tk.NORMAL)
        self.btn_generate.config(state=tk.NORMAL)

        # Detect truncated response
        truncated = "[WARNING: Response truncated" in response

        # Try to extract code
        source = extract_python_code(response)
        if not source:
            self._generation_retry(
                "Your response did not contain a ```python code block. "
                "Please output the complete strategy class inside a single "
                "```python ... ``` code block.",
                retries_left,
            )
            return

        # Try to validate and load
        truncation_hint = (
            "Your previous response was truncated due to token limit. "
            "Rewrite the SAME strategy more concisely: combine conditions, "
            "reduce helper variables, keep under 150 lines. "
            "Do NOT replace it with a different/simpler strategy.\n\n"
        ) if truncated else ""
        try:
            strategy_cls = load_strategy_from_source(source)
            self._on_strategy_generated(source, strategy_cls)
        except (CodeValidationError, CodeExecutionError) as e:
            self._generation_retry(
                f"{truncation_hint}The generated code had errors:\n{e}\n\n"
                "Please fix the code and output a corrected version.",
                retries_left,
            )
        except Exception as e:
            _log(f"Strategy load error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
            self._generation_retry(
                f"{truncation_hint}Unexpected error loading strategy:\n{e}\n\n"
                "Please fix the code and output a corrected version.",
                retries_left,
            )

    def _generation_retry(self, error_msg: str, retries_left: int):
        """Send error back to AI and retry code generation."""
        self._append_chat("error", error_msg.split("\n")[0])

        if retries_left <= 0 or not self._chat_client:
            self._append_chat("error", "Auto-retry exhausted. Please fix manually and try again.")
            return

        self._append_chat("system", f"Auto-retrying... ({retries_left} left)",
                          transient=True)
        self.btn_send.config(state=tk.DISABLED)
        self.btn_generate.config(state=tk.DISABLED)

        # Include conversation summary so the AI retains strategy context on retry
        summary = getattr(self, "_codegen_conversation_summary", "")
        summary_section = (
            "## Conversation Summary (for context — generate the SAME strategy)\n"
            + summary + "\n\n"
        ) if summary else ""
        retry_msg = summary_section + error_msg + "\n\n" + STRATEGY_CODE_CONTEXT
        remaining = retries_left - 1
        codegen_model = model_for_tier(
            self._settings.get("ai_provider", PROVIDER_ANTHROPIC), "heavy",
            ultra_mode=self._settings.get("ultra_mode", False))

        def _worker():
            try:
                resp = self._chat_client.one_shot(
                    retry_msg, system_prompt=CODE_GEN_SYSTEM_PROMPT,
                    max_tokens=_CODE_GEN_MAX_TOKENS,
                    call_site="codegen_retry", model=codegen_model,
                )
                self.root.after(0, lambda: self._on_generate_response(resp, retries_left=remaining))
            except Exception as e:
                _log(f"Retry error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                err_msg = str(e)
                self.root.after(0, lambda: self._on_chat_error(err_msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_strategy_generated(self, source: str, strategy_cls: type[BacktestStrategy]):
        """Register a successfully loaded AI strategy."""
        self._ai_strategy_source = source
        self._ai_strategy_cls = strategy_cls
        name = f"AI: {strategy_cls.__name__}"

        STRATEGIES[name] = strategy_cls
        self.strategy_combo.config(values=list(STRATEGIES.keys()))
        self.strategy_var.set(name)

        self.set_status(f"策略已載入 Strategy loaded: {strategy_cls.__name__}")
        self._append_chat("system",
                          f"策略已載入 Strategy loaded: **{strategy_cls.__name__}**\n"
                          f"已設為目前策略，可直接點選回測按鈕執行。\n"
                          f"Strategy is ready. Click a backtest button to run.")

        self.btn_generate.config(state=tk.NORMAL)
        self.btn_pine.config(state=tk.NORMAL)
        self.btn_save_strategy.config(state=tk.NORMAL)

    def _export_pine(self):
        """Export the current AI strategy to Pine Script in a popup."""
        if not self._ai_strategy_source:
            self._append_chat("error", "No AI strategy to export. Generate one first.")
            return
        if not self._ensure_chat_client():
            return

        self.set_status("匯出中 Exporting to Pine Script...")
        self.btn_pine.config(state=tk.DISABLED)

        source = self._ai_strategy_source

        ultra = self._settings.get("ultra_mode", False)

        def _worker():
            try:
                pine = export_to_pine(self._chat_client, source, ultra_mode=ultra)
                self.root.after(0, lambda: self._show_pine_popup(pine))
            except Exception as e:
                _log(f"Pine export error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                self.root.after(0, lambda err=str(e): self._on_pine_error(err))

        threading.Thread(target=_worker, daemon=True).start()

    def _show_pine_popup(self, pine_code: str):
        """Show Pine Script in a popup window with Copy button."""
        self._remove_last_system_line()
        self.set_status("Pine Script 匯出完成 Export complete.")
        self.btn_pine.config(state=tk.NORMAL)

        popup = tk.Toplevel(self.root)
        popup.title("Pine Script Export")
        apply_window_theme(popup)
        place_dialog(popup, self.root, 820, 680)

        wrap, text = themed_scrolled_text(
            popup, wrap=tk.WORD, font=FONTS.get("mono") or ("Consolas", 10))
        wrap.pack(fill=tk.BOTH, expand=True, padx=S(14), pady=S(14, 8))
        text.insert(tk.END, pine_code)

        btn_frame = ttk.Frame(popup)
        btn_frame.pack(fill=tk.X, padx=S(14), pady=S(0, 14))

        def copy():
            popup.clipboard_clear()
            popup.clipboard_append(pine_code)
            copy_btn.config(text="Copied!")
            popup.after(2000, lambda: copy_btn.config(text="Copy to Clipboard"))

        copy_btn = ttk.Button(btn_frame, text="Copy to Clipboard", command=copy)
        copy_btn.pack(side=tk.LEFT)
        ttk.Button(btn_frame, text="Close", command=popup.destroy).pack(side=tk.RIGHT)

    def _on_pine_error(self, error: str):
        self._remove_last_system_line()
        self._append_chat("error", f"Pine export error: {error}")
        self.btn_pine.config(state=tk.NORMAL)

    def _save_strategy(self):
        """Save the current AI strategy to the strategies/ directory."""
        if not self._ai_strategy_source or not self._ai_strategy_cls:
            return

        class_name = self._ai_strategy_cls.__name__

        # Ask for description
        desc = simpledialog.askstring(
            "Save Strategy",
            f"Description for {class_name}:",
            parent=self.root,
        )
        if desc is None:
            return

        path = self._strategy_store.save(class_name, self._ai_strategy_source, desc)
        self.set_status(f"策略已儲存 Strategy saved: {os.path.basename(path)}")
        self._refresh_saved_combo()

    def _load_saved_strategies(self):
        """Auto-load all saved AI strategies into STRATEGIES on startup."""
        self._refresh_saved_combo()
        loaded = load_saved_ai_strategies(self._strategy_store)
        if loaded:
            self.strategy_combo.config(values=list(STRATEGIES.keys()))
            _log(f"Auto-loaded {loaded} saved AI strategies")

    def _refresh_saved_combo(self):
        entries = self._strategy_store.list_strategies()
        names = [e["class_name"] for e in entries]
        self.saved_combo.config(values=names)

    def _load_saved_strategy(self):
        """Load a saved strategy from the strategies/ directory."""
        class_name = self.saved_var.get()
        if not class_name:
            return

        source = self._strategy_store.load_source(class_name)
        if not source:
            self._append_chat("error", f"Could not load: {class_name}")
            return

        try:
            strategy_cls = load_strategy_from_source(source)
            self._on_strategy_generated(source, strategy_cls)
            self.set_status(f"已載入策略 Loaded: {class_name}")
        except (CodeValidationError, CodeExecutionError) as e:
            self._append_chat("error", f"Failed to load {class_name}: {e}")

    def _delete_saved_strategy(self):
        """Delete a saved strategy."""
        class_name = self.saved_var.get()
        if not class_name:
            return
        self._strategy_store.delete(class_name)
        self._refresh_saved_combo()
        self.saved_var.set("")
        self.set_status(f"已刪除 Deleted: {class_name}")

    def _import_strategy_file(self):
        """Pick a .py file, validate, and register it as a saved strategy.

        Validation rules match AI-generated code (allowed imports, no
        forbidden builtins, must subclass BacktestStrategy).  On success
        the file is copied to strategies/ and added to index.json so it
        appears in the Saved dropdown.
        """
        path = filedialog.askopenfilename(
            title="匯入策略檔 Import Strategy File",
            filetypes=[("Python", "*.py"), ("All", "*.*")],
        )
        if not path:
            return

        # Validate without copying so we can show the user what we found.
        try:
            info = self._strategy_store.preview_external_file(path)
        except ValueError as e:
            messagebox.showerror("驗證失敗 Validation Failed", str(e))
            return

        # Confirm + collect description (defaults to first line of docstring).
        default_desc = info["docstring"].split("\n", 1)[0].strip() if info["docstring"] else ""
        msg = (
            f"類別 Class: {info['class_name']}\n"
            f"時框 Timeframe: {info['kline_minute']}-min bars\n"
            f"描述 Description: {default_desc or '(none)'}\n"
        )
        if info["exists"]:
            msg += "\n警告 Warning: 同名策略已存在，將覆寫\n" \
                   "Strategy with this name already exists — will be replaced.\n"
        msg += "\n是否匯入? Import this strategy?"

        if not messagebox.askyesno("確認匯入 Confirm Import", msg):
            return

        try:
            cls, fname = self._strategy_store.import_external_file(
                path, description=default_desc, overwrite=True)
        except (ValueError, FileExistsError) as e:
            messagebox.showerror("匯入失敗 Import Failed", str(e))
            return

        # Refresh dropdown and select the imported strategy.
        self._refresh_saved_combo()
        self.saved_var.set(cls)
        self._load_saved_strategy()
        self.set_status(f"已匯入 Imported: {cls} → {fname}")

    def _update_ultra_button(self) -> None:
        on = self._settings.get("ultra_mode", False)
        self.btn_ultra.config(text=f"🚀 Ultra: {'ON' if on else 'OFF'}")
        header = getattr(self, "_chat_header", None)
        if header is not None:
            header.reflow()  # label width changed

    def _toggle_ultra_mode(self) -> None:
        """Toggle ultra_mode for THIS SESSION ONLY (cost confirmation on enable).

        Deliberately not persisted — an expensive mode silently
        re-enabling itself on the next launch is a surprise-bill
        generator. The durable default lives in the AI Settings dialog
        checkbox / settings.yaml ai.ultra_mode (env ULTRA_MODE still
        wins at startup). No ChatClient rebuild needed: heavy-tier call
        sites read self._settings["ultra_mode"] at call time.
        """
        def _confirm() -> bool:
            return messagebox.askyesno(
                "Enable Ultra Mode?",
                "Ultra Mode switches to Gemini 3.1 Pro which significantly "
                "increases AI costs. Your current bill may increase. "
                "Are you sure you want to enable it?\n\n"
                "(本次執行有效 Session only — resets on restart)",
                icon="warning",
            )

        new_state = _ultra_toggle_decision(
            self._settings.get("ultra_mode", False), _confirm)
        if new_state is None:
            return  # user cancelled the enable confirmation
        self._settings["ultra_mode"] = new_state
        self._update_ultra_button()
        model = GOOGLE_MODEL_ULTRA if new_state else GOOGLE_MODEL_PRO
        self.set_status(
            f"Ultra Mode {'ON' if new_state else 'OFF'} (session only) — "
            f"heavy tier: {model}")

    def _show_api_key_dialog(self):
        """Show settings dialog with provider selection and API keys."""
        dialog = tk.Toplevel(self.root)
        dialog.title("AI Settings")
        dialog.resizable(False, False)
        dialog.transient(self.root)
        dialog.grab_set()
        apply_window_theme(dialog)

        frame = ttk.Frame(dialog, padding=S(20, 18, 20, 16))
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text="AI 設定 Settings", style="Section.TLabel").grid(
            row=0, column=0, columnspan=2, sticky=tk.W, pady=S(0, 12))
        row_pad = dict(pady=S(5))

        # Provider selection
        ttk.Label(frame, text="Provider", style="Dim.TLabel").grid(
            row=1, column=0, sticky=tk.W, **row_pad)
        provider_var = tk.StringVar(value=self._settings.get("ai_provider", PROVIDER_ANTHROPIC))
        provider_combo = ttk.Combobox(frame, textvariable=provider_var, state="readonly",
                                       values=[PROVIDER_ANTHROPIC, PROVIDER_GOOGLE], width=20)
        provider_combo.grid(row=1, column=1, sticky=tk.W, padx=S(12, 0), **row_pad)

        # Anthropic key
        ttk.Label(frame, text="Anthropic API Key", style="Dim.TLabel").grid(
            row=2, column=0, sticky=tk.W, **row_pad)
        anth_key = self._settings.get("anthropic_api_key", "")
        anth_var = tk.StringVar(value=anth_key)
        anth_entry = ttk.Entry(frame, textvariable=anth_var, width=44, show="•")
        anth_entry.grid(row=2, column=1, sticky=tk.W, padx=S(12, 0), **row_pad)

        # Google key
        ttk.Label(frame, text="Google Gemini Key", style="Dim.TLabel").grid(
            row=3, column=0, sticky=tk.W, **row_pad)
        goog_key = self._settings.get("google_api_key", "")
        goog_var = tk.StringVar(value=goog_key)
        goog_entry = ttk.Entry(frame, textvariable=goog_var, width=44, show="•")
        goog_entry.grid(row=3, column=1, sticky=tk.W, padx=S(12, 0), **row_pad)

        # Model override (optional)
        ttk.Label(frame, text="Model (optional)", style="Dim.TLabel").grid(
            row=4, column=0, sticky=tk.W, **row_pad)
        model_var = tk.StringVar(value=self._settings.get("ai_model", ""))
        ttk.Entry(frame, textvariable=model_var, width=44).grid(
            row=4, column=1, sticky=tk.W, padx=S(12, 0), **row_pad)

        # Default model hint
        def _update_hint(*args):
            p = provider_var.get()
            hint_label.config(text=f"Default: {DEFAULT_MODELS.get(p, '')}")
        hint_label = ttk.Label(frame, text="", style="Faint.TLabel")
        hint_label.grid(row=5, column=1, sticky=tk.W, padx=S(12, 0))
        provider_var.trace_add("write", _update_hint)
        _update_hint()

        # Ultra mode PERSISTENT DEFAULT — initialized from settings.yaml,
        # NOT the session value: the 🚀 header button toggles the session
        # only, and saving unrelated settings here must not accidentally
        # persist a session-only ultra toggle.
        ultra_var = tk.BooleanVar(value=_read_persisted_ultra_mode())
        ttk.Checkbutton(
            frame, variable=ultra_var,
            text=f"Ultra Mode 預設 default — ({GOOGLE_MODEL_ULTRA}, Google only)",
        ).grid(row=6, column=0, columnspan=2, sticky=tk.W, pady=S(14, 0))
        ttk.Label(
            frame, style="Faint.TLabel", wraplength=S(520), justify=tk.LEFT,
            text="持久預設，影響 codegen/review/evolution/Pine (成本較高)。"
                 "臨時切換請用聊天區 🚀 按鈕 (session-only).",
        ).grid(row=7, column=0, columnspan=2, sticky=tk.W, pady=S(2, 0))

        # Buttons
        btn_frame = ttk.Frame(frame)
        btn_frame.grid(row=8, column=0, columnspan=2, sticky=tk.E, pady=S(18, 0))

        def _save():
            provider = provider_var.get()
            ak = anth_var.get().strip()
            gk = goog_var.get().strip()
            model = model_var.get().strip()
            ultra = bool(ultra_var.get())

            self._settings["ai_provider"] = provider
            self._settings["anthropic_api_key"] = ak
            self._settings["google_api_key"] = gk
            self._settings["ai_model"] = model
            self._settings["ultra_mode"] = ultra
            self._update_ultra_button()  # keep the chat-header toggle in sync

            _save_ai_settings(provider=provider, anthropic_key=ak,
                              google_key=gk, model=model, ultra_mode=ultra)

            # Reset client so it picks up new settings
            if self._chat_client:
                self._chat_client.close()
                self._chat_client = None

            self.set_status(f"設定已儲存 Settings saved. Provider: {provider}")
            dialog.destroy()

        ttk.Button(btn_frame, text="Cancel", command=dialog.destroy).pack(
            side=tk.LEFT, padx=S(0, 8))
        ttk.Button(btn_frame, text="Save", style="Accent.TButton",
                   command=_save).pack(side=tk.LEFT)
        place_dialog(dialog, self.root)

    def _reset_chat(self):
        """Clear chat display and reset conversation."""
        self.chat_display.config(state=tk.NORMAL)
        self.chat_display.delete("1.0", tk.END)
        self.chat_display.config(state=tk.DISABLED)
        if self._chat_client:
            self._chat_client.reset()
        self._append_chat("system",
                          "New chat started. Describe your trading strategy idea.\n"
                          "Example: '寫一個RSI反轉策略' or 'Create a dual MA crossover strategy'")

    def _save_chat_session(self):
        """Save current chat conversation to a JSON file."""
        if not self._chat_client or not self._chat_client.conversation:
            messagebox.showinfo("Save Chat", "No conversation to save.")
            return

        chat_dir = os.path.join("data", "chats")
        os.makedirs(chat_dir, exist_ok=True)

        default_name = f"chat_{datetime.now().strftime('%Y%m%d_%H%M%S')}.json"
        path = filedialog.asksaveasfilename(
            initialdir=chat_dir,
            defaultextension=".json",
            filetypes=[("JSON", "*.json")],
            initialfile=default_name,
        )
        if not path:
            return

        import json
        session = {
            "conversation": self._chat_client.conversation,
            "display_text": self._build_display_text(),
            "provider": self._settings.get("ai_provider", "anthropic"),
            "model": self._chat_client.model if self._chat_client else "",
            "saved_at": datetime.now().isoformat(),
        }
        with open(path, "w", encoding="utf-8") as f:
            json.dump(session, f, indent=2, ensure_ascii=False)
        self.set_status(f"Chat saved: {os.path.basename(path)}")
        _log(f"Chat session saved to {path}")

    def _load_chat_session(self):
        """Load a saved chat conversation from a JSON file."""
        chat_dir = os.path.join("data", "chats")
        os.makedirs(chat_dir, exist_ok=True)

        path = filedialog.askopenfilename(
            initialdir=chat_dir,
            filetypes=[("JSON", "*.json"), ("All", "*.*")],
        )
        if not path:
            return

        import json
        try:
            with open(path, "r", encoding="utf-8") as f:
                session = json.load(f)
        except (json.JSONDecodeError, OSError) as e:
            messagebox.showerror("Load Chat", f"Failed to load: {e}")
            return

        # Ensure chat client exists with matching provider
        saved_provider = session.get("provider", "anthropic")
        if not self._chat_client or self._settings.get("ai_provider") != saved_provider:
            if not self._ensure_chat_client():
                return

        # Restore conversation history
        self._chat_client.conversation = session.get("conversation", [])

        # Rebuild display from conversation (filters system messages)
        display_text = self._build_display_text()
        self.chat_display.config(state=tk.NORMAL)
        self.chat_display.delete("1.0", tk.END)
        if display_text:
            if not display_text.endswith("\n\n"):
                display_text = display_text.rstrip("\n") + "\n\n"
            self.chat_display.insert(tk.END, display_text)
        self.chat_display.see(tk.END)
        self.chat_display.config(state=tk.DISABLED)

        n_msgs = len(self._chat_client.conversation)
        self.set_status(f"已載入對話 Chat loaded: {os.path.basename(path)} ({n_msgs} msgs)")
        _log(f"Chat session loaded from {path} ({n_msgs} messages)")

        # Ask AI to summarize its understanding of the conversation
        if n_msgs > 0:
            self._send_context_recap()

    def _send_context_recap(self):
        """After loading a chat session, ask the AI to summarize its understanding."""
        if not self._chat_client:
            return

        # Recap size gate: skip when the conversation is already large.  A
        # recap re-sends the entire history just to get a summary back, so on
        # long sessions the cost outweighs the benefit.
        gate = int(self._settings.get("recap_token_gate", 30) or 30)
        n_msgs = len(self._chat_client.conversation)
        if n_msgs > gate:
            self._append_chat(
                "system",
                f"略過上下文回顧 Skipping recap "
                f"({n_msgs} messages > recap_token_gate={gate}; "
                f"would be expensive on long sessions).",
            )
            return

        self._append_chat("system", "正在回顧對話上下文 Recapping conversation context...",
                          transient=True)
        self.btn_send.config(state=tk.DISABLED)

        recap_model = model_for_tier(
            self._settings.get("ai_provider", PROVIDER_ANTHROPIC), "light")

        def _worker():
            try:
                response = self._chat_client.send_message(
                    CHAT_RECAP_PROMPT, call_site="recap", model=recap_model)
                # Remove the recap prompt from conversation so it doesn't pollute saves.
                # send_message appends user + assistant, remove both and just keep assistant.
                conv = self._chat_client.conversation
                # Find and remove the recap user message (second to last)
                if len(conv) >= 2 and conv[-2].get("role") == "user":
                    conv.pop(-2)
                self.root.after(0, lambda: self._on_recap_response(response))
            except Exception as e:
                _log(f"Recap error: {e}")
                # Remove the failed user message too
                conv = self._chat_client.conversation
                if conv and conv[-1].get("role") == "user":
                    conv.pop()
                self.root.after(0, lambda err=str(e): self._on_recap_error(err))

        threading.Thread(target=_worker, daemon=True).start()

    def _on_recap_response(self, response: str):
        """Handle the context recap response."""
        self._remove_last_system_line()
        self._append_chat("assistant", f"📋 對話回顧 Context Recap:\n{response}")
        self.btn_send.config(state=tk.NORMAL)

    def _on_recap_error(self, err: str):
        """Handle recap error — not critical, just log it."""
        self._remove_last_system_line()
        self.set_status(f"Context recap failed: {err}", "error")
        self.btn_send.config(state=tk.NORMAL)

    _AUTO_CHAT_PATH = os.path.join("data", "chats", "_last_session.json")

    def _build_display_text(self) -> str:
        """Build display text from conversation history only (no system messages)."""
        if not self._chat_client or not self._chat_client.conversation:
            return ""
        provider = self._settings.get("ai_provider", PROVIDER_ANTHROPIC)
        ai_name = "Gemini" if provider == PROVIDER_GOOGLE else "Claude"
        parts = []
        for msg in self._chat_client.conversation:
            role = msg.get("role", "")
            content = msg.get("content", "")
            if role == "user":
                parts.append(f"You: {content}")
            elif role == "assistant":
                parts.append(f"{ai_name}: {content}")
        return "\n\n".join(parts)

    def _auto_save_chat(self):
        """Auto-save current conversation for next startup."""
        if not self._chat_client or not self._chat_client.conversation:
            return
        import json
        os.makedirs(os.path.dirname(self._AUTO_CHAT_PATH), exist_ok=True)
        session = {
            "conversation": self._chat_client.conversation,
            "display_text": self._build_display_text(),
            "provider": self._settings.get("ai_provider", "anthropic"),
            "model": self._chat_client.model if self._chat_client else "",
            "saved_at": datetime.now().isoformat(),
        }
        try:
            with open(self._AUTO_CHAT_PATH, "w", encoding="utf-8") as f:
                json.dump(session, f, indent=2, ensure_ascii=False)
        except OSError:
            pass

    def _on_closing(self):
        """Handle window close: auto-save chat, drop the quote link, destroy."""
        self._auto_save_chat()
        self._shutdown_link()
        try:
            self.root.destroy()
        except Exception:
            pass
        _safe_log("[HEADLESS] root.destroy done")

    # ══════════════════════════════════════════════════════════════
    #  SELF-UPDATE
    # ══════════════════════════════════════════════════════════════

    def _check_for_updates_bg(self):
        """Background: query GitHub Releases, surface a banner if newer.

        Runs on a daemon thread. Any network failure is silently ignored —
        the app must work fully offline. UI updates are marshalled back to
        the main thread via root.after.
        """
        try:
            release = updater.get_latest_release()
        except Exception:
            return
        if release is None:
            return
        if not updater.is_newer(release.version, APP_VERSION):
            return
        self.root.after(0, self._on_update_available, release)

    def _on_update_available(self, release):
        """Main thread: show the 'update available' banner."""
        self._latest_release = release
        self.update_banner_var.set(
            f"🆕 v{release.version} 更新可用 available — "
            f"點此更新 click to update")

    def _is_bot_running(self) -> bool:
        """True while a live/regime bot is deployed (blocks updates)."""
        return bool(self._live_runner
                    and self._live_runner.state != LiveState.IDLE)

    def _start_update(self):
        """Entry point for the Update button / banner click.

        Refuses while a bot is running, confirms with the user, then downloads
        and applies the update (the app exits when the swap script launches).
        """
        if self._is_bot_running():
            messagebox.showwarning(
                "更新 Update",
                "請先停止所有機器人\nStop all running bots first.")
            return

        # Self-update only works in the packaged app. From a source checkout
        # the swap would robocopy over the repo — refuse with a clear note.
        if not getattr(sys, "frozen", False):
            messagebox.showinfo(
                "更新 Update",
                "自我更新僅在打包版本中可用\n"
                "Self-update is only available in the packaged app "
                "(you are running from source).")
            return

        release = self._latest_release
        if release is None:
            # No startup result yet (offline, or check still running) — probe
            # once synchronously so the manual button always does something.
            self.set_status("檢查更新中 Checking for updates...")
            try:
                release = updater.get_latest_release()
            except Exception:
                release = None
            self.set_status("就緒 Ready")
            if release is None:
                messagebox.showinfo(
                    "更新 Update",
                    "無法連線至更新伺服器\nCould not reach the update server.")
                return
            if not updater.is_newer(release.version, APP_VERSION):
                messagebox.showinfo(
                    "更新 Update",
                    f"已是最新版本 v{APP_VERSION}\n"
                    f"You are on the latest version.")
                return
            self._latest_release = release

        notes = release.notes.strip()
        if len(notes) > 800:
            notes = notes[:800] + "\n…"
        proceed = messagebox.askyesno(
            "更新 Update",
            f"發現新版本 New version available: v{release.version}\n"
            f"目前版本 Current: v{APP_VERSION}\n\n"
            f"{notes}\n\n"
            f"下載並更新？程式將重新啟動。\n"
            f"Download and update now? The app will restart.")
        if not proceed:
            return

        self._run_update_download(release)

    def _run_update_download(self, release):
        """Show a modal progress dialog and stream the release download.

        On success calls updater.launch_update, which launches the detached
        swap script and exits the process. On failure closes the dialog and
        shows an error.
        """
        dlg = tk.Toplevel(self.root)
        dlg.title("更新 Update")
        dlg.resizable(False, False)
        dlg.transient(self.root)
        dlg.grab_set()
        apply_window_theme(dlg)

        frame = ttk.Frame(dlg, padding=S(22, 18, 22, 18))
        frame.pack(fill=tk.BOTH, expand=True)
        ttk.Label(frame, text=f"下載中 Downloading v{release.version}…",
                  style="Section.TLabel").pack(anchor=tk.W, pady=S(0, 12))
        pbar = ttk.Progressbar(frame, mode="determinate", maximum=100,
                               length=S(420))
        pbar.pack(fill=tk.X, pady=S(0, 8))
        pct_var = tk.StringVar(value="0%")
        ttk.Label(frame, textvariable=pct_var, style="Dim.TLabel").pack(anchor=tk.W)
        place_dialog(dlg, self.root)

        # Disable the update button so the flow can't be re-triggered.
        self.btn_update.config(state=tk.DISABLED)

        def progress_cb(done, total):
            if total > 0:
                pct = int(done * 100 / total)
                self.root.after(0, lambda: (pbar.config(value=pct),
                                            pct_var.set(f"{pct}%  "
                                                        f"({done // 1024} / "
                                                        f"{total // 1024} KB)")))
            else:
                self.root.after(0, lambda: pct_var.set(f"{done // 1024} KB"))

        def worker():
            try:
                # launch_update calls os._exit(0) after launching the swap
                # script (os._exit so the process dies even from this daemon
                # thread — sys.exit would only kill the thread). The process
                # ends here on success, so nothing after this runs.
                updater.launch_update(
                    release.download_url, release.version, progress_cb,
                    checksum_url=release.checksum_url)
            except SystemExit:
                # Dead code now (os._exit raises nothing), but harmless — kept
                # so a future revert to sys.exit doesn't swallow the exit here.
                raise
            except Exception as exc:  # pragma: no cover - network/IO failure
                self.root.after(0, lambda err=exc: self._on_update_failed(
                    dlg, err))

        threading.Thread(target=worker, daemon=True).start()

    def _on_update_failed(self, dlg, err):
        """Main thread: tear down the progress dialog and report failure."""
        try:
            dlg.destroy()
        except Exception:
            pass
        self.btn_update.config(state=tk.NORMAL)
        messagebox.showerror(
            "更新 Update",
            f"更新失敗 Update failed:\n{err}")

    # ══════════════════════════════════════════════════════════════
    #  EXISTING BACKTEST METHODS (unchanged logic)
    # ══════════════════════════════════════════════════════════════

    def _set_period(self, days):
        self.end_var.set(datetime.now().strftime("%Y%m%d"))
        self.start_var.set((datetime.now() - timedelta(days=days)).strftime("%Y%m%d"))

    def _toggle_settings(self):
        """Show/hide backtest settings panel."""
        if self._settings_visible:
            self._settings_frame.pack_forget()
            self.btn_toggle_settings.config(text="▶ 設定 Settings")
            self._settings_visible = False
        else:
            self._settings_frame.pack(fill=tk.X, pady=S(10, 0))
            self.btn_toggle_settings.config(text="▼ 設定 Settings")
            self._settings_visible = True

    def _on_symbol_changed(self):
        """Auto-set point value when symbol changes and clear cached bars."""
        symbol = self.symbol_var.get()
        cfg = SYMBOL_CONFIG.get(symbol)
        if cfg:
            self.pv_var.set(str(cfg["pv"]))
        self._raw_bars = []

    def _show_strategy_source(self):
        """Show source code of the selected strategy in a popup window."""
        name = self.strategy_var.get()
        cls = STRATEGIES.get(name)
        if not cls:
            return
        try:
            source = inspect.getsource(cls)
            filepath = inspect.getfile(cls)
        except (OSError, TypeError):
            # AI-generated: try saved file first, then memory
            saved = self._strategy_store.load_source(cls.__name__)
            if saved:
                source = saved
                filepath = f"(saved: strategies/{cls.__name__})"
            elif self._ai_strategy_source and cls is self._ai_strategy_cls:
                source = self._ai_strategy_source
                filepath = "(AI generated — unsaved)"
            else:
                messagebox.showerror("錯誤", f"無法取得 {name} 的原始碼")
                return
        win = tk.Toplevel(self.root)
        win.title(f"原始碼 — {name}")
        apply_window_theme(win)
        place_dialog(win, self.root, 960, 720)
        wrap, text = themed_scrolled_text(
            win, wrap=tk.NONE, font=FONTS.get("mono") or ("Consolas", 10))
        wrap.pack(fill=tk.BOTH, expand=True, padx=S(14), pady=S(14))
        text.insert(tk.END, f"# {filepath}\n\n{source}")
        text.config(state=tk.DISABLED)

    def _enable_buttons(self):
        """Re-enable buttons after a run completes."""
        if self._quote_connected:
            self.btn_api.config(state=tk.NORMAL)
            self.btn_deploy.config(state=tk.NORMAL)
        self.btn_tv.config(state=tk.NORMAL)
        self.btn_taifex.config(state=tk.NORMAL)

    def _disable_buttons(self):
        """Disable buttons during a run."""
        self.btn_api.config(state=tk.DISABLED)
        self.btn_tv.config(state=tk.DISABLED)
        self.btn_taifex.config(state=tk.DISABLED)
        self.btn_deploy.config(state=tk.DISABLED)

    # ── COM Login ──

    def _ensure_reply_watch(self) -> ReplyChannelWatch:
        """The one login diagnostic. GUI and headless share ``root.after``."""
        watch = getattr(self, "_reply_watch", None)
        if watch is not None:
            return watch
        watch = ReplyChannelWatch(
            schedule=self.root.after,
            cancel=self._cancel_reply_after,
            log_error=_log_reply_error,
            log_info=_log,
            notify=_notify_reply_silent,
            probe=self._probe_reply_connected,
            on_silent=self._poller_silent_due,
        )
        self._reply_watch = watch
        return watch

    def _cancel_reply_after(self, token) -> None:
        self.root.after_cancel(token)

    def _arm_reply_channel_watch(self, user_id: str) -> None:
        """Schedule the diagnostics. Never raises into ``_do_login``."""
        try:
            self._ensure_reply_watch().arm(user_id)
        except Exception as exc:
            _log_reply_error(
                "[CONN] reply-channel watch arm failed: "
                f"[{type(exc).__name__}] {exc}")

    def _note_reply_channel(self, kind: str) -> None:
        """Main-thread cancel of the reply-silent watch after a reply event.

        OnConnect and OnComplete end that watch. This does not cancel
        the Quote→Ready timer: OnSolaceReplyConnection and OnComplete
        are not a 3003. Only Ready cancels that timer.
        """
        label = str(kind) if kind is not None else ""
        watch = getattr(self, "_reply_watch", None)
        if watch is not None:
            try:
                watch.note_reply(label)
            except Exception as exc:
                _log_reply_error(
                    "[CONN] reply watch cancel failed: "
                    f"[{type(exc).__name__}] {exc}")
        poller = getattr(self, "_reply_poller", None)
        if poller is not None:
            try:
                poller.note_reply_event(label)
            except Exception as exc:
                _log_reply_error(
                    "[CONN] reply poll event failed: "
                    f"[{type(exc).__name__}] {exc}")

    def _reply_machine(self):
        host = getattr(self, "_link_host", None)
        if host is None:
            return None
        return host.machine

    def _ensure_reply_poller(self) -> ReplyLinkPoller:
        poller = getattr(self, "_reply_poller", None)
        if poller is not None:
            return poller
        poller = ReplyLinkPoller(
            self._reply_machine,
            read=self._read_reply_link,
            connect=self._connect_reply_for_poll,
            notify=_notify_reply_silent,
            log_error=_log_reply_error,
            log_info=_log,
            reschedule_silent=self._rearm_reply_silent,
        )
        self._reply_poller = poller
        return poller

    def _rearm_reply_silent(self) -> None:
        watch = getattr(self, "_reply_watch", None)
        if watch is not None:
            watch.rearm_silent()

    def _poller_silent_due(self) -> None:
        """60s timer. Alerts once per episode with no reply event.

        A poll of IsConnectedByID==1 does not cancel this. Only
        OnConnect, OnComplete, or OnNewData does.
        """
        poller = getattr(self, "_reply_poller", None)
        if poller is None:
            _log_reply_error(
                "[CONN] REPLY CHANNEL SILENT — no reply READY within 60s")
            _notify_reply_silent(
                "[CONN] REPLY CHANNEL SILENT — no reply READY within 60s")
            return
        poller.consider_silent(_taipei_now(), force=True)

    def _note_real_order_sent(self) -> None:
        """Start a silent episode from this real order. Never raises."""
        poller = getattr(self, "_reply_poller", None)
        if poller is None:
            return
        try:
            poller.note_order_sent(_taipei_now())
        except Exception as exc:
            _log_reply_error(
                "[CONN] reply order episode failed: "
                f"[{type(exc).__name__}] {exc}")

    def _read_reply_link(self) -> int:
        user_id = self.login_user_var.get().strip()
        return int(self._read_is_connected_by_id(user_id))

    def _read_is_connected_by_id(self, user_id: str):
        return _broker.read_is_connected_by_id(user_id)

    def _connect_reply_for_poll(self, user_id: str):
        """One ConnectByID from the poller, through the machine port.

        The poller has already been permitted by the link machine. The
        SKCOM call lives on that port. Logs the return code. No logout.
        """
        machine = self._reply_machine()
        port = getattr(machine, "port", None) if machine is not None else None
        if port is None:
            return None
        code = port.connect_reply(user_id)
        _log_connect_by_id_result(code)
        return code

    def _start_reply_poller(self) -> None:
        """60s poll after the link machine exists. Never raises."""
        try:
            poller = self._ensure_reply_poller()
            poller.note_login(_taipei_now())
            self._schedule_reply_poll()
        except Exception as exc:
            _log_reply_error(
                "[CONN] reply poller start failed: "
                f"[{type(exc).__name__}] {exc}")

    def _schedule_reply_poll(self) -> None:
        token = getattr(self, "_reply_poll_token", None)
        if token is not None:
            try:
                self.root.after_cancel(token)
            except Exception:
                pass
        self._reply_poll_token = self.root.after(
            int(REPLY_POLL_S * 1000), self._on_reply_poll)

    def _on_reply_poll(self) -> None:
        self._reply_poll_token = None
        poller = getattr(self, "_reply_poller", None)
        if poller is not None and poller.stopped:
            return
        try:
            self._poll_reply_link("60s")
        finally:
            poller = getattr(self, "_reply_poller", None)
            if poller is not None and poller.stopped:
                return
            try:
                self._schedule_reply_poll()
            except Exception:
                pass

    def _poll_reply_link(self, cause: str) -> None:
        """Read IsConnectedByID and apply it. Never raises into the caller.

        The entry gate and the backoff timer run in ``finally``, so a
        raising read cannot leave entries un-gated or the poll unscheduled.
        """
        try:
            poller = getattr(self, "_reply_poller", None)
            if poller is None:
                return
            _log_debug(f"[CONN] reply poll ({cause})")
            poller.poll(_taipei_now())
        except Exception as exc:
            _log_reply_error(
                "[CONN] reply poll failed: "
                f"[{type(exc).__name__}] {exc}")
        finally:
            try:
                self._apply_link_gate()
            except Exception as exc:
                _log_reply_error(
                    "[CONN] reply gate failed: "
                    f"[{type(exc).__name__}] {exc}")
            try:
                self._schedule_reply_backoff()
            except Exception as exc:
                _log_reply_error(
                    "[CONN] reply backoff schedule failed: "
                    f"[{type(exc).__name__}] {exc}")

    def _schedule_reply_backoff(self) -> None:
        poller = getattr(self, "_reply_poller", None)
        if poller is None:
            return
        delay = poller.pending_delay_s(_taipei_now())
        token = getattr(self, "_reply_backoff_token", None)
        if token is not None:
            try:
                self.root.after_cancel(token)
            except Exception:
                pass
            self._reply_backoff_token = None
        if delay is None:
            return
        self._reply_backoff_token = self.root.after(
            max(0, int(delay * 1000)), self._on_reply_backoff)

    def _on_reply_backoff(self) -> None:
        self._reply_backoff_token = None
        try:
            self._poll_reply_link("backoff")
        finally:
            # The poll helper re-arms too. This still runs when that
            # helper itself raises, so the after-chain cannot die here.
            try:
                self._apply_link_gate()
            except Exception:
                pass
            try:
                self._schedule_reply_backoff()
            except Exception:
                pass

    def _probe_reply_connected(self, user_id: str):
        """One IsConnectedByID read, 30s after login. Logged only.

        Not a link-machine tick and not a reconnect. The value is not
        applied to order gating. The 60s poll is a separate read.
        """
        return self._read_is_connected_by_id(user_id)

    def _manual_login(self):
        """Login button handler — reads credentials from the form."""
        if not _com_available:
            self.login_status_var.set("COM不可用 COM unavailable")
            return
        if self._logged_in:
            self.login_status_var.set("已登入 Already logged in")
            return

        user_id = self.login_user_var.get().strip()
        password = self.login_pass_var.get().strip()
        if not user_id or not password:
            self.login_status_var.set("請輸入帳號密碼 Enter credentials")
            return

        self.btn_login.config(state=tk.DISABLED)
        self._do_login(user_id, password)

    def _do_login(self, user_id: str = "", password: str = ""):
        """Perform COM login with given credentials."""
        if not user_id:
            user_id = self.login_user_var.get().strip()
        if not password:
            password = self.login_pass_var.get().strip()

        try:
            authority_flag = self._settings.get("authority_flag", 0)

            log_dir = os.path.join(project_root, "CapitalLog_Backtest")
            os.makedirs(log_dir, exist_ok=True)
            _broker.set_log_path(log_dir)

            if authority_flag:
                _broker.set_authority(authority_flag)

            _log(f"登入中 Logging in as {_redact_acct(user_id)}...")
            self.set_status("登入中 Logging in...")
            self.login_status_var.set("登入中...")

            code = _broker.login_set_quote(user_id, password, "Y")
            if code != 0 and not (2000 <= code < 3000):
                msg = _return_code_text(code)
                _log(f"登入失敗 LOGIN FAILED: code={code} {msg}")
                if code == 1097:
                    _log("提示: 請確認已安裝群益API憑證 (從券商網站下載安裝)")
                    _log("Hint: Ensure Capital API certificate is installed (download from broker website)")
                self.set_status(f"登入失敗 Login failed: {msg}", "error")
                self.login_status_var.set(f"登入失敗 {msg}")
                self.btn_login.config(state=tk.NORMAL)
                self._pending_api_fetch = False
                self._enable_buttons()
                return
            self._logged_in = True
            _log(f"登入成功 LOGIN OK (code={code})")
            self.login_status_var.set("登入成功 Logged in")

            reply_code = _broker.connect_by_id(user_id)
            _log_connect_by_id_result(reply_code)
            # Timers only. A failure here must not abort the rest of login.
            self._arm_reply_channel_watch(user_id)
            code = _broker.enter_monitor_long()
            _log(f"進入報價監控 EnterMonitorLONG: code={code}")

            # Initialize order service for real trading
            if skO is not None:
                try:
                    _broker.initialize_order()
                    cert_ok = self._verify_order_cert("startup", user_id)
                    _broker.get_user_account()
                    cert_code = getattr(self, "_last_cert_code", None)
                    if cert_ok and not getattr(
                            self, "_cert_sign_reread_pending", False):
                        _log("委託服務初始化 Order service initialized "
                             f"(cert verified, ReadCertByID={cert_code})")
                    elif cert_ok:
                        _log("委託服務初始化 Order service initialized "
                             f"(ReadCertByID={cert_code}; waiting for Order.log sign result)")
                    else:
                        _log("委託服務初始化 Order service initialized "
                             f"(cert not verified, ReadCertByID={cert_code})")
                except Exception as e:
                    _log(f"委託服務初始化失敗 Order service init failed: {e}")

            # The registered SKCOM this process loaded (#489).
            try:
                self._capital_api_version = _broker.api_version(user_id)
            except Exception:
                self._capital_api_version = ""
            _log("群益API 版本 Capital API version: "
                 f"{self._capital_api_version or '?'}")

            self.set_status("連線中 Connecting...")
            self._adopt_link_machine()
            self._start_reply_poller()
            self.root.after(3000, self._check_connection)

        except Exception as e:
            _log(f"初始化錯誤 Init error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
            self.set_status(f"錯誤 Error: {e}", "error")
            self.login_status_var.set(f"錯誤 Error")
            self.btn_login.config(state=tk.NORMAL)
            self._pending_api_fetch = False
            self._enable_buttons()

    def _check_connection(self):
        try:
            ic = _broker.is_quote_connected()
            if ic == 1:
                self._set_quote_connected(True, "_check_connection(IsConnected==1)")
                self.btn_api.config(state=tk.NORMAL)
                self.btn_deploy.config(state=tk.NORMAL)
                self.btn_login.config(state=tk.DISABLED)
                self.set_status("已連線 Connected - Ready", "ok")
                self._set_conn_dot("ok")
                self.login_status_var.set("已連線 Connected")
                if self._pending_api_fetch:
                    self._pending_api_fetch = False
                    self.root.after(100, self._do_fetch_api)
            elif not self._quote_connected:
                self.root.after(2000, self._check_connection)
        except Exception as e:
            _log(f"連線檢查錯誤: [{type(e).__name__}] {e}\n{traceback.format_exc()}")

    # ── Data fetch ──

    def _do_fetch_api(self):
        """Fetch from Capital API. Requires login first."""
        self._data_source = "API"

        if not self._quote_connected:
            self.set_status("請先登入 Please login first")
            self.login_status_var.set("請先登入 Login required")
            return

        symbol = self.symbol_var.get().strip()
        if not symbol:
            return

        strategy_cls = STRATEGIES.get(self.strategy_var.get())
        if not strategy_cls:
            return
        kline_type = strategy_cls.kline_type
        minute_num = strategy_cls.kline_minute
        start_date = self.start_var.get().strip()
        end_date = self.end_var.get().strip()

        # Split into adaptive chunks (API returns max ~316 bars per request)
        try:
            chunks = self._fetcher.start_api_fetch(
                symbol, kline_type, minute_num, start_date, end_date)
        except ValueError:
            self.set_status("日期格式錯誤 Date format error (YYYYMMDD)")
            return

        self._disable_buttons()
        _log(f"分段查詢 Fetching in {len(chunks)} chunks: {start_date}~{end_date}")
        self._fetch_next_chunk()

    def _consume_evo_fetch_cb(self):
        """Pop the evolution fetch callback (one-shot), or None."""
        cb = self._evo_fetch_cb
        self._evo_fetch_cb = None
        return cb

    def _arm_evo_fetch_deadline(self):
        """Arm the one evolution-fetch deadline. No callback means manual.

        Later chunks of the same fetch see the timer already set and
        do not arm another. Success, error, and expiry cancel it.
        """
        if self._evo_fetch_cb is None or self._evo_fetch_timer_id:
            return
        self._evo_fetch_timer_id = self.root.after(
            int(EVO_FETCH_TIMEOUT_S * 1000), self._on_evo_fetch_timeout)

    def _cancel_evo_fetch_deadline(self):
        """Drop the evolution-fetch deadline. A manual fetch has none."""
        token = self._evo_fetch_timer_id
        self._evo_fetch_timer_id = None
        if not token:
            return
        try:
            self.root.after_cancel(token)
        except Exception:
            pass

    def _on_evo_fetch_timeout(self):
        """The one deadline expired: fail clean and ignore a late complete.

        Log the chunk in flight, reset the fetcher, retire the token,
        then cb(False) through the existing consume path. No backtest.
        """
        self._evo_fetch_timer_id = None
        pending = self._fetcher.next_chunk()
        if pending is None:
            n, total = 0, 0
        else:
            n, total = pending.chunk_index + 1, pending.total_chunks
        _log(
            "演化查詢逾時 EVO fetch timeout: "
            f"chunk {n}/{total} after {EVO_FETCH_TIMEOUT_S:g}s")
        self.set_status(
            f"演化查詢逾時 EVO fetch timeout: chunk {n}/{total}", "error")
        self._fetcher.reset()
        self._evo_fetch_token += 1
        # One rule: a timed-out evolution fetcher stays poisoned for the
        # rest of the process. This fetch still ends with cb(False).
        self._evo_fetch_poisoned = True
        cb = self._consume_evo_fetch_cb()
        if cb:
            cb(False)

    def _fetch_next_chunk(self, token=None):
        """Fetch the next chunk of KLine data via COM API."""
        if token is not None and token != self._evo_fetch_token:
            return
        # Poisoned evolution fetches fail here, before request_kline.
        # No evolution callback means a manual fetch: that path is unchanged.
        if (self._evo_fetch_cb is not None
                and getattr(self, "_evo_fetch_poisoned", False)):
            self._fetcher.reset()
            cb = self._consume_evo_fetch_cb()
            if cb:
                cb(False)
            return
        chunk = self._fetcher.next_chunk()
        if chunk is None:
            _log(f"全部完成 All chunks fetched: {self._fetcher.total_bar_count} total KLine strings")
            self._cancel_evo_fetch_deadline()
            if token is not None:
                self._evo_fetch_token += 1
            cb = self._consume_evo_fetch_cb()
            if cb:
                cb(True)
            else:
                self._run_backtest()
            return

        n = chunk.chunk_index + 1
        total = chunk.total_chunks
        self.set_status(f"查詢中 Fetching chunk {n}/{total}: {chunk.start_date}~{chunk.end_date}")
        sym = self._fetcher.symbol
        sym_note = f" (via {chunk.kline_symbol})" if chunk.kline_symbol != sym else ""
        _log(f"請求K線 [{n}/{total}] {sym}{sym_note} type={chunk.kline_type} "
             f"{chunk.start_date}~{chunk.end_date} min={chunk.minute_num}")

        if self._evo_fetch_cb is not None:
            self._evo_fetch_req_token = self._evo_fetch_token
            self._arm_evo_fetch_deadline()
        else:
            self._evo_fetch_req_token = None

        try:
            code = _broker.request_kline(
                chunk.kline_symbol, chunk.kline_type, chunk.session,
                chunk.trade_session, chunk.start_date, chunk.end_date,
                chunk.minute_num)

            if code != 0:
                msg = _return_code_text(code)
                _log(f"請求結果 Result: code={code} {msg}")
                if code >= 3000:
                    self.set_status(f"錯誤 Error: {msg}", "error")
                    self._enable_buttons()
                    self._cancel_evo_fetch_deadline()
                    if self._evo_fetch_cb is not None:
                        self._evo_fetch_token += 1
                    cb = self._consume_evo_fetch_cb()
                    if cb:
                        cb(False)
                    return
                # 0 < code < 3000 still has no completion. The evolution
                # deadline, when one is armed, is what ends that wait.

        except Exception as e:
            _log(f"查詢錯誤 Fetch error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
            self._enable_buttons()
            self._cancel_evo_fetch_deadline()
            if self._evo_fetch_cb is not None:
                self._evo_fetch_token += 1
            cb = self._consume_evo_fetch_cb()
            if cb:
                cb(False)

    def _do_fetch_taifex(self):
        """Fetch daily bars from TAIFEX public API (no account needed)."""
        strategy_cls = STRATEGIES.get(self.strategy_var.get())
        if not strategy_cls:
            self.set_status("請選擇策略 Select a strategy")
            return

        symbol = self.symbol_var.get().strip()
        cfg = SYMBOL_CONFIG.get(symbol)
        if not cfg or "taifex_id" not in cfg:
            self.set_status(f"TAIFEX不支援此商品 Unsupported symbol: {symbol}")
            return

        commodity_id = cfg["taifex_id"]
        prefix = cfg["prefix"]

        # Warn if strategy uses intraday bars
        if strategy_cls.kline_type != 4:
            if not messagebox.askokcancel(
                "TAIFEX僅有日K TAIFEX Daily Only",
                f"TAIFEX僅提供日K線資料。\n"
                f"目前策略使用 {strategy_cls.kline_minute} 分K。\n"
                f"是否仍要使用日K回測？\n\n"
                f"TAIFEX only provides daily bars.\n"
                f"Current strategy uses {strategy_cls.kline_minute}-min bars.\n"
                f"Continue with daily bars anyway?",
            ):
                return

        # Parse date range from GUI
        try:
            start_str = self.start_var.get().strip()
            end_str = self.end_var.get().strip()
            start_date = datetime.strptime(start_str, "%Y%m%d").date()
            end_date = datetime.strptime(end_str, "%Y%m%d").date()
        except ValueError:
            self.set_status("日期格式錯誤 Invalid date format (YYYYMMDD)")
            return

        # Reuse in-memory bars if same source + symbol
        if (self._data_source.startswith("TAIFEX") and self._raw_bars
                and self._raw_bars_key == (symbol, 4, 1)):
            _log("重新使用TAIFEX資料 Re-using TAIFEX data with date filter")
            self._execute_backtest(list(self._raw_bars))
            return

        # Check local cache
        cache_path = get_cache_path("taifex", f"{commodity_id}_daily", ".csv")
        if cache_covers_range(cache_path, start_date, end_date):
            _log(f"載入TAIFEX快取 Loading cached: {cache_path.name}")
            bars = load_bars_csv(cache_path, symbol=prefix, interval=86400)
            if bars:
                self._data_source = f"TAIFEX ({cache_path.name})"
                self._raw_bars_key = (symbol, 4, 1)
                _log(f"載入完成 Loaded {len(bars)} bars from cache")
                self._execute_backtest(bars)
                return

        # Fetch from TAIFEX API in background thread
        self._disable_buttons()
        self.set_status(f"從TAIFEX下載中... Downloading from TAIFEX ({start_date} ~ {end_date})")
        _log(f"開始下載TAIFEX資料 Fetching {commodity_id} from {start_date} to {end_date}")

        def _fetch():
            try:
                def _progress(cur, total):
                    self.root.after(0, lambda c=cur, t=total:
                        self.set_status(f"TAIFEX下載中 {c}/{t} chunks..."))

                bars = fetch_futures_daily(
                    commodity_id, start_date, end_date,
                    symbol=prefix, price_multiplier=1,
                    on_progress=_progress,
                )

                def _done():
                    if not bars:
                        self.set_status("TAIFEX無資料 No data returned")
                        self._enable_buttons()
                        return
                    # Save to cache (merge with existing)
                    existing = load_bars_csv(cache_path, symbol=prefix, interval=86400)
                    if existing:
                        seen = {b.dt for b in bars}
                        merged = bars + [b for b in existing if b.dt not in seen]
                        merged.sort(key=lambda b: b.dt)
                    else:
                        merged = bars
                    save_bars_csv(merged, cache_path)
                    _log(f"TAIFEX下載完成 {len(bars)} bars fetched, {len(merged)} total cached")
                    self._data_source = f"TAIFEX ({commodity_id})"
                    self._raw_bars_key = (symbol, 4, 1)
                    self._execute_backtest(merged)

                self.root.after(0, _done)
            except Exception as e:
                self.root.after(0, lambda err=e: [
                    _log(f"TAIFEX錯誤 Error: {err}"),
                    self.set_status(f"TAIFEX錯誤: {err}", "error"),
                    self._enable_buttons(),
                ])

        threading.Thread(target=_fetch, daemon=True).start()

    def _do_fetch_tv(self):
        """Use TradingView data: local CSV first, re-use in-memory, or download live."""
        strategy_cls = STRATEGIES.get(self.strategy_var.get())
        if not strategy_cls:
            self.set_status("請選擇策略 Select a strategy")
            return

        # Fast re-run: reuse TV bars already in memory (e.g. date range change)
        symbol = self.symbol_var.get().strip()
        if (self._data_source.startswith("TradingView") and should_reuse_bars(
            self._raw_bars, self._raw_bars_key,
            symbol, strategy_cls.kline_type, strategy_cls.kline_minute,
        )):
            _log("重新使用TV資料 Re-using TV data with date filter")
            self._execute_backtest(list(self._raw_bars))
            return

        # Always fetch fresh data from TradingView (skip stale CSV cache)
        if _tv_available:
            _log("從TradingView下載最新資料 Fetching fresh data from TradingView...")
            self._fetch_tradingview_live()
            return

        self.set_status("無資料 No local CSV and tvDatafeed not installed.")
        self._enable_buttons()


    def _fetch_tradingview_live(self):
        """Download fresh data from TradingView API."""
        strategy_cls = STRATEGIES.get(self.strategy_var.get())
        if not strategy_cls:
            return

        kt = strategy_cls.kline_type
        km = strategy_cls.kline_minute
        tv_interval_name = TV_INTERVALS.get((kt, km))
        if not tv_interval_name:
            self.set_status(f"TradingView不支援此週期 Unsupported interval: type={kt} min={km}")
            self._enable_buttons()
            return

        tv_interval = getattr(TvInterval, tv_interval_name)
        raw_symbol = self.symbol_var.get().strip()
        tv_symbol = resolve_tv_symbol(raw_symbol)
        interval = INTERVAL_SECONDS.get((kt, km), 14400)

        self._data_source = "TradingView (live)"
        self._disable_buttons()
        self.set_status(f"從TradingView下載 Fetching from TradingView: {tv_symbol} {tv_interval_name}...")

        _log(f"TradingView下載 Fetching {tv_symbol}@TAIFEX interval={tv_interval_name} n_bars=5000")

        def _tv_worker():
            try:
                df, err = fetch_tv_dataframe(tv_symbol, "TAIFEX", tv_interval)
                self.root.after(
                    0, lambda d=df, e=err: self._on_tv_fetch_done(
                        d, e, tv_symbol, interval))
            except Exception as exc:
                tb = traceback.format_exc()
                self.root.after(
                    0, lambda err=exc, tb=tb: self._on_tv_fetch_error(err, tb))

        threading.Thread(target=_tv_worker, daemon=True).start()

    def _on_tv_fetch_done(self, df, err, tv_symbol, interval):
        """Apply a completed TradingView fetch on the Tk thread."""
        if err:
            _log(f"TradingView錯誤 {err.message}")
            self.set_status(f"TradingView錯誤 {err.message}", "error")
            self._enable_buttons()
            return
        try:
            result = tv_dataframe_to_bars(df, symbol=tv_symbol, interval=interval)
            if not result.ok:
                _log(f"TradingView無資料 {result.error}")
                self.set_status("TradingView無資料 No data")
                self._enable_buttons()
                return

            if result.source_tz:
                _log(f"時區校正 Timezone: detected {result.source_tz}, converted to Asia/Taipei")

            bars = result.bars
            _log(f"TradingView完成 Got {len(bars)} bars: {bars[0].dt} ~ {bars[-1].dt}")
            self._execute_backtest(bars)

        except Exception as e:
            self._on_tv_fetch_error(e, traceback.format_exc())

    def _on_tv_fetch_error(self, error, tb):
        _log(f"TradingView錯誤 TV error: [{type(error).__name__}] {error}\n{tb}")
        self.set_status(f"TradingView錯誤: {error}", "error")
        self._enable_buttons()

    # ── Backtest execution ──

    def _on_chunk_complete(self, token=None):
        """Called after each KLine chunk completes. Fetches next chunk or runs backtest."""
        # A completion from an abandoned evolution fetch carries the token
        # captured when that request was issued. Expiry bumps the token,
        # so this one is stale: no callback and no backtest.
        if token is not None and token != self._evo_fetch_token:
            return
        self._fetcher.advance_chunk()
        if not self._fetcher.chunks_done:
            if token is None:
                self.root.after(500, self._fetch_next_chunk)
            else:
                self.root.after(
                    500, lambda tok=token: self._fetch_next_chunk(tok))
        else:
            self._cancel_evo_fetch_deadline()
            if token is not None:
                self._evo_fetch_token += 1
            cb = self._consume_evo_fetch_cb()
            if cb:
                cb(True)
            else:
                self._run_backtest()

    def _get_strategy_interval(self) -> int:
        strategy_cls = STRATEGIES.get(self.strategy_var.get())
        if not strategy_cls:
            return 14400
        kt = strategy_cls.kline_type
        km = strategy_cls.kline_minute
        return INTERVAL_SECONDS.get((kt, km), 14400)

    def _run_backtest(self):
        """Called after all KLine data arrives from COM API."""
        _log(f"解析K線資料 Parsing {self._fetcher.total_bar_count} KLine strings...")
        bars = self._fetcher.get_api_bars()
        if bars:
            _log(f"API資料 Parsed {len(bars)} API bars: {bars[0].dt} ~ {bars[-1].dt}")
        else:
            _log("API資料 Parsed 0 API bars")

        self._execute_backtest(bars)

    def _execute_backtest(self, bars: list[Bar]):
        if not bars:
            self.set_status("無資料 No data")
            self._enable_buttons()
            return

        # Store raw bars for re-running with different date ranges
        self._raw_bars = bars
        strategy_cls = STRATEGIES.get(self.strategy_var.get())
        if strategy_cls:
            sym = self.symbol_var.get().strip()
            self._raw_bars_key = (sym, strategy_cls.kline_type, strategy_cls.kline_minute)

        # Apply date filter from GUI
        try:
            start_str = self.start_var.get().strip()
            end_str = self.end_var.get().strip()
            before = len(bars)
            bars = filter_bars_by_date(bars, start_str, end_str)
            if bars and len(bars) < before:
                _log(f"日期篩選 Date filter: {before} -> {len(bars)} bars "
                     f"({bars[0].dt} ~ {bars[-1].dt})")
        except ValueError:
            pass

        # Notify user if data range is shorter than requested
        if bars:
            actual_start = bars[0].dt.strftime("%Y%m%d")
            actual_end = bars[-1].dt.strftime("%Y%m%d")
            req_start = self.start_var.get().strip()
            req_end = self.end_var.get().strip()
            if actual_start != req_start or actual_end != req_end:
                _log(f"資料範圍修正 Data range adjusted: {actual_start} ~ {actual_end}")
                ok = self._confirm(
                    "資料範圍不足 Insufficient Data Range",
                    f"要求範圍 Requested: {req_start} ~ {req_end}\n"
                    f"實際範圍 Available: {actual_start} ~ {actual_end}\n"
                    f"共 {len(bars)} bars\n\n"
                    f"是否繼續回測？Continue with available data?",
                )
                if not ok:
                    self.set_status("已取消 Cancelled")
                    self._enable_buttons()
                    return
                # Update date fields so re-run won't show popup again
                self.start_var.set(actual_start)
                self.end_var.set(actual_end)

        if not bars:
            self.set_status("篩選後無資料 No data after date filter")
            self._enable_buttons()
            return

        # Read parameters
        try:
            point_value = int(self.pv_var.get())
            initial_balance = int(self.balance_var.get())
        except ValueError as e:
            self.set_status(f"參數錯誤 Param error: {e}", "error")
            self._enable_buttons()
            return

        strategy_cls = STRATEGIES.get(self.strategy_var.get())
        if not strategy_cls:
            self.set_status("請選擇策略 Select a strategy")
            self._enable_buttons()
            return

        strategy = strategy_cls()
        # next_open = entries fill at the next bar's open, so TP/SL can hit
        # on the same bar as the entry (matches TV strategy.entry() default,
        # enables same-bar enter+exit). Live mode keeps the on_close broker
        # default as a synchronous placeholder mechanism for the
        # real_entry_price race, but passes entry_fill_price = the partial
        # bar's open to on_bar_close, so the placeholder PRICE matches this
        # next_open fill exactly (LiveRunner._entry_fill_price).
        # See SimulatedBroker class docstring for the full model.
        engine = BacktestEngine(strategy, point_value=point_value, fill_mode="next_open")

        _log(f"開始回測 Running backtest: {len(bars)} bars, "
             f"balance={initial_balance:,}, point_value={point_value}")
        self.set_status("回測中 Running backtest...")

        def _backtest_worker():
            try:
                result = engine.run(bars)
                self.root.after(0, lambda: self._on_backtest_done(result, bars, initial_balance))
            except Exception as e:
                tb = traceback.format_exc()
                # Capture via default args — Python 3.13 deletes `e` after
                # the except block, so a bare lambda closure can't see it.
                self.root.after(0, lambda err=e, tb=tb: self._on_backtest_error(err, tb))

        threading.Thread(target=_backtest_worker, daemon=True).start()

    def _on_backtest_done(self, result, bars, initial_balance):
        """Handle backtest completion on the main thread."""
        # Recalculate metrics with initial balance
        result.metrics = calculate_metrics(
            result.trades, result.equity_curve, initial_balance=initial_balance)

        self._last_result = result
        self._last_bars = bars
        self._display_results(result, bars)

        self._enable_buttons()
        self.btn_export.config(state=tk.NORMAL)
        if result.trades:
            self.btn_review.config(state=tk.NORMAL)
            self.btn_evolution.config(state=tk.NORMAL)
        if _LWC_AVAILABLE and result.trades:
            self.btn_chart_all.config(state=tk.NORMAL)
        self.set_status(
            f"完成 Done: {result.metrics.total_trades} trades, "
            f"win rate {result.metrics.win_rate * 100:.1f}%, "
            f"P&L {result.metrics.total_pnl:+,}")

    def _on_backtest_error(self, error, tb):
        """Handle backtest error on the main thread."""
        _log(f"回測錯誤 Backtest error:\n{tb}")
        self.set_status(f"回測錯誤 Backtest error: {error}", "error")
        self._append_chat("error", f"Backtest runtime error:\n{error}")
        self._enable_buttons()

    def _on_report_filter_changed(self):
        """Re-render the Report tab when the 檢視 View filter changes."""
        result = (self._live_runner.get_result()
                  if self._live_runner and self._live_runner.state != LiveState.IDLE
                  else self._last_result)
        if result is not None:
            self._display_results(result, self._last_bars)

    def _report_cards_row(self, parent, metrics_list) -> None:
        """Row of equal-width headline metric cards (label / value / sub)."""
        row = ttk.Frame(parent)
        row.pack(fill=tk.X)
        last = len(metrics_list) - 1
        for i, metric in enumerate(metrics_list):
            row.columnconfigure(i, weight=1, uniform="report_card")
            card = StatCard(row, metric.label, value=metric.value,
                            sub=metric.sub or " ")
            card.set_tone(metric.tone if metric.tone in TONE else None)
            card.grid(row=0, column=i, sticky="nsew",
                      padx=(0, S(10) if i < last else 0))

    def _render_report_view(self, title, metrics, trades, regime_info,
                            header_lines, message=None,
                            real_panel=True) -> None:
        """Throttle + coalesce Report-tab rebuilds to at most once per second."""
        self._report_render_latest = (
            title, metrics, trades, regime_info, header_lines, message, real_panel)
        now = time.monotonic()
        elapsed = now - getattr(self, "_report_render_last", 0.0)
        if elapsed >= 1.0:
            self._flush_report_render()
            return
        if getattr(self, "_report_render_pending", False):
            return
        self._report_render_pending = True
        delay_ms = max(1, int((1.0 - elapsed) * 1000))
        self.root.after(delay_ms, self._flush_report_render)

    def _flush_report_render(self) -> None:
        self._report_render_pending = False
        payload = getattr(self, "_report_render_latest", None)
        if payload is None:
            return
        self._report_render_last = time.monotonic()
        (title, metrics, trades, regime_info,
         header_lines, message, real_panel) = payload
        self._render_report_view_now(
            title, metrics, trades, regime_info, header_lines,
            message=message, real_panel=real_panel)

    def _render_report_view_now(self, title, metrics, trades, regime_info,
                               header_lines, message=None,
                               real_panel=True) -> None:
        """Rebuild the Report tab body: headline cards, detail sections,
        real-order subset, per-strategy breakdown. Rendering only — the
        numbers come from src/backtest/report_view.py. ``message`` shows
        a single notice instead of metrics (e.g. empty 實單 view)."""
        from src.backtest.report_view import (
            headline_cards, per_strategy_rows, real_subset, stat_sections)
        body = self.report_body
        for w in body.winfo_children():
            w.destroy()
        pad = dict(padx=S(2, 14))  # right gutter keeps cards off the scrollbar

        ttk.Label(body, text=title, style="Section.TLabel").pack(
            anchor="w", **pad)
        if regime_info:
            ttk.Label(
                body, style="Dim.TLabel",
                text=f"做多 Long: {regime_info['long']}   ·   "
                     f"做空 Short: {regime_info['short']}   ·   "
                     f"現行 Active: {regime_info['active_label']}"
                     f" ({regime_info['active_strategy']})").pack(
                anchor="w", pady=S(2, 0), **pad)
        if header_lines:
            ttk.Label(body, text="\n".join(ln.strip() for ln in header_lines),
                      style="Faint.TLabel",
                      font=FONTS.get("mono_small") or ("Consolas", 9)).pack(
                anchor="w", pady=S(6, 0), **pad)
        if message:
            ttk.Label(body, text=message, style="Empty.TLabel").pack(
                anchor="w", pady=S(16), **pad)
            return

        cards_wrap = ttk.Frame(body)
        cards_wrap.pack(fill=tk.X, pady=S(12, 0), **pad)
        self._report_cards_row(cards_wrap, list(headline_cards(metrics)))

        grids = ttk.Frame(body)
        grids.pack(fill=tk.X, pady=S(10, 0), **pad)
        sections = list(stat_sections(metrics))
        for i, (section_title, section_rows) in enumerate(sections):
            grids.columnconfigure(i, weight=1, uniform="report_section")
            card = ttk.Frame(grids, style="Card.TFrame",
                             padding=S(14, 10, 14, 12))
            card.grid(row=0, column=i, sticky="nsew",
                      padx=(0, S(10) if i < len(sections) - 1 else 0))
            ttk.Label(card, text=section_title,
                      style="Card.Dim.TLabel").pack(anchor="w", pady=S(0, 6))
            table = ttk.Frame(card, style="CardBody.TFrame")
            table.pack(fill=tk.X)
            table.columnconfigure(1, weight=1)
            for r, m in enumerate(section_rows):
                ttk.Label(table, text=m.label, style="Card.TLabel").grid(
                    row=r, column=0, sticky="w", pady=S(2))
                value_lbl = ttk.Label(
                    table, text=m.value, style="Card.TLabel",
                    font=FONTS.get("mono") or ("Consolas", 10))
                if m.tone in TONE:
                    value_lbl.configure(foreground=TONE[m.tone])
                value_lbl.grid(row=r, column=1, sticky="e", pady=S(2))

        rs = real_subset(trades) if real_panel else None
        if rs:
            count, cards = rs
            ttk.Label(body, style="Small.Dim.TLabel",
                      text=f"實單統計 Real-Order Subset ({count} 筆)").pack(
                anchor="w", pady=S(16, 6), **pad)
            real_wrap = ttk.Frame(body)
            real_wrap.pack(fill=tk.X, **pad)
            self._report_cards_row(real_wrap, list(cards))
            ttk.Label(body, style="Faint.TLabel",
                      text="上方總計為模擬全視圖 totals above = simulated "
                           "view, all trades").pack(
                anchor="w", pady=S(6, 0), **pad)

        ps = per_strategy_rows(trades)
        if ps:
            ttk.Label(body, style="Small.Dim.TLabel",
                      text="各策略明細 Per-Strategy Breakdown").pack(
                anchor="w", pady=S(16, 6), **pad)
            tv = ttk.Treeview(body, columns=("strategy", "n", "wr", "pnl"),
                              show="headings", height=len(ps))
            for cid, text, width, anchor, stretch in (
                    ("strategy", "策略 Strategy", 260, "w", True),
                    ("n", "筆數 Trades", 90, "e", False),
                    ("wr", "勝率 WR", 90, "e", False),
                    ("pnl", "損益 P&L", 120, "e", False)):
                tv.heading(cid, text=text, anchor=anchor)
                tv.column(cid, width=S(width), anchor=anchor, stretch=stretch)
            tv.tag_configure("pos", foreground=TONE["good"])
            tv.tag_configure("neg", foreground=TONE["bad"])
            for name, n, wr, pnl in ps:
                tag = "pos" if pnl > 0 else ("neg" if pnl < 0 else "")
                tv.insert("", "end", values=(name, n, wr, f"{pnl:+,}"),
                          tags=(tag,) if tag else ())
            tv.pack(fill=tk.X, pady=S(0, 12), **pad)

    def _display_results(self, result, bars: list[Bar] | None = None):
        # Data source header for the Report tab
        symbol = self.symbol_var.get().strip()
        source = self._data_source or "unknown"
        header_lines = [f" 商品 Symbol:  {symbol}", f" 資料來源 Source:  {source}"]
        if bars:
            is_live = self._live_runner and self._live_runner.state != LiveState.IDLE
            if is_live:
                live_bars = self._live_runner.get_live_bars()
                # Range = the session's full trading period. A resumed session
                # holds trades from long before this process started, so the
                # period comes from started_at + trade history, not the bars
                # currently in memory (issue: report showed only post-restart
                # range while metrics covered months of restored trades).
                period = live_trading_period(
                    self._live_runner.started_at,
                    result.trades,
                    (live_bars[-1].dt.strftime("%Y-%m-%d %H:%M")
                     if live_bars else None),
                )
                if period:
                    header_lines.append(
                        f" 資料範圍 Range:  {period[0]} ~ {period[1]}")
                if live_bars:
                    header_lines.append(
                        f" 本次連線 Live:  {live_bars[0].dt.strftime('%Y-%m-%d %H:%M')} ~ "
                        f"{live_bars[-1].dt.strftime('%Y-%m-%d %H:%M')}")
                    header_lines.append(
                        f" K棒數量 Bars:  {len(live_bars)} 即時 live + "
                        f"{len(bars) - len(live_bars)} 暖機 warmup")
                else:
                    header_lines.append(f" K棒數量 Bars:  {len(bars)} (暖機中 warming up)")
            else:
                header_lines.append(
                    f" 資料範圍 Range:  {bars[0].dt.strftime('%Y-%m-%d %H:%M')} ~ "
                    f"{bars[-1].dt.strftime('%Y-%m-%d %H:%M')}")
                header_lines.append(f" K棒數量 Bars:  {len(bars)}")
        # Show live-specific info
        if self._live_runner and self._live_runner.state != LiveState.IDLE:
            status = self._live_runner.get_status()
            header_lines.append(f" 即時狀態 State:  {status['state']}")
            header_lines.append(f" 1分K / 聚合K  1m/Agg:  {status['bars_1m']} / {status['bars_agg']}")

        # Regime-switching bots report both legs and the active one under a
        # "多空切換 Regime Switching" title, instead of just the active leg's
        # strategy name. Detect the runner type and build the header dict.
        regime_info = self._regime_report_info()
        report_title = ("多空切換 Regime Switching"
                        if regime_info else result.strategy_name)

        # 檢視 View filter: "全部 All" = full simulated view (every trade
        # has a simulated fill); "實單 Real" = the same full report
        # recomputed on only the broker-executed subset (the real panel
        # would duplicate the headline there, so it is hidden).
        if self.report_filter_var.get().startswith("實單"):
            rtrades = [t for t in result.trades
                       if getattr(t, "source", "") == "real"]
            if rtrades:
                req, cum = [], 0
                for t in rtrades:
                    cum += t.pnl
                    req.append(cum)
                rmetrics = calculate_metrics(rtrades, req, initial_balance=0)
                self._render_report_view(
                    f"{report_title} — 實單 Real only", rmetrics, rtrades,
                    regime_info, header_lines, real_panel=False)
            else:
                self._render_report_view(
                    report_title, None, None, regime_info, header_lines,
                    message="(無實單交易 No real-order trades in this result "
                            "— switch 檢視 View back to 全部 All)")
        else:
            self._render_report_view(report_title, result.metrics,
                                     result.trades, regime_info, header_lines)

        self._sync_trade_tree(result.trades, bars)

        self.trade_tree.tag_configure("win", foreground=ROW_TONE["good"])
        self.trade_tree.tag_configure("loss", foreground=ROW_TONE["bad"])

        if self._live_runner and self._live_runner.state != LiveState.IDLE:
            _log(f"即時結果更新 Live results: {result.metrics.total_trades} trades")
        else:
            _log(f"回測完成 Backtest complete: {result.metrics.total_trades} trades")

    @staticmethod
    def _trade_row_values(i, t, bars) -> tuple[tuple, str]:
        """(column values, row tag) for trade number ``i`` (1-based)."""
        bars_held = t.exit_bar_index - t.entry_bar_index
        pnl_str = f"{t.pnl:+,}"
        row_tag = "win" if t.pnl > 0 else "loss"
        # Prefer stored datetimes; fall back to bar index lookup
        entry_dt = t.entry_dt or ""
        exit_dt = t.exit_dt or ""
        if not entry_dt and bars and 0 <= t.entry_bar_index < len(bars):
            entry_dt = bars[t.entry_bar_index].dt.strftime("%Y-%m-%d %H:%M")
        if not exit_dt and bars and 0 <= t.exit_bar_index < len(bars):
            exit_dt = bars[t.exit_bar_index].dt.strftime("%Y-%m-%d %H:%M")
        # Real entry/exit prices from real-order fill confirmation.
        # "--" for paper mode, force-closes, and race-dropped fills
        # so they're visually distinct from valid zero prices.
        real_entry_str = (f"{t.real_entry_price:,}"
                          if t.real_entry_price > 0 else "--")
        real_exit_str = (f"{t.real_exit_price:,}"
                         if getattr(t, "real_exit_price", 0) > 0 else "--")
        source_str = _SOURCE_LABELS.get(getattr(t, "source", ""), "--")
        values = (
            str(i), str(t.tag), str(t.side.value), entry_dt, f"{t.entry_price:,}",
            real_entry_str,
            exit_dt, f"{t.exit_price:,}", real_exit_str,
            pnl_str, str(bars_held),
            source_str,
            getattr(t, "strategy", "") or "--",
        )
        return values, row_tag

    def _sync_trade_tree(self, trades, bars) -> None:
        """Reconcile the Trades tab to ``trades``.

        Rows are keyed by trade number, so the tree's final content always
        equals the computed rows — whatever was shown before (a backtest,
        another bot's session) and whenever a row changes after it was
        first drawn (the real exit price lands seconds after the close,
        issue #92). Unchanged rows are not touched: a live trade close
        costs one insert, not a rebuild, and the selection survives.
        """
        tree = self.trade_tree
        wanted = {f"t{i}": self._trade_row_values(i, t, bars)
                  for i, t in enumerate(trades, 1)}
        for iid in tree.get_children():
            if iid not in wanted:
                tree.delete(iid)
        shown = self._trade_rows
        changed = False
        for iid, row in wanted.items():
            values, row_tag = row
            if not tree.exists(iid):
                tree.insert("", tk.END, iid=iid, values=values, tags=(row_tag,))
                changed = True
            elif shown.get(iid) != row:
                tags = (row_tag, "hover") if "hover" in tree.item(iid, "tags") \
                    else (row_tag,)
                tree.item(iid, values=values, tags=tags)
                changed = True
        self._trade_rows = wanted
        if changed and self._trade_sort_col is not None:
            self._apply_trade_sort()

    def _regime_report_info(self) -> dict | None:
        """Return the regime header dict when the live runner is a
        RegimeSwitchingRunner, else None.

        The dict feeds ``format_report(regime=...)``: both leg names and
        the currently active leg (with its live strategy name).
        """
        runner = self._live_runner
        if runner is None or runner.state == LiveState.IDLE:
            return None
        from src.live.regime_switching_runner import RegimeSwitchingRunner
        if not isinstance(runner, RegimeSwitchingRunner):
            return None
        leg = runner.active_leg
        leg_label = {
            "long": "做多 Long",
            "short": "做空 Short",
            "idle": "閒置 Idle",
        }.get(leg, leg)
        # When idle, the loaded strategy object is only the timeframe
        # donor (its on_bar is never called) — showing its name reads as
        # "Idle (DynamicExitPullbackStrategyV2)", which looks like it's
        # trading. Show a dash instead.
        return {
            "long": runner.long_strategy_name,
            "short": runner.short_strategy_name,
            "active_label": leg_label,
            "active_strategy": runner.strategy.name if leg != "idle" else "—",
        }

    _REGIME_ACTION_LABELS = {
        "deploy_long": "做多 LONG",
        "deploy_long_half": "做多半倉 LONG½",
        "deploy_short": "做空 SHORT",
        "deploy_short_half": "做空半倉 SHORT½",
        "sit_out": "觀望 SIT OUT",
        "hold": "維持 HOLD",
    }

    def _on_results_tab_changed(self, event=None):
        """Auto-refresh the Regime tab whenever it is selected."""
        try:
            sel = self.results_notebook.nametowidget(self.results_notebook.select())
        except (KeyError, tk.TclError):
            return
        if sel is self._regime_tab_frame:
            self._refresh_regime_tab()

    def _regime_vote_paths(self) -> tuple:
        """(regime_vote_path, signal_path, rss_state_file) for the vote
        status display. Prefers the deployed runner's resolved NewsConfig;
        falls back to settings.yaml so the bridges stay inspectable even
        with no bot running (they run independently under n8n)."""
        s = self._settings
        vote_p = _resolve_news_path(s.get("news_regime_vote_path", ""))
        sig_p = _resolve_news_path(s.get("news_signal_path", ""))
        news_cfg = getattr(getattr(self, "_live_runner", None), "_news_cfg", None)
        if news_cfg is not None:
            vote_p = getattr(news_cfg, "regime_vote_path", "") or vote_p
            sig_p = getattr(news_cfg, "signal_path", "") or sig_p
        # The scorer's own default when settings leave it empty.
        rss_p = _resolve_news_path(
            s.get("news_rss_state_file", "") or "data/rss_scorer_state.json")
        return vote_p, sig_p, rss_p

    def _refresh_regime_tab(self) -> None:
        """Rebuild the Regime tab from disk (regime_state.json, history
        CSV, pending vote files + bridge liveness sidecars). Rendering
        only — all data shaping lives in the pure modules."""
        import json
        from src.news.vote_status import (
            collect_vote_status, consumed_votes_line, vote_chip)
        from src.regime.switch_logic import upcoming_night_session
        from src.regime.episodes import (
            parse_history, group_episodes, format_votes_cell, trend_text)

        runner = getattr(self, "_live_runner", None)
        regime_info = self._regime_report_info() if runner else None

        # ── external votes: render with or without a running bot ──
        now = _taipei_now()
        sess = upcoming_night_session(now)
        tonight = sess.key if sess else "—"
        vote_p, sig_p, rss_p = self._regime_vote_paths()
        report = collect_vote_status(vote_p, sig_p, rss_p, tonight, now)
        for w in self._votes_grid.winfo_children():
            w.destroy()
        ttk.Label(self._votes_grid, text=f"今晚 tonight → {tonight}",
                  style="Card.Dim.TLabel").grid(
            row=0, column=0, columnspan=4, sticky="w", pady=S(0, 4))
        for i, st in enumerate(report.sources, start=1):
            if not st.known:
                dot_state = "off"
            elif st.stale or st.failing:
                dot_state = "err"
            else:
                dot_state = "ok"
            dot = StatusDot(self._votes_grid, text=st.label, surface="card")
            dot.set_state(dot_state)
            dot.grid(row=i, column=0, sticky="w", padx=S(0, 18), pady=S(2))
            chip = vote_chip(st)
            chip_color = {"trending-up": TONE["good"],
                          "trending-down": TONE["bad"]}.get(st.vote, PALETTE["text_dim"])
            ttk.Label(self._votes_grid, text=chip, style="Card.TLabel",
                      foreground=chip_color).grid(
                row=i, column=1, sticky="w", padx=S(0, 18))
            ctx = st.context
            if st.stale:
                ctx = f"⚠ 停滯 stale — {ctx}" if ctx else "⚠ 停滯 stale"
            ttk.Label(self._votes_grid, text=ctx,
                      style="Card.Dim.TLabel").grid(
                row=i, column=2, sticky="w", padx=S(0, 18))
            ttk.Label(self._votes_grid,
                      text=st.last_check.replace("T", " ")[:16],
                      style="Card.Dim.TLabel").grid(row=i, column=3, sticky="e")
        self._votes_grid.columnconfigure(2, weight=1)

        # ── state json → cards + consumed-votes audit line ──
        state = {}
        if runner is not None:
            state_path = os.path.join(runner.bot_dir, "regime_state.json")
            if os.path.exists(state_path):
                try:
                    with open(state_path, encoding="utf-8") as f:
                        state = json.load(f)
                    if not isinstance(state, dict):
                        state = {}
                except (OSError, json.JSONDecodeError, ValueError):
                    state = {}
        consumed = consumed_votes_line(state.get("last_features"))
        self.regime_consumed_var.set(
            f"上次分類 last classified {state.get('last_assessed', '—')} · "
            f"消耗投票 consumed: {consumed}" if consumed else "")

        self._render_regime_cards(regime_info, state)

        # ── switching log: episode-grouped Treeview ──
        tree = self.regime_tree
        tree.delete(*tree.get_children())
        if runner is None or regime_info is None:
            return
        csv_path = os.path.join(runner.bot_dir, "regime_history.csv")
        rows = []
        if os.path.exists(csv_path):
            try:
                with open(csv_path, newline="", encoding="utf-8") as f:
                    rows = list(csv.reader(f))
            except OSError:
                rows = []
        legs = {}
        for name, leg in ((regime_info.get("long"), "long"),
                          (regime_info.get("short"), "short")):
            if name:
                legs[str(name)] = leg
        episodes = group_episodes(parse_history(rows), legs.get)
        leg_txt = {"long": "▲ 做多 LONG", "short": "▼ 做空 SHORT",
                   "idle": "— 觀望 IDLE", "unknown": "◆ 其他 OTHER"}
        for ep in reversed(episodes):
            span = ep.start[5:] + (" →" if ep.open else f" → {ep.end[5:]}")
            label = f"{leg_txt.get(ep.leg, ep.leg)} · {span}"
            if ep.strategy:
                label += f" · {ep.strategy}"
            iid = tree.insert(
                "", "end", text=label,
                values=(f"{len(ep.sessions)} 節 sess", "", "", "",
                        f"{ep.pnl:+,.0f}", ep.trades or ""),
                open=bool(ep.open or ep.leg != "idle"),
                tags=(f"ep_{ep.leg}",))
            for srow in reversed(ep.sessions):
                trend = trend_text(srow)
                if trend and srow.adx:
                    trend += f" ({srow.adx})"
                tree.insert(
                    iid, "end", text="",
                    values=(f"{srow.date[5:]} {srow.slot}", trend,
                            srow.decision or "", format_votes_cell(srow.votes),
                            "" if srow.pnl is None else f"{srow.pnl:+,.0f}",
                            "" if srow.trades is None else srow.trades),
                    tags=(("day",) if srow.slot == "DAY" else ()))

    def _render_regime_cards(self, regime_info, state: dict) -> None:
        """Fill the three status cards; placeholder text when no regime
        bot is running."""
        from src.regime.manager import _regime_label as regime_label
        active_main, active_sub, active_lbl = self._regime_card_vars["active"]
        regime_main, regime_sub, _ = self._regime_card_vars["regime"]
        rec_main, rec_sub, _ = self._regime_card_vars["rec"]

        if regime_info is None:
            active_main.set("—")
            active_sub.set("無多空切換機器人 no regime bot running")
            active_lbl.configure(foreground="")
            regime_main.set("—")
            regime_sub.set("")
            rec_main.set("—")
            rec_sub.set("")
            return

        active_main.set(regime_info["active_label"])
        active_sub.set(regime_info["active_strategy"])
        active_lbl.configure(foreground={
            "做多 Long": TONE["good"], "做空 Short": TONE["bad"]}.get(
            regime_info["active_label"], ""))

        feat = state.get("last_features") or {}
        adx = feat.get("adx")
        raw = state.get("raw_regime")
        if raw:
            regime_main.set(regime_label(raw)
                            + (f"  (ADX {adx:.1f})"
                               if isinstance(adx, (int, float)) else ""))
            eff_bits = [f"有效 {regime_label(state.get('effective_regime', 'unknown'))}"]
            if state.get("effective_since"):
                eff_bits.append(f"自 {state['effective_since']}")
            if state.get("pending_label"):
                eff_bits.append(f"待確認 {regime_label(state['pending_label'])}"
                                f" ×{state.get('pending_count', 0)}")
            regime_sub.set(" · ".join(eff_bits))
        else:
            regime_main.set("尚未分類 not classified")
            regime_sub.set("首次分類於夜盤收盤前 first run at night close")

        ns = state.get("next_session") or {}
        if ns:
            rec_main.set(self._REGIME_ACTION_LABELS.get(
                ns.get("action", ""), ns.get("action") or "—"))
            status = (f"已套用 applied {ns.get('executed_at')}"
                      if ns.get("executed") else "待套用 pending")
            rec_sub.set((f"{ns.get('strategy')} · " if ns.get("strategy") else "")
                        + status)
        else:
            rec_main.set("—")
            rec_sub.set("")

    def _copy_trade_selection(self, event=None):
        sel = self.trade_tree.selection()
        if not sel:
            return
        header = [self.trade_tree.heading(c, "text")
                  for c in self.trade_tree["columns"]]
        lines = ["\t".join(header)]
        for iid in sel:
            vals = self.trade_tree.item(iid, "values")
            lines.append("\t".join(str(v) for v in vals))
        self.root.clipboard_clear()
        self.root.clipboard_append("\n".join(lines))

    def _get_selected_trade_index(self) -> int | None:
        sel = self.trade_tree.selection()
        if not sel:
            return None
        values = self.trade_tree.item(sel[0], "values")
        if values:
            return int(values[0]) - 1
        return None

    def _sort_trade_tree(self, col: str):
        """Sort trade tree by column header click (toggle ascending/descending)."""
        if self._trade_sort_col == col:
            self._trade_sort_reverse = not self._trade_sort_reverse
        else:
            self._trade_sort_col = col
            self._trade_sort_reverse = False
        self._apply_trade_sort()

    def _apply_trade_sort(self) -> None:
        """Order the rows by the active sort column (no toggling)."""
        col = self._trade_sort_col
        if col is None:
            return

        # Numeric columns need numeric sorting
        numeric_cols = {"num", "entry_price", "real_entry", "exit_price",
                        "pnl", "bars_held"}

        items = []
        for iid in self.trade_tree.get_children():
            values = self.trade_tree.item(iid, "values")
            items.append((iid, values))

        col_idx = list(self.trade_tree["columns"]).index(col)

        def sort_key(item):
            val = item[1][col_idx]
            if col in numeric_cols:
                # Strip commas and +/- formatting
                cleaned = str(val).replace(",", "").replace("+", "")
                try:
                    return float(cleaned)
                except ValueError:
                    return 0
            return str(val)

        items.sort(key=sort_key, reverse=self._trade_sort_reverse)

        for idx, (iid, _values) in enumerate(items):
            self.trade_tree.move(iid, "", idx)

        # Update heading to show sort direction
        arrow = " ▼" if self._trade_sort_reverse else " ▲"
        col_texts = {
            "num": "#", "tag": "標籤 Tag", "side": "方向 Side",
            "entry_time": "進場時間 Entry Time", "entry_price": "進場價 Entry",
            "real_entry": "實進場 Real Entry",
            "exit_time": "出場時間 Exit Time", "exit_price": "出場價 Exit",
            "pnl": "損益 P&L", "bars_held": "持倉K棒 Bars",
        }
        for c, text in col_texts.items():
            display = text + arrow if c == col else text
            self.trade_tree.heading(c, text=display)

    def _chart_kwargs(self) -> dict:
        return dict(bb_period=20, bb_std=2.0)

    def _show_chart_all(self):
        # Live-updating chart when bot is running on native TF
        if (self._live_runner and self._live_runner.state == LiveState.RUNNING
                and self.chart_tf_var.get() == "Native"):
            self._show_live_chart()
            return
        bars, result, show_trades = self._get_chart_data()
        if not result or not bars:
            return
        strategy_name = self.strategy_var.get()
        trades = list(result.trades) if show_trades else []
        # Append timeframe label in live mode
        if self._live_runner and self._live_runner.state in (LiveState.RUNNING, LiveState.STOPPED):
            strategy_name = f"{strategy_name} [{self.chart_tf_var.get()}]"
        kwargs = self._chart_kwargs()
        threading.Thread(
            target=self._run_chart, daemon=True,
            args=(list(bars), trades, strategy_name, None, kwargs),
        ).start()

    def _get_chart_data(self):
        """Return (bars, result, show_trades) from live runner or backtest.

        In live mode, the Chart TF dropdown selects the timeframe:
        - "Native" = strategy-interval bars with trade markers
        - Other = re-aggregated from 1m bars, no trade markers
        """
        if self._live_runner and self._live_runner.state in (LiveState.RUNNING, LiveState.STOPPED):
            result = self._live_runner.get_result()
            tf_label = self.chart_tf_var.get()
            interval = LIVE_CHART_TIMEFRAMES.get(tf_label)
            if interval is None:
                # Native — strategy-interval bars with trades
                return self._live_runner.get_bars(), result, True
            # Re-aggregated bars — no trade markers
            return self._live_runner.get_bars_at_interval(interval), result, False
        return self._last_bars, self._last_result, True

    def _run_chart(self, bars, trades, title, focus, kwargs):
        try:
            _log(f"[CHART] Opening: {len(bars)} bars, {len(trades)} trades, focus={focus}")
            if bars:
                b = bars[0]
                _log(f"[CHART] First bar: dt={b.dt} O={b.open} H={b.high} L={b.low} C={b.close} V={b.volume} interval={b.interval}")
                b = bars[-1]
                _log(f"[CHART] Last bar:  dt={b.dt} O={b.open} H={b.high} L={b.low} C={b.close} V={b.volume} interval={b.interval}")
            plot_backtest(bars, trades, title=title,
                          focus_trade_index=focus, **kwargs)
            _log("[CHART] Chart closed normally")
        except ImportError as e:
            self.root.after(0, lambda err=str(e): self.set_status(err, "error"))
            _log(f"圖表錯誤 Chart error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
        except Exception as e:
            self.root.after(0, lambda err=e: self.set_status(f"圖表錯誤 Chart error: {err}", "error"))
            _log(f"圖表錯誤 Chart error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")

    def _show_live_chart(self):
        """Open a live-updating chart for the running bot."""
        # Close existing live chart if still open
        if self._live_chart and self._live_chart.is_alive:
            self._live_chart.close()
            self._live_chart = None

        bars = list(self._live_runner.get_bars())
        # Include the aggregator's in-progress bar so the chart's latest bar
        # reflects the CURRENT timeframe, not the one that last finalized
        # (issue #44 — user saw H1 chart stuck an hour behind).
        partial = self._live_runner.get_partial_bar()
        # A partial at/behind the last finalized bar is an orphan-window
        # artefact — appending it makes the series non-ascending, which
        # silently blanks the chart (issue #97).
        if partial is not None and (not bars or partial.dt > bars[-1].dt):
            bars.append(partial)
        result = self._live_runner.get_result()
        trades = list(result.trades)
        strategy_name = self.strategy_var.get()
        kwargs = self._chart_kwargs()

        self._live_chart = LiveChart(
            initial_bars=bars,
            initial_trades=trades,
            title=f"{strategy_name} [Live]",
            bb_period=kwargs.get('bb_period', 20),
            bb_std=kwargs.get('bb_std', 2.0),
        )
        _log(f"[LIVE CHART] Opening: {len(bars)} bars, {len(trades)} trades")
        threading.Thread(
            target=self._run_live_chart, daemon=True,
        ).start()

    def _run_live_chart(self):
        """Run the live chart (blocking, in a daemon thread)."""
        try:
            self._live_chart.run()
            _log("[LIVE CHART] Chart closed normally")
        except Exception as e:
            _log(f"[LIVE CHART] Error: {e}")
            _log(traceback.format_exc())
        finally:
            self.root.after(0, self._on_live_chart_closed)

    def _on_live_chart_closed(self):
        """Cleanup when live chart window is closed."""
        self._live_chart = None

    def _report_issue(self):
        """Collect debug data into a zip and open GitHub new issue page."""
        import webbrowser
        from version import APP_VERSION

        bot_dir = None
        if self._live_runner and hasattr(self._live_runner, "bot_dir"):
            bot_dir = self._live_runner.bot_dir

        strategy = self.strategy_var.get() if hasattr(self, "strategy_var") else "N/A"
        symbol = self._live_runner.symbol if self._live_runner else "N/A"
        mode = getattr(self, "_trading_mode", "N/A")
        position = self._get_signed_position() if self._live_runner else 0
        strategy_code = getattr(self, "_strategy_code", None)

        report = build_bug_report(
            bot_dir=bot_dir,
            strategy=strategy,
            symbol=symbol,
            mode=mode,
            position=position,
            strategy_code=strategy_code,
            app_version=APP_VERSION,
        )

        if report is None:
            messagebox.showinfo("Report Issue",
                                "沒有可用的除錯資料\nNo debug data available.\n\n"
                                "Deploy a bot first to generate logs.")
            return

        webbrowser.open(report.issue_url)
        try:
            os.startfile(os.path.dirname(os.path.abspath(report.zip_path)))
        except Exception:
            pass

        _log(f"Bug report zip: {report.zip_path} ({report.files_added} files)")
        self._live_log_msg(
            f"已建立除錯包 Bug report created: {os.path.basename(report.zip_path)} "
            f"({report.files_added} files)", "status")

    def _do_export(self):
        result = self._live_runner.get_result() if self._live_runner and self._live_runner.state != LiveState.IDLE else self._last_result
        if not result or not result.trades:
            return
        path = filedialog.asksaveasfilename(
            defaultextension=".csv", filetypes=[("CSV", "*.csv")],
            initialfile=f"backtest_trades_{datetime.now().strftime('%Y%m%d_%H%M')}.csv")
        if path:
            export_trades_csv(result.trades, path)
            self.set_status(f"已匯出 Exported: {path}")
            _log(f"匯出交易 Exported trades to {path}")

    # Threshold (characters) above which AI Review switches from a single-shot
    # to multi-message chunked mode. 600_000 chars ≈ 150K tokens (≈ 4 chars/token),
    # comfortable for 1M-context models (Gemini 2.5 Pro, Claude Opus/Sonnet 1M)
    # with room for the strategy source, system prompt, and response.
    # Covers every realistic backtest up to ~5000 trades in single-shot mode;
    # beyond that, chunking automatically engages.
    _REVIEW_SINGLE_SHOT_CHAR_LIMIT = 600_000

    # Trades per batch in chunked mode. Tuned so each batch is roughly
    # 150K chars (37K tokens) — fits comfortably in even 200K-context models.
    _REVIEW_CHUNK_BATCH_SIZE = 1500

    def _build_review_timeframe_line(self, strategy_cls) -> str:
        """Strategy Timeframe + Timezone note (see ``review_payload``)."""
        return review_payload.review_timeframe_line(strategy_cls)

    def _resolve_strategy_source(self, strategy_name: str, strategy_cls) -> str:
        """Resolve the strategy source code for the AI Review context."""
        if self._ai_strategy_source and strategy_name.startswith("AI:"):
            return self._ai_strategy_source
        if strategy_cls:
            source = self._strategy_store.load_source(strategy_cls.__name__)
            if source:
                return source
            try:
                return inspect.getsource(strategy_cls)
            except (TypeError, OSError):
                pass
        return ""

    def _review_trades(self):
        """Feed backtest/live results into AI chat for strategy review.

        Two delivery modes depending on data size:

        - **Single-shot** (default): the entire review context (report +
          timeframe + all trades + strategy source) is sent as one user
          message. Used when the estimated context fits within
          ``_REVIEW_SINGLE_SHOT_CHAR_LIMIT``, which covers every realistic
          backtest up to ~5000 trades.

        - **Chunked**: for backtests whose trade list would overflow the
          single-shot budget (long-horizon 1-min strategies, etc.), trades
          are split into batches of ``_REVIEW_CHUNK_BATCH_SIZE``. The AI
          receives the report/strategy source + the first batch with an
          instruction to acknowledge and wait, each middle batch with the
          same acknowledge-and-wait pattern, and the final batch with an
          explicit instruction to now analyze all trades together. This
          preserves full context no matter how many trades there are.
        """
        payload = self._gather_analysis_payload()
        if payload is None:
            self.set_status("無交易紀錄 No trades to review")
            return
        if not self._ensure_chat_client():
            return
        result, report, timeframe_line, source_section, trade_lines = payload

        # Detect degradation vs previous review round
        cur_pf = result.metrics.profit_factor
        cur_dd = result.metrics.max_drawdown_pct
        degradation_section = review_payload.degradation_section(
            self._last_review_metrics, cur_pf, cur_dd)

        # Save current metrics for next review round comparison
        self._last_review_metrics = {"pf": cur_pf, "dd_pct": cur_dd}

        preamble = review_payload.review_preamble(
            report, timeframe_line, degradation_section)

        self._dispatch_trade_analysis(
            preamble, trade_lines, source_section, len(result.trades),
            label="AI Review: 請分析以下交易紀錄", call_site="trade_review")

    def _gather_analysis_payload(self):
        """Shared data assembly for AI Review and Bot Evolution.

        Returns ``(result, report, timeframe_line, source_section,
        trade_lines)`` or None when there are no trades.
        """
        result = (self._live_runner.get_result()
                  if self._live_runner and self._live_runner.state != LiveState.IDLE
                  else self._last_result)
        if not result or not result.trades:
            return None

        report = format_report(result.strategy_name, result.metrics,
                               trades=result.trades)
        strategy_name = self.strategy_var.get()
        strategy_cls = STRATEGIES.get(strategy_name)
        timeframe_line = self._build_review_timeframe_line(strategy_cls)
        strategy_source = self._resolve_strategy_source(strategy_name, strategy_cls)

        source_section = review_payload.source_section(strategy_source)
        # ALL trade lines — no arbitrary cap; chunked mode handles size.
        trade_lines = review_payload.trade_lines(result.trades)
        return result, report, timeframe_line, source_section, trade_lines

    def _dispatch_trade_analysis(self, preamble: str, trade_lines: list[str],
                                 source_section: str, total_trades: int,
                                 label: str, call_site: str) -> None:
        """Route to single-shot or chunked delivery based on estimated size."""
        trade_block_chars = sum(len(line) + 1 for line in trade_lines)  # +1 for newline
        estimated_total = (
            len(preamble)
            + len("交易明細 Trade Details (XXX trades):\n")
            + trade_block_chars
            + len(source_section)
            + 256  # safety slack
        )

        if estimated_total <= self._REVIEW_SINGLE_SHOT_CHAR_LIMIT:
            self._review_trades_single_shot(
                preamble=preamble,
                trade_lines=trade_lines,
                source_section=source_section,
                total_trades=total_trades,
                label=label, call_site=call_site,
            )
        else:
            self._review_trades_chunked(
                preamble=preamble,
                trade_lines=trade_lines,
                source_section=source_section,
                total_trades=total_trades,
                estimated_chars=estimated_total,
                label=label, call_site=call_site,
            )

    def _review_trades_single_shot(self, preamble: str, trade_lines: list[str],
                                     source_section: str, total_trades: int,
                                     label: str = "AI Review: 請分析以下交易紀錄",
                                     call_site: str = "trade_review") -> None:
        """Send the full AI Review in a single API call."""
        context = review_payload.single_shot_context(
            preamble, trade_lines, source_section, total_trades)

        self._append_chat("user", label + "\n" + context)
        self.btn_send.config(state=tk.DISABLED)
        self._append_chat("system", f"Analyzing {total_trades} trades...",
                          transient=True)

        review_model = model_for_tier(
            self._settings.get("ai_provider", PROVIDER_ANTHROPIC), "heavy",
            ultra_mode=self._settings.get("ultra_mode", False))

        def _worker():
            try:
                response = self._chat_client.send_message(
                    context, call_site=call_site, model=review_model)
                # Replace the trade-dump user turn with a stub so the trade
                # data does not pollute future send_message() calls (issue: AI
                # cost runaway because send_message re-sends full history).
                conv = self._chat_client.conversation
                if len(conv) >= 2 and conv[-2].get("role") == "user":
                    conv[-2]["content"] = (
                        f"[trade review payload — {total_trades} trades, trimmed to save tokens]"
                    )
                self.root.after(0, lambda: self._on_chat_response(response))
            except Exception as e:
                _log(f"Review error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                err_msg = str(e)
                self.root.after(0, lambda: self._on_chat_error(err_msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _review_trades_chunked(self, preamble: str, trade_lines: list[str],
                                 source_section: str, total_trades: int,
                                 estimated_chars: int,
                                 label: str = "AI Review: 請分析以下交易紀錄",
                                 call_site: str = "trade_review") -> None:
        """Send AI Review in multiple user messages when the trade list is too large.

        Flow:
        1. **Part 1** — preamble + timeframe + strategy source + trades 1..N +
           "acknowledge and wait" instruction. The AI is told to reply with a
           single fixed acknowledgement and not provide any analysis yet.
        2. **Middle parts** — only the next batch of trades + the same
           acknowledge-and-wait instruction.
        3. **Final part** — the last batch of trades + an explicit instruction
           that all data has been delivered and the AI should now analyze.

        Only the final assistant response is rendered as the review output;
        intermediate acknowledgements are logged briefly for visibility.
        """
        batch_size = self._REVIEW_CHUNK_BATCH_SIZE
        batches = [
            trade_lines[i:i + batch_size]
            for i in range(0, len(trade_lines), batch_size)
        ]
        K = len(batches)

        # GUI feedback: a single summary bubble rather than repeating every batch
        summary_line = (
            f"{label} "
            f"({total_trades} trades, ~{estimated_chars // 1000}K chars, "
            f"split into {K} parts for API size safety)"
        )
        self._append_chat("user", summary_line)
        self.btn_send.config(state=tk.DISABLED)
        self._append_chat(
            "system",
            f"Sending {total_trades} trades to AI in {K} parts "
            f"({batch_size} trades/part). Final analysis arrives after part {K}."
        )

        review_model = model_for_tier(
            self._settings.get("ai_provider", PROVIDER_ANTHROPIC), "heavy",
            ultra_mode=self._settings.get("ultra_mode", False))

        def _worker():
            try:
                for batch_idx, batch in enumerate(batches, 1):
                    is_first = (batch_idx == 1)
                    is_last = (batch_idx == K)
                    start_n = (batch_idx - 1) * batch_size + 1
                    end_n = min(batch_idx * batch_size, total_trades)
                    batch_text = "\n".join(batch)

                    if is_first:
                        # First part carries ALL metadata (report + timeframe +
                        # strategy source) so the AI has full context from turn 1.
                        msg = (
                            preamble
                            + f"交易明細 Trade Details — Part {batch_idx}/{K} "
                              f"(trades {start_n}–{end_n} of {total_trades}):\n"
                            + batch_text
                            + source_section
                            + f"\n\n**重要 IMPORTANT — Multi-part AI Review**: "
                            f"This is part {batch_idx} of {K}. I will send "
                            f"{K - 1} more batch(es) of trade data before asking "
                            f"for analysis. Please reply with EXACTLY this single "
                            f"line and nothing else:\n"
                            f"`Acknowledged part {batch_idx}/{K}, waiting for part "
                            f"{batch_idx + 1}.`\n"
                            f"Do NOT provide any analysis until you receive the "
                            f"final part."
                        )
                    elif is_last:
                        msg = (
                            f"交易明細 Trade Details — Part {batch_idx}/{K} "
                            f"(trades {start_n}–{end_n} of {total_trades}):\n"
                            + batch_text
                            + f"\n\n**最終批次 FINAL PART — Part {batch_idx}/{K}**. "
                            f"You have now received all {total_trades} trades "
                            f"across {K} parts.\n\n"
                            f"Please provide your complete analysis based on:\n"
                            f"1. The backtest report (performance metrics, sent in part 1)\n"
                            f"2. The strategy source code (sent in part 1)\n"
                            f"3. All {total_trades} individual trades (parts 1..{K})\n\n"
                            f"請根據完整資料分析交易表現並提出優化建議。"
                        )
                    else:
                        msg = (
                            f"交易明細 Trade Details — Part {batch_idx}/{K} "
                            f"(trades {start_n}–{end_n} of {total_trades}):\n"
                            + batch_text
                            + f"\n\n**中間批次 MIDDLE PART {batch_idx}/{K}**. "
                            f"Please reply with EXACTLY this single line and "
                            f"nothing else:\n"
                            f"`Acknowledged part {batch_idx}/{K}, waiting for "
                            f"part {batch_idx + 1}.`\n"
                            f"Do NOT provide any analysis yet."
                        )

                    self.root.after(
                        0,
                        lambda b=batch_idx, k=K:
                            self.set_status(f"AI Review: sending part {b}/{k}...")
                    )

                    response = self._chat_client.send_message(
                        msg, call_site=f"{call_site}_chunk_{batch_idx}/{K}",
                        model=review_model,
                    )

                    # Replace this batch's user turn with a stub so the giant
                    # trade payload doesn't get re-sent on subsequent calls.
                    conv = self._chat_client.conversation
                    if len(conv) >= 2 and conv[-2].get("role") == "user":
                        conv[-2]["content"] = (
                            f"[trade review payload — part {batch_idx}/{K}, "
                            f"trades {start_n}-{end_n} of {total_trades}, "
                            f"trimmed to save tokens]"
                        )

                    if is_last:
                        # Final response is the real analysis
                        self.root.after(0, lambda r=response: self._on_chat_response(r))
                    else:
                        # Log a short ack line for visibility, no big chat bubble.
                        # chat_client appends a "📊 tokens: ..." footer to every
                        # response — surface it here too so per-batch spend is
                        # visible on intermediate acks, not just the final one.
                        lines = response.strip().split("\n")
                        ack_preview = lines[0][:120] if lines else ""
                        token_line = next(
                            (ln for ln in lines if ln.startswith("📊")), "")
                        ack_display = f"[AI Review part {batch_idx}/{K} ack] {ack_preview}"
                        if token_line:
                            ack_display += f"  {token_line}"
                        self.root.after(
                            0,
                            lambda d=ack_display: self._append_chat("system", d),
                        )
            except Exception as e:
                _log(f"Review chunked error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                err_msg = str(e)
                self.root.after(0, lambda: self._on_chat_error(err_msg))

        threading.Thread(target=_worker, daemon=True).start()

    def _bot_evolution(self, auto_run: bool = False):
        """🧬 Bot Evolution — ask the AI for a structured improvement plan.

        ``auto_run=True`` = the weekly Saturday trigger: no dialogs
        (no-new-trades silently skips instead of asking), early stops
        are also reported to Discord since nobody is at the screen.

        Differs from AI Review in two ways: the prompt includes the
        evolution fitness context (composite score, baseline best,
        real-vs-simulated split), and the AI is asked for a concrete
        keep/tune/redesign PLAN with validation and revert criteria —
        not a free-form trade analysis. On-demand counterpart to the
        weekly automatic fitness check.
        """
        key = _evolution_run_key(self)
        if not _evolution_try_begin(key):
            _refuse_overlapping_evolution(self, auto_run=auto_run)
            return
        handed = False
        try:
            payload = self._gather_analysis_payload()
            if payload is None:
                msg = ("🧬 EVO: 無交易紀錄，演化引擎無資料可分析。"
                       "No trades recorded — evolution has no data to analyze.")
                self.set_status("無交易紀錄 No trades for evolution")
                if auto_run:
                    self._append_chat("system", msg)
                    if _discord is not None and _discord.enabled:
                        try:
                            _discord.notify_evolution(msg)
                        except Exception:
                            pass
                try:
                    _persist_evolution_history(
                        _evolution_bot_dir(self),
                        bot=self.strategy_var.get(),
                        class_name=_evolution_class_name(self),
                        final_status="skip",
                        reason_kind="no_trades",
                        reason=msg,
                        ai_calls=0,
                        thresholds_raw=self._settings.get("evolution_gate_raw"),
                    )
                except Exception:
                    pass
                return
            if not self._ensure_chat_client():
                try:
                    _persist_evolution_history(
                        _evolution_bot_dir(self),
                        bot=self.strategy_var.get(),
                        class_name=_evolution_class_name(self),
                        final_status="skip",
                        reason_kind="no_chat_client",
                        reason="chat client unavailable",
                        ai_calls=0,
                        thresholds_raw=self._settings.get("evolution_gate_raw"),
                    )
                except Exception:
                    pass
                return
            result, report, timeframe_line, source_section, trade_lines = payload

            # Exclude trades a previous evolution run already analyzed —
            # re-sending them invites re-justifying changes from the same
            # sample. Aggregate metrics + fitness still cover the full
            # history; only the per-trade list is windowed.
            watermark = None
            live = (self._live_runner is not None
                    and self._live_runner.state != LiveState.IDLE)
            bot_dir = getattr(self._live_runner, "bot_dir", None) if live else None
            if bot_dir:
                from src.evolution.notify import load_watermark
                watermark = load_watermark(bot_dir)
            omitted = _evolution_omitted_count(len(trade_lines), watermark)

            # Design/holdout split (walk-forward discipline): the most recent
            # holdout_days of evidence are WITHHELD from the AI — the plan is
            # designed on the older train window only and validated by
            # backtesting the unseen holdout. The cut rolls forward each
            # cycle, so this week's holdout becomes next week's design data.
            from src.evolution.pipeline import (
                compute_design_cut, design_cutoff_index, plan_sample_rule,
                plan_directives_block)
            knob_note = ""
            _evo_cls = None
            _evo_source = ""
            # Class and source are resolved for both the Saturday run and the
            # manual button. The grid (P2) selects knob settings on either
            # path when the class is eligible. The weekly exclusion settle
            # stays Saturday-only.
            if live and getattr(self._live_runner, "strategy", None) is not None:
                _evo_cls = type(self._live_runner.strategy)
            else:
                _evo_cls = STRATEGIES.get(self.strategy_var.get())
            if _evo_cls is not None:
                _evo_source = self._resolve_strategy_source(
                    self.strategy_var.get(), _evo_cls)
            if auto_run:
                from src.evolution.knobs import saturday_knob_directives_if_eligible
                # D1: the block lists only the knobs this class can rewrite.
                # Fewer than 2 rewritable grid knobs → no MANDATORY block,
                # and the settle below excludes the class before the AI call.
                knob_note = saturday_knob_directives_if_eligible(
                    _evo_cls, _evo_source)
            holdout_days = int(self._settings.get("evolution_holdout_days", 14) or 14)
            cut = compute_design_cut(result.trades, holdout_days)
            # Scan from 0, NOT from the watermark: a watermark saved past the
            # cut (e.g. by a pre-holdout build) would otherwise yield
            # cut_idx == len(trades) and silently destroy the holdout on the
            # full-re-run path (observed: "Holdout (0 trades)" while trade
            # #65 sat in the AI payload).
            cut_idx = (design_cutoff_index(result.trades, 0, cut)
                       if cut else len(result.trades))
            holdout_count = len(result.trades) - cut_idx

            def _remember(final_status, reason_kind, reason="", **extra):
                # History is written after the chat/Discord lines above the
                # call, and this function never raises, so a disk error cannot
                # change those messages or skip the return.
                try:
                    fields = dict(
                        bot=self.strategy_var.get(),
                        class_name=_evolution_class_name(self, _evo_cls),
                        source=_evo_source or "",
                        cut_idx=cut_idx,
                        watermark=watermark,
                        thresholds_raw=self._settings.get("evolution_gate_raw"),
                        final_status=final_status,
                        reason_kind=reason_kind,
                        reason=reason,
                        verdict_text=reason,
                        ai_calls=0,
                    )
                    fields.update(extra)
                    _persist_evolution_history(bot_dir, **fields)
                except Exception as exc:
                    try:
                        _log("evolution history append failed: "
                             f"[{type(exc).__name__}] {exc}")
                    except Exception:
                        pass

            # D1: per-class knob grid. A class with fewer than 2 rewritable
            # grid knobs (or that cannot be read) is excluded from weekly
            # codegen. Every Saturday emits one exclusion line. The same
            # class + source + grid key does not re-record or move the
            # watermark; a new source hash or grid hash is re-evaluated.
            # knob_ineligible_fallback never selects weekly codegen.
            # Eligible classes are untouched. structural_only is the
            # ineligible class that the enabled monthly lane admitted;
            # it must not fall through into weekly codegen, and it must
            # not append the knob-ineligible skip — that attempt
            # continues as the structural run and writes one history line.
            structural_only = False
            if auto_run and _evo_cls is not None:
                from src.evolution.knobs import (
                    normalize_knob_ineligible_fallback, settle_knob_ineligibility)
                _knob_fallback = normalize_knob_ineligible_fallback(
                    self._settings.get("evolution_knob_ineligible_fallback"))
                _knob_settle, _knob_reason = settle_knob_ineligibility(
                    bot_dir, _evo_cls, _evo_source, cut_idx,
                    fallback=_knob_fallback)
                if _knob_settle in ("skip", "recorded"):
                    msg = _knob_reason
                    _log(msg)
                    self._append_chat("system", msg)
                    if _discord is not None and _discord.enabled:
                        try:
                            _discord.notify_evolution(msg)
                        except Exception:
                            pass
                    from src.evolution.structural_lane import (
                        ineligible_structural_divert, lane_config_from_settings)
                    if lane_config_from_settings(self._settings).get("enabled"):
                        structural_only = ineligible_structural_divert(
                            self._settings,
                            fallback=_knob_fallback,
                            bot_id=BacktestApp._structural_bot_id(self),
                            month=_taipei_now().strftime("%Y-%m"),
                            ledger_path=BacktestApp._structural_ledger_path(self),
                        )
                    if not structural_only:
                        _remember("skip", reason_kind="knob_ineligible", reason=msg)
                        return

            if watermark and cut_idx <= omitted:
                # No NEW design-window trades since the last run — the recent
                # trades are all inside the holdout and become design
                # evidence next cycle as the cut rolls forward.
                # D5: a long gap since the last exit is a different skip from
                # "trades are still aging through the holdout". Append the
                # idle line only at/above evolution.idle_warn_days (default 7).
                # 0 disables the line.
                idle = _evolution_idle_notice(
                    result.trades, _taipei_now(),
                    _nonneg_int(
                        self._settings.get("evolution_idle_warn_days", 7), 7))
                idle_suffix = f"\n{idle}" if idle else ""
                if auto_run:
                    msg = (f"🧬 EVO (weekly auto): 訓練窗無新交易（最近 "
                           f"{holdout_days} 天為保留測試集），跳過。"
                           f"No new design-window trades since last evolution "
                           f"({watermark['at']}) — recent trades are in the "
                           f"holdout; skipped.{idle_suffix}")
                    self._append_chat("system", msg)
                    if _discord is not None and _discord.enabled:
                        try:
                            _discord.notify_evolution(msg)
                        except Exception:
                            pass
                    _remember("skip", reason_kind="watermark", reason=msg)
                    return
                # Manual click: allow an explicit full-design-history re-run
                # (the holdout stays withheld either way).
                if not messagebox.askyesno(
                        "Bot Evolution",
                        f"上次演化（{watermark['at']}）後訓練窗沒有新交易\n"
                        f"（最近 {holdout_days} 天為保留測試集，不提供給 AI）。\n"
                        f"No new design-window trades since the last evolution — "
                        f"recent trades are inside the {holdout_days}d holdout.\n\n"
                        f"仍要以完整訓練歷史重新執行嗎？\n"
                        f"Re-run on the full design history anyway? "
                        f"(holdout stays withheld){idle_suffix}"):
                    _remember(
                        "skip", reason_kind="watermark",
                        reason=(
                            f"No new design-window trades since last evolution "
                            f"({watermark['at']}) — re-run declined.{idle_suffix}"))
                    return
                omitted = 0  # full design-history re-run; cut unchanged
            sent_lines = trade_lines[omitted:cut_idx]
            if not sent_lines:
                msg = (f"🧬 EVO: 訓練窗沒有交易（資料太新，全部 "
                       f"{len(trade_lines)} 筆交易都在最近 {holdout_days} 天"
                       f"保留測試集內）。機器人需運行超過 {holdout_days} 天，"
                       f"交易才會進入設計窗供 AI 分析。"
                       f"No design-window trades yet — all {len(trade_lines)} "
                       f"trades are inside the {holdout_days}d holdout. "
                       f"The bot needs to run for >{holdout_days} days before "
                       f"trades age into the design window for AI analysis.")
                self.set_status(
                    "🧬 EVO: 訓練窗沒有交易（資料太新）No design-window trades "
                    "yet — session younger than the holdout.")
                if auto_run:
                    self._append_chat("system", msg)
                    if _discord is not None and _discord.enabled:
                        try:
                            _discord.notify_evolution(msg)
                        except Exception:
                            pass
                else:
                    self._append_chat("system", msg)
                _remember("skip", reason_kind="no_design_window", reason=msg)
                return

            from src.evolution.fitness import MIN_TRADES
            from src.evolution.structural_lane import lane_config_from_settings

            min_design = _nonneg_int(
                self._settings.get("evolution_min_design_trades", MIN_TRADES),
                MIN_TRADES)
            _live_r = getattr(self, "_live_runner", None)
            _snap_bars = (
                list(_live_r.get_bars())
                if (_live_r is not None and hasattr(_live_r, "get_bars"))
                else []
            )
            _snap_pv = (
                int(getattr(_live_r, "point_value", 10) or 10)
                if _live_r is not None else 10)
            _holdout_cut = (
                _snap_bars[-1].dt - timedelta(days=holdout_days)
                if _snap_bars else None)
            _evo = self._settings
            _sample = saturday_sample_decision(
                auto_run=auto_run, live_trades=cut_idx, min_design=min_design,
                fallback_on=_evo.get("evolution_backtest_design_fallback", True),
                has_strategy=_evo_cls is not None,
                structural_only=structural_only,
                lane_on=bool(lane_config_from_settings(_evo).get("enabled")),
                memory_on=bool(
                    _evo.get("evolution_forward_memory_enabled", True) and bot_dir),
            )
            if min_design > 0 and cut_idx < min_design and not _sample["defer_d12"]:
                if not auto_run:
                    self._append_chat(
                        "system",
                        _design_floor_text(cut_idx, min_design, manual=True))
                else:
                    msg = _design_floor_text(cut_idx, min_design)
                    self.set_status(
                        f"🧬 EVO: waiting for sample: {cut_idx}/{min_design}")
                    self._append_chat("system", msg)
                    if _discord is not None and _discord.enabled:
                        try:
                            _discord.notify_evolution(msg)
                        except Exception:
                            pass
                    _remember("skip", reason_kind="min_design_trades", reason=msg)
                    return

            design_known = result.trades[:cut_idx]
            d_eq, d_cum = [], 0
            for t in design_known:
                d_cum += t.pnl
                d_eq.append(d_cum)
            # Same capital base as the fitness composite — a 0 seed would
            # reprint the zero-peak MaxDD% sentinel #119/#120 removed there.
            report = format_report(
                f"{result.strategy_name} — 設計窗 design window (holdout excluded)",
                calculate_metrics(
                    design_known, d_eq,
                    initial_balance=self._evolution_capital_base()))

            evolution_context = self._build_evolution_context(
                result, watermark=watermark, omitted_count=omitted,
                design_upto=cut_idx, holdout_count=holdout_count,
                holdout_days=holdout_days)

            _report_title = (
                f"{result.strategy_name} — 設計窗 design window (holdout excluded)")
            _sample_rule = plan_sample_rule(cut_idx, len(sent_lines))
            _sample_snapshot = {
                "sent_lines": list(sent_lines),
                "sample_rule": _sample_rule,
                "report": report,
                "report_title": _report_title,
                "capital_base": self._evolution_capital_base(),
                "d12": None,
                "memory": None,
            }
            if _sample["defer_d12"]:
                _sample_snapshot["d12"] = {
                    "live_trades": list(result.trades[:cut_idx]),
                    "strategy_cls": _evo_cls,
                    "bars": list(_snap_bars),
                    "min_design_trades": min_design,
                    "holdout_days": holdout_days,
                    "point_value": _snap_pv,
                    "param_overrides": _deployed_constructor_params(_live_r),
                    "auto_run": auto_run,
                    "live_count": cut_idx,
                }
            if _sample["run_memory"]:
                _sample_snapshot["memory"] = {
                    "bot_dir": bot_dir,
                    "bars": list(_snap_bars),
                    "holdout_cut": _holdout_cut,
                    "point_value": _snap_pv,
                }
            self._evo_sample_snapshot = _sample_snapshot

            preamble = (
                f"🧬 Bot Evolution — 策略演化計畫\n"
                f"以下是累積的交易數據與演化適應度評分，請產出一份具體的策略演化計畫。\n"
                f"Below are accumulated trades and the evolution fitness score. "
                f"Produce a concrete Evolution Plan.\n\n"
                f"{evolution_context}"
                f"## Required output structure (MUST FOLLOW)\n"
                f"1. **表現總結 Performance summary** — 2-3 sentences covering the data "
                f"period; if [real] trades exist, compare simulated vs real performance.\n"
                f"2. **有效部分 What's working** — 2-3 aspects that must NOT be changed.\n"
                f"3. **問題診斷 Diagnosis** — the single biggest weakness, with evidence "
                f"from specific trades (cite trade numbers from the list).\n"
                f"4. **演化計畫 Evolution plan** — EXACTLY ONE concrete change: one "
                f"parameter (state old → new value) OR one structural change. MANDATORY: "
                f"scan the trade list and estimate \"removes ~N losers, ~M winners\". "
                f"{_sample_rule}\n"
                f"5. **驗證與回退 Validation & revert** — how to verify the change "
                f"(backtest period, which metric must improve by how much) and the "
                f"condition under which to revert.\n\n"
                f"## Rules\n"
                f"- ONE change maximum. Over-optimization is the #1 cause of strategy "
                f"degradation.\n"
                f"- If metrics are acceptable (PF > 1.3, DD < 25%, WR > 40%), the plan "
                f"is「不修改，繼續運行 no change — keep running」.\n"
                f"- No fabricated statistics — say \"建議回測驗證 backtest to verify\" "
                f"instead.\n"
                f"- Bias toward simplicity: prefer removing conditions over adding them.\n\n"
                f"{plan_directives_block()}\n"
                f"{knob_note}"
                f"## 保留測試集 Holdout (unseen validation data)\n"
                f"The most recent {holdout_days} days of evidence "
                f"({holdout_count} trades) are WITHHELD from everything in this "
                f"message. Your plan will be validated by backtesting on that "
                f"unseen window — design a change that should GENERALIZE, not "
                f"one that chases the most recent trades.\n\n"
                f"{report}\n\n"
                f"{timeframe_line}\n"
            )

            # Auto-pipeline: plan → codegen → A/B validation → verdict in one
            # click. Needs the single-shot path (the plan response must be
            # captured to drive codegen); oversized payloads degrade to the
            # plan-only chunked delivery.
            auto = self._settings.get("evolution_auto_pipeline", True)
            est = (len(preamble) + sum(len(l) + 1 for l in sent_lines)
                   + len(source_section) + 300)
            # The grid does not send the trade payload to a model to pick a
            # setting, so a large payload must not drop an eligible class
            # back onto the plan-only LLM path. The monthly structural
            # turn is a different lane: when it launches, it replaces the
            # grid for this Saturday. A used slot falls through to the grid.
            from src.evolution.grid_search import grid_search_applies
            _use_grid = auto and grid_search_applies(
                _evo_cls, _evo_source,
                self._settings.get("evolution_gate_raw") or {})
            launched = False
            if (auto and est <= self._REVIEW_SINGLE_SHOT_CHAR_LIMIT
                    and _sample["launch"]):
                # The monthly structural turn is a different lane from
                # the knob grid. It uses the same in-process guard
                # (guard_held) and the same history append. A class
                # admitted only because it is knob-ineligible must not
                # fall through into weekly codegen if the launch refuses.
                launched = BacktestApp._maybe_launch_structural(
                    self, preamble, sent_lines, source_section, result,
                    auto_run=auto_run, holdout_days=holdout_days,
                    bot_dir=bot_dir, design_cut_idx=cut_idx,
                    watermark=watermark, source=_evo_source,
                    structural_only=structural_only)
            if launched is True:
                handed = True
            elif launched == "refused" or structural_only:
                # Refusal already appended the one history line and
                # did not start a worker. The finally releases the guard.
                # A reserve failure ("refused") does not run the grid.
                pass
            elif auto and (
                    est <= self._REVIEW_SINGLE_SHOT_CHAR_LIMIT or _use_grid):
                self._start_evolution_pipeline(
                    preamble, sent_lines, source_section, result,
                    auto_run=auto_run, holdout_days=holdout_days,
                    bot_dir=bot_dir, design_cut_idx=cut_idx,
                    watermark=watermark, guard_held=True)
                handed = True
            else:
                if auto:
                    self._append_chat(
                        "system",
                        "EVO: payload too large for the auto-pipeline — "
                        "falling back to plan-only mode.")
                _remember(
                    "skip", reason_kind="plan_only",
                    reason=("payload too large for the auto-pipeline — plan-only mode"
                            if auto else "auto-pipeline disabled — plan-only mode"))
                self._dispatch_trade_analysis(
                    preamble, sent_lines, source_section, len(sent_lines),
                    label="🧬 Bot Evolution: 請產出策略演化計畫", call_site="bot_evolution")
                # Issue #125: plan-only fallback does not parse ``action``,
                # so the watermark stays frozen (does not burn next week's
                # delta). Auto-pipeline saves after action=change.

        finally:
            if not handed:
                _evolution_end(key)

    def _evolution_capital_base(self) -> int:
        """Starting equity the evolution drawdown PERCENTAGE is measured
        against, in TWD (``evolution.capital_base_twd``, default 100k).

        Trade P&L and the equity curves built from it are already TWD
        (``pnl = points * qty * point_value``, point_value 200 for TXF),
        so the base needs no conversion. A 0 / missing value would put
        the metric back on the peak-of-cumulative-P&L basis that scored
        a sinking strategy at a perfect 0.00% (issue #119).
        """
        try:
            base = int(self._settings.get(
                "evolution_capital_base_twd", 100000) or 0)
        except (TypeError, ValueError):
            base = 0
        return base if base > 0 else 100000

    def _build_evolution_context(self, result, watermark: dict | None = None,
                                 omitted_count: int = 0,
                                 design_upto: int | None = None,
                                 holdout_count: int = 0,
                                 holdout_days: int = 0) -> str:
        """Fitness + baseline + source-split context block for Bot Evolution.

        ``omitted_count`` > 0 means the first N trades were already
        analyzed by a previous run and are excluded from the trade list.
        ``design_upto`` caps EVERYTHING in this context (date range,
        aggregates, fitness) to the design window — trades from the
        holdout must not leak into the AI's evidence, not even as
        aggregates. ``holdout_count``/``holdout_days`` describe what was
        withheld.
        """
        lines = ["## 演化現況 Evolution Context"]
        all_trades = result.trades
        trades = (all_trades[:design_upto] if design_upto is not None
                  else list(all_trades))
        first_dt = next((t.entry_dt for t in trades if t.entry_dt), "")
        last_dt = next((t.exit_dt for t in reversed(trades) if t.exit_dt), "")
        if first_dt or last_dt:
            lines.append(f"- 資料期間 Design data range: {first_dt} → {last_dt} "
                         f"({len(trades)} trades)")
        if holdout_count or holdout_days:
            lines.append(
                f"- 保留測試集 Holdout: the most recent {holdout_days}d "
                f"({holdout_count} trades) are WITHHELD from this message — "
                f"your plan is validated there.")

        real = [t for t in trades if getattr(t, "source", "") == "real"]
        if real:
            lines.append(
                f"- 模擬全視圖 Simulated (design window): {len(trades)} trades, "
                f"P&L {sum(t.pnl for t in trades):+,} | "
                f"實單 Real subset: {len(real)} trades, "
                f"P&L {sum(t.pnl for t in real):+,}")

        if omitted_count > 0 and watermark:
            new_trades = trades[omitted_count:]
            lines.append(
                f"- 上次演化 Last evolution: {watermark['at']} — trades "
                f"#1–#{omitted_count} were already analyzed then and are "
                f"OMITTED from the trade list below. The aggregate metrics "
                f"and fitness in this message cover the design window "
                f"(trades #1–#{len(trades)}).")
            lines.append(
                f"- 新交易 New since last evolution: {len(new_trades)} "
                f"trades (#{omitted_count + 1}–#{len(trades)}), "
                f"P&L {sum(t.pnl for t in new_trades):+,} — the trade list "
                f"below contains ONLY these. If a strategy change was "
                f"applied after the last evolution, judge that change on "
                f"these trades.")

        try:
            from src.evolution.notify import (
                score_session_for_notification, load_baseline)
            live = (self._live_runner is not None
                    and self._live_runner.state != LiveState.IDLE)
            # Fitness over design-window trades only (no holdout
            # aggregates). Equity curve rebuilt from those trades.
            fit = score_session_for_notification(
                trades,
                equity_curve=None,
                trading_mode=self._trading_mode if live else "backtest",
                capital_base=self._evolution_capital_base())
            gate_note = (
                "（⚠ 交易數不足30筆，composite 被 gating 為 0 — "
                "結論信心度低 below MIN_TRADES, treat conclusions as "
                "low-confidence）" if fit.gated else "")
            lines.append(
                f"- 適應度 Fitness composite: {fit.composite:.3f} {gate_note}| "
                f"Sortino {fit.sortino:.2f} | PF {fit.profit_factor:.2f} | "
                f"勝率 WR {fit.win_rate*100:.1f}% | "
                # max_drawdown_pct is ALREADY percent (fitness caps at 30.0)
                f"最大回撤 DD {fit.max_drawdown_pct:.1f}% | "
                f"來源 source {fit.source}")
            if live and getattr(self._live_runner, "bot_dir", None):
                baseline = load_baseline(self._live_runner.bot_dir)
                if baseline is not None:
                    lines.append(
                        f"- 歷史最佳 Baseline best composite: "
                        f"{baseline.best_composite:.3f} "
                        f"(recorded {baseline.best_recorded_at})")
        except Exception as e:
            _log(f"evolution context build failed: [{type(e).__name__}] {e}")

        return "\n".join(lines) + "\n\n"

    def _structural_bot_id(self) -> str:
        """Lane identity from the symbol and the strategy name. Not a bot list."""
        from src.evolution.structural_lane import sanitize_bot_id
        runner = getattr(self, "_live_runner", None)
        symbol = str(getattr(runner, "symbol", "") or "")
        name = ""
        try:
            name = str(self.strategy_var.get() or "")
        except Exception:
            name = ""
        cls_name = ""
        strat = getattr(runner, "strategy", None)
        if strat is not None:
            cls_name = type(strat).__name__
        raw = "_".join(part for part in (symbol, name or cls_name) if part)
        return sanitize_bot_id(raw)

    def _structural_ledger_path(self):
        """Shared lane ledger. Empty config uses data/evolution/, not settings."""
        from src.evolution.structural_lane import lane_config_from_settings
        cfg = lane_config_from_settings(getattr(self, "_settings", {}) or {})
        raw = str(cfg.get("ledger_path") or "").strip()
        if raw:
            return Path(raw)
        return Path(project_root) / "data" / "evolution" / "structural_lane.json"

    def _maybe_launch_structural(self, preamble, sent_lines, source_section,
                                 result, auto_run, holdout_days, bot_dir,
                                 design_cut_idx, structural_only: bool,
                                 watermark=None, source: str = "") -> bool:
        """Start one structural-lane run, or return False to keep the knob path.

        Reserves the monthly slot before the pipeline so a failed codegen
        cannot be re-rolled the same month. Writes the ledger only.
        The caller already holds the in-process evolution guard. This
        method does not take another lock. A structural-only refusal
        appends the one history line for the attempt and starts no worker.
        """
        from src.evolution.structural_lane import (
            admission_decision, lane_config_from_settings, load_ledger,
            reserve_structural_slot, structural_plan_block)
        cfg = lane_config_from_settings(self._settings)
        if not cfg.get("enabled"):
            return False
        bot_id = BacktestApp._structural_bot_id(self)
        month = _taipei_now().strftime("%Y-%m")
        ledger_path = BacktestApp._structural_ledger_path(self)
        fallback = str(
            self._settings.get("evolution_knob_ineligible_fallback") or "")

        def _refuse(reason: str) -> bool:
            note = f"EVO structural lane not run: {reason}"
            _log(note)
            try:
                self._append_chat("system", note)
            except Exception:
                pass
            if not structural_only:
                return False
            if _discord is not None and getattr(_discord, "enabled", False):
                try:
                    _discord.notify_evolution(note)
                except Exception:
                    pass
            _persist_evolution_history(
                bot_dir,
                bot=self.strategy_var.get(),
                class_name=_evolution_class_name(self),
                source=source or "",
                cut_idx=design_cut_idx,
                watermark=watermark,
                final_status="refused",
                reason_kind="refused",
                reason=note,
                ai_calls=0,
                thresholds_raw=self._settings.get("evolution_gate_raw"),
            )
            return False

        decision = admission_decision(
            enabled=True,
            ineligible=bool(structural_only),
            fallback=fallback,
            bot_id=bot_id,
            month=month,
            ledger=load_ledger(ledger_path),
            config=cfg,
        )
        if not decision.admit:
            return _refuse(decision.reason)
        try:
            reserved = reserve_structural_slot(
                ledger_path, bot_id=bot_id, month=month, config=cfg,
                now=_taipei_now(), ineligible=bool(structural_only),
                fallback=fallback)
        except Exception as exc:
            # A failed reserve is a clean refusal. Do not fall through
            # to the weekly plan or the knob grid. The caller leaves
            # handed False, so the run guard is released.
            note = ("EVO structural lane reserve failed: "
                    f"[{type(exc).__name__}] {exc}")
            _log(note)
            try:
                self._append_chat("system", note)
            except Exception:
                pass
            try:
                if _discord is not None and getattr(_discord, "enabled", False):
                    _discord.notify_evolution(note)
            except Exception:
                pass
            try:
                _persist_evolution_history(
                    bot_dir,
                    bot=self.strategy_var.get(),
                    class_name=_evolution_class_name(self),
                    source=source or "",
                    cut_idx=design_cut_idx,
                    watermark=watermark,
                    final_status="refused",
                    reason_kind="refused",
                    reason=note,
                    ai_calls=0,
                    thresholds_raw=self._settings.get("evolution_gate_raw"),
                )
            except Exception as hist_exc:
                try:
                    _log("evolution history append failed: "
                         f"[{type(hist_exc).__name__}] {hist_exc}")
                except Exception:
                    pass
            return "refused"
        if not reserved.admit:
            return _refuse(reserved.reason)
        _log("EVO structural lane: this Saturday is the monthly structural "
             "turn; the knob grid is not run")
        self._start_evolution_pipeline(
            preamble + "\n" + structural_plan_block(),
            sent_lines, source_section, result,
            auto_run=auto_run, holdout_days=holdout_days,
            bot_dir=bot_dir, design_cut_idx=design_cut_idx,
            watermark=watermark, guard_held=True,
            structural_lane=True,
            structural_ledger=str(ledger_path),
            structural_bot_id=bot_id,
            structural_month=month)
        return True

    def _write_saturday_proposal(self, *, status: str, evidence: dict,
                                 lane: str, form: str = "",
                                 ledger_path: str = "", bot_id: str = "",
                                 month: str = "", touch_slot: bool = False,
                                 incubation: dict | None = None,
                                 source_code: str = "") -> str:
        """Record a proposal. Does not promote, save, or edit settings."""
        from src.evolution.structural_lane import (
            format_proposal_notice, record_proposal)
        ledger = ledger_path or str(BacktestApp._structural_ledger_path(self))
        bot = bot_id or BacktestApp._structural_bot_id(self)
        when = month or _taipei_now().strftime("%Y-%m")
        body = record_proposal(
            Path(ledger).parent,
            bot_id=bot,
            month=when,
            lane=lane,
            status=status,
            evidence=evidence,
            form=form,
            ledger_path=ledger if (touch_slot or incubation is not None) else None,
            touch_slot=touch_slot,
            incubation=incubation,
            source_code=source_code,
        )
        return format_proposal_notice(body)

    def _start_evolution_pipeline(self, preamble: str, trade_lines: list[str],
                                  source_section: str, result,
                                  auto_run: bool = False,
                                  holdout_days: int = 14,
                                  bot_dir=None, design_cut_idx: int = 0,
                                  watermark=None, guard_held: bool = False,
                                  structural_lane: bool = False,
                                  structural_ledger: str = "",
                                  structural_bot_id: str = "",
                                  structural_month: str = "") -> None:
        """🧬 auto-pipeline: plan → codegen → A/B validation → verdict.

        One click, no manual steps until deployment: the plan's own
        machine-readable criteria, the multi-fold verdict, and the
        month gates all have to pass. A clean PASS promotes the
        candidate in the StrategyPool to ``validated`` only — it does
        NOT write the StrategyStore and does NOT register STRATEGIES
        (issue #153). Deploying to live trading stays manual by design.
        Saturday auto on a knob-grid class applies an allowlisted knob
        grid (max 2) on Saturdays that are not this month's structural
        turn. The structural Saturday replaces that grid run. Other
        Saturdays run the grid. The lane is on unless
        ``evolution.structural_lane.enabled`` is boolean false, and it
        still only proposes. Propose mode records evidence and does not
        promote the pool. Both Saturday paths append the same
        evolution-history line and use the same per-bot run guard.
        The shared lane ledger uses one process-wide threading lock
        around reserve, record, and save. There is no file lock and
        no history cap.

        Runs in a worker thread; every Tk touch goes through root.after.
        """
        key = _evolution_run_key(self, bot_dir)
        if not guard_held:
            if not _evolution_try_begin(key):
                _refuse_overlapping_evolution(self, auto_run=auto_run)
                return
        started = False
        # A previous stop must not cancel this run. _stop_live sets the
        # flag again if the operator stops while this run is in flight.
        self._evolution_cancel = False
        try:
            context = (
                preamble
                + f"交易明細 Trade Details ({len(trade_lines)} trades):\n"
                + "\n".join(trade_lines)
                + source_section
            )
            total_trades = len(trade_lines)

            # Snapshot everything the worker needs while on the main thread.
            # The promotion mode is read inside the worker, at decision time:
            # a running runner's trading_mode (a mid-run switch is visible),
            # otherwise the bot's configured mode. Never a silent backtest.
            capital_base = self._evolution_capital_base()
            live = (self._live_runner is not None
                    and self._live_runner.state != LiveState.IDLE)
            evolution_gate_raw = self._settings.get("evolution_gate_raw") or {}
            if live:
                baseline_cls = type(self._live_runner.strategy)
                point_value = self._live_runner.point_value
                native_sec = self._live_runner.target_interval
            else:
                baseline_cls = STRATEGIES.get(self.strategy_var.get())
                native_sec = (self._last_bars[0].interval
                              if self._last_bars else 900)
                try:
                    point_value = int(self.pv_var.get())
                except (ValueError, TypeError):
                    point_value = 200

            def _fallback_bars() -> tuple[list, str]:
                """Best locally-available validation data (no API fetch)."""
                if live:
                    # Full session history from the bot's daily 1-min CSVs
                    # beats the in-memory aggregated bars (~warmup window).
                    # The engine aggregates a 1-min feed only for
                    # htf_intervals strategies, so a single-TF strategy gets
                    # the CSVs aggregated to its own timeframe here (D14).
                    # ``evolution_bars_dir`` (offline portfolio job) names
                    # where the CSVs are; a live runner has none.
                    from src.evolution.forward_ledger import bars_for_strategy
                    from src.live.live_runner import load_1m_bars_from_csvs
                    mem_bars = self._live_runner.get_bars()
                    csv_bars = load_1m_bars_from_csvs(
                        getattr(self._live_runner, "evolution_bars_dir", None)
                        or self._live_runner.bot_dir,
                        self._live_runner.symbol)

                    def _span(bs):
                        return (bs[-1].dt - bs[0].dt) if len(bs) >= 2 else timedelta(0)
                    if csv_bars and _span(csv_bars) >= _span(mem_bars):
                        return (bars_for_strategy(self._live_runner.strategy,
                                                  csv_bars),
                                "bot 1m CSV history")
                    return mem_bars, "in-memory session bars"
                return list(self._last_bars or []), "last backtest dataset"
            display_name = self.strategy_var.get()
            strategy_source = self._resolve_strategy_source(display_name, baseline_cls)
            taken = {cls.__name__ for cls in STRATEGIES.values()}
            try:
                taken |= {e["class_name"] for e in self._strategy_store.list_strategies()}
            except Exception:
                pass

            heavy_model = model_for_tier(
                self._settings.get("ai_provider", PROVIDER_ANTHROPIC), "heavy",
                ultra_mode=self._settings.get("ultra_mode", False))

            validation = self._settings.get("evolution_validation", "deep")
            # Validation data + provenance, filled by the dispatch logic at the
            # bottom (possibly after an async API fetch) before _worker starts.
            evo_data: dict = {"bars": [], "origin": ""}

            def ui(fn, *args):
                self.root.after(0, fn, *args)

            sample_snapshot = getattr(self, "_evo_sample_snapshot", None)
            self._evo_sample_snapshot = None

            def _worker():
                nonlocal context
                from src.evolution.pipeline import (
                    check_candidate_name, plan_unusable_reason,
                    parse_plan_directives, next_candidate_name, run_ab_backtest,
                    decide_verdict,
                    run_deep_validation, decide_deep_verdict,
                    run_multifold_validation,
                    format_weekend_verdict_block, format_month_gates_debug,
                    holdout_window_start,
                    eligible_for_validated_pool,
                    month_gate_config_from_mapping)
                from src.evolution.paper_gate import (
                    abs_pf_required,
                    assemble_promotion_verdict,
                    evolution_gate_config_from_mapping,
                    evolution_promotion_mode,
                    gate_provenance,
                    resolve_promotion_gate,
                )
                bars = evo_data["bars"]
                data_origin = evo_data["origin"]

                def _notify_discord(msg: str) -> None:
                    # DiscordNotifier._send spawns its own thread — safe to
                    # call from this worker. Best-effort, never kills the run.
                    # Evolution-pipeline status → the evolution channel.
                    if _discord is not None and _discord.enabled:
                        try:
                            _discord.notify_evolution(msg)
                        except Exception:
                            pass

                ai_calls = 0
                plan = ""
                directives = None
                history_written = False
                # Candidate code and class, set once Phase 2 builds them.
                # _remember stores the code (FAILs too) for forward re-scoring.
                code = ""
                candidate_cls = None

                def _remember(final_status, reason_kind, reason="", **extra):
                    # One record per attempt. Building the gate blocks and
                    # the append both stay inside this function so a disk or
                    # shaping error cannot skip the Discord verdict or turn
                    # into a second pipeline-error notice.
                    nonlocal history_written
                    if history_written:
                        return
                    gate_keys = (
                        "assembled", "folds", "baseline_res", "candidate_res",
                        "gate", "gate_cfg")
                    try:
                        if extra.get("assembled") is not None and "gates" not in extra:
                            from src.evolution.history import validation_gates
                            extra["gates"] = validation_gates(
                                assembled=extra.pop("assembled"),
                                folds=extra.pop("folds", None),
                                baseline_res=extra.pop("baseline_res", None),
                                candidate_res=extra.pop("candidate_res", None),
                                gate=extra.pop("gate", None),
                                gate_cfg=extra.pop("gate_cfg", None),
                            )
                        else:
                            for key in gate_keys:
                                extra.pop(key, None)
                    except Exception as exc:
                        for key in gate_keys:
                            extra.pop(key, None)
                        try:
                            _log("evolution history gate block failed: "
                                 f"[{type(exc).__name__}] {exc}")
                        except Exception:
                            pass
                    history_written = True
                    try:
                        # The full operator-visible text (Discord cuts it).
                        extra.setdefault("verdict_text", reason)
                        if code and "candidate_source" not in extra:
                            extra["candidate_source"] = code
                        if candidate_cls is not None:
                            extra.setdefault(
                                "candidate_name", candidate_cls.__name__)
                        _persist_evolution_history(
                            bot_dir,
                            bot=display_name,
                            class_name=(baseline_cls.__name__ if baseline_cls else ""),
                            source=strategy_source or "",
                            cut_idx=design_cut_idx,
                            watermark=watermark,
                            plan_excerpt=plan,
                            directives=directives,
                            ai_calls=ai_calls,
                            thresholds_raw=evolution_gate_raw,
                            final_status=final_status,
                            reason_kind=reason_kind,
                            reason=reason,
                            **extra,
                        )
                    except Exception as exc:
                        try:
                            _log("evolution history append failed: "
                                 f"[{type(exc).__name__}] {exc}")
                        except Exception:
                            pass

                def _record_structural(status: str, evidence: dict,
                                       form: str = "") -> str:
                    # Proposal artifact only. The history line is _remember.
                    if not structural_lane:
                        return ""
                    try:
                        return BacktestApp._write_saturday_proposal(
                            self, status=status, evidence=evidence,
                            lane="structural", form=form,
                            ledger_path=structural_ledger,
                            bot_id=structural_bot_id, month=structural_month,
                            touch_slot=True)
                    except Exception as e:
                        _log("EVO structural proposal record failed: "
                             f"[{type(e).__name__}] {e}")
                        return ""

                def _resolve_evo_gate():
                    # Decision time, not a start-of-run snapshot. Running
                    # runner: its trading_mode. Idle or missing: configured
                    # mode only — unknown stays unknown (absolute gate).
                    cfg = evolution_gate_config_from_mapping(evolution_gate_raw)
                    runner = getattr(self, "_live_runner", None)
                    runner_idle = (
                        runner is None
                        or getattr(runner, "state", None) == LiveState.IDLE)
                    promotion_mode = evolution_promotion_mode(
                        runner=runner,
                        runner_idle=runner_idle,
                        configured_mode=getattr(self, "_trading_mode", None),
                    )
                    gate = resolve_promotion_gate(
                        promotion_mode,
                        cfg.paper_gate,
                        str((evolution_gate_raw or {}).get("real_gate") or "absolute"),
                    )
                    return cfg, gate

                def _incumbent_trades() -> list:
                    # The incumbent's own trades on the validation bars
                    # (one continuous run, as the multi-fold baseline).
                    try:
                        side = run_ab_backtest(
                            baseline_cls, bars, point_value, "基準 baseline",
                            capital_base=capital_base)
                        res = getattr(side, "result", None)
                        return list(res.trades) if res is not None else []
                    except Exception as e:
                        _log("EVO retire baseline backtest failed: "
                             f"[{type(e).__name__}] {e}")
                        return []

                def _retire_review(gate_mode, verdict_passed, gate_cfg, trades):
                    from src.evolution.retire_review import run_retire_review
                    return run_retire_review(
                        base_trades=trades,
                        strategy_name=display_name,
                        version=(baseline_cls.__name__ if baseline_cls
                                 else "Strategy"),
                        gate_mode=gate_mode,
                        verdict_passed=verdict_passed,
                        retire_config=gate_cfg.retire,
                        structural_ledger=(structural_ledger or str(
                            BacktestApp._structural_ledger_path(self))),
                        # Unchanged rule: the lane's own run, or a ledger
                        # file this run was pointed at that exists.
                        run_followup=bool(structural_lane or (
                            structural_ledger
                            and os.path.exists(structural_ledger))),
                        log=_log,
                    )

                try:
                    refreshed = _refresh_offthread_sample(
                        context=context,
                        source_section=source_section,
                        preamble=preamble,
                        snapshot=sample_snapshot,
                    )
                    for _note in refreshed["notes"]:
                        ui(self._append_chat, "system", _note)
                    if refreshed["skip"]:
                        ui(self._append_chat, "system", refreshed["skip"])
                        if refreshed["status"]:
                            ui(self.set_status, refreshed["status"])
                        if auto_run:
                            _notify_discord(refreshed["skip"])
                        _remember(
                            "skip", "min_design_trades", refreshed["skip"])
                        return
                    context = refreshed["context"]

                    # Hard Python Healthy-Winner Guard (auto_run only):
                    # Leave genuinely thriving strategies untouched (0 LLM calls,
                    # watermark & retire streak unchanged). Manual Evolve stays exempt.
                    if auto_run:
                        try:
                            from src.evolution.paper_gate import (
                                check_healthy_winner as _check_healthy_winner,
                                evolution_backtest_result as _hw_bt_result,
                                healthy_winner_config_from_mapping as _hw_cfg_from_map,
                            )
                            _hw_source = (
                                {"healthy_winner_guard": self._settings["evolution_healthy_winner_guard"]}
                                if isinstance(self._settings.get("evolution_healthy_winner_guard"), dict)
                                else (evolution_gate_raw if isinstance(evolution_gate_raw, dict) else {})
                            )
                            _hw_cfg = _hw_cfg_from_map(_hw_source)
                            if _hw_cfg.enabled:
                                _hw_trades = list(result.trades[:design_cut_idx])
                                _hw_as_of = None
                                if bars and baseline_cls is not None:
                                    _hw_cut = bars[-1].dt - timedelta(days=max(1, int(holdout_days)))
                                    _hw_cut_str = _hw_cut.strftime("%Y-%m-%d %H:%M")
                                    _hw_as_of = _hw_cut
                                    _hw_res = _hw_bt_result(
                                        baseline_cls, bars, point_value,
                                        capital_base=capital_base,
                                    )
                                    if _hw_res is not None and _hw_res.trades:
                                        _hw_bt_design = [
                                            t for t in _hw_res.trades
                                            if (getattr(t, "exit_dt", "") or "") < _hw_cut_str
                                        ]
                                        if len(_hw_bt_design) >= len(_hw_trades):
                                            _hw_trades = _hw_bt_design
                                _hw = _check_healthy_winner(
                                    _hw_trades,
                                    as_of=_hw_as_of,
                                    capital_base=capital_base,
                                    config=_hw_cfg,
                                )
                                if _hw.healthy:
                                    _hw_msg = f"🧬 EVO (healthy winner guard): {_hw.reason}"
                                    ui(self._append_chat, "system", _hw_msg)
                                    ui(self.set_status, "🧬 EVO: healthy winner — skipped")
                                    _notify_discord(_hw_msg)
                                    _remember("skip", "healthy_winner", _hw_msg)
                                    return
                        except Exception as _hw_exc:
                            _log(f"EVO healthy-winner guard check skipped: "
                                 f"[{type(_hw_exc).__name__}] {_hw_exc}")

                    # ── Phase 1: grid search, or the evolution plan ──
                    # Eligible knob classes are scored on a pre-registered
                    # grid. The model does not pick the setting. llm_one and
                    # classes that are not on the knob grid keep the plan.
                    from src.evolution.grid_process import (
                        DEFAULT_GRID_STALL_S,
                        GridJob,
                        GridProcessFailure,
                        default_slot_path,
                        grid_failure_message,
                        grid_timeout_budget_s,
                        run_grid_isolated,
                    )
                    from src.evolution.grid_search import (
                        count_scheduled_runs,
                        explanation_prompt,
                        grid_search_applies,
                    )
                    grid_trial = None
                    _knob_apply = None
                    grid_outcome = None
                    _structural_form = ""
                    _structural_codegen_attempts = 0
                    _structural_trial = None

                    # Opt-in TradingAgents 4-stage research orchestrator
                    # (Phase 2-3: brief -> deep_think patch -> probes/N1/N6/N7 ->
                    # Bull/Bear critic -> N2 paper-shadow registration; recommend-only).
                    if (
                        self._settings.get("evolution_research_team_enabled", False)
                        and baseline_cls is not None
                        and strategy_source
                        and bars
                    ):
                        from src.evolution.paper_gate import DEFAULT_RESEARCH_HOLDOUT_DAYS
                        from src.evolution.research_team import (
                            SHADOW_LEDGER_FILENAME,
                            ResearchConfig,
                            ResearchTeamOrchestrator,
                        )
                        _rt_holdout = max(
                            14,
                            int(
                                self._settings.get(
                                    "evolution_research_holdout_days",
                                    DEFAULT_RESEARCH_HOLDOUT_DAYS,
                                )
                                or DEFAULT_RESEARCH_HOLDOUT_DAYS
                            ),
                        )
                        _rt_mode = str(
                            self._settings.get("evolution_research_proposal_mode", "patch")
                            or "patch"
                        ).strip().lower()
                        if _rt_mode not in ("patch", "new_family"):
                            _rt_mode = "patch"
                        _rt_orch = ResearchTeamOrchestrator(
                            self._chat_client,
                            config=ResearchConfig(
                                holdout_days=_rt_holdout,
                                point_value=point_value,
                                capital_base=capital_base,
                            ),
                            ultra_mode=bool(self._settings.get("ultra_mode", False)),
                            shadow_ledger_path=(
                                os.path.join(bot_dir, SHADOW_LEDGER_FILENAME)
                                if bot_dir else None
                            ),
                            sources_store_dir=(
                                os.path.join(bot_dir, "evolution_sources")
                                if bot_dir else None
                            ),
                        )
                        _rt_prop = _rt_orch.run_cycle(
                            bot_id=display_name or baseline_cls.__name__,
                            parent_cls=baseline_cls,
                            parent_source=strategy_source,
                            bars=bars,
                            roster_strategies=getattr(self, "_evo_roster_strategies", None),
                            family_overrides=getattr(self, "_evo_family_overrides", None),
                            regime_history_rows=getattr(self, "_evo_regime_history_rows", ()),
                            bot_dir=bot_dir,
                            proposal_mode=_rt_mode,
                        )
                        _rt_summary = _rt_prop.format_summary()
                        ui(self._append_chat, "system", _rt_summary)
                        _notify_discord(_rt_summary)
                        _remember(
                            "pass" if _rt_prop.approved else "fail",
                            reason_kind="research_team",
                            reason=_rt_summary,
                            candidate_source=_rt_prop.candidate_source,
                            candidate_name=_rt_prop.candidate_class_name,
                        )
                        return

                    # The monthly structural Saturday replaces the grid.
                    # Other runs search the pre-registered knob grid.
                    if (not structural_lane) and grid_search_applies(
                            baseline_cls, strategy_source, evolution_gate_raw):
                        ui(self._append_chat, "system",
                           "EVO 1/3: 預先登記的旋鈕網格評分中（模型不挑選設定）。"
                           "Pre-registered knob grid — the model does not "
                           "pick the setting.")
                        from src.evolution.paper_gate import (
                            evolution_gate_config_from_mapping as _evo_gate_cfg,
                        )
                        _grid_fold_days = _evo_gate_cfg(
                            evolution_gate_raw
                            if isinstance(evolution_gate_raw, dict) else {}
                        ).relative.fold_days

                        def _grid_stop_requested() -> bool:
                            # GUI stop sets the flag. Headless `STOP` is a
                            # file in the bot directory. Either one kills
                            # the grid child; this thread only polls.
                            if getattr(self, "_evolution_cancel", False):
                                return True
                            if not bot_dir:
                                return False
                            try:
                                from src.live.headless import stop_requested
                                return bool(stop_requested(bot_dir))
                            except Exception:
                                return False

                        _gate_raw = (dict(evolution_gate_raw)
                                     if isinstance(evolution_gate_raw, dict)
                                     else {})
                        _n_runs = 1
                        try:
                            _n_runs = count_scheduled_runs(
                                baseline_cls, strategy_source or "", _gate_raw)
                        except Exception:
                            _n_runs = 1
                        _timeout = getattr(self, "_grid_timeout_s", None)
                        if _timeout is None:
                            _timeout = grid_timeout_budget_s(_n_runs)
                        _stall = getattr(self, "_grid_stall_s", None)
                        if _stall is None:
                            _stall = DEFAULT_GRID_STALL_S
                        # Default is a spawn child. `_grid_in_process` runs
                        # the same job on this thread. A parent patch of
                        # run_grid_on_bars does not apply inside the child.
                        # The slot wait, the stall clock, and the timeout
                        # all run on this worker thread. They do not run
                        # on Tk.
                        from src.evolution.grid_process import (
                            grid_progress_should_log,
                        )
                        _grid_timing = {"queue": 0.0}
                        _grid_prog = {
                            "i": 0,
                            "n": int(_n_runs) if int(_n_runs) > 0 else 1,
                            "last_i": 0,
                            "last_t": time.monotonic(),
                        }
                        _queue_notice = getattr(
                            self, "_grid_queue_notice_s", 600)

                        def _on_grid_queue(kind, **fields):
                            if kind == "wait":
                                _log("EVO grid waiting for host slot")
                                return
                            if kind == "waiting":
                                waited = float(fields.get("waited_s") or 0)
                                holder = fields.get("holder")
                                if holder:
                                    _log(
                                        "EVO grid still waiting for host slot "
                                        f"holder pid={holder} "
                                        f"waited {waited:.0f} s")
                                else:
                                    _log(
                                        "EVO grid still waiting for host slot "
                                        f"waited {waited:.0f} s")
                                return
                            if kind == "acquired":
                                _grid_timing["queue"] = float(
                                    fields.get("queue_s") or 0)
                                _log(
                                    "EVO grid acquired host slot "
                                    f"queue {_grid_timing['queue']:.0f} s")

                        def _on_grid_progress(i, n):
                            now = time.monotonic()
                            _grid_prog["i"] = int(i)
                            _grid_prog["n"] = int(n)
                            if grid_progress_should_log(
                                    _grid_prog["last_i"],
                                    _grid_prog["last_t"],
                                    int(i), now):
                                _log(f"EVO grid progress {int(i)}/{int(n)}")
                                _grid_prog["last_i"] = int(i)
                                _grid_prog["last_t"] = now

                        def _on_grid_release_warning(message):
                            _log(f"EVO {message}")

                        _grid_started = time.monotonic()
                        grid_result = run_grid_isolated(
                            GridJob(
                                source=strategy_source or "",
                                class_name=(baseline_cls.__name__
                                            if baseline_cls is not None
                                            else ""),
                                bars=tuple(bars),
                                point_value=int(point_value),
                                capital_base=int(capital_base),
                                evo=_gate_raw,
                                fold_days=int(_grid_fold_days),
                            ),
                            timeout_s=float(_timeout),
                            stall_s=float(_stall),
                            stop_check=_grid_stop_requested,
                            in_process=bool(
                                getattr(self, "_grid_in_process", False)),
                            slot_path=default_slot_path(),
                            on_progress=_on_grid_progress,
                            on_queue=_on_grid_queue,
                            queue_notice_s=float(_queue_notice or 600),
                            on_release_warning=_on_grid_release_warning,
                            slot_poll_s=float(
                                getattr(self, "_grid_slot_poll_s", 5) or 5),
                        )
                        if isinstance(grid_result, GridProcessFailure):
                            # No trial evidence. Same exit as a grid that
                            # selected nothing: no model pick, watermark
                            # stays, one history line. The finally below
                            # releases the evolution guard. reason_kind
                            # stays grid_failed so a retryable week is
                            # retried. Partial results are not kept.
                            _progress = grid_result.progress or "0/0"
                            try:
                                _elapsed = float(grid_result.elapsed_s)
                            except (TypeError, ValueError):
                                _elapsed = 0.0
                            try:
                                _queue = float(grid_result.queue_s)
                            except (TypeError, ValueError):
                                _queue = 0.0
                            _log(
                                "EVO grid subprocess "
                                f"{grid_result.kind} pid={grid_result.pid}: "
                                f"{grid_result.detail} "
                                f"(completed {_progress} settings in "
                                f"{_elapsed:.0f} s, queue {_queue:.0f} s)")
                            msg = grid_failure_message(grid_result)
                            ui(self._append_chat, "system", msg)
                            if auto_run:
                                _notify_discord(msg)
                            _remember(
                                "fail", "grid_failed", msg,
                                grid_failure_kind=grid_result.kind,
                                grid_progress=_progress,
                                grid_elapsed_s=_elapsed,
                                grid_queue_s=_queue,
                            )
                            return
                        grid_outcome = grid_result
                        _grid_n = int(_grid_prog["n"] or 0)
                        if _grid_n < 1:
                            _grid_n = int(_n_runs) if int(_n_runs) > 0 else 1
                        _grid_elapsed = max(
                            0.0,
                            time.monotonic() - _grid_started
                            - float(_grid_timing["queue"]))
                        _grid_mean = _grid_elapsed / float(_grid_n)
                        _log(
                            "EVO grid finished "
                            f"queue {float(_grid_timing['queue']):.0f} s "
                            f"elapsed {_grid_elapsed:.0f} s "
                            f"n={_grid_n} "
                            f"mean {_grid_mean:.1f} s/backtest")
                        for line in grid_outcome.reasons:
                            _log(line)
                        if grid_outcome.selected is None:
                            msg = (
                                "🧬 EVO: 網格沒有選出設定（高原 / DSR / PBO 未過）。"
                                "本次未消耗任何交易資料（watermark 未前進）。\n"
                                "Grid selected no setting (plateau / DSR / PBO). "
                                "Nothing was consumed: the watermark did NOT "
                                "advance.\n"
                                + "\n".join(grid_outcome.reasons))
                            # The grid scored its settings and none beat the
                            # incumbent: under the relative gate that is a
                            # failed Saturday for the #188 "not improvable"
                            # streak, so the retire check runs here too (it
                            # used to be skipped by this early return). A grid
                            # that never got to score (no bars, too few folds,
                            # baseline backtest failed, knobs unreadable) is a
                            # data problem and records no week.
                            _np_extra: dict = {}
                            if grid_outcome.evaluated:
                                _np_cfg, _np_gate = _resolve_evo_gate()
                                _np_review = _retire_review(
                                    _np_gate.mode, False, _np_cfg,
                                    _incumbent_trades())
                                if _np_review.report_lines:
                                    msg += "\n" + "\n".join(
                                        _np_review.report_lines)
                                _np_extra = dict(
                                    retire_evaluated=(_np_gate.mode == "relative"),
                                    retire_passed=False,
                                    ts=_np_review.evaluated_at)
                            ui(self._append_chat, "system", msg)
                            if auto_run:
                                _notify_discord(msg)
                            _remember("fail", "grid_no_pick", msg, **_np_extra)
                            return
                        plan = grid_outcome.rationale
                        directives = {
                            "action": "change",
                            "knobs": dict(grid_outcome.selected),
                            "criteria": None,
                        }
                        _knob_apply = dict(grid_outcome.selected)
                        grid_trial = grid_outcome.evidence
                    if grid_outcome is None:
                        # ── Evolution plan (LLM picks only on this branch) ──
                        ai_calls += 1
                        plan = self._chat_client.send_message(
                            context, call_site="bot_evolution", model=heavy_model,
                            # Thinking tokens share this budget — the codegen
                            # calls already get _CODE_GEN_MAX_TOKENS, so give the
                            # plan the same floor (issue #108).
                            max_tokens=max(self._chat_client.max_tokens,
                                           _CODE_GEN_MAX_TOKENS))
                        conv = self._chat_client.conversation
                        if len(conv) >= 2 and conv[-2].get("role") == "user":
                            conv[-2]["content"] = (
                                f"[bot evolution payload — {total_trades} trades, "
                                f"trimmed to save tokens]")
                        ui(self._on_chat_response, plan)

                        # Issue #108: an empty / token-truncated plan must stop the
                        # run HERE — before the watermark and before codegen.
                        # parse_plan_directives degrades to action="change" by
                        # design, so without this gate a zero-text response burned
                        # the trade delta and fed codegen a plan of nothing.
                        if (unusable := plan_unusable_reason(plan)):
                            msg = (
                                f"🧬 EVO 中止 ABORT: 計畫回應無法使用（{unusable}）。"
                                f"本次未消耗任何交易資料（watermark 未前進），"
                                f"下次執行會重跑同一批交易。"
                                f"建議在 settings.yaml 將 ai.max_tokens 提高到 "
                                f"≥{_CODE_GEN_MAX_TOKENS}（思考 token 與輸出共用額度）。\n"
                                f"Plan response unusable ({unusable}) — the model's "
                                f"reply was empty or cut off by the token limit. "
                                f"Nothing was consumed: the watermark did NOT "
                                f"advance and the next run retries the same trades. "
                                f"Raise `ai.max_tokens` in settings.yaml to "
                                f"≥{_CODE_GEN_MAX_TOKENS} (thinking tokens share the "
                                f"output budget).")
                            ui(self._append_chat, "system", msg)
                            if auto_run:
                                _notify_discord(msg)
                            _remember("fail", "plan_unusable", msg)
                            return

                        directives = parse_plan_directives(plan)
                        if directives["action"] == "no_change":
                            msg = ("🧬 EVO: 計畫為「不修改」— pipeline 結束。"
                                   "Plan says no change — pipeline stops here.")
                            if structural_lane:
                                notice = _record_structural("refused", {
                                    "reason": "plan said no_change",
                                    "dsr_trials": 0,
                                })
                                if notice:
                                    msg = msg + "\n" + notice
                            ui(self._append_chat, "system", msg)
                            if auto_run:
                                _notify_discord(msg)
                            _remember("no_change", "no_change", msg)
                            return
                        # Structural lane: the plan must name one menu form.
                        # A knob-only plan is refused. The month slot stays used.
                        # This return is before the watermark. History is the
                        # same append as every other refusal.
                        if structural_lane:
                            from src.evolution.structural_lane import parse_structural_form
                            _structural_form = parse_structural_form(plan) or ""
                            if not _structural_form:
                                notice = _record_structural("refused", {
                                    "reason": "plan did not name exactly one structural form",
                                    "dsr_trials": 0,
                                })
                                msg = ("🧬 EVO structural lane refused: the plan did not "
                                       "name exactly one menu form. This month's slot is "
                                       "used. Nothing was applied.")
                                if notice:
                                    msg = msg + "\n" + notice
                                ui(self._append_chat, "system", msg)
                                if auto_run:
                                    _notify_discord(msg)
                                _remember("refused", "refused", msg)
                                return
                        # Issue #153: an eligible class with an off-grid / structural
                        # plan is refused BEFORE the watermark, so that plan does
                        # not burn next week's delta.
                        # D1: an ineligible class is excluded from weekly codegen.
                        # The exclusion line is emitted every Saturday, including
                        # when this class+source+grid was already recorded.
                        # _bot_evolution settles this before the AI call; this is
                        # the backstop if a plan was already in hand.
                        _knob_apply = None
                        if auto_run and baseline_cls is not None and not structural_lane:
                            from src.evolution.knobs import (
                                is_knob_not_applicable_reason,
                                normalize_knob_ineligible_fallback,
                                saturday_knob_decision, settle_knob_ineligibility)
                            rejection, _knob_apply = saturday_knob_decision(
                                baseline_cls.__name__, directives.get("knobs"),
                                baseline_cls, strategy_source)
                            if rejection:
                                if is_knob_not_applicable_reason(rejection):
                                    _knob_fallback = normalize_knob_ineligible_fallback(
                                        self._settings.get(
                                            "evolution_knob_ineligible_fallback"))
                                    action, why = settle_knob_ineligibility(
                                        bot_dir, baseline_cls, strategy_source,
                                        design_cut_idx, fallback=_knob_fallback)
                                    if action in ("recorded", "skip") and why:
                                        ui(self._append_chat, "system", why)
                                        _notify_discord(why)
                                        _log(why)
                                    _remember("skip", "knob_ineligible", why or rejection)
                                    return
                                msg = (f"🧬 EVO Saturday knob mode refused: {rejection}")
                                ui(self._append_chat, "system", msg)
                                if auto_run:
                                    _notify_discord(msg)
                                _remember("refused", "refused", msg)
                                return
                    # Issue #125: watermark advances only after a completed
                    # plan with action=change — never at launch. no_change
                    # returned above; a later codegen/validation FAIL does
                    # not un-save (the plan already consumed this delta).
                    try:
                        from src.evolution.notify import maybe_advance_watermark
                        maybe_advance_watermark(
                            bot_dir, design_cut_idx, directives["action"])
                    except Exception as e:
                        _log(f"evolution watermark save failed: "
                             f"[{type(e).__name__}] {e}")
                    if grid_outcome is not None:
                        # The setting is already chosen. This call only
                        # explains it. A failure keeps the mechanical line.
                        try:
                            ai_calls += 1
                            explained = self._chat_client.one_shot(
                                explanation_prompt(
                                    grid_outcome.selected, grid_outcome.reasons),
                                system_prompt=(
                                    "You explain a knob setting that has already "
                                    "been selected. Do NOT propose a different "
                                    "setting. Do NOT output directives JSON."),
                                max_tokens=max(self._chat_client.max_tokens,
                                               _CODE_GEN_MAX_TOKENS),
                                call_site="evolution_grid_explain",
                                model=heavy_model)
                            if explained and explained.strip():
                                plan = explained.strip()
                        except Exception as e:
                            _log(f"EVO grid explanation failed: "
                                 f"[{type(e).__name__}] {e}")
                        ui(self._on_chat_response, plan)
                    if not strategy_source:
                        msg = ("🧬 EVO: 無法取得策略原始碼 — 僅產出計畫。"
                               "Strategy source unavailable — plan-only.")
                        ui(self._append_chat, "system", msg)
                        if auto_run:
                            _notify_discord(msg)
                        _remember("fail", "no_source", msg)
                        return

                    # ── Phase 2: Saturday knob grid, else candidate codegen ──
                    base_cls_name = baseline_cls.__name__ if baseline_cls else "Strategy"
                    candidate_name = next_candidate_name(base_cls_name, taken)
                    candidate_cls = None
                    code = ""
                    last_err = ""
                    if structural_lane:
                        # One attempt. This is not the Saturday codegen retry loop.
                        # A failed attempt still counts toward DSR's trial count.
                        _structural_codegen_attempts += 1
                        ui(self._append_chat, "system",
                           f"EVO 2/3: structural lane form {_structural_form} — "
                           f"one codegen attempt, no retry, as {candidate_name}...")
                        from src.evolution.structural_lane import (
                            structural_codegen_prompt)
                        gen_msg = structural_codegen_prompt(
                            source=strategy_source,
                            plan=plan,
                            candidate_name=candidate_name,
                            form=_structural_form,
                            context=STRATEGY_CODE_CONTEXT,
                        )
                        try:
                            ai_calls += 1
                            resp = self._chat_client.one_shot(
                                gen_msg, system_prompt=CODE_GEN_SYSTEM_PROMPT,
                                max_tokens=_CODE_GEN_MAX_TOKENS,
                                call_site="evolution_codegen_structural",
                                model=heavy_model)
                            code = extract_python_code(resp) or ""
                            if not code:
                                last_err = "no ```python code block found in the response"
                            else:
                                candidate_cls = load_strategy_from_source(code)
                                if (name_err := check_candidate_name(
                                        candidate_cls, candidate_name)):
                                    candidate_cls = None
                                    last_err = name_err
                        except (CodeValidationError, CodeExecutionError) as e:
                            candidate_cls = None
                            last_err = str(e)
                        except Exception as e:
                            candidate_cls = None
                            last_err = f"AI API error — [{type(e).__name__}] {e}"
                            _log(f"EVO structural codegen failed: {last_err}")
                        if candidate_cls is None:
                            notice = _record_structural("refused", {
                                "reason": last_err,
                                "form": _structural_form,
                                "dsr_trials": _structural_codegen_attempts,
                                "sandbox_ok": False,
                            }, form=_structural_form)
                            msg = (f"🧬 EVO structural lane FAIL: one codegen attempt "
                                   f"failed — {last_err}. No retry this month. "
                                   f"Nothing was applied.")
                            if notice:
                                msg = msg + "\n" + notice
                            ui(self._append_chat, "system", msg)
                            if auto_run:
                                _notify_discord(msg)
                            _remember("fail", "codegen", msg)
                            return
                    elif _knob_apply:
                        ui(self._append_chat, "system",
                           f"EVO 2/3: Saturday knob mode — applying {_knob_apply} "
                           f"as {candidate_name} (no codegen)...")
                        try:
                            from src.evolution.knobs import rewrite_knob_source
                            code = rewrite_knob_source(
                                strategy_source, base_cls_name, candidate_name,
                                _knob_apply)
                            candidate_cls = load_strategy_from_source(code)
                            if (name_err := check_candidate_name(
                                    candidate_cls, candidate_name)):
                                candidate_cls = None
                                last_err = name_err
                        except Exception as e:
                            candidate_cls = None
                            last_err = (f"knob apply failed — [{type(e).__name__}] {e}")
                        if candidate_cls is None:
                            msg = (f"🧬 EVO FAIL: Saturday knob apply failed — "
                                   f"{last_err}. structural/codegen escalate, not auto.")
                            ui(self._append_chat, "system", msg)
                            if auto_run:
                                _notify_discord(msg)
                            _remember("fail", "knob_apply", msg)
                            return
                    if candidate_cls is None:
                        ui(self._append_chat, "system",
                           f"EVO 2/3: generating candidate strategy {candidate_name}...")
                        gen_msg = (
                            f"{STRATEGY_CODE_CONTEXT}\n\n"
                            f"## Current strategy source\n```python\n{strategy_source}\n```\n\n"
                            f"## Evolution plan to apply\n{plan}\n\n"
                            f"## Task\n"
                            f"Apply EXACTLY the single change specified in the evolution "
                            f"plan to the strategy above. Keep ALL other logic identical. "
                            f"The class MUST be named `{candidate_name}` and keep the same "
                            f"kline_type / kline_minute. Output ONLY one ```python code "
                            f"block containing the complete strategy file."
                        )
                        for attempt in (1, 2):
                            msg = gen_msg if attempt == 1 else (
                                gen_msg + f"\n\n## Previous attempt failed\n{last_err}\n"
                                f"Fix the problem and output the complete corrected code.")
                            try:
                                # The API call is INSIDE the try (issue #108): a
                                # transient model outage (Gemini 503) used to escape
                                # this loop entirely, so the advertised "one retry"
                                # never happened for API failures and the error died
                                # in the outer handler with no Discord notice.
                                ai_calls += 1
                                resp = self._chat_client.one_shot(
                                    msg, system_prompt=CODE_GEN_SYSTEM_PROMPT,
                                    max_tokens=_CODE_GEN_MAX_TOKENS,
                                    call_site=f"evolution_codegen_{attempt}",
                                    model=heavy_model)
                                code = extract_python_code(resp) or ""
                                if not code:
                                    last_err = "no ```python code block found in the response"
                                    continue
                                candidate_cls = load_strategy_from_source(code)
                                # load_strategy_from_source returns the first
                                # BacktestStrategy subclass whatever it is named.
                                # A kept base-class name would collide with the
                                # live strategy (issue #114). Discard it and
                                # spend the retry correcting the name.
                                if (name_err := check_candidate_name(
                                        candidate_cls, candidate_name)):
                                    candidate_cls = None
                                    last_err = name_err
                                    continue
                                break
                            except (CodeValidationError, CodeExecutionError) as e:
                                last_err = str(e)
                            except Exception as e:
                                last_err = f"AI API error — [{type(e).__name__}] {e}"
                                _log(f"EVO codegen attempt {attempt} failed: {last_err}")
                    if candidate_cls is None:
                        msg = f"🧬 EVO FAIL: candidate generation failed twice — {last_err}"
                        ui(self._append_chat, "system", msg)
                        if auto_run:
                            _notify_discord(msg)
                        _remember("fail", "codegen", msg)
                        return

                    # ── Phase 3: validation backtest ──
                    # The feed may be 1-min (an htf_intervals strategy: the
                    # engine aggregates it) or bars at the strategy's own
                    # timeframe — size guards in NATIVE bars, not feed bars.
                    feed_iv = bars[0].interval if bars else 0
                    native_est = len(bars)
                    if feed_iv and native_sec > feed_iv:
                        native_est = len(bars) * feed_iv // native_sec
                    if native_est < 150:
                        msg = (f"🧬 EVO: only ~{native_est} native bars of data "
                               f"available — not enough for a meaningful validation "
                               f"backtest. Plan + candidate generated but NOT "
                               f"validated/saved; run a TV/API backtest manually.")
                        if structural_lane:
                            notice = _record_structural("refused", {
                                "reason": "native bars below 150",
                                "form": _structural_form,
                                "native_bars": native_est,
                                "sandbox_ok": True,
                                "dsr_trials": 0,
                            }, form=_structural_form)
                            if notice:
                                msg = msg + "\n" + notice
                        ui(self._append_chat, "system", msg)
                        if auto_run:
                            _notify_discord(msg)
                        _remember("fail", "insufficient_bars", msg)
                        return

                    data_desc = (
                        f"{data_origin}: "
                        f"{bars[0].dt:%Y-%m-%d %H:%M} → {bars[-1].dt:%Y-%m-%d %H:%M} "
                        f"({len(bars)} × {feed_iv // 60}min bars "
                        f"≈ {native_est} native bars)")

                    evo_gate_cfg, evo_gate = _resolve_evo_gate()
                    for warning in evo_gate_cfg.warnings:
                        _log(f"EVO gate config: {warning}")
                    month_gate_cfg = month_gate_config_from_mapping(
                        evolution_gate_raw)
                    for warning in month_gate_cfg.warnings:
                        _log(f"EVO month gate config: {warning}")
                    from src.evolution.paper_gate import gate_for_trial
                    # Walk-forward uses the fallback (absolute when this run
                    # has no grid trial). assemble_promotion_verdict applies
                    # the same fallback and puts the log line on the verdict.
                    _scored_gate, _no_grid_line = gate_for_trial(evo_gate, grid_trial)
                    if _no_grid_line:
                        _log(_scored_gate.note or _no_grid_line)
                    elif evo_gate.note:
                        _log(f"EVO gate: {evo_gate.note}")
                    evo_require_abs_pf = abs_pf_required(_scored_gate)

                    # Walk-forward (SEE spec: 90d train / 90d test + Monte
                    # Carlo) when data allows; scaled windows on shorter
                    # spans; simple single-window A/B as last resort.
                    span_days = ((bars[-1].dt - bars[0].dt).days
                                 if len(bars) >= 2 else 0)
                    # Walk-forward windows aligned with the design/holdout
                    # split: the test window IS the holdout (the design never
                    # saw it); the train window is up to 90d of pre-holdout
                    # data. Too little pre-holdout history (< 14d) → walk-
                    # forward is meaningless, degrade to simple A/B.
                    tr_d = te_d = 0
                    if validation == "deep":
                        from src.evolution.evaluator import DEEP_TRAIN_DAYS
                        te_d = holdout_days
                        tr_d = min(DEEP_TRAIN_DAYS, max(0, span_days - te_d))
                        if tr_d < 14:
                            tr_d = 0

                    if tr_d:
                        ui(self._append_chat, "system",
                           f"EVO 3/3: walk-forward + multi-fold + month gates — "
                           f"train {tr_d}d / test {te_d}d + Monte Carlo "
                           f"({base_cls_name} vs {candidate_cls.__name__})...")
                        baseline_res = run_deep_validation(
                            baseline_cls, bars, point_value, "基準 baseline",
                            tr_d, te_d, monte_carlo=False,
                            capital_base=capital_base)
                        candidate_res = run_deep_validation(
                            candidate_cls, bars, point_value,
                            f"候選 {candidate_cls.__name__}", tr_d, te_d,
                            monte_carlo=True, capital_base=capital_base)
                        window_verdict = decide_deep_verdict(
                            baseline_res, candidate_res, directives["criteria"],
                            require_abs_pf=evo_require_abs_pf)
                        cl_base_m = (baseline_res.test.metrics
                                     if baseline_res.test.result else None)
                        cl_cand_m = (candidate_res.test.metrics
                                     if candidate_res.test.result else None)
                    else:
                        if validation == "deep":
                            ui(self._append_chat, "system",
                               f"EVO: data span {span_days}d too short for "
                               f"walk-forward — using simple A/B plus multi-fold "
                               f"and month gates.")
                        ui(self._append_chat, "system",
                           f"EVO 3/3: A/B + multi-fold + month gates on {len(bars)} × "
                           f"{feed_iv // 60}min bars ≈ {native_est} native bars "
                           f"({base_cls_name} vs {candidate_cls.__name__})...")
                        baseline_res = run_ab_backtest(
                            baseline_cls, bars, point_value, "基準 baseline",
                            capital_base=capital_base)
                        candidate_res = run_ab_backtest(
                            candidate_cls, bars, point_value,
                            f"候選 {candidate_cls.__name__}",
                            capital_base=capital_base)
                        window_verdict = decide_verdict(
                            baseline_res, candidate_res, directives["criteria"],
                            require_abs_pf=evo_require_abs_pf)
                        cl_base_m = baseline_res.metrics
                        cl_cand_m = candidate_res.metrics

                    # Issue #153: multi-fold + month gates on the same bars.
                    # Month reasons are combined first so Discord truncation
                    # keeps prior-months collapse / calendar-month dominated.
                    folds, mf_base, mf_cand = run_multifold_validation(
                        baseline_cls, candidate_cls, bars, point_value,
                        fold_days=int(evo_gate_cfg.relative.fold_days),
                        capital_base=capital_base)
                    base_trades = (list(mf_base.result.trades)
                                   if mf_base.result is not None else [])
                    cand_trades = (list(mf_cand.result.trades)
                                   if mf_cand.result is not None else [])
                    ho_start = holdout_window_start(bars, te_d or holdout_days)
                    # Paper relative drops the absolute PF floors and ANDs the
                    # bootstrap / effect-size checks plus the grid's DSR and
                    # PBO (grid_trial). Real money stays absolute. The retire
                    # recommendation below does not feed this verdict.
                    assembled = assemble_promotion_verdict(
                        gate=evo_gate,
                        gate_cfg=evo_gate_cfg,
                        folds=folds,
                        base_trades=base_trades,
                        cand_trades=cand_trades,
                        holdout_start=ho_start,
                        criteria=directives["criteria"],
                        window_verdict=window_verdict,
                        bars=bars,
                        month_gate=month_gate_cfg,
                        trial=grid_trial,
                    )
                    verdict = assembled.verdict
                    # assemble_promotion_verdict threads decide_month_gates'
                    # observation out. The PASS changelog below forwards it.
                    month_verdict = assembled.month_verdict
                    # Debug-only. A logging failure must not abort validation.
                    try:
                        _log(format_month_gates_debug(month_verdict.month_gates))
                    except Exception as e:
                        try:
                            _log(f"EVO month gates log failed: "
                                 f"[{type(e).__name__}] {e}")
                        except Exception:
                            pass

                    # Clean PASS → StrategyPool validated only. Never
                    # StrategyStore.save and never STRATEGIES[...].
                    # Propose mode and the structural lane skip the pool.
                    # They still append the same history line below.
                    pool_id = ""
                    _proposal_notice = ""
                    from src.evolution.structural_lane import (
                        normalize_saturday_mode, pool_promotion_allowed)
                    _promote_pool = pool_promotion_allowed(
                        saturday_mode=self._settings.get(
                            "evolution_saturday_mode", "propose"),
                        structural_lane=structural_lane,
                        eligible=eligible_for_validated_pool(verdict),
                        auto_run=auto_run,
                    )
                    if _promote_pool:
                        try:
                            from src.evolution.pool import (
                                StrategyPool, default_pool_path,
                                record_validated_candidate)
                            wf = 0.0
                            fit = getattr(
                                getattr(candidate_res, "test", None), "fitness", None)
                            if fit is None:
                                fit = getattr(candidate_res, "fitness", None)
                            if fit is not None:
                                wf = float(fit.composite)
                            pool_id = record_validated_candidate(
                                StrategyPool(default_pool_path()),
                                name=candidate_cls.__name__,
                                source_code=code,
                                walkforward_fitness=wf,
                                notes=(
                                    "issue #153 weekend evo PASS — StrategyPool "
                                    "validated only; StrategyStore / STRATEGIES "
                                    "auto-save blocked; "
                                    f"{gate_provenance(evo_gate.mode)}"),
                            )
                        except Exception as e:
                            _log(f"EVO pool promote failed: [{type(e).__name__}] {e}")
                            pool_id = ""

                        if pool_id:
                            try:
                                from src.daily_report.changelog import append_changelog
                                from src.evolution.changelog_params import (
                                    evolution_changelog_params)

                                def _mdict(m):
                                    if m is None:
                                        return None
                                    pf = (None if m.profit_factor == float("inf")
                                          else round(m.profit_factor, 3))
                                    return {"trades": m.total_trades, "pnl": m.total_pnl,
                                            "pf": pf,
                                            "max_dd_pct": round(m.max_drawdown_pct, 2),
                                            "win_rate": round(m.win_rate, 3)}
                                params_before, params_after, params_reason = (
                                    evolution_changelog_params(
                                        knob_apply=_knob_apply,
                                        baseline_cls=baseline_cls,
                                        baseline_source=strategy_source or "",
                                        candidate_source=code or "",
                                        candidate_name=candidate_cls.__name__,
                                    ))
                                append_changelog(
                                    strategy_name=display_name,
                                    version_before=base_cls_name,
                                    version_after=candidate_cls.__name__,
                                    change_summary=(
                                        f"{gate_provenance(evo_gate.mode)}; "
                                        f"auto-evolution pool-validated only "
                                        f"(StrategyStore auto-save blocked, #153); "
                                        f"validation={'walk-forward' if tr_d else 'simple A/B'}"
                                        f"+multifold+month; "
                                        f"criteria={directives['criteria']}; "
                                        f"plan excerpt: {plan[:300]}"),
                                    initiated_by="ai",
                                    metrics_before=_mdict(cl_base_m),
                                    metrics_after=_mdict(cl_cand_m),
                                    params_before=params_before,
                                    params_after=params_after,
                                    params_reason=params_reason,
                                    month_gates=month_verdict.month_gates,
                                )
                            except Exception as e:
                                _log(f"EVO changelog append failed: [{type(e).__name__}] {e}")
                    elif structural_lane or (
                            auto_run and normalize_saturday_mode(
                                self._settings.get("evolution_saturday_mode"))
                            == "propose"):
                        # Evidence only. The proposal file does not replace
                        # the history line written after the Discord verdict.
                        try:
                            from src.evolution.structural_lane import (
                                lane_config_from_settings, make_incubation,
                                structural_paper_decision)
                            _lane_cfg = lane_config_from_settings(self._settings)
                            _q2_passed = False
                            _q2_reasons: list[str] = []
                            _paper_reasons: list[str] = []
                            _paper_ok = False
                            _incubation = None
                            _form = _structural_form if structural_lane else ""
                            _selection_winner = False
                            if structural_lane:
                                # Paper and backtest use the relative gate.
                                # Real money stays absolute. A real trial
                                # keeps the relative path from falling
                                # back to absolute the way trial=None does.
                                from dataclasses import replace
                                from src.evolution.grid_search import (
                                    structural_selection_pnls)
                                from src.evolution.trial_penalty import (
                                    selection_fold_winner,
                                    structural_trial_evidence)
                                _base_pnls, _cand_pnls = structural_selection_pnls(
                                    base_trades, cand_trades,
                                    fold_days=int(evo_gate_cfg.relative.fold_days),
                                    holdout_start=ho_start,
                                )
                                _attempt_columns: list = (
                                    [None] * max(0, _structural_codegen_attempts - 1)
                                    + [_cand_pnls or None])
                                _structural_trial = structural_trial_evidence(
                                    baseline_folds=_base_pnls,
                                    attempts=_attempt_columns,
                                )
                                self._structural_trial_penalty = _structural_trial
                                _selection_winner = selection_fold_winner(
                                    _base_pnls, _cand_pnls)
                                _log(
                                    "EVO structural trial: "
                                    f"DSR={_structural_trial.dsr} "
                                    f"PBO={_structural_trial.pbo} informational "
                                    f"N={_structural_trial.n_trials} "
                                    f"selection_winner={_selection_winner}")
                                # Lane DSR bar, not the grid's 0.90. PBO is
                                # logged by the relative check and is not a
                                # pass condition on this lane.
                                _structural_gate_cfg = replace(
                                    evo_gate_cfg,
                                    relative=replace(
                                        evo_gate_cfg.relative,
                                        dsr_min=float(_lane_cfg["dsr_min"]),
                                    ),
                                )
                                _q2_abs = abs_pf_required(evo_gate)
                                _q2_window = (
                                    decide_deep_verdict(
                                        baseline_res, candidate_res,
                                        directives["criteria"],
                                        require_abs_pf=_q2_abs)
                                    if tr_d else
                                    decide_verdict(
                                        baseline_res, candidate_res,
                                        directives["criteria"],
                                        require_abs_pf=_q2_abs))
                                _q2 = assemble_promotion_verdict(
                                    gate=evo_gate,
                                    gate_cfg=_structural_gate_cfg,
                                    folds=folds,
                                    base_trades=base_trades,
                                    cand_trades=cand_trades,
                                    holdout_start=ho_start,
                                    criteria=directives["criteria"],
                                    window_verdict=_q2_window,
                                    bars=bars,
                                    month_gate=month_gate_cfg,
                                    trial=_structural_trial,
                                    pbo_required=False,
                                )
                                _q2_passed = (
                                    bool(_q2.verdict.passed)
                                    and not bool(_q2.verdict.provisional)
                                    and _selection_winner)
                                _q2_reasons = list(_q2.verdict.reasons)
                                _q2_reasons.append(
                                    "selection-fold winner vs baseline: "
                                    + ("pass" if _selection_winner else "FAIL"))
                                _paper_ok, _paper_reasons = structural_paper_decision(
                                    sandbox_ok=True,
                                    native_bars=native_est,
                                    q2_passed=_q2_passed,
                                    pbo=_structural_trial.pbo,
                                    dsr=_structural_trial.dsr,
                                    config=_lane_cfg,
                                    selection_winner=_selection_winner,
                                )
                                _bt_mean = None
                                if cand_trades:
                                    _bt_mean = (
                                        sum(int(getattr(t, "pnl", 0) or 0)
                                            for t in cand_trades)
                                        / len(cand_trades))
                                _incubation = make_incubation(
                                    bot_id=(structural_bot_id
                                            or BacktestApp._structural_bot_id(self)),
                                    month=(structural_month
                                           or _taipei_now().strftime("%Y-%m")),
                                    form=_form,
                                    status=("paper_recommended" if _paper_ok
                                            else "not_admitted"),
                                    backtest_mean_pnl=_bt_mean,
                                )
                            _proposal_notice = BacktestApp._write_saturday_proposal(
                                self,
                                status="proposed",
                                evidence={
                                    "verdict_passed": bool(verdict.passed),
                                    "reasons": list(verdict.reasons),
                                    "q2_passed": _q2_passed,
                                    "q2_reasons": _q2_reasons,
                                    "paper_reasons": _paper_reasons,
                                    "paper_recommended": _paper_ok,
                                    "native_bars": native_est,
                                    "sandbox_ok": True,
                                    "pbo": (None if _structural_trial is None
                                            else _structural_trial.pbo),
                                    "dsr": (None if _structural_trial is None
                                            else _structural_trial.dsr),
                                    "selection_winner": (
                                        _selection_winner if structural_lane
                                        else None),
                                    "dsr_trials": (
                                        _structural_trial.n_trials
                                        if structural_lane and _structural_trial is not None
                                        else 0),
                                    "knob_apply": _knob_apply,
                                    "candidate": candidate_cls.__name__,
                                },
                                lane=("structural" if structural_lane else "saturday"),
                                form=_form,
                                ledger_path=structural_ledger,
                                bot_id=structural_bot_id,
                                month=structural_month,
                                touch_slot=bool(structural_lane),
                                incubation=_incubation,
                                source_code=(code if structural_lane else ""),
                            )
                        except Exception as e:
                            _log("EVO proposal record failed: "
                                 f"[{type(e).__name__}] {e}")
                            _proposal_notice = ""

                    block = format_weekend_verdict_block(
                        verdict, folds, data_desc, pool_promoted=pool_id)
                    if _proposal_notice:
                        block += "\n" + _proposal_notice
                    elif verdict.passed and not pool_id:
                        block += ("\nPool promotion failed — nothing was registered "
                                  "and STRATEGIES was not updated.")
                    # Recommend-only. A failure here must not change the verdict
                    # or the pool promotion above, and must not touch live state.
                    # Shared with the grid no-pick exit (src/evolution/retire_review.py).
                    _review = _retire_review(
                        evo_gate.mode, bool(verdict.passed), evo_gate_cfg,
                        base_trades)
                    evaluated_at = _review.evaluated_at
                    if _review.report_lines:
                        block += "\n" + "\n".join(_review.report_lines)
                    ui(self._remove_last_system_line)
                    ui(self._append_chat, "system", block)
                    if _proposal_notice:
                        status = ("🧬 EVO PROPOSAL — nothing applied ("
                                  + ("verdict pass" if verdict.passed
                                     else "verdict fail") + ")")
                    elif verdict.passed and pool_id:
                        status = ("🧬 EVO PASS — pool validated, "
                                  "not added to STRATEGIES")
                    elif verdict.passed:
                        status = ("🧬 EVO PASS — pool promotion failed; "
                                  "nothing registered")
                    else:
                        status = "🧬 EVO FAIL — candidate rejected"
                    ui(self.set_status, status)
                    # Verdict goes to Discord from BOTH manual and weekly-auto
                    # runs (manual too, per user: testing + visibility). The
                    # block carries multi-fold and month reasons (issue #153).
                    if _discord is not None and _discord.enabled:
                        try:
                            _discord.evolution_verdict(verdict.passed, block)
                        except Exception:
                            pass
                    if _proposal_notice and verdict.passed:
                        history_reason = "proposal recorded; nothing applied"
                    elif _proposal_notice:
                        history_reason = "proposal recorded; validation failed"
                    elif verdict.passed and pool_id:
                        history_reason = ""
                    elif verdict.passed:
                        history_reason = "pool promotion failed"
                    else:
                        history_reason = "validation failed"
                    _remember(
                        "pass" if verdict.passed else "fail",
                        "validation",
                        history_reason,
                        provisional=bool(verdict.provisional),
                        assembled=assembled,
                        folds=folds,
                        baseline_res=baseline_res,
                        candidate_res=candidate_res,
                        gate=evo_gate,
                        gate_cfg=evo_gate_cfg,
                        retire_evaluated=(evo_gate.mode == "relative"),
                        retire_passed=bool(verdict.passed),
                        ts=evaluated_at,
                        capture_params=True,
                        knob_apply=_knob_apply,
                        baseline_cls=baseline_cls,
                        baseline_source=strategy_source or "",
                        candidate_source=code or "",
                        candidate_name=candidate_cls.__name__,
                        baseline_name=base_cls_name,
                        verdict_text=block,
                    )
                    _evolution_history_sealed()
                except Exception as e:
                    _log(f"EVO pipeline error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                    err_msg = str(e)
                    _remember("fail", "pipeline_error",
                              f"[{type(e).__name__}] {err_msg}")
                    # Built INSIDE the except — Python 3.13 deletes `e` on exit.
                    # Weekly-auto runs must not die silently (issue #108): a
                    # plan-phase failure only reached the log before this.
                    # Manual runs stay Discord-quiet, like the other EVO
                    # failure branches above.
                    if auto_run:
                        _notify_discord(
                            f"🧬 EVO ERROR: [{type(e).__name__}] {e}")
                    ui(self._on_chat_error, err_msg)
                finally:
                    try:
                        ui(lambda: self.btn_send.config(state=tk.NORMAL))
                    finally:
                        _evolution_end(key)

            def _launch(launch_bars, origin):
                nonlocal started
                evo_data["bars"] = launch_bars
                evo_data["origin"] = origin
                self._append_chat(
                    "user",
                    "🧬 Bot Evolution (auto-pipeline): 請產出策略演化計畫\n" + context)
                self.btn_send.config(state=tk.DISABLED)
                self._append_chat(
                    "system",
                    f"EVO 1/3: analyzing {total_trades} trades, "
                    f"generating evolution plan... (validation data: {origin})")
                threading.Thread(target=_worker, daemon=True).start()
                started = True
                return True

            # ── Validation data dispatch ──
            # Deep walk-forward wants train+test (+buffer) days of native
            # bars. Fetch via Capital API when the quote session is up and
            # the live bot is in steady RUNNING state (KLine routing goes to
            # the backtest fetcher then — warmup/poll flags are False).
            # Everything else falls back to local data.
            can_api_fetch = (
                validation == "deep" and live and self._quote_connected
                and not self._live_warmup_mode
                and self._live_runner.state == LiveState.RUNNING
                and baseline_cls is not None
                and self._evo_fetch_cb is None  # no fetch already in flight
            )
            if can_api_fetch:
                from src.evolution.evaluator import DEEP_TRAIN_DAYS, DEEP_TEST_DAYS
                need_days = DEEP_TRAIN_DAYS + DEEP_TEST_DAYS + 14  # warmup buffer
                now_tpe = _taipei_now()
                start = (now_tpe - timedelta(days=need_days)).strftime("%Y%m%d")
                end = now_tpe.strftime("%Y%m%d")
                symbol = self._live_runner.symbol
                kt = baseline_cls.kline_type
                km = baseline_cls.kline_minute
                self._append_chat(
                    "system",
                    f"EVO 0/3: fetching ~{need_days}d of {km}min bars via "
                    f"Capital API for walk-forward validation...")
                self._fetcher.start_api_fetch(symbol, kt, km, start, end)

                def _on_evo_fetch_done(ok: bool):
                    # Deploy keeps the fetch buttons disabled during a live
                    # session — restore that invariant (the chunk-loop error
                    # path calls _enable_buttons()). The guard stays held
                    # until the worker finishes. A failure before launch
                    # releases it here so a crashed fetch cannot wedge the bot.
                    launched = False
                    try:
                        self.btn_api.config(state=tk.DISABLED)
                        self.btn_tv.config(state=tk.DISABLED)
                        api_bars = self._fetcher.get_api_bars() if ok else []
                        if api_bars:
                            launched = _launch(
                                api_bars, f"Capital API ({need_days}d requested)")
                        else:
                            fb, origin = _fallback_bars()
                            self._append_chat(
                                "system",
                                f"EVO: API fetch failed — falling back to {origin}.")
                            launched = _launch(fb, origin)
                    finally:
                        if not launched:
                            _evolution_end(key)

                self._evo_fetch_cb = _on_evo_fetch_done
                self._fetch_next_chunk()
                started = True
            else:
                fb, origin = _fallback_bars()
                _launch(fb, origin)

        finally:
            if not started:
                _evolution_end(key)

    # ══════════════════════════════════════════════════════════════
    #  LIVE TRADING METHODS
    # ══════════════════════════════════════════════════════════════

    def _show_bot_session_dialog(self, symbol: str, base_dir: str):
        """Show dialog to pick existing bot session or create new one.

        Returns (bot_name, resume_session) or None if cancelled.
        resume_session is a dict (from session.json) or None for new bots.
        """
        # Scan for existing bot directories for this symbol
        prefix = f"{symbol}_"
        existing_bots = []  # [(bot_name, session_data_or_None)]
        if os.path.isdir(base_dir):
            for entry in sorted(os.listdir(base_dir)):
                full = os.path.join(base_dir, entry)
                if os.path.isdir(full) and entry.startswith(prefix):
                    bot_name = entry[len(prefix):]
                    if not bot_name:
                        continue
                    sess = load_session(os.path.join(full, "session.json"))
                    existing_bots.append((bot_name, sess))

        # Build dialog
        dlg = tk.Toplevel(self.root)
        dlg.title("選擇機器人 Select Bot Session")
        dlg.minsize(S(640), S(460))
        dlg.resizable(True, True)
        dlg.transient(self.root)
        dlg.grab_set()
        apply_window_theme(dlg)

        result = [None]  # mutable container for return value

        # Fixed footer first (pack BOTTOM): the commit buttons stay visible
        # and come AFTER every option they depend on. They used to sit
        # above the mode/regime sections — set options below, scroll back
        # up to commit.
        footer = ttk.Frame(dlg, style="Bar.TFrame", padding=S(16, 10, 16, 10))
        footer.pack(side=tk.BOTTOM, fill=tk.X)
        ttk.Separator(dlg, orient=tk.HORIZONTAL).pack(side=tk.BOTTOM, fill=tk.X)

        # Scrollable body: blessed ScrollableFrame (unbinds wheel on destroy).
        _outer = ScrollableFrame(dlg)
        _outer.pack(fill=tk.BOTH, expand=True)
        content = ttk.Frame(_outer.body, padding=S(18, 14, 18, 8))
        content.pack(fill=tk.BOTH, expand=True)

        head = ttk.Frame(content)
        head.pack(fill=tk.X, pady=S(0, 12))
        ttk.Label(head, text="部署機器人 Deploy Bot",
                  style="Title.TLabel").pack(side=tk.LEFT)
        ttk.Label(head, text=symbol, style="Dim.TLabel").pack(
            side=tk.LEFT, padx=S(10, 0), pady=S(6, 0))

        def section(title: str):
            ttk.Label(content, text=title, style="Small.Dim.TLabel").pack(
                anchor=tk.W, pady=S(0, 6))
            card = ttk.Frame(content, style="Card.TFrame",
                             padding=S(14, 12, 14, 12))
            card.pack(fill=tk.X, pady=S(0, 14))
            return card

        # Existing sessions list
        tree = None
        if existing_bots:
            ttk.Label(content, text="載入現有機器人 Load Existing Bot",
                      style="Small.Dim.TLabel").pack(anchor=tk.W, pady=S(0, 6))
            columns = ("name", "strategy", "mode", "trades", "pnl", "position", "saved")
            list_frame, tree = scrolled_tree(
                content, columns=columns, show="headings",
                height=min(8, max(3, len(existing_bots))))
            list_frame.pack(fill=tk.X, pady=S(0, 14))
            for col, text, w in [
                ("name", "名稱 Name", 120), ("strategy", "策略 Strategy", 150),
                ("mode", "模式 Mode", 70),
                ("trades", "交易數 Trades", 80), ("pnl", "損益 P&L", 80),
                ("position", "持倉 Position", 90), ("saved", "上次儲存 Last Saved", 140),
            ]:
                anchor = tk.W if col in ("name", "strategy", "saved") else tk.CENTER
                tree.heading(col, text=text, anchor=anchor)
                tree.column(col, width=S(w), anchor=anchor)
            enable_row_hover(tree)

            _MODE_SHORT = {"paper": "模擬", "semi_auto": "半自動", "auto": "全自動"}
            for bot_name, sess in existing_bots:
                if sess:
                    strat = sess.get("strategy", "?")
                    mode = _MODE_SHORT.get(sess.get("trading_mode", ""), "?")
                    broker = sess.get("broker", {})
                    trades_count = len(broker.get("trades", []))
                    pnl = broker.get("cumulative_pnl", 0)
                    pos = broker.get("position_size", 0)
                    pos_side = broker.get("position_side", "")
                    pos_str = f"{pos_side} {pos}" if pos > 0 else "Flat"
                    saved = sess.get("saved_at", "?")
                else:
                    strat, mode = "?", "?"
                    trades_count, pnl, pos_str, saved = "?", "?", "?", "(no session)"
                tree.insert("", tk.END, values=(bot_name, strat, mode, trades_count, pnl, pos_str, saved))

            def on_load():
                sel = tree.selection()
                if not sel:
                    messagebox.showwarning("Select", "請選擇一個機器人 Please select a bot.", parent=dlg)
                    return
                idx = tree.index(sel[0])
                name, sess = existing_bots[idx]
                result[0] = (name, sess, mode_var.get(), loss_var.get(),
                             regime_var.get(), regime_long_var.get(), regime_short_var.get(),
                             news_var.get(), news_tier2_var.get(),
                             news_directional_var.get())
                dlg.destroy()

            def on_delete():
                sel = tree.selection()
                if not sel:
                    messagebox.showwarning("Select", "請選擇一個機器人 Please select a bot.", parent=dlg)
                    return
                idx = tree.index(sel[0])
                name, sess = existing_bots[idx]
                if not messagebox.askyesno(
                    "刪除機器人 Delete Bot",
                    f"確定要刪除 '{name}' 嗎？所有資料將被移除。\n"
                    f"Delete '{name}'? All data will be removed.",
                    parent=dlg,
                ):
                    return
                import shutil
                bot_dir = os.path.join(base_dir, f"{prefix}{name}")
                try:
                    shutil.rmtree(bot_dir)
                    tree.delete(sel[0])
                    existing_bots.pop(idx)
                    self._live_log_msg(f"已刪除機器人 Bot deleted: {name}", "status")
                except Exception as e:
                    messagebox.showerror("Error", f"刪除失敗: {e}", parent=dlg)

            # Pre-select saved trading mode and loss limit when bot is selected
            def on_select(event=None):
                sel = tree.selection()
                if not sel:
                    return
                idx = tree.index(sel[0])
                _, sess = existing_bots[idx]
                if sess:
                    saved_mode = sess.get("trading_mode", "paper")
                    if saved_mode in ("paper", "semi_auto", "auto"):
                        mode_var.set(saved_mode)
                    # Explicit saved value, including 0, wins. A missing
                    # value leaves the pre-fill (``default``) untouched.
                    loss_var.set(loss_limit_for_gui_resume(sess, loss_var.get()))
                    if sess.get("regime_mode"):
                        regime_var.set(True)
                        if sess.get("long_strategy"):
                            regime_long_var.set(sess["long_strategy"])
                        if sess.get("short_strategy"):
                            regime_short_var.set(sess["short_strategy"])
                    else:
                        regime_var.set(False)
                    # Per-bot news memory: the bot's own session.json wins
                    # over the settings.yaml defaults on resume. The user
                    # can still untick to run this bot without the breaker.
                    news_var.set(bool(sess.get("news_enabled", False)))
                    news_tier2_var.set(bool(sess.get("news_tier2_enabled", False)))
                    news_directional_var.set(
                        sess.get("news_suppress_scope", "") == "conflicting_leg")
                    _toggle_regime_widgets()

            tree.bind("<<TreeviewSelect>>", on_select)

            # Double-click to load
            tree.bind("<Double-1>", lambda e: on_load())

        else:
            ttk.Label(content, text=f"沒有 {symbol} 的現有機器人 No existing bots for {symbol}.",
                      style="Dim.TLabel").pack(anchor=tk.W, pady=S(0, 14))

        # New bot section
        new_card = section("建立新機器人 Create New Bot")
        ttk.Label(new_card, text="名稱 Name", style="Card.Dim.TLabel").pack(
            side=tk.LEFT, padx=S(0, 8))
        new_name_var = tk.StringVar(value=self.strategy_var.get().replace(" ", "_"))
        new_entry = ttk.Entry(new_card, textvariable=new_name_var, width=32,
                              style="Card.TEntry")
        new_entry.pack(side=tk.LEFT)

        existing_names = {b[0] for b in existing_bots}

        def on_create():
            name = new_name_var.get().strip()
            if not name:
                messagebox.showwarning("Name", "請輸入名稱 Please enter a name.", parent=dlg)
                return
            name = name.replace(" ", "_").replace("/", "_").replace("\\", "_")
            if name in existing_names:
                messagebox.showerror("Name Conflict",
                                     f"名稱 '{name}' 已存在 Name already exists.\n"
                                     "請使用「載入」或輸入新名稱\n"
                                     "Use 'Load' or enter a different name.", parent=dlg)
                return
            result[0] = (name, None, mode_var.get(), loss_var.get(),
                         regime_var.get(), regime_long_var.get(), regime_short_var.get(),
                         news_var.get(), news_tier2_var.get(),
                         news_directional_var.get())
            dlg.destroy()

        # Trading mode selector
        mode_frame = section("交易模式 Trading Mode")
        mode_var = tk.StringVar(value="paper")
        ttk.Radiobutton(mode_frame, text="模擬 Paper (模擬交易，不下單)",
                        style="Card.TRadiobutton",
                        variable=mode_var, value="paper").pack(anchor=tk.W, pady=S(2))
        semi_auto_rb = ttk.Radiobutton(
            mode_frame,
            text="半自動 Semi-Auto (模擬成交後確認下單，10秒未回應則跳過)",
            style="Card.TRadiobutton",
            variable=mode_var, value="semi_auto")
        semi_auto_rb.pack(anchor=tk.W, pady=S(2))
        auto_rb = ttk.Radiobutton(
            mode_frame,
            text="全自動 Auto (模擬成交後自動下單，無需確認)",
            style="Card.TRadiobutton",
            variable=mode_var, value="auto")
        auto_rb.pack(anchor=tk.W, pady=S(2))
        # Disable real trading modes if not connected or no account
        if not (self._logged_in and self._futures_account):
            semi_auto_rb.config(state=tk.DISABLED)
            auto_rb.config(state=tk.DISABLED)
            ttk.Label(mode_frame, text="需先登入才能使用半/全自動 Login required for semi/auto",
                      style="Card.Dim.TLabel").pack(anchor=tk.W, pady=S(4, 0))

        # Daily loss limit (semi-auto only)
        loss_frame = ttk.Frame(mode_frame, style="CardBody.TFrame")
        loss_frame.pack(anchor=tk.W, pady=S(10, 0))
        ttk.Label(loss_frame, text="每日虧損上限 Daily Loss Limit (NTD)",
                  style="Card.Dim.TLabel").pack(side=tk.LEFT, padx=S(0, 8))
        loss_var = tk.StringVar(value=str(_default_loss_limit(self._settings)))
        loss_entry = ttk.Entry(loss_frame, textvariable=loss_var, width=10,
                               style="Card.TEntry")
        loss_entry.pack(side=tk.LEFT)

        # Regime switching section
        regime_lf = section("多空切換 Regime Switching")

        regime_var = tk.BooleanVar(value=False)
        # News/circuit-breaker strategies are backtestable but must not be
        # selectable as a regime leg (see NEWS_ONLY_STRATEGIES).
        strat_names = [n for n in STRATEGIES if n not in NEWS_ONLY_STRATEGIES]
        default_long = self._settings.get("regime_long_strategy", "")
        default_short = self._settings.get("regime_short_strategy", "")
        regime_long_var = tk.StringVar(value=default_long)
        regime_short_var = tk.StringVar(value=default_short)

        regime_strat_frame = ttk.Frame(regime_lf, style="CardBody.TFrame")
        long_label = ttk.Label(regime_strat_frame, text="多頭策略 Long Strategy",
                               style="Card.Dim.TLabel")
        long_combo = ttk.Combobox(regime_strat_frame, textvariable=regime_long_var,
                                  values=strat_names, state="readonly", width=38,
                                  style="Card.TCombobox")
        short_label = ttk.Label(regime_strat_frame, text="空頭策略 Short Strategy",
                                style="Card.Dim.TLabel")
        short_combo = ttk.Combobox(regime_strat_frame, textvariable=regime_short_var,
                                   values=strat_names, state="readonly", width=38,
                                   style="Card.TCombobox")
        long_label.grid(row=0, column=0, sticky=tk.W, padx=S(0, 10), pady=S(3))
        long_combo.grid(row=0, column=1, sticky=tk.W, pady=S(3))
        short_label.grid(row=1, column=0, sticky=tk.W, padx=S(0, 10), pady=S(3))
        short_combo.grid(row=1, column=1, sticky=tk.W, pady=S(3))

        # News circuit breaker — PER-BOT, not global: the rollout runs a
        # news-enabled bot beside an untouched baseline, so one risk_off
        # must not flatten both. Lives inside the regime reveal because the
        # breaker rides RegimeSwitchingRunner's 30s poll. Settings supply
        # the remembered defaults; a resumed bot's session.json overrides
        # them in on_select(), exactly like the regime strategy pair.
        news_var = tk.BooleanVar(
            value=bool(self._settings.get("news_enabled", False)))
        news_tier2_var = tk.BooleanVar(
            value=bool(self._settings.get("news_tier2_enabled", False)))
        # Directional gating (suppress_scope): per-bot policy decision,
        # same as tier2 — a bearish risk_off silencing a SHORT strategy
        # for two days is what this knob exists to prevent (08-18→20
        # incident). Ticked ⇔ "conflicting_leg".
        news_directional_var = tk.BooleanVar(
            value=self._settings.get(
                "news_suppress_scope", "both") == "conflicting_leg")

        news_frame = ttk.Frame(regime_lf, style="CardBody.TFrame")
        news_cb = ttk.Checkbutton(
            news_frame, variable=news_var, style="Card.TCheckbutton",
            text="📰 新聞斷路器 News circuit breaker (此機器人 this bot only)")
        news_cb.pack(anchor=tk.W, pady=S(2, 0))
        tier2_cb = ttk.Checkbutton(
            news_frame, variable=news_tier2_var, style="Card.TCheckbutton",
            text="允許強制進場 allow forced-entry deploys (Tier 2)")
        tier2_cb.pack(anchor=tk.W, padx=S(26, 0))
        directional_cb = ttk.Checkbutton(
            news_frame, variable=news_directional_var, style="Card.TCheckbutton",
            text="方向性暫停 directional risk_off — 只擋衝突方向"
                 " gate conflicting leg only")
        directional_cb.pack(anchor=tk.W, padx=S(26, 0), pady=S(0, 2))

        def _toggle_news_widgets():
            # Tier 2 / directional are sub-decisions of the breaker: grey
            # them out rather than hide, so the layout doesn't jump (same
            # pattern the trading-mode radios use when login is missing).
            sub_state = tk.NORMAL if news_var.get() else tk.DISABLED
            tier2_cb.config(state=sub_state)
            directional_cb.config(state=sub_state)

        news_cb.config(command=_toggle_news_widgets)

        def _toggle_regime_widgets():
            if regime_var.get():
                regime_strat_frame.pack(fill=tk.X, pady=S(8, 4))
                news_frame.pack(fill=tk.X, pady=S(4, 0))
            else:
                regime_strat_frame.pack_forget()
                news_frame.pack_forget()
            _toggle_news_widgets()
            # Content height changed — refresh the scroll region so the newly
            # revealed dropdowns are reachable.
            _outer.canvas.after_idle(_outer._on_body_configure)

        ttk.Checkbutton(regime_lf, variable=regime_var, style="Card.TCheckbutton",
                        text="啟用多空切換 Enable Regime Switching",
                        command=_toggle_regime_widgets).pack(anchor=tk.W)
        _toggle_regime_widgets()

        # Footer actions (right-aligned; primary rightmost)
        ttk.Button(footer, text="建立新機器人 Create New", style="Bar.Accent.TButton",
                   command=on_create).pack(side=tk.RIGHT)
        if tree is not None:
            ttk.Button(footer, text="載入選取 Load Selected", style="Bar.Accent.TButton",
                       command=on_load).pack(side=tk.RIGHT, padx=S(0, 8))
            ttk.Button(footer, text="刪除 Delete", style="Bar.Ghost.TButton",
                       command=on_delete).pack(side=tk.LEFT)
        ttk.Button(footer, text="取消 Cancel", style="Bar.TButton",
                   command=dlg.destroy).pack(side=tk.RIGHT, padx=S(0, 8))

        place_dialog(dlg, self.root, 820, 740)

        # Wait for dialog to close
        self.root.wait_window(dlg)
        return result[0]

    def _toggle_live(self):
        """Toggle between Deploy Bot and Stop Bot."""
        if self._deploy_pending:
            # The GUI waits for the pre-deploy position snapshot without
            # blocking Tk, so the button is live meanwhile. A second deploy
            # here would build a second runner over the first.
            self.set_status("部署進行中 Deploy already in progress…", "warn")
            return
        if self._live_runner and self._live_runner.state != LiveState.IDLE:
            self._stop_live()
        else:
            self._deploy_live()

    def _update_regime_status(self):
        """Refresh the live-tab regime status line."""
        if not hasattr(self, "live_regime_var"):
            return
        runner = getattr(self, "_live_runner", None)
        if runner is not None and hasattr(runner, 'get_regime_status'):
            try:
                rs = runner.get_regime_status()
                leg = rs.get("active_leg", "idle")
                leg_map = {"long": "做多 LONG", "short": "做空 SHORT", "idle": "閒置 IDLE"}
                leg_label = leg_map.get(leg, leg)
                pending = " ⏳待套用 pending" if rs.get("pending_recommendation") else ""
                news = rs.get("news", {}) or {}
                if news.get("signal_suppressed") or news.get("event_suppressed"):
                    src = ("新聞 news" if news.get("signal_suppressed")
                           else f"事件 event: {news.get('event_name', '')}")
                    pending += f" 🚫暫停進場 suppressed ({src})"
                self.live_regime_var.set(f"[Regime] {leg_label}{pending}")
            except Exception:
                self.live_regime_var.set("[Regime] 切換中 Switching")
            return
        self.live_regime_var.set("[Regime] 停用 disabled")

    def _drop_stale_headless_marker(self, bot_dir: str) -> None:
        """GUI deploy: delete a headless.json left by a crashed CLI bot.

        Called only after the lock check says this process may own the
        directory. ``HeadlessBotApp`` overrides this and does not delete.
        """
        from src.live.headless import remove_headless_marker
        remove_headless_marker(bot_dir)

    def _deploy_live(self):
        """Start live bot: create runner, fetch warmup, subscribe to ticks."""
        if not self._quote_connected and not _tv_available:
            self.set_status("請先登入 Please login first")
            self.login_status_var.set("請先登入 Login required")
            return

        symbol = self.symbol_var.get().strip()
        if not symbol:
            return

        # Show bot session picker dialog
        base_dir = os.path.join(project_root, "data", "live")
        result = self._show_bot_session_dialog(symbol, base_dir)
        if result is None:  # cancelled
            return
        self._deploy_live_from(DeployRequest.from_dialog_tuple(result))

    # ── Dialog seams (overridden by the headless CLI, src/live/headless_app.py) ──

    def _confirm(self, title: str, message: str, *, default_no: bool = False) -> bool:
        """Yes/No question on the deploy + backtest paths.

        The GUI asks the user; ``HeadlessBotApp`` answers from its policy
        flags. Every interactive question on these paths MUST go through
        here so the CLI never blocks on a hidden dialog.

        ``default_no`` selects the No button. The unknown-position prompt
        uses it (issue #202). Other prompts keep the toolkit default (Yes).
        """
        options = {}
        if default_no:
            options["default"] = messagebox.NO
        return bool(messagebox.askyesno(title, message, **options))

    def _alert(self, title: str, message: str) -> None:
        """Error popup on the deploy path (log-only when headless)."""
        messagebox.showerror(title, message)

    def _on_restore_alert(self, message: str) -> None:
        """Alert when a resumed position has no recoverable stop (issue #168).

        Headless overrides ``_alert`` and only records it, so a detached
        bot is not blocked on a hidden dialog.
        """
        self._alert("恢復後沒有停損 No Stop After Restore", message)

    def _resume_book_check(self, symbol: str, prefix: str, side: str) -> tuple[bool, str]:
        """``resume_real_position_ok`` against the right book.

        A bot alone on its product: the account net, as master. An
        opted-in bot (``trading.shared_book_opt_in``): its own logged
        position, and only while every lot on the account is accounted for
        by the bots' own logs; anything else is ``unknown`` (no confirm,
        manual review), because the net may be another bot's lot.
        """
        monitor = self._account_monitor
        runner = self._live_runner
        if runner is None or getattr(runner, "_shared_book_opt_in", False) is not True:
            return resume_real_position_ok(
                monitor.get_signed_position(prefix), side,
                monitor.oi_snapshot_received)
        if not monitor.oi_snapshot_received:
            return False, "unknown"
        att = self._shared_book_attribution(
            runner.bot_dir, symbol, own_may_hold=True)
        _log(f"[RESUME] shared book: {'accounted' if att.ok else 'not accounted'} "
             f"({att.reason})")
        if not att.ok:
            return False, "unknown"
        return resume_real_position_ok(att.own, side, True)

    def _reconcile_resumed_guard(self, resume_session, trading_mode, symbol) -> None:
        """Restore the fill gate and restart its poller (issues #79, #168).

        ``reset()`` on deploy cleared ``fill_pending``. A persisted
        in-flight order is put back so it is not sent twice. The fill
        poller was reset in the same breath, and deal-row confirmation
        only runs while ``_fill_poller.active``. Without restarting it,
        every later real order — protective exits included — stays
        ``BLOCK_FILL_PENDING`` with nothing but a log line. The flat
        path is the same hazard: a restored entry gate blocks entries
        and exits. Both paths arm the poller below.
        """
        persisted_guard = None
        if isinstance(resume_session, dict):
            raw_guard = resume_session.get("trading_guard")
            if isinstance(raw_guard, dict):
                persisted_guard = raw_guard
        outcome = {"cleared_stale": False, "kept_inflight": False}
        # Paper has no real book, so the sim position is the match.
        # semi_auto/auto overwrite this from the OI snapshot.
        real_ok, real_reason = True, "match"
        sim_open = self._live_runner.broker.position_size > 0
        if sim_open:
            # Real-money hazard (issue #79 review): the restored SIM broker
            # can hold a position even when the REAL account is FLAT (user
            # closed overnight, or the entry was skipped last session).
            # Confirming a real entry in that state lets the bot auto-send a
            # close (sNewClose=2) against a flat account — OPENING a naked
            # position. Only reconcile the guard if the real account (queried
            # ~90 lines above via GetOpenInterestGW) also shows a position
            # for this symbol. Paper mode has no real account, so the sim
            # position alone is authoritative there.
            # A bare `!= 0` was direction-agnostic: a real SHORT would
            # "confirm" a sim LONG, and the auto close (sNewClose=2) would
            # then be sent in the WRONG direction — adding to the real
            # position instead of closing it. Require a direction match,
            # and never read an un-answered snapshot as "flat".
            if trading_mode in ("semi_auto", "auto"):
                order_sym = SYMBOL_CONFIG.get(symbol, {}).get("order_symbol", "")
                prefix = order_sym[:2] if order_sym else ""
                sim_side = (self._live_runner.broker.position_side.value
                            if self._live_runner.broker.position_side else "")
                real_ok, real_reason = self._resume_book_check(
                    symbol, prefix, sim_side)
            outcome = apply_resume_guard(
                self._trading_guard,
                position_open=True,
                real_ok=real_ok,
                persisted=persisted_guard,
            )
            if real_ok:
                if outcome["cleared_stale"]:
                    self._live_log_msg(
                        "[RESUME] Cleared stale fill_pending — position already "
                        "confirmed from previous session", "status")
                self._live_log_msg(
                    "[RESUME] Restored confirmed real position — exits/"
                    "force-close re-enabled", "status")
            elif real_reason == "opposite":
                self._live_log_msg(
                    "[RESUME] Real account position is OPPOSITE to sim — NOT "
                    "confirming entry. Manual review required.", "status")
            elif real_reason == "unknown":
                self._live_log_msg(
                    "[RESUME] Real position UNKNOWN (持倉快照未收到 position "
                    "snapshot not received) — NOT confirming entry. Manual "
                    "review required.", "status")
            else:
                self._live_log_msg(
                    "[RESUME] Sim has a position but the lot checked for this "
                    "bot is flat (account flat, or this bot's own log is flat "
                    "while the account net holds another bot's accounted "
                    "position) — NOT confirming entry. Manual review required.",
                    "status")
            if outcome["kept_inflight"]:
                self._live_log_msg(
                    "[RESUME] Kept in-flight fill_pending — "
                    "not sending a new exit", "status")
        elif persisted_guard is not None:
            outcome = apply_resume_guard(
                self._trading_guard,
                position_open=False,
                real_ok=False,
                persisted=persisted_guard,
            )
            if outcome["kept_inflight"]:
                self._live_log_msg(
                    "[RESUME] Kept in-flight fill_pending — "
                    "not sending a new exit", "status")
            # Sim is flat, so position_side cannot name the entry. A
            # deferred close still does: side LONG means the in-flight
            # entry was a long. The real book has to match that side.
            # Otherwise the poller is started with expected_sign=None,
            # any non-zero OI confirms it, and the close is replayed
            # into the opposite real position.
            if trading_mode in ("semi_auto", "auto"):
                close_side = self._deferred_close_side()
                if close_side:
                    order_sym = SYMBOL_CONFIG.get(symbol, {}).get(
                        "order_symbol", "")
                    prefix = order_sym[:2] if order_sym else ""
                    real_ok, real_reason = self._resume_book_check(
                        symbol, prefix, close_side)
                    if not real_ok:
                        self._live_log_msg(
                            "[RESUME] Flat sim, deferred close "
                            f"{close_side} does not match the real book "
                            f"({real_reason}) — NOT re-arming. "
                            "Manual review required.",
                            "status")
        # Restore the ledger before the poller can confirm. A synchronous
        # already-flat exit otherwise runs confirm_latest on an empty registry.
        # Paper does not resume the ledger: a fresh deploy stays flat.
        if trading_mode in ("semi_auto", "auto"):
            self._position_log_resume(symbol)
        self._arm_resumed_fill_poll(
            outcome, real_ok=real_ok, real_reason=real_reason)

    def _position_log_resume(self, symbol: str) -> None:
        """Load the journal, then append one RESUME line if the inputs exist.

        Replay runs before the price, symbol, and net reads. A failure
        there is logged and skips the display line only. The restored
        orders and fills stay. Called for semi_auto and auto, not paper.
        """
        if getattr(self, "_position_ledger", None) is None:
            return
        self._position_log("recover")
        try:
            broker = self._live_runner.broker
            net = (self._position_log_net()
                   if self._account_monitor.oi_snapshot_received else None)
            price = (broker.effective_entry_price()
                     if broker.position_size > 0 else None)
            product = resolve_order_symbol(symbol)
        except Exception as exc:  # noqa: BLE001
            _log(f"POSITION LOG: resume inputs failed: [{type(exc).__name__}] {exc}")
            return
        self._position_log("resume", net=net, product=product, fill_price=price)

    def _position_log(self, method: str, *args, **kwargs):
        """Call a PositionLedger method. Data collection only: it can never
        raise into, or change, the trading path."""
        ledger = getattr(self, "_position_ledger", None)
        if ledger is None:
            return None
        try:
            return getattr(ledger, method)(*args, **kwargs)
        except Exception as exc:  # noqa: BLE001
            _log(f"POSITION LOG: {method} failed: [{type(exc).__name__}] {exc}")
            return None

    def _position_log_net(self) -> int | None:
        """Account net for this bot's product (futures book only).

        Evaluated as an argument to ``_position_log``, i.e. outside its
        guard, so it must not raise either: None = unknown.
        """
        try:
            symbol = self._live_runner.symbol if self._live_runner else ""
            order_sym = SYMBOL_CONFIG.get(symbol, {}).get("order_symbol", "")
            prefix = order_sym[:2] if order_sym else ""
            return int(self._account_monitor.get_signed_position(
                prefix, FUTURES_OI_MARKET))
        except Exception as exc:  # noqa: BLE001
            _log(f"POSITION LOG: net read failed: [{type(exc).__name__}] {exc}")
            return None

    def _deferred_close_side(self) -> str:
        """Side named by a restored deferred close, or \"\"."""
        deferred = self._trading_guard._deferred_close
        if not isinstance(deferred, dict):
            return ""
        side = str(deferred.get("side") or "").upper()
        return side if side in ("LONG", "SHORT") else ""

    def _arm_resumed_fill_poll(self, outcome: dict, *,
                               real_ok: bool, real_reason: str) -> None:
        """Restart fill polling for an order that was in flight at resume.

        Deploy has already ``reset()`` the poller. Putting ``fill_pending``
        back without this leaves the gate closed forever: OnNewData will
        not clear it (``_fill_poller.active`` is required) and the timeout
        that downgrades to semi-auto never starts.

        Do not arm when that would confirm the wrong book (issue #168):

        * the sim is open and ``real_ok`` is False, or the sim is flat
          but a deferred close names a side the real book does not hold.
          The entry poller would otherwise treat any non-zero OI as the
          fill and replay that close into the opposite position.
        * the OI snapshot has not arrived (``get_signed_position`` is 0,
          and an in-flight exit is "already flat").
        * COM is down. ``start()`` would auto-confirm with no fill.

        The gate stays up and an alert is raised. A mismatched book
        drops the deferred close. On the flat branch a missing snapshot
        or COM drops it too, so it cannot be replayed later.
        """
        if not outcome.get("kept_inflight") or not self._trading_guard.fill_pending:
            return
        action_type = self._trading_guard.fill_pending_type or "entry"
        sim_open = bool(
            self._live_runner and self._live_runner.broker.position_size > 0)
        close_side = "" if sim_open else self._deferred_close_side()
        snapshot_received = bool(
            getattr(self._account_monitor, "oi_snapshot_received", False))
        com_ok = bool(
            _com_available and skO is not None and self._futures_account)
        directed = sim_open or bool(close_side)
        mismatch = directed and not real_ok
        # Flat sim + a saved close: a missing snapshot or COM is the
        # same hazard as a mismatch, because there is no position side
        # to constrain the poller.
        drop_close = mismatch or (
            bool(close_side) and (not snapshot_received or not com_ok))
        if mismatch or not snapshot_received or not com_ok:
            if drop_close:
                self._trading_guard._deferred_close = None
            why = real_reason if mismatch else (
                "no_com" if not com_ok else "unknown")
            self._live_log_msg(
                "[RESUME] In-flight "
                f"{action_type} fill NOT re-armed ({why}). "
                "Orders stay blocked — manual review required.",
                "status",
            )
            self._alert(
                "恢復後成交需人工核對 Manual Review",
                f"In-flight {action_type} fill was restored but the fill "
                f"poller was not started ({why}). "
                "Real account does not match, the position snapshot has "
                "not arrived, or COM is unavailable. "
                "Orders stay blocked until you review the position.",
            )
            return
        side = close_side
        if sim_open and self._live_runner and self._live_runner.broker.position_side:
            side = self._live_runner.broker.position_side.value or ""
        expected_sign = 1 if side == "LONG" else -1 if side == "SHORT" else None
        self._live_log_msg(
            "[RESUME] In-flight "
            f"{action_type} fill restored — restarting fill poller. "
            "Real orders stay blocked until it confirms or times out.",
            "status",
        )
        guard = self._trading_guard
        seq = str(getattr(guard, "order_seq", "") or "").strip()
        is_limit = getattr(guard, "is_limit_order", False) is True
        if not seq and self._live_runner is not None:
            broker = self._live_runner.broker
            saved = (getattr(broker, "entry_order_seq", "")
                     if action_type == "entry"
                     else getattr(broker, "pending_exit_order_seq", ""))
            seq = str(saved or "").strip()
        self._start_fill_polling(
            action_type, expected_sign=expected_sign, resumed=True,
            order_seq=seq, is_limit_order=is_limit)
        tracker = getattr(self, "_fill_tracker", None)
        if seq and tracker is not None:
            tracker.register_order(seq, action_type, 0, 0)
        # Still pending: the poller is armed and the gate is held on
        # purpose. Say so. A log line alone is how this used to stick.
        # Headless records ``_alert`` and does not block on a dialog.
        if self._trading_guard.fill_pending and self._fill_poller.active:
            self._alert(
                "恢復後成交確認未完成 Fill Still Pending",
                f"In-flight {action_type} fill was restored. "
                "New real orders stay blocked until the fill confirms "
                "or the poller times out and downgrades to semi-auto.",
            )

    def _deploy_live_from(self, req: DeployRequest) -> bool:
        """Deploy a live bot from an already-resolved request.

        Everything after the session-picker dialog lives here so the
        headless CLI (``run_bot_cli.py``) can deploy without Tk dialogs.
        Returns True when warmup was started, False when the deploy was
        refused (lock conflict, unknown strategy, config error, declined
        confirmation).
        """
        symbol = self.symbol_var.get().strip()
        base_dir = os.path.join(project_root, "data", "live")
        bot_name = req.bot_name
        resume_session = req.resume_session
        trading_mode = req.trading_mode
        loss_limit_str = req.loss_limit
        regime_enabled = req.regime_enabled
        regime_long = req.regime_long
        regime_short = req.regime_short
        news_enabled = req.news_enabled
        news_tier2_enabled = req.news_tier2_enabled
        news_directional = req.news_directional
        self._trading_mode = trading_mode
        loss_limit = parse_deploy_loss_limit(loss_limit_str)
        # Reconfigure the existing TradingGuard in place — do NOT rebind.
        # self._fill_poller was constructed with a reference to this instance
        # in __init__; rebinding would leave the poller clearing a stale
        # guard while order decisions check a different one, which caused
        # issue #43 (fill_pending stuck True forever, blocking exits).
        self._trading_guard.daily_loss_limit = loss_limit
        self._trading_guard.reset()
        # Real/auto: no new entry until the first rights reply updates
        # the loss guard. Paper clears any hold left by an earlier mode.
        _configure_equity_entry_hold(
            self, trading_mode in ("semi_auto", "auto"))
        self._fill_poller.reset()
        self._fill_timeout_restore_marker = None
        # Issue #92: clear any leftover session-end exit-fill wait from a
        # prior deploy so a fresh bot never defers its first report.
        self._session_end_exit_pending = False
        self.bot_name_var.set(bot_name)
        combo_label = self._mode_key_to_combo.get(trading_mode, trading_mode)
        self.trading_mode_var.set(combo_label)
        self.mode_combo.config(state="readonly")

        # Detect regime deploy (dialog checkbox or resume)
        from src.regime.config_loader import build_regime_config
        is_regime_deploy = bool(regime_enabled)
        if resume_session and resume_session.get("regime_mode"):
            is_regime_deploy = True
            if not regime_long:
                regime_long = resume_session.get("long_strategy", "")
            if not regime_short:
                regime_short = resume_session.get("short_strategy", "")
        regime_cfg = build_regime_config(
            self._settings,
            enabled=is_regime_deploy,
            long_strategy=regime_long,
            short_strategy=regime_short,
        )

        # If resuming, restore strategy + symbol from saved session
        if resume_session and not is_regime_deploy:
            saved_strategy = resume_session.get("strategy", "")
            saved_symbol = resume_session.get("symbol", "")

            # The user may have deliberately selected a DIFFERENT strategy
            # (e.g. a passed evolution candidate「AI: ...Evo1」). Silently
            # reverting to the saved one would discard that choice — this
            # is THE handoff path for evolved strategies: same bot dir
            # keeps the broker history, watermark, and fitness baseline,
            # so the next evolution judges the new version on its own
            # trades. Exact display-name comparison (an Evo candidate
            # CONTAINS the base name — substring match would misfire).
            current_strategy = self.strategy_var.get()
            use_current = False
            if (saved_strategy and current_strategy
                    and current_strategy != saved_strategy):
                use_current = self._confirm(
                    "策略更換 Strategy Change",
                    f"此機器人上次執行的策略 Saved strategy:\n"
                    f"  {saved_strategy}\n"
                    f"目前選擇 Currently selected:\n"
                    f"  {current_strategy}\n\n"
                    f"是 Yes — 以目前選擇的策略部署，沿用交易紀錄與演化基準\n"
                    f"  deploy the SELECTED strategy on this session "
                    f"(keeps trade history, watermark, baseline)\n"
                    f"否 No — 還原為上次的策略 revert to the saved strategy\n\n"
                    f"(建議相同時框 same timeframe recommended)")

            if not use_current:
                # Find matching strategy in dropdown
                matched = False
                for name in STRATEGIES:
                    if name == saved_strategy or name.endswith(saved_strategy):
                        self.strategy_var.set(name)
                        matched = True
                        break
                if not matched:
                    # Try AI strategies
                    for name in STRATEGIES:
                        if name.startswith("AI:") and saved_strategy in name:
                            self.strategy_var.set(name)
                            matched = True
                            break
                if not matched:
                    self._alert("Strategy Not Found",
                                f"找不到策略 Strategy '{saved_strategy}' not found.\n"
                                "請確認策略已載入 Please ensure the strategy is loaded.")
                    return False
            if saved_symbol and saved_symbol in [v for v in self.symbol_combo['values']]:
                self.symbol_var.set(saved_symbol)
                self._on_symbol_changed()
            # Restore point value from session
            saved_pv = resume_session.get("point_value")
            if saved_pv:
                self.pv_var.set(str(saved_pv))
        elif resume_session:
            # Regime resume: skip strategy mismatch dialog, just restore point_value
            saved_pv = resume_session.get("point_value")
            if saved_pv:
                self.pv_var.set(str(saved_pv))

        # Resolve strategy class
        if is_regime_deploy:
            from src.regime.switch_logic import validate_leg_strategies
            errors = validate_leg_strategies(
                regime_cfg.long_strategy, regime_cfg.short_strategy, STRATEGIES)
            if errors:
                self._alert(
                    "多空切換設定錯誤 Regime Config Error",
                    "\n".join(errors))
                return False
            strategy_cls = STRATEGIES[regime_cfg.long_strategy]
        else:
            # Re-read strategy after potential update from session
            strategy_cls = STRATEGIES.get(self.strategy_var.get())
            if not strategy_cls:
                self.set_status("請選擇策略 Select a strategy")
                return False

        # Check for lock conflict (another instance using the same bot name)
        symbol = self.symbol_var.get().strip()
        bot_dir = LiveRunner.bot_dir_for(base_dir, symbol, bot_name)
        is_locked, lock_pid = LiveRunner.check_lock(bot_dir)
        if is_locked:
            self._alert(
                "Bot Name Conflict",
                f"機器人名稱 '{bot_name}' 已被另一個程式佔用 (PID {lock_pid})。\n"
                f"Bot name '{bot_name}' is already in use by another instance.\n\n"
                "請使用不同的名稱 Please use a different name.",
            )
            return False
        # The lock is free, so this process will own the directory. A GUI
        # deploy drops a headless.json left by a crash; HeadlessBotApp
        # overrides the hook and writes its own marker after acquire_lock.
        # Test doubles that aren't a BacktestApp simply have no hook.
        drop_marker = getattr(self, "_drop_stale_headless_marker", None)
        if drop_marker is not None:
            drop_marker(bot_dir)

        def _after_oi_wait() -> bool:
            # Fail closed (issue #202). A missing snapshot used to log
            # UNKNOWN and deploy anyway, because an empty position list
            # skipped the Existing Position confirm. Paper has no real book.
            real_book = trading_mode in ("semi_auto", "auto") and self._futures_account
            query_failed = bool(getattr(self, "_predeploy_oi_failed", False))
            if real_book and (query_failed or not self._account_monitor.oi_snapshot_received):
                detail = getattr(self, "_predeploy_oi_unknown_reason", "") or (
                    f"not received within {OI_SNAPSHOT_TIMEOUT_S:.0f}s"
                )
                _log(
                    "持倉未知 Position UNKNOWN "
                    f"({detail}) — real-order deploy needs confirmation"
                )
                proceed = self._confirm(
                    "持倉未知 Unknown Position",
                    "無法確認帳戶未平倉部位（查詢失敗、被拒或逾時）。\n"
                    "Real position is UNKNOWN (query failed, rejected, or timed out).\n\n"
                    "部署可能在已有持倉時送出實單。\n"
                    "Deploying may send real orders while a position is already open.\n\n"
                    "是否仍要部署？\n"
                    "Deploy anyway?",
                    default_no=True,
                )
                if not proceed:
                    self.set_status(
                        "部署取消：持倉未知 Deploy cancelled: real position UNKNOWN",
                        "warn")
                    return False
            if trading_mode in ("semi_auto", "auto") and self._futures_account:
                shared_ok = False
                # Class lookups: deploy-path test doubles are not BacktestApp.
                if (self._account_monitor.has_open_positions()
                        and BacktestApp._is_shared_book_bot(self, bot_name)):
                    # Opted-in bot: another bot's logged lot is not an orphan.
                    # This bot's own journal counts only when the saved
                    # broker position_size is positive. A flat resume
                    # (a STOP whose close never filled) still prompts.
                    # A missing or non-numeric size is flat.
                    att = BacktestApp._shared_book_attribution(
                        self, bot_dir, symbol,
                        own_may_hold=_resumed_broker_open(resume_session))
                    shared_ok = att.ok
                    _log(f"[SHARED BOOK] pre-deploy: "
                         f"{'accounted' if att.ok else 'not accounted'} "
                         f"({att.reason})")
                if self._account_monitor.has_open_positions() and not shared_ok:
                    pos_parts = []
                    for p in self._account_monitor.positions:
                        if p.get("qty", 0) == 0:
                            continue
                        side = "多 LONG" if p["side"] == "B" else "空 SHORT"
                        pos_parts.append(f"{side} x{p['qty']} {p['product']}")
                    pos_str = ", ".join(pos_parts)
                    proceed = self._confirm(
                        "帳戶有持倉 Existing Position",
                        f"帳戶已有未平倉部位：{pos_str}\n"
                        f"Account has open positions: {pos_str}\n\n"
                        "半自動模式下，機器人不會送出實單，直到持倉清空。\n"
                        "In semi-auto mode, the bot will NOT send real orders\n"
                        "until existing positions are closed.\n\n"
                        "是否仍要部署？（可用手動按鈕平倉後恢復）\n"
                        "Deploy anyway? (Use manual buttons to close, then orders resume)",
                    )
                    if not proceed:
                        return False
            return self._deploy_live_continue(
                req, strategy_cls, is_regime_deploy, regime_cfg,
                news_enabled, news_tier2_enabled, news_directional,
                resume_session, trading_mode, bot_name)

        # Real-order deploy: query the book, then fail closed on UNKNOWN.
        # Paper skips this. A non-zero GetOpenInterestGW code is UNKNOWN
        # immediately — the callback is not coming (issue #202).
        self._predeploy_oi_failed = False
        self._predeploy_oi_unknown_reason = ""
        if trading_mode in ("semi_auto", "auto") and self._futures_account:
            try:
                user_id = self.login_user_var.get().strip()
                # Capital wants >= 5s between GetOpenInterestGW calls. The
                # OnComplete reconcile in this process often lands well
                # inside that gap. Only this pre-deploy call waits; rights,
                # mode-request, and the account poll are not spaced here.
                wait_open_interest_spacing()
                # New generation. clear_positions() must not be what drops
                # the previous answer; only this query can complete it.
                self._account_monitor.begin_oi_query()
                code = _broker.get_open_interest(
                    user_id, self._futures_account, 1)
                _log(f"部署前持倉查詢 Pre-deploy GetOpenInterestGW: code={code}")
                _maybe_note_sk_return(self, "GetOpenInterestGW", code)
                if open_interest_query_rejected(code):
                    _log(
                        "持倉查詢被拒 Pre-deploy GetOpenInterestGW rejected: "
                        f"code={code} — retry once after "
                        f"{OI_QUERY_MIN_INTERVAL_S:.0f}s"
                    )
                    sleep_open_interest_interval()
                    self._account_monitor.begin_oi_query()
                    code = _broker.get_open_interest(
                        user_id, self._futures_account, 1)
                    _log(
                        "部署前持倉查詢 Pre-deploy GetOpenInterestGW retry: "
                        f"code={code}"
                    )
                    _maybe_note_sk_return(self, "GetOpenInterestGW", code)
                if open_interest_query_rejected(code):
                    self._predeploy_oi_failed = True
                    self._predeploy_oi_unknown_reason = (
                        f"GetOpenInterestGW code={code}"
                    )
                    _log(
                        "持倉查詢被拒 Pre-deploy GetOpenInterestGW rejected: "
                        f"code={code} — real position UNKNOWN"
                    )
                elif self._oi_wait_must_block():
                    # The OnOpenInterest reply arrives asynchronously through
                    # the UI queue — observed ~10s after the query. Headless
                    # drains the queue here (no update_idletasks).
                    self._wait_oi_snapshot_blocking()
                else:
                    # GUI: after(100) poll so the Tk thread is not frozen.
                    _deadline = time.time() + OI_SNAPSHOT_TIMEOUT_S

                    def _poll_oi():
                        if (self._account_monitor.oi_snapshot_received
                                or time.time() >= _deadline):
                            try:
                                _after_oi_wait()
                            finally:
                                self._deploy_pending = False
                            return
                        self.root.after(100, _poll_oi)

                    self._deploy_pending = True
                    self.root.after(100, _poll_oi)
                    return True
            except Exception as e:
                self._predeploy_oi_failed = True
                self._predeploy_oi_unknown_reason = f"{type(e).__name__}: {e}"
                _log(f"部署前持倉查詢失敗 Pre-deploy position check failed: {e}")
        return _after_oi_wait()


    def _deploy_live_continue(
            self, req: DeployRequest, strategy_cls, is_regime_deploy,
            regime_cfg, news_enabled, news_tier2_enabled, news_directional,
            resume_session, trading_mode, bot_name) -> bool:
        """Finish deploy after the OI snapshot wait / Existing-Position confirm."""
        symbol = self.symbol_var.get().strip()
        try:
            point_value = int(self.pv_var.get())
        except ValueError:
            point_value = 200

        strategy = strategy_cls()

        log_dir = os.path.join(project_root, "data", "live")
        if is_regime_deploy:
            from src.live.regime_switching_runner import RegimeSwitchingRunner
            # PER-BOT: only this deploy's checkbox turns the breaker on, so
            # a news bot and a baseline bot can run side by side. A plain
            # LiveRunner deploy never gets news gating.
            news_cfg = _resolve_news_config(
                self._settings,
                regime_enabled=is_regime_deploy,
                news_enabled=news_enabled,
                tier2_enabled=news_tier2_enabled,
                suppress_scope=("conflicting_leg" if news_directional
                                else "both"),
            )
            self._live_runner = RegimeSwitchingRunner(
                strategy, symbol, point_value=point_value,
                log_dir=log_dir, bot_name=bot_name,
                strategy_display_name="Regime 切換 Switching",
                regime_cfg=regime_cfg,
                long_strategy_name=regime_cfg.long_strategy,
                short_strategy_name=regime_cfg.short_strategy,
                strategies_registry=STRATEGIES,
                news_cfg=news_cfg,
            )
            if news_cfg is not None:
                _log(f"新聞框架已啟用 News framework enabled "
                     f"(tier2={news_cfg.tier2_enabled}, "
                     f"scope={news_cfg.suppress_scope}, "
                     f"signal={bool(news_cfg.signal_path)}, "
                     f"events={bool(news_cfg.events_path)})")
            self._regime_manager = self._live_runner.regime_manager
        else:
            self._live_runner = LiveRunner(
                strategy, symbol, point_value=point_value,
                log_dir=log_dir, bot_name=bot_name,
                strategy_display_name=self.strategy_var.get(),
            )
            self._regime_manager = None
        self._live_runner.acquire_lock()
        # Last bot this process deployed. _stop_live does not clear it.
        self._exit_marker_dir = self._live_runner.bot_dir
        self._position_ledger = PositionLedger(
            self._live_runner.bot_dir,
            bot_id=os.path.basename(os.path.normpath(self._live_runner.bot_dir)),
            account=lambda: self._futures_account or "")
        self._live_runner.trading_mode = trading_mode
        self._live_runner.broker.trade_source = _mode_to_source(trading_mode)
        self._live_runner.daily_loss_limit = self._trading_guard.daily_loss_limit
        # Issue #168: snapshot the guard into session.json on each save.
        # Do not rebind self._trading_guard — the fill poller holds it.
        # A runner double that has no session writer simply skips this.
        _set_guard = getattr(self._live_runner, "set_guard_state_provider", None)
        if callable(_set_guard):
            _set_guard(self._trading_guard.to_dict)
        # Per-bot 15:00 baseline. Independent of session.json, so a fresh
        # deploy and --resume both keep it. Do not rebind
        # self._trading_guard — the fill poller holds that object.
        try:
            from src.live.loss_baseline import DailyLossBaseline
            self._loss_view = None
            self._loss_baseline = DailyLossBaseline(
                os.path.join(self._live_runner.bot_dir, "loss_baseline.json"),
                getattr(self, "_futures_account", "") or "")
            self._loss_baseline.load(_taipei_now())
        except Exception as exc:
            self._loss_baseline = None
            _log(f"[LOSS] baseline load failed: [{type(exc).__name__}] {exc}")
        self._live_runner._allow_live_override = self._settings.get("allow_live_override", False)
        _opt_in = self._settings.get("dashboard_auto_opt_in") or frozenset()
        self._live_runner._dashboard_auto_opt_in = bot_name in _opt_in
        _shared = self._settings.get("shared_book_opt_in") or frozenset()
        self._live_runner._shared_book_opt_in = bot_name in _shared
        _caps = self._settings.get("mode_switch_max_loss_ntd") or {}
        self._live_runner._mode_switch_loss_cap = _mreq.effective_loss_cap(
            _caps.get(bot_name))
        # Fail closed: only an attended GUI deploy (origin exactly "gui"
        # and this app is not headless) may honor a live mode from
        # mode_override.json. A missing request or origin arms the guard.
        # This does not change trading_mode assigned above, so
        # `deploy --mode auto` stays an explicit deploy choice.
        _origin = getattr(req, "origin", None) if req is not None else None
        arm_headless_file_guard(
            self._live_runner,
            app_headless=bool(getattr(self, "_headless", False)),
            origin=_origin,
        )
        self._live_runner.on_mode_changed = self._on_mode_changed
        self._live_runner.mode_switch_veto = (
            lambda: "真實委託等待成交中 real order fill pending"
            if self._trading_guard.fill_pending else None
        )

        # Open debug log, then arm the native dump. A faulthandler open
        # failure must not abort the deploy.
        _open_debug_log(self._live_runner.bot_dir)
        try:
            enable_reconnect_faulthandler(self._live_runner.bot_dir)
        except Exception as e:
            _log(
                f"[RECONNECT] faulthandler not armed: [{type(e).__name__}] {e}")

        # Route regime logging into the app's _log()
        if self._regime_manager is not None:
            regime_logger = logging.getLogger("src.regime")
            if not any(isinstance(h, _AppLogHandler) for h in regime_logger.handlers):
                handler = _AppLogHandler()
                handler.setFormatter(logging.Formatter("%(message)s"))
                regime_logger.addHandler(handler)
                regime_logger.setLevel(logging.DEBUG)

        # Route Discord and LiveRunner logging into the app's _log()
        attach_app_log_handlers()

        # Initialize Discord notifications. A pre-boot alert may already
        # have installed the worker; replacing it would leak that client.
        global _discord
        from src.live.discord_notify import DiscordNotifier
        bot_token = self._settings.get("discord_bot_token", "")
        channel_id = self._settings.get("discord_channel_id", "")
        evolution_channel_id = self._settings.get(
            "discord_evolution_channel_id", "")
        daily_report_channel_id = self._settings.get(
            "discord_daily_report_channel_id", "")
        regime_channel_id = self._settings.get(
            "discord_regime_channel_id", "")
        if isinstance(_discord, DiscordNotifier):
            _discord._bot_name = bot_name
            _discord._symbol = symbol
            _discord._evolution_channel_id = (
                evolution_channel_id.strip() if evolution_channel_id else "")
            _discord._daily_report_channel_id = (
                daily_report_channel_id.strip() if daily_report_channel_id else "")
            _discord._regime_channel_id = (
                regime_channel_id.strip() if regime_channel_id else "")
        else:
            _discord = DiscordNotifier(
                bot_token, channel_id,
                bot_name=bot_name, symbol=symbol,
                evolution_channel_id=evolution_channel_id,
                daily_report_channel_id=daily_report_channel_id,
                regime_channel_id=regime_channel_id)
        flush_sign = getattr(self, "_flush_cert_sign_failed_alert", None)
        if callable(flush_sign):
            try:
                flush_sign()
            except Exception:
                pass
        _deploy_mode_zh = {"paper": "模擬", "semi_auto": "半自動",
                           "auto": "全自動"}.get(trading_mode, trading_mode)
        if _discord.enabled:
            if not is_regime_deploy:
                _discord.bot_deployed(
                    strategy=self.strategy_var.get(),
                    mode=_deploy_mode_zh,
                    version=APP_VERSION,
                )
            _log(f"Discord 通知已啟用 Discord notifications enabled")

        # Route regime announcements through Discord (regime channel)
        if self._regime_manager is not None:
            self._regime_manager.discord_notify_cb = lambda msg: (
                _discord.notify_regime(msg) if _discord is not None and _discord.enabled else None
            )
        if hasattr(self._live_runner, "on_regime_swap_cb"):
            self._live_runner.on_regime_swap_cb = lambda f, t, s: (
                _discord.regime_swap(f, t, s) if _discord is not None and _discord.enabled else None
            )
        # News circuit-breaker announcements share the regime channel
        # (falls back to the main channel when unconfigured).
        if hasattr(self._live_runner, "on_news_notify_cb"):
            self._live_runner.on_news_notify_cb = _notify_news

        # Debug: log resolved order symbol and query stock list
        order_sym = resolve_order_symbol(symbol)
        _log(f"委託商品 Order symbol: {symbol} -> {order_sym}")
        if _com_available and skQ and self._quote_connected:
            try:
                # Query multiple market types to find TMF order codes
                # 2=期貨T盤, 7=期貨全盤, 9=客製化期貨
                for mkt in (2, 7, 9):
                    rc = _broker.request_stock_list(mkt)
                    if isinstance(rc, int) and rc != 0:
                        _log(f"商品列表查詢 RequestStockList({mkt}) code={rc}")
            except Exception as e:
                _log(f"商品列表查詢失敗 RequestStockList error: {e}")

        # Restore previous session if resuming
        if resume_session:
            n = self._live_runner.restore_session(resume_session)
            self._live_log_msg(f"恢復交易紀錄 Resumed session: {n} trades restored", "status")

            if (hasattr(self._live_runner, '_active_leg')
                    and self._live_runner._active_leg in ("long", "short")):
                _leg_zh = {"long": "做多 LONG", "short": "做空 SHORT"}
                _leg_label = _leg_zh[self._live_runner._active_leg]
                _strat = self._live_runner.strategy_display_name
                self._live_log_msg(
                    f"[RESUME] Active leg restored: {_leg_label} ({_strat})",
                    "status")

            # Issue #79 + #168: reconcile the guard with the restored
            # position and, when an order was in flight, restart the fill
            # poller. See _reconcile_resumed_guard.
            self._reconcile_resumed_guard(resume_session, trading_mode, symbol)

            # Issue #79 (sub-problem C): explicitly re-sync the mode tag now,
            # before warmup/replay begins. The var was set at deploy time, but
            # re-asserting it here (and guarding _check_mode_override while
            # _is_reloading) keeps the tag from momentarily blanking during
            # history replay until a manual mode switch restores it.
            combo_label = self._mode_key_to_combo.get(
                self._trading_mode, self._trading_mode)
            self.trading_mode_var.set(combo_label)
            self._live_log_msg(
                f"[RESUME] Trading mode restored: {self._trading_mode}", "status")

        # Regime deploy Discord — AFTER restore_session so the restored leg
        # can be included in the same message.
        if is_regime_deploy and _discord is not None and _discord.enabled:
            _restored_leg = ""
            _restored_strat = ""
            if (hasattr(self._live_runner, '_active_leg')
                    and self._live_runner._active_leg in ("long", "short")):
                _restored_leg = self._live_runner._active_leg
                _restored_strat = self._live_runner.strategy_display_name
            _discord.bot_deployed_regime(
                long_strategy=regime_cfg.long_strategy,
                short_strategy=regime_cfg.short_strategy,
                mode=_deploy_mode_zh,
                version=APP_VERSION,
                restored_leg=_restored_leg,
                restored_strategy=_restored_strat,
                news_enabled=news_enabled,
                news_tier2=news_tier2_enabled,
                news_directional=news_directional,
            )
            if self._live_runner.regime_idle:
                _discord.regime_idle_warning()
                _log("REGIME IDLE: signals suppressed — awaiting classification")
        self._update_regime_status()

        # Register callbacks
        self._live_runner.on("on_bar", lambda b: self.root.after(0, self._on_live_bar, b))
        self._live_runner.on("on_decision", lambda d: self.root.after(0, self._on_live_decision, d))
        self._live_runner.on("on_status", lambda s: self.root.after(0, self._live_log_msg, s, "status"))
        self._live_runner.on("on_alert", lambda m: self.root.after(0, self._on_restore_alert, m))
        self._live_runner.on("on_daily_report", lambda r: self.root.after(0, self._on_live_daily_report, r))

        # Set data source for live mode
        self._data_source = "即時交易 Live (tick)"

        # Disable controls while live bot is running
        self.btn_api.config(state=tk.DISABLED)
        self.btn_tv.config(state=tk.DISABLED)
        self.btn_update.config(state=tk.DISABLED)  # no updates while a bot runs
        self.btn_deploy.config(text="停止機器人 Stop Bot", style="Danger.TButton")
        self.symbol_combo.config(state=tk.DISABLED)
        self.strategy_combo.config(state=tk.DISABLED)
        if is_regime_deploy:
            self.strategy_var.set("Regime 切換 Switching")
        self.chart_tf_combo.config(state="readonly")
        self.chart_tf_var.set("Native")
        self._update_manual_order_buttons()

        mode_labels = {"paper": "模擬 Paper", "semi_auto": "半自動 Semi-Auto", "auto": "全自動 Auto"}
        mode_label = mode_labels.get(trading_mode, trading_mode)
        if is_regime_deploy:
            if news_enabled:
                news_label = "ON+Tier2" if news_tier2_enabled else "ON"
                if news_directional:
                    news_label += "+Dir"
            else:
                news_label = "OFF"
            self._live_log_msg(
                f"部署中 Deploying: Regime Switching [{bot_name}] on {symbol} "
                f"模式={mode_label} (Long={regime_cfg.long_strategy}, Short={regime_cfg.short_strategy}"
                f", 📰News={news_label})",
                "status")
        else:
            self._live_log_msg(
                f"部署中 Deploying: {strategy.name} on {symbol} [{bot_name}] "
                f"模式={mode_label}", "status")
        _log(f"部署即時機器人 Deploying live bot: {strategy.name} on {symbol} [{bot_name}] mode={trading_mode}")

        if trading_mode == "semi_auto":
            self._live_log_msg(
                "*** 半自動模式 SEMI-AUTO MODE — 模擬成交後將提示下單確認 ***", "exit")
        elif trading_mode == "auto":
            self._live_log_msg(
                "*** 全自動模式 AUTO MODE — 模擬成交後自動下單 ***", "exit")

        # Main-loop heartbeat + hung-but-alive watchdog (issue #157).
        # Started before warmup so a COM call on this thread is stamped.
        self._start_main_heartbeat()

        # Start warmup
        self._start_live_warmup()
        return True

    def _start_live_warmup(self):
        """Fetch historical bars at strategy's native timeframe for warmup."""
        runner = self._live_runner
        if not runner:
            return

        params = runner.get_warmup_params()
        kt = params["kline_type"]
        km = params["kline_minute"]
        days = params["days_back"]

        symbol = runner.symbol
        self._live_log_msg(f"暖機中 Warming up: fetching {days} days of data...", "status")

        # Always fetch fresh data for live warmup
        if _com_available and self._quote_connected:
            self._live_warmup_via_com(kt, km, days)
        elif _tv_available:
            self._live_warmup_via_tv(kt, km)
        else:
            self._live_log_msg("無資料來源 No data source for warmup", "status")
            self._abort_deploy("no data source for warmup")

    def _live_warmup_via_com(self, kline_type, kline_minute, days):
        """Fetch warmup data via COM API."""
        self._live_warmup_mode = True
        self._live_warmup_data = []

        dt_end = _taipei_now()
        dt_start = dt_end - timedelta(days=days)
        start_str = dt_start.strftime("%Y%m%d")
        end_str = dt_end.strftime("%Y%m%d")

        symbol = self._live_runner.symbol
        kline_sym = resolve_kline_symbol(symbol)
        _log(f"COM暖機查詢 COM warmup fetch: {kline_sym} (for {symbol}) type={kline_type} "
             f"min={kline_minute} {start_str}~{end_str}")

        try:
            code = _broker.request_kline(
                kline_sym, kline_type, 1, 0, start_str, end_str, kline_minute)
            if code != 0:
                msg = _return_code_text(code)
                _log(f"暖機查詢失敗 Warmup fetch failed: code={code} {msg}")
                self._live_log_msg(
                    f"暖機查詢失敗 Warmup failed: code={code} {msg}", "status")
                self._live_warmup_mode = False
                self._abort_deploy(f"warmup fetch failed: code={code} {msg}")
                return
        except Exception as e:
            _log(f"暖機錯誤 Warmup error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
            self._live_warmup_mode = False
            self._abort_deploy(f"warmup error: {type(e).__name__}: {e}")
            return

        # Safety timeout — if OnKLineComplete never fires, stop gracefully
        self._warmup_timeout_id = self.root.after(
            30_000, self._warmup_timeout)

    def _warmup_timeout(self):
        """Safety net: stop the bot if warmup never completes."""
        self._warmup_timeout_id = None
        if self._live_warmup_mode:
            _log("暖機逾時 Warmup timeout — no data received in 30s")
            self._live_log_msg("暖機逾時 Warmup timeout (30s)", "status")
            self._live_warmup_mode = False
            self._abort_deploy("warmup timeout (30s, no data)")

    def _live_warmup_via_tv(self, kline_type, kline_minute):
        """Fetch warmup data via TradingView (in thread)."""
        runner = self._live_runner
        tv_interval_name = TV_INTERVALS.get((kline_type, kline_minute))
        if not tv_interval_name:
            self._live_log_msg(f"TV不支援此週期 Unsupported interval for TV", "status")
            self._abort_deploy("TV warmup: unsupported interval")
            return

        tv_symbol = resolve_tv_symbol(runner.symbol)
        self._live_log_msg(f"TradingView暖機 TV warmup: {tv_symbol}...", "status")

        def _worker():
            try:
                tv_interval = getattr(TvInterval, tv_interval_name)
                df, err = fetch_tv_dataframe(tv_symbol, "TAIFEX", tv_interval)
                if err:
                    self.root.after(0, lambda: self._live_log_msg(
                        f"TV暖機失敗 {err.message}", "status"))
                    self.root.after(0, self._abort_deploy,
                                    f"TV warmup failed: {err.message}")
                    return

                kline_strings = tv_dataframe_to_kline_strings(df)

                def _finish():
                    count = runner.feed_warmup_bars(kline_strings)
                    self._live_log_msg(f"TV暖機完成 TV warmup done: {count} bars", "status")
                    self._update_live_status()
                    self._update_live_results()
                    self._update_manual_order_buttons()
                    self._start_account_polling()
                    self._start_live_tick_subscription()

                self.root.after(0, _finish)
            except Exception as e:
                _log(f"TV暖機錯誤: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
                self.root.after(0, lambda err=e: self._live_log_msg(f"TV暖機錯誤: {err}", "status"))
                self.root.after(0, self._abort_deploy,
                                f"TV warmup error: {type(e).__name__}: {e}")

        threading.Thread(target=_worker, daemon=True).start()

    def _on_live_warmup_complete(self):
        """Called when COM warmup KLine data is complete."""
        self._live_warmup_mode = False
        if self._warmup_timeout_id:
            self.root.after_cancel(self._warmup_timeout_id)
            self._warmup_timeout_id = None

        if not self._live_runner:
            return

        data = list(self._live_warmup_data)
        self._live_warmup_data = []

        count = self._live_runner.feed_warmup_bars(data)
        self._live_log_msg(f"COM暖機完成 COM warmup done: {count} bars", "status")
        self._update_live_status()
        self._update_live_results()  # enable chart button & populate _last_bars
        self._update_manual_order_buttons()
        self._start_account_polling()
        # Issue #58: settlement-day detection must NEVER block tick
        # subscription.  If holidays lookup raises (e.g. broken package
        # bundling in a frozen EXE), the bot would silently hang after
        # warmup.  Isolate the failure here as a belt-and-braces guard
        # on top of the spec fix + defensive fallback in holidays.py.
        try:
            self._notify_if_settlement_day()
        except Exception as e:
            _log(f"結算日通知錯誤 Settlement notify failed (ignored): "
                 f"[{type(e).__name__}] {e}")
        self._start_live_tick_subscription()

    def _on_reload_progress(self, done: int, total: int) -> None:
        """Progress hook for LiveRunner.reload_1m_bars (issue #79).

        Logs every batch and pumps the Tk event loop so the window stays
        painted during a long bar reload. Uses update_idletasks() (redraw
        only) rather than update() on purpose: a full update() would
        dispatch queued user input — a "Stop Bot" click mid-reload would
        re-enter _stop_live() and clear self._live_runner underneath the
        still-running reload, crashing on return. update_idletasks() keeps
        the UI responsive-looking without that re-entrancy hazard.
        """
        if total:
            self._live_log_msg(
                f"[RESUME] Reloading bars: {done}/{total}...", "status")
        else:
            self._live_log_msg(
                f"[RESUME] Reloading bars: {done}...", "status")
        try:
            self.root.update_idletasks()
        except Exception:
            pass  # window may be tearing down — never break the reload

    # ── Tick-based live data feed ──

    def _on_tick_subscription_active(self, symbol: str) -> None:
        """Release the relogin slot and announce a resumed restart.

        Runs the moment ticks are live. A failure here must not look
        like a failed ``RequestTicks`` (this sits in that try).
        """
        release = getattr(self, "_release_relogin_slot", None)
        if callable(release):
            try:
                release()
            except Exception as exc:
                _log(f"[RESTART] relogin slot release failed: "
                     f"[{type(exc).__name__}] {exc}")
            self._release_relogin_slot = None
        try:
            self._notify_degraded_restart_recovered(symbol)
        except Exception as exc:
            _log(f"[RESTART] recovered notify failed: "
                 f"[{type(exc).__name__}] {exc}")

    def _notify_degraded_restart_recovered(self, symbol: str) -> None:
        """One Discord line when ``auto_restart.json`` still has pending_notify.

        The write keeps ``session_key`` and sets ``pending_notify`` false,
        so a second call does not send again and does not re-open the
        once-per-session restart.
        """
        runner = getattr(self, "_live_runner", None)
        if runner is None:
            return
        bot_dir = getattr(runner, "bot_dir", "") or ""
        if not bot_dir:
            return
        from src.live.degraded_restart import (
            clear_pending_notify, load_auto_restart,
        )
        data = load_auto_restart(bot_dir)
        if not isinstance(data, dict) or data.get("pending_notify") is not True:
            return
        _log(f"[RESTART] resumed after degraded restart: {symbol} "
             f"session={data.get('session_key')}")
        session_key = str(data.get("session_key") or "")
        strategy = ""
        strat = getattr(runner, "strategy", None)
        if strat is not None:
            strategy = str(getattr(strat, "name", "") or strat.__class__.__name__)
        broker = getattr(runner, "broker", None)
        try:
            size = int(getattr(broker, "position_size", 0) or 0)
        except (TypeError, ValueError):
            size = 0
        if size > 0:
            side = getattr(broker, "position_side", None)
            side_s = getattr(side, "value", "") if side is not None else ""
            position = f"{side_s} x{size}".strip()
        else:
            position = "FLAT"
        mode = str(getattr(self, "_trading_mode", "") or "")
        discord = _discord
        if discord is not None and getattr(discord, "enabled", False):
            method = getattr(discord, "degraded_restart_recovered", None)
            if callable(method):
                method(strategy=strategy, position=position, mode=mode,
                       session_key=session_key)
            else:
                discord.notify(
                    f"報價已恢復 Quote restarted: {strategy} {position} "
                    f"{mode} {session_key}")
        # Flip only after the send so a failed send can be retried.
        # session_key stays; only pending_notify changes.
        clear_pending_notify(bot_dir)

    def _start_live_tick_subscription(self):
        """Subscribe to real-time ticks via COM and build 1-min bars."""
        if not self._live_runner:
            return

        # Reload saved 1-min bars from CSV (for resumed sessions).
        # Issue #79: for long-lookback strategies the reload can re-feed
        # thousands of bars through fresh HTF aggregators in one blocking
        # call, freezing the UI for seconds. Pass a progress callback that
        # logs every 500 bars and pumps the Tk event loop so the window
        # stays painted/responsive during the reload.
        n_reloaded = self._live_runner.reload_1m_bars(
            progress_cb=self._on_reload_progress)
        if n_reloaded > 0:
            self._live_log_msg(
                f"已載入歷史1分K Reloaded {n_reloaded} saved 1m bars from CSV", "status")
        # Resume can land inside the session-end window. Flatten now;
        # do not wait for the next 1-min bar. A persisted halt stays put.
        flatten = getattr(self, "_flatten_session_end_after_resume", None)
        if callable(flatten):
            flatten()

        symbol = self._live_runner.symbol
        # MTX00/TMF00 use TX00 ticks (same TAIEX index prices)
        cfg = SYMBOL_CONFIG.get(symbol, {})
        tick_sym = cfg.get("tick_symbol", symbol)
        self._live_tick_symbol = symbol  # keep original for logging/orders
        self._live_tick_com_symbol = tick_sym  # actual COM subscription symbol
        self._live_bar_builder = BarBuilder(symbol, interval=60)

        if not _com_available or not self._quote_connected:
            self._live_log_msg("未連線 Not connected, cannot subscribe to ticks", "status")
            self._abort_deploy("Not connected, cannot subscribe to ticks")
            return

        # Suppress strategy during history tick catchup — no trades on old data
        self._live_runner.suppress_strategy = True

        sym_note = f" (via {tick_sym})" if tick_sym != symbol else ""
        self._live_log_msg(f"訂閱即時報價 Subscribing to ticks: {symbol}{sym_note}...", "status")
        try:
            result = _broker.request_ticks(0, tick_sym)
            # COM may return (code, stockIdx) tuple or just an int
            if isinstance(result, (list, tuple)):
                code = result[0]
            else:
                code = result
            if code != 0 and code >= 3000:
                msg = _return_code_text(code)
                self._live_log_msg(f"訂閱失敗 Tick subscribe failed: {msg}", "status")
                self._abort_deploy(f"tick subscribe failed: code={code} {msg}")
                return
            self._live_tick_active = True
            self._tick_watchdog.on_tick()
            self._tick_watchdog.active = True
            # Tell the watchdog the order symbol so it knows about the
            # 13:30 settlement-day close for front-month contracts.
            self._tick_watchdog.order_symbol = resolve_order_symbol(symbol)
            self._live_log_msg(f"已訂閱 Tick subscription active for {symbol}", "status")
            _log(f"即時報價訂閱成功 Tick subscription OK: {symbol}, result={result}")
            self._on_tick_subscription_active(symbol)
            self._arm_quote_window_from_subscription()
        except Exception as e:
            _log(f"報價訂閱錯誤 Tick subscribe error: [{type(e).__name__}] {e}\n{traceback.format_exc()}")
            self._live_log_msg(f"訂閱錯誤 Subscribe error: {e}", "status")
            self._abort_deploy(f"tick subscribe error: {type(e).__name__}: {e}")

        # Start draining tick queue on main thread
        self._drain_tick_queue()
        # Schedule periodic status updates (every 30s)
        self._schedule_status_update()

    # Tick watchdog thresholds now live in TickWatchdog class

    _STATUS_POLL_INTERVAL_S = 30
    _FREEZE_DETECT_FACTOR = 3

    def _schedule_status_update(self):
        """Periodically update the live status panel + tick watchdog."""
        if not self._live_runner or self._live_runner.state != LiveState.RUNNING:
            return

        # Issue #98: detect machine sleep/freeze. If wall-clock jumped
        # significantly more than the poll interval, COM likely dumped
        # buffered ticks that the stale-tick defense dropped (>120s old),
        # leaving bars permanently missing. Trigger a resubscribe so the
        # replay+dedup pipeline backfills them.
        now = time.time()
        last = getattr(self, '_last_status_poll_wall', 0.0)
        if last > 0:
            elapsed = now - last
            expected = self._STATUS_POLL_INTERVAL_S
            if elapsed > expected * self._FREEZE_DETECT_FACTOR:
                _log(f"Wake-from-freeze detected: expected ~{expected}s poll "
                     f"interval, got {elapsed:.1f}s — triggering resubscribe")
                self._live_log_msg(
                    f"系統休眠偵測 Wake-from-freeze ({elapsed:.0f}s gap) "
                    "— re-subscribing ticks", "status")
                self._last_status_poll_wall = now
                self._resubscribe_ticks()
                self._live_poll_id = self.root.after(
                    self._STATUS_POLL_INTERVAL_S * 1000,
                    self._schedule_status_update)
                return
        self._last_status_poll_wall = now

        self._update_live_status()
        self._check_tick_watchdog()
        self._check_session_end_close()
        self._check_session_end_report()
        self._check_weekly_evolution()
        self._check_regime_poll()
        self._check_margin_sync()
        self._live_poll_id = self.root.after(
            self._STATUS_POLL_INTERVAL_S * 1000,
            self._schedule_status_update)

    def _check_margin_sync(self):
        """Keep data/taifex_margin.json fresh (download runs off the Tk thread).

        ``trading.taifex_margin_sync: false`` stops the download; the entry
        gate then uses the last cache or the built-in table.
        """
        try:
            settings = getattr(self, "_settings", None) or {}
            if settings.get("taifex_margin_sync", True) is False:
                return
            sync = getattr(self, "_margin_sync", None)
            if sync is None:
                sync = _margin_table.MarginSync(
                    _margin_table.default_cache_path(),
                    notify=_notify_margin_change, log=_safe_log)
                self._margin_sync = sync
            sync.poll()
        except Exception as e:
            _log(f"[MARGIN] sync poll error: [{type(e).__name__}] {e}")

    def _check_regime_poll(self):
        """Run regime orchestration poll for RegimeSwitchingRunner bots.

        A real bot (semi_auto / auto) returns without classifying only while
        a real order is queued (``_session_end_exit_pending``) or awaiting
        its fill (``fill_pending``) AND the session-end force close is due
        (``_session_end_close_due_minutes``). Outside that window — after
        05:00, and mid-session — the poll runs as before, even if a flag
        is still set. Paper, and any poll with neither flag set, always
        calls ``on_status_poll``.
        """
        if not hasattr(self._live_runner, 'on_status_poll'):
            return
        if (self._trading_mode in ("semi_auto", "auto")
                and (self._session_end_exit_pending
                     or self._trading_guard.fill_pending)
                and _session_end_close_due_minutes(
                    self._live_runner,
                    self._SESSION_END_CLOSE_MINUTES,
                    self._SETTLEMENT_END_CLOSE_MINUTES) is not None):
            _log("[REGIME] classify deferred while a real order is pending")
            return
        try:
            self._live_runner.on_status_poll()
            self._update_regime_status()
        except Exception as e:
            _log(f"[REGIME] on_status_poll error: {e}")

    _SESSION_END_CLOSE_MINUTES = 2          # normal session: close 2 min before
    _SETTLEMENT_END_CLOSE_MINUTES = 5       # settlement day: close 5 min before
    _SETTLEMENT_NO_ENTRY_MINUTES = 60       # settlement day: block entries 60 min before close
    _SESSION_END_REPORT_MIN_MINUTES = 1     # issue #92: keep deferring the
                                            # session-end report while its real
                                            # exit fill is in flight, down to
                                            # this many min before close, then
                                            # generate anyway (never lose it)

    def _is_settlement_no_entry_window(self, order_symbol: str) -> bool:
        """True if a new ENTRY should be blocked due to settlement-day rule.

        Returns True only when ALL of:
          - today is the 3rd-Wed settlement day (or shifted by holiday)
          - order_symbol is the front-month contract (back-months unaffected)
          - we're within ``_SETTLEMENT_NO_ENTRY_MINUTES`` of the 13:30 close

        Issue #58: if holidays lookup fails, return False — entries proceed
        normally rather than being blocked by a broken check.  The fail-safe
        for actual settlement-day protection is ``_check_session_end_close``
        which force-closes before 13:30 anyway.
        """
        try:
            from src.market_data.holidays import is_settlement_day, is_front_month_contract
            now = _taipei_now()
            if not is_settlement_day(now):
                return False
            if not is_front_month_contract(order_symbol, now):
                return False
            mins = minutes_until_session_close(order_symbol)
            return mins is not None and mins <= self._SETTLEMENT_NO_ENTRY_MINUTES
        except Exception as e:
            _log(f"結算日進場檢查失敗 Settlement no-entry check failed (ignored): "
                 f"[{type(e).__name__}] {e}")
            return False

    def _notify_if_settlement_day(self) -> None:
        """Log + Discord notify if today is settlement day for the front-month.

        Called once per session when warmup completes. Helps the user
        plan around the early 13:30 close + the no-entry window.
        """
        if not self._live_runner:
            return
        from src.market_data.holidays import is_settlement_day, is_front_month_contract
        now = _taipei_now()
        if not is_settlement_day(now):
            return
        order_sym = resolve_order_symbol(self._live_runner.symbol)
        if not is_front_month_contract(order_sym, now):
            return
        msg = (f"⚠️ 結算日 SETTLEMENT DAY for {order_sym}: "
               f"AM session closes at 13:30 (not 13:45). "
               f"New entries blocked from 12:30, force-close at 13:25.")
        self._live_log_msg(msg, "exit")
        if _discord and _discord.enabled:
            try:
                _discord.notify(msg, priority=True)
            except Exception:
                pass

    def _flatten_session_end_after_resume(self) -> None:
        """Run the session-end flatten immediately after a resume.

        A restart child can finish login and position resume already
        inside 04:58–05:00 / 13:43–13:45 (or the settlement window).
        This uses the existing flatten check and does not wait for a
        new 1-min bar. A persisted halt is left untouched.
        """
        guard = getattr(self, "_trading_guard", None)
        if guard is not None and getattr(guard, "halted", False):
            return
        runner = getattr(self, "_live_runner", None)
        if runner is None:
            return
        try:
            if int(getattr(runner.broker, "position_size", 0) or 0) <= 0:
                return
        except (TypeError, ValueError):
            return
        # The FORCE_CLOSE decision is what sends the real flatten. Live
        # callbacks already route that decision; do not send a second order.
        self._check_session_end_close()

    def _check_session_end_close(self):
        """Force-close open positions before market session ends.

        Prevents positions from staying open over weekends or overnight gaps.
        Normal: triggers 2 min before close (13:43 AM, 04:58 night).
        Settlement day (3rd Wed) + front-month: triggers 5 min before
        the early 13:30 close (i.e. ~13:25), avoiding TAIFEX auto-settlement.
        """
        if not self._live_runner or self._live_runner.broker.position_size == 0:
            return
        # Larger buffer on settlement day for the front-month contract.
        # Issue #58: if holidays detection fails, degrade to normal-day
        # close buffer rather than breaking the force-close entirely.
        mins = _session_end_close_due_minutes(
            self._live_runner,
            self._SESSION_END_CLOSE_MINUTES,
            self._SETTLEMENT_END_CLOSE_MINUTES)
        if mins is None:
            return

        # Force close the position
        runner = self._live_runner
        bars = runner._aggregated_bars
        if not bars:
            return
        last_bar = bars[-1]
        # Use wall-clock time (Taiwan) for exit_dt — force_close fires
        # mid-bar at ~2 min before session end, so neither bar open nor
        # bar end time reflects the actual close moment.
        now_tpe = _taipei_now().replace(tzinfo=None)
        last_close_dt = now_tpe.strftime("%Y-%m-%d %H:%M:%S")
        side = runner.broker.position_side.value if runner.broker.position_side else ""

        self._live_log_msg(
            f"盤前自動平倉 Session-end auto close: {mins}min to close, "
            f"force closing position", "exit")
        # Issue #61: force-close at the FRESHEST available price, not the
        # strategy-TF aggregated bar close (last_bar.close), which is read
        # at a 30s-poll moment unrelated to any bar boundary and can be
        # many minutes stale (incident: agg=45,879 vs true fill 45,778,
        # ~101pt gap). _get_latest_price() returns tick > 1m > agg; only on
        # the startup edge where nothing fresher exists do we fall back to
        # last_bar.close (never force-close at 0 / skip the close).
        exit_price, price_src = self._get_latest_price()
        if exit_price <= 0:
            exit_price = last_bar.close
        # Issue #235: book the last processed bar, not _bar_index (the
        # next bar). Claim the trade so the next bar's
        # _check_for_trade_close cannot log a second TRADE_CLOSE.
        runner.broker.force_close(
            runner.force_close_bar_index(), exit_price, last_close_dt)
        if runner.broker.trades:
            runner._claim_trade_close_log(runner.broker.trades[-1])
        runner._log_decision(
            last_bar, "FORCE_CLOSE", side,
            "session_end", exit_price,
            f"auto close {mins}min before session end (price src: {price_src})",
        )
        runner._auto_save_session()
        # Issue #92: this force-close's REAL exit fill (an OnNewData deal
        # row) arrives asynchronously ~seconds later. Flag it so the
        # session-end daily report (checked next, same poll) waits for the
        # real price instead of snapshotting 0. Only real-mode trades get a
        # broker fill; paper trades never do, so don't make them wait.
        last_trade = runner.broker.trades[-1] if runner.broker.trades else None
        self._session_end_exit_pending = bool(
            last_trade is not None and last_trade.source == "real")

    def _check_session_end_report(self):
        """Fire the daily-report hook near each session close.

        Runs on the same 30s cadence as ``_check_session_end_close`` and
        mirrors its settlement-aware threshold (2 min normal, 5 min on
        settlement day for the front-month). Fires regardless of
        position state — flat bots still produce a report. Per-session
        debounce lives inside ``LiveRunner._generate_daily_report``.
        """
        if not self._live_runner or self._live_runner.state != LiveState.RUNNING:
            return
        mins = _session_end_close_due_minutes(
            self._live_runner,
            self._SESSION_END_CLOSE_MINUTES,
            self._SETTLEMENT_END_CLOSE_MINUTES)
        if mins is None:
            return
        # Issue #92: hold the report while the session-end force-close's
        # real exit fill is still in flight (flag set in
        # _check_session_end_close). The fill lands async ~seconds after the
        # close; generating now snapshots real_exit_price=0 into the report
        # JSON and session.json, and the {date}_{session} debounce blocks any
        # later correction (Discord's fill-confirm timer shows the right
        # price, so the two disagree). A subsequent poll — once _on_new_data
        # has recorded the real price — generates it correctly.
        if self._session_end_exit_pending:
            broker = self._live_runner.broker
            last = broker.trades[-1] if broker.trades else None
            real_exit_recorded = last is None or last.real_exit_price != 0
            if should_defer_session_end_report(
                    exit_pending=True,
                    real_exit_recorded=real_exit_recorded,
                    minutes_to_close=mins,
                    min_minutes_before_close=self._SESSION_END_REPORT_MIN_MINUTES):
                _log("SESSION-END REPORT DEFERRED: awaiting real exit fill "
                     f"(mins_to_close={mins})")
                return
            # Real price recorded, or the final-minute fallback fired — stop
            # deferring so this and later polls generate the report.
            self._session_end_exit_pending = False
        self._live_runner._generate_daily_report()

    def _check_weekly_evolution(self):
        """Run the weekly auto-evolution AFTER the Saturday close.

        Disabled for regime switching bots — baseline tracks
        ``type(runner.strategy)`` which chases whichever leg is active.

        Post-close (≥ 05:05 TPE Saturday) is deliberate: the session-end
        force-close and final daily report are done, the market is
        quiet, and the week's data is complete. Latched per ISO week so
        the 30s poll fires it exactly once; a bot deployed later on
        Saturday still gets its run on the first post-deploy poll. The
        latch is also a file in the bot directory (``started`` → ``done``
        when the attempt's history line is written), so restarting the bot
        after a finished run does not run the pipeline a second time,
        while a run that died (or ended on a retryable infrastructure
        error) is retried once ``SLOT_STARTED_GUARD_S`` has passed.
        """
        if not self._settings.get("evolution_auto_pipeline", True):
            return
        if not self._live_runner or self._live_runner.state != LiveState.RUNNING:
            return
        if hasattr(self._live_runner, 'on_status_poll'):
            return
        from src.evolution import notify as _evo_notify
        if not _evo_notify.is_post_close_evolution_window():
            return
        if is_market_open():
            return  # safety: never compete with a live session
        now = _taipei_now()
        week_key = _evo_notify.weekly_slot_key(now)
        if self._weekly_evo_done == week_key:
            return
        bot_dir = getattr(self._live_runner, "bot_dir", None)
        if _evo_notify.weekly_slot_taken(bot_dir, week_key, now=now):
            # Not latched in memory: a "started" slot inside its guard
            # window is retried by a later poll once the window passes.
            if getattr(self, "_weekly_evo_skip_logged", None) != week_key:
                self._weekly_evo_skip_logged = week_key
                self._live_log_msg(
                    f"🧬 本週自動演化已執行或正在執行（{week_key}），重啟後不重跑。"
                    f"Weekly auto-evolution for {week_key} already finished "
                    "or may still be running; not starting another.", "status")
            return
        self._weekly_evo_done = week_key
        _evo_notify.mark_weekly_slot(bot_dir, week_key, now=now)
        self._live_log_msg(
            "🧬 週末自動演化 Weekly auto-evolution (post-close) starting...",
            "status")
        try:
            self._bot_evolution(auto_run=True)
        except Exception as e:
            err_msg = f"weekly auto-evolution failed: [{type(e).__name__}] {e}"
            _log(err_msg)
            if _discord is not None and _discord.enabled:
                try:
                    _discord.notify_evolution(f"🧬 EVO ERROR: {err_msg}")
                except Exception:
                    pass

    def _check_tick_watchdog(self):
        """Delegate tick health check to TickWatchdog and act on the result."""
        wd = self._tick_watchdog
        wd.active = self._live_tick_active

        # Zombie-subscription detection: RequestTicks returned OK but no
        # tick has arrived. Spot it once per minute past the 60s mark so
        # the debug log shows the gap explicitly (otherwise it just looks
        # like a quiet market). Only log during open market hours.
        if (self._live_tick_active
                and self._ticks_requested_at
                and not self._first_tick_after_request_logged
                and is_market_open()):
            since_req = time.time() - self._ticks_requested_at
            if since_req > 60 and int(since_req) % 60 < 35:
                _log_debug(
                    f"[TICKS] WARNING: No ticks for {since_req:.0f}s after "
                    "RequestTicks — possible zombie subscription")

        action = wd.check()

        mins = wd.elapsed_minutes()
        # Per-check telemetry: cheap to grep, lets us reconstruct the watchdog
        # trajectory across a stale-tick incident from the debug log alone.
        _log_debug(
            f"[WATCHDOG] check: elapsed={mins}m action={action!r} "
            f"active={wd.active} warn_disconnect_count={self._warn_disconnect_count} "
            f"auth_expired={bool(getattr(self, '_auth_expired', False))} "
            f"code={getattr(self, '_auth_expired_code', None)}")

        recover = getattr(self, "_maybe_auth_expired_recovery", None)
        if callable(recover):
            try:
                recover()
            except Exception as exc:
                _log_debug(
                    f"[WATCHDOG] auth-expiry recovery skipped: "
                    f"[{type(exc).__name__}] {exc}")

        health = getattr(self, "_check_skcom_sign_health", None)
        if callable(health):
            try:
                health()
            except Exception as exc:
                _log_debug(
                    f"[WATCHDOG] SKCOM sign health skipped: "
                    f"[{type(exc).__name__}] {exc}")

        if action is None:
            return

        if action == "session_resubscribe":
            _log_debug(
                f"[WATCHDOG] action=session_resubscribe — new session, "
                "calling _resubscribe_ticks()")
            _log("Tick watchdog: session transition — resubscribing for new session")
            self._live_log_msg(
                "新盤重新訂閱 New session — re-subscribing ticks", "status")
            code = self._resubscribe_ticks()
            # Advance last_tick_time so the trigger condition clears.
            # Without this, every 30s check re-fires session_resubscribe
            # forever because last_tick_time still corresponds to the
            # prior closed-market period (issue #66).
            self._tick_watchdog.on_session_resubscribe()
            # RequestTicks==0 with IsConnected()==0 is already down.
            # Start #178 now instead of the ~150s warn ladder.
            self._quote_down_if_resubscribe_disconnected(code)

        elif action == "reconnect":
            # Fast ladder and the stood-down slow retry both return this
            # action, so both use the #178 path below: _on_disconnected
            # notes the link host. There is no second reconnect mechanism.
            _log_debug(
                f"[WATCHDOG] action=reconnect — elapsed={mins}m > RECONNECT_TIMEOUT, "
                "forcing _on_disconnected()")
            _log(f"Tick watchdog: no ticks for {mins}m, forcing full reconnect")
            self._live_log_msg(
                f"強制重連 Force reconnect — no ticks for {mins}m", "status")
            if _com_available:
                try:
                    self._on_disconnected()
                except Exception:
                    self._on_disconnected()

        elif action == "resubscribe":
            _log_debug(
                f"[WATCHDOG] Entering resubscribe path "
                f"(elapsed={mins}m > RESUBSCRIBE_TIMEOUT)")
            _log(f"Tick watchdog: no ticks for {mins}m, re-subscribing")
            self._live_log_msg(
                f"重新訂閱 Re-subscribing ticks — no ticks for {mins}m", "status")
            self._resubscribe_ticks()

        elif action == "warn":
            self._live_log_msg(
                f"警告 No ticks for {mins}m — connection may be lost", "status")
            _log(f"Tick watchdog: no ticks for {mins}m")
            _log_debug(
                f"[WATCHDOG] action=warn — elapsed={mins}m > WARN_TIMEOUT, "
                "probing IsConnected() (will require 2 consecutive bad reads "
                "before forcing disconnect)")
            # Bug C: the old code immediately called _on_disconnected() on any
            # IsConnected()!=1 reading, bypassing the resubscribe→reconnect
            # ladder TickWatchdog was designed to drive. The watchdog already
            # escalates to "resubscribe" at 5min and "reconnect" at 10min;
            # the IsConnected probe is only a tie-breaker. Require TWO
            # consecutive bad reads (≈30s apart on the 30s schedule_status_update
            # cadence) before short-circuiting to disconnect. One bad read alone
            # is treated as noise and the ladder is allowed to continue.
            if _com_available:
                try:
                    ic = _broker.is_quote_connected()
                except Exception as e:
                    ic = None
                    _log_debug(
                        f"[WATCHDOG] IsConnected() raised: "
                        f"[{type(e).__name__}] {e} — treating as bad read")
                if ic == 1:
                    if self._warn_disconnect_count:
                        _log_debug(
                            f"[WATCHDOG] IsConnected()=1 — resetting "
                            f"warn_disconnect_count "
                            f"(was {self._warn_disconnect_count})")
                    self._warn_disconnect_count = 0
                else:
                    self._warn_disconnect_count += 1
                    _log_debug(
                        f"[WATCHDOG] IsConnected()={ic} — "
                        f"warn_disconnect_count={self._warn_disconnect_count}/2")
                    if self._warn_disconnect_count >= 2:
                        _log_debug(
                            f"[WATCHDOG] IsConnected()={ic} for 2 consecutive "
                            "warn checks — forcing disconnect")
                        self._warn_disconnect_count = 0
                        self._on_disconnected()
                    else:
                        _log_debug(
                            "[WATCHDOG] One bad IsConnected() read — "
                            "deferring to watchdog ladder (will re-check "
                            "in ~30s)")

    def _drain_tick_queue(self):
        """Drain pending ticks from _tick_queue on the main thread.

        COM tick callbacks put raw tuples into _tick_queue from the COM thread.
        This method is scheduled via root.after() and processes up to 500 ticks
        per frame to keep the UI responsive, then reschedules itself.
        """
        if not self._live_tick_active:
            # Drain any remaining ticks then stop polling
            while not _tick_queue.empty():
                try:
                    _tick_queue.get_nowait()
                except queue.Empty:
                    break
            return
        count = 0
        while count < 500:
            try:
                tick_data = _tick_queue.get_nowait()
            except queue.Empty:
                break
            self._on_com_tick(*tick_data)
            count += 1
        # Reschedule: 10ms if ticks still pending, 50ms otherwise
        delay = 10 if not _tick_queue.empty() else 50
        self.root.after(delay, self._drain_tick_queue)

    def _on_com_tick(self, date: int, time_hms: int, time_millismicros: int,
                     bid: int, ask: int, close: int, qty: int, simulate: int,
                     is_history: bool = False):
        """Process a COM tick callback — runs on Tkinter main thread.

        Converts raw COM tick data to Tick, feeds to BarBuilder.
        When a 1-min bar completes, routes to LiveRunner.

        A fresh tick records ``_last_fresh_tick_at`` before the runner
        check. GUI idle and headless warmup have no RUNNING runner, and
        the 15s timeout still needs that clock. The bar builder and the
        strategy feed still require a RUNNING runner.
        """
        # The timestamp drives the freshness gate and the staleness
        # classification (issues #50 / #105). Record it before refusing
        # a tick that arrived with no RUNNING runner.
        try:
            dt_aware = combine_sk_datetime(date, time_hms, time_millismicros)
            dt = dt_aware.replace(tzinfo=None) if dt_aware.tzinfo else dt_aware
        except Exception:
            return
        now_naive = _taipei_now().replace(tzinfo=None)
        tick_age = (now_naive - dt).total_seconds()
        if tick_age <= HISTORY_STALENESS_SECONDS:
            self._note_fresh_quote_tick()
        if not self._live_runner or self._live_runner.state != LiveState.RUNNING:
            return
        if not self._live_bar_builder:
            return

        self._live_tick_count += 1

        if (not is_history or not self._live_history_done
                or tick_age <= HISTORY_STALENESS_SECONDS):
            # Update watchdog: live ticks always, history ticks during replay,
            # and any FRESH tick regardless of the flag. Issue #105: COM can
            # deliver the entire live stream through OnNotifyHistoryTicksLONG,
            # so a flag-only gate starves the watchdog while ticks pour in and
            # forces a pointless resubscribe every 5 minutes.
            # Issue #179: a stale replay tick restarts the staleness clock
            # (that is why a silent day reconnects about every 10 min) but
            # is not a live tick, so it must not clear the zero-tick streak.
            self._tick_watchdog.on_tick(
                live=tick_age <= HISTORY_STALENESS_SECONDS)
            # A fresh tick is the only proof the one-shot resubscribe
            # worked. Stale replay restarts the watchdog clock and must
            # not clear DEGRADED.
            if tick_age <= HISTORY_STALENESS_SECONDS:
                # ``_last_fresh_tick_at`` was recorded above, before the
                # runner check. This call only clears a stuck DEGRADED.
                self._clear_quote_stuck_if_ticks_resumed()
            # A real tick means the COM session is alive — clear Bug C's
            # warn-shortcut counter so a transient IsConnected glitch
            # earlier doesn't carry over.
            if self._warn_disconnect_count:
                _log_debug(
                    f"[WATCHDOG] real tick received — resetting "
                    f"warn_disconnect_count (was {self._warn_disconnect_count})")
                self._warn_disconnect_count = 0
            # Log first tick after a RequestTicks so we can spot zombie
            # subscriptions (RequestTicks returned OK but no tick ever came).
            if (self._ticks_requested_at
                    and not self._first_tick_after_request_logged):
                self._first_tick_after_request_logged = True
                latency = time.time() - self._ticks_requested_at
                _log_debug(
                    f"[TICKS] First tick received after resubscription "
                    f"({latency:.2f}s since RequestTicks)")

        # Detect transition from history to live ticks.
        # The is_history flag is untrusted in BOTH directions; tick age
        # decides. Issue #50: COM sometimes sends historical ticks via
        # OnNotifyTicksLONG (is_history=False) — trusting the flag clears
        # suppress_strategy on the FIRST replay tick and the strategy trades
        # on hours-old data. Issue #105 is the mirror: COM sent the whole
        # live stream via OnNotifyHistoryTicksLONG (is_history=True), so the
        # transition never fired and the bot sat suppressed forever.
        verdict = classify_tick(
            tick_age_seconds=tick_age,
            is_history_flag=is_history,
            live_history_done=self._live_history_done,
        )

        if verdict == "transition":
            # Genuine first live tick — enable strategy and log
            self._live_history_done = True
            self._live_history_tick_count = self._live_tick_count
            self._live_runner.suppress_strategy = False
            # Issue #79: reloading window is over — live hot-swap mode
            # overrides may now be honored again.
            self._live_runner._is_reloading = False
            status = self._live_runner.get_status()
            self._live_log_msg(
                f"歷史報價完成 History ticks done: {self._live_tick_count} ticks, "
                f"{status['bars_1m']} 1m bars built. Now receiving live ticks.",
                "status",
            )
            self._update_live_status()
            self._update_live_results()
        elif verdict == "drop":
            # Stale replay tick after live transition (bot 271 scenario).
            # Dropping prevents BarBuilder from creating fake live bars.
            self._live_stale_drops = getattr(self, "_live_stale_drops", 0) + 1
            if self._live_stale_drops <= 5 or self._live_stale_drops % 1000 == 0:
                _log(f"[STALE TICK DROPPED] live mode, tick is {tick_age:.0f}s old "
                     f"(dt={dt}) — count={self._live_stale_drops}")
            return
        else:
            # verdict == "keep"
            # Diagnostic for mis-labelled history ticks (issue #50).
            if (not is_history and not self._live_history_done
                    and tick_age > HISTORY_STALENESS_SECONDS
                    and self._live_tick_count <= 5):
                _log(f"[STALE TICK] is_history=False but tick is {tick_age:.0f}s old "
                     f"(dt={dt}), keeping suppress_strategy=True")

        # Skip ticks during closed market (settlement/reference data at 14:50 etc.)
        if not is_market_open(dt):
            return

        # Scale tick prices to match KLine convention (COM ticks are 100x KLine)
        cfg = SYMBOL_CONFIG.get(self._live_tick_symbol, {})
        divisor = cfg.get("tick_divisor", 1)
        price = close // divisor
        bid_scaled = bid // divisor
        ask_scaled = ask // divisor
        self._live_last_tick_price = price
        self._live_last_tick_dt = dt  # naive Taipei; paired staleness guard for force-close
        # Mirror into the runner BEFORE the BarBuilder feed below, so when a
        # completed 1-min bar triggers an entry fill the runner already holds
        # the tick that closed the bar (next-open fill for 1-min strategies).
        if self._live_runner:
            self._live_runner.latest_tick_price = price
            self._live_runner.latest_tick_dt = dt

        # Log first few live ticks to verify timestamp/price convention
        if self._live_history_done and self._live_tick_count <= self._live_history_tick_count + 5:
            _log(f"[DEBUG TICK] raw: date={date} time={time_hms} ms={time_millismicros} "
                 f"-> dt={dt} price={close} scaled={price} qty={qty}")

        tick = Tick(
            symbol=self._live_tick_symbol,
            dt=dt,
            price=price,
            qty=qty,
            bid=bid_scaled,
            ask=ask_scaled,
            simulate=bool(simulate),
        )

        # Real-time TP/SL check on every tick (fills at exact price).
        # Issue #168: restored exits are already on the broker, so the
        # first live tick — this call, once history replay has finished —
        # evaluates them immediately. A gapped stop fills at the tick.
        if self._live_runner and self._live_history_done:
            tick_dt = dt.strftime("%Y-%m-%d %H:%M:%S") if dt else ""
            result = self._live_runner.check_tick_exit(price, tick_dt)
            if result:
                self._live_log_msg(
                    f"即時停損停利 Tick exit: {result['tag']} @ {result['price']} "
                    f"PnL={result['pnl']:+}",
                    "trade",
                )

        # Feed tick to BarBuilder — returns completed 1-min bar on boundary cross
        completed_1m = self._live_bar_builder.on_tick(tick)

        if completed_1m is not None:
            # Feed completed 1-min bar to LiveRunner
            agg_bar = self._live_runner.feed_1m_bar(completed_1m)

            # Only log live 1m bars (not the flood of historical catchup)
            if self._live_history_done:
                self._live_log_msg(
                    f"1分K 1m: {completed_1m.dt.strftime('%H:%M')} "
                    f"O={completed_1m.open} C={completed_1m.close} V={completed_1m.volume}",
                    "status",
                )
                # Log current TP/SL levels when a position is open.
                # Only works for strategies using broker.exit(limit=, stop=).
                exit_info = self._live_runner.get_exit_info()
                if exit_info:
                    tp = f"TP={exit_info['limit']:,}" if exit_info["limit"] else "TP=--"
                    sl = f"SL={exit_info['stop']:,}" if exit_info["stop"] else "SL=--"
                    ep = exit_info["entry_price"]
                    cp = completed_1m.close
                    side = exit_info["side"]
                    pnl_pts = (cp - ep) if side == "LONG" else (ep - cp)
                    pnl = pnl_pts * self._live_runner.broker.point_value
                    self._live_log_msg(
                        f"  持倉 {side}@{ep:,} | {tp} {sl} | "
                        f"現價={cp:,} ({pnl_pts:+}pts {pnl:+,})",
                        "status",
                    )

            # Push updates to live chart.
            # Always poll the aggregator's in-progress bar (if any) so the
            # chart shows the NEW partial immediately after a boundary cross,
            # not 1 minute later when the next 1-min bar arrives (issue #44).
            if self._live_history_done and self._live_chart and self._live_chart.is_alive:
                if agg_bar is not None:
                    self._live_chart.push_bar(agg_bar)
                partial = self._live_runner.get_partial_bar()
                if partial is not None:
                    self._live_chart.push_partial(partial)

            if agg_bar is not None and self._live_history_done:
                self._live_log_msg(
                    f"聚合K棒 Aggregated bar: {agg_bar.dt.strftime('%H:%M')} "
                    f"O={agg_bar.open} H={agg_bar.high} "
                    f"L={agg_bar.low} C={agg_bar.close}",
                    "bar",
                )
                self._update_live_results()
                self._update_live_status()

    # ── Live UI updates ──

    def _on_mode_combo_changed(self, event=None) -> None:
        """User picked a new mode from the dropdown."""
        label = self.trading_mode_var.get()
        new_mode = self._mode_combo_to_key.get(label)
        if not new_mode or not self._live_runner:
            return
        if new_mode == self._trading_mode:
            return
        old_mode = self._trading_mode
        user_confirmed = False
        if new_mode == "auto":
            user_confirmed = messagebox.askokcancel(
                "確認切換 Confirm Mode Switch",
                "切換至全自動模式？機器人將直接送出真實委託，不再逐筆確認下單。\n\n"
                "Switch to FULL-AUTO mode? The bot will place REAL orders "
                "without per-order confirmation prompts.",
                icon="warning",
            )
            if not user_confirmed:
                self.trading_mode_var.set(self._mode_key_to_combo.get(old_mode, old_mode))
                return
        self._live_runner._apply_mode_switch(new_mode, user_confirmed=user_confirmed)
        if self._trading_mode == old_mode:
            # Switch was rejected — revert combo to current mode
            self.trading_mode_var.set(self._mode_key_to_combo.get(old_mode, old_mode))

    def _on_mode_changed(self, old_mode: str, new_mode: str) -> None:
        """Callback from LiveRunner when trading mode changes via hot-swap.

        The Discord notification is fired HERE, not inside
        LiveRunner._apply_mode_switch, because LiveRunner is
        notification-agnostic (it holds no notifier reference) and every
        other Discord notification in this app — order_sent,
        fill_confirmed, daily_report, bot_stopped — is fired from this
        GUI layer in response to a LiveRunner callback/event. Keeping the
        mode-switch notification here preserves that separation.
        """
        # An operator (or any other) mode change ends the fill-timeout
        # downgrade. A later deal for that order must not climb back to auto.
        self._fill_timeout_restore_marker = None
        self._trading_mode = new_mode
        combo_label = self._mode_key_to_combo.get(new_mode, new_mode)
        self.trading_mode_var.set(combo_label)
        # Paper never ran update_pnl, so the guard's net is still 0.
        # A switch onto real orders has to wait for a rights reply
        # before a new entry, same as a real deploy. A real→real switch
        # keeps the hold it already has.
        real_modes = ("semi_auto", "auto")
        if new_mode in real_modes and old_mode not in real_modes:
            _configure_equity_entry_hold(self, True)
            self._apply_link_gate()
        if _discord is not None and _discord.enabled:
            try:
                _discord.mode_switched(old_mode, new_mode)
            except Exception:
                pass  # best-effort; a notification failure must not break the switch

    # ── Dashboard mode request (headless; src/live/mode_request.py) ──

    def _mode_request_tracker(self) -> "_mreq.ModeRequestTracker":
        tracker = getattr(self, "_mode_req_tracker", None)
        if tracker is None:
            tracker = _mreq.ModeRequestTracker()
            self._mode_req_tracker = tracker
        return tracker

    def _mode_switch_state(self) -> "_mreq.SwitchState":
        runner = self._live_runner
        guard = self._trading_guard
        broker = getattr(runner, "broker", None) if runner is not None else None
        return _mreq.SwitchState(
            current_mode=self._trading_mode,
            has_runner=runner is not None,
            sim_position_open=int(getattr(broker, "position_size", 0) or 0) > 0,
            fill_pending=bool(guard.fill_pending),
            fill_poller_active=bool(self._fill_poller.active),
            replaying=bool(runner is not None and (
                getattr(runner, "_is_reloading", False)
                or getattr(runner, "suppress_strategy", False))),
            order_lib_ready=bool(
                _com_available and skO is not None
                and getattr(self, "_logged_in", False)),
            has_futures_account=bool(self._futures_account),
            guard_halted=bool(guard.halted),
            guard_paused=bool(guard.paused),
            link_entries_blocked=bool(getattr(guard, "link_entries_blocked", False)),
        )

    def _mode_request_now(self):
        clock = getattr(self, "_mode_request_clock", None)
        if callable(clock):
            return clock()
        return _taipei_now()

    def _control_file_pending(self, bot_dir: str) -> bool:
        from src.live.headless import control_file_path
        return os.path.isfile(control_file_path(bot_dir))

    def _service_mode_request(self, bot_dir: str) -> None:
        """Consume ``mode_request.json``; called on the headless 2 s poll.

        Main thread. An auto request starts an OpenInterest query and
        returns; later polls finish it (never blocks Tk). A pending
        CONTROL file owns this tick: the mode request is refused.
        """
        runner = self._live_runner
        bot_dir = getattr(runner, "bot_dir", None) or bot_dir
        tracker = self._mode_request_tracker()
        if tracker.unwritten is not None:
            path, payload = tracker.unwritten
            try:
                _mreq.write_result(path, payload)
                tracker.unwritten = None
            except Exception as e:
                _log(f"[MODE REQUEST] result write retry failed: [{type(e).__name__}] {e}")
        control_pending = self._control_file_pending(bot_dir)
        if control_pending and tracker.pending is not None:
            req = tracker.finish()
            self._finish_mode_request(
                bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED,
                "已有 CONTROL 指令待處理，請稍後再試", req)
        if control_pending:
            if not os.path.isfile(_mreq.request_path(bot_dir)):
                return
            req, err = _mreq.consume_request(bot_dir)
            if err is not None:
                if not tracker.seen(err.request_id):
                    tracker.mark_handled(err.request_id)
                    self._finish_mode_request(
                        bot_dir, err.request_id, err.mode, _mreq.STATUS_REFUSED,
                        err.reason)
                return
            if req is None or tracker.seen(req.request_id):
                return
            tracker.mark_handled(req.request_id)
            self._finish_mode_request(
                bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED,
                "已有 CONTROL 指令待處理，請稍後再試", req)
            return
        if tracker.pending is not None:
            self._continue_auto_mode_request(bot_dir)
        elif self._account_monitor.oi_query_in_flight(OI_SNAPSHOT_TIMEOUT_S):
            # A late reply to that query would answer ours. Leave the
            # request file for a later poll.
            return
        req, err = _mreq.consume_request(bot_dir)
        if err is not None:
            if tracker.seen(err.request_id):
                return
            tracker.mark_handled(err.request_id)
            self._finish_mode_request(
                bot_dir, err.request_id, err.mode, _mreq.STATUS_REFUSED, err.reason)
            return
        if req is None:
            return
        if tracker.seen(req.request_id):
            _log(f"[MODE REQUEST] duplicate request_id={req.request_id} ignored")
            return
        tracker.mark_handled(req.request_id)
        if tracker.pending is not None:
            self._finish_mode_request(
                bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED,
                "已有模式切換請求處理中，請稍後再試", req)
            return
        reason = _mreq.expiry_reason(req.requested_at, self._mode_request_now())
        if reason is None and req.mode == "auto":
            if not getattr(runner, "_dashboard_auto_opt_in", False):
                reason = "此機器人未在設定中允許從儀表板切換實單"
            elif not getattr(runner, "_allow_live_override", False):
                # Before any GetOpenInterestGW / GetFutureRights call.
                reason = "設定 allow_live_override 為關閉，拒絕切換實單"
            else:
                cap = getattr(runner, "_mode_switch_loss_cap",
                              _mreq.MAX_MODE_SWITCH_LOSS_LIMIT_NTD)
                reason = _mreq.loss_limit_reason(req.loss_limit, cap)
        if reason is None:
            reason = _mreq.gate_reason(req, self._mode_switch_state())
        if reason is None and req.mode == "auto" and self._account_query_blocked():
            # Rights and the book are stale while the reply link is down.
            # Do not query, and do not switch to REAL.
            reason = "報價／回報連線未恢復，實單進場暫停中，請稍後再試"
        if reason:
            self._finish_mode_request(
                bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED, reason, req)
            return
        if req.mode == "paper":
            self._apply_requested_mode(bot_dir, req)
            return
        self._start_auto_mode_request(bot_dir, req)

    def _start_auto_mode_request(self, bot_dir: str, req) -> None:
        """Fresh OpenInterest query, same as the pre-deploy check (#202),
        and a fresh FutureRights query for today's net P&L."""
        user_id = self.login_user_var.get().strip()
        monitor = self._account_monitor
        rights_seq = monitor.rights_seq
        for name, label in (("GetOpenInterestGW", "持倉"), ("GetFutureRights", "帳戶權益數")):
            try:
                if name == "GetOpenInterestGW":
                    monitor.begin_oi_query()
                    code = _broker.get_open_interest(
                        user_id, self._futures_account, 1)
                else:
                    code = _broker.get_future_rights(
                        user_id, self._futures_account, 1)
            except Exception as e:
                _log(f"[MODE REQUEST] {name} failed: [{type(e).__name__}] {e}")
                self._finish_mode_request(
                    bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED,
                    f"{label}未知（查詢失敗：{type(e).__name__}）", req)
                return
            _log(f"[MODE REQUEST] {name} code={code} id={req.request_id}")
            _maybe_note_sk_return(self, name, code)
            if open_interest_query_rejected(code):
                self._finish_mode_request(
                    bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED,
                    f"{label}未知（查詢被拒 code={code}）", req)
                return
        self._mode_request_tracker().start(req, OI_SNAPSHOT_TIMEOUT_S, rights_seq=rights_seq)
        self._finish_mode_request(
            bot_dir, req.request_id, req.mode, _mreq.STATUS_CHECKING,
            "查詢帳戶持倉中", req)

    def _continue_auto_mode_request(self, bot_dir: str) -> None:
        tracker = self._mode_request_tracker()
        monitor = self._account_monitor
        oi_done = monitor.oi_snapshot_received
        holding = oi_done and monitor.has_open_positions()
        shared_note = ""
        runner = self._live_runner
        if (holding and runner is not None
                and getattr(runner, "_shared_book_opt_in", False) is True):
            # Opted-in bot: other bots' accounted lots do not block it; its
            # own log must be flat (this paper process manages no lot).
            att = self._shared_book_attribution(
                runner.bot_dir, runner.symbol, own_may_hold=False)
            holding = not att.ok
            shared_note = f"（共用帳戶：{att.reason}）"
        rights_done = monitor.rights_seq > tracker.rights_seq_at_start
        step = tracker.poll(holding or (oi_done and rights_done))
        if step in (tracker.WAITING, tracker.IDLE):
            return
        req = tracker.finish()

        def _refuse(reason: str) -> None:
            self._finish_mode_request(
                bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED, reason, req)

        if step == tracker.TIMEOUT:
            what = "持倉" if not oi_done else "帳戶權益數"
            _refuse(f"{what}未知（逾時：{tracker.timeout_s:.0f} 秒內未收到{what}回報）")
            return
        if holding:
            _refuse("帳戶已有未平倉部位，拒絕切換至全自動："
                    + _mreq.format_positions(monitor.positions) + shared_note)
            return
        # A paper bot never checked the account's day P&L against a limit.
        # Check it against the new one now, or a real entry could go out
        # before the next account poll pauses the guard.
        display = monitor.compute_display()
        if not display.valid:
            _refuse("帳戶權益數未知（無法解析帳戶淨損益）")
            return
        now = _taipei_now()
        view = self._observe_loss_baseline(now)
        net = view.loss_today if view is not None else display.net_pnl_int
        day_key = view.day_key if view is not None else _tg.trading_day_key(now)
        if net < -req.loss_limit:
            if view is None:
                _refuse(f"帳戶淨損益 {net:+,} 已超過每日虧損上限 -{req.loss_limit:,}，拒絕切換至全自動")
            else:
                _refuse(
                    f"今日損益 {view.loss_today:+,}（帳戶 {view.account_net:+,}）"
                    f"已超過每日虧損上限 -{req.loss_limit:,}，拒絕切換至全自動")
            return
        # The book was flat when the reply landed. Re-check everything else:
        # a sim entry, a fill or a replay may have started while we waited.
        reason = _mreq.gate_reason(req, self._mode_switch_state())
        if reason:
            _refuse(reason)
            return
        guard = self._trading_guard
        runner = self._live_runner
        # _pause_day_key rides along: restoring `paused` without it would
        # leave the pause keyless, and a keyless pause is never released
        # by the trading-day boundary — the bot would silently fall back
        # to the old latch until its next deploy.
        saved = (guard.daily_loss_limit, runner.daily_loss_limit,
                 guard._last_net_pnl, guard.paused, guard._pause_day_key)
        guard.arm_for_live_switch(req.loss_limit)
        # Same clock as the account-display poll. A pause recorded on
        # this attempt has to carry today's key, or the 15:00 boundary
        # can never release it. The strict pre-check above makes a new
        # pause unreachable today; the key is what keeps that fragile.
        guard.update_pnl(net, day_key=day_key)
        runner.daily_loss_limit = req.loss_limit
        if not self._apply_requested_mode(bot_dir, req):
            # The switch was refused. Do not leave this attempt's account
            # P&L (or a pause it caused) on a bot that is still in paper.
            guard.daily_loss_limit, runner.daily_loss_limit = saved[0], saved[1]
            guard._last_net_pnl = saved[2]
            guard.paused = saved[3]
            guard._pause_day_key = saved[4]

    def _apply_requested_mode(self, bot_dir: str, req) -> bool:
        """Apply through ``LiveRunner._apply_mode_switch``; True on success."""
        runner = self._live_runner
        emitted: list[str] = []
        callbacks = getattr(runner, "_callbacks", None)
        hook = emitted.append
        if isinstance(callbacks, dict):
            callbacks.setdefault("on_status", []).append(hook)
        try:
            # user_confirmed is the GUI dialog only. A dashboard request
            # does not bypass allow_live_override.
            runner._apply_mode_switch(req.mode, user_confirmed=False)
        finally:
            if isinstance(callbacks, dict):
                try:
                    callbacks.get("on_status", []).remove(hook)
                except ValueError:
                    pass
        if runner.trading_mode == req.mode and self._trading_mode == req.mode:
            if req.mode == "auto":
                self._live_log_msg(
                    "*** 全自動模式 AUTO MODE — 模擬成交後自動下單 "
                    f"(每日虧損上限 {req.loss_limit:,} NTD) ***", "exit")
            self._finish_mode_request(
                bot_dir, req.request_id, req.mode, _mreq.STATUS_ACCEPTED,
                f"已切換至{_mreq.mode_label(req.mode)}模式", req)
            return True
        why = next((m for m in emitted if str(m).startswith("[MODE]")), "")
        self._finish_mode_request(
            bot_dir, req.request_id, req.mode, _mreq.STATUS_REFUSED,
            f"模式切換被拒：{why or '狀態未改變'}", req)
        return False

    def _finish_mode_request(self, bot_dir: str, request_id: str, mode: str,
                             status: str, reason: str, req=None) -> None:
        """Result file, audit row, live log, and a Discord notice on a refused auto."""
        at = _taipei_now().isoformat(timespec="seconds")
        payload = _mreq.result_payload(request_id, mode, status, reason, at)
        tracker = self._mode_request_tracker()
        tracker.unwritten = None
        try:
            _mreq.write_result(bot_dir, payload)
        except Exception as e:
            _log(f"[MODE REQUEST] result write failed: [{type(e).__name__}] {e}")
            if status != _mreq.STATUS_CHECKING:
                tracker.unwritten = (bot_dir, payload)
        if status == _mreq.STATUS_CHECKING:
            _log(f"[MODE REQUEST] {mode} id={request_id}: {reason}")
            return
        by = getattr(req, "requested_by", "") if req is not None else ""
        audit = f"{status} mode={mode or '?'} id={request_id or '?'} by={by or '?'}: {reason}"
        try:
            self._log_order_decision("MODE_SWITCH_REQUEST", audit)
        except Exception as e:
            _log(f"[MODE REQUEST] audit row failed: [{type(e).__name__}] {e}")
        verdict = "已接受 accepted" if status == _mreq.STATUS_ACCEPTED else "已拒絕 refused"
        self._live_log_msg(
            f"[MODE REQUEST] 模式切換請求{verdict} → {mode or '?'}: {reason}", "status")
        if status == _mreq.STATUS_REFUSED and mode == "auto":
            if not tracker.allow_refused_notice():
                _log("[MODE REQUEST] Discord notice skipped (rate limit)")
            elif _discord is not None and _discord.enabled:
                try:
                    _discord.mode_switch_refused(mode, reason, by)
                except Exception:
                    pass  # best-effort

    def _on_live_bar(self, bar):
        """Callback when an aggregated bar is processed.

        Live status is driven by ``on_status`` / ``_update_live_status``
        (tick path), not the retired 1-min poll complete handler.
        """
        pass

    def _on_live_decision(self, decision):
        """Callback when a trading decision is made."""
        action = decision["action"]
        tag_map = {
            "ENTRY": "entry", "ENTRY_FILL": "entry",
            "EXIT_ORDER": "exit", "CLOSE": "exit",
            "TRADE_CLOSE": "exit", "FORCE_CLOSE": "exit",
        }
        tag = tag_map.get(action, "status")

        msg = (f"{decision['action']} {decision['side']} "
               f"tag={decision['tag']} price={decision['price']:,} "
               f"({decision['reason']})")
        self._live_log_msg(msg, tag)

        # Push trade marker to live chart on trade close (including force close)
        if action in ("TRADE_CLOSE", "FORCE_CLOSE") and self._live_chart and self._live_chart.is_alive:
            if self._live_runner and self._live_runner.broker.trades:
                trades = self._live_runner.broker.trades
                self._live_chart.push_trade(trades[-1], len(trades) - 1)

        # Refresh trade detail tree on close events
        if action in ("TRADE_CLOSE", "FORCE_CLOSE") and self._live_runner:
            try:
                result = self._live_runner.get_result()
                bars = self._live_runner.get_bars()
                self._display_results(result, bars)
            except Exception:
                pass

        # Semi-auto / Auto: handle real orders on fills
        if self._trading_mode in ("semi_auto", "auto") and action in ("ENTRY_FILL", "TRADE_CLOSE", "FORCE_CLOSE"):
            self._handle_semi_auto_order(decision)

    def _on_live_daily_report(self, report: dict) -> None:
        """Forward end-of-session daily report to Discord and the live log.

        After the standard daily-report Discord post, also runs the
        evolution-notify hook: score the bot's accumulated trades, compare
        against the persisted baseline, and announce on improvement
        (issue: strategy-improvement notifications missing). All
        evolution work is best-effort — daily report must never fail
        because of fitness scoring or Discord side-effects.
        """
        date = report.get("date", "?")
        summary = report.get("summary", {}) or {}
        self._live_log_msg(
            f"每日報告已產生 Daily report saved: data/daily-reports/{date}.json "
            f"({summary.get('total_trades', 0)} trades, "
            f"P&L {summary.get('total_pnl', 0):+,})",
            "status",
        )
        if _discord is not None and _discord.enabled:
            try:
                _discord.daily_report(report)
            except Exception as e:
                _log(f"Discord daily_report() failed: [{type(e).__name__}] {e}")

        if _discord is None:
            _log("Discord daily report skipped: notifier not initialized")
        elif not _discord.enabled:
            _log("Discord daily report skipped: notifier disabled "
                 "(missing token or channel_id)")

        # Evolution: fitness scoring + improvement notification.
        try:
            self._run_evolution_check_after_report()
        except Exception as e:
            _log(f"evolution notify hook failed: [{type(e).__name__}] {e}")

        # Regime classification is now driven by the switching runner's
        # wall-clock poll (classify_session), not by the daily report.
        # Refresh the live-tab regime indicator.
        self.root.after(0, self._update_regime_status)

    def _run_evolution_check_after_report(self) -> None:
        """Score the running bot and fire a Discord notification on improvement.

        Extracted from ``_on_live_daily_report`` so the broad
        ``try/except`` wrapping it can't accidentally swallow logic
        bugs in the daily-report path itself.  Kept private because
        the only correct call site is the daily-report callback.
        """
        if self._live_runner is None:
            return
        if hasattr(self._live_runner, 'on_status_poll'):
            return
        broker = getattr(self._live_runner, "broker", None)
        if broker is None:
            return
        trades = list(getattr(broker, "trades", []) or [])
        if not trades:
            return  # nothing to score yet
        equity_curve = list(getattr(broker, "equity_curve", []) or [])
        bot_dir = getattr(self._live_runner, "bot_dir", None)
        if not bot_dir:
            return

        from src.evolution.notify import (
            check_and_notify_after_report,
            should_run_evolution_check,
            ImprovementVerdict,
        )

        cadence = self._settings.get("evolution_cadence", "weekly")
        if not should_run_evolution_check(cadence):
            _log(f"evolution check skipped: cadence={cadence}, "
                 f"not the week's last session window (Sat TPE)")
            return

        def _send(verdict: ImprovementVerdict) -> None:
            if _discord is None or not _discord.enabled:
                return
            fit = verdict.fitness
            _discord.strategy_improved(
                composite=fit.composite,
                previous_best=verdict.previous_best,
                delta=verdict.delta,
                n_trades=fit.total_trades,
                sortino=fit.sortino,
                win_rate=fit.win_rate,
                profit_factor=fit.profit_factor,
                max_drawdown_pct=fit.max_drawdown_pct,
                source=fit.source,
                first_run=(verdict.previous_best == 0.0
                          and "first scored" in verdict.reason),
            )

        verdict = check_and_notify_after_report(
            bot_dir=bot_dir,
            trades=trades,
            equity_curve=equity_curve,
            trading_mode=getattr(self, "_trading_mode", None),
            send_notification=_send,
        )
        # Mirror the verdict in the live log so the user can see WHY a
        # notification did or didn't fire — debugging "why no Discord"
        # is otherwise a paper trail of nothing.  Improvement lines
        # carry the same detail as the Discord message so the debug
        # log file is a complete audit trail without scrolling Discord.
        fit = verdict.fitness
        if verdict.send_notification:
            detail = (
                f"📈 策略進步 Strategy improvement: "
                f"composite {fit.composite:.3f} "
                f"(前最佳 prev best {verdict.previous_best:.3f}, "
                f"Δ {verdict.delta:+.3f}) | "
                f"交易數 trades {fit.total_trades} | "
                f"勝率 win-rate {fit.win_rate*100:.1f}% | "
                f"PF {fit.profit_factor:.2f} | "
                f"Sortino {fit.sortino:.2f} | "
                f"最大回撤 max DD {fit.max_drawdown_pct:.1f}% | "
                f"來源 source {fit.source}"
            )
            self._live_log_msg(detail, "status")
            # Also a copy in the un-prefixed debug log so a `grep
            # "Strategy improvement"` over debug_YYYYMMDD.log finds it
            # without the [LIVE] marker getting in the way.
            _log(detail)
        else:
            self._live_log_msg(
                f"演化評分 Fitness: composite "
                f"{fit.composite:.3f} — {verdict.reason}",
                "status",
            )

        # NOTE: the weekly auto-evolution pipeline does NOT run here —
        # this fires ~2 min BEFORE session close, while the bot is still
        # handling the final bars and force-close. The pipeline runs
        # post-close via _check_weekly_evolution (Saturday ≥ 05:05 TPE)
        # on the 30s poll.

    # ── Semi-auto real order handling ──

    def _handle_semi_auto_order(self, decision):
        """Handle semi-auto/auto order for a simulated fill.

        Delegates the decision to TradingGuard.decide(), then executes
        the result (send, skip, block, or show dialog).

        Note: callbacks fire via root.after(0) and may arrive after
        _live_runner is cleared during stop. Guard against this.
        """
        # Guard: callback may fire after runner is cleared during stop
        if not self._live_runner:
            return

        action = decision["action"]
        side = decision["side"]
        price = decision["price"]
        exit_type = decision.get("exit_type", "")
        exit_limit = decision.get("exit_limit")

        guard = self._trading_guard
        verdict, details = guard.decide(self._trading_mode, action, side)
        buy_sell = details["buy_sell"]
        action_type = details["action_type"]
        new_close = details["new_close"]
        order_desc = ("買進 BUY" if buy_sell == 0 else "賣出 SELL")

        symbol = self._live_runner.symbol if self._live_runner else "?"
        order_symbol = resolve_order_symbol(symbol)

        if verdict == guard.BLOCK_HALTED:
            self._live_log_msg(
                f"系統已停止 HALTED: {details['reason']}", "exit")
            self._log_order_decision("REAL_ORDER_HALTED", details["reason"])
            # Issue #62: surface the blocked signal in the decision log / UI table.
            self._live_runner.log_blocked_signal(
                action, side, price, "HALTED", details["reason"])
            return

        if verdict == guard.BLOCK_FILL_PENDING:
            self._live_log_msg(
                f"等待確認中 Pending: {details['reason']}", "status")
            self._log_order_decision("REAL_ORDER_PENDING_BLOCK", details["reason"])
            # Issue #62: surface the blocked signal in the decision log / UI table.
            self._live_runner.log_blocked_signal(
                action, side, price, "FILL_PENDING", details["reason"])
            # Issue #50: store blocked TRADE_CLOSE so it can be replayed
            # after _on_fill_confirmed("entry") clears fill_pending. Without
            # this, the close decision is permanently lost and the real
            # position stays open while the simulated broker is flat.
            if action in ("TRADE_CLOSE", "FORCE_CLOSE"):
                guard.defer_close(decision)
                self._live_log_msg(
                    f"延遲平倉已儲存 Deferred close stored: {action}", "status")
            return

        if verdict == guard.BLOCK_LINK:
            host = getattr(self, "_link_host", None)
            try:
                link_open = host is not None and bool(host.entries_allowed())
            except Exception:
                link_open = False
            # The equity wait also sets link_entries_blocked. That is not
            # a down link: log it as a hold, and do not send the entry.
            if link_open and getattr(self, "_equity_refresh_owed", False):
                self._note_equity_hold_timeout()
                self._live_log_msg(
                    "實單暫停 Entry held until equity refresh", "status")
                self._log_order_decision(
                    "REAL_ORDER_BLOCKED", "entry held until equity refresh")
                self._live_runner.log_blocked_signal(
                    action, side, price, "EQUITY_HOLD",
                    "entry held until equity refresh")
                return
            self._live_log_msg(
                f"實單暫停 Link blocked: {details['reason']}", "status")
            self._live_runner.log_blocked_signal(
                action, side, price, "LINK_ENTRIES_BLOCKED", details["reason"])
            return

        if verdict == guard.BLOCK_ENTRY:
            self._live_log_msg(
                f"實單暫停 Order blocked: {details['reason']}", "status")
            # Issue #62: the daily-loss-limit block used to be silent in
            # decisions.csv and the UI event log — the exact case reported.
            self._live_runner.log_blocked_signal(
                action, side, price, "DAILY_LOSS_LIMIT", details["reason"])
            return

        # Settlement-day rule: block NEW entries within 60 min of the
        # 13:30 close for the front-month contract. Avoids getting trapped
        # in a position that would be force-settled by the exchange.
        if action == "ENTRY_FILL" and self._is_settlement_no_entry_window(order_symbol):
            reason = (f"settlement day no-entry window "
                      f"({self._SETTLEMENT_NO_ENTRY_MINUTES} min before 13:30)")
            self._live_log_msg(
                f"結算日禁止進場 Settlement-day entry blocked: {reason}", "exit")
            self._log_order_decision("REAL_ORDER_BLOCKED", reason)
            # Issue #62: surface the blocked signal in the decision log / UI table.
            self._live_runner.log_blocked_signal(
                action, side, price, "SETTLEMENT_WINDOW", reason)
            return

        if verdict == guard.SKIP_EXIT:
            self._live_log_msg(
                f"跳過平倉(無實倉) Skip: {details['reason']}", "status")
            self._log_order_decision("REAL_ORDER_SKIPPED", details["reason"])
            # Issue #62: surface the blocked signal in the decision log / UI table.
            self._live_runner.log_blocked_signal(
                action, side, price, "NO_REAL_POSITION", details["reason"])
            return

        if verdict == guard.SEND_EXIT:
            label = "強制平倉" if action == "FORCE_CLOSE" else "平倉"
            self._live_log_msg(
                f"{label}自動送單 Auto-sending {action.lower()}: {order_desc} {order_symbol}", "exit")
            self._log_order_decision("REAL_ORDER_AUTO", f"{action.lower()} {order_desc} {order_symbol}")
            ok = self._send_real_order(buy_sell, order_symbol, action_type, price,
                                       new_close=new_close, exit_type=exit_type, exit_limit=exit_limit)
            # Force-close failure: schedule retries with escalating delays
            if not ok and action == "FORCE_CLOSE":
                self._retry_force_close(
                    buy_sell, order_symbol, price,
                    attempt=1, max_attempts=3, last_error="initial send failed")
            # State transition deferred to _on_fill_confirmed (auto) or
            # handled inside _send_real_order (semi_auto)
            return

        if verdict == guard.SEND_ENTRY:
            self._live_log_msg(
                f"自動進場 Auto-sending entry: {order_desc} {order_symbol}", "entry")
            self._log_order_decision("REAL_ORDER_AUTO", f"entry {order_desc} {order_symbol}")
            self._send_real_order(buy_sell, order_symbol, action_type, price, new_close=new_close)
            return

        if verdict == guard.CONFIRM_ENTRY:
            self._show_order_confirm_dialog(
                buy_sell, order_symbol, order_desc, price, action_type, new_close=new_close)

    def _show_order_confirm_dialog(self, buy_sell, order_symbol, order_desc, price, action_type, price_source="", new_close=2, manual_flatten=False):
        """Show a non-blocking 10-second confirmation dialog for a real order.

        ``manual_flatten`` is set only by the CLOSE button. Confirm then
        always sends with ``exit_open_position=True``, including when the
        sim is already flat (that stamp is rejected and does not land on
        the previous trade). A strategy-exit confirm leaves it false.
        """
        # Dismiss any existing dialog
        self._dismiss_order_dialog("replaced")

        dlg = tk.Toplevel(self.root)
        dlg.title("確認下單 Confirm Order")
        dlg.attributes("-topmost", True)
        dlg.resizable(False, False)
        apply_window_theme(dlg)

        # Don't use grab_set — must not block main thread
        self._order_confirm_dlg = dlg
        countdown = [10]  # mutable for closure

        body = ttk.Frame(dlg, padding=S(24, 18, 24, 18))
        body.pack(fill=tk.BOTH, expand=True)

        # Header
        color = PALETTE["ok"] if buy_sell == 0 else PALETTE["err"]
        action_label = "進場 ENTRY" if action_type == "entry" else "出場 EXIT"
        ttk.Label(body, text=f"{action_label}: {order_desc}",
                  style="Title.TLabel", foreground=color).pack(anchor="w")

        # Order details
        symbol = self._live_runner.symbol if self._live_runner else "?"
        cfg = SYMBOL_CONFIG.get(symbol, {})
        pv = cfg.get("pv", "?")
        src_label = f" ({price_source})" if price_source else ""
        details = ttk.Frame(body, style="Card.TFrame", padding=S(14, 10, 14, 10))
        details.pack(fill=tk.X, pady=S(12, 0))
        for r, (caption, value) in enumerate((
                ("商品 Symbol", f"{order_symbol} ({symbol})"),
                ("每點 PV", f"{pv} NTD"),
                ("參考價格 Ref Price", f"{price:,}{src_label}"),
                ("數量 Qty", "1 口"))):
            ttk.Label(details, text=caption, style="Card.Dim.TLabel").grid(
                row=r, column=0, sticky="w", padx=S(0, 24), pady=S(2))
            ttk.Label(details, text=value, style="Card.TLabel",
                      font=FONTS.get("mono_bold") or ("Consolas", 10, "bold")).grid(
                row=r, column=1, sticky="w", pady=S(2))
        ttk.Label(body, text="實單將以市價IOC送出 Will send as IOC market order",
                  style="Faint.TLabel").pack(anchor="w", pady=S(10, 0))

        countdown_label = ttk.Label(
            body, text=f"自動跳過 Auto-skip in {countdown[0]}s",
            style="Status.Warn.TLabel")
        countdown_label.pack(anchor="w", pady=S(10, 4))
        countdown_bar = ttk.Progressbar(body, maximum=10, value=10)
        countdown_bar.pack(fill=tk.X)

        btn_frame = ttk.Frame(body)
        btn_frame.pack(anchor="e", pady=S(16, 0))

        def on_confirm():
            self._dismiss_order_dialog("confirmed")
            # The flag follows the caller, not position_size. A strategy
            # exit confirmed after the sim close (including a same-bar
            # re-entry) must keep matching trades[-1] by exit bar.
            if manual_flatten:
                self._send_real_order(
                    buy_sell, order_symbol, action_type, price,
                    new_close=new_close, exit_open_position=True)
            else:
                self._send_real_order(
                    buy_sell, order_symbol, action_type, price, new_close=new_close)

        def on_skip():
            self._dismiss_order_dialog("skipped")

        ttk.Button(btn_frame, text="跳過 Skip", command=on_skip).pack(
            side=tk.LEFT, padx=S(0, 8))
        ttk.Button(btn_frame, text="確認送出 Confirm",
                   style="Success.TButton" if buy_sell == 0 else "Danger.TButton",
                   command=on_confirm).pack(side=tk.LEFT)
        place_dialog(dlg, self.root)

        # Audio alert
        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONEXCLAMATION)
        except Exception:
            pass

        # Countdown timer
        def tick():
            if not dlg.winfo_exists():
                return
            countdown[0] -= 1
            if countdown[0] <= 0:
                self._dismiss_order_dialog("timeout")
                return
            countdown_label.config(text=f"自動跳過 Auto-skip in {countdown[0]}s")
            countdown_bar.configure(value=countdown[0])
            self._order_confirm_timer_id = dlg.after(1000, tick)

        self._order_confirm_timer_id = dlg.after(1000, tick)

        # Handle window close
        dlg.protocol("WM_DELETE_WINDOW", on_skip)

    def _dismiss_order_dialog(self, reason):
        """Close the order confirmation dialog and log the outcome."""
        if self._order_confirm_timer_id and self._order_confirm_dlg:
            try:
                self._order_confirm_dlg.after_cancel(self._order_confirm_timer_id)
            except Exception:
                pass
            self._order_confirm_timer_id = None

        if self._order_confirm_dlg:
            try:
                self._order_confirm_dlg.destroy()
            except Exception:
                pass
            self._order_confirm_dlg = None

        if reason == "timeout":
            self._live_log_msg("實單跳過 Order skipped (timeout 10s)", "status")
            self._log_order_decision("REAL_ORDER_TIMEOUT", "timeout 10s")
        elif reason == "skipped":
            self._live_log_msg("實單跳過 Order skipped by user", "status")
            self._log_order_decision("REAL_ORDER_SKIPPED", "user skipped")
        elif reason == "confirmed":
            pass  # logged in _send_real_order
        # "replaced" = new dialog replaced old one, no log needed

    _FORCE_CLOSE_RETRY_DELAYS = [5000, 10000, 15000]  # ms

    def _verify_order_cert(self, source: str, user_id: str | None = None) -> bool:
        """``ReadCertByID`` plus the Order.log sign result. Never logs the login id.

        Does not call ``SKOrderLib_Initialize``. A raise or any other
        return code is a failed verify. Signing is trusted only when the
        Order.log lines appended after this call end with
        ``OrderSendSign result: 驗章成功``. A failed sign returns False
        and turns on the entries-only ``_cert_sign_failed`` gate. A
        missing or unreadable log keeps the ReadCertByID result.
        """
        if user_id is None:
            try:
                user_id = self.login_user_var.get().strip()
            except Exception:
                user_id = ""
        user_id = str(user_id or "").strip()
        self._cert_sign_gen = int(getattr(self, "_cert_sign_gen", 0) or 0) + 1
        gen = self._cert_sign_gen
        self._last_sign_result = "unknown"
        self._cert_sign_reread_pending = False
        if not user_id:
            self._last_cert_code = None
            try:
                _log(f"[CERT] ReadCertByID {source} skipped: no login id")
            except Exception:
                pass
            return False
        log_dir = ""
        day = ""
        order_offset = 0
        try:
            log_dir = _skcom_sign_log.capital_log_dir()
            day = _skcom_sign_log.log_day()
            order_offset, _center_offset = _skcom_sign_log.snapshot_offsets(
                log_dir, day)
        except Exception:
            log_dir = ""
            day = ""
            order_offset = 0
        try:
            code = _broker.read_cert(user_id)
        except Exception as exc:
            self._last_cert_code = None
            try:
                from src.utils.log_redact import scrub_ids
                safe = scrub_ids(str(exc))
            except Exception:
                safe = type(exc).__name__
            try:
                _log(f"[CERT] ReadCertByID {source} raised: "
                     f"[{type(exc).__name__}] {safe}")
            except Exception:
                pass
            return False
        self._last_cert_code = code
        ok = cert_verify_succeeded(code)
        try:
            text = format_return_code(code)
        except Exception:
            text = str(code)
        if ok:
            sign = self._read_order_sign_result(log_dir, day, order_offset)
            self._last_sign_result = sign
            if sign == "failed":
                try:
                    _log(f"[CERT] ReadCertByID {source} returned {text}")
                    _log(f"[CERT] {source} signing failed (Order.log)")
                except Exception:
                    pass
                self._activate_cert_sign_gate(source)
                return False
            if sign == "unknown" and self._can_reread_sign_log(log_dir, day):
                self._cert_sign_reread_pending = True
                self._schedule_sign_reread(
                    gen, source, log_dir, day, order_offset, 1)
            elif sign == "ok":
                self._cert_sign_reread_pending = False
                self._clear_cert_sign_gate_on_ok()
            else:
                self._cert_sign_reread_pending = False
                try:
                    _log("[CERT] sign result not in Order.log; "
                         "using ReadCertByID code")
                except Exception:
                    pass
        else:
            self._cert_sign_reread_pending = False
        try:
            if ok and not getattr(self, "_cert_sign_reread_pending", False):
                _log(f"[CERT] ReadCertByID {source} returned {text} — cert verified")
            else:
                _log(f"[CERT] ReadCertByID {source} returned {text}")
        except Exception:
            pass
        return ok

    def _read_order_sign_result(self, log_dir: str, day: str, offset: int) -> str:
        try:
            if not log_dir or not day:
                return "unknown"
            path = _skcom_sign_log.order_log_path(log_dir, day)
            lines, _new = _skcom_sign_log.read_appended(path, offset)
            return _skcom_sign_log.sign_result(lines)
        except Exception:
            return "unknown"

    def _can_reread_sign_log(self, log_dir: str, day: str = "") -> bool:
        root = getattr(self, "root", None)
        after = getattr(root, "after", None)
        if not callable(after):
            return False
        try:
            if not log_dir or not day:
                return False
            # A missing file is master's unknown path. Re-read only when
            # SKCOM has already created today's Order.log.
            return os.path.isfile(_skcom_sign_log.order_log_path(log_dir, day))
        except Exception:
            return False

    def _schedule_sign_reread(self, gen: int, source: str, log_dir: str,
                              day: str, offset: int, attempt: int) -> None:
        root = getattr(self, "root", None)
        after = getattr(root, "after", None)
        if not callable(after):
            return

        def _reread(expected_gen=gen, src=source, folder=log_dir,
                    stamp=day, off=offset, n=attempt):
            self._on_sign_reread(expected_gen, src, folder, stamp, off, n)

        try:
            after(500, _reread)
        except Exception:
            pass

    def _on_sign_reread(self, gen: int, source: str, log_dir: str, day: str,
                        offset: int, attempt: int) -> None:
        try:
            if int(gen) != int(getattr(self, "_cert_sign_gen", 0) or 0):
                return
            sign = self._read_order_sign_result(log_dir, day, offset)
            if sign == "unknown" and attempt < 3:
                self._schedule_sign_reread(
                    gen, source, log_dir, day, offset, attempt + 1)
                return
            self._last_sign_result = sign
            self._cert_sign_reread_pending = False
            if sign == "failed":
                try:
                    _log(f"[CERT] {source} signing failed (Order.log)")
                except Exception:
                    pass
                self._activate_cert_sign_gate(source)
                return
            if sign == "ok":
                self._clear_cert_sign_gate_on_ok()
                try:
                    _log(f"[CERT] ReadCertByID {source} — cert verified")
                except Exception:
                    pass
                return
            try:
                _log("[CERT] sign result not in Order.log; "
                     "using ReadCertByID code")
                _log(f"[CERT] ReadCertByID {source} — cert verified")
            except Exception:
                pass
        except Exception:
            pass

    def _activate_cert_sign_gate(self, source: str) -> None:
        """Entries-only gate. Never touches ``_auth_expired``."""
        already = bool(getattr(self, "_cert_sign_failed", False))
        self._cert_sign_failed = True
        if not already:
            self._cert_sign_failed_source = str(source or "")
        self._flush_cert_sign_failed_alert()

    def _cert_sign_failed_alert_text(self) -> str:
        source = getattr(self, "_cert_sign_failed_source", "") or "startup"
        held = False
        try:
            from src.live.degraded_restart import holding_open_position
            held = bool(holding_open_position(self))
        except Exception:
            held = False
        yes_no = "yes" if held else "no"
        return (
            f"⚠️ SKCOM 簽章失敗 signing failed ({source}) — "
            f"新實單進場暫停 new real entries blocked; "
            f"實倉 open real position: {yes_no}"
        )

    def _flush_cert_sign_failed_alert(self) -> None:
        """Send the one priority sign-fail alert once Discord is available.

        Headless login runs ``_verify_order_cert`` before deploy installs
        ``_discord``. Do not latch ``_cert_sign_failed_alerted`` while the
        notifier is still missing, or the startup alert is lost.
        """
        if not getattr(self, "_cert_sign_failed", False):
            return
        if getattr(self, "_cert_sign_failed_alerted", False):
            return
        discord = _discord
        if discord is None or not getattr(discord, "enabled", False):
            return
        # Position is read only when the alert is actually sent, after deploy
        # has created the runner.
        msg = self._cert_sign_failed_alert_text()
        if not getattr(self, "_cert_sign_failed_logged", False):
            self._cert_sign_failed_logged = True
            try:
                _log(f"[CERT] {msg}")
            except Exception:
                pass
        try:
            discord.notify(msg, priority=True)
        except Exception as exc:
            try:
                _log(f"[CERT] discord alert failed: [{type(exc).__name__}] {exc}")
            except Exception:
                pass
            return
        self._cert_sign_failed_alerted = True

    def _clear_cert_sign_gate_on_ok(self) -> None:
        was_gated = bool(getattr(self, "_cert_sign_failed", False))
        self._cert_sign_failed = False
        self._cert_sign_failed_alerted = False
        self._cert_sign_failed_logged = False
        self._token_renewal_failed_alerted = False
        self._token_renewal_failed_logged = False
        self._token_renewal_failed_pending = False
        if not was_gated:
            return
        msg = (
            "✅ SKCOM 簽章恢復 signing recovered — "
            "新實單進場恢復 new real entries allowed"
        )
        try:
            _log(f"[CERT] {msg}")
        except Exception:
            pass
        discord = _discord
        if discord is None or not getattr(discord, "enabled", False):
            return
        try:
            discord.notify(msg, priority=True)
        except Exception as exc:
            try:
                _log(f"[CERT] discord recovery notice failed: "
                     f"[{type(exc).__name__}] {exc}")
            except Exception:
                pass

    def _check_skcom_sign_health(self) -> None:
        """30s token-renewal watch and gated sign re-check. Never raises."""
        try:
            self._watch_skcom_token_renewal()
        except Exception:
            pass
        try:
            if getattr(self, "_token_renewal_failed_pending", False):
                self._alert_token_renewal_failed()
        except Exception:
            pass
        try:
            self._flush_cert_sign_failed_alert()
        except Exception:
            pass
        try:
            if not getattr(self, "_cert_sign_failed", False):
                return
            now = time.monotonic()
            last = getattr(self, "_last_sign_recheck_mono", None)
            if last is not None and (now - float(last)) < 300:
                return
            self._last_sign_recheck_mono = now
            self._verify_order_cert("sign_recheck")
        except Exception:
            pass

    def _watch_skcom_token_renewal(self) -> None:
        log_dir = _skcom_sign_log.capital_log_dir()
        day = _skcom_sign_log.log_day()
        prev_day = getattr(self, "_skcom_token_day", None)
        if prev_day is None:
            order_off, center_off = _skcom_sign_log.snapshot_offsets(log_dir, day)
            self._skcom_token_day = day
            self._skcom_order_off = order_off
            self._skcom_center_off = center_off
            return
        failed = False
        if prev_day != day:
            failed = self._token_fail_in_day(log_dir, prev_day) or failed
            self._skcom_token_day = day
            self._skcom_order_off = 0
            self._skcom_center_off = 0
        failed = self._token_fail_in_day(log_dir, day) or failed
        if failed:
            self._token_renewal_failed_pending = True
            self._alert_token_renewal_failed()

    def _token_fail_in_day(self, log_dir: str, day: str) -> bool:
        order_off = int(getattr(self, "_skcom_order_off", 0) or 0)
        center_off = int(getattr(self, "_skcom_center_off", 0) or 0)
        order_lines, order_off = _skcom_sign_log.read_appended(
            _skcom_sign_log.order_log_path(log_dir, day), order_off)
        center_lines, center_off = _skcom_sign_log.read_appended(
            _skcom_sign_log.center_log_path(log_dir, day), center_off)
        self._skcom_order_off = order_off
        self._skcom_center_off = center_off
        return _skcom_sign_log.token_renewal_failed(center_lines, order_lines)

    def _alert_token_renewal_failed(self) -> None:
        if getattr(self, "_token_renewal_failed_alerted", False):
            return
        msg = (
            "⚠️ SKCOM token renewal failed — "
            "AutoUpdate Token Failed / RequestPasswordUpdateToken JSON data error"
        )
        if not getattr(self, "_token_renewal_failed_logged", False):
            self._token_renewal_failed_logged = True
            try:
                _log(f"[CERT] {msg}")
            except Exception:
                pass
        discord = _discord
        if discord is None or not getattr(discord, "enabled", False):
            return
        try:
            discord.notify(msg, priority=True)
        except Exception as exc:
            try:
                _log(f"[CERT] discord token alert failed: "
                     f"[{type(exc).__name__}] {exc}")
            except Exception:
                pass
            return
        self._token_renewal_failed_alerted = True
        self._token_renewal_failed_pending = False

    def _on_cert_not_verified(self, source, code, detail="") -> bool:
        """One in-process cert re-read per reconnect episode, then #484.

        Does not resend the rejected order. Returns True when 1038 was
        latched into ``_on_auth_expired``.
        """
        if getattr(self, "_auth_expired", False):
            return True
        retried = bool(getattr(self, "_cert_1038_retried", False))
        if retried:
            # A second 1038 in this episode, whether or not the first
            # re-read succeeded, needs the keep-position restart.
            self._on_auth_expired(source, code, detail)
            return True
        self._cert_1038_retried = True
        ok = False
        try:
            ok = bool(self._verify_order_cert(f"1038:{source}"))
        except Exception:
            ok = False
        sign_failed = (
            getattr(self, "_last_sign_result", None) == "failed"
            and cert_verify_succeeded(getattr(self, "_last_cert_code", None))
        )
        if sign_failed:
            # ReadCertByID succeeded but Order.log shows a failed sign.
            # Keep the retry latch; do not log recovered; do not expire auth.
            return False
        if ok:
            self._cert_1038_reverified = True
            try:
                _log("[CERT] 1038 recovered by ReadCertByID; "
                     "rejected order is not resent")
            except Exception:
                pass
            return False
        self._on_auth_expired(source, code, detail)
        return True

    def _on_auth_expired(self, source, code, detail="") -> None:
        """Latch SKOrderLib auth expiry. Does not persist a halt.

        The once-per-session keep-position restart needs a clean child.
        A persisted halt is written only when that restart is refused.
        """
        first = not bool(getattr(self, "_auth_expired", False))
        self._auth_expired = True
        try:
            self._auth_expired_code = int(code)
        except (TypeError, ValueError):
            self._auth_expired_code = code
        self._auth_expired_source = str(source or "")
        coord = getattr(self, "_portfolio_coord", None)
        if coord is not None:
            try:
                coord._auth_expired = True
                coord._auth_expired_code = self._auth_expired_code
            except Exception:
                pass
        if not first:
            return
        self._auth_expired_at = time.time()
        try:
            from src.utils.log_redact import scrub_ids
            safe_detail = scrub_ids(str(detail or ""))[:180]
        except Exception:
            safe_detail = ""
        msg = (
            f"SKCOM 驗證逾時 auth expired code={self._auth_expired_code} "
            f"source={self._auth_expired_source} — 請重新登入。"
            f" Real orders blocked."
        )
        if safe_detail:
            msg = f"{msg} {safe_detail}"
        try:
            _log(f"[AUTH] {msg}")
        except Exception:
            pass
        if not getattr(self, "_auth_expired_alerted", False):
            self._auth_expired_alerted = True
            self._emit_auth_expired_alert(msg)
        try:
            self._publish_link_heartbeat()
        except Exception:
            pass

    def _emit_auth_expired_alert(self, msg: str) -> None:
        discord = _discord
        if discord is None or not getattr(discord, "enabled", False):
            return
        try:
            discord.notify(f"⚠️ {msg}", priority=True)
        except Exception as exc:
            try:
                _log(f"[AUTH] discord alert failed: [{type(exc).__name__}] {exc}")
            except Exception:
                pass

    def _flush_auth_discord(self) -> None:
        discord = _discord
        flush = getattr(discord, "flush", None)
        if not callable(flush):
            return
        try:
            from src.live.discord_notify import FLUSH_EXIT_TIMEOUT_S
            flush(FLUSH_EXIT_TIMEOUT_S)
        except Exception as exc:
            try:
                _log(f"[AUTH] discord flush failed: [{type(exc).__name__}] {exc}")
            except Exception:
                pass

    def _fail_closed_auth_expired(self, reason: str) -> None:
        """Persist halt after the once-per-session restart is refused."""
        if getattr(self, "_auth_expired_halted", False):
            self._flush_auth_discord()
            return
        self._auth_expired_halted = True
        code = getattr(self, "_auth_expired_code", "")
        halt_reason = f"auth_expired code={code} ({reason})"
        coord = getattr(self, "_portfolio_coord", None)
        if coord is not None:
            if not getattr(coord.guard, "halted", False):
                coord.guard.on_position_unknown(halt_reason)
            try:
                coord.persist_state()
            except Exception as exc:
                _log(f"[AUTH] portfolio halt persist failed: "
                     f"[{type(exc).__name__}] {exc}")
        else:
            guard = getattr(self, "_trading_guard", None)
            if guard is not None and not getattr(guard, "halted", False):
                guard.on_position_unknown(halt_reason)
            runner = getattr(self, "_live_runner", None)
            save = getattr(runner, "_auto_save_session", None)
            if callable(save):
                try:
                    save()
                except Exception:
                    pass
        try:
            _log(f"[AUTH] fail-closed halt: {halt_reason}")
        except Exception:
            pass
        if not getattr(self, "_auth_expired_halt_alerted", False):
            self._auth_expired_halt_alerted = True
            self._emit_auth_expired_alert(
                f"SKCOM auth expired; restart refused ({reason}). "
                f"Trading halted. code={code}")
        self._flush_auth_discord()

    def _maybe_auth_expired_recovery(self) -> None:
        """GUI has no keep-position restart poll. Headless/portfolio do."""
        if not getattr(self, "_auth_expired", False):
            return
        if getattr(self, "_portfolio_coord", None) is not None:
            return
        if getattr(self, "_headless", False):
            return
        self._fail_closed_auth_expired("gui_no_restart")

    def _send_real_order(self, buy_sell, order_symbol, action_type, sim_price,
                         new_close=2, exit_type="", exit_limit=None,
                         exit_open_position=False):
        """Build FUTUREORDER and send via COM SKOrderLib.

        new_close: 0=new position, 1=close position, 2=auto (exchange decides).
        exit_type: "limit" (TP), "stop" (SL), "close", "force_close", or "".
        exit_limit: strategy's original limit price for take-profit exits.
        exit_open_position: True only when the EXIT belongs to the still-open
        sim position. The two callers are ``_stop_live`` (stop-close) and
        the manual-flatten confirm from ``_manual_close``. Every other
        caller leaves this False so the seq matches the closed trade by
        bar. A flat book with the flag set is rejected and does not stamp
        ``trades[-1]``.

        Returns True if order was accepted (code==0), False otherwise.
        """
        if not _com_available or skO is None:
            self._live_log_msg("實單失敗 Order FAILED: COM not available", "exit")
            return False
        if not self._futures_account:
            self._live_log_msg("實單失敗 Order FAILED: no futures account", "exit")
            return False
        if getattr(self, "_auth_expired", False):
            self._live_log_msg(
                "實單失敗 Order FAILED: SKCOM auth expired", "exit")
            self._log_order_decision(
                "REAL_ORDER_BLOCKED", "SKCOM auth expired")
            return False
        if getattr(self, "_cert_sign_failed", False) and action_type == "entry":
            self._live_log_msg(
                "實單失敗 Order FAILED: SKCOM signing failed", "exit")
            self._log_order_decision(
                "REAL_ORDER_BLOCKED", "SKCOM signing failed")
            return False

        # Margin check for new positions (entries). A reply recovery
        # owes a fresh equity read before this check can pass: the loss
        # limit and the margin both use the last rights snapshot.
        if action_type == "entry" and getattr(self, "_equity_refresh_owed", False):
            self._refresh_equity_before_entries()
            if getattr(self, "_equity_refresh_owed", False):
                self._note_equity_hold_timeout()
                self._live_log_msg(
                    "實單暫停 Entry held until equity refresh", "status")
                self._log_order_decision(
                    "REAL_ORDER_BLOCKED", "equity stale after reply recovery")
                return False
            if self._trading_guard.paused:
                msg = (
                    f"daily loss limit reached "
                    f"({self._trading_guard.daily_loss_limit:,} NTD)")
                self._live_log_msg(msg, "exit")
                self._log_order_decision("REAL_ORDER_BLOCKED", msg)
                return False
        if action_type == "entry" and self._account_monitor.rights:
            try:
                available = float(self._account_monitor.rights.get("available", "0"))
                symbol = self._live_runner.symbol if self._live_runner else ""
                cfg = SYMBOL_CONFIG.get(symbol, {})
                # One lot's 原始保證金 from the newest of the synced TAIFEX
                # table and the built-in one (src/live/margin_table.py).
                required, margin_src = _margin_table.initial_margin(
                    cfg.get("taifex_id", ""),
                    path=_margin_table.default_cache_path(),
                    fallback=cfg.get("init_margin", 0))
                allowed, reason = TradingGuard.check_margin(available, required)
                if not allowed:
                    msg = f"保證金不足 {reason} ({margin_src})"
                    self._live_log_msg(msg, "exit")
                    self._log_order_decision("REAL_ORDER_BLOCKED", msg)
                    _log(f"REAL ORDER BLOCKED: {msg}")
                    # Issue #62 (review): the margin block was invisible in
                    # decisions.csv / the UI table. Surface it as a blocked signal.
                    if self._live_runner:
                        side = "LONG" if buy_sell == 0 else "SHORT"
                        self._live_runner.log_blocked_signal(
                            "ENTRY_FILL", side, sim_price, "MARGIN_BLOCK", msg)
                    return False
            except (ValueError, TypeError):
                pass  # can't parse — proceed with order, let exchange decide

        try:
            import comtypes.gen.SKCOMLib as sk

            oOrder = sk.FUTUREORDER()
            oOrder.bstrFullAccount = self._futures_account
            oOrder.bstrStockNo = order_symbol
            oOrder.sBuySell = buy_sell
            # Order type depends on intent:
            #   Entry:          IOC + market — fill now or cancel
            #   Take-profit:    ROD + strategy's limit price — get the intended price
            #   Stop/close/etc: IOC + market — urgency, just get out
            if action_type == "entry":
                oOrder.sTradeType = 1  # IOC
                oOrder.bstrPrice = "M"
                price_label = "MKT"
                type_label = "IOC"
            elif exit_type == "limit" and exit_limit is not None:
                # Take-profit: ROD at strategy's exact limit price
                oOrder.sTradeType = 0  # ROD
                oOrder.bstrPrice = str(int(exit_limit))
                price_label = f"LMT={int(exit_limit)}"
                type_label = "ROD"
            else:
                # Stop-loss, market close, force close: IOC market
                oOrder.sTradeType = 1  # IOC
                oOrder.bstrPrice = "M"
                price_label = "MKT"
                type_label = "IOC"
            oOrder.sDayTrade = 0      # non-daytrade
            oOrder.nQty = 1           # safety: max 1 contract
            oOrder.sNewClose = new_close  # 0=new, 1=close, 2=auto
            oOrder.sReserved = 0      # during session

            user_id = self.login_user_var.get().strip()
            side_str = "BUY" if buy_sell == 0 else "SELL"
            self._live_log_msg(
                f"送出實單 Sending: {side_str} {order_symbol} x1 {type_label} {price_label} "
                f"(模擬價={sim_price:,})", action_type)
            _log(f"REAL ORDER: {side_str} {order_symbol} "
                 f"acct={_redact_acct(self._futures_account)} sim_price={sim_price}")
            nc = oOrder.sNewClose
            nc_label = {0: "new", 1: "close", 2: "auto"}.get(nc, str(nc))
            _log(f"REAL ORDER PARAMS: acct={_redact_acct(self._futures_account)} "
                 f"stock={order_symbol} "
                 f"buy_sell={buy_sell} trade_type={oOrder.sTradeType}({type_label}) "
                 f"price={oOrder.bstrPrice}({price_label}) qty=1 newclose={nc}({nc_label}) reserved=0")

            # Synchronous send — returns immediately for IOC market orders
            message, code = _broker.place_order(user_id, oOrder, False)
            _log(f"REAL ORDER RESULT: code={code} message={message}")
            auth_hit = _maybe_note_sk_return(
                self, "SendFutureOrderCLR", code, message)

            if code == 0:
                self._live_log_msg(f"實單已送出 Order sent: {message}", action_type)
                _log(f"REAL ORDER OK: {message}")
                self._note_real_order_sent()
                self._last_real_order_side = buy_sell  # track for close button
                # Track the seq no so OnNewData deal rows can be matched
                # back to this order (issue #92). Bar-index snapshot taken
                # NOW — the sim broker has already opened/closed, so the
                # guarded real-price writes reject late fills that belong
                # to a previous trade.
                if self._live_runner:
                    broker = self._live_runner.broker
                    if action_type == "entry":
                        bar_idx = broker.entry_bar_index
                    else:
                        bar_idx = (broker.trades[-1].exit_bar_index
                                   if broker.trades else -1)
                    report_side = "B" if buy_sell == 0 else "S"
                    # Report rows use N (new) / O (offset). An exit, including
                    # sNewClose=2 (auto) that flattens a position, is O.
                    report_nc = "N" if action_type == "entry" else "O"
                    self._fill_tracker.register_order(
                        str(message), action_type, bar_idx, sim_price,
                        product=order_symbol, side=report_side,
                        new_close=report_nc, send_time=_taipei_now())
                    if action_type == "exit":
                        self._last_exit_order_seq = str(message).strip()
                    # Persist the seq on the trade itself, so the record
                    # proves a real order went out even when its fill
                    # confirmation is later lost (source stays "paper"
                    # then). Best-effort: must never break the order path.
                    try:
                        stamped = broker.note_real_order_sent(
                            action_type, str(message), bar_idx,
                            open_position=exit_open_position)
                        if not stamped:
                            _log(f"REAL ORDER SEQ not stamped: {action_type} "
                                 f"seq={str(message).strip()} bar={bar_idx}")
                    except Exception as exc:  # noqa: BLE001
                        _log(f"REAL ORDER SEQ stamp failed: {exc}")
                self._position_log(
                    "register_order", str(message), action_type, buy_sell, 1,
                    order_symbol,
                    oi_generation=getattr(
                        getattr(self, "_account_monitor", None),
                        "oi_query_generation", None))
                if _discord and _discord.enabled:
                    _discord.order_sent(side_str, order_symbol, price_label,
                                        sim_price, str(message),
                                        strategy=self._active_strategy_name())
                if self._trading_mode == "auto":
                    # Auto mode: defer state transition until fill confirmed
                    self._trading_guard.on_fill_pending(action_type)
                    self._start_fill_polling(
                        action_type,
                        order_seq=str(message).strip(),
                        is_limit_order=(type_label == "ROD"),
                    )
                else:
                    # Semi-auto: immediate state transition (user oversight)
                    if action_type == "entry":
                        self._trading_guard.on_entry_sent()
                    elif action_type == "exit":
                        self._trading_guard.on_exit_sent()
                self.root.after(3000, self._query_real_account)  # refresh after fill
                self._log_order_decision(
                    "REAL_ORDER_SENT",
                    f"{side_str} {order_symbol} x1 {price_label} sim={sim_price}",
                )
                return True
            else:
                err_msg = _return_code_text(code)
                self._live_log_msg(f"實單失敗 Order FAILED: code={code} {err_msg} | {message}", "exit")
                _log(f"REAL ORDER FAILED: code={code} err={err_msg} msg={message}")
                if (not auth_hit) and _discord and _discord.enabled:
                    _discord.order_failed(side_str, order_symbol, code, err_msg)
                self._log_order_decision(
                    "REAL_ORDER_FAILED",
                    f"code={code} {err_msg}",
                )
                return False

        except Exception as e:
            self._live_log_msg(f"實單異常 Order error: {e}", "exit")
            _log(f"REAL ORDER ERROR: {e}\n{traceback.format_exc()}")
            self._log_order_decision("REAL_ORDER_ERROR", str(e))
            return False

    def _retry_force_close(self, buy_sell, order_symbol, sim_price,
                           attempt, max_attempts, last_error):
        """Retry a failed force-close order with escalating delays.

        On retry, falls back to sNewClose=2 (auto) in case sNewClose=1 was
        rejected. After all retries exhausted, emits loud alarm and does NOT
        mark simulated broker as flat (prevents sim/real divergence).
        """
        if getattr(self, "_auth_expired", False):
            _log("FORCE CLOSE RETRY skipped: SKCOM auth expired")
            return

        if attempt > max_attempts:
            # All retries exhausted — loud alarm
            msg = (f"強制平倉全部失敗 FORCE CLOSE ALL RETRIES FAILED "
                   f"({max_attempts} attempts) last_error={last_error}")
            _log(f"CRITICAL: {msg}")
            self._live_log_msg(f"🚨 {msg}", "exit")
            print(f"\n{'='*60}")
            print(f"CRITICAL: FORCE CLOSE FAILED — POSITION MAY STILL BE OPEN")
            print(f"Symbol: {order_symbol} | Attempts: {max_attempts}")
            print(f"Last error: {last_error}")
            print(f"IMMEDIATE MANUAL INTERVENTION REQUIRED")
            print(f"{'='*60}\n")
            if _discord and _discord.enabled:
                _discord.force_close_failed(order_symbol, max_attempts, last_error)
            return

        _log(f"FORCE CLOSE RETRY {attempt}/{max_attempts} for {order_symbol}")
        self._live_log_msg(
            f"強制平倉重試 Force close retry {attempt}/{max_attempts}", "exit")

        # Retry with sNewClose=2 (auto) as fallback — sNewClose=1 may have
        # been rejected if position was already partially closed
        ok = self._send_real_order(
            buy_sell, order_symbol, "exit", sim_price,
            new_close=2, exit_type="force_close")

        if not ok:
            delay = self._FORCE_CLOSE_RETRY_DELAYS[attempt - 1] if attempt <= len(self._FORCE_CLOSE_RETRY_DELAYS) else 15000
            self.root.after(delay, self._retry_force_close,
                            buy_sell, order_symbol, sim_price,
                            attempt + 1, max_attempts, last_error)

    # ── Fill confirmation via OpenInterest position change (auto mode) ──
    #
    # GetFulfillReport aggregates fills by side/product so line-count and
    # qty-total comparisons both fail.  For DID-IT-FILL we poll
    # GetOpenInterestGW — the OnOpenInterest callback reliably reflects
    # position changes within a few seconds.  For AT-WHAT-PRICE we use
    # SKReplyLib.OnNewData deal rows matched by order seq no (issue #92,
    # see _on_new_data) — the only per-fill price source in the API.

    def _active_strategy_name(self) -> str:
        """Display name of the strategy that produced the current signal.

        For a regime-switching bot this tracks the active leg, because
        ``swap_strategy`` updates ``strategy_display_name`` in place on
        every regime switch (live_runner.py). Returns "" when there's no
        live runner (nothing to attribute).
        """
        if not self._live_runner:
            return ""
        return getattr(self._live_runner, "strategy_display_name", "") or ""

    def _get_signed_position(self) -> int:
        """Get the current signed position qty for the live symbol."""
        if not self._live_runner:
            return 0
        order_sym = SYMBOL_CONFIG.get(self._live_runner.symbol, {}).get(
            "order_symbol", "")
        prefix = order_sym[:2] if order_sym else ""
        return self._account_monitor.get_signed_position(prefix)

    def _update_fill_poll_position(self, raw_data: str, parsed: dict | None) -> None:
        """Track position changes from OnOpenInterest during fill polling."""
        order_sym = SYMBOL_CONFIG.get(self._live_runner.symbol, {}).get(
            "order_symbol", "")
        prefix = order_sym[:2] if order_sym else ""

        signed = self._account_monitor.update_fill_poll_position(
            raw_data, parsed, prefix)
        if signed is not None:
            result = self._fill_poller.on_position_update(signed)
            if result and result.type == "confirmed":
                _log(f"FILL POLL: confirmed via OpenInterest! {result.message}")
                if self._fill_poll_timer_id:
                    self.root.after_cancel(self._fill_poll_timer_id)
                self._on_fill_confirmed()

    def _is_shared_book_bot(self, bot_name: str) -> bool:
        """``trading.shared_book_opt_in`` names this bot (boolean true)."""
        settings = getattr(self, "_settings", None) or {}
        return bot_name in (settings.get("shared_book_opt_in") or frozenset())

    def _shared_book_attribution(self, bot_dir: str, symbol: str, *,
                                 own_may_hold: bool) -> "_shared_book.Attribution":
        """Are all of the account's lots on this product in bots' own logs?

        Reads every sibling bot dir's ``position_log.jsonl`` (share-delete
        handles, never writes) and the current OpenInterest rows. Any
        failure answers "not accounted", so callers keep master's path.
        """
        try:
            order_sym = SYMBOL_CONFIG.get(symbol, {}).get("order_symbol", "")
            prefix = order_sym[:2] if order_sym else ""
            bot_dir = os.path.normpath(bot_dir)
            positions = _shared_book.fleet_positions(
                os.path.dirname(bot_dir), prefix,
                own_name=os.path.basename(bot_dir),
                account=str(getattr(self, "_futures_account", "") or ""),
                alive=_bot_process_alive, opener=_fileio.open_shared)
            return _shared_book.attribute(
                list(self._account_monitor.positions), prefix, FUTURES_OI_MARKET,
                positions, os.path.basename(bot_dir), own_may_hold=own_may_hold)
        except Exception as exc:  # noqa: BLE001
            return _shared_book.Attribution(
                False, f"check failed: [{type(exc).__name__}] {exc}")

    def _shared_book_reason(self) -> str:
        """Why the account net cannot confirm this bot's order, or "".

        The OpenInterest book has one net row per product. It proves this
        bot's fill only while the bot holds that whole row. It does not
        when the bot is opted in to ``trading.shared_book_opt_in`` (other
        real bots trade this product), or when the last answered net
        differs from the bot's own position in ``PositionLedger`` (another
        bot or a manual order holds a lot). While the net is unknown, or
        own fills are still waiting for a snapshot, there is no evidence
        of another position and the master behaviour stays. Never raises.
        """
        runner = self._live_runner
        if runner is not None and getattr(runner, "_shared_book_opt_in", False) is True:
            return "trading.shared_book_opt_in"
        ledger = getattr(self, "_position_ledger", None)
        monitor = getattr(self, "_account_monitor", None)
        if ledger is None or monitor is None:
            return ""
        try:
            if not monitor.oi_snapshot_received or ledger.pending_count:
                return ""
            own = int(ledger.position)
        except Exception as exc:  # noqa: BLE001
            _log(f"FILL POLL: shared-book check failed: [{type(exc).__name__}] {exc}")
            return ""
        net = self._position_log_net()
        if net is None or net == own:
            return ""
        return f"account net {net:+d} != own position {own:+d}"

    def _start_fill_polling(self, action_type: str, *,
                            expected_sign: int | None = None,
                            resumed: bool = False,
                            order_seq: str = "",
                            is_limit_order: bool = False) -> None:
        """Start polling OpenInterest for position change after order sent."""
        seq = str(order_seq or "").strip()
        self._trading_guard.order_seq = seq
        self._trading_guard.is_limit_order = bool(is_limit_order)
        com_ok = _com_available and skO is not None and bool(self._futures_account)
        # Snapshot broker.entry_bar_index so _on_fill_confirmed can later
        # verify that a late entry-fill callback still belongs to the
        # CURRENT trade and not a previously closed one (issue #45 race).
        entry_bar_idx = (self._live_runner.broker.entry_bar_index
                         if self._live_runner else 0)
        shared_reason = self._shared_book_reason()
        action = self._fill_poller.start(
            action_type, self._get_signed_position(), com_available=com_ok,
            entry_bar_index=entry_bar_idx,
            expected_sign=expected_sign,
            resumed=resumed,
            order_seq=seq,
            shared_book=bool(shared_reason),
            is_limit_order=bool(is_limit_order))

        if action.type == "no_com":
            _log(f"FILL POLL: {action.message}")
            return

        self._live_log_msg(action.message, "status")
        _log(f"FILL POLL START: type={action_type} "
             f"position_before={self._fill_poller.pos_before}")
        if shared_reason:
            _log(f"FILL POLL: shared book ({shared_reason}) — only this "
                 f"order's own deal row confirms; a timeout halts real orders")
            self._log_order_decision(
                "FILL_POLL_SHARED_BOOK",
                f"{action_type} seq={order_seq or '?'} {shared_reason}")

        if action.type == "already_confirmed":
            _log("FILL POLL: exit already flat — confirming immediately")
            self._on_fill_confirmed()
            return

        self._fill_poll_timer_id = self.root.after(
            action.delay_ms, self._poll_fill_confirmation)

    def _poll_fill_confirmation(self) -> None:
        """Request fresh OpenInterest and check for position change."""
        if not self._trading_guard.fill_pending:
            return  # already resolved

        action = self._fill_poller.check_poll()

        if action.type == "timeout":
            _log(f"FILL POLL: TIMEOUT — {action.message}")
            self._on_fill_timeout()
            return

        # Request fresh position data via COM. This poll fires every 3s
        # and the callback is often ~4s behind, so it does not call
        # begin_oi_query(): that would clear the book and leave it
        # UNKNOWN for the whole fill wait. A tail "##" still cannot
        # flatten a later deploy — "##" answers empty only after "001"
        # in that generation (issue #202).
        # The periodic account poll is held while the reply link is
        # down. This fill check is not: an exit must still be able to
        # confirm, or the 10s timeout downgrades the bot.
        try:
            user_id = self.login_user_var.get().strip()
            code = _broker.get_open_interest(
                user_id, self._futures_account, 1)
            _maybe_note_sk_return(self, "GetOpenInterestGW", code)
        except Exception as e:
            _log(f"FILL POLL: GetOpenInterestGW error: {e}")

        _log(f"FILL POLL: {action.message}")
        self._fill_poll_timer_id = self.root.after(
            action.delay_ms, self._poll_fill_confirmation)

    def _on_fill_confirmed(self) -> None:
        """Called when fill is confirmed via OpenInterest position change."""
        self._fill_poll_timer_id = None
        # Capture the poller's per-order snapshot BEFORE confirm() clears
        # _active/_action_type/_entry_bar_index — we need entry_bar_index
        # for the issue #45 race guard below.
        poller_action_type = self._fill_poller.action_type
        poller_entry_idx = self._fill_poller.entry_bar_index
        _log(f"FILL CONFIRM START: type={poller_action_type} "
             f"entry_bar_idx={poller_entry_idx} "
             f"pos_before={self._fill_poller.pos_before} "
             f"pos_current={self._fill_poller.pos_current} "
             f"fill_pending={self._trading_guard.fill_pending} "
             f"fill_pending_type={self._trading_guard.fill_pending_type} "
             f"deferred_close={'yes' if self._trading_guard._deferred_close else 'no'}")
        result = self._fill_poller.confirm()

        # Get the actual fill price.
        # ENTRY: OnNewData deal row if already arrived, else OpenInterest
        # avg_cost (identical for a 1-lot position).
        # EXIT: the real price on the record that owns this exit seq
        # (the parked exit, or trades[-1]). If that price hasn't
        # arrived, a retry chain polls GetFulfillReport(1) (per-fill
        # detail, issue #218) for about 90s.
        # Exhaustion keeps the sim price, marks the trade estimated, and
        # a late OnNewData/poll sends a Discord correction.
        fill_price = ""
        _exit_fill_deferred = False
        pos = self._fill_poller.pos_current
        if poller_action_type == "exit" and self._live_runner:
            real_px = self._real_exit_price_from_broker(
                getattr(self, "_last_exit_order_seq", ""))
            if real_px:
                fill_price = str(real_px)
            else:
                _exit_fill_deferred = True
                broker = self._live_runner.broker
                trades = getattr(broker, "trades", None)
                if trades:
                    last = trades[-1]
                    px = getattr(last, "exit_price", 0)
                    if px:
                        fill_price = str(px)
        elif poller_action_type == "entry" and self._live_runner:
            # real_entry_price first — it is set whenever the OnNewData
            # deal row already arrived, including the deal-row
            # confirmation path where pos_current is still None (no OI
            # snapshot seen). The OI avg_cost fallback needs a position.
            real_px = self._live_runner.broker.real_entry_price
            if real_px:
                fill_price = str(real_px)
            elif pos is not None and pos != 0:
                order_sym = SYMBOL_CONFIG.get(self._live_runner.symbol, {}).get(
                    "order_symbol", "")
                prefix = order_sym[:2] if order_sym else ""
                for p in self._account_monitor.positions:
                    if p.get("product", "").startswith(prefix):
                        fill_price = p.get("avg_cost", "")
                        break
        _log(f"FILL CONFIRM PRICE: fill_price={fill_price!r} pos={pos} "
             f"type={poller_action_type}")
        if poller_action_type in ("entry", "exit"):
            try:
                px = int(round(float(fill_price))) if fill_price else None
            except (ValueError, TypeError):
                px = None
            self._position_log(
                "confirm_latest", poller_action_type, px, source="fill_poller",
                oi_generation=getattr(getattr(self, "_account_monitor", None), "oi_query_generation", None))

        # Guarded write of real_entry_price onto the broker (issue #45).
        # A late entry-fill callback arriving AFTER the sim position has
        # already closed (or been replaced by a new trade) must NOT
        # pollute the current broker state — otherwise the next trade's
        # stop would be computed against the previous trade's real fill
        # price. The broker's try_set_real_entry_price() enforces all
        # race conditions; we just pass the snapshot and log if rejected.
        if (poller_action_type == "entry" and self._live_runner and fill_price
                and self._live_runner.broker.real_entry_price == 0):
            broker = self._live_runner.broker
            try:
                price_int = int(round(float(fill_price)))
            except (ValueError, TypeError):
                price_int = 0
            accepted = broker.try_set_real_entry_price(
                price_int,
                entry_bar_index=poller_entry_idx,
                fill_dt=_taipei_now().isoformat(timespec="seconds"),
            )
            if not accepted:
                self._log_order_decision(
                    "FILL_RACE_SKIP",
                    f"late entry confirmation dropped: pos={broker.position_size} "
                    f"real={broker.real_entry_price} "
                    f"sent_idx={poller_entry_idx} "
                    f"current_idx={broker.entry_bar_index} "
                    f"price={price_int}",
                )

        price_str = f" @{float(fill_price):,.1f}" if fill_price else ""
        self._live_log_msg(
            f"{result.message}{price_str}", "entry")
        self._log_order_decision("FILL_CONFIRMED", f"{result.action_type}{price_str}")
        # The report poll is the real-exit price path. It runs whether or
        # not Discord is configured. Only the messages are gated.
        if _exit_fill_deferred:
            self._start_exit_fill_retry(
                result.action_type, fill_price,
                self._active_strategy_name())
        elif _discord and _discord.enabled:
            _discord.fill_confirmed(result.action_type, fill_price,
                                    strategy=self._active_strategy_name())

        # Issue #50: replay any deferred close that was blocked by
        # BLOCK_FILL_PENDING. Now that the entry fill is confirmed
        # (fill_pending cleared, real_entry_confirmed set), the
        # replayed TRADE_CLOSE should pass guard.decide() normally.
        if poller_action_type == "entry":
            deferred = self._trading_guard.pop_deferred_close()
            if deferred:
                _log(f"DEFERRED CLOSE REPLAY: action={deferred.get('action')} "
                     f"side={deferred.get('side')} price={deferred.get('price')} "
                     f"fill_pending={self._trading_guard.fill_pending} "
                     f"real_entry_confirmed={self._trading_guard.real_entry_confirmed}")
                self._live_log_msg(
                    f"重送延遲平倉 Replaying deferred close: {deferred['action']}",
                    "exit")
                self._log_order_decision(
                    "DEFERRED_CLOSE_REPLAY", deferred["action"])
                self._handle_semi_auto_order(deferred)
            else:
                _log(f"FILL CONFIRM DONE: no deferred close to replay")

    def _real_exit_price_from_broker(self, seq: str | None = None) -> int:
        """Real exit price on the record that owns ``seq``.

        A parked seq is owned by ``pending_real_exit_price``. Otherwise
        the owner is ``trades[-1]``, and a price there counts only when
        that trade's exit seq is empty or equal to ``seq``. 0 when that
        record has no price yet. ``seq`` defaults to the last exit order.
        """
        if not self._live_runner:
            return 0
        broker = self._live_runner.broker
        if seq is None:
            seq = getattr(self, "_last_exit_order_seq", "")
        reader = getattr(broker, "exit_price_for_seq", None)
        if reader is None:
            if not getattr(broker, "trades", None):
                return 0
            return int(getattr(broker.trades[-1], "real_exit_price", 0) or 0)
        return int(reader(seq) or 0)

    # ── Exit fill price retry (issue #92, layout fixed in #218) ──
    #
    # OnNewData is the primary per-fill source but can be silent.
    # GetFulfillReport(1) is the backup. Format-1 rows have no order
    # seq, so the match is the book number captured from the accept
    # row, then a product-family / side / new-close / qty / time
    # fallback. The broker rejects a second query inside 5s (M999);
    # polls stay FR_MIN_GAP_MS apart and the chain stops at about 90s.
    # M999 is a backoff, not a used attempt.

    def _exit_fill_unresolved(self) -> bool:
        """An exit was sent and its broker price is not on the trade yet."""
        if self._exit_fill_retry_ctx is not None:
            return True
        if not self._last_exit_order_seq:
            return False
        return self._real_exit_price_from_broker(
            getattr(self, "_last_exit_order_seq", "")) == 0

    def _cancel_exit_fill_retry(self) -> None:
        """Drop a pending exit-fill poll so a stop cannot save later.

        Tk ``after`` runs on the main thread. Cancelling the token and
        clearing the context means the callback does not run, and a
        callback that already started will not write the session once
        it sees ``_exit_fill_stopped``.

        The pending trade keeps its simulated exit price and is marked
        ``real_exit_estimated``. Stop's own session save persists that.
        A trade that already has a real exit price is left alone.
        """
        pending = getattr(self, "_exit_fill_retry_ctx", None)
        timer = getattr(self, "_exit_fill_retry_timer", None)
        root = getattr(self, "root", None)
        if timer is not None and root is not None:
            try:
                root.after_cancel(timer)
            except Exception:
                pass
        if pending is not None:
            runner = getattr(self, "_live_runner", None)
            broker = getattr(runner, "broker", None) if runner is not None else None
            mark = getattr(broker, "mark_real_exit_estimated", None)
            if mark is not None:
                try:
                    mark()
                except Exception as exc:
                    _log(f"EXIT FILL RETRY: stop mark estimated failed: {exc}")
        self._exit_fill_retry_timer = None
        self._exit_fill_retry_ctx = None
        self._exit_fill_stopped = True

    def _start_exit_fill_retry(self, action_type: str,
                               fallback_price: str,
                               strategy: str) -> None:
        """Begin the exit-fill poll. First query waits out the 5s limit."""
        self._exit_fill_stopped = False
        self._exit_fill_retry_ctx = {
            "action_type": action_type,
            "fallback_price": fallback_price,
            "strategy": strategy,
            "attempt": 0,
            "started": time.monotonic(),
        }
        delay = FR_MIN_GAP_MS
        _log(f"EXIT FILL RETRY START: seq={self._last_exit_order_seq} "
             f"gap={delay}ms window={FR_RETRY_WINDOW_MS}ms")
        self._exit_fill_retry_timer = self.root.after(
            delay, self._poll_exit_fill_step)

    def _poll_exit_fill_step(self) -> None:
        """One step of the exit fill price retry chain."""
        self._exit_fill_retry_timer = None
        if getattr(self, "_exit_fill_stopped", False):
            self._exit_fill_retry_ctx = None
            return
        ctx = self._exit_fill_retry_ctx
        if ctx is None:
            return
        elapsed_ms = int((time.monotonic() - ctx["started"]) * 1000)
        seq = self._last_exit_order_seq

        real_px = self._real_exit_price_from_broker(seq)
        source = "OnNewData"
        rate_limited = False
        if not real_px:
            _reported, rate_limited = self._poll_exit_fill_via_report(seq)
            # Resolved only when the record that owns this seq now holds
            # a price. A match that landed on a different record, or a
            # report price that was not stored, does not count. A price
            # written by an earlier path does.
            real_px = self._real_exit_price_from_broker(seq)
            if real_px:
                source = "GetFulfillReport(1)"

        _log(f"EXIT FILL RETRY: real_px={real_px} source={source} "
             f"seq={seq} attempt={ctx['attempt']} elapsed_ms={elapsed_ms} "
             f"rate_limited={rate_limited}")

        if real_px:
            self._exit_fill_retry_ctx = None
            _log(f"EXIT FILL RETRY RESOLVED: price={real_px} via {source}")
            if _discord and _discord.enabled:
                _discord.fill_confirmed(
                    ctx["action_type"], str(real_px),
                    strategy=ctx["strategy"])
            return

        delay, attempt, exhausted = next_exit_fill_retry(
            ctx["attempt"], elapsed_ms, rate_limited=rate_limited)
        ctx["attempt"] = attempt
        if getattr(self, "_exit_fill_stopped", False):
            self._exit_fill_retry_ctx = None
            return
        if not exhausted and delay is not None:
            why = "M999 rate limit, attempt not consumed" if rate_limited else "no match"
            _log(f"EXIT FILL RETRY: {why}; scheduling in {delay}ms "
                 f"(attempt={attempt})")
            self._exit_fill_retry_timer = self.root.after(
                delay, self._poll_exit_fill_step)
            return

        self._exit_fill_retry_ctx = None
        if getattr(self, "_exit_fill_stopped", False):
            _log("EXIT FILL RETRY: stopped before exhaustion save")
            return
        fill_price = ctx["fallback_price"]
        marked = False
        if self._live_runner:
            marked = self._live_runner.broker.mark_real_exit_estimated()
            try:
                self._live_runner._auto_save_session()
            except Exception as exc:
                _log(f"EXIT FILL RETRY: session re-save failed: {exc}")
        if fill_price:
            self._est_notified_exit_seq = seq
        _log(f"EXIT FILL RETRY EXHAUSTED (~{FR_RETRY_WINDOW_MS // 1000}s). "
             f"Keeping sim price fill_price={fill_price!r} seq={seq} "
             f"real_exit_estimated={marked}")
        if _discord and _discord.enabled:
            _discord.exit_fill_unconfirmed(
                fill_price, strategy=ctx["strategy"])

    def _poll_exit_fill_via_report(self, target_seq: str) -> tuple[int, bool]:
        """Poll GetFulfillReport(1). ``(price, rate_limited)``.

        The matched row is written onto the record that owns
        ``target_seq``: the parked exit when that seq is parked, and
        ``trades[-1]`` otherwise. A record that already holds a price
        for this seq is left as it is (a duplicate fill is idempotent).
        The returned price is the row that matched. ``rate_limited`` is
        True on M999 — the caller backs off and does not consume an attempt.
        """
        if not target_seq or not _com_available or skO is None:
            return 0, False
        try:
            user_id = self.login_user_var.get().strip()
            fills_raw = _broker.get_fulfill_report(
                user_id, self._futures_account, 1)
        except Exception as exc:
            _log(f"EXIT FILL POLL: GetFulfillReport(1) error: {exc}")
            return 0, False

        if isinstance(fills_raw, (tuple, list)):
            fills_raw = fills_raw[0] if fills_raw else ""
        if not fills_raw or not isinstance(fills_raw, str):
            _log("EXIT FILL POLL: GetFulfillReport(1) returned empty")
            return 0, False
        if is_fulfill_rate_limited(fills_raw):
            _log("EXIT FILL POLL: M999 rate limit — backoff, attempt not consumed")
            return 0, True

        acct = self._futures_account or ""
        for j, raw_line in enumerate(fills_raw.split("\n")):
            if j < 5 and raw_line.strip():
                _log(f"EXIT FILL POLL raw[{j}]: "
                     f"{mask_new_data_row(raw_line.strip(), acct)}")
        rows = parse_fulfill_report(fills_raw)
        _log(f"EXIT FILL POLL: {len(rows)} rows, target_seq={target_seq}")
        for i, row in enumerate(rows):
            if i < 5:
                _log(f"EXIT FILL POLL row[{i}]: book={row.book_no} "
                     f"product={row.product} side={row.side} nc={row.new_close} "
                     f"qty={row.qty} price={row.price} "
                     f"time={row.date} {row.time}")

        match = self._fill_tracker.match_report(target_seq, rows)
        if match.reason == "ambiguous":
            _log(f"EXIT FILL POLL: ambiguous ({match.candidates} candidates), "
                 f"assigning nothing seq={target_seq}")
            return 0, False
        if not match.price:
            _log(f"EXIT FILL POLL: target_seq={target_seq} not matched "
                 f"reason={match.reason}")
            return 0, False

        skew = "n/a" if match.skew_s is None else f"{match.skew_s:.0f}s"
        _log(f"EXIT FILL POLL: row_time - send_time = {skew} "
             f"price={match.price} via {match.reason} seq={target_seq}")

        broker = self._live_runner.broker if self._live_runner else None
        accepted = False
        if broker and not broker.exit_price_for_seq(target_seq):
            last = broker.trades[-1] if broker.trades else None
            fill_dt = _taipei_now().replace(tzinfo=None
                ).strftime("%Y-%m-%d %H:%M:%S")
            accepted = broker.try_set_real_exit_price(
                match.price,
                exit_bar_index=(getattr(last, "exit_bar_index", -1)
                                if last else -1),
                fill_dt=fill_dt,
                seq=target_seq)
            _log(f"EXIT FILL POLL: wrote real_exit_price={match.price} "
                 f"via {match.reason} accepted={accepted}")
        if accepted:
            self._fill_tracker.note_credited(match.row_key)
        return match.price, False

    def _on_new_data(self, raw: str) -> None:
        """SKReplyLib.OnNewData — real-time per-order report (issue #92).

        Type-"D" rows carry the actual deal price for one order, keyed by
        the seq no SendFutureOrderCLR returned. This is the only reliable
        fill-price source: GetFulfillReport(4) merges fills by commodity
        into a day-average price, and OpenInterest only covers entries.
        Rows for orders this bot didn't send (another bot or a manual
        order on the same account) don't match the tracker and are ignored.
        """
        redacted = mask_new_data_row(raw, self._futures_account or "")
        _log(f"回報 OnNewData: {redacted}")
        # Issue #218: a masked copy of deal rows while an exit price is
        # still missing. Diagnostic only — this does not change matching.
        parsed = parse_new_data(raw)
        if (parsed is not None and parsed.row_type == "D"
                and self._exit_fill_unresolved()):
            _log(f"OnNewData D exit (masked): {redacted}")
        fill = self._fill_tracker.on_new_data(raw)
        if fill is None or not self._live_runner:
            return
        # Every fill of our own order moves the bot's own position, even
        # one the broker's per-trade guard rejects as belonging to an
        # earlier trade — attribution is by seq, not by trade.
        self._position_log(
            "record_fill", fill.seq_no, fill.price, source="deal",
            oi_generation=getattr(getattr(self, "_account_monitor", None), "oi_query_generation", None),
            qty=fill.qty)

        # Issue #319: before the exit branch's ``if not accepted: return``.
        # A price the broker refuses is still proof this order filled.
        # Class lookup so a SimpleNamespace stub of this method (the
        # position-log tests) reaches the helper and no-ops.
        BacktestApp._maybe_restore_after_fill_timeout(self, fill)

        self._real_fill_count += 1
        self.real_fills_var.set(f"{self._real_fill_count} 筆 trades")
        broker = self._live_runner.broker
        if fill.action_type == "exit":
            fill_dt = _taipei_now().replace(tzinfo=None
                ).strftime("%Y-%m-%d %H:%M:%S")
            accepted = broker.try_set_real_exit_price(
                fill.price, exit_bar_index=fill.bar_index, fill_dt=fill_dt,
                seq=fill.seq_no)
            _log(f"REAL FILL (exit): seq={fill.seq_no} price={fill.price} "
                 f"qty={fill.qty} sim={fill.sim_price} accepted={accepted}")
            if not accepted:
                return
            self._live_log_msg(
                f"實際出場價 Real exit fill @{fill.price:,} "
                f"(模擬 sim {fill.sim_price:,})", "exit")
            self._log_order_decision(
                "REAL_EXIT_CONFIRMED",
                f"price={fill.price} seq={fill.seq_no}")
            # Issue #92: the real exit price just landed asynchronously. If
            # the session-end (or stop()) report + session save already ran
            # with real_exit_price=0 — e.g. the fill was slower than the
            # report-defer window, or the bot was force-closed at stop() —
            # re-persist so session.json and the Trades tab (on reload) carry
            # the real price, and refresh the live Trades tab for the running
            # app. The exit fill is now recorded, so a pending session-end
            # report may proceed. Best-effort: a UI/IO hiccup must not drop
            # the confirmed fill.
            self._session_end_exit_pending = False
            try:
                self._live_runner._auto_save_session()
            except Exception as exc:
                _log(f"REAL FILL (exit): session re-save failed: {exc}")
            try:
                self._update_live_results()
            except Exception as exc:
                _log(f"REAL FILL (exit): trades-tab refresh failed: {exc}")
            if self._est_notified_exit_seq == fill.seq_no:
                self._est_notified_exit_seq = ""
                if _discord and _discord.enabled:
                    _discord.fill_price_correction(
                        "exit", fill.price, fill.sim_price,
                        strategy=self._active_strategy_name())
        elif fill.action_type == "entry":
            accepted = broker.try_set_real_entry_price(
                fill.price, entry_bar_index=fill.bar_index,
                fill_dt=_taipei_now().isoformat(timespec="seconds"))
            _log(f"REAL FILL (entry): seq={fill.seq_no} price={fill.price} "
                 f"qty={fill.qty} sim={fill.sim_price} accepted={accepted}")
            if accepted:
                self._live_log_msg(
                    f"實際進場價 Real entry fill @{fill.price:,} "
                    f"(模擬 sim {fill.sim_price:,})", "entry")
                self._log_order_decision(
                    "REAL_ENTRY_CONFIRMED",
                    f"price={fill.price} seq={fill.seq_no}")

        # Issue #103: a matched deal row is per-order proof our order
        # filled — OnNewData is the API's order-report stream, while
        # OnOpenInterest is a derived snapshot that can lag or error
        # (incident: GetOpenInterestGW returned "JSON data error" for
        # 40s while the deal row landed within 1s). Confirm the pending
        # fill poll here, after the broker's guarded write: `accepted`
        # means the row belongs to the current trade, so a late fill for
        # a previous trade can never confirm the current order. (Exit
        # rows rejected by the guard returned above and never get here.)
        if (accepted
                and self._trading_guard.fill_pending
                and self._fill_poller.active
                and fill.action_type == self._fill_poller.action_type):
            result = self._fill_poller.on_deal_confirmed(fill.action_type)
            if result is not None:
                _log(f"FILL POLL: confirmed via OnNewData deal row — "
                     f"seq={fill.seq_no} price={fill.price} {result.message}")
                if self._fill_poll_timer_id:
                    self.root.after_cancel(self._fill_poll_timer_id)
                    self._fill_poll_timer_id = None
                self._on_fill_confirmed()

    def _maybe_restore_after_fill_timeout(self, fill) -> None:
        """Lift a fill-timeout downgrade on that order's own deal row.

        The marker is one ``(seq, action)`` for the downgrade still in
        force. A different seq leaves it armed. Any mode other than that
        semi_auto, including a later change that did not go through
        ``_on_mode_changed``, clears it and does not restore.

        Writes auto directly. ``_apply_mode_switch`` would refuse a
        headless bot whose ``allow_live_override`` is false, which is
        the case this exists for.
        """
        marker = getattr(self, "_fill_timeout_restore_marker", None)
        if marker is None:
            return
        if self._trading_mode != "semi_auto":
            self._fill_timeout_restore_marker = None
            return
        marker_seq, marker_action = marker
        if str(getattr(fill, "seq_no", "") or "").strip() != marker_seq:
            return
        self._fill_timeout_restore_marker = None
        self._trading_mode = "auto"
        self._live_runner.trading_mode = "auto"
        self._live_runner.broker.trade_source = _mode_to_source("auto")
        mode_var = getattr(self, "trading_mode_var", None)
        if mode_var is not None:
            label = getattr(self, "_mode_key_to_combo", {}).get("auto", "auto")
            mode_var.set(label)
        self._live_log_msg(
            f"成交回報已到，恢復全自動 Fill arrived, restored to auto: "
            f"{marker_action} seq={marker_seq}",
            "status",
        )
        _log(f"FILL TIMEOUT RESTORED: {marker_action} seq={marker_seq} → auto")
        self._log_order_decision(
            "FILL_TIMEOUT_RESTORED",
            f"{marker_action} seq={marker_seq} deal row → auto",
        )
        try:
            self._live_runner._auto_save_session()
        except Exception as exc:
            _log(f"FILL TIMEOUT RESTORED: session save failed: "
                 f"[{type(exc).__name__}] {exc}")
        if _discord and _discord.enabled:
            try:
                _discord.fill_timeout_restored(marker_action, marker_seq)
            except Exception as exc:
                _log(f"FILL TIMEOUT RESTORED: Discord notify failed: "
                     f"[{type(exc).__name__}] {exc}")

    def _cancel_resting_order_by_seq(self, seq_no: str) -> bool:
        """CancelOrderBySeqNo for a timed-out resting ROD limit.

        Returns True only when the broker acks the cancel (code 0).
        Anything else, including no COM, is not an ack. The poller
        halts either way and does not assume the limit filled.
        """
        seq = str(seq_no or "").strip()
        if not seq or not _com_available or skO is None or not self._futures_account:
            return False
        try:
            user_id = self.login_user_var.get().strip()
            msg, code = _broker.cancel_order_by_seq(
                user_id, self._futures_account, seq, False)
            _log(f"CANCEL ORDER: seq={seq} code={code} message={msg}")
            _maybe_note_sk_return(self, "CancelOrderBySeqNo", code, msg)
            self._log_order_decision(
                "REAL_ORDER_CANCEL_SENT", f"seq={seq} code={code} msg={msg}")
            try:
                return int(code) == 0
            except (TypeError, ValueError):
                return False
        except Exception as exc:
            _log(f"CANCEL ORDER ERROR: seq={seq} [{type(exc).__name__}] {exc}")
            return False

    def _discard_unfilled_sim_entry(self, seq: str = "") -> None:
        """Drop the placeholder sim position after a rejected entry.

        The sim fills before the broker reports the order. A cancel or
        error means that lot never opened. Leaving it open makes the
        next exit a real order against a flat account. A seq that is
        already stamped on a different open position is left alone.
        """
        runner = getattr(self, "_live_runner", None)
        broker = getattr(runner, "broker", None) if runner is not None else None
        if broker is None:
            return
        stamped = str(getattr(broker, "entry_order_seq", "") or "")
        seq = str(seq or "").strip()
        if seq and stamped and stamped != seq:
            _log(f"SIM UNWIND skipped: open seq={stamped} rejected seq={seq}")
            return
        size = getattr(broker, "position_size", 0)
        open_pos = (
            not isinstance(size, bool)
            and isinstance(size, (int, float))
            and size > 0
        )
        if open_pos:
            for name, value in (
                ("position_size", 0),
                ("position_side", None),
                ("entry_price", 0),
                ("entry_tag", ""),
                ("entry_strategy", ""),
                ("real_entry_price", 0),
                ("real_entry_dt", ""),
                ("entry_order_seq", ""),
                ("entry_seq_tracked", False),
                ("pending_exit_order_seq", ""),
                ("pending_real_exit_price", None),
                ("pending_real_exit_dt", ""),
            ):
                if hasattr(broker, name):
                    try:
                        setattr(broker, name, value)
                    except Exception as exc:
                        _log(f"SIM UNWIND: could not clear {name}: "
                             f"[{type(exc).__name__}] {exc}")
        for name in ("_pending_exits", "_pending_entries", "_pending_market_closes"):
            pending = getattr(broker, name, None)
            if hasattr(pending, "clear"):
                pending.clear()

    def _on_real_order_rejected(self, rej) -> None:
        """Handle an OnNewData cancel ('C') or error ('Y') for our order."""
        reason = f"type={rej.row_type} err={rej.order_err}"
        _log(f"REAL ORDER REJECTED/CANCELLED: {rej.action_type} "
             f"seq={rej.seq_no} ({reason})")
        res = self._fill_poller.on_order_rejected(rej.seq_no, reason)
        if res is None:
            return
        if self._fill_poll_timer_id:
            try:
                self.root.after_cancel(self._fill_poll_timer_id)
            except Exception:
                pass
            self._fill_poll_timer_id = None
        self._apply_fill_result(res, "rejected")

    def _apply_fill_result(self, result, source: str) -> None:
        """Apply a fill-timeout or order-rejection result.

        ``source`` is ``"timeout"`` or ``"rejected"``. Both paths update
        the mode, the runner, and the restore marker, then beep. A
        position-unknown result halts (the guard already did) and sends
        the same Discord notice. A rejected entry downgrades without
        halting and drops the phantom sim position.
        """
        prior_mode = self._trading_mode
        self._trading_mode = result.new_trading_mode
        # Direct assignment, not _apply_mode_switch: a safety downgrade
        # must apply regardless of the switch gates.
        if self._live_runner is not None:
            self._live_runner.trading_mode = result.new_trading_mode
            self._live_runner.broker.trade_source = _mode_to_source(
                result.new_trading_mode)
        self.trading_mode_var.set("\u26a0 半自動 Semi-Auto (降級 downgraded)")
        # One marker, and only for the downgrade that just left auto.
        # A second timeout, a resumed book, or a blank seq clears it
        # instead of pointing the restore at a different order.
        existing_marker = getattr(self, "_fill_timeout_restore_marker", None)
        if (prior_mode == "auto" and result.restorable
                and existing_marker is None):
            self._fill_timeout_restore_marker = (
                result.order_seq, result.action_type)
        else:
            self._fill_timeout_restore_marker = None

        self._live_log_msg(result.message, "exit")
        if result.position_unknown:
            tag = ("REAL_ORDER_REJECTED_POSITION_UNKNOWN"
                   if source == "rejected"
                   else "FILL_TIMEOUT_POSITION_UNKNOWN")
            why = "rejected" if source == "rejected" else "timeout"
            self._log_order_decision(
                tag,
                f"{result.action_type} seq={result.order_seq or '?'} {why} "
                f"{result.timeout_seconds:.0f}s → halted, {result.new_trading_mode}")
            _log(f"FILL POLL HALT: {result.message}")
            if _discord and _discord.enabled:
                kind = getattr(result, "unknown_kind", "") or ""
                _discord.fill_timeout_position_unknown(
                    result.action_type, result.timeout_seconds, result.order_seq,
                    **({"kind": kind} if kind else {}))
        elif source == "rejected" and result.action_type == "entry":
            self._discard_unfilled_sim_entry(result.order_seq)
            self._log_order_decision(
                "REAL_ORDER_REJECTED",
                f"entry seq={result.order_seq or '?'} cancelled/rejected "
                f"→ {result.new_trading_mode}, sim entry unwound")
            _log(f"REAL ORDER REJECTED ENTRY: {result.message}")
            if _discord and _discord.enabled:
                notify = getattr(_discord, "notify", None)
                if callable(notify):
                    notify(
                        "⚠️ **進場委託取消 Entry Rejected** "
                        f"(seq `{result.order_seq or '?'}`)\n"
                        "未成交，模擬持倉已解除，已降級為半自動 "
                        "Entry was not filled. Simulated position unwound. "
                        "Downgraded to semi-auto.",
                        priority=True,
                    )
        else:
            self._log_order_decision(
                "FILL_TIMEOUT_DOWNGRADE",
                f"{result.action_type} timeout {result.timeout_seconds:.0f}s → {result.new_trading_mode}")
            _log(f"FILL POLL DOWNGRADE: {result.message}")
            if _discord and _discord.enabled:
                _discord.fill_timeout_downgrade(
                    result.action_type, result.timeout_seconds)

        try:
            import winsound
            winsound.MessageBeep(winsound.MB_ICONHAND)
        except Exception:
            pass

    def _on_fill_timeout(self) -> None:
        """Called when fill confirmation times out — downgrade to semi-auto."""
        self._fill_poll_timer_id = None
        self._apply_fill_result(self._fill_poller.timeout(), "timeout")

    # ── Manual order buttons ──

    def _get_latest_price(self) -> tuple[int, str]:
        """Get the most recent price and its source label.

        Delegates to the pure ``select_freshest_price`` helper (single
        source of truth, unit-tested without the GUI) — priority is
        live tick > last 1-min bar close > last aggregated bar close,
        returning ``(0, "N/A")`` when nothing is available.

        Passes the tick timestamp + current Taipei time so a stale tick
        (nonzero price after a silent feed stall) is skipped in favour of
        the fresher 1-min bar close (issue #61 follow-up).
        """
        bars_1m = self._live_runner._1m_bars if self._live_runner else []
        agg_bars = self._live_runner._aggregated_bars if self._live_runner else []
        return select_freshest_price(
            self._live_last_tick_price, bars_1m, agg_bars,
            tick_dt=self._live_last_tick_dt, now=_taipei_now())

    def _manual_order(self, buy_sell: int):
        """Send a manual entry order (0=buy, 1=sell) with confirmation dialog."""
        if not self._live_runner:
            return
        symbol = self._live_runner.symbol
        order_symbol = resolve_order_symbol(symbol)
        order_desc = "買進 BUY" if buy_sell == 0 else "賣出 SELL"
        price, price_src = self._get_latest_price()
        self._show_order_confirm_dialog(buy_sell, order_symbol, order_desc, price, action_type="entry", price_source=price_src)

    def _manual_close(self):
        """Send a manual close (flatten) order — reverse of this product.

        Issue #145: the side comes from ``close_order_side`` (this bot's
        order-symbol prefix + futures market ``TF``). A foreign OI row
        (a TO option, including one that shares the TX prefix) must not
        pick it. A snapshot that says this product is flat refuses the
        order — ``_last_real_order_side`` / the sim broker are only used
        when no snapshot has arrived. The dialog is an explicit close
        (sNewClose 1); its default of 2 (auto) opens a naked position
        on a flat book.
        """
        if not self._live_runner:
            return
        symbol = self._live_runner.symbol
        order_symbol = resolve_order_symbol(symbol)
        # Same prefix as _get_signed_position (first 2 chars of the
        # configured order symbol): TM / TX / MT.
        cfg_order = SYMBOL_CONFIG.get(symbol, {}).get("order_symbol", "")
        prefix = cfg_order[:2] if cfg_order else ""
        monitor = self._account_monitor
        broker = self._live_runner.broker
        signed = monitor.get_signed_position(prefix, FUTURES_OI_MARKET)
        buy_sell = close_order_side(
            monitor.positions,
            prefix,
            signed,
            self._last_real_order_side,
            snapshot_received=monitor.oi_snapshot_received,
            market=FUTURES_OI_MARKET,
            sim_size=broker.position_size,
            sim_side=(broker.position_side.value if broker.position_side else None),
        )
        if buy_sell is None:
            self._live_log_msg("無持倉紀錄 No position record — use BUY or SELL directly", "status")
            return
        order_desc = "平倉賣 CLOSE SELL" if buy_sell == 1 else "平倉買 CLOSE BUY"
        price, price_src = self._get_latest_price()
        self._show_order_confirm_dialog(
            buy_sell, order_symbol, order_desc, price,
            action_type="exit", price_source=price_src,
            manual_flatten=True, new_close=1)

    def _update_manual_order_buttons(self):
        """Enable/disable manual order buttons based on live state."""
        if (self._live_runner
                and self._live_runner.state == LiveState.RUNNING
                and self._logged_in
                and self._futures_account):
            state = tk.NORMAL
        else:
            state = tk.DISABLED
        for btn in (self.btn_manual_buy, self.btn_manual_sell, self.btn_manual_close):
            btn.config(state=state)

    def _account_query_blocked(self) -> bool:
        """Hold the periodic account poll while the reply link is down.

        Fill confirmation and exit/flatten queries do not use this.
        A polled-ready reading or OnComplete releases the hold. The
        login CONNECTING state, before any down reading, does not.
        """
        poller = getattr(self, "_reply_poller", None)
        if poller is not None and getattr(poller, "down", False):
            return True
        machine = self._reply_machine()
        if machine is None:
            return False
        reply = getattr(machine, "reply", None)
        if reply == LinkPhase.DOWN:
            return True
        return (
            reply == LinkPhase.CONNECTING
            and bool(getattr(machine, "_poller_owns_connect", False))
        )

    def _equity_refresh_now(self):
        """Clock for the equity-refresh retry gap. Tests may replace it."""
        clock = getattr(self, "_equity_refresh_clock", None)
        if callable(clock):
            return clock()
        return _taipei_now()

    def _reset_trading_guard_for_deploy(self) -> None:
        """reset() clears a loss pause. Real/auto then waits for rights.

        Paper does not hold entries. Exits, flattens and fills are never
        part of this hold. Deploy itself inlines the same two calls so a
        stand-in app does not need this method.
        """
        self._trading_guard.reset()
        _configure_equity_entry_hold(
            self,
            getattr(self, "_trading_mode", "paper") in ("semi_auto", "auto"),
        )

    def _arm_equity_entry_hold(self) -> None:
        """Hold new entries until a rights reply runs update_pnl."""
        _configure_equity_entry_hold(self, True)

    def _release_equity_entry_hold(self) -> None:
        """The rights reply has been applied. Entries may be considered."""
        _configure_equity_entry_hold(self, False)

    def _note_equity_hold_timeout(self) -> None:
        """One alert if the rights reply misses the bound. Keep holding."""
        try:
            if not getattr(self, "_equity_refresh_owed", False):
                return
            if getattr(self, "_trading_mode", "paper") not in ("semi_auto", "auto"):
                return
            # A down reply link already has #231's [CONN] alert. This
            # 90s note is only for a link that is up and still has no
            # rights reply. Do not latch it while queries are blocked.
            # _apply_link_gate restarts the clock when the link returns.
            if self._account_query_blocked():
                return
            since = getattr(self, "_equity_hold_since", None)
            if since is None:
                return
            if time.monotonic() - float(since) < EQUITY_ENTRY_HOLD_TIMEOUT_S:
                return
            if getattr(self, "_equity_refresh_held_alerted", False):
                return
            self._equity_refresh_held_alerted = True
            msg = (
                "權益數逾時未回 Equity reply not received — "
                "new entries stay held"
            )
            _log(f"[CONN] {msg}")
            try:
                self._live_log_msg(msg, "status")
            except Exception:
                pass
            if _discord is not None and getattr(_discord, "enabled", False):
                try:
                    _discord.notify(f"⚠️ {msg}", priority=True)
                except Exception as exc:
                    _log(
                        "[CONN] equity hold alert failed: "
                        f"[{type(exc).__name__}] {exc}")
        except Exception as exc:
            _log_debug(
                f"[CONN] equity hold check failed: [{type(exc).__name__}] {exc}")
    def _refresh_equity_before_entries(self) -> None:
        """One GetFutureRights after the reply hold lifts. No wait.

        The entry gate stays shut until that reply is applied. A second
        call while the request is already out does not send another.
        A rejected call may be tried again, at most once per
        ``EQUITY_REFRESH_RETRY_S``.
        """
        if getattr(self, "_equity_refresh_sent", False):
            return
        retry_at = getattr(self, "_equity_refresh_retry_at", None)
        if retry_at is not None and self._equity_refresh_now() < retry_at:
            return
        if not _com_available or skO is None or not self._logged_in:
            return
        if not self._futures_account:
            return
        self._equity_refresh_sent = True
        user_id = self.login_user_var.get().strip()
        try:
            code = _broker.get_future_rights(
                user_id, self._futures_account, 1)
        except Exception as exc:
            self._note_equity_refresh_failed(
                f"[{type(exc).__name__}] {exc}")
            return
        _maybe_note_sk_return(self, "GetFutureRights", code)
        if self._equity_refresh_code_failed(code):
            self._note_equity_refresh_failed(
                f"GetFutureRights returned {code}")

    def _note_equity_refresh_failed(self, detail: str) -> None:
        """Sent flag drops, and the next try waits out the retry gap."""
        self._equity_refresh_sent = False
        self._equity_refresh_retry_at = (
            self._equity_refresh_now()
            + timedelta(seconds=EQUITY_REFRESH_RETRY_S))
        _log(f"[CONN] equity refresh failed: {detail}")
        self._alert_equity_refresh_held(detail)

    @staticmethod
    def _equity_refresh_code_failed(code) -> bool:
        """True when GetFutureRights returned a non-zero code."""
        if isinstance(code, bool) or code is None:
            return False
        try:
            number = int(code)
        except (TypeError, ValueError):
            return False
        return number != 0

    def _alert_equity_refresh_held(self, detail: str) -> None:
        """One entries-held alert per equity-refresh hold.

        The latch is set when this alert fires. Later failed entry
        attempts and later GetFutureRights errors in the same hold
        stay quiet. It clears when a new hold is armed, when the
        future_rights handler releases the hold (daily_loss_limit 0
        included), or when the paper branch drops the hold. A display
        refresh that runs update_pnl does not clear it.
        """
        if not getattr(self, "_equity_refresh_owed", False):
            return
        if getattr(self, "_equity_refresh_held_alerted", False):
            return
        self._equity_refresh_held_alerted = True
        msg = (
            "[CONN] entries held: equity never refreshed "
            f"({detail}); new entries stay paused"
        )
        _log(msg)
        discord = _discord
        if discord is not None and getattr(discord, "enabled", False):
            try:
                discord.notify(f"⚠️ {msg}", priority=True)
            except Exception as exc:
                _log(
                    "[CONN] equity refresh discord failed: "
                    f"[{type(exc).__name__}] {exc}")

    def _query_real_account(self):
        """Query real account positions and equity from Capital API."""
        self._position_log("flush_expired")
        if self._account_query_blocked():
            _log_debug("[CONN] account query deferred: reply link down")
            return
        if not _com_available or skO is None or not self._logged_in or not self._futures_account:
            return
        user_id = self.login_user_var.get().strip()
        try:
            # Latest query only. clear_positions() does not drop an
            # answer that already landed for the current generation.
            self._account_monitor.begin_oi_query()
            oi_code = _broker.get_open_interest(
                user_id, self._futures_account, 1)
            _maybe_note_sk_return(self, "GetOpenInterestGW", oi_code)
            rights_code = _broker.get_future_rights(
                user_id, self._futures_account, 1)  # 1=TWD
            _maybe_note_sk_return(self, "GetFutureRights", rights_code)
        except Exception as e:
            _log(f"帳戶查詢失敗 Account query error: {e}")

    def _start_account_polling(self):
        """Start polling real account data every 30 seconds."""
        if self._real_account_poll_id:
            self.root.after_cancel(self._real_account_poll_id)
        self._query_real_account()
        self._real_account_poll_id = self.root.after(30000, self._start_account_polling)

    def _stop_account_polling(self):
        """Stop the account polling timer."""
        if self._real_account_poll_id:
            self.root.after_cancel(self._real_account_poll_id)
            self._real_account_poll_id = None

    def _observe_loss_baseline(self, now):
        """Feed one valid rights read to the daily baseline, if one is bound.

        Paper and real bots both observe. Returns None when there is no
        tracker, so the caller keeps today's full-account behaviour.
        """
        tracker = getattr(self, "_loss_baseline", None)
        rights = getattr(getattr(self, "_account_monitor", None), "rights", None)
        if tracker is None or not isinstance(rights, dict):
            self._loss_view = None
            return None
        try:
            view = tracker.observe(rights, now)
        except Exception as exc:
            self._loss_view = None
            _log(f"[LOSS] baseline observe failed: [{type(exc).__name__}] {exc}")
            return None
        self._loss_view = view
        return view

    def _update_real_account_display(self) -> bool:
        """Update the real account UI labels from AccountMonitor computed data.

        Returns True only when a valid net was passed to ``update_pnl``.
        The startup entry hold stays shut until that happens.
        """
        d = self._account_monitor.compute_display()
        if d.position_text:
            self.real_pos_var.set(d.position_text)
        if not self._account_monitor.rights:
            return False
        self.real_equity_var.set(d.equity)
        self.real_available_var.set(d.available)
        self.real_pnl_var.set(d.float_pnl)
        self.real_realized_var.set(d.realized_pnl)
        applied = False
        if d.valid:
            self.real_fees_var.set(d.fees)
            self.real_net_var.set(d.net_pnl)
            # Daily loss limit display and check. A limit of 0 still
            # records the net (update_pnl does not pause) so a real
            # bot is not held forever when the limit is off.
            guard = self._trading_guard
            now = _taipei_now()
            view = self._observe_loss_baseline(now)
            if self._trading_mode in ("semi_auto", "auto"):
                if view is not None:
                    net = view.loss_today
                    day_key = view.day_key
                    account_net = view.account_net
                else:
                    net = d.net_pnl_int
                    day_key = _tg.trading_day_key(now)
                    account_net = None
                if guard.daily_loss_limit > 0:
                    if guard.paused:
                        self.real_loss_limit_var.set(
                            f"{net:+,} / -{guard.daily_loss_limit:,} [已暫停 PAUSED]")
                    else:
                        self.real_loss_limit_var.set(
                            f"{net:+,} / -{guard.daily_loss_limit:,}")
                else:
                    self.real_loss_limit_var.set("--")
                triggered = guard.update_pnl(net, day_key=day_key)
                # Not a hold release. An open-interest refresh also
                # lands here while the equity hold is still owed, so
                # this must not clear _equity_refresh_held_alerted.
                # The latch clears when a new hold is armed and when
                # the hold is released.
                applied = True
                if triggered:
                    self._live_log_msg(
                        f"已達每日虧損上限 Daily loss limit: net={net:+,} "
                        f"< -{guard.daily_loss_limit:,} NTD — 實單暫停 orders paused",
                        "exit")
                    if _discord and _discord.enabled:
                        try:
                            if account_net is None:
                                _discord.daily_loss_limit(
                                    net, guard.daily_loss_limit)
                            else:
                                _discord.daily_loss_limit(
                                    net, guard.daily_loss_limit,
                                    account_net=account_net)
                        except Exception as exc:
                            # update_pnl already ran. A notify failure must
                            # not skip the return that releases the startup hold.
                            _log(
                                "[CONN] daily loss limit notify failed: "
                                f"[{type(exc).__name__}] {exc}")
            else:
                # Paper observes so a later switch has this night's
                # snapshot. It does not start a new pause. A pause
                # carried in from a real mode still ends at the
                # trading-day boundary.
                guard.roll_day(_tg.trading_day_key(now))
                self.real_loss_limit_var.set("--")
        else:
            self.real_fees_var.set(d.fees)
            self.real_net_var.set(d.net_pnl)
        self.real_maint_var.set(d.maint_rate)
        return applied

    def _log_order_decision(self, action: str, reason: str) -> None:
        """Log a real-order event to the CSV decision log."""
        if not self._live_runner or not self._live_runner.csv_logger:
            return
        now = _taipei_now()
        self._live_runner.csv_logger.log_decision(
            dt=now,
            bar_dt=now,
            strategy=self._live_runner.strategy_display_name,
            action=action,
            side="",
            tag="",
            price=0,
            reason=reason,
        )

    def _live_log_msg(self, msg, tag="status"):
        """Append message to the Live tab log."""
        tpe = _taipei_now()
        local = datetime.now()
        ts_tpe = tpe.strftime("%Y-%m-%d %H:%M:%S")
        ts_local = local.strftime("%Y-%m-%d %H:%M:%S")
        if ts_tpe == ts_local:
            line = f"[{ts_tpe}] {msg}\n"
        else:
            line = f"[{ts_tpe} TPE / {ts_local} local] {msg}\n"
        if _debug_log_file:
            try:
                _debug_log_file.write(f"[LIVE] {line}")
                _debug_log_file.flush()
            except Exception:
                pass
        if hasattr(self.live_log, "append"):
            self.live_log.append(line, tag)
        else:
            self.live_log.config(state=tk.NORMAL)
            self.live_log.insert(tk.END, line, tag)
            self.live_log.see(tk.END)
            self.live_log.config(state=tk.DISABLED)

    def _update_live_status(self):
        """Update the Live tab status panel."""
        if not self._live_runner:
            return
        status = self._live_runner.get_status()
        self.live_state_var.set(status["state"])
        self.live_pos_var.set(status["position"])
        self.live_pnl_var.set(f"{status['pnl']:+,}")
        self.live_bars_var.set(f"{status['bars_1m']} 即時 / {status['bars_agg']} 總計")
        self.live_market_var.set("開盤 Open" if status["market_open"] else "休市 Closed")

    def _update_live_results(self):
        """Update results tabs with live data for chart/trades."""
        if not self._live_runner:
            return
        result = self._live_runner.get_result()
        bars = self._live_runner.get_bars()

        # Update result for chart buttons
        self._last_result = result
        self._last_bars = bars

        # Enable chart/export buttons
        if _LWC_AVAILABLE and bars:
            self.btn_chart_all.config(state=tk.NORMAL)
        if result.trades:
            self.btn_export.config(state=tk.NORMAL)
            self.btn_review.config(state=tk.NORMAL)
            self.btn_evolution.config(state=tk.NORMAL)

        # Update trade list and metrics
        self._display_results(result, bars)

    def _start_main_heartbeat(self) -> None:
        """Arm heartbeat.json on the Tk main loop and the hang watchdog.

        The watchdog thread never exits, kills, or restarts the process.
        It dumps stacks, writes hang.json, and sends a Discord P1 when
        the main thread is hung. The P1 repeats every 10 minutes while
        the hang lasts, and the latch clears only after the heartbeat
        recovers.
        """
        from src.live.main_heartbeat import set_replace_failure_logger, start
        runner = self._live_runner
        if runner is None:
            return

        def _alert(message: str) -> None:
            _log(message)
            if _discord is not None and _discord.enabled:
                # P1 HUNG must survive a full notifier queue. The P2
                # start-failure notice below stays routine.
                _discord.notify(message, priority=True)

        def _p2_start_failed(exc: BaseException) -> None:
            # One-shot deploy failure. Distinct from the rate-limited
            # os.replace line, which goes through _log via the sink below.
            _log(f"[HEARTBEAT] start failed: [{type(exc).__name__}] {exc}")
            if _discord is not None and _discord.enabled:
                try:
                    _discord.notify(
                        f"⚠️ **P2** heartbeat.json could not be started: "
                        f"[{type(exc).__name__}] {exc}. Deploy continues."
                    )
                except Exception as notify_err:
                    _log(f"[HEARTBEAT] P2 notify failed: "
                         f"[{type(notify_err).__name__}] {notify_err}")

        # An unwritable bot dir must not abort deploy after the lock is
        # held and the button already says Stop. The stamps are optional.
        # MainThreadHeartbeatError is re-raised by start() and lands here.
        # A first-write OSError is returned on the writer: log the P2 and
        # still arm the tick so a later tick retries.
        # Stamp failures used to call logger.exception, which never
        # reached this bot log, and every tick failure was logged.
        # The sink is _log. The writer rate-limits the final
        # os.replace failure: the first line, then at most one per 10 min.
        set_replace_failure_logger(_log)
        try:
            writer = start(runner.bot_dir, alert_fn=_alert)
        except Exception as e:
            _p2_start_failed(e)
            return
        err = getattr(writer, "initial_write_error", None)
        if err is not None:
            _p2_start_failed(err)
        self._heartbeat_active = True
        self._arm_heartbeat_tick()

    def _arm_heartbeat_tick(self) -> None:
        from src.live.main_heartbeat import HEARTBEAT_INTERVAL_MS
        self._heartbeat_after_id = self.root.after(
            HEARTBEAT_INTERVAL_MS, self._on_main_heartbeat)

    def _on_main_heartbeat(self) -> None:
        """root.after tick. This is the only periodic writer."""
        from src.live.main_heartbeat import note_heartbeat_failure, tick
        self._heartbeat_after_id = None
        if not getattr(self, "_heartbeat_active", False):
            return
        try:
            self._note_equity_hold_timeout()
            self._publish_link_heartbeat()
            try:
                tick()
            except Exception as e:
                # A final os.replace failure is already in the bot log via
                # the rate-limited sink (hb_logged). Anything else still
                # goes to _log, through the same 10-minute limit.
                if not getattr(e, "hb_logged", False):
                    note_heartbeat_failure(
                        f"[HEARTBEAT] tick failed: [{type(e).__name__}] {e}")
        finally:
            if getattr(self, "_heartbeat_active", False):
                try:
                    self._arm_heartbeat_tick()
                except Exception:
                    pass

    def _stop_main_heartbeat(self) -> None:
        from src.live.main_heartbeat import stop
        self._heartbeat_active = False
        after_id = getattr(self, "_heartbeat_after_id", None)
        if after_id is not None:
            try:
                self.root.after_cancel(after_id)
            except Exception:
                pass
            self._heartbeat_after_id = None
        try:
            stop()
        except Exception as e:
            _log(f"[HEARTBEAT] stop failed: [{type(e).__name__}] {e}")

    def _abort_deploy(self, reason: str) -> None:
        """Stop a deploy/resume that failed before it reached live ticks.

        Owner decision (2026-11-13): stop the bot, leave the position
        alone and send an alert. No stop-close is sent, the sim position
        is not force-closed, and the session is saved open so
        ``--resume`` picks the position up again. Paper is treated the
        same way. The user's own stop still goes through ``_stop_live()``.
        """
        self._stop_live(abort_reason=str(reason or "deploy aborted"))

    def _alert_deploy_abort_keeps_position(self, reason: str) -> str:
        """Log + priority Discord for a deploy abort; returns the text.

        Names the symbol, side, quantity and reason. Best-effort: an
        alert failure must not stop the teardown. The caller shows the
        ``_alert`` popup after teardown so a modal dialog cannot run
        nested Tk callbacks against a half-stopped bot.
        """
        try:
            runner = self._live_runner
            symbol = runner.symbol if runner else "?"
            broker = runner.broker if runner else None
            qty = int(getattr(broker, "position_size", 0) or 0) if broker else 0
            side_obj = getattr(broker, "position_side", None) if broker else None
            side = (side_obj.value if side_obj is not None and qty > 0 else "FLAT")
            mode = self._trading_mode
            real = (mode in ("semi_auto", "auto")
                    and self._trading_guard.real_entry_confirmed)
            book = "real" if real else ("paper" if mode == "paper" else "sim")
            if qty > 0:
                pos = (f"{book} position {side} x{qty} {symbol} "
                       f"NOT closed — manage it manually or --resume")
            else:
                pos = f"{symbol} FLAT x0 (sim); no order sent"
            msg = (f"部署中止 Deploy aborted [{mode}]: {reason}. "
                   f"Bot stopped, no order sent. {pos}.")
        except Exception as e:  # noqa: BLE001
            msg = (f"部署中止 Deploy aborted: {reason}. Bot stopped, no order "
                   f"sent. Position NOT closed (details unavailable: "
                   f"{type(e).__name__}).")
        try:
            _log(f"[DEPLOY ABORT] {msg}")
        except Exception:  # noqa: BLE001 — alert must not break teardown
            pass
        try:
            self._live_log_msg(msg, "exit")
        except Exception:
            pass
        discord = _discord
        if discord is not None and getattr(discord, "enabled", False):
            try:
                discord.notify(f"\U0001F6A8 {msg}", priority=True)
            except Exception as e:  # noqa: BLE001
                try:
                    _log(f"[DEPLOY ABORT] Discord notify failed: "
                         f"[{type(e).__name__}] {e}")
                except Exception:  # noqa: BLE001
                    pass
        return msg

    def _stop_live(self, abort_reason: str | None = None, *,
                   keep_position: bool = False):
        """Stop the live bot and restore UI.

        ``abort_reason`` is set only by ``_abort_deploy``: a deploy or
        resume that failed. Then no stop-close is sent and the position
        is kept (sim and session). A plain call is the user's stop and
        still flattens.

        ``keep_position`` (headless degraded restart, and only when
        ``abort_reason`` is None) also skips the IOC stop-close and the
        plain ``bot_stopped`` alert. The before-restart Discord message
        already went out. The session is saved with the position open.
        """
        self._fill_timeout_restore_marker = None
        keep = bool(keep_position) and abort_reason is None
        self._loss_view = None
        # The grid sweep runs in another process. The worker polls this
        # flag and terminates that child so a GUI stop does not wait
        # out the sweep. The headless STOP file is polled the same way.
        self._evolution_cancel = True
        # Before the rest of teardown. A poll that fires after stop
        # would mark and save whatever runner is current.
        self._cancel_exit_fill_retry()
        self._stop_account_polling()
        if self._live_poll_id:
            self.root.after_cancel(self._live_poll_id)
            self._live_poll_id = None
        if self._reconnect_timer_id:
            self.root.after_cancel(self._reconnect_timer_id)
            self._reconnect_timer_id = None
        self._conn_monitor.reset()

        if self._warmup_timeout_id:
            self.root.after_cancel(self._warmup_timeout_id)
            self._warmup_timeout_id = None
        if self._fill_poll_timer_id:
            self.root.after_cancel(self._fill_poll_timer_id)
            self._fill_poll_timer_id = None
        if self._trading_guard.fill_pending:
            self._live_log_msg(
                f"警告: 停止時有未確認成交 WARNING: {self._fill_poller.action_type} "
                f"fill pending during stop. Check position manually.", "exit")
        # Help-hint (issue #59): if user stops the bot before any live
        # tick arrived, the "歷史報價完成" transition message was never
        # logged and the user may think deploy failed.  Explain what
        # actually happened.
        if (self._live_tick_count > 0 and not self._live_history_done
                and self._live_tick_active):
            self._live_log_msg(
                f"歷史播放未完成 History replay not yet completed "
                f"({self._live_tick_count} history ticks received, 0 live). "
                f"Deploy during market hours (AM 08:45-13:45 / Night 15:00-05:00) "
                f"to see live tick flow.", "status")
        self._live_warmup_mode = False
        self._live_polling = False
        self._live_tick_active = False
        self._tick_watchdog.reset()
        self._live_bar_builder = None
        self._live_tick_symbol = ""
        self._live_tick_com_symbol = ""
        self._live_last_tick_price = 0
        self._live_last_tick_dt = None
        self._live_history_done = False
        self._live_tick_count = 0
        self._live_history_tick_count = 0
        self._live_stale_drops = 0
        self._last_status_poll_wall = 0.0

        # Close live chart before stopping runner
        if self._live_chart and self._live_chart.is_alive:
            self._live_chart.close()
        self._live_chart = None

        abort_msg = ""
        if self._live_runner:
            if abort_reason is not None:
                # Deploy abort: no stop-close, keep the position, alert.
                abort_msg = self._alert_deploy_abort_keeps_position(abort_reason)
            elif keep:
                # Degraded auto-restart: keep the position. No IOC flatten
                # and no "Deploy aborted" alert.
                pass
            # Close real position before stopping if semi-auto has one open.
            # Must happen BEFORE runner.stop() which resets state asynchronously.
            elif (self._trading_mode in ("semi_auto", "auto")
                    and self._trading_guard.real_entry_confirmed
                    and self._live_runner.broker.position_size > 0):
                runner = self._live_runner
                side_val = runner.broker.position_side.value if runner.broker.position_size > 0 else "LONG"
                buy_sell = 1 if side_val == "LONG" else 0  # reverse to close
                order_symbol = resolve_order_symbol(runner.symbol)
                # Issue #61: use the freshest price (tick > 1m > agg) for the
                # stop-close order label/log, not the potentially-stale
                # aggregated bar close. The real order is IOC market ("M") so
                # this price is only a display/log label, but a stale label
                # recreates the same paper-vs-real divergence on the stop path.
                price = self._get_latest_price()[0]
                if price <= 0:
                    price = runner._aggregated_bars[-1].close if runner._aggregated_bars else 0
                order_desc = "賣出 SELL" if buy_sell == 1 else "買進 BUY"
                self._live_log_msg(
                    f"停止平倉 Stop-close: {order_desc} {order_symbol}", "exit")
                self._log_order_decision("REAL_ORDER_AUTO", f"stop_close {order_desc} {order_symbol}")
                # Force semi-auto path for stop-close (no fill gating — bot is stopping)
                saved_mode = self._trading_mode
                self._trading_mode = "semi_auto"
                self._send_real_order(buy_sell, order_symbol, "exit", price, new_close=1,
                                      exit_open_position=True)
                self._trading_mode = saved_mode
            elif (self._trading_mode in ("semi_auto", "auto")
                    and not self._trading_guard.real_entry_confirmed
                    and self._live_runner.broker.position_size > 0):
                # Issue #62 (review): a sim position is open but no real entry
                # was ever confirmed, so the force-close is intentionally
                # skipped. This used to be SILENT — surface it so the user knows
                # the sim position may be a phantom (no matching real position).
                runner = self._live_runner
                side_val = runner.broker.position_side.value
                price = self._get_latest_price()[0]
                if price <= 0:
                    price = runner._aggregated_bars[-1].close if runner._aggregated_bars else 0
                self._live_log_msg(
                    "[STOP] Skipping force-close — real_entry_confirmed=False. "
                    "Position may be phantom.", "exit")
                runner.log_blocked_signal(
                    "FORCE_CLOSE", side_val, price, "NO_REAL_ENTRY_STOP_CLOSE",
                    "real_entry_confirmed=False; sim position open, "
                    "stop-close skipped")

            # Suppress strategy before stop — prevent new entries during shutdown.
            # stop() flushes the aggregator's partial bar and runs _process_aggregated_bar,
            # which would execute the strategy and potentially generate new entries.
            self._live_runner.suppress_strategy = True
            if abort_reason is not None or keep:
                summary = self._live_runner.stop(keep_position=True)
            else:
                summary = self._live_runner.stop()
            real_part = (
                f" (實單 real: {summary['real_trades']} trades, "
                f"P&L={summary['real_pnl']:+,})"
                if summary.get("real_trades") else ""
            )
            self._live_log_msg(
                f"已停止 Stopped: {summary['trades']} trades, "
                f"P&L={summary['pnl']:+,}{real_part}, "
                f"bars={summary['bars_1m']}(1m)/{summary['bars_agg']}(agg)",
                "status",
            )
            _log(f"即時機器人已停止 Live bot stopped: {summary}")
            if _discord and _discord.enabled and not keep:
                _discord.bot_stopped(summary['trades'], summary['pnl'])

            # Run the evolution check NOW, while _live_runner is still set.
            # The daily-report callback is queued via root.after(0) and runs
            # after _live_runner is nulled below, so its evolution hook
            # early-returns on manual stop — without this direct call a
            # Saturday-morning stop would silently skip the weekly check.
            # Safe to double-fire: re-scoring the same trades against a
            # just-written baseline yields delta 0 → no duplicate notify.
            try:
                self._run_evolution_check_after_report()
            except Exception as e:
                _log(f"evolution check on stop failed: [{type(e).__name__}] {e}")

            # Update final results then clear runner so subsequent backtests
            # use _last_bars/_last_result instead of stale live data.
            self._update_live_results()
            self._update_live_status()
            # Drop the heartbeat file on a clean stop so a live GUI that
            # is no longer running a bot is not reported HUNG. A main
            # thread blocked inside the stop-close COM call never reaches
            # here — the watchdog still sees the inflight stamp.
            self._stop_main_heartbeat()
            # After the stop-close: a fill whose net never came is still
            # written (net null) instead of being dropped with the runner.
            self._position_log("flush_all")
            self._position_ledger = None
            self._live_runner = None
            self._regime_manager = None
            self._trading_guard.reset()
            _close_debug_log()

        # Restore UI
        self.btn_deploy.config(text="部署機器人 Deploy Bot", style="Accent.TButton")
        self._update_manual_order_buttons()
        self.chart_tf_combo.config(state=tk.DISABLED)
        self.chart_tf_var.set("Native")
        if self._quote_connected:
            self.btn_api.config(state=tk.NORMAL)
            self.btn_deploy.config(state=tk.NORMAL)
        self.btn_tv.config(state=tk.NORMAL)
        self.btn_update.config(state=tk.NORMAL)  # updates allowed again
        self.symbol_combo.config(state="readonly")
        self.strategy_combo.config(state="readonly")
        self.bot_name_var.set("(未設定 Not set)")
        self.trading_mode_var.set("--")
        self.mode_combo.config(state=tk.DISABLED)
        self.set_status("就緒 Ready")
        if abort_msg:
            try:
                self._alert("部署中止 Deploy Aborted", abort_msg)
            except Exception as e:  # noqa: BLE001
                _log(f"[DEPLOY ABORT] alert failed: [{type(e).__name__}] {e}")


# Event sinks + comtypes connections must outlive the event loop; keep them
# referenced at module level (shared by the GUI main() and the headless CLI).
_com_event_handlers: list = []
_com_released = False
_exit_dump_skip_logged = False
_comtypes_atexit_wrapped = False


def _bind_event_sink(kind: str, com_obj, handler, get_events):
    """Register one sink and log its identity. Never raises."""
    sink = get_events(com_obj, handler)
    try:
        _log(format_event_sink(
            kind, sink, handler, sys.modules[__name__], source=com_obj))
    except Exception as exc:
        _log(f"[CONN] event-sink {kind} log failed: [{type(exc).__name__}] {exc}")
    return sink


def register_com_events() -> None:
    """Attach the SKCOM event handler classes to the COM objects."""
    if not _com_available:
        return
    import comtypes.client
    quote_event = SKQuoteLibEvents()
    reply_event = SKReplyLibEvent()
    order_event = SKOrderLibEvents() if skO is not None else None
    _broker.attach_events(
        _com_event_handlers, quote_event, reply_event, order_event,
        _bind_event_sink, comtypes.client.GetEvents)


def _comtypes_shutdown_fn():
    mod = sys.modules.get("comtypes")
    fn = getattr(mod, "_shutdown", None) if mod is not None else None
    if callable(fn):
        return fn
    try:
        from comtypes._post_coinit.unknwn import _shutdown as fn
    except Exception:
        return None
    return fn if callable(fn) else None


def _attach_comtypes_log_handler() -> None:
    log = logging.getLogger("comtypes")
    if not any(isinstance(h, _AppLogHandler) for h in log.handlers):
        handler = _AppLogHandler()
        handler.setFormatter(logging.Formatter("%(message)s"))
        log.addHandler(handler)
    log.setLevel(logging.DEBUG)


def _arm_exit_traceback_dump() -> None:
    global _exit_dump_skip_logged
    handle = _faulthandler_log
    if handle is None or getattr(handle, "closed", True):
        if not _exit_dump_skip_logged:
            _exit_dump_skip_logged = True
            _safe_log("[HEADLESS] faulthandler exit dump skipped: no open handle")
        return
    try:
        faulthandler.dump_traceback_later(30, exit=False, file=handle)
    except Exception as exc:
        _safe_log(
            f"[HEADLESS] faulthandler exit dump not armed: "
            f"[{type(exc).__name__}] {exc}")


def _arm_comtypes_atexit() -> None:
    global _comtypes_atexit_wrapped
    if _comtypes_atexit_wrapped:
        return
    _comtypes_atexit_wrapped = True
    if "comtypes" not in sys.modules:
        _safe_log("[HEADLESS] comtypes not loaded; "
                  "skip atexit CoUninitialize wrap")
        return
    try:
        _attach_comtypes_log_handler()
    except Exception:
        pass
    original = _comtypes_shutdown_fn()
    if not callable(original):
        _safe_log("[HEADLESS] comtypes _shutdown missing; skip atexit wrap")
        return
    try:
        atexit.unregister(original)
        def _wrapped() -> None:
            _safe_log("atexit begin")
            _arm_exit_traceback_dump()
            try:
                original()
            finally:
                _safe_log("atexit end")
        atexit.register(_wrapped)
    except Exception as exc:
        _safe_log(
            f"[HEADLESS] atexit wrap failed: [{type(exc).__name__}] {exc}")


def arm_process_exit_diagnostics() -> None:
    _arm_exit_traceback_dump()
    _arm_comtypes_atexit()


def release_com_connections() -> None:
    global _com_released, skC, skQ, skR, skO
    if _com_released:
        return
    _com_released = True
    ok = 0
    for obj in list(_com_event_handlers):
        disconnect = getattr(obj, "disconnect", None)
        if not callable(disconnect):
            continue
        try:
            disconnect()
            ok += 1
        except Exception:
            pass
    _com_event_handlers.clear()
    skC = skQ = skR = skO = None
    _safe_log(f"[HEADLESS] COM disconnect ok={ok}")


# Set when this process booted a bot, the GUI, or COM. list/status do not.
_process_booted = False


def _mark_process_booted() -> None:
    """Record a boot on every loaded copy of this module.

    ``python run_backtest.py`` is ``__main__`` and is imported again as
    ``run_backtest`` once headless starts, so one assignment would miss
    the copy that logs the return.
    """
    global _process_booted
    _process_booted = True
    for name in ("run_backtest", "__main__"):
        mod = sys.modules.get(name)
        if mod is not None and hasattr(mod, "_process_booted"):
            mod._process_booted = True


def note_return_from_main() -> None:
    """Log that main is returning. Silent unless this process booted.

    The hang dump is not touched here.
    """
    if not _process_booted:
        return
    _safe_log("[HEADLESS] return from main")


def main():
    # First: COM init and Tk both create (hidden) windows, and DPI
    # awareness can only be set before the process owns any window.
    _mark_process_booted()
    enable_dpi_awareness()
    _init_com()
    register_com_events()

    root = tk.Tk()
    app = BacktestApp(root)
    root.mainloop()
    note_return_from_main()


if __name__ == "__main__":
    # freeze_support() and the spawn / grid-smoke exits already ran at the
    # top of this module, before Tk was imported. Classify again with the
    # same helper: a CLI subcommand goes to run_bot_cli, anything else that
    # is still here is the GUI. Spawn and grid-smoke must not fall through
    # into main() if the top exit was skipped.
    from src.paths import dispatch_entry
    kind, routed = dispatch_entry(sys.argv)
    if kind == "cli":
        # Lazy: the GUI path must not import the CLI driver, and must not
        # call enable_dpi_awareness / _init_com here. HeadlessBotApp owns
        # that init (once) via run_bot_cli → headless_app._boot.
        import run_bot_cli
        _code = run_bot_cli.main(routed)
        # No-op unless _boot or GUI main set the flag, so list/status
        # --json stays valid JSON.
        note_return_from_main()
        sys.exit(_code)
    if kind != "gui":
        raise SystemExit(0)
    main()
