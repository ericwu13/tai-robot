"""Bot-side integration tests for Branch 3 Streaming Signal Architecture.

Covers:
1. Sub-second LocalPushServer -> LocalPushClient -> plain LiveRunner.on_streaming_poll():
   - immediate mid-bar risk_off flatten & news_idle suppression + clear recovery
   - directional conflicting_leg scope (bearish risk_off keeps short leg alive)
   - duck-typing invariant: plain LiveRunner does NOT define `on_status_poll`
2. Plain LiveRunner file fallback: signal.json + events.json macro calendar sit-out.
3. COM-thread-safe SKQuoteLibEvent.OnNotifyBest5LONG -> _best5_queue -> main-thread
   parse_com_best5_args -> MicrostructureMonitor -> LiveRunner.on_microstructure_event.
4. Optional DAY-close intraday regime reclassification (classify_day_session=True vs False).
"""

from __future__ import annotations

import json
import time
from datetime import datetime, timedelta, timezone

import pytest

import run_backtest as rb
from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner, LiveState
from src.market_data.models import Bar
from src.news.signal_file import write_signal
from src.news.streaming.bus import LocalPushServer, SignalEvent
from src.news.streaming.microstructure import (
    MicrostructureConfig,
    MicrostructureMonitor,
    parse_com_best5_args,
)
from src.regime.config_loader import build_regime_config
from src.regime.switch_logic import classification_due

TZ_TPE = timezone(timedelta(hours=8))


class _MinimalStrategy(BacktestStrategy):
    display_name = "MinimalStreamTest"
    kline_type = 0
    kline_minute = 60

    def required_bars(self) -> int:
        return 2

    def on_bar(self, bar, data_store, broker: BrokerContext):
        pass


