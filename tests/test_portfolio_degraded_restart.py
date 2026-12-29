"""Portfolio self-restart. Same policy as a headless bot, plus the coordinator."""

from __future__ import annotations

import json
import os
import sys
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace

import run_backtest as rb
from scripts.run_portfolio import end_portfolio
from src.live import degraded_restart as dr
from src.live.headless import EXIT_OK, EXIT_TIMEOUT
from src.live.live_runner import LiveRunner
from src.live.session_store import load_session
from src.live.trading_guard import TradingGuard, trading_day_key
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import PortfolioRiskConfig, SleeveSpec
from src.portfolio.restart import (
    maybe_portfolio_degraded_restart,
    maybe_portfolio_operator_restart,
    observe_portfolio,
    on_portfolio_ticks_live,
    portfolio_restart_command,
    spawn_portfolio_replacement,
    wait_portfolio_predecessor,
)
from tests.test_portfolio_coordinator import _AlwaysLong1m

NOW = 1_700_000_000.0
SESSION = "2026-11-19|DAY"


class _Clock:
    def __init__(self):
        self.now = NOW
        self.mins = 100

    def policy(self):
        return dr.DegradedRestartPolicy(
            now=lambda: self.now,
            now_dt=lambda: datetime(2026, 11, 19, 10, 0),
            session_for_fn=lambda _dt: SESSION,
            minutes_left_fn=lambda _symbol=None: self.mins,
        )


class _Discord:
    enabled = True

    def __init__(self):
        self.started = []
        self.skipped = []
        self.recovered = []

    def degraded_restart_starting(self, **kwargs):
        self.started.append(kwargs)

    def degraded_restart_skipped(self, **kwargs):
        self.skipped.append(kwargs)

    def degraded_restart_recovered(self, **kwargs):
        self.recovered.append(kwargs)


def _app(mode="paper"):
    return SimpleNamespace(
        _portfolio_book_taken=True,
        _portfolio_stopping=False,
        _link_host=SimpleNamespace(snapshot=lambda: {"degraded": True}),
        _last_fresh_tick_at=0.0,
        _trading_mode=mode,
        _trading_guard=TradingGuard(),
        _fill_poller=None,
        _exit_fill_retry_ctx=None,
        _tick_watchdog=SimpleNamespace(order_symbol="TM0000"),
        _restart_policy=None,
        _pending_restart_cmd=None,
        _portfolio_state_dir="",
        _release_relogin_slot=None,
        _portfolio_coord=None,
    )


def _coord(tmp_path, executor=None):
    runner = LiveRunner(
        strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name="s",
    )
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, enable_regime_overlay=False,
        ),
        specs=[SleeveSpec("s", "AlwaysLong1m", execution_mode="real")],
        sleeves={"s": runner},
        state_dir=tmp_path / "state",
        execution_mode="auto" if executor else "paper",
        net_broker_executor=executor,
    )
    return coord, runner


def _arm(policy):
    policy.degraded_open_since = NOW - 300


def test_policy_gates_pending_halted_and_one_restart(tmp_path):
    coord, _runner = _coord(tmp_path)
    coord.start_all()
    app = _app("auto")
    state = str(coord.state_dir)
    policy = _Clock().policy()
    _arm(policy)

    coord._pending_order = {"seq": "1"}
    assert isinstance(observe_portfolio(policy, app, coord, state), dr.Defer)
    assert not os.path.exists(dr.auto_restart_path(state))
    coord._pending_order = None
    coord.guard.fill_pending = True
    assert isinstance(observe_portfolio(policy, app, coord, state), dr.Defer)
    coord.guard.fill_pending = False

    coord.guard.halted = True
    coord.guard.halt_reason = "position_unknown"
    first = observe_portfolio(policy, app, coord, state)
    assert isinstance(first, dr.AlertOnly) and first.reason == "halted"
    assert not os.path.exists(dr.auto_restart_path(state))
    assert isinstance(observe_portfolio(policy, app, coord, state), dr.Noop)
    coord.guard.halted = False

    decision = observe_portfolio(policy, app, coord, state)
    assert isinstance(decision, dr.RestartDecision)
    assert decision.session_key == SESSION
    dr.save_auto_restart(state, SESSION)
    again = observe_portfolio(policy, app, coord, state)
    assert isinstance(again, dr.AlertOnly) and again.reason == "already_restarted"

    app._trading_mode = "semi_auto"
    policy._alerted.clear()
    # A saved marker for this session still wins; clear it for the mode gate.
    os.remove(dr.auto_restart_path(state))
    semi = observe_portfolio(policy, app, coord, state)
    assert isinstance(semi, dr.AlertOnly) and semi.reason == "semi_auto"
    coord.stop_all(keep_position=True)


