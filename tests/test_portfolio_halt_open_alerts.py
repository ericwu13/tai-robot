"""Halt alerts while a real portfolio position stays open (#604).

The halt itself is unchanged: no tick stop, no rebalance, no session-end
order. These tests drive the coordinator through bars, ticks, fills and
the halt path, and they assert the executor is not called after the halt.
"""

from __future__ import annotations

import json
from datetime import datetime, timedelta
from pathlib import Path

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar
from src.portfolio.coordinator import STATE_FILENAME, PortfolioCoordinator
from src.portfolio.models import NetOrderIntent, PortfolioRiskConfig, SleeveSpec
from src.portfolio.notices import ORDER_FAILED_REMINDER_S


class _AlwaysLong1m(BacktestStrategy):
    display_name = "AlwaysLong1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


class _ExitOnDrop1m(BacktestStrategy):
    display_name = "ExitOnDrop1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.close >= 41000:
            broker.entry("Long", OrderSide.LONG, qty=1)
            broker.exit("SL", "Long", stop=40900)
        elif broker.position_size > 0 and bar.close < 40950:
            broker.close("Long", "SignalExit")


def _bar(when: datetime, close: int = 41005) -> Bar:
    return Bar("TMF00", when, close - 5, close + 5, close - 15, close, 50, 60)


def _tick(coord: PortfolioCoordinator, when: datetime, price: int = 41000):
    return coord.on_tick(
        price, qty=1, tick_dt=when.strftime("%Y-%m-%d %H:%M:%S"), now=when,
    )


def _make_coord(tmp_path: Path, strategy: BacktestStrategy, *, book_fill: bool = True):
    sent: list[NetOrderIntent] = []
    notes: list[tuple[str, bool]] = []

    def _exec(intent: NetOrderIntent) -> str:
        sent.append(intent)
        return f"SEQ-{len(sent)}"

    holder: dict = {}

    def _wrapped(intent: NetOrderIntent):
        seq = _exec(intent)
        if seq and book_fill:
            holder["coord"].acknowledge_simulated_fill()
        return seq

    spec = SleeveSpec(
        "s", strategy.display_name, family="pullback_long", execution_mode="real",
    )
    runner = LiveRunner(
        strategy=strategy,
        symbol="TMF00",
        point_value=10,
        log_dir=str(tmp_path / "live"),
        bot_name="s",
    )
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2, daily_loss_limit_ntd=5000,
            enable_regime_overlay=False,
        ),
        specs=[spec],
        sleeves={"s": runner},
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=_wrapped,
    )
    holder["coord"] = coord
    coord.start_all()
    coord._discord_notify = lambda msg, priority=False: notes.append((msg, priority))
    return coord, sent, notes


def _open_long(coord, when: datetime, *, book_fill: bool = True) -> None:
    coord.on_1m_bar(_bar(when), now=when)
    if not book_fill:
        seq = coord._pending_order["seq"]
        assert coord.note_seq_fill(seq, 41000, now=when) is True
    assert coord.current_real_net_qty == 1


def _halt(coord) -> None:
    coord.guard.on_position_unknown("position_unknown: open book")
    assert coord.guard.halted is True


