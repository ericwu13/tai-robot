"""Portfolio pre-start OpenInterest wait must pump COM.

The per-bot headless wait keeps sleeping. Only the portfolio pre-start
path, including the respawn child that re-enters ``run_portfolio.main``,
calls ``PumpEvents`` while it waits.
"""

from __future__ import annotations

import inspect
import os
import signal
import sys
import time
import types
from pathlib import Path

import pytest

import run_backtest as rb
from scripts.run_portfolio import (
    query_portfolio_open_interest,
    start_auto_after_book,
)
from src.live import account_monitor as am

_PUMP_AFTER = 3


class _Clock:
    """``time.time`` stays real; only the 0.1s OI poll is instant."""

    def __init__(self) -> None:
        self.sleeps: list[float] = []
        self._real_time = time.time
        self._real_sleep = time.sleep
        self._base: float | None = None
        self._off = 0.0

    def now(self) -> float:
        if self._base is None:
            self._base = self._real_time()
        return self._base + self._off

    def sleep(self, seconds: float) -> None:
        if abs(float(seconds) - 0.1) < 1e-9:
            self.sleeps.append(float(seconds))
            self._off += float(seconds)
            return
        self._real_sleep(seconds)

    def install(self, monkeypatch) -> None:
        monkeypatch.setattr(time, "time", self.now)
        monkeypatch.setattr(time, "sleep", self.sleep)


class _Var:
    def __init__(self, value: str = "user") -> None:
        self.value = value

    def get(self) -> str:
        return self.value

    def set(self, value: str) -> None:
        self.value = value


class _Root:
    def __init__(self) -> None:
        self.calls: list[tuple] = []
        self._fns: list = []
        self._quit = False

    def after(self, ms, fn=None, *args):
        self.calls.append((ms, fn))
        if fn is not None:
            self._fns.append(fn)
        return f"after{len(self.calls)}"

    def after_cancel(self, *_args) -> None:
        return None

    def mainloop(self) -> None:
        steps = 0
        while self._fns and not self._quit and steps < 8:
            fn = self._fns.pop(0)
            steps += 1
            fn()

    def quit(self) -> None:
        self._quit = True

    def destroy(self) -> None:
        self._quit = True


class _Monitor:
    def __init__(self) -> None:
        self.oi_snapshot_received = False
        self.oi_query_generation = 0
        self.pumps = 0

    def begin_oi_query(self) -> int:
        self.oi_query_generation += 1
        self.oi_snapshot_received = False
        return self.oi_query_generation

    def get_signed_position(self, *_args, **_kwargs) -> int:
        return 0


class _Broker:
    def __init__(self, codes: list[int] | None = None) -> None:
        self._codes = None if codes is None else list(codes)
        self.oi = 0
        self.oi_codes: list[int] = []
        self.rights = 0

    def get_open_interest(self, *_args):
        self.oi += 1
        code = 0 if self._codes is None else self._codes.pop(0)
        self.oi_codes.append(int(code))
        return code

    def get_future_rights(self, *_args):
        self.rights += 1
        return 0


class _PreStartApp:
    def __init__(self, monitor: _Monitor, *, bind_wait: bool = True) -> None:
        self._account_monitor = monitor
        self._futures_account = "F000001"
        self.login_user_var = _Var("user")
        self.root = _Root()
        self._portfolio_reconcile = False
        if bind_wait:
            self._wait_oi_snapshot_blocking = (
                rb.BacktestApp._wait_oi_snapshot_blocking.__get__(self)
            )

    def _process_ui_queue(self) -> None:
        return None

    def _start_account_polling(self) -> None:
        return None


def _wire_broker(monkeypatch, codes: list[int] | None = None) -> _Broker:
    broker = _Broker(codes)
    monkeypatch.setattr(rb, "_broker", broker)
    monkeypatch.setattr(rb, "_log", lambda msg: None)
    monkeypatch.setattr(am, "_last_oi_query_mono", None)
    return broker


def _install_pump(monkeypatch, box: dict) -> None:
    client = types.ModuleType("comtypes.client")

    def PumpEvents(timeout):
        if timeout != 0.1:
            raise AssertionError(timeout)
        mon = box["mon"]
        mon.pumps += 1
        if mon.pumps >= _PUMP_AFTER:
            mon.oi_snapshot_received = True

    client.PumpEvents = PumpEvents
    pkg = types.ModuleType("comtypes")
    pkg.client = client
    monkeypatch.setitem(sys.modules, "comtypes", pkg)
    monkeypatch.setitem(sys.modules, "comtypes.client", client)