class TestPlainLiveRunnerStreamingProtection:
    def test_push_bus_subsecond_risk_off_flattens_and_clears(self, tmp_path):
        srv = LocalPushServer(host="127.0.0.1", port=0)
        srv.start()
        try:
            runner = LiveRunner(
                strategy=_MinimalStrategy(),
                symbol="TMF00",
                point_value=10,
                bot_name="plain_real_bot",
                log_dir=str(tmp_path),
            )
            # Critical duck-typing invariant: plain LiveRunner must NOT expose on_status_poll
            assert not hasattr(runner, "on_status_poll")

            runner.state = LiveState.RUNNING
            # Open a LONG position on the runner's broker
            runner._aggregated_bars.append(
                Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41050, 40980, 41020, 100, 3600)
            )
            BrokerContext(runner.broker).entry("Long", OrderSide.LONG, qty=1)
            runner.broker.on_bar_close(1, 41020, "2026-12-01 21:00")
            assert runner.broker.position_size == 1

            runner.attach_streaming_client(
                host="127.0.0.1",
                port=srv.port,
                breaker_enabled=True,
                suppress_scope="both",
            )
            try:
                # Publish a sub-second risk_off event on the local bus
                fresh = datetime.now(TZ_TPE).isoformat(timespec="seconds")
                srv.publish(
                    SignalEvent(
                        event_type="risk_off",
                        source="W2",
                        direction="bearish",
                        severity="high",
                        reason="TSM -4.2%, NQ -2.6%",
                        ts=fresh,
                        event_id="stream-ro-1",
                    )
                )
                deadline = time.monotonic() + 3.0
                lines: list[str] = []
                while time.monotonic() < deadline and not lines:
                    lines = runner.on_streaming_poll()
                    time.sleep(0.02)

                assert any("risk_off" in ln and "FLATTENED" in ln for ln in lines)
                assert runner.broker.position_size == 0
                assert runner.news_idle is True

                # Publish clear event -> entries re-enabled
                srv.publish(
                    SignalEvent(
                        event_type="clear",
                        source="MANUAL",
                        reason="all clear",
                        ts=datetime.now(TZ_TPE).isoformat(timespec="seconds"),
                        event_id="stream-clr-1",
                    )
                )
                deadline = time.monotonic() + 3.0
                lines2: list[str] = []
                while time.monotonic() < deadline and not lines2:
                    lines2 = runner.on_streaming_poll()
                    time.sleep(0.02)
                assert any("clear" in ln for ln in lines2)
                assert runner.news_idle is False
            finally:
                runner.stop(keep_position=True)
        finally:
            srv.stop()

    def test_conflicting_leg_keeps_short_position_on_bearish_risk_off(self, tmp_path):
        srv = LocalPushServer(host="127.0.0.1", port=0)
        srv.start()
        try:
            runner = LiveRunner(
                strategy=_MinimalStrategy(),
                symbol="TMF00",
                point_value=10,
                bot_name="plain_short_bot",
                log_dir=str(tmp_path),
            )
            runner.state = LiveState.RUNNING
            runner._aggregated_bars.append(
                Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41050, 40980, 41000, 100, 3600)
            )
            BrokerContext(runner.broker).entry("Short", OrderSide.SHORT, qty=1)
            runner.broker.on_bar_close(1, 41000, "2026-12-01 21:00")
            assert runner.broker.position_size == 1

            runner.attach_streaming_client(
                host="127.0.0.1",
                port=srv.port,
                breaker_enabled=True,
                suppress_scope="conflicting_leg",
            )
            try:
                srv.publish(
                    SignalEvent(
                        event_type="risk_off",
                        source="W2",
                        direction="bearish",
                        severity="high",
                        reason="Bearish crash",
                        ts=datetime.now(TZ_TPE).isoformat(timespec="seconds"),
                        event_id="stream-ro-short-1",
                    )
                )
                deadline = time.monotonic() + 3.0
                lines: list[str] = []
                while time.monotonic() < deadline and not lines:
                    lines = runner.on_streaming_poll()
                    time.sleep(0.02)
                assert any("SUPPRESSED" in ln for ln in lines)
                # Bearish crash agrees with short leg -> do NOT force-close the profitable short!
                assert runner.broker.position_size == 1
            finally:
                runner.stop(keep_position=True)
        finally:
            srv.stop()

    def test_plain_live_runner_signal_file_and_calendar_sitout(self, tmp_path):
        sig_path = tmp_path / "signal.json"
        ev_path = tmp_path / "events.json"
        now = datetime(2026, 12, 1, 21, 30, tzinfo=TZ_TPE)  # Tuesday NIGHT session

        ev_path.write_text(
            json.dumps({
                "version": 1,
                "updated_at": now.isoformat(timespec="seconds"),
                "events": [
                    {
                        "name": "FOMC Rate Decision",
                        "date": "2026-12-01",
                        "sessions": ["NIGHT"],
                        "severity": "high",
                    }
                ],
            }),
            encoding="utf-8",
        )
        runner = LiveRunner(
            strategy=_MinimalStrategy(),
            symbol="TMF00",
            point_value=10,
            bot_name="plain_cal_bot",
            log_dir=str(tmp_path),
        )
        runner.state = LiveState.RUNNING
        runner.attach_streaming_client(
            host="",
            port=0,
            breaker_enabled=True,
            signal_path=str(sig_path),
            events_path=str(ev_path),
            calendar_min_severity="high",
        )
        # Calendar event activates sit-out
        lines = runner.on_streaming_poll(now=now)
        assert any("Calendar sit-out" in ln for ln in lines)
        assert runner.news_idle is True

        # After event session ends (next morning DAY session), calendar idle clears
        next_day = datetime(2026, 12, 2, 9, 30, tzinfo=TZ_TPE)
        lines2 = runner.on_streaming_poll(now=next_day)
        assert any("Calendar window ended" in ln for ln in lines2)
        assert runner.news_idle is False

        # signal.json risk_off flattens open position
        runner._aggregated_bars.append(
            Bar("TMF00", datetime(2026, 12, 2, 9, 30), 41000, 41050, 40980, 41000, 100, 3600)
        )
        BrokerContext(runner.broker).entry("Long", OrderSide.LONG, qty=1)
        runner.broker.on_bar_close(1, 41000, "2026-12-02 09:30")
        write_signal(sig_path, action="risk_off", source="W2", reason="Crash", direction="bearish", now=next_day)
        lines3 = runner.on_streaming_poll(now=next_day + timedelta(seconds=10))
        assert any("FLATTENED" in ln for ln in lines3)
        assert runner.broker.position_size == 0

    def test_replayed_stale_risk_off_is_ignored_and_fresh_applies(self, tmp_path):
        """The first drain is the ring replay a new connection receives."""
        now = datetime(2026, 12, 1, 21, 15, tzinfo=TZ_TPE)
        old = SignalEvent(
            event_type="risk_off", source="W2", direction="bearish",
            severity="high", reason="hours old",
            ts=(now - timedelta(hours=3)).isoformat(timespec="seconds"),
            event_id="replay-old",
        )
        missing = SignalEvent.from_json_line(
            '{"event_type":"risk_off","source":"W2","direction":"bearish",'
            '"reason":"no timestamp","event_id":"replay-nots"}'
        )
        assert missing is not None and missing.ts == ""
        fresh = SignalEvent(
            event_type="risk_off", source="W2", direction="bearish",
            severity="high", reason="just now",
            ts=now.isoformat(timespec="seconds"),
            event_id="replay-fresh",
        )
        client = _ScriptedPush([[old, missing], [fresh]])
        runner = _runner_with_long(tmp_path)
        runner.attach_streaming_client(
            push_client=client, breaker_enabled=True, suppress_scope="both",
        )
        lines = runner.on_streaming_poll(now=now)
        assert not any("FLATTENED" in ln or "risk_off" in ln for ln in lines)
        assert runner.broker.position_size == 1
        assert runner.news_idle is False

        lines = runner.on_streaming_poll(now=now)
        assert any("FLATTENED" in ln for ln in lines)
        assert runner.broker.position_size == 0
        assert runner.news_idle is True

    def test_stream_news_idle_keeps_stop_and_expires_with_session(self, tmp_path):
        """A same-direction short is not flattened, but its stop still fires.

        news_idle clears when the session key moves, not on a 15-minute timer.
        File-based news_idle (no stream stamp) still skips the bar.
        """
        now = datetime(2026, 12, 1, 21, 15, tzinfo=TZ_TPE)
        ev = SignalEvent(
            event_type="risk_off", source="W2", direction="bearish",
            severity="high", reason="bearish crash",
            ts=now.isoformat(timespec="seconds"),
            event_id="stream-short-stop",
        )
        runner = LiveRunner(
            strategy=_MinimalStrategy(),
            symbol="TMF00",
            point_value=10,
            bot_name="plain_stop_bot",
            log_dir=str(tmp_path),
        )
        runner.state = LiveState.RUNNING
        runner._aggregated_bars.append(
            Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41020, 40980, 41000, 100, 3600)
        )
        ctx = BrokerContext(runner.broker)
        ctx.entry("Short", OrderSide.SHORT, qty=1)
        runner.broker.on_bar_close(1, 41000, "2026-12-01 21:00")
        ctx.exit("Stop", "Short", stop=41100)
        runner._bar_index = 1
        assert runner.broker.position_size == 1

        runner.attach_streaming_client(
            push_client=_ScriptedPush([[ev]]),
            breaker_enabled=True,
            suppress_scope="conflicting_leg",
        )
        lines = runner.on_streaming_poll(now=now)
        assert any("SUPPRESSED" in ln for ln in lines)
        assert runner.news_idle is True
        assert runner.broker.position_size == 1

        def _reenter(bar, data_store, broker):
            if broker.position_size == 0:
                broker.entry("Reentry", OrderSide.LONG)

        runner.strategy.required_bars = lambda: 1
        runner.strategy.on_bar = _reenter
        runner._process_aggregated_bar(
            Bar("TMF00", datetime(2026, 12, 1, 21, 1), 41020, 41150, 41000, 41120, 80, 3600)
        )
        assert runner.broker.position_size == 0
        assert runner.broker.last_exit_type == "stop"
        assert len(runner.broker.trades) == 1
        assert runner.news_idle is True

        # Still the same NIGHT, past the 900s signal-age window.
        same = runner.on_streaming_poll(now=now + timedelta(minutes=25))
        assert runner.news_idle is True
        assert not any("expired" in ln for ln in same)

        nxt = runner.on_streaming_poll(now=datetime(2026, 12, 2, 9, 30, tzinfo=TZ_TPE))
        assert any("expired" in ln for ln in nxt)
        assert runner.news_idle is False
        assert runner._stream_manual_suppressed is False

    def test_file_news_idle_still_skips_the_bar(self, tmp_path):
        """Master's file-based news_idle returns before check_exits."""
        runner = LiveRunner(
            strategy=_MinimalStrategy(),
            symbol="TMF00",
            point_value=10,
            bot_name="file_idle_bot",
            log_dir=str(tmp_path),
        )
        runner.state = LiveState.RUNNING
        runner._aggregated_bars.append(
            Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41020, 40980, 41000, 100, 3600)
        )
        ctx = BrokerContext(runner.broker)
        ctx.entry("Short", OrderSide.SHORT, qty=1)
        runner.broker.on_bar_close(1, 41000, "2026-12-01 21:00")
        ctx.exit("Stop", "Short", stop=41100)
        runner._bar_index = 1
        runner.news_idle = True
        runner.news_idle_reason = "file breaker"
        runner._process_aggregated_bar(
            Bar("TMF00", datetime(2026, 12, 1, 21, 1), 41020, 41150, 41000, 41120, 80, 3600)
        )
        assert runner.broker.position_size == 1
        assert runner.broker.trades == []


