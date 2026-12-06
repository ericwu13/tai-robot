"""#331 portfolio self-restart. Policy stays DegradedRestartPolicy.observe_app."""

from __future__ import annotations

import json
import os
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import pytest

import run_backtest as rb
from scripts.run_portfolio import (
    end_portfolio,
    note_portfolio_restart_live,
    portfolio_replacement_command,
    portfolio_restart_poll,
    portfolio_wait_parent,
)
from src.backtest.broker import OrderSide
from src.live import degraded_restart as dr
from src.live.headless import EXIT_TIMEOUT
from src.live.live_runner import LiveRunner
from src.live.session_store import load_session
from src.market_data.models import Bar
from src.portfolio.coordinator import STATE_FILENAME, PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec
from tests.test_portfolio_coordinator import _AlwaysLong1m

NOW = 1_700_000_000.0
SESSION = "2026-11-19|DAY"


class _Clock:
    def policy(self):
        return dr.DegradedRestartPolicy(
            now=lambda: NOW,
            now_dt=lambda: datetime(2026, 11, 19, 10, 0),
            session_for_fn=lambda _dt: SESSION,
            minutes_left_fn=lambda _symbol=None: 100,
        )


class _Discord:
    enabled = True

    def __init__(self):
        self.started, self.skipped, self.failed, self.recovered = [], [], [], []

    def degraded_restart_starting(self, **kw):
        self.started.append(kw)

    def degraded_restart_skipped(self, **kw):
        self.skipped.append(kw)

    def degraded_restart_failed(self, reason, **kw):
        self.failed.append((reason, kw))

    def degraded_restart_recovered(self, **kw):
        self.recovered.append(kw)


def _coord(tmp_path, sent=None):
    def _exec(intent):
        if sent is not None:
            sent.append(intent)
        return "SEQ"

    runner = LiveRunner(
        strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name="s")
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, enable_regime_overlay=False),
        specs=[SleeveSpec("s", "AlwaysLong1m", execution_mode="real")],
        sleeves={"s": runner},
        state_dir=tmp_path / "state",
        execution_mode="auto",
        net_broker_executor=_exec,
    )
    return coord, runner


def _app(coord, mode="auto"):
    policy = _Clock().policy()
    policy.degraded_open_since = NOW - 300
    return SimpleNamespace(
        _portfolio_book_taken=True,
        _portfolio_stopping=False,
        _link_host=SimpleNamespace(snapshot=lambda: {"degraded": True}),
        _last_fresh_tick_at=0.0,
        _trading_mode=mode,
        _tick_watchdog=SimpleNamespace(order_symbol="TM0000"),
        _restart_policy=policy,
        _pending_restart_cmd=None,
        _portfolio_state_dir=str(coord.state_dir),
        _release_relogin_slot=None,
        _portfolio_coord=coord,
        _live_runner=None,
    )


def _poll(app, coord, **kw):
    return portfolio_restart_poll(
        app, coord, mode=app._trading_mode,
        raw_argv=kw.get("raw", ["--config", "p.yaml", "--mode", app._trading_mode,
                                "--real-ack", "實單"]),
        stop_active=kw.get("stop_active", False),
        stop_flag=kw.get("stop_flag", False),
        stop_file=kw.get("stop_file"),
        frozen=kw.get("frozen", False),
        executable=kw.get("executable", "/usr/bin/python"),
        script=kw.get("script", "/opt/scripts/run_portfolio.py"),
    )


def test_no_relaunch_and_no_order_while_halted_or_pending(tmp_path, monkeypatch):
    sent = []
    coord, _runner = _coord(tmp_path, sent)
    coord.start_all()
    coord.guard.halted = True
    coord.guard.halt_reason = "position_unknown: restored"
    app = _app(coord)
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    assert _poll(app, coord) is None
    assert app._pending_restart_cmd is None
    assert sent == []
    assert discord.skipped and discord.skipped[0]["reason"] == "halted"
    assert not os.path.exists(dr.auto_restart_path(str(coord.state_dir)))
    coord.guard.halted = False
    coord._pending_order = {"seq": "P", "intent": NetOrderIntent(
        symbol="TMF00", current_net_qty=0, target_net_qty=1, delta_qty=1,
        buy_sell="BUY", qty=1, is_risk_reducing=False, price_hint=1,
        reason="bar: entry")}
    assert _poll(app, coord) is None
    assert app._pending_restart_cmd is None and sent == []
    coord.stop_all(keep_position=True)


