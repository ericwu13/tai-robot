"""Sleeve records and restart safety for the portfolio coordinator (#432).

On 2026-12-07 the real ShortOnly sleeve went short at 09:46 and was
flattened by the 13:43 session-end close. ``portfolio_state.json`` was
right; the sleeve's ``session.json`` still said SHORT 1 and ``paper``,
and no real price or seq reached the sleeve trade.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.live.session_store import load_session
from src.market_data.models import Bar
from src.portfolio.coordinator import (
    STATE_FILENAME,
    PortfolioCoordinator,
    _atomic_write_json,
)
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec

DAY = datetime(2026, 12, 7)


def _at(hour: int, minute: int) -> datetime:
    return DAY.replace(hour=hour, minute=minute)


def _bar(dt: datetime, close: int = 39392) -> Bar:
    return Bar("TMF00", dt, close, close + 10, close - 10, close, 50, 60)


class _ShortOnce(BacktestStrategy):
    """Goes short on its first bar and holds."""

    display_name = "ShortOnce"
    kline_type = 0
    kline_minute = 1

    def __init__(self) -> None:
        self.done = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.done:
            broker.entry("ShortEntry", OrderSide.SHORT, qty=1)
            self.done = True


def _runner(tmp_path: Path, name: str, strategy: BacktestStrategy) -> LiveRunner:
    return LiveRunner(
        strategy=strategy, symbol="TMF00", point_value=10,
        log_dir=str(tmp_path / "live"), bot_name=name,
    )


def _coord(tmp_path: Path, strategies: dict, *, mode: str = "auto",
           real: tuple = (), executor=None,
           risk: PortfolioRiskConfig | None = None) -> PortfolioCoordinator:
    sleeves = {sid: _runner(tmp_path, sid, s) for sid, s in strategies.items()}
    specs = [
        SleeveSpec(sid, type(s).__name__, family="breakout_short",
                   execution_mode="real" if sid in real else "paper")
        for sid, s in strategies.items()
    ]
    return PortfolioCoordinator(
        risk_config=risk or PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2,
            enable_regime_overlay=False,
        ),
        specs=specs,
        sleeves=sleeves,
        state_dir=tmp_path / "portfolio",
        execution_mode=mode,
        net_broker_executor=executor,
    )


def _recorder(sent: list):
    def _exec(intent: NetOrderIntent) -> str:
        sent.append(intent)
        return f"23156274{len(sent):05d}"
    return _exec


def _session(runner: LiveRunner) -> dict:
    return load_session(runner._session_path) or {}


class TestSessionEndSaves:
    """Item 1: the portfolio's session-end force close saves the sleeve."""

    def test_session_end_force_close_is_saved(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        coord.start_all()
        runner = coord.sleeves["short"]

        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert len(sent) == 1 and sent[0].buy_sell == "SELL"
        assert coord.note_seq_fill(coord._pending_order["seq"], 39310, qty=1, now=_at(9, 46))
        assert _session(runner)["broker"]["position_size"] == 1

        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert sent[-1].buy_sell == "BUY" and sent[-1].reason.startswith("session_end")
        assert runner.broker.position_size == 0

        saved = _session(runner)["broker"]
        assert saved["position_size"] == 0
        assert len(saved["trades"]) == 1
        assert saved["trades"][-1]["exit_tag"] == "force_close"
        assert saved["trades"][-1]["exit_price"] == 38942

    def test_paper_sleeve_force_close_is_saved_too(self, tmp_path):
        coord = _coord(tmp_path, {"paper": _ShortOnce()}, mode="paper")
        coord.start_all()
        runner = coord.sleeves["paper"]
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert _session(runner)["broker"]["position_size"] == 1
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert _session(runner)["broker"]["position_size"] == 0


def _write_sleeve_session(tmp_path: Path, name: str, signed: int) -> None:
    runner = _runner(tmp_path, name, _ShortOnce())
    if signed:
        broker = runner.broker
        broker.position_size = abs(signed)
        broker.position_side = OrderSide.SHORT if signed < 0 else OrderSide.LONG
        broker.entry_price = 39392
        broker.entry_tag = "ShortEntry"
        broker.entry_bar_index = 5
    runner._auto_save_session()


def _write_state(tmp_path: Path, *, net: int, rows: dict) -> None:
    _atomic_write_json(tmp_path / "portfolio" / STATE_FILENAME, {
        "current_real_net_qty": net,
        "avg_real_entry_price": 39310.0 if net else 0.0,
        "sleeves": [
            {"sleeve_id": sid, "virtual_position": vpos}
            for sid, vpos in rows.items()
        ],
    })


def _read_state(tmp_path: Path) -> dict:
    return json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))