class _ScriptedPush:
    """Each ``drain_events`` returns the next batch, then nothing.

    The first batch stands in for the replay ring a new connection gets.
    """

    def __init__(self, batches):
        self._batches = [list(batch) for batch in batches]

    def drain_events(self):
        if not self._batches:
            return []
        return self._batches.pop(0)


def _runner_with_long(tmp_path):
    runner = LiveRunner(
        strategy=_MinimalStrategy(),
        symbol="TMF00",
        point_value=10,
        bot_name="plain_replay_bot",
        log_dir=str(tmp_path),
    )
    runner.state = LiveState.RUNNING
    runner._aggregated_bars.append(
        Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41050, 40980, 41020, 100, 3600)
    )
    BrokerContext(runner.broker).entry("Long", OrderSide.LONG, qty=1)
    runner.broker.on_bar_close(1, 41020, "2026-12-01 21:00")
    assert runner.broker.position_size == 1
    return runner


class TestComBest5QueueAndDayCloseRegimeClassify:
    def test_com_best5_enqueue_and_main_thread_microstructure(self, tmp_path):
        # Clear module queue before test
        while not rb._best5_queue.empty():
            rb._best5_queue.get_nowait()

        ev_handler = rb.SKQuoteLibEvents()
        t0 = datetime(2026, 12, 1, 9, 10, tzinfo=TZ_TPE)
        # Exact 27-arg COM OnNotifyBest5LONG callback
        raw = (
            2, 10,
            4100000, 2, 4099000, 2, 4098000, 2, 4097000, 2, 4096000, 2,
            0, 0,
            4100500, 50, 4101000, 50, 4102000, 50, 4103000, 50, 4104000, 50,
            0, 0,
            0,
        )
        ev_handler.OnNotifyBest5LONG(*raw)
        assert not rb._best5_queue.empty()
        queued = rb._best5_queue.get_nowait()
        snap = parse_com_best5_args(queued, symbol="TMF00", price_scale=100.0, now=t0)
        assert snap is not None

        mon = MicrostructureMonitor(
            MicrostructureConfig(obi_threshold=0.72, obi_min_consecutive=1, obi_min_total_qty=40),
            symbol="TMF00",
        )
        micro_ev = mon.on_best5(snap)
        assert micro_ev is not None
        assert micro_ev.direction == "bearish"

        runner = LiveRunner(
            strategy=_MinimalStrategy(),
            symbol="TMF00",
            point_value=10,
            bot_name="micro_bot",
            log_dir=str(tmp_path),
        )
        runner.on_microstructure_event(micro_ev)
        assert runner.latest_microstructure_event is micro_ev

    def test_optional_day_close_regime_classification(self):
        cfg_default = build_regime_config({})
        assert cfg_default.classify_day_session is False
        cfg_optin = build_regime_config({"regime_classify_day_session": True})
        assert cfg_optin.classify_day_session is True

        # Tuesday 13:44 TPE (1 min before DAY close) after Monday NIGHT was already assessed
        day_close_window = datetime(2026, 12, 1, 13, 44, tzinfo=TZ_TPE)
        prev_night = "2026-11-30|NIGHT"

        # Default (NIGHT-only): NOT due at DAY close
        assert classification_due(day_close_window, prev_night, include_day_session=False) is None

        # Opt-in (DAY + NIGHT): fires for 2026-12-01|DAY!
        due = classification_due(day_close_window, prev_night, include_day_session=True)
        assert due is not None
        assert due.key == "2026-12-01|DAY"

        # Once 2026-12-01|DAY is assessed, stays idle through 14:30 gap and 16:00 NIGHT open
        assert classification_due(
            datetime(2026, 12, 1, 14, 30, tzinfo=TZ_TPE),
            "2026-12-01|DAY",
            include_day_session=True,
        ) is None
        assert classification_due(
            datetime(2026, 12, 1, 16, 0, tzinfo=TZ_TPE),
            "2026-12-01|DAY",
            include_day_session=True,
        ) is None

        # Fires again at 04:58 NIGHT close!
        due_night = classification_due(
            datetime(2026, 12, 2, 4, 58, tzinfo=TZ_TPE),
            "2026-12-01|DAY",
            include_day_session=True,
        )
        assert due_night is not None
        assert due_night.key == "2026-12-01|NIGHT"