def _driver():
    finished = []
    driver = SimpleNamespace(exit_code=None, _finished=finished)

    def _finish(code, message=""):
        finished.append((code, message))
        driver.exit_code = code

    driver.finish = _finish
    return driver


def test_halted_and_already_restarted_alert_and_do_not_spawn(tmp_path, monkeypatch):
    """The real check, not a stubbed branch: discord alert, no replacement."""
    sent = []
    coord, _runner = _coord(tmp_path, lambda intent: sent.append(intent) or "SEQ")
    coord.start_all()
    app = _app("auto")
    policy = _Clock().policy()
    _arm(policy)
    app._restart_policy = policy
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)

    coord.guard.halted = True
    coord.guard.halt_reason = "position_unknown: restored"
    driver = _driver()
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto", "--real-ack", "實單"])
    assert driver._finished == []
    assert app._pending_restart_cmd is None
    assert sent == []
    assert discord.started == []
    assert discord.skipped == [{
        "bot": "portfolio", "session_key": SESSION, "mode": "auto",
        "reason": "halted", "holding": False, "restart_count": 0,
    }]
    assert not os.path.exists(dr.auto_restart_path(str(coord.state_dir)))

    coord.guard.halted = False
    coord.guard.halt_reason = ""
    dr.save_auto_restart(str(coord.state_dir), SESSION, old_pid=1)
    discord.skipped.clear()
    driver = _driver()
    app._pending_restart_cmd = None
    app._restart_policy = policy
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto", "--real-ack", "實單"])
    assert driver._finished == []
    assert app._pending_restart_cmd is None
    assert sent == []
    assert discord.started == []
    assert discord.skipped == [{
        "bot": "portfolio", "session_key": SESSION, "mode": "auto",
        "reason": "already_restarted", "holding": False, "restart_count": 1,
    }]
    assert load_session(dr.auto_restart_path(str(coord.state_dir)))["session_key"] == SESSION
    coord.stop_all(keep_position=True)


def test_restart_keeps_the_position_and_sends_no_order(tmp_path, monkeypatch):
    sent = []

    def _exec(intent):
        sent.append(intent)
        return "SEQ"

    coord, runner = _coord(tmp_path, _exec)
    coord.start_all()
    coord.current_real_net_qty = 1
    coord._last_price = 41000
    runner.broker.position_size = 1
    from src.backtest.broker import OrderSide
    runner.broker.position_side = OrderSide.LONG
    app = _app("paper")
    policy = _Clock().policy()
    _arm(policy)
    app._restart_policy = policy
    finished = []
    driver = SimpleNamespace(
        exit_code=None,
        finish=lambda code, message="": finished.append((code, message))
        or setattr(driver, "exit_code", code),
    )
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="paper",
        raw_argv=["--config", "p.yaml", "--mode", "paper"])
    assert sent == []
    assert finished and finished[0][0] == EXIT_OK
    assert "degraded auto-restart" in finished[0][1]
    marker = load_session(dr.auto_restart_path(str(coord.state_dir)))
    assert marker["session_key"] == SESSION and marker["pending_notify"] is True
    cmd = app._pending_restart_cmd
    assert "--resume" in cmd and "--relogin-stagger" in cmd
    assert "--allow-unknown-position" not in cmd
    assert "--allow-existing-position" not in cmd
    assert "--clear-halt" not in cmd and "--confirm-net" not in cmd
    assert "--mode" in cmd and cmd[cmd.index("--mode") + 1] == "paper"
    assert discord.started and discord.started[0]["mode"] == "paper"
    end_portfolio(coord, {"started": True})
    assert sent == []
    saved = load_session(runner._session_path)
    assert saved["broker"]["position_size"] == 1
    assert saved["broker"]["position_side"] == "LONG"
    state = load_session(str(coord.state_dir / "portfolio_state.json"))
    assert state["current_real_net_qty"] == 1