class TestResumeCrossCheck:
    """Item 2: a restored sleeve that disagrees with the state file halts."""

    def _start(self, tmp_path, broker_net: int):
        sent: list[NetOrderIntent] = []
        alerts: list[tuple[str, bool]] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        coord._discord_notify = lambda msg, priority=False: alerts.append((msg, priority))
        result = coord.start_all(broker_net_qty=broker_net, oi_known=True, now=_at(14, 10))
        return coord, result, sent, alerts

    def test_stale_short_session_halts_instead_of_selling(self, tmp_path):
        # 12/07: session.json still SHORT 1, the state file 0, the account flat.
        _write_sleeve_session(tmp_path, "short", -1)
        _write_state(tmp_path, net=0, rows={"short": 0})

        coord, result, sent, alerts = self._start(tmp_path, 0)

        assert result == "halted"
        assert coord.guard.halted is True
        reason = coord.guard.halt_reason
        assert "position_unknown" in reason
        assert "short" in reason and "-1" in reason and "virtual_position 0" in reason
        assert alerts and alerts[-1][1] is True
        assert "short" in alerts[-1][0] and "-1" in alerts[-1][0]

        coord.on_1m_bar(_bar(_at(15, 1)), now=_at(15, 1))
        coord.on_tick(39390, now=_at(15, 1))
        coord.rebalance(price_hint=39390, now=_at(15, 2))
        assert sent == []

        # Nothing is overwritten: not the session, not the state rows.
        coord.stop_all(keep_position=True, now=_at(15, 3))
        assert _session(coord.sleeves["short"])["broker"]["position_size"] == 1
        state = _read_state(tmp_path)
        assert state["current_real_net_qty"] == 0
        assert [r["virtual_position"] for r in state["sleeves"]] == [0]
        assert state["guard_halted"] is True

    def test_missing_state_row_for_an_open_sleeve_halts(self, tmp_path):
        _write_sleeve_session(tmp_path, "short", -1)
        _write_state(tmp_path, net=0, rows={})
        coord, result, sent, alerts = self._start(tmp_path, 0)
        assert result == "halted"
        assert "short" in coord.guard.halt_reason
        assert "no state row" in coord.guard.halt_reason
        assert sent == []
        assert alerts

    def test_unreadable_state_row_for_an_open_sleeve_halts(self, tmp_path):
        _write_sleeve_session(tmp_path, "short", -1)
        _write_state(tmp_path, net=0, rows={"short": "abc"})
        coord, result, sent, _alerts = self._start(tmp_path, 0)
        assert result == "halted"
        assert "short" in coord.guard.halt_reason

    def test_lost_session_with_a_state_position_halts(self, tmp_path):
        _write_state(tmp_path, net=-1, rows={"short": -1})
        coord, result, sent, _alerts = self._start(tmp_path, -1)
        assert result == "halted"
        assert "session 0" in coord.guard.halt_reason
        assert "virtual_position -1" in coord.guard.halt_reason
        coord.on_1m_bar(_bar(_at(15, 1)), now=_at(15, 1))
        assert sent == []

    def test_matching_rows_resume_and_send_nothing(self, tmp_path):
        _write_sleeve_session(tmp_path, "short", -1)
        _write_state(tmp_path, net=-1, rows={"short": -1})
        coord, result, sent, alerts = self._start(tmp_path, -1)
        assert result == "resumed"
        assert coord.guard.halted is False
        assert coord.sleeves["short"].broker.position_size == 1
        coord.on_1m_bar(_bar(_at(15, 1)), now=_at(15, 1))
        assert sent == []
        assert alerts == []

    def test_flat_sleeve_without_a_row_resumes(self, tmp_path):
        _write_sleeve_session(tmp_path, "short", 0)
        _write_state(tmp_path, net=0, rows={})
        _coord_, result, _sent, _alerts = self._start(tmp_path, 0)
        assert result == "resumed"

    def test_halted_starts_keep_the_saved_rows_and_average(self, tmp_path):
        _write_sleeve_session(tmp_path, "short", -1)
        _write_state(tmp_path, net=-1, rows={"short": -1})

        # OpenInterest says flat: the book itself halts.
        coord, result, sent, _alerts = self._start(tmp_path, 0)
        assert result == "halted"
        coord.stop_all(keep_position=True, now=_at(14, 11))
        state = _read_state(tmp_path)
        assert [r["virtual_position"] for r in state["sleeves"]] == [-1]
        assert state["current_real_net_qty"] == -1
        assert state["avg_real_entry_price"] == 39310.0

        # The next start is still halted. Its alert saves the file again.
        again, result2, sent2, alerts2 = self._start(tmp_path, -1)
        assert result2 == "halted"
        assert alerts2 and "still halted" in alerts2[-1][0]
        again.stop_all(keep_position=True, now=_at(14, 12))
        state = _read_state(tmp_path)
        assert [r["virtual_position"] for r in state["sleeves"]] == [-1]
        assert state["avg_real_entry_price"] == 39310.0
        assert _session(again.sleeves["short"])["broker"]["position_size"] == 1
        assert sent == [] and sent2 == []


def _write_cfg(tmp_path: Path, sleeve_ids: tuple = ("short",)) -> Path:
    """A portfolio.yaml over the same dirs as ``_coord``, for the offline tools."""
    lines = [
        "portfolio:",
        "  symbol: TMF00",
        f"  log_dir: \"{(tmp_path / 'live').as_posix()}\"",
        f"  state_dir: \"{(tmp_path / 'portfolio').as_posix()}\"",
        "sleeves:",
    ]
    for sid in sleeve_ids:
        lines += [f"  - id: {sid}", "    strategy: ShortOnce", "    mode: real"]
    cfg = tmp_path / "portfolio.yaml"
    cfg.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return cfg


def _clear_by_hand(tmp_path: Path, net: int) -> None:
    """The state edit --clear-halt makes, without its checks."""
    raw = _read_state(tmp_path)
    raw.update(guard_halted=False, guard_reason="", current_real_net_qty=net)
    _atomic_write_json(tmp_path / "portfolio" / STATE_FILENAME, raw)


def _start_real(tmp_path: Path, broker_net: int, now: datetime):
    sent: list[NetOrderIntent] = []
    coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                   executor=_recorder(sent))
    result = coord.start_all(broker_net_qty=broker_net, oi_known=True, now=now)
    return coord, result, sent


class TestHaltedStartWithoutSavedRows:
    """A halted start with no saved sleeve rows must not save the runners'.

    The restored ShortOnly SHORT 1 was saved as the state row, so after a
    clear-halt the next start found the files in agreement and its first
    bar sent a real SELL 1 on a flat account.
    """

    @staticmethod
    def _no_rows(tmp_path: Path, kind: str) -> None:
        if kind == "no sleeves list":
            _atomic_write_json(tmp_path / "portfolio" / STATE_FILENAME, {
                "current_real_net_qty": 0, "avg_real_entry_price": 0.0,
            })

    def _halt_clear_restart(self, tmp_path: Path, kind: str):
        from scripts.run_portfolio import clear_portfolio_halt

        _write_sleeve_session(tmp_path, "short", -1)
        self._no_rows(tmp_path, kind)

        coord, result, sent = _start_real(tmp_path, 0, _at(14, 10))
        assert result == "halted"
        assert "no state row" in coord.guard.halt_reason
        coord.on_1m_bar(_bar(_at(15, 1)), now=_at(15, 1))
        coord.stop_all(keep_position=True, now=_at(15, 2))
        assert sent == []
        state = _read_state(tmp_path)
        assert state["guard_halted"] is True
        # No row was verified, so none is saved.
        assert state["sleeves"] == []
        assert _session(coord.sleeves["short"])["broker"]["position_size"] == 1

        # The tool sees the mismatch and refuses; there is no flat row to adopt.
        cfg = _write_cfg(tmp_path)
        code, msg = clear_portfolio_halt(cfg, 0)
        assert code == 1 and "no readable row" in msg
        code, msg = clear_portfolio_halt(cfg, 0, adopt_sleeves=["short"])
        assert code == 1 and "by hand" in msg
        assert _read_state(tmp_path)["guard_halted"] is True
        # Cleared by hand anyway, as --clear-halt did before it checked.
        _clear_by_hand(tmp_path, 0)

    def test_missing_rows_halt_clear_restart_still_halts(self, tmp_path):
        for kind in ("no state file", "no sleeves list"):
            base = tmp_path / kind.replace(" ", "_")
            self._halt_clear_restart(base, kind)

            again, result, sent = _start_real(base, 0, _at(15, 3))
            assert result == "halted", kind
            assert again.guard.halted is True
            assert "no state row" in again.guard.halt_reason
            again.on_1m_bar(_bar(_at(15, 4)), now=_at(15, 4))
            again.rebalance(price_hint=39390, now=_at(15, 5))
            assert sent == [], kind
            again.stop_all(keep_position=True, now=_at(15, 6))
            assert _read_state(base)["sleeves"] == []