class _Widget:
    def config(self, **kwargs):
        self.kwargs = kwargs

    def set(self, value):
        self.value = value

    def get(self):
        return getattr(self, "value", "")


class _Var:
    def __init__(self, value=""):
        self.value = value

    def get(self):
        return self.value

    def set(self, value):
        self.value = value


class _Root:
    def after(self, _ms, fn, *args):
        return 1

    def after_cancel(self, _token):
        return None


class _HoldClient:
    """LocalPushClient stand-in. The last instance is the one attach started."""

    latest = None

    def __init__(self, host="127.0.0.1", port=18765, **_kwargs):
        self.pending = []
        _HoldClient.latest = self

    def start(self):
        return None

    def stop(self):
        return None

    def drain_events(self):
        got, self.pending = self.pending, []
        return got


def _deploy_app(tmp_path, settings):
    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app.root = _Root()
    app.symbol_var = _Var("TMF00")
    app.pv_var = _Var("10")
    app.strategy_var = _Var("MinimalStreamTest")
    app.chart_tf_var = _Widget()
    app.trading_mode_var = _Widget()
    app.btn_deploy = _Widget()
    app.btn_api = _Widget()
    app.btn_tv = _Widget()
    app.btn_update = _Widget()
    app.symbol_combo = _Widget()
    app.strategy_combo = _Widget()
    app.chart_tf_combo = _Widget()
    app.live_log = _Widget()
    app.live_log.append = lambda *_a, **_k: None
    app._settings = settings
    app._trading_guard = type("G", (), {
        "daily_loss_limit": 0,
        "fill_pending": False,
        "to_dict": lambda self: {},
    })()
    app._quote_connected = False
    app._trading_mode = "paper"
    app._live_runner = None
    app._regime_manager = None
    app._futures_account = ""
    app._update_manual_order_buttons = lambda: None
    app._update_regime_status = lambda: None
    app._start_live_warmup = lambda: None
    app._start_main_heartbeat = lambda: None
    app._on_mode_changed = lambda *_a, **_k: None
    app.set_status = lambda _msg: None
    app._headless = False
    return app