def test_relaunch_keeps_restored_sleeves_not_blank_ones(tmp_path):
    sent = []
    coord, runner = _coord(tmp_path, sent)
    coord.start_all()
    opened = datetime(2026, 12, 3, 9, 0)
    assert coord.on_1m_bar(
        Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened) is not None
    sent.clear()
    if coord._pending_order is not None:
        coord.note_seq_fill(coord._pending_order["seq"], 41005, now=opened)
    assert coord.current_real_net_qty == 1
    assert runner.broker.position_size == 1
    coord._pending_target_net = 1
    end_portfolio(coord, {"started": True})
    assert sent == []
    session = json.loads(Path(runner._session_path).read_text(encoding="utf-8"))
    assert session["broker"]["position_size"] == 1
    assert session["broker"]["position_side"] == "LONG"
    state = json.loads((tmp_path / "state" / STATE_FILENAME).read_text(encoding="utf-8"))
    assert state["current_real_net_qty"] == 1
    assert state["pending_target_net"] == 1

    child_sent = []
    child, child_runner = _coord(tmp_path, child_sent)
    assert child.start_all(broker_net_qty=1, oi_known=True) == "resumed"
    assert child_runner.broker.position_size == 1
    assert child_runner.broker.position_side == OrderSide.LONG
    nxt = datetime(2026, 12, 3, 9, 1)
    assert child.on_1m_bar(
        Bar("TMF00", nxt, 41005, 41015, 41000, 41010, 40, 60), now=nxt) is None
    assert child_sent == []
    child.stop_all(keep_position=True)


def test_one_relaunch_per_session_and_the_marker_survives(tmp_path, monkeypatch):
    coord, _runner = _coord(tmp_path)
    coord.start_all()
    app = _app(coord)
    monkeypatch.setattr(rb, "_discord", _Discord())
    assert _poll(app, coord) == "restart"
    marker = load_session(dr.auto_restart_path(str(coord.state_dir)))
    assert marker["session_key"] == SESSION and marker["pending_notify"] is True
    cmd = list(app._pending_restart_cmd)
    assert _poll(app, coord) is None
    assert app._pending_restart_cmd == cmd
    end_portfolio(coord, {"started": True})
    assert load_session(dr.auto_restart_path(str(coord.state_dir)))["session_key"] == SESSION


def test_child_waits_for_parent_pid_before_it_can_proceed(tmp_path, monkeypatch):
    seen = {}

    def _wait(pid, timeout_s=0):
        seen["pid"] = pid
        seen["timeout"] = timeout_s
        return False

    note = _Discord()

    def _resolve(bot="", symbol=""):
        rb._discord = note
        return note

    monkeypatch.setattr("src.live.degraded_restart.wait_for_old_pid", _wait)
    monkeypatch.setattr("src.live.headless_app._resolve_discord", _resolve)
    monkeypatch.setattr(rb, "_discord", None)
    code, release = portfolio_wait_parent(
        4242, str(tmp_path / "live" / "TMF00_s"), str(tmp_path / "state"),
        symbol="TMF00")
    assert code == EXIT_TIMEOUT and release is None
    assert seen == {"pid": 4242, "timeout": dr.PID_WAIT_S}
    assert note.failed and note.failed[0][0] == "old process still alive"
    assert note.failed[0][1]["bot"] == "portfolio"
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    live = text[text.find("def _run_live_single_skcom"):text.find("\nHALT_CLEAR_LOG")]
    tail = live[live.find("root.mainloop()"):]
    assert tail.find("end_portfolio(coord, lifecycle)") < tail.find("_teardown(app)")
    assert tail.find("_teardown(app)") < tail.find("spawn_detached")