def _slept_one_window(clock: _Clock, start: int) -> None:
    slept = clock.sleeps[start:]
    assert slept
    assert all(abs(item - 0.1) < 1e-9 for item in slept)
    assert sum(slept) == pytest.approx(rb.OI_SNAPSHOT_TIMEOUT_S, abs=0.11)


def test_portfolio_pre_start_pumps_until_the_snapshot_and_start_proceeds(monkeypatch):
    """The book flips only inside PumpEvents, after N calls.

    A wait that only sleeps never sees it and auto start is refused.
    """
    assert rb.OI_SNAPSHOT_TIMEOUT_S == 15.0
    box: dict = {}
    _install_pump(monkeypatch, box)
    clock = _Clock()
    clock.install(monkeypatch)
    broker = _wire_broker(monkeypatch)

    monitor = _Monitor()
    box["mon"] = monitor
    app = _PreStartApp(monitor)
    assert query_portfolio_open_interest(app) == ""
    assert monitor.oi_snapshot_received is True
    assert monitor.pumps == _PUMP_AFTER
    assert broker.oi == 1 and broker.rights == 1
    assert clock.sleeps == []

    monitor2 = _Monitor()
    box["mon"] = monitor2
    app2 = _PreStartApp(monitor2)
    started: list[int] = []
    start_auto_after_book(app2, "TMF00", refuse=pytest.fail, start=started.append)
    assert started == [0]
    assert monitor2.oi_snapshot_received is True
    assert monitor2.pumps == _PUMP_AFTER
    assert app2._portfolio_reconcile is True


def test_live_1019_retry_snapshot_arrives_only_through_the_pump(monkeypatch):
    """The live boots: 1019, one 5s gap, retry 0, snapshot only from the pump.

    The gap is ``_oi_sleep`` (patched, not a wall-clock wait). The timeout
    stays 15s. The snapshot is still false through both queries and the
    rights call; only ``PumpEvents`` sets it.
    """
    assert rb.OI_SNAPSHOT_TIMEOUT_S == 15.0
    clock = _Clock()
    clock.install(monkeypatch)
    box: dict = {}
    _install_pump(monkeypatch, box)

    def _case(codes: list[int]):
        gaps: list[float] = []
        monitor = _Monitor()

        def _gap(seconds: float) -> None:
            assert monitor.oi_snapshot_received is False
            assert monitor.pumps == 0
            gaps.append(float(seconds))

        monkeypatch.setattr(am, "_oi_sleep", _gap)
        broker = _wire_broker(monkeypatch, codes=list(codes))
        real_oi = broker.get_open_interest
        real_rights = broker.get_future_rights

        def get_open_interest(*args):
            assert monitor.oi_snapshot_received is False
            assert monitor.pumps == 0
            return real_oi(*args)

        def get_future_rights(*args):
            assert broker.oi_codes == [1019, 0]
            assert monitor.oi_snapshot_received is False
            assert monitor.pumps == 0
            return real_rights(*args)

        broker.get_open_interest = get_open_interest
        broker.get_future_rights = get_future_rights
        box["mon"] = monitor
        return _PreStartApp(monitor), broker, gaps, monitor

    def _under_15s(before_off: float, before_sleeps: int) -> None:
        # The 5s gap is patched and does not move this clock. The wait
        # itself must return before OI_SNAPSHOT_TIMEOUT_S, on the pump
        # path, so it never spends the 15s sleep window.
        assert clock._off - before_off < rb.OI_SNAPSHOT_TIMEOUT_S
        assert clock.sleeps[before_sleeps:] == []

    off = clock._off
    slept = len(clock.sleeps)
    app, broker, gaps, monitor = _case([1019, 0])
    assert query_portfolio_open_interest(app) == ""
    _under_15s(off, slept)
    assert gaps == [am.OI_QUERY_MIN_INTERVAL_S]
    assert broker.oi_codes == [1019, 0]
    assert broker.oi == 2 and broker.rights == 1
    assert monitor.pumps == _PUMP_AFTER
    assert monitor.oi_snapshot_received is True

    off = clock._off
    slept = len(clock.sleeps)
    app2, broker2, gaps2, monitor2 = _case([1019, 0])
    started: list[int] = []
    start_auto_after_book(app2, "TMF00", refuse=pytest.fail, start=started.append)
    _under_15s(off, slept)
    assert started == [0]
    assert gaps2 == [am.OI_QUERY_MIN_INTERVAL_S]
    assert broker2.oi_codes == [1019, 0]
    assert monitor2.pumps == _PUMP_AFTER
    assert monitor2.oi_snapshot_received is True
    assert app2._portfolio_reconcile is True