def _risk_off(now, event_id):
    return SignalEvent(
        event_type="risk_off", source="W2", direction="bearish",
        severity="high", reason="crash",
        ts=now.isoformat(timespec="seconds"), event_id=event_id,
    )


def _hold(runner, side):
    runner._aggregated_bars.append(
        Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41050, 40980, 41000, 100, 3600)
    )
    BrokerContext(runner.broker).entry("Leg", side, qty=1)
    runner.broker.on_bar_close(1, 41000, "2026-12-01 21:00")


def test_deploy_arms_plain_breaker_only_from_its_own_switch(tmp_path, monkeypatch):
    """Global news.enabled must not flatten. Scope is this deploy's checkbox."""
    monkeypatch.setattr(rb, "project_root", str(tmp_path))
    monkeypatch.setattr(
        "src.news.streaming.bus.LocalPushClient", _HoldClient)
    now = datetime(2026, 12, 1, 21, 15, tzinfo=TZ_TPE)
    base = {
        "news_stream_enabled": True,
        "news_enabled": True,
        "news_suppress_scope": "both",
        "news_stream_host": "127.0.0.1",
        "news_stream_port": 18765,
        "news_live_runner_breaker_enabled": False,
    }
    from src.regime.state_machine import RegimeConfig

    def _finish(settings, *, regime, directional, name):
        app = _deploy_app(tmp_path, settings)
        cfg = RegimeConfig(
            enabled=True, long_strategy="TestLong", short_strategy="TestShort",
        ) if regime else None
        assert app._deploy_live_continue(
            None, _MinimalStrategy, regime, cfg,
            False, False, directional, None, "paper", name,
        ) is True
        return app._live_runner

    try:
        regime = _finish(base, regime=True, directional=False, name="regime_off")
        assert regime._push_client is None
        assert regime._stream_breaker_enabled is False
        _hold(regime, OrderSide.LONG)
        regime._push_client = _HoldClient()
        regime._push_client.pending = [_risk_off(now, "regime-ro")]
        regime.on_streaming_poll(now=now)
        assert regime.broker.position_size == 1

        plain = _finish(base, regime=False, directional=False, name="plain_off")
        assert plain._stream_breaker_enabled is False
        _hold(plain, OrderSide.LONG)
        plain._push_client.pending = [_risk_off(now, "plain-off-ro")]
        plain.on_streaming_poll(now=now)
        assert plain.broker.position_size == 1

        armed = dict(base)
        armed["news_live_runner_breaker_enabled"] = True
        armed["news_suppress_scope"] = "conflicting_leg"
        runner = _finish(armed, regime=False, directional=True, name="plain_on")
        assert runner._stream_breaker_enabled is True
        assert runner._stream_suppress_scope == "conflicting_leg"
        _hold(runner, OrderSide.SHORT)
        runner._push_client.pending = [_risk_off(now, "short-ro")]
        runner.on_streaming_poll(now=now)
        assert runner.broker.position_size == 1
        runner.broker.position_size = 0
        runner.broker.position_side = None
        _hold(runner, OrderSide.LONG)
        runner._push_client.pending = [_risk_off(now, "long-ro")]
        lines = runner.on_streaming_poll(now=now)
        assert any("FLATTENED" in ln for ln in lines)
        assert runner.broker.position_size == 0
    finally:
        rb._close_debug_log()