def _halt_on_stale_short(tmp_path: Path) -> None:
    """12/07: session.json SHORT 1, the state row 0, the account flat: halted."""
    _write_sleeve_session(tmp_path, "short", -1)
    _write_state(tmp_path, net=0, rows={"short": 0})
    coord, result, sent = _start_real(tmp_path, 0, _at(14, 10))
    assert result == "halted" and sent == []
    assert "--clear-halt alone does not fix this" in coord.guard.halt_reason
    coord.stop_all(keep_position=True, now=_at(14, 11))


def _write_halted_state(tmp_path: Path, *, net: int, rows: dict) -> None:
    _write_state(tmp_path, net=net, rows=rows)
    raw = _read_state(tmp_path)
    raw.update(guard_halted=True, guard_reason="position_unknown: test")
    _atomic_write_json(tmp_path / "portfolio" / STATE_FILENAME, raw)


class TestClearHaltSleeveMismatch:
    """--clear-halt does not clear a halt a sleeve mismatch would raise again."""

    def test_refuses_and_prints_both_values(self, tmp_path):
        from scripts.run_portfolio import HALT_CLEAR_LOG, clear_portfolio_halt

        _halt_on_stale_short(tmp_path)
        before = (tmp_path / "portfolio" / STATE_FILENAME).read_bytes()
        session = tmp_path / "live" / "TMF00_short" / "session.json"

        code, msg = clear_portfolio_halt(_write_cfg(tmp_path), 0)

        assert code == 1
        assert "--clear-halt alone does not fix this" in msg
        assert "sleeve short: session.json position -1" in msg
        assert "virtual_position +0" in msg and "TMF00_short" in msg
        assert "--adopt-sleeve-state" in msg
        assert (tmp_path / "portfolio" / STATE_FILENAME).read_bytes() == before
        assert not (tmp_path / "portfolio" / HALT_CLEAR_LOG).exists()
        assert load_session(str(session))["broker"]["position_size"] == 1

    def test_adopt_flattens_a_sleeve_whose_row_says_0(self, tmp_path):
        from scripts.run_portfolio import HALT_CLEAR_LOG, clear_portfolio_halt

        _halt_on_stale_short(tmp_path)
        session = tmp_path / "live" / "TMF00_short" / "session.json"
        trades_before = load_session(str(session))["broker"]["trades"]

        code, msg = clear_portfolio_halt(_write_cfg(tmp_path), 0, adopt_sleeves=["short"])

        assert code == 0, msg
        assert "short" in msg and "rewritten flat" in msg
        saved = load_session(str(session))
        assert saved["broker"]["position_size"] == 0
        assert saved["broker"]["position_side"] is None
        assert saved["broker"]["trades"] == trades_before
        state = _read_state(tmp_path)
        assert state["guard_halted"] is False and state["current_real_net_qty"] == 0
        log = [json.loads(x) for x in
               (tmp_path / "portfolio" / HALT_CLEAR_LOG).read_text(encoding="utf-8").splitlines()]
        assert len(log) == 1
        adopted = log[0]["adopted_sleeves"]
        assert [(a["sleeve_id"], a["session_position"], a["state_virtual_position"])
                for a in adopted] == [("short", -1, 0)]
        backup = load_session(adopted[0]["backup"])
        assert backup["broker"]["position_size"] == 1

        # The next start agrees with the files, resumes flat, and sends nothing.
        coord, result, sent = _start_real(tmp_path, 0, _at(15, 0))
        assert result == "resumed"
        assert coord.sleeves["short"].broker.position_size == 0
        coord.rebalance(price_hint=39390, now=_at(15, 1))
        assert sent == []

    def test_adopt_refusals(self, tmp_path):
        from scripts.run_portfolio import HALT_CLEAR_LOG, clear_portfolio_halt

        _halt_on_stale_short(tmp_path)
        cfg = _write_cfg(tmp_path)
        before = (tmp_path / "portfolio" / STATE_FILENAME).read_bytes()

        code, msg = clear_portfolio_halt(cfg, 1, adopt_sleeves=["short"])
        assert code == 1 and "--confirm-net 0" in msg and "by hand" in msg
        code, msg = clear_portfolio_halt(cfg, 0, adopt_sleeves=["short", "nope"])
        assert code == 1 and "unknown sleeve" in msg and "nope" in msg
        assert (tmp_path / "portfolio" / STATE_FILENAME).read_bytes() == before

        # A row that is not 0 is not a flat state to adopt.
        _write_halted_state(tmp_path, net=0, rows={"short": 1})
        before = (tmp_path / "portfolio" / STATE_FILENAME).read_bytes()
        code, msg = clear_portfolio_halt(cfg, 0, adopt_sleeves=["short"])
        assert code == 1 and "virtual_position +1" in msg and "by hand" in msg
        assert "TMF00_short" in msg

        assert (tmp_path / "portfolio" / STATE_FILENAME).read_bytes() == before
        assert not (tmp_path / "portfolio" / HALT_CLEAR_LOG).exists()
        assert _session(_runner(tmp_path, "short", _ShortOnce()))["broker"]["position_size"] == 1

    def test_adopt_names_every_mismatched_sleeve_and_only_those(self, tmp_path):
        from scripts.run_portfolio import clear_portfolio_halt

        cfg = _write_cfg(tmp_path, ("a", "b", "c"))
        _write_sleeve_session(tmp_path, "a", -1)
        _write_sleeve_session(tmp_path, "b", -1)
        _write_sleeve_session(tmp_path, "c", 1)
        _write_halted_state(tmp_path, net=0, rows={"a": 0, "b": 0, "c": 1})

        code, msg = clear_portfolio_halt(cfg, 0, adopt_sleeves=["a"])
        assert code == 1 and "b" in msg and "not named" in msg
        code, msg = clear_portfolio_halt(cfg, 0, adopt_sleeves=["a", "b", "c"])
        assert code == 1 and "c" in msg and "already agree" in msg
        code, msg = clear_portfolio_halt(cfg, 0, adopt_sleeves=["a", "b"])
        assert code == 0, msg
        positions = {sid: _session(_runner(tmp_path, sid, _ShortOnce()))["broker"]["position_size"]
                     for sid in ("a", "b", "c")}
        assert positions == {"a": 0, "b": 0, "c": 1}

    def test_cli_flag_and_help(self, tmp_path, capsys):
        from scripts.run_portfolio import main

        _halt_on_stale_short(tmp_path)
        cfg = str(_write_cfg(tmp_path))
        with pytest.raises(SystemExit) as no_clear:
            main(["--config", cfg, "--adopt-sleeve-state", "short"])
        assert no_clear.value.code == 2
        capsys.readouterr()

        assert main(["--config", cfg, "--clear-halt", "--confirm-net", "0"]) == 1
        assert "--adopt-sleeve-state" in capsys.readouterr().err
        assert main(["--config", cfg, "--clear-halt", "--confirm-net", "0",
                     "--adopt-sleeve-state", "short"]) == 0
        assert "rewritten flat" in capsys.readouterr().out

        with pytest.raises(SystemExit):
            main(["--help"])
        text = " ".join(capsys.readouterr().out.split())
        assert "does not fix a sleeve mismatch" in text
        assert "--adopt-sleeve-state SLEEVE_ID" in text