def test_per_bot_wait_does_not_pump_and_sleeps_each_pass(monkeypatch):
    """``pump=None`` is the headless per-bot call: sleep 0.1, never PumpEvents."""
    sig = inspect.signature(rb.BacktestApp._wait_oi_snapshot_blocking)
    param = sig.parameters["pump"]
    assert param.kind is inspect.Parameter.KEYWORD_ONLY
    assert param.default is None
    assert rb.OI_SNAPSHOT_TIMEOUT_S == 15.0

    hits: list[float] = []
    client = types.ModuleType("comtypes.client")

    def PumpEvents(timeout):
        hits.append(float(timeout))

    client.PumpEvents = PumpEvents
    pkg = types.ModuleType("comtypes")
    pkg.client = client
    monkeypatch.setitem(sys.modules, "comtypes", pkg)
    monkeypatch.setitem(sys.modules, "comtypes.client", client)

    clock = _Clock()
    clock.install(monkeypatch)
    monitor = _Monitor()
    app = _PreStartApp(monitor)

    rb.BacktestApp._wait_oi_snapshot_blocking(app)
    _slept_one_window(clock, 0)
    assert hits == []
    assert monitor.oi_snapshot_received is False

    mark = len(clock.sleeps)
    rb.BacktestApp._wait_oi_snapshot_blocking(app, pump=None)
    _slept_one_window(clock, mark)
    assert hits == []
    assert monitor.oi_snapshot_received is False

    with pytest.raises(TypeError):
        rb.BacktestApp._wait_oi_snapshot_blocking(app, lambda: None)


def test_pump_falls_back_to_sleep_when_comtypes_import_fails(monkeypatch):
    """A missing comtypes is the off-Windows case: sleep, and do not raise."""
    monkeypatch.setitem(sys.modules, "comtypes", None)
    monkeypatch.setitem(sys.modules, "comtypes.client", None)
    captured: list = []
    original = rb.BacktestApp._wait_oi_snapshot_blocking

    def _spy(self, *, pump=None):
        captured.append(pump)
        if pump is None:
            return original(self)
        return original(self, pump=pump)

    monkeypatch.setattr(rb.BacktestApp, "_wait_oi_snapshot_blocking", _spy)
    clock = _Clock()
    clock.install(monkeypatch)
    _wire_broker(monkeypatch)
    app = _PreStartApp(_Monitor(), bind_wait=False)
    app._wait_oi_snapshot_blocking = _spy.__get__(app)
    refused: list[str] = []
    start_auto_after_book(app, "TMF00", refuse=refused.append, start=pytest.fail)
    assert captured and captured[0] is not None
    assert refused and "not received" in refused[0]
    _slept_one_window(clock, 0)
    before = len(clock.sleeps)
    captured[0]()
    assert clock.sleeps[before:] == [0.1]


class _Coord:
    def __init__(self, state_dir: Path) -> None:
        self.state_dir = state_dir
        self.execution_mode = "auto"
        self.sleeves: dict = {}
        self.guard = types.SimpleNamespace(
            fill_pending=False, halted=False, paused=False, daily_loss_limit=0,
        )
        self._pending_order = None
        self.current_real_net_qty = 0

    def on(self, *_args, **_kwargs) -> None:
        return None

    def reload_saved_bars(self) -> int:
        return 0

    def start_all(self, **_kwargs) -> str:
        return ""

    def stop_all(self, **_kwargs) -> None:
        return None

    def on_streaming_poll(self) -> None:
        return None

    def on_regime_poll(self) -> None:
        return None

    def set_suppress_strategy(self, *_args) -> None:
        return None