def _reminders(notes: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    return [row for row in notes if "HALT reminder:" in row[0]]


def _skips(notes: list[tuple[str, bool]]) -> list[tuple[str, bool]]:
    return [row for row in notes if "SESSION-END CLOSE DID NOT RUN" in row[0]]


def test_halted_open_book_repeats_every_reminder_window(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _ExitOnDrop1m())
    t0 = datetime(2026, 12, 3, 9, 0)
    _open_long(coord, t0)
    sent.clear()
    _halt(coord)
    assert len(notes) == 1
    assert notes[0][1] is True

    assert _tick(coord, t0) is None
    assert _tick(coord, t0 + timedelta(minutes=5)) is None
    assert len(notes) == 1
    assert _tick(coord, t0 + timedelta(minutes=15)) is None
    assert _tick(coord, t0 + timedelta(minutes=31)) is None

    reminders = _reminders(notes)
    assert len(notes) == 3
    assert len(reminders) == 2
    for text, priority in reminders:
        assert priority is True
        assert "book +1" in text
        assert "40900" in text
        assert coord.guard.halt_reason in text
        assert "by hand" in text.lower()
    assert sent == []
    assert coord.current_real_net_qty == 1
    assert coord.sleeves["s"].broker.position_size == 1


def test_hundred_ticks_inside_one_window_keep_the_first_alert(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    t0 = datetime(2026, 12, 3, 9, 0)
    _open_long(coord, t0)
    sent.clear()
    _halt(coord)
    for i in range(100):
        assert _tick(coord, t0 + timedelta(seconds=i)) is None
    assert len(notes) == 1
    assert _reminders(notes) == []
    assert sent == []


def test_halted_while_flat_keeps_the_single_alert(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    t0 = datetime(2026, 12, 3, 9, 0)
    _halt(coord)
    assert coord.current_real_net_qty == 0
    assert len(notes) == 1
    assert _tick(coord, t0) is None
    assert _tick(coord, t0 + timedelta(minutes=15)) is None
    assert _tick(coord, t0 + timedelta(minutes=31)) is None
    assert len(notes) == 1
    assert _reminders(notes) == []
    assert sent == []


def test_reminders_stop_when_the_halt_clears(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    t0 = datetime(2026, 12, 3, 9, 0)
    _open_long(coord, t0)
    sent.clear()
    _halt(coord)
    assert _tick(coord, t0) is None
    assert _tick(coord, t0 + timedelta(minutes=15)) is None
    assert len(_reminders(notes)) == 1
    coord.guard.clear_halt()
    assert coord.guard.halted is False
    before = len(notes)
    assert _tick(coord, t0 + timedelta(minutes=31)) is None
    assert _tick(coord, t0 + timedelta(minutes=46)) is None
    assert len(notes) == before
    assert sent == []


def test_reminders_stop_when_the_late_exit_fill_flattens_the_book(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _ExitOnDrop1m(), book_fill=False)
    t0 = datetime(2026, 12, 3, 9, 0)
    _open_long(coord, t0, book_fill=False)
    sent.clear()
    dropped = t0 + timedelta(minutes=10)
    exit_intent = _tick(coord, dropped, price=40000)
    assert exit_intent is not None and exit_intent.buy_sell == "SELL"
    assert coord.current_real_net_qty == 1
    exit_seq = coord._pending_order["seq"]
    sent_after_exit = len(sent)
    _halt(coord)
    assert _tick(coord, dropped) is None
    assert _tick(coord, dropped + timedelta(minutes=15)) is None
    assert len(_reminders(notes)) == 1
    assert coord.note_seq_fill(exit_seq, 40000, now=dropped + timedelta(minutes=16)) is True
    assert coord.current_real_net_qty == 0
    assert coord.guard.halted is True
    before = len(notes)
    assert _tick(coord, dropped + timedelta(minutes=31)) is None
    assert _tick(coord, dropped + timedelta(minutes=46)) is None
    assert len(notes) == before
    assert len(sent) == sent_after_exit


def test_new_halt_episode_restarts_the_reminder_cadence(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    t0 = datetime(2026, 12, 3, 9, 0)
    _open_long(coord, t0)
    sent.clear()
    _halt(coord)
    assert _tick(coord, t0) is None
    assert _tick(coord, t0 + timedelta(minutes=15)) is None
    assert len(_reminders(notes)) == 1
    coord.guard.clear_halt()
    later = t0 + timedelta(minutes=16)
    _halt(coord)
    halt_alerts = [row for row in notes if "UNCONFIRMED" in row[0]]
    assert len(halt_alerts) == 2
    assert _tick(coord, later) is None
    assert _tick(coord, later + timedelta(minutes=5)) is None
    assert len(_reminders(notes)) == 1
    assert _tick(coord, later + timedelta(minutes=15)) is None
    assert len(_reminders(notes)) == 2
    assert sent == []


def test_non_due_ticks_do_not_build_or_send_a_reminder(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    t0 = datetime(2026, 12, 3, 9, 0)
    _open_long(coord, t0)
    sent.clear()
    _halt(coord)
    assert _tick(coord, t0) is None

    def _boom(*_args, **_kwargs):
        raise AssertionError("non-due tick built or sent a halt reminder")

    coord._halted_open_position_reminder_text = _boom
    coord._notify_priority = _boom
    for i in range(1, 20):
        assert _tick(coord, t0 + timedelta(minutes=1, seconds=i)) is None
    assert len(notes) == 1
    assert sent == []


def test_failed_reminder_retries_on_the_next_tick(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    t0 = datetime(2026, 12, 3, 9, 0)
    _open_long(coord, t0)
    sent.clear()
    _halt(coord)
    assert _tick(coord, t0) is None

    def _down(msg: str, priority: bool = False) -> None:
        raise RuntimeError("discord down")

    coord._discord_notify = _down
    due = t0 + timedelta(seconds=ORDER_FAILED_REMINDER_S)
    assert _tick(coord, due) is None
    assert _reminders(notes) == []
    coord._discord_notify = lambda msg, priority=False: notes.append((msg, priority))
    assert _tick(coord, due + timedelta(seconds=1)) is None
    assert len(_reminders(notes)) == 1
    assert _tick(coord, due + timedelta(seconds=2)) is None
    assert len(_reminders(notes)) == 1
    assert sent == []


def test_session_end_skip_alerts_once_per_session_on_ticks_and_resume(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    opened = datetime(2026, 12, 3, 4, 50)
    _open_long(coord, opened)
    sent.clear()
    _halt(coord)
    halt_count = len(notes)

    night_ticks = [
        datetime(2026, 12, 3, 4, 58, 0),
        datetime(2026, 12, 3, 4, 58, 20),
        datetime(2026, 12, 3, 4, 59, 0),
        datetime(2026, 12, 3, 4, 59, 40),
    ]
    for when in night_ticks:
        assert _tick(coord, when) is None
    assert coord.flatten_session_end_after_resume(
        now=datetime(2026, 12, 3, 4, 59, 50),
    ) is None
    for when in night_ticks:
        assert _tick(coord, when) is None
    night_skips = _skips(notes)
    assert len(night_skips) == 1
    assert night_skips[0][1] is True
    assert "book +1" in night_skips[0][0]
    assert "still open" in night_skips[0][0].lower()

    day_ticks = [
        datetime(2026, 12, 3, 13, 43, 0),
        datetime(2026, 12, 3, 13, 43, 30),
        datetime(2026, 12, 3, 13, 44, 0),
        datetime(2026, 12, 3, 13, 44, 45),
    ]
    for when in day_ticks:
        assert _tick(coord, when) is None
    assert coord.flatten_session_end_after_resume(
        now=datetime(2026, 12, 3, 13, 44, 50),
    ) is None
    assert len(_skips(notes)) == 2
    assert _skips(notes)[1][1] is True
    assert sent == []
    assert coord.current_real_net_qty == 1
    assert len(notes) >= halt_count + 2
    raw = json.loads((tmp_path / "portfolio" / STATE_FILENAME).read_text(encoding="utf-8"))
    blob = json.dumps(raw)
    assert "halt_session_end_skip" not in blob
    assert "halt_open_pos_alert" not in blob


def test_session_end_skip_is_silent_when_the_halted_book_is_flat(tmp_path):
    coord, sent, notes = _make_coord(tmp_path, _AlwaysLong1m())
    _halt(coord)
    close = datetime(2026, 12, 3, 13, 43)
    assert _tick(coord, close) is None
    assert coord.flatten_session_end_after_resume(now=close) is None
    assert _skips(notes) == []
    assert len(notes) == 1
    assert sent == []