class _Short5m(_ShortOnce):
    display_name = "Short5m"
    kline_minute = 5


class TestKeepPositionStop:
    """Item 3: a keep-position exit must not run the strategy on the flush."""

    def test_partial_bar_flush_does_not_open_a_sim_entry(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _Short5m()}, real=("short",),
                       executor=_recorder(sent))
        coord.start_all()
        runner = coord.sleeves["short"]
        for minute in (46, 47):
            coord.on_1m_bar(_bar(_at(9, minute)), now=_at(9, minute))
        assert runner.aggregator.get_partial_bar() is not None
        assert runner.broker.position_size == 0
        assert sent == []

        # Degraded restart / crash exit: end_portfolio keeps the position.
        coord.stop_all(keep_position=True, now=_at(9, 48))

        assert sent == []
        assert runner.broker.position_size == 0
        assert _session(runner)["broker"]["position_size"] == 0
        assert [r["virtual_position"] for r in _read_state(tmp_path)["sleeves"]] == [0]

    def test_end_portfolio_exit_is_covered(self, tmp_path):
        from scripts.run_portfolio import end_portfolio

        coord = _coord(tmp_path, {"short": _Short5m()}, real=("short",),
                       executor=_recorder([]))
        coord.start_all()
        for minute in (46, 47):
            coord.on_1m_bar(_bar(_at(9, minute)), now=_at(9, minute))
        end_portfolio(coord, {"started": True})
        assert _session(coord.sleeves["short"])["broker"]["position_size"] == 0

    def test_relaunch_after_keep_position_stop_sends_nothing(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _Short5m()}, real=("short",),
                       executor=_recorder(sent))
        coord.start_all()
        for minute in (46, 47):
            coord.on_1m_bar(_bar(_at(9, minute)), now=_at(9, minute))
        coord.stop_all(keep_position=True, now=_at(9, 48))

        again: list[NetOrderIntent] = []
        fresh = _coord(tmp_path, {"short": _Short5m()}, real=("short",),
                       executor=_recorder(again))
        assert fresh.start_all(broker_net_qty=0, oi_known=True, now=_at(9, 49)) == "resumed"
        fresh.rebalance(price_hint=39392, now=_at(9, 49))
        assert again == []

class _HasStatusPoll:
    """Stands in for a RegimeSwitchingRunner sleeve's status poll."""

    def __init__(self) -> None:
        self.calls = 0

    def __call__(self, *, now=None) -> None:
        self.calls += 1