def test_defer_on_stop_and_session_end_and_semi_auto_never_spawns(tmp_path, monkeypatch):
    coord, _runner = _coord(tmp_path)
    coord.start_all()
    app = _app(coord)
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    assert _poll(app, coord, stop_active=True) is None
    assert app._pending_restart_cmd is None
    # Fast tick has not run yet: the file or the signal is already there.
    stop = tmp_path / "state" / "STOP"
    stop.write_text("stop\n", encoding="utf-8")
    assert _poll(app, coord, stop_active=False, stop_file=stop) is None
    assert app._pending_restart_cmd is None
    stop.unlink()
    assert _poll(app, coord, stop_active=False, stop_flag=True) is None
    assert app._pending_restart_cmd is None
    coord._operator_stop_flatten_sent = True
    assert _poll(app, coord) is None
    coord._operator_stop_flatten_sent = False
    coord._pending_order = {"seq": "S", "intent": SimpleNamespace(reason="session_end: flat")}
    assert _poll(app, coord) is None
    assert app._pending_restart_cmd is None
    assert not os.path.exists(dr.auto_restart_path(str(coord.state_dir)))
    coord._pending_order = None
    app._trading_mode = "semi_auto"
    assert _poll(app, coord) is None
    assert app._pending_restart_cmd is None
    assert discord.skipped and discord.skipped[0]["reason"] == "semi_auto"
    assert _poll(app, coord) is None
    assert sum(n["reason"] == "semi_auto" for n in discord.skipped) == 1
    coord.stop_all(keep_position=True)


def test_child_mismatch_halts_with_no_order(tmp_path):
    sent = []
    coord, runner = _coord(tmp_path, sent)
    coord.start_all()
    coord.current_real_net_qty = 1
    runner.broker.position_size = 1
    runner.broker.position_side = OrderSide.LONG
    coord.persist_state()
    coord.stop_all(keep_position=True)
    child_sent = []
    child, _child_runner = _coord(tmp_path, child_sent)
    assert child.start_all(broker_net_qty=0, oi_known=True) == "halted"
    assert child_sent == []
    child.stop_all(keep_position=True)


def test_replacement_command_source_and_frozen_keep_ack():
    raw = ["--config", "portfolio.yaml", "--mode", "auto", "--real-ack", "實單"]
    source = portfolio_replacement_command(
        raw, mode="auto", old_pid=9, frozen=False,
        executable="/usr/bin/python", script="/opt/scripts/run_portfolio.py")
    frozen = portfolio_replacement_command(
        raw, mode="paper", old_pid=9, frozen=True,
        executable="/opt/tai_backtest.exe", script="/opt/scripts/run_portfolio.py")
    assert source[:2] == ["/usr/bin/python", "/opt/scripts/run_portfolio.py"]
    assert frozen[0] == "/opt/tai_backtest.exe"
    assert not any(part.endswith(".py") for part in frozen)
    for cmd in (source, frozen):
        assert cmd[cmd.index("--config") + 1] == "portfolio.yaml"
        assert cmd[cmd.index("--wait-for-pid") + 1] == "9"
        assert "--allow-unknown-position" not in cmd
        assert "--clear-halt" not in cmd and "--confirm-net" not in cmd
        assert "--resume" not in cmd
    assert source[source.index("--mode") + 1] == "auto"
    assert "實單" in source
    assert frozen[frozen.index("--mode") + 1] == "paper"


def test_ticks_release_the_slot_and_recover_once(tmp_path, monkeypatch):
    coord, _runner = _coord(tmp_path)
    app = _app(coord)
    dr.save_auto_restart(str(coord.state_dir), SESSION)
    released = []
    app._release_relogin_slot = lambda: released.append("slot")
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    note_portfolio_restart_live(app)
    assert released == ["slot"] and app._release_relogin_slot is None
    assert discord.recovered and discord.recovered[0]["session_key"] == SESSION
    assert load_session(dr.auto_restart_path(str(coord.state_dir)))["pending_notify"] is False
    note_portfolio_restart_live(app)
    assert len(discord.recovered) == 1


def test_wait_for_pid_is_hidden(capsys):
    from scripts.run_portfolio import main
    with pytest.raises(SystemExit) as raised:
        main(["--help"])
    assert raised.value.code == 0
    assert "--wait-for-pid" not in capsys.readouterr().out