def test_paused_self_restart_keeps_the_loss_until_the_next_day(tmp_path, monkeypatch):
    """Same trading day stays paused. A later bar does not clear it.

    Master rolls the latch only from a rights reading
    (``TradingGuard.update_pnl``, ``run_backtest.py`` 13937).
    """
    same = datetime(2026, 12, 3, 10, 0)
    day = trading_day_key(same)
    later = datetime(2026, 12, 3, 15, 0)
    assert day == "2026-12-02" and trading_day_key(later) == "2026-12-03"
    sent: list = []
    coord, _runner = _coord(tmp_path, lambda intent: sent.append(intent) or "SEQ")
    coord.start_all()
    assert coord.note_broker_loss(-20_001, day_key=day) is True
    app = _app("auto")
    policy = _Clock().policy()
    _arm(policy)
    app._restart_policy = policy
    driver = _driver()
    monkeypatch.setattr(rb, "_discord", _Discord())
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto", "--real-ack", "實單"])
    assert driver.exit_code == EXIT_OK and sent == []
    end_portfolio(coord, {"started": True})

    child_sent: list = []
    child, _child_runner = _coord(tmp_path, lambda intent: child_sent.append(intent) or "SEQ")
    assert child.guard.paused is True
    assert child._broker_loss_today == -20_001
    assert child._broker_loss_day_key == day
    assert child.start_all(broker_net_qty=0, oi_known=True) == "resumed"
    state_path = child.state_dir / "portfolio_state.json"
    saved = json.loads(state_path.read_text(encoding="utf-8"))
    assert saved["broker_loss_today"] == -20_001
    assert saved["broker_loss_day_key"] == day
    again, _again_runner = _coord(tmp_path, lambda intent: None)
    assert again.guard.paused is True and again._broker_loss_today == -20_001
    blocked = child.on_1m_bar(
        Bar("TMF00", same, 41000, 41010, 40990, 41005, 50, 60), now=same,
    )
    assert blocked is None and child_sent == [] and child.guard.paused is True
    child.on_1m_bar(
        Bar("TMF00", later, 41000, 41010, 40990, 41005, 40, 60), now=later,
    )
    assert child.guard.paused is True
    assert child._broker_loss_today == -20_001
    assert child._broker_loss_day_key == day
    held = json.loads(state_path.read_text(encoding="utf-8"))
    assert held["broker_loss_today"] == -20_001
    assert child.note_broker_loss(-1_000, day_key=trading_day_key(later)) is False
    assert child.guard.paused is False
    rolled = json.loads(state_path.read_text(encoding="utf-8"))
    assert rolled["broker_loss_today"] == -1_000
    nxt, _nxt_runner = _coord(tmp_path, lambda intent: None)
    assert nxt.guard.paused is False and nxt._broker_loss_today == -1_000
    child.stop_all(keep_position=True)


def test_paper_quote_restart_restores_sleeves_and_sends_no_first_order(tmp_path, monkeypatch):
    coord, runner = _coord(tmp_path)
    assert coord.start_all() == "started"
    opened = datetime(2026, 12, 3, 9, 0)
    first = coord.on_1m_bar(
        Bar("TMF00", opened, 41000, 41010, 40990, 41005, 50, 60), now=opened,
    )
    assert first is not None and first.buy_sell == "BUY"
    assert coord.current_real_net_qty == 1
    assert runner.broker.position_size == 1
    app = _app("paper")
    policy = _Clock().policy()
    _arm(policy)
    app._restart_policy = policy
    driver = _driver()
    monkeypatch.setattr(rb, "_discord", _Discord())
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="paper",
        raw_argv=["--config", "p.yaml", "--mode", "paper"])
    assert driver.exit_code == EXIT_OK
    end_portfolio(coord, {"started": True})
    child, child_runner = _coord(tmp_path)
    assert child.start_all() == "resumed"
    assert child.current_real_net_qty == 1
    assert child_runner.broker.position_size == 1
    assert child_runner.broker.position_side is not None
    nxt = datetime(2026, 12, 3, 9, 1)
    assert child.on_1m_bar(
        Bar("TMF00", nxt, 41005, 41010, 40990, 41000, 40, 60), now=nxt,
    ) is None
    assert child.current_real_net_qty == 1
    assert child_runner.broker.position_size == 1
    child.stop_all(keep_position=True)