class TestPollsDuringCatchup:
    """Item 4: polls do not rebalance while history ticks are replaying."""

    def _long_coord(self, tmp_path, sent):
        from tests.test_portfolio_coordinator import _AlwaysLong1m

        risk = PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2,
            enable_regime_overlay=False, enable_streaming_risk_gate=True,
        )
        coord = _coord(tmp_path, {"long": _AlwaysLong1m()}, real=("long",),
                       executor=_recorder(sent), risk=risk)
        coord.start_all()
        return coord

    def test_streaming_poll_sends_nothing_while_suppressed(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = self._long_coord(tmp_path, sent)
        coord._apply_risk_off_event(
            "W2", "bearish", "high", "test", issued_at=_at(9, 0).isoformat())
        coord.on_1m_bar(_bar(_at(9, 1)), now=_at(9, 1))
        assert coord.sleeves["long"].broker.position_size == 1
        assert sent == []  # bearish risk_off clamps the long to 0

        coord.set_suppress_strategy(True)
        # The risk_off expires by age: a change, but catchup is running.
        assert coord.on_streaming_poll(now=_at(9, 20)) is None
        assert coord.overlay.risk_off_direction == ""
        assert sent == []

        coord.set_suppress_strategy(False)
        coord.on_1m_bar(_bar(_at(9, 21)), now=_at(9, 21))
        assert [i.buy_sell for i in sent] == ["BUY"]

    def test_regime_poll_sends_nothing_while_suppressed(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = self._long_coord(tmp_path, sent)
        coord.set_suppress_strategy(True)
        coord.sleeves["long"].broker.position_size = 1
        coord.sleeves["long"].broker.position_side = OrderSide.LONG
        poll = _HasStatusPoll()
        coord.sleeves["long"].on_status_poll = poll
        assert coord.on_regime_poll(now=_at(9, 30)) is None
        assert poll.calls == 1
        assert sent == []

    def test_session_end_flatten_still_runs_from_a_poll(self, tmp_path):
        for name, poll in (("stream", "on_streaming_poll"), ("regime", "on_regime_poll")):
            sent: list[NetOrderIntent] = []
            coord = self._long_coord(tmp_path / name, sent)
            coord.on_1m_bar(_bar(_at(13, 30)), now=_at(13, 30))
            assert coord.note_seq_fill(coord._pending_order["seq"], 39392, now=_at(13, 30))
            assert coord.current_real_net_qty == 1
            coord.set_suppress_strategy(True)
            flat = getattr(coord, poll)(now=_at(13, 43))
            assert flat is not None and flat.buy_sell == "SELL", name
            assert flat.reason.startswith("session_end"), name


class TestSessionModeLabel:
    """Item 5: real sleeves of an auto portfolio are labelled auto on disk."""

    def test_real_sleeve_saves_auto_and_paper_sleeve_saves_paper(self, tmp_path):
        coord = _coord(tmp_path, {"real": _ShortOnce(), "paper": _ShortOnce()},
                       real=("real",), executor=_recorder([]))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        real, paper = coord.sleeves["real"], coord.sleeves["paper"]
        assert _session(real)["trading_mode"] == "auto"
        assert _session(paper)["trading_mode"] == "paper"
        # Only the label: both runners still trade as paper runners.
        assert real.trading_mode == "paper" and paper.trading_mode == "paper"
        assert real.broker.trade_source == "real"
        assert paper.broker.trade_source == "paper"

    def test_paper_portfolio_labels_real_sleeves_paper(self, tmp_path):
        coord = _coord(tmp_path, {"real": _ShortOnce()}, real=("real",), mode="paper")
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert _session(coord.sleeves["real"])["trading_mode"] == "paper"

    def test_restored_real_sleeve_keeps_the_paper_protective_stop(self, tmp_path):
        from src.live.live_runner import _LOSS_LIMIT_STOP_TAG

        _write_sleeve_session(tmp_path, "short", -1)
        _write_state(tmp_path, net=-1, rows={"short": -1})
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder([]))
        assert coord.start_all(broker_net_qty=-1, oi_known=True, now=_at(15, 0)) == "resumed"
        runner = coord.sleeves["short"]
        assert runner.restored_without_stop is True
        stops = [o.stop for o in runner.broker._pending_exits
                 if o.tag == _LOSS_LIMIT_STOP_TAG]
        assert stops == [39392 + runner.daily_loss_limit // 10]
        assert runner.broker.trade_source == "real"
        runner._auto_save_session()
        assert _session(runner)["trading_mode"] == "auto"

    def test_unlabelled_runner_still_saves_its_trading_mode(self, tmp_path):
        runner = _runner(tmp_path, "perbot", _ShortOnce())
        runner.trading_mode = "auto"
        runner._auto_save_session()
        assert _session(runner)["trading_mode"] == "auto"
        assert runner.mode_label() == "auto"


class _ShortOnceB(_ShortOnce):
    """A second strategy name, so two sleeves are not deduplicated."""

    display_name = "ShortOnceB"


def _trades(runner: LiveRunner) -> list[dict]:
    return _session(runner)["broker"]["trades"]


def _status(trade: dict) -> str:
    from scripts.dashboard import real_pnl

    return real_pnl.classify(trade, 10)["status"]


class TestRealFillAttribution:
    """Item 6: real fills reach the sleeve trade the order was for."""

    def test_single_sleeve_entry_and_exit_are_real(self, tmp_path):
        # 12/07: SELL 1 filled 39310 at 09:46, the 13:43 BUY 1 filled 38898.
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        coord.start_all()
        runner = coord.sleeves["short"]

        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        entry_seq = coord._pending_order["seq"]
        assert runner.broker.entry_order_seq == entry_seq
        assert coord.note_seq_fill(entry_seq, 39310, qty=1, now=_at(9, 46),
                                   fill_dt="20261207 09:46:02")
        assert runner.broker.real_entry_price == 39310
        assert _session(runner)["broker"]["real_entry_price"] == 39310

        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        exit_seq = coord._pending_order["seq"]
        assert sent[-1].buy_sell == "BUY"
        assert coord.note_seq_fill(exit_seq, 38898, qty=1, now=_at(13, 43),
                                   fill_dt="20261207 13:43:04")

        trade = _trades(runner)[-1]
        assert trade["source"] == "real"
        assert trade["entry_order_seq"] == entry_seq
        assert trade["exit_order_seq"] == exit_seq
        assert trade["real_entry_price"] == 39310
        assert trade["real_exit_price"] == 38898
        assert trade["real_entry_dt"] == "2026-12-07 09:46:02"
        assert trade["real_exit_dt"] == "2026-12-07 13:43:04"
        assert _status(trade) == "real"

    def test_entry_fill_after_the_sim_trade_closed(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        coord.start_all()
        runner = coord.sleeves["short"]
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        entry_seq = coord._pending_order["seq"]

        # A sim exit closes the trade before the entry deal row arrives.
        runner.force_close_position("stop", "sim stop")
        assert runner.broker.position_size == 0
        assert runner.broker.trades[-1].source == "paper"

        assert coord.note_seq_fill(entry_seq, 39310, qty=1, now=_at(9, 46))
        closed = runner.broker.trades[-1]
        assert closed.real_entry_price == 39310 and closed.source == "real"

        # The exit waited for the entry fill; it goes out on the next bar.
        coord.on_1m_bar(_bar(_at(9, 47), 39300), now=_at(9, 47))
        assert sent[-1].buy_sell == "BUY"
        exit_seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(exit_seq, 39295, qty=1, now=_at(9, 48))

        trade = _trades(runner)[-1]
        assert (trade["real_entry_price"], trade["real_exit_price"]) == (39310, 39295)
        assert trade["exit_order_seq"] == exit_seq
        assert _status(trade) == "real"

    def test_netted_order_stamps_seq_without_price(self, tmp_path):
        # #493 Option B: a 2-lot shared fill allocates 1 lot to each sleeve
        # and stamps the broker fill price. The old "seq without price /
        # missing" record was the double-count / under-count bug.
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _ShortOnceB()},
                       real=("a", "b"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert (sent[-1].buy_sell, sent[-1].qty) == ("SELL", 2)
        entry_seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(entry_seq, 39310, qty=2, now=_at(9, 46))

        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert (sent[-1].buy_sell, sent[-1].qty) == ("BUY", 2)
        exit_seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(exit_seq, 38898, qty=2, now=_at(13, 43))

        for sid in ("a", "b"):
            trade = _trades(coord.sleeves[sid])[-1]
            assert trade["entry_order_seq"] == entry_seq, sid
            assert trade["exit_order_seq"] == exit_seq, sid
            assert trade["real_lots"] == 1, sid
            assert trade["real_entry_price"] == 39310 and trade["real_exit_price"] == 38898, sid
            assert trade["source"] == "real", sid
            assert _status(trade) == "real", sid

    def test_rejected_order_unstamps_and_the_resend_is_priced(self, tmp_path):
        # #603: a 0-fill entry reject flattens the sim and does not re-send
        # until the strategy goes flat and gives a new entry signal.
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _Scripted({1: "short", 3: "short"})},
                       real=("short",), executor=_recorder(sent))
        coord.start_all()
        runner = coord.sleeves["short"]
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        first = coord._pending_order["seq"]
        assert coord.note_order_rejected(first, now=_at(9, 45))
        assert runner.broker.entry_order_seq == ""
        assert runner.broker.position_size == 0

        coord.on_1m_bar(_bar(_at(9, 46)), now=_at(9, 46))
        assert coord._pending_order is None
        assert len(sent) == 1

        coord.on_1m_bar(_bar(_at(9, 47)), now=_at(9, 47))
        second = coord._pending_order["seq"]
        assert second != first and sent[-1].buy_sell == "SELL"
        assert coord.note_seq_fill(second, 39310, qty=1, now=_at(9, 48))
        assert runner.broker.entry_order_seq == second
        assert runner.broker.real_entry_price == 39310

    def test_exit_after_a_restart_is_priced(self, tmp_path):
        _write_sleeve_session(tmp_path, "short", -1)
        _write_state(tmp_path, net=-1, rows={"short": -1})
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        assert coord.start_all(broker_net_qty=-1, oi_known=True, now=_at(11, 0)) == "resumed"
        coord.on_1m_bar(_bar(_at(11, 1)), now=_at(11, 1))
        assert sent == []

        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        seq = coord._pending_order["seq"]
        assert sent[-1].buy_sell == "BUY"
        assert coord.note_seq_fill(seq, 38898, qty=1, now=_at(13, 43))

        trade = _trades(coord.sleeves["short"])[-1]
        assert trade["exit_order_seq"] == seq
        assert trade["real_exit_price"] == 38898
        # The entry came from an older file without a price: estimated.
        assert _status(trade) == "estimated"

    def test_deal_row_price_and_time_reach_the_sleeve(self, tmp_path):
        from scripts.run_portfolio import handle_portfolio_new_data
        from src.live.fill_report import RealFillTracker
        from tests.test_portfolio_live_fills import SEQ, _deal_row
        from tests.test_portfolio_live_fills import _bar as _fill_bar
        from tests.test_portfolio_live_fills import _coord as _fill_coord

        coord = _fill_coord(tmp_path, lambda intent: SEQ)
        assert coord.on_1m_bar(_fill_bar()) is not None
        tracker = RealFillTracker()
        tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")
        handle_portfolio_new_data(coord, tracker, None, _deal_row(SEQ, "41012.000000"))

        broker = coord.sleeves["sleeve"].broker
        assert coord.current_real_net_qty == 1
        assert broker.entry_order_seq == SEQ
        assert broker.real_entry_price == 41012
        assert broker.real_entry_dt == "2026-12-01 09:01:02"

    def test_paper_portfolio_stamps_nothing(self, tmp_path):
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",), mode="paper")
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        trade = _trades(coord.sleeves["short"])[-1]
        assert trade["entry_order_seq"] == "" and trade["exit_order_seq"] == ""
        assert trade["source"] == "paper" and _status(trade) == ""


def _net_orders(tmp_path: Path) -> list[dict]:
    from src.portfolio.coordinator import NET_ORDERS_FILENAME

    path = tmp_path / "portfolio" / NET_ORDERS_FILENAME
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


class TestLateDealAfterOpenInterest:
    """Item 7: a deal row after the OpenInterest confirm re-prices the booking."""

    def _short_entry(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        return coord, sent, coord._pending_order["seq"]

    def test_entry_confirmed_by_oi_then_priced_by_its_deal_row(self, tmp_path):
        coord, sent, seq = self._short_entry(tmp_path)
        assert coord.reconcile_account_net(-1, now=_at(9, 46)) is True
        assert coord.current_real_net_qty == -1
        assert coord._avg_real_entry_price == 39392          # the price hint
        booked = _net_orders(tmp_path)[-1]
        assert (booked["price_source"], booked["fill_price"], booked["fill_qty"]) == (
            "estimate", 39392, 1)

        assert coord.note_late_deal(seq, 39310, qty=1, fill_dt="20261207 09:46:02",
                                    now=_at(9, 46)) is True
        assert coord._avg_real_entry_price == 39310
        assert _read_state(tmp_path)["avg_real_entry_price"] == 39310
        runner = coord.sleeves["short"]
        assert runner.broker.real_entry_price == 39310
        late = _net_orders(tmp_path)[-1]
        assert late["event"] == "late_fill" and late["seq_no"] == seq
        assert (late["fill_price"], late["fill_qty"], late["fill_time"]) == (
            39310, 1, "2026-12-07 09:46:02")
        assert late["booked_price"] == 39392
        # The same row again (a login replay) changes nothing.
        assert coord.note_late_deal(seq, 39310, qty=1, now=_at(9, 47)) is False

        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert coord.note_seq_fill(coord._pending_order["seq"], 38898, qty=1,
                                   now=_at(13, 43))
        cost = coord.risk_cfg.cost_per_rt_twd
        assert coord._realized_net_pnl_twd == (39310 - 38898) * 10 - cost
        assert _status(_trades(runner)[-1]) == "real"

    def test_exit_confirmed_by_oi_then_priced_by_its_deal_row(self, tmp_path):
        coord, sent, seq = self._short_entry(tmp_path)
        assert coord.note_seq_fill(seq, 39310, qty=1, now=_at(9, 46))
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        exit_seq = coord._pending_order["seq"]
        assert coord.reconcile_account_net(0, now=_at(13, 43)) is True
        cost = coord.risk_cfg.cost_per_rt_twd
        assert coord._realized_net_pnl_twd == (39310 - 38942) * 10 - cost
        throttle_pnl = coord.overlay.cumulative_realized_pnl_twd

        assert coord.note_late_deal(exit_seq, 38898, qty=1, now=_at(13, 44))
        assert coord._realized_net_pnl_twd == (39310 - 38898) * 10 - cost
        assert coord.overlay.cumulative_realized_pnl_twd == throttle_pnl + 440
        saved = _read_state(tmp_path)["overlay"]["cumulative_realized_pnl_twd"]
        assert saved == round(throttle_pnl + 440, 2)
        late = _net_orders(tmp_path)[-1]
        assert late["event"] == "late_fill" and late["realized_correction_twd"] == 440

        trade = _trades(coord.sleeves["short"])[-1]
        assert (trade["real_entry_price"], trade["real_exit_price"]) == (39310, 38898)
        assert _status(trade) == "real"

    def test_a_deal_priced_booking_is_not_repriced(self, tmp_path):
        coord, sent, seq = self._short_entry(tmp_path)
        assert coord.note_seq_fill(seq, 39310, qty=1, now=_at(9, 46),
                                   fill_dt="20261207 09:46:02")
        booked = _net_orders(tmp_path)[-1]
        assert (booked["price_source"], booked["fill_price"], booked["fill_qty"],
                booked["fill_time"]) == ("deal", 39310, 1, "2026-12-07 09:46:02")
        assert coord.note_late_deal(seq, 39000, qty=1, now=_at(9, 47)) is False
        assert coord.note_late_deal("unknown", 39000, qty=1, now=_at(9, 47)) is False
        assert coord._avg_real_entry_price == 39310

    def test_deal_row_after_oi_confirm_goes_through_the_live_handler(self, tmp_path):
        from scripts.run_portfolio import handle_portfolio_new_data
        from src.live.fill_report import RealFillTracker
        from tests.test_portfolio_live_fills import SEQ, _deal_row
        from tests.test_portfolio_live_fills import _bar as _fill_bar
        from tests.test_portfolio_live_fills import _coord as _fill_coord

        coord = _fill_coord(tmp_path, lambda intent: SEQ)
        assert coord.on_1m_bar(_fill_bar()) is not None
        assert coord.reconcile_account_net(1) is True
        assert coord._avg_real_entry_price == 41005

        tracker = RealFillTracker()
        tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")
        handle_portfolio_new_data(coord, tracker, None, _deal_row(SEQ, "41012.000000"))

        assert coord._avg_real_entry_price == 41012
        assert coord.sleeves["sleeve"].broker.real_entry_price == 41012
        late = _net_orders(tmp_path)[-1]
        assert (late["event"], late["fill_price"], late["fill_time"]) == (
            "late_fill", 41012, "2026-12-01 09:01:02")


class TestOrderNotices:
    """Item 8: Discord posts for an order sent and its fill, per-bot layout
    and priority (owner option A, #436)."""

    def test_sent_and_filled_posts_are_per_bot_priority(self, tmp_path):
        from scripts.run_portfolio import bind_portfolio_order_notices

        posted: list[tuple[str, bool]] = []
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        bind_portfolio_order_notices(
            coord, lambda msg, priority=False: posted.append((msg, priority)))
        coord.start_all()

        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        seq = coord._pending_order["seq"]
        assert len(posted) == 1
        text = posted[0][0]
        assert text.startswith("📤 **委託送出 Order Sent**")
        assert "策略 Strategy: `short` (_ShortOnce) 進場 entry" in text
        assert "方向: **SELL**" in text and "數量 Qty: 1" in text
        assert "淨部位 Net: +0 → -1" in text and f"委託編號: `{seq}`" in text

        coord.note_seq_fill(seq, 39310, qty=1, now=_at(9, 46))
        text = posted[-1][0]
        assert text.startswith("✅ **成交確認 Fill Confirmed** (帳戶開倉 account open) @**39,310**\n")
        assert "(est.)" not in text and "`short` (_ShortOnce) 進場 entry" in text

        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        exit_seq = coord._pending_order["seq"]
        assert "`short` (_ShortOnce) 出場 exit" in posted[-1][0]
        assert coord.reconcile_account_net(0, now=_at(13, 43)) is True
        assert posted[-1][0].startswith(
            "✅ **成交確認 Fill Confirmed** (帳戶平倉 account close) @**38,942** (est.)")
        assert coord.note_late_deal(exit_seq, 38898, qty=1, now=_at(13, 44))
        text = posted[-1][0]
        assert text.startswith("🔁 **成交價更正 Fill Price Correction** (帳戶平倉 account close) "
                               "@**38,898** (原估 est. was 38,942)")
        assert "`short` (_ShortOnce) 出場 exit" in text and exit_seq in text
        assert [p for _, p in posted] == [True] * len(posted)
        assert len(posted) == 5

    def test_paper_portfolio_posts_nothing(self, tmp_path):
        posted: list[str] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",), mode="paper")
        coord._order_notify = posted.append
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert coord.current_real_net_qty == 0
        assert posted == []

    def test_a_notice_failure_does_not_stop_the_order(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))

        def _down(msg):
            raise RuntimeError("discord down")

        coord._order_notify = _down
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert coord._pending_order is not None
        assert coord.note_seq_fill(coord._pending_order["seq"], 39310, qty=1, now=_at(9, 46))
        assert coord.current_real_net_qty == -1


class TestStateWriteRetry:
    """A reader holding portfolio_state.json open fails os.replace on Windows."""

    @staticmethod
    def _flaky_replace(monkeypatch, failures: int):
        import src.portfolio.coordinator as coordinator

        real = coordinator.os.replace
        calls: list[str] = []
        sleeps: list[float] = []

        def _replace(src, dst):
            calls.append(str(dst))
            if len(calls) <= failures:
                raise PermissionError(13, "Access is denied")
            real(src, dst)

        monkeypatch.setattr(coordinator.os, "replace", _replace)
        monkeypatch.setattr(coordinator.time, "sleep", sleeps.append)
        return calls, sleeps

    def test_a_short_sharing_failure_is_retried(self, tmp_path, monkeypatch):
        target = tmp_path / STATE_FILENAME
        calls, sleeps = self._flaky_replace(monkeypatch, failures=2)
        _atomic_write_json(target, {"current_real_net_qty": -1})
        assert len(calls) == 3
        assert sleeps == [0.02, 0.03]
        assert json.loads(target.read_text(encoding="utf-8")) == {"current_real_net_qty": -1}

    def test_the_retry_is_bounded_and_then_raises(self, tmp_path, monkeypatch):
        target = tmp_path / STATE_FILENAME
        _atomic_write_json(target, {"current_real_net_qty": 0})
        calls, sleeps = self._flaky_replace(monkeypatch, failures=99)
        with pytest.raises(PermissionError):
            _atomic_write_json(target, {"current_real_net_qty": -1})
        assert len(calls) == 4
        assert sum(sleeps) <= 0.1
        assert json.loads(target.read_text(encoding="utf-8")) == {"current_real_net_qty": 0}
        assert [p.name for p in tmp_path.iterdir()] == [STATE_FILENAME]

    def test_persist_state_warns_in_the_process_log(self, tmp_path, monkeypatch, caplog):
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder([]))
        coord.start_all()
        coord.persist_state(now=_at(8, 59))
        before = (tmp_path / "portfolio" / STATE_FILENAME).read_bytes()
        status: list[str] = []
        coord.on("on_status", status.append)
        self._flaky_replace(monkeypatch, failures=99)

        with caplog.at_level("WARNING", logger="src.portfolio.coordinator"):
            coord.persist_state(now=_at(9, 0))

        warned = [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]
        assert any("portfolio_state.json not saved" in m for m in warned)
        assert any("portfolio_state.json not saved" in m for m in status)
        assert (tmp_path / "portfolio" / STATE_FILENAME).read_bytes() == before


