# -*- mode: python ; coding: utf-8 -*-
import os
import sys
import importlib

from PyInstaller.utils.hooks import collect_submodules, collect_data_files

# Collect lightweight_charts JS assets
_lwc_pkg = importlib.import_module('lightweight_charts')
_lwc_dir = os.path.dirname(_lwc_pkg.__file__)
_lwc_js = os.path.join(_lwc_dir, 'js')

# `holidays` package resolves country/financial classes lazily via
# importlib.import_module — PyInstaller's static analysis cannot see
# those, so we must force-include every submodule + data file.  Without
# this, holidays.country_holidays("TW", ...) raises
# ModuleNotFoundError in the frozen EXE and the bot silently hangs
# right after warmup (issue #58).
_holidays_submodules = collect_submodules('holidays')
_holidays_datas = collect_data_files('holidays')

# ``strategies/`` is gitignored (private AI strategies). A fresh clone does
# not have the directory, and PyInstaller aborts if a datas source is
# missing. Never point datas at that tree — a developer build would ship
# their private strategies. Stage an empty placeholder instead.
# ``python -m PyInstaller`` puts the cwd on sys.path; the ``pyinstaller``
# entry-point script does not. SPECPATH is the spec file's directory.
sys.path.insert(0, SPECPATH)
from build_release import prepare_capital_sdk_binaries, strategies_datas
_strategies_datas = strategies_datas(SPECPATH)

def _curl_cffi_native_libs():
    """Bundle delvewheel's sibling ``curl_cffi.libs`` (libcurl-impersonate).

    pyinstaller-hooks-contrib has no curl_cffi hook. ``collect_dynamic_libs``
    only searches inside the package, and the Windows wheel's DLL lives in
    ``curl_cffi.libs`` next to it. Linux wheels have no such directory; the
    extension module is collected via the ``curl_cffi`` hiddenimport.
    """
    try:
        import curl_cffi
    except ImportError as exc:
        raise SystemExit(
            "curl_cffi is required to build tai_backtest (pip install -e .)"
        ) from exc
    libs_dir = os.path.normpath(os.path.join(
        os.path.dirname(os.path.abspath(curl_cffi.__file__)),
        os.pardir,
        "curl_cffi.libs",
    ))
    if not os.path.isdir(libs_dir):
        return []
    return [
        (os.path.join(libs_dir, name), "curl_cffi.libs")
        for name in sorted(os.listdir(libs_dir))
        if name.lower().endswith((".dll", ".so", ".dylib"))
    ]


# Broker DLLs. Missing or empty SKCOM.dll / CTSecuritiesATL.dll fails
# the build (exit 1) instead of shipping an empty _internal/libs.
# project_root=SPECPATH resolves a relative TAI_CAPITAL_SDK_DIR against
# the spec directory, matching build_release.py. When that env var is
# unset and the cwd is the spec directory, the glob stays the historical
# relative libs path, so a present SDK bundles the same *.dll files.
# Opt out only with TAI_ALLOW_MISSING_CAPITAL_SDK=1.
dll_binaries = prepare_capital_sdk_binaries(project_root=SPECPATH)
dll_binaries += _curl_cffi_native_libs()