def test_restart_does_not_fire_before_start_takes_the_book(tmp_path, monkeypatch):
    """The book-taken gate. A due restart before ``_start_portfolio`` stays put.

    Removing that gate lets this armed policy finish the driver.
    """
    sent: list = []
    coord, _runner = _coord(tmp_path, lambda intent: sent.append(intent) or "SEQ")
    coord.start_all()
    app = _app("paper")
    app._portfolio_book_taken = False
    policy = _Clock().policy()
    _arm(policy)
    app._restart_policy = policy
    driver = _driver()
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    maybe_portfolio_degraded_restart(
        app, coord, driver, mode="paper",
        raw_argv=["--config", "p.yaml", "--mode", "paper"])
    assert driver.exit_code is None
    assert app._pending_restart_cmd is None
    assert discord.started == []
    assert sent == []
    assert not os.path.exists(dr.auto_restart_path(str(coord.state_dir)))
    coord.stop_all(keep_position=True)


def test_child_argv_preserves_mode_and_config(tmp_path):
    cmd = portfolio_restart_command(
        ["--config", "portfolio.yaml", "--mode", "auto", "--real-ack", "實單"],
        mode="auto", old_pid=42)
    assert cmd[0] == sys.executable
    assert any(part.endswith("run_portfolio.py") for part in cmd)
    assert "--config" in cmd and cmd[cmd.index("--config") + 1] == "portfolio.yaml"
    assert cmd[cmd.index("--mode") + 1] == "auto"
    assert "實單" in cmd
    assert "--resume" in cmd
    pid = cmd.index("--wait-for-pid")
    assert cmd[pid + 1] == "42"
    assert "--relogin-stagger" in cmd
    assert "--allow-unknown-position" not in cmd
    assert "--clear-halt" not in cmd
    assert "--confirm-net" not in cmd
    paper = portfolio_restart_command(
        ["--config", "portfolio.yaml", "--mode", "paper"], mode="paper", old_pid=7)
    assert paper[paper.index("--mode") + 1] == "paper"


def test_spawn_is_after_teardown_in_the_live_runner():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    live = text[text.find("def _run_live_single_skcom"):text.find("\nHALT_CLEAR_LOG")]
    loop = live.find("root.mainloop()")
    assert loop > 0
    tail = live[loop:]
    assert tail.find("_teardown(app)") < tail.find("spawn_portfolio_replacement")
    assert "begin_operator_stop" not in live[live.find("def _restart_tick"):live.find("def _start_portfolio")]


def test_spawn_replacement_uses_the_state_dir_log(tmp_path, monkeypatch):
    order = []

    def _teardown():
        order.append("teardown")

    def _spawn(cmd, stdout_path, cwd=None):
        order.append("spawn")
        assert order[0] == "teardown"
        spawned["cmd"] = cmd
        spawned["stdout"] = stdout_path
        return SimpleNamespace(pid=99)

    spawned = {}
    monkeypatch.setattr("src.live.headless.spawn_detached", _spawn)
    _teardown()
    code = spawn_portfolio_replacement(["python", "run_portfolio.py"], str(tmp_path))
    assert code == EXIT_OK
    assert order == ["teardown", "spawn"]
    assert spawned["cmd"][0] == "python"
    assert spawned["stdout"].endswith("cli_stdout.log")


def test_ticks_live_releases_the_slot_and_notifies_once(tmp_path, monkeypatch):
    state = tmp_path / "state"
    state.mkdir()
    dr.save_auto_restart(str(state), SESSION)
    released = []
    app = _app()
    app._portfolio_state_dir = str(state)
    app._trading_mode = "auto"
    app._release_relogin_slot = lambda: released.append("slot")
    coord, _runner = _coord(tmp_path)
    coord.current_real_net_qty = 1
    app._portfolio_coord = coord
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)
    on_portfolio_ticks_live(app, "TMF00")
    assert released == ["slot"]
    assert app._release_relogin_slot is None
    assert len(discord.recovered) == 1
    assert discord.recovered[0]["session_key"] == SESSION
    assert load_session(dr.auto_restart_path(str(state)))["pending_notify"] is False
    on_portfolio_ticks_live(app, "TMF00")
    assert len(discord.recovered) == 1