def test_resumed_calendar_sitout_still_runs_the_stop(tmp_path):
    """A resumed short with no bars yet still gets its stop under the calendar."""
    now = datetime(2026, 12, 1, 21, 0, tzinfo=TZ_TPE)
    ev_path = tmp_path / "events.json"
    ev_path.write_text(json.dumps({
        "version": 1,
        "updated_at": now.isoformat(timespec="seconds"),
        "events": [{
            "name": "US CPI",
            "date": "2026-12-01",
            "sessions": ["NIGHT"],
            "severity": "high",
        }],
    }), encoding="utf-8")
    first = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="resume_cal", log_dir=str(tmp_path / "a"),
    )
    _hold(first, OrderSide.SHORT)
    BrokerContext(first.broker).exit("Stop", "Leg", stop=41100)
    first._bar_index = 1
    saved = first._base_session_data()

    runner = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="resume_cal", log_dir=str(tmp_path / "b"),
    )
    runner.restore_session(saved)
    assert runner._aggregated_bars == []
    assert runner.broker.position_size == 1
    assert any(o.stop == 41100 for o in runner.broker._pending_exits)
    runner.attach_streaming_client(
        host="", port=0, breaker_enabled=True, events_path=str(ev_path),
    )
    runner.on_streaming_poll(now=now)
    assert runner.news_idle is True
    assert runner._stream_news_idle_session == "2026-12-01|NIGHT"
    assert runner.broker.position_size == 1
    runner._process_aggregated_bar(
        Bar("TMF00", datetime(2026, 12, 1, 21, 1), 41020, 41150, 41000, 41120, 80, 3600)
    )
    assert runner.broker.last_exit_type == "stop"
    assert runner.broker.position_size == 0


def test_plain_suppression_round_trip_uses_event_time(tmp_path, monkeypatch):
    """Session key is the event's own session, and resume keeps it while it matches."""
    import src.live.live_runner as lr
    receipt = datetime(2026, 12, 1, 5, 10, tzinfo=TZ_TPE)
    event_ts = datetime(2026, 12, 1, 4, 50, tzinfo=TZ_TPE)
    runner = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="stamp", log_dir=str(tmp_path / "stamp"),
    )
    runner.attach_streaming_client(
        push_client=_ScriptedPush([[_risk_off(event_ts, "aged-ro")]]),
        breaker_enabled=True, max_signal_age_sec=3600,
    )
    runner.on_streaming_poll(now=receipt)
    assert runner._stream_news_idle_session == "2026-11-30|NIGHT"
    assert runner.news_idle is True

    same = datetime(2026, 12, 1, 21, 15, tzinfo=TZ_TPE)
    held = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="held", log_dir=str(tmp_path / "held"),
    )
    held.attach_streaming_client(
        push_client=_ScriptedPush([[_risk_off(same, "live-ro")]]),
        breaker_enabled=True,
    )
    held.on_streaming_poll(now=same)
    saved = held._base_session_data()
    assert saved["plain_suppression"]["session_key"] == "2026-12-01|NIGHT"
    assert "risk_off" in saved["plain_suppression"]["reason"]

    monkeypatch.setattr(lr, "_taipei_now", lambda: same)
    resumed = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="resumed", log_dir=str(tmp_path / "resumed"),
    )
    resumed.attach_streaming_client(host="", port=0, breaker_enabled=True)
    resumed.restore_session(saved)
    assert resumed.news_idle is True
    assert resumed._stream_news_idle_session == "2026-12-01|NIGHT"

    monkeypatch.setattr(
        lr, "_taipei_now",
        lambda: datetime(2026, 12, 2, 9, 30, tzinfo=TZ_TPE),
    )
    later = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="later", log_dir=str(tmp_path / "later"),
    )
    later.attach_streaming_client(host="", port=0, breaker_enabled=True)
    later.restore_session(saved)
    assert later.news_idle is False