a = Analysis(
    ['run_backtest.py'],
    pathex=[],
    binaries=dll_binaries,
    datas=[
        ('src', 'src'),
        *_strategies_datas,
        ('settings.example.yaml', '.'),
        (_lwc_js, 'lightweight_charts/js'),
        *_holidays_datas,
    ],
    hiddenimports=[
        # GUI / core
        'lightweight_charts', 'pandas', 'yaml', 'tkinter',
        'httpx', 'httpcore', 'h11', 'certifi', 'anyio', 'sniffio',
        # Nasdaq calendar fetch. Lazy import, so analysis will not see it.
        # The Windows libcurl DLL is added to dll_binaries above.
        'curl_cffi',
        # TAIFEX settlement-day detection (3rd Wed early close)
        # Must include ALL submodules — see note above about dynamic import.
        *_holidays_submodules,
        # COM (Capital API) — include submodules PyInstaller's analysis misses.
        # comtypes wheels do not ship comtypes/gen. Force-include the name
        # when a build environment has generated it; the runtime hook
        # creates the package in the writable cache when the import is
        # simply missing.
        'comtypes', 'comtypes.client', 'comtypes.stream',
        'comtypes.client._code_cache', 'comtypes.client._generate',
        'comtypes.gen',
        # TradingView data feed (optional)
        'tvDatafeed', 'websocket', 'websocket._abnf', 'websocket._core',
        'websocket._exceptions', 'websocket._http', 'websocket._logging',
        'websocket._socket', 'websocket._ssl_compat', 'websocket._url',
        'websocket._utils',
        # AI modules
        'src.ai', 'src.ai.chat_client', 'src.ai.prompts',
        'src.ai.code_sandbox', 'src.ai.strategy_store', 'src.ai.pine_exporter',
        # Indicators
        'src.strategy.indicators', 'src.strategy.indicators.ma',
        'src.strategy.indicators.rsi', 'src.strategy.indicators.macd',
        'src.strategy.indicators.bollinger', 'src.strategy.indicators.atr',
        # Strategy examples
        'src.strategy.examples',
        'src.strategy.examples.h4_bollinger_long',
        'src.strategy.examples.h4_bollinger_atr_long',
        'src.strategy.examples.daily_bollinger_long',
        'src.strategy.examples.h4_midline_touch_long',
        'src.strategy.examples.m1_bollinger_atr_long',
        'src.strategy.examples.m1_sma_cross',
        'src.strategy.examples.news_event',
        'src.strategy.examples.ma_crossover',
        'src.strategy.examples.rsi_reversal',
        'src.strategy.examples.bollinger_breakout',
        'src.strategy.examples.news_signal',
        'src.strategy.examples.mtf_macd_bb',
        'src.strategy.examples.range_mean_reversion',
        # Market data
        'src.market_data.data_store', 'src.market_data.bar_builder',
        'src.market_data.models',
        # Backtest
        'src.backtest', 'src.backtest.engine', 'src.backtest.broker',
        'src.backtest.chart', 'src.backtest.data_loader',
        'src.backtest.report', 'src.backtest.metrics', 'src.backtest.strategy',
        'src.backtest.report_view',
        # Live
        'src.live', 'src.live.bar_aggregator', 'src.live.csv_logger',
        'src.live.live_runner', 'src.live.tick_classifier',
        'src.live.regime_switching_runner',
        # News / event framework (deferred import in _deploy_live)
        'src.news', 'src.news.circuit_breaker', 'src.news.event_calendar',
        'src.news.signal_file', 'src.news.regime_vote',
        'src.news.vote_status', 'src.news.fire_scoring',
        'src.regime', 'src.regime.manager', 'src.regime.selector',
        'src.regime.state_machine', 'src.regime.store',
        'src.regime.switch_logic', 'src.regime.config_loader',
        'src.regime.episodes', 'src.regime.replay',
        # Regime gene evolution (deferred import in the evolution pipeline)
        'src.evolution.regime_fitness', 'src.evolution.regime_pipeline',
        # Saturday grid sweep runs in a spawn child of the frozen EXE.
        'src.evolution.grid_process', 'src.evolution.grid_search',
        'src.evolution.grid_smoke',
        # Utils
        'src.utils.time_utils',
        # Self-update
        'src.updater',
        # Tk workbench theme / widgets / labels (Phase 1 UI modernization)
        'src.ui', 'src.ui.theme', 'src.ui.widgets', 'src.ui.raster', 'src.ui.labels',
        # Headless CLI (Option A, #177). Append-only: #194 inserts
        # grid_process/grid_search/grid_smoke next to regime_pipeline,
        # and #195 inserts comtypes.gen next to the other comtypes
        # names plus strategies_datas() in datas. Keep every name from
        # all three; do not duplicate one that already appears above.
        # src.ai.strategy_store is already listed with the AI modules.
        'run_bot_cli',
        'src.paths',
        'src.live.headless',
        'src.live.headless_app',
        'src.live.deploy_request',
        'src.live.session_store',
        # Flywheel Phase 1: account book, execution events, daily scorecard.
        'src.scorecard',
        'src.scorecard.book',
        'src.scorecard.events',
        'src.scorecard.context',
        'src.scorecard.build',
        'src.scorecard.generate',
        'src.scorecard.reconcile',
        'src.scorecard.monthly_netting',
        'src.scorecard.recon_notice',
        'src.scorecard.news_outcome',
    ],
    hookspath=[],
    hooksconfig={},
    runtime_hooks=['runtime_hook_comtypes.py'],
    excludes=[],
    noarchive=False,
    optimize=0,
)
pyz = PYZ(a.pure)

exe = EXE(
    pyz,
    a.scripts,
    [],
    exclude_binaries=True,
    name='tai_backtest',
    debug=False,
    bootloader_ignore_signals=False,
    strip=False,
    upx=True,
    upx_exclude=[],
    console=True,
    disable_windowed_traceback=False,
    argv_emulation=False,
    target_arch=None,
    codesign_identity=None,
    entitlements_file=None,
)

coll = COLLECT(
    exe,
    a.binaries,
    a.datas,
    strip=False,
    upx=True,
    upx_exclude=[],
    name='tai_backtest',
)