def _boom(*_args, **_kwargs):
    raise RuntimeError("attribution bug")


class TestRecordsNeverBreakTheOrderPath:
    """Sleeve attribution and notices must not raise into an order or a fill."""

    def _short(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        coord.start_all()
        return coord, sent

    def test_an_attribution_failure_still_arms_pending(self, tmp_path, monkeypatch):
        import src.portfolio.coordinator as coordinator

        coord, sent = self._short(tmp_path)
        monkeypatch.setattr(coordinator, "plan_order_legs", _boom)
        status: list[str] = []
        coord.on("on_status", status.append)

        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert [(i.buy_sell, i.qty) for i in sent] == [("SELL", 1)]
        assert coord._pending_order is not None
        assert coord._pending_order["seq"] == "2315627400001"
        assert coord.guard.fill_pending is True
        assert any("sleeve attribution failed" in m for m in status)

        # The next bar is gated by the pending order: no second SELL.
        coord.on_1m_bar(_bar(_at(9, 46)), now=_at(9, 46))
        coord.rebalance(price_hint=39390, now=_at(9, 46))
        assert len(sent) == 1
        assert coord.note_seq_fill("2315627400001", 39310, qty=1, now=_at(9, 47))
        assert coord.current_real_net_qty == -1 and coord._pending_order is None

    def test_a_fill_price_failure_still_books_and_clears_the_gate(self, tmp_path, monkeypatch):
        coord, sent = self._short(tmp_path)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        seq = coord._pending_order["seq"]
        monkeypatch.setattr(coord, "_price_order_legs", _boom)
        monkeypatch.setattr(coord, "_notify_fill_confirmed", _boom)
        assert coord.note_seq_fill(seq, 39310, qty=1, now=_at(9, 46))
        assert coord.current_real_net_qty == -1
        assert coord._pending_order is None and coord.guard.fill_pending is False
        coord.on_1m_bar(_bar(_at(9, 47)), now=_at(9, 47))
        assert len(sent) == 1

    def test_a_reject_unwind_failure_still_clears_the_gate(self, tmp_path, monkeypatch):
        coord, sent = self._short(tmp_path)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        seq = coord._pending_order["seq"]
        monkeypatch.setattr(coord, "_unwind_order_legs", _boom)
        assert coord.note_order_rejected(seq, now=_at(9, 45))
        assert coord._pending_order is None and coord.guard.fill_pending is False
        assert coord.current_real_net_qty == 0

    def test_a_late_deal_failure_does_not_escape_the_deal_handler(self, tmp_path, monkeypatch):
        from scripts.run_portfolio import handle_portfolio_new_data
        from src.live.fill_report import RealFillTracker
        from tests.test_portfolio_live_fills import SEQ, _deal_row
        from tests.test_portfolio_live_fills import _bar as _fill_bar
        from tests.test_portfolio_live_fills import _coord as _fill_coord

        coord = _fill_coord(tmp_path, lambda intent: SEQ)
        assert coord.on_1m_bar(_fill_bar()) is not None
        assert coord.reconcile_account_net(1) is True
        monkeypatch.setattr(coord, "note_late_deal", _boom)
        tracker = RealFillTracker()
        tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")
        handle_portfolio_new_data(coord, tracker, None, _deal_row(SEQ, "41012.000000"))
        assert coord.current_real_net_qty == 1


class _Scripted(BacktestStrategy):
    """Acts on the bars its plan names: bar number -> long / short / exit."""

    display_name = "Scripted"
    kline_type = 0
    kline_minute = 1

    def __init__(self, plan: dict) -> None:
        self.plan = dict(plan)
        self.n = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        self.n += 1
        act = self.plan.get(self.n)
        if act == "long" and broker.position_size == 0:
            broker.entry("L", OrderSide.LONG, qty=1)
        elif act == "short" and broker.position_size == 0:
            broker.entry("S", OrderSide.SHORT, qty=1)
        elif act == "exit" and broker.position_size > 0:
            broker.close("L", tag="X")


class _ScriptedA(_Scripted):
    display_name = "ScriptedA"


class _ScriptedB(_Scripted):
    display_name = "ScriptedB"


class TestCrossSleeveReversal:
    """Real sleeve A exits long while B enters short on the same bar."""

    def test_close_half_prices_a_and_open_half_prices_b(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"a": _ScriptedA({1: "long", 3: "exit"}),
                                  "b": _ScriptedB({3: "short"})},
                       real=("a", "b"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 0)), now=_at(9, 0))
        coord.on_1m_bar(_bar(_at(9, 1)), now=_at(9, 1))
        entry_seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(entry_seq, 39000, qty=1, now=_at(9, 2))

        coord.on_1m_bar(_bar(_at(9, 2)), now=_at(9, 2))
        coord.on_1m_bar(_bar(_at(9, 3)), now=_at(9, 3))
        assert [(i.buy_sell, i.target_net_qty) for i in sent[1:]] == [("SELL", 0)]
        close_seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(close_seq, 39010, qty=1, now=_at(9, 4))

        coord.on_1m_bar(_bar(_at(9, 4)), now=_at(9, 4))
        assert [(i.buy_sell, i.target_net_qty) for i in sent[2:]] == [("SELL", -1)]
        open_seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(open_seq, 39020, qty=1, now=_at(9, 5))
        assert coord.current_real_net_qty == -1

        a = _trades(coord.sleeves["a"])[-1]
        assert (a["entry_order_seq"], a["exit_order_seq"]) == (entry_seq, close_seq)
        assert (a["real_entry_price"], a["real_exit_price"]) == (39000, 39010)
        assert _status(a) == "real"
        b = _session(coord.sleeves["b"])["broker"]
        assert b["position_side"] == "SHORT"
        assert (b["entry_order_seq"], b["real_entry_price"]) == (open_seq, 39020)