def test_predecessor_budget_does_not_boot(tmp_path, monkeypatch):
    monkeypatch.setattr("src.portfolio.restart.wait_for_old_pid", lambda *_a, **_k: False)
    monkeypatch.setattr(
        "src.portfolio.restart.poll_old_pid_until_exit_or_budget",
        lambda *_a, **_k: ("budget", 1))
    monkeypatch.setattr(rb, "_safe_log", lambda *_a, **_k: None)
    monkeypatch.setattr(rb, "attach_app_log_handlers", lambda: None)
    monkeypatch.setattr(
        "src.live.headless_app._emit_restart_still_waiting", lambda *_a, **_k: None)
    monkeypatch.setattr(
        "src.live.headless_app._emit_restart_failed", lambda *_a, **_k: None)
    code, release = wait_portfolio_predecessor(
        str(tmp_path / "live" / "TMF00_s"), state_dir=str(tmp_path / "state"),
        old_pid=99, symbol="TMF00", stagger=True)
    assert code == EXIT_TIMEOUT
    assert release is None


def test_hidden_restart_flags_parse(capsys):
    import pytest
    from scripts.run_portfolio import main
    with pytest.raises(SystemExit) as raised:
        main(["--help"])
    assert raised.value.code == 0
    help_text = capsys.readouterr().out
    assert "--wait-for-pid" not in help_text
    assert "--relogin-stagger" not in help_text
    assert "--resume" not in help_text


def test_portfolio_restart_keep_keeps_position_and_never_writes_stop(
        tmp_path, monkeypatch):
    from src.live.headless import request_restart_keep, stop_file_path

    sent = []
    coord, runner = _coord(tmp_path, lambda intent: sent.append(intent) or "SEQ")
    coord.start_all()
    coord.current_real_net_qty = 1
    runner.broker.position_size = 1
    app = _app("auto")
    policy = _Clock().policy()
    app._restart_policy = policy
    driver = _driver()
    discord = _Discord()
    monkeypatch.setattr(rb, "_discord", discord)
    request_restart_keep(str(coord.state_dir))
    maybe_portfolio_operator_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto"])
    assert sent == []
    assert driver.exit_code == EXIT_OK
    assert app._pending_restart_cmd and "--resume" in app._pending_restart_cmd
    assert not os.path.exists(stop_file_path(str(coord.state_dir)))
    marker = load_session(dr.auto_restart_path(str(coord.state_dir)))
    assert marker["count"] == 0
    assert coord.current_real_net_qty == 1
    coord.stop_all(keep_position=True)


def test_portfolio_restart_keep_refuses_closed_fill_and_semi_auto(
        tmp_path, monkeypatch):
    from src.live.headless import request_restart_keep, restart_keep_requested

    coord, runner = _coord(tmp_path)
    coord.start_all()
    coord.current_real_net_qty = 1
    runner.broker.position_size = 1
    app = _app("auto")
    monkeypatch.setattr(rb, "_discord", _Discord())
    monkeypatch.setattr(rb, "_log", lambda *_a, **_k: None)

    clock = _Clock()
    clock.mins = 0
    app._restart_policy = clock.policy()
    # _Clock.policy hardcodes SESSION; closed is mins_left <= 0.
    request_restart_keep(str(coord.state_dir))
    driver = _driver()
    maybe_portfolio_operator_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto"])
    assert driver.exit_code is None
    assert app._pending_restart_cmd is None

    app._restart_policy = _Clock().policy()
    coord.guard.fill_pending = True
    request_restart_keep(str(coord.state_dir))
    maybe_portfolio_operator_restart(
        app, coord, driver, mode="auto",
        raw_argv=["--config", "p.yaml", "--mode", "auto"])
    assert driver.exit_code is None
    assert restart_keep_requested(str(coord.state_dir))
    coord.guard.fill_pending = False

    app._trading_mode = "semi_auto"
    request_restart_keep(str(coord.state_dir))
    maybe_portfolio_operator_restart(
        app, coord, driver, mode="semi_auto",
        raw_argv=["--config", "p.yaml", "--mode", "paper"])
    assert driver.exit_code is None
    assert app._pending_restart_cmd is None
    assert coord.current_real_net_qty == 1
    coord.stop_all(keep_position=True)


def _sleeve(tmp_path, name):
    return LiveRunner(
        strategy=_AlwaysLong1m(), symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name=name,
    )