class _ChildApp:
    def __init__(self) -> None:
        self.root = _Root()
        self._settings = {"user_id": "U1", "password": "secret"}
        self.login_user_var = _Var("")
        self.login_pass_var = _Var("")
        self.login_status_var = _Var("")
        self._logged_in = False
        self._quote_connected = False
        self._futures_account = ""
        self._account_monitor = _Monitor()
        self._live_tick_active = False
        self._portfolio_stopping = False
        self._wait_oi_snapshot_blocking = (
            rb.BacktestApp._wait_oi_snapshot_blocking.__get__(self)
        )

    def _do_login(self, _user, _password) -> None:
        self._logged_in = True
        self._quote_connected = True
        self._futures_account = "F000001"

    def _process_ui_queue(self) -> None:
        return None

    def send_portfolio_net_order(self, _intent):
        return None

    def subscribe_portfolio_ticks(self) -> bool:
        return True

    def _apply_link_gate(self) -> None:
        return None

    def _publish_link_heartbeat(self) -> None:
        return None

    def _check_tick_watchdog(self) -> None:
        return None

    def _start_account_polling(self) -> None:
        return None

    def _shutdown_link(self) -> None:
        return None


def test_respawn_child_main_reaches_the_same_pre_start_pump(monkeypatch, tmp_path):
    """``portfolio_restart_command`` argv enters ``run_portfolio.main``.

    That main's auto start is the same pre-start wait, so the child pumps
    with no extra wrapper.
    """
    import scripts.run_portfolio as rp
    from src.live.live_runner import LiveRunner
    from src.portfolio.restart import portfolio_restart_command

    dead = 2_000_000_000
    assert LiveRunner._pid_alive(dead) is False
    state = tmp_path / "state"
    live = tmp_path / "live"
    cfg = tmp_path / "portfolio.yaml"
    cfg.write_text(
        "portfolio:\n"
        "  symbol: TMF00\n"
        f"  log_dir: \"{live.as_posix()}\"\n"
        f"  state_dir: \"{state.as_posix()}\"\n"
        "sleeves:\n"
        "  - id: s1\n"
        "    strategy: AlwaysLong1m\n"
        "    mode: real\n",
        encoding="utf-8",
    )
    cmd = portfolio_restart_command(
        ["--config", str(cfg), "--mode", "auto", "--real-ack", "實單"],
        mode="auto", old_pid=dead,
    )
    assert os.path.samefile(cmd[1], rp.__file__)
    argv = cmd[2:]
    assert "--wait-for-pid" in argv and "--relogin-stagger" in argv
    assert argv[argv.index("--mode") + 1] == "auto"

    box: dict = {"n": 0}
    _install_pump(monkeypatch, box)
    real_pump = sys.modules["comtypes.client"].PumpEvents

    def PumpEvents(timeout):
        box["n"] += 1
        real_pump(timeout)

    sys.modules["comtypes.client"].PumpEvents = PumpEvents
    clock = _Clock()
    clock.install(monkeypatch)
    _wire_broker(monkeypatch)
    logs: list[str] = []
    monkeypatch.setattr(rb, "_log", lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(rb, "_safe_log", lambda msg: logs.append(str(msg)))
    monkeypatch.setattr(rb, "_log_debug", lambda msg: None)
    monkeypatch.setattr(signal, "signal", lambda *_a, **_k: None)
    monkeypatch.setenv("TAI_USER_ID", "U1")
    monkeypatch.setenv("TAI_PASSWORD", "secret")
    monkeypatch.setattr(rp, "arm_portfolio_debug_log", lambda _state: None)
    monkeypatch.setattr(
        "src.portfolio.restart.maybe_portfolio_degraded_restart",
        lambda *_a, **_k: None,
    )
    discord = types.SimpleNamespace(
        enabled=True, notify=lambda *_a, **_k: None, flush=lambda **_k: True,
    )

    def _open(_symbol):
        rb._discord = discord
        return discord

    monkeypatch.setattr(rp, "open_portfolio_discord", _open)
    monkeypatch.setattr(
        rp, "build_coordinator_from_config",
        lambda *_a, **_k: _Coord(state),
    )

    def _boot(policy, need_com, app_cls=None):
        assert need_com is True
        assert app_cls is not None and app_cls.__name__ == "_PortfolioSkcomApp"
        app = _ChildApp()
        box["mon"] = app._account_monitor
        box["app"] = app
        return app, 0

    monkeypatch.setattr("src.live.headless_app._boot", _boot)
    code = rp.main(argv)
    assert code == 0, "\n".join(logs)
    assert box["n"] == _PUMP_AFTER
    assert box["mon"].oi_snapshot_received is True
    assert box["app"]._portfolio_reconcile is True
    assert clock.sleeps == []
