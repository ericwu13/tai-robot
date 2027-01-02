"""Shared test fixtures."""

import functools
import gc
import os
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

# Ensure src is importable
project_root = Path(__file__).resolve().parent.parent
if str(project_root) not in sys.path:
    sys.path.insert(0, str(project_root))

# Asia/Taipei, no DST. Used when TAI_TEST_NOW has no offset.
_TZ_TPE = timezone(timedelta(hours=8))
_REAL_CLOCK_MARKER = "real_clock"


def pytest_configure(config):
    config.addinivalue_line(
        "markers",
        "real_clock: this test needs the real wall clock; "
        "the TAI_TEST_NOW travel fixture leaves it unfrozen",
    )
    _track_tk_roots()


_tk_root_built = False


def _track_tk_roots():
    """Note every ``tk.Tk`` / ``tk.Tcl`` built in this process."""
    try:
        import tkinter as tk
    except ImportError:
        return
    real_init = tk.Tk.__init__

    @functools.wraps(real_init)
    def __init__(self, *args, **kwargs):
        global _tk_root_built
        _tk_root_built = True
        real_init(self, *args, **kwargs)

    tk.Tk.__init__ = __init__


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item, nextitem):
    """After a test that built a Tk root, collect garbage on the main thread.

    A root sits in a reference cycle, so ``destroy()`` does not free it. If
    another thread's garbage collection gets to it first, each image or
    variable stalls that thread for about 1 s and freeing the interpreter
    aborts the process. Not a fixture: pytest holds the fixture values
    (``item.funcargs``) until every teardown is done.
    """
    global _tk_root_built
    result = yield
    if _tk_root_built:
        _tk_root_built = False
        gc.collect()
    return result


def _parse_tai_test_now(raw: str) -> datetime:
    """Parse TAI_TEST_NOW as an aware Asia/Taipei instant.

    Accepts ISO-8601 with offset (``2026-12-31T14:59:00+08:00``) or a
    naive stamp (``2026-12-31 14:59:00`` / ``2026-12-31T14:59:00``),
    which is read as Taipei wall time.
    """
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        stamp = datetime.fromisoformat(text)
    except ValueError as exc:
        raise pytest.UsageError(
            f"TAI_TEST_NOW={raw!r} is not an ISO-8601 datetime"
        ) from exc
    if stamp.tzinfo is None:
        return stamp.replace(tzinfo=_TZ_TPE)
    return stamp.astimezone(_TZ_TPE)


@pytest.fixture(scope="session", autouse=True)
def _tai_test_now_clock():
    """Session clock destination from ``TAI_TEST_NOW``.

    Unset or empty: yield None and leave the real clock alone (today's
    unfrozen run). Set: yield the aware Taipei instant. Travel itself is
    applied per test so ``tick=True`` still starts every test at that
    instant; a suite-long tick from 14:59 would otherwise cross 15:00.
    """
    raw = os.environ.get("TAI_TEST_NOW", "").strip()
    if not raw:
        yield None
        return
    yield _parse_tai_test_now(raw)


@pytest.fixture(autouse=True)
def _tai_test_now_travel(_tai_test_now_clock, request):
    """Start the clock at the session instant and let it tick.

    Tests marked ``real_clock`` keep the real wall clock. Existing tests
    that patch ``datetime`` on a module still win: they replace the name
    the production code looks up, independent of time-machine.
    """
    dest = _tai_test_now_clock
    if dest is None or request.node.get_closest_marker(_REAL_CLOCK_MARKER):
        yield
        return
    try:
        import time_machine
    except ImportError as exc:
        raise pytest.UsageError(
            "TAI_TEST_NOW is set but the time-machine package is not installed"
        ) from exc
    traveller = time_machine.travel(dest, tick=True)
    traveller.start()
    try:
        yield
    finally:
        traveller.stop()


@pytest.fixture(autouse=True)
def _isolate_ai_usage_log(tmp_path, tmp_path_factory, monkeypatch):
    """Redirect writers that would otherwise touch the repo ``data/`` tree.

    The AI usage CSV, the host grid slot (``data/evo_grid.slot``) and the
    TAIFEX margin cache all land in a per-test temp directory. Tests that
    pass their own slot path still do, because that argument wins over the
    env var.
    """
    monkeypatch.setenv("TAI_AI_USAGE_LOG", str(tmp_path / "ai_usage.csv"))
    slot_dir = tmp_path_factory.mktemp("evo_grid_slot")
    monkeypatch.setenv("TAI_EVO_GRID_SLOT", str(slot_dir / "evo_grid.slot"))
    # TAIFEX margin cache (src/live/margin_table.py) stays off data/ too.
    monkeypatch.setenv("TAI_MARGIN_CACHE", str(tmp_path / "taifex_margin.json"))
    # Futures balance snapshot (src/live/account_balance.py) stays off data/.
    monkeypatch.setenv("TAI_ACCOUNT_BALANCE", str(tmp_path / "account_balance.json"))
    # Reset the one-time stderr notice so each test starts from a clean state.
    from src.ai import chat_client as _cc
    monkeypatch.setattr(_cc, "_usage_log_notified", False)

from src.config.settings import AppConfig, RiskConfig, TradingConfig, StrategyConfig
from src.execution.position_tracker import PositionTracker
from src.gateway.event_bus import EventBus
from src.market_data.data_store import DataStore
from src.risk.manager import RiskManager


@pytest.fixture
def event_bus():
    return EventBus()


@pytest.fixture
def data_store():
    return DataStore(max_bars=1000)


@pytest.fixture
def position_tracker():
    return PositionTracker()


@pytest.fixture
def default_config():
    return AppConfig(
        trading=TradingConfig(mode="paper", symbol="TXFD0", default_qty=1),
        risk=RiskConfig(max_position=2, max_daily_loss=20000, order_rate_limit=100),
        strategy=StrategyConfig(name="ma_crossover", params={"fast_period": 5, "slow_period": 20}),
    )


@pytest.fixture
def risk_manager(default_config, position_tracker):
    return RiskManager(default_config.risk, position_tracker)