def _mixed_coord(tmp_path, *, mode="auto"):
    paper = _sleeve(tmp_path, "paper1")
    real = _sleeve(tmp_path, "real1")
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, enable_regime_overlay=False,
        ),
        specs=[
            SleeveSpec("paper1", "AlwaysLong1m", execution_mode="paper"),
            SleeveSpec("real1", "AlwaysLong1m", execution_mode="real"),
        ],
        sleeves={"paper1": paper, "real1": real},
        state_dir=tmp_path / "state",
        execution_mode=mode,
        net_broker_executor=(lambda _intent: "SEQ") if mode == "auto" else None,
    )
    return coord, paper, real


def _legacy_marker(state_dir, at="2026-11-19T09:00:00"):
    os.makedirs(state_dir, exist_ok=True)
    with open(dr.auto_restart_path(str(state_dir)), "w", encoding="utf-8") as fh:
        json.dump({
            "session_key": SESSION,
            "at": at,
            "old_pid": 9,
            "pending_notify": False,
        }, fh)


def test_auto_paper_sleeve_does_not_count_as_holding(tmp_path):
    from src.live.discord_notify import DiscordNotifier

    coord, paper, real = _mixed_coord(tmp_path, mode="auto")
    coord.start_all()
    coord.current_real_net_qty = 0
    paper.broker.position_size = 1
    real.broker.position_size = 0
    app = _app("auto")
    app._portfolio_coord = coord
    assert dr.holding_open_position(app) is True
    assert dr.holding_real_position(app) is False

    _legacy_marker(coord.state_dir)
    policy = _Clock().policy()
    _arm(policy)
    out = observe_portfolio(policy, app, coord, str(coord.state_dir))
    assert isinstance(out, dr.AlertOnly)
    assert out.reason == "already_restarted"

    sent = []
    note = DiscordNotifier("token", "123", bot_name="portfolio", symbol="TMF00")
    note._send = lambda content, channel_id="", *, priority=False: sent.append(content)
    note.degraded_restart_skipped(
        bot="portfolio", session_key=SESSION, mode="auto",
        reason=out.reason, holding=dr.holding_real_position(app),
        restart_count=1,
    )
    assert "有部位、無停損" not in sent[0]
    coord.stop_all(keep_position=True)


def test_auto_real_sleeve_or_net_uses_holding_budget(tmp_path):
    coord, paper, real = _mixed_coord(tmp_path / "sleeve", mode="auto")
    coord.start_all()
    coord.current_real_net_qty = 0
    paper.broker.position_size = 0
    real.broker.position_size = 1
    app = _app("auto")
    app._portfolio_coord = coord
    assert dr.holding_real_position(app) is True
    _legacy_marker(coord.state_dir)
    policy = _Clock().policy()
    _arm(policy)
    held = observe_portfolio(policy, app, coord, str(coord.state_dir))
    assert isinstance(held, dr.RestartDecision)
    coord.stop_all(keep_position=True)

    coord2, paper2, real2 = _mixed_coord(tmp_path / "net", mode="auto")
    coord2.start_all()
    coord2.current_real_net_qty = 1
    paper2.broker.position_size = 0
    real2.broker.position_size = 0
    app2 = _app("auto")
    app2._portfolio_coord = coord2
    assert dr.holding_real_position(app2) is True
    _legacy_marker(coord2.state_dir)
    policy2 = _Clock().policy()
    _arm(policy2)
    net_held = observe_portfolio(policy2, app2, coord2, str(coord2.state_dir))
    assert isinstance(net_held, dr.RestartDecision)
    coord2.stop_all(keep_position=True)


def test_paper_mode_portfolio_holding_matches_master(tmp_path):
    coord, paper, real = _mixed_coord(tmp_path, mode="paper")
    coord.start_all()
    coord.current_real_net_qty = 0
    paper.broker.position_size = 1
    real.broker.position_size = 0
    app = _app("paper")
    app._portfolio_coord = coord
    assert dr.holding_real_position(app) is True
    assert dr.holding_real_position(app) is dr.holding_open_position(app)
    _legacy_marker(coord.state_dir)
    policy = _Clock().policy()
    _arm(policy)
    out = observe_portfolio(policy, app, coord, str(coord.state_dir))
    assert isinstance(out, dr.AlertOnly)
    assert out.reason == "already_restarted"
    coord.stop_all(keep_position=True)