def test_breaker_off_does_not_restore_or_flatten(tmp_path, monkeypatch):
    """A saved sit-out is ignored when the plain breaker is off."""
    import src.live.live_runner as lr
    now = datetime(2026, 12, 1, 21, 15, tzinfo=TZ_TPE)
    monkeypatch.setattr(lr, "_taipei_now", lambda: now)
    saved = {
        "broker": {
            "position_size": 1,
            "position_side": "LONG",
            "entry_price": 41000,
            "entry_tag": "Leg",
            "entry_bar_index": 1,
            "point_value": 10,
        },
        "bar_index": 1,
        "exit_levels": {
            "stop": 40900, "limit": None, "from_entry": "Leg", "tag": "Stop",
        },
        "plain_suppression": {
            "reason": "[W2 risk_off] crash",
            "session_key": "2026-12-01|NIGHT",
            "direction": "bearish",
        },
    }
    runner = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="off", log_dir=str(tmp_path),
    )
    runner.attach_streaming_client(host="", port=0, breaker_enabled=False)
    runner.restore_session(saved)
    assert runner.news_idle is False
    assert runner._stream_manual_suppressed is False
    runner._aggregated_bars.append(
        Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41050, 40980, 41000, 100, 3600)
    )
    runner.on_streaming_poll(now=now)
    assert runner.broker.position_size == 1

    runner.broker.position_size = 0
    runner.broker.position_side = None

    def _enter(bar, _store, broker):
        if broker.position_size == 0:
            broker.entry("Again", OrderSide.LONG)

    runner.strategy.required_bars = lambda: 1
    runner.strategy.on_bar = _enter
    runner._process_aggregated_bar(
        Bar("TMF00", datetime(2026, 12, 1, 21, 1), 41010, 41040, 41000, 41020, 50, 3600)
    )
    assert runner.broker.position_size == 1
    assert runner.broker.entry_tag == "Again"


def test_restored_directional_sitout_does_not_flatten_the_kept_side(tmp_path, monkeypatch):
    """Resume widens a missing scope to both; the kept short must stay."""
    import src.live.live_runner as lr
    now = datetime(2026, 12, 1, 21, 15, tzinfo=TZ_TPE)
    monkeypatch.setattr(lr, "_taipei_now", lambda: now)
    first = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="kept", log_dir=str(tmp_path / "a"),
    )
    first.attach_streaming_client(
        push_client=_ScriptedPush([[_risk_off(now, "keep-short")]]),
        breaker_enabled=True, suppress_scope="conflicting_leg",
    )
    _hold(first, OrderSide.SHORT)
    first.on_streaming_poll(now=now)
    assert first.broker.position_size == 1
    assert first.news_idle is True
    saved = first._base_session_data()
    assert "news_suppress_scope" not in saved

    resumed = LiveRunner(
        strategy=_MinimalStrategy(), symbol="TMF00", point_value=10,
        bot_name="kept", log_dir=str(tmp_path / "b"),
    )
    resumed.attach_streaming_client(
        host="", port=0, breaker_enabled=True, suppress_scope="both",
    )
    resumed._aggregated_bars.append(
        Bar("TMF00", datetime(2026, 12, 1, 21, 0), 41000, 41050, 40980, 41000, 100, 3600)
    )
    resumed.restore_session(saved)
    resumed.on_streaming_poll(now=now)
    assert resumed.news_idle is True
    assert resumed.broker.position_size == 1
    assert resumed.broker.position_side == OrderSide.SHORT
