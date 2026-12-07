"""Sleeve records and restart safety for the portfolio coordinator (#432).

On 2026-12-07 the real ShortOnly sleeve went short at 09:46 and was
flattened by the 13:43 session-end close. ``portfolio_state.json`` was
right; the sleeve's ``session.json`` still said SHORT 1 and ``paper``,
and no real price or seq reached the sleeve trade.
"""

from __future__ import annotations

from datetime import datetime
from pathlib import Path

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.live.session_store import load_session
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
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