class _LongOnce(_ShortOnce):
    """Goes long on its first bar and holds."""

    display_name = "LongOnce"

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and not self.done:
            broker.entry("LongEntry", OrderSide.LONG, qty=1)
            self.done = True


class TestSharedEntryStopReference:
    """#436 item 2: a shared order's deal price is the stop reference."""

    def _shared(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _ShortOnceB()},
                       real=("a", "b"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert (sent[-1].buy_sell, sent[-1].qty) == ("SELL", 2)
        return coord, sent, coord._pending_order["seq"]

    def test_shared_entry_fill_is_the_stop_reference(self, tmp_path):
        coord, _sent, seq = self._shared(tmp_path)
        for sid in ("a", "b"):
            assert coord.sleeves[sid].broker.effective_entry_price() == 39392
        assert coord.note_seq_fill(seq, 39310, qty=2, now=_at(9, 46))
        for sid in ("a", "b"):
            broker = coord.sleeves[sid].broker
            assert broker.effective_entry_price() == 39310, sid
            # #493: both sleeves received a filled lot, so each carries the
            # broker fill. Stop level stays the deal price, as on master.
            assert broker.real_entry_price == 39310, sid
            assert broker.real_lots == 1, sid
            assert _session(coord.sleeves[sid])["broker"]["net_fill_price"] == 39310

    def test_first_deal_wins_and_estimates_never_count(self, tmp_path):
        coord, _sent, seq = self._shared(tmp_path)
        assert coord.note_seq_fill(seq, 0, qty=1, now=_at(9, 46))
        assert coord.sleeves["a"].broker.effective_entry_price() == 39392
        assert coord.note_seq_fill(seq, 39300, qty=1, now=_at(9, 46))
        assert coord.sleeves["a"].broker.effective_entry_price() == 39300

    def test_exit_records_stay_missing(self, tmp_path):
        # #493: a fully filled 2-lot shared order prices both sleeve trades.
        coord, sent, seq = self._shared(tmp_path)
        assert coord.note_seq_fill(seq, 39310, qty=2, now=_at(9, 46))
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        exit_seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(exit_seq, 38898, qty=2, now=_at(13, 43))
        for sid in ("a", "b"):
            broker = coord.sleeves[sid].broker
            assert broker.net_fill_price == 0 and broker.effective_entry_price() == 0
            trade = _trades(coord.sleeves[sid])[-1]
            assert trade["real_entry_price"] == 39310 and trade["real_exit_price"] == 38898
            assert trade["real_lots"] == 1 and _status(trade) == "real"
            assert "net_fill_price" not in trade

    def test_netted_to_zero_sleeves_keep_the_sim_entry(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _LongOnce()},
                       real=("a", "b"), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert sent == []
        assert coord.sleeves["a"].broker.effective_entry_price() == 39392
        assert coord.sleeves["b"].broker.effective_entry_price() == 39392

    def test_paper_sleeve_in_the_same_bar_keeps_the_sim_entry(self, tmp_path):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _ShortOnceB()},
                       real=("a",), executor=_recorder(sent))
        coord.start_all()
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(seq, 39310, qty=1, now=_at(9, 46))
        assert coord.sleeves["a"].broker.real_entry_price == 39310
        assert coord.sleeves["b"].broker.effective_entry_price() == 39392
