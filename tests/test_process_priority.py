"""Process priority for the live portfolio, its replacement, and the dashboard.

Issue #459: Task Scheduler starts TaiRobot tasks below normal, so normal
priority work on a 4-core host starved the quote pump. Option A sets the
portfolio to above normal, detached children and the dashboard to normal,
and does nothing off Windows.
"""

import builtins
import logging
import os
import subprocess
import sys
import types

import pytest

import scripts.run_portfolio as rp
from scripts.dashboard import server
from scripts.dashboard.control import REAL_ACK
from src.live import headless as hl


class _Assignable:
    """A callable that accepts the argtypes/restype writes ctypes uses."""

    def __init__(self, fn):
        self._fn = fn
        self.argtypes = None
        self.restype = None

    def __call__(self, *args, **kwargs):
        return self._fn(*args, **kwargs)


def _install_fake_ctypes(monkeypatch, *, ret=1, raise_windll=False):
    calls = {}
    mod = types.ModuleType("ctypes")
    mod.c_void_p = type("c_void_p", (), {})
    mod.c_uint32 = type("c_uint32", (), {})
    mod.c_int = type("c_int", (), {})

    class _Kernel:
        def __init__(self):
            self.SetPriorityClass = _Assignable(self._set)
            self.GetCurrentProcess = _Assignable(lambda: 0xBEEF)

        def _set(self, handle, priority):
            calls["handle"] = handle
            calls["priority"] = priority
            calls["argtypes"] = tuple(self.SetPriorityClass.argtypes)
            calls["restype"] = self.SetPriorityClass.restype
            calls["get_restype"] = self.GetCurrentProcess.restype
            return ret

    def WinDLL(name, use_last_error=False):
        calls["dll"] = (name, use_last_error)
        if raise_windll:
            raise OSError("kernel32 unavailable")
        return _Kernel()

    mod.WinDLL = WinDLL
    monkeypatch.setitem(sys.modules, "ctypes", mod)
    calls["types"] = (mod.c_void_p, mod.c_uint32, mod.c_int)
    return calls


def test_set_process_priority_class_is_a_noop_off_windows(monkeypatch):
    monkeypatch.setattr(os, "name", "posix")
    seen = []
    real_import = builtins.__import__

    def tracking(name, globals=None, locals=None, fromlist=(), level=0):
        if name == "ctypes" or (isinstance(name, str) and name.startswith("ctypes.")):
            seen.append(name)
        return real_import(name, globals, locals, fromlist, level)

    monkeypatch.setattr(builtins, "__import__", tracking)
    assert hl.set_process_priority_class(hl.NORMAL_PRIORITY_CLASS) is None
    assert seen == []


def test_set_process_priority_class_passes_the_class_on_windows(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    calls = _install_fake_ctypes(monkeypatch, ret=1)
    assert hl.set_process_priority_class(0x8000) is True
    assert calls["dll"] == ("kernel32", True)
    assert calls["handle"] == 0xBEEF
    assert calls["priority"] == 0x8000
    c_void_p, c_uint32, c_int = calls["types"]
    assert calls["argtypes"] == (c_void_p, c_uint32)
    assert calls["restype"] is c_int
    assert calls["get_restype"] is c_void_p


def test_set_process_priority_class_false_when_set_returns_zero(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    _install_fake_ctypes(monkeypatch, ret=0)
    assert hl.set_process_priority_class(hl.NORMAL_PRIORITY_CLASS) is False


def test_set_process_priority_class_false_when_windll_raises(monkeypatch):
    monkeypatch.setattr(os, "name", "nt")
    _install_fake_ctypes(monkeypatch, raise_windll=True)
    assert hl.set_process_priority_class(hl.ABOVE_NORMAL_PRIORITY_CLASS) is False


def _popen_capture(monkeypatch):
    captured = {}

    class _Popen:
        def __init__(self, cmd, **kwargs):
            captured["cmd"] = cmd
            captured["kwargs"] = kwargs

        def poll(self):
            return 0

    monkeypatch.setattr(subprocess, "Popen", _Popen)
    return captured


def test_spawn_detached_windows_sets_normal_priority(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "name", "nt")
    detached = 0x00000008
    new_group = 0x00000200
    monkeypatch.setattr(subprocess, "DETACHED_PROCESS", detached, raising=False)
    monkeypatch.setattr(subprocess, "CREATE_NEW_PROCESS_GROUP", new_group, raising=False)
    captured = _popen_capture(monkeypatch)
    hl.spawn_detached(["tai_backtest.exe", "deploy"], str(tmp_path / "out.log"))
    kwargs = captured["kwargs"]
    assert kwargs["creationflags"] == detached | new_group | 0x20
    assert kwargs["creationflags"] == (
        detached | new_group | hl.NORMAL_PRIORITY_CLASS)
    assert "start_new_session" not in kwargs


def test_spawn_detached_non_windows_starts_a_new_session(monkeypatch, tmp_path):
    monkeypatch.setattr(os, "name", "posix")
    captured = _popen_capture(monkeypatch)
    hl.spawn_detached(["python", "run_bot_cli.py"], str(tmp_path / "out.log"))
    kwargs = captured["kwargs"]
    assert kwargs["start_new_session"] is True
    assert "creationflags" not in kwargs


def test_paper_and_auto_set_above_normal_once(monkeypatch, caplog):
    calls = []

    def fake_set(priority):
        calls.append(priority)
        return True

    live = []

    def fake_live(config, mode, **kwargs):
        live.append((config, mode))
        return 0

    monkeypatch.setattr(rp, "set_process_priority_class", fake_set)
    monkeypatch.setattr(rp, "_run_live_single_skcom", fake_live)

    with caplog.at_level(logging.WARNING, logger="tai_robot.run_portfolio"):
        assert rp.main(["--config", "portfolio.yaml", "--mode", "paper"]) == 0
    assert calls == [0x8000]
    assert calls == [rp.ABOVE_NORMAL_PRIORITY_CLASS]
    assert live == [("portfolio.yaml", "paper")]
    assert "could not set ABOVE_NORMAL priority" not in caplog.text

    calls.clear()
    live.clear()
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="tai_robot.run_portfolio"):
        assert rp.main([
            "--config", "portfolio.yaml", "--mode", "auto", "--real-ack", REAL_ACK,
        ]) == 0
    assert calls == [0x8000]
    assert live == [("portfolio.yaml", "auto")]
    assert "could not set ABOVE_NORMAL priority" not in caplog.text


def test_offline_modes_do_not_set_priority(monkeypatch, tmp_path, capsys):
    calls = []
    monkeypatch.setattr(
        rp, "set_process_priority_class", lambda priority: calls.append(priority) or True)
    monkeypatch.setattr(rp, "run_replay", lambda *_a, **_k: {"ok": True})
    monkeypatch.setattr(rp, "clear_portfolio_halt", lambda *_a, **_k: (0, "cleared"))
    state = tmp_path / "state"
    state.mkdir()
    (state / "portfolio_state.json").write_text("{}", encoding="utf-8")
    monkeypatch.setattr(
        rp, "load_portfolio_config",
        lambda *_a, **_k: ({}, [], {}, {"state_dir": str(state)}),
    )

    assert rp.main([
        "--config", "c.yaml", "--mode", "replay", "--replay-csv", "bars.csv",
    ]) == 0
    assert rp.main(["--config", "c.yaml", "--status"]) == 0
    assert rp.main(["--config", "c.yaml", "--clear-halt", "--confirm-net", "0"]) == 0
    assert rp.main(["--config", "c.yaml", "--mode", "auto"]) == 2
    assert calls == []
    err = capsys.readouterr().err
    assert "實單" in err


def test_priority_failure_warns_and_still_starts_live(monkeypatch, caplog):
    order = []

    def fake_set(priority):
        order.append(("set", priority))
        return False

    def fake_live(config, mode, **kwargs):
        order.append(("live", config, mode))
        return 7

    monkeypatch.setattr(rp, "set_process_priority_class", fake_set)
    monkeypatch.setattr(rp, "_run_live_single_skcom", fake_live)
    with caplog.at_level(logging.WARNING, logger="tai_robot.run_portfolio"):
        assert rp.main(["--config", "c.yaml", "--mode", "paper"]) == 7
    assert order == [("set", 0x8000), ("live", "c.yaml", "paper")]
    assert "[PORTFOLIO] could not set ABOVE_NORMAL priority; continuing" in caplog.text


def test_non_windows_portfolio_does_not_warn(monkeypatch, caplog):
    """None from the real helper must not be treated as a failure."""
    monkeypatch.setattr(os, "name", "posix")
    live = []
    monkeypatch.setattr(
        rp, "_run_live_single_skcom",
        lambda config, mode, **kwargs: live.append((config, mode)) or 0,
    )
    with caplog.at_level(logging.WARNING, logger="tai_robot.run_portfolio"):
        assert rp.main(["--config", "c.yaml", "--mode", "paper"]) == 0
    assert live == [("c.yaml", "paper")]
    assert "could not set ABOVE_NORMAL priority" not in caplog.text


def _bind_fails(*_args, **_kwargs):
    raise OSError("stop")


def test_dashboard_main_sets_normal_priority(monkeypatch, tmp_path, capsys):
    calls = []

    def fake_set(priority):
        calls.append(priority)
        return True

    monkeypatch.setattr(server, "set_process_priority_class", fake_set)
    monkeypatch.setattr(server, "bind_servers", _bind_fails)
    assert server.main(["--base-dir", str(tmp_path)]) == 3
    assert calls == [0x20]
    assert calls == [server.NORMAL_PRIORITY_CLASS]
    assert "could not set NORMAL priority" not in capsys.readouterr().err


def test_dashboard_priority_failure_warns_and_keeps_the_exit_code(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(server, "set_process_priority_class", lambda _priority: False)
    monkeypatch.setattr(server, "bind_servers", _bind_fails)
    assert server.main(["--base-dir", str(tmp_path)]) == 3
    err = capsys.readouterr().err
    assert "dashboard: could not set NORMAL priority; continuing\n" in err
    assert "cannot listen" in err


def test_dashboard_non_windows_does_not_warn(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(server, "bind_servers", _bind_fails)
    assert server.main(["--base-dir", str(tmp_path)]) == 3
    assert "could not set NORMAL priority" not in capsys.readouterr().err
