"""Portfolio sleeve daily reports (#436 item 5).

Since the 2026-12-07 cutover the portfolio wrote no session-end daily
report: nothing called the session-end report and nothing listened to
``on_daily_report``. Only ``LiveRunner.stop`` wrote one, relative to the
launcher's CWD (the checkout). Each sleeve now gets the per-bot
``_check_session_end_report`` on the 30s poll, the per-bot Discord post,
and the JSON in ``<parent of log_dir>/daily-reports``.

Every test pins ``now`` (and the runner's wall clock, which stamps the
force-close exit) to a fixed TPE moment.
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

import pytest

import src.live.live_runner as live_runner_mod
import src.regime.switch_logic as switch_logic_mod
from scripts.run_portfolio import (
    bind_portfolio_daily_reports,
    build_coordinator_from_config,
    portfolio_reports_dir,
    post_portfolio_daily_report,
)
from src.live.live_runner import LiveRunner
from src.live.session_store import load_session
from src.portfolio.models import NetOrderIntent
from tests.test_portfolio_sleeve_records import (
    _bar,
    _coord,
    _recorder,
    _ShortOnce,
    _ShortOnceB,
    _write_cfg,
)

DAY = datetime(2026, 12, 7)        # Monday
NIGHT_END = datetime(2026, 12, 8)  # the 12/07 night closes 05:00 on 12/08


def _at(hour: int, minute: int, second: int = 0, *, day: datetime = DAY) -> datetime:
    return day.replace(hour=hour, minute=minute, second=second)


@pytest.fixture
def clock(monkeypatch):
    """The wall clock (force-close exit_dt, stop-time session) follows ``clock.now``."""

    class _Clock:
        now = _at(13, 43)

    class _Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            fixed = _Clock.now
            return fixed if tz is None else fixed.replace(tzinfo=tz)

    monkeypatch.setattr(live_runner_mod, "datetime", _Frozen)
    # A stop-time report picks its session from the wall clock.
    monkeypatch.setattr(switch_logic_mod, "datetime", _Frozen)
    return _Clock


class _Never(_ShortOnce):
    """Never trades: a sleeve with no report."""

    display_name = "Never"

    def on_bar(self, bar, data_store, broker):
        return None


class _Discord:
    enabled = True

    def __init__(self, raises: bool = False) -> None:
        self.posts: list[tuple[str, dict]] = []
        self.raises = raises

    def daily_report(self, report: dict, *, bot_name: str = "") -> None:
        if self.raises:
            raise RuntimeError("discord down")
        self.posts.append((bot_name, report))


def _wire(coord, tmp_path: Path, discord=None) -> list[str]:
    """The run_portfolio wiring: reports dir per sleeve, Discord per report."""
    logs: list[str] = []
    for runner in coord.sleeves.values():
        runner.reports_dir = portfolio_reports_dir(tmp_path / "live")
    bind_portfolio_daily_reports(
        coord, notifier=lambda: discord, log=logs.append)
    return logs


def _report_file(tmp_path: Path, key_date: str, sid: str) -> Path:
    return tmp_path / "daily-reports" / f"{key_date}_{sid}.json"


def _statuses(coord) -> list[str]:
    out: list[str] = []
    coord.on("on_status", out.append)
    return out


class TestSessionEndReportPerSleeve:
    def test_day_close_one_report_per_sleeve(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _ShortOnceB()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))

        clock.now = _at(13, 43)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert all(r.broker.position_size == 0 for r in coord.sleeves.values())
        coord.maybe_session_end_reports(now=_at(13, 43, 20))

        assert sorted(name for name, _ in discord.posts) == ["a", "b"]
        for sid, runner in coord.sleeves.items():
            assert runner._last_report_key == "2026-12-07_DAY"
            assert load_session(runner._session_path)["last_report_key"] == "2026-12-07_DAY"
            saved = json.loads(_report_file(tmp_path, "2026-12-07", sid).read_text("utf-8"))
            assert saved["session"]["bot_name"] == sid
            assert len(saved["trades"]) == 1
            assert saved["trades"][0]["exit_price"] == 38942

    def test_night_close_keys_the_open_date(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _ShortOnceB()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(21, 0)
        coord.on_1m_bar(_bar(_at(21, 0)), now=_at(21, 0))

        close = _at(4, 58, day=NIGHT_END)
        clock.now = close
        coord.on_1m_bar(_bar(close, 38900), now=close)
        coord.maybe_session_end_reports(now=_at(4, 58, 30, day=NIGHT_END))

        assert sorted(name for name, _ in discord.posts) == ["a", "b"]
        for sid, runner in coord.sleeves.items():
            assert runner._last_report_key == "2026-12-07_NIGHT"
            saved = json.loads(_report_file(tmp_path, "2026-12-07", sid).read_text("utf-8"))
            assert [t["exit_price"] for t in saved["trades"]] == [38900]

    def test_not_due_outside_the_close_window(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        coord.sleeves["a"].force_close_position("stop", "sim stop")
        coord.maybe_session_end_reports(now=_at(13, 40))
        assert discord.posts == []
        assert not (tmp_path / "daily-reports").exists()

    def test_second_poll_and_restart_send_nothing(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        clock.now = _at(13, 43)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        coord.maybe_session_end_reports(now=_at(13, 43, 10))
        assert len(discord.posts) == 1

        coord.maybe_session_end_reports(now=_at(13, 44, 10))
        assert len(discord.posts) == 1

        # Restart inside the window: the key comes back from session.json.
        for runner in coord.sleeves.values():
            runner.release_lock()
        path = _report_file(tmp_path, "2026-12-07", "a")
        path.unlink()
        again = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord2 = _Discord()
        _wire(again, tmp_path, discord2)
        assert again.start_all(now=_at(13, 44)) == "resumed"
        assert again.sleeves["a"]._last_report_key == "2026-12-07_DAY"
        again.maybe_session_end_reports(now=_at(13, 44, 20))
        assert discord2.posts == []
        assert not path.exists()

    def test_unrestored_sleeves_write_nothing(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        clock.now = _at(13, 43)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        before = Path(coord.sleeves["a"]._session_path).read_bytes()
        coord._sleeves_unrestored = True
        coord.maybe_session_end_reports(now=_at(13, 44))
        assert discord.posts == []
        assert Path(coord.sleeves["a"]._session_path).read_bytes() == before


class TestSessionFromNow:
    def test_key_follows_now_not_the_wall_clock(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        clock.now = _at(13, 43)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        # The wall clock is already in the night session.
        clock.now = _at(15, 1)
        coord.maybe_session_end_reports(now=_at(13, 44, 30))
        assert coord.sleeves["a"]._last_report_key == "2026-12-07_DAY"
        assert [t["exit_price"] for t in discord.posts[0][1]["trades"]] == [38942]

    def test_night_key_follows_now_past_midnight(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(21, 0)
        coord.on_1m_bar(_bar(_at(21, 0)), now=_at(21, 0))
        close = _at(4, 58, day=NIGHT_END)
        clock.now = close
        coord.on_1m_bar(_bar(close, 38900), now=close)
        # Wall clock in the next day session.
        clock.now = _at(9, 0, day=NIGHT_END)
        coord.maybe_session_end_reports(now=_at(4, 59, 10, day=NIGHT_END))
        assert coord.sleeves["a"]._last_report_key == "2026-12-07_NIGHT"

    def test_settlement_day_reports_before_the_1330_close(self, tmp_path, clock):
        settle = datetime(2026, 12, 16)  # third Wednesday
        coord = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45, day=settle)
        coord.on_1m_bar(_bar(_at(9, 45, day=settle)), now=_at(9, 45, day=settle))

        coord.maybe_session_end_reports(now=_at(13, 24, 30, day=settle))
        assert discord.posts == []
        clock.now = _at(13, 25, day=settle)
        coord.on_1m_bar(_bar(_at(13, 25, day=settle), 38900), now=_at(13, 25, day=settle))
        assert coord.sleeves["a"].broker.position_size == 0
        coord.maybe_session_end_reports(now=_at(13, 25, 20, day=settle))
        assert [name for name, _ in discord.posts] == ["a"]
        assert coord.sleeves["a"]._last_report_key == "2026-12-16_DAY"


    @pytest.mark.parametrize("cls_path", [
        "src.live.live_runner.LiveRunner",
        "src.live.regime_switching_runner.RegimeSwitchingRunner",
    ])
    def test_both_runners_pass_now_to_the_session_lookup(self, cls_path, monkeypatch):
        import importlib

        import src.daily_report.report_generator as rg

        mod_name, cls_name = cls_path.rsplit(".", 1)
        cls = getattr(importlib.import_module(mod_name), cls_name)
        seen: list = []
        monkeypatch.setattr(switch_logic_mod, "current_session",
                            lambda now=None: seen.append(("current", now)))
        monkeypatch.setattr(switch_logic_mod, "last_completed_session",
                            lambda now=None: seen.append(("completed", now)))
        monkeypatch.setattr(rg, "generate_session_report", lambda **_kw: None)
        runner = object.__new__(cls)
        runner.__dict__.update(
            _last_report_key=None, broker=None, data_store=None,
            strategy_display_name="S", strategy=None, point_value=10,
            symbol="TMF00", bot_name="x", _started_at="", reports_dir="")
        moment = _at(13, 44, 30)
        runner._generate_daily_report(now=moment)
        assert seen == [("current", moment), ("completed", moment)]


class TestRealExitDefer:
    def _real_short_at_close(self, tmp_path, clock):
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert coord.note_seq_fill(coord._pending_order["seq"], 39310, qty=1, now=_at(9, 46))
        clock.now = _at(13, 43)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        assert sent[-1].buy_sell == "BUY"
        runner = coord.sleeves["short"]
        assert runner.broker.trades[-1].source == "real"
        return coord, discord, runner

    def test_defers_until_the_real_exit_price_is_recorded(self, tmp_path, clock):
        coord, discord, runner = self._real_short_at_close(tmp_path, clock)
        statuses = _statuses(coord)

        coord.maybe_session_end_reports(now=_at(13, 43, 5))
        assert discord.posts == []
        assert runner._last_report_key is None
        assert any("SESSION-END REPORT DEFERRED short: awaiting real exit fill" in s
                   for s in statuses)

        assert coord.note_seq_fill(coord._pending_order["seq"], 38898, qty=1,
                                   now=_at(13, 43, 6), fill_dt="20261207 13:43:04")
        coord.maybe_session_end_reports(now=_at(13, 43, 35))
        assert len(discord.posts) == 1
        name, report = discord.posts[0]
        assert name == "short"
        assert report["trades"][0]["real_exit_price"] == 38898
        saved = json.loads(_report_file(tmp_path, "2026-12-07", "short").read_text("utf-8"))
        assert saved["real_trades"][0]["real_exit_price"] == 38898

    def test_final_minute_reports_without_the_price(self, tmp_path, clock):
        coord, discord, runner = self._real_short_at_close(tmp_path, clock)
        coord.maybe_session_end_reports(now=_at(13, 43, 35))
        assert discord.posts == []
        coord.maybe_session_end_reports(now=_at(13, 44, 5))
        assert len(discord.posts) == 1
        assert not discord.posts[0][1]["trades"][0]["real_exit_price"]
        assert runner._last_report_key == "2026-12-07_DAY"

    def test_open_sleeve_waits_for_the_flatten(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        statuses = _statuses(coord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        # The poll comes before the flatten has run.
        coord.maybe_session_end_reports(now=_at(13, 43, 1))
        assert discord.posts == []
        assert any("sleeve position not closed yet" in s for s in statuses)

        clock.now = _at(13, 43, 2)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43, 2))
        coord.maybe_session_end_reports(now=_at(13, 43, 31))
        assert len(discord.posts) == 1
        assert discord.posts[0][1]["trades"][0]["exit_price"] == 38942


class TestFailuresStayOffTheOrderPath:
    def test_raising_discord_is_logged_and_the_next_sleeve_still_reports(
            self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _ShortOnceB()}, mode="paper")
        logs = _wire(coord, tmp_path, _Discord(raises=True))
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        clock.now = _at(13, 43)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        coord.maybe_session_end_reports(now=_at(13, 43, 10))

        assert sum("Discord daily_report() failed" in line for line in logs) == 2
        for sid in ("a", "b"):
            assert _report_file(tmp_path, "2026-12-07", sid).exists()
        # The next bar still runs.
        clock.now = _at(13, 44)
        coord.on_1m_bar(_bar(_at(13, 44), 38940), now=_at(13, 44))

    def test_raising_report_writer_does_not_stop_the_flatten_or_next_tick(
            self, tmp_path, clock, monkeypatch):
        import src.daily_report.report_generator as rg

        def _boom(**_kw):
            raise OSError("disk full")

        monkeypatch.setattr(rg, "generate_session_report", _boom)
        sent: list[NetOrderIntent] = []
        coord = _coord(tmp_path, {"short": _ShortOnce()}, real=("short",),
                       executor=_recorder(sent))
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        assert coord.note_seq_fill(coord._pending_order["seq"], 39310, qty=1, now=_at(9, 46))

        clock.now = _at(13, 43)
        flat = coord.on_regime_poll(now=_at(13, 43))
        assert flat is not None and flat.buy_sell == "BUY"
        assert coord.note_seq_fill(coord._pending_order["seq"], 38898, qty=1, now=_at(13, 43))
        coord.maybe_session_end_reports(now=_at(13, 43, 30))
        assert discord.posts == []
        assert coord.current_real_net_qty == 0
        coord.on_tick(38900, now=_at(13, 43, 31))

    def test_raising_runner_is_guarded(self, tmp_path, clock):
        coord = _coord(tmp_path, {"a": _ShortOnce(), "b": _ShortOnceB()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        statuses = _statuses(coord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))
        clock.now = _at(13, 43)
        coord.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))

        def _boom(now=None):
            raise RuntimeError("report bug")

        coord.sleeves["a"]._generate_daily_report = _boom
        coord.maybe_session_end_reports(now=_at(13, 43, 10))
        assert [name for name, _ in discord.posts] == ["b"]
        assert any("sleeve a session-end report failed" in s for s in statuses)

    def test_slow_tick_runs_reports_after_the_regime_poll_even_on_a_raise(self):
        text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
        slow = text[text.find("def _slow_tick"):text.find("def _restart_tick")]
        guard = slow.find('if stop_wait["active"]:')
        regime = slow.find("coord.on_regime_poll()")
        reports = slow.find("coord.maybe_session_end_reports()")
        assert -1 < guard < regime < reports
        assert "finally:" in slow[regime:reports]


class TestStopAndPaths:
    def test_stop_posts_once_and_the_restart_sends_nothing_more(self, tmp_path, clock):
        from scripts.run_portfolio import begin_operator_stop, finish_operator_stop

        class _App:
            _live_tick_active = True
            _portfolio_stopping = False

        coord = _coord(tmp_path, {"a": _ShortOnce(), "idle": _Never()}, mode="paper")
        discord = _Discord()
        _wire(coord, tmp_path, discord)
        coord.start_all()
        clock.now = _at(9, 45)
        coord.on_1m_bar(_bar(_at(9, 45)), now=_at(9, 45))

        # STOP mid-session: the per-bot STOP posts the report too.
        clock.now = _at(11, 0)
        begin_operator_stop(_App(), coord)
        finish_operator_stop(coord)
        assert [name for name, _ in discord.posts] == ["a"]
        assert _report_file(tmp_path, "2026-12-07", "a").exists()
        assert load_session(coord.sleeves["a"]._session_path)["last_report_key"] == \
            "2026-12-07_DAY"

        # Restart in the same session: the latched key sends nothing more.
        again = _coord(tmp_path, {"a": _ShortOnce(), "idle": _Never()}, mode="paper")
        discord2 = _Discord()
        _wire(again, tmp_path, discord2)
        clock.now = _at(11, 5)
        assert again.start_all(now=_at(11, 5)) == "resumed"
        clock.now = _at(13, 43)
        again.on_1m_bar(_bar(_at(13, 43), 38942), now=_at(13, 43))
        again.maybe_session_end_reports(now=_at(13, 43, 20))
        again.maybe_session_end_reports(now=_at(13, 44, 20))
        assert discord2.posts == []

    def test_exit_flush_delivers_a_queued_report(self, monkeypatch):
        import time

        import run_backtest as rb
        from scripts.run_portfolio import flush_portfolio_discord
        from src.live.discord_notify import DiscordNotifier

        delivered: list[str] = []

        def _deliver(self, content, target):
            time.sleep(0.1)
            delivered.append(content)
            return True

        monkeypatch.setattr(DiscordNotifier, "_deliver", _deliver)
        notifier = DiscordNotifier("tok", "123", bot_name="portfolio", symbol="TMF00")
        monkeypatch.setattr(rb, "_discord", notifier)
        for name in ("a", "b"):
            runner = type("R", (), {"bot_name": name, "reports_dir": "X"})()
            post_portfolio_daily_report(
                runner, {"date": "2026-12-07", "strategy": {"name": "S"}, "summary": {}},
                notifier=rb._discord, log=lambda _m: None)
        assert flush_portfolio_discord() is True
        assert len(delivered) == 2
        assert "**a**" in delivered[0] and "**b**" in delivered[1]

    def test_main_loop_exit_flushes_after_the_stop(self):
        text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
        live = text[text.find("def _run_live_single_skcom"):]
        fast = live[live.find("def _fast_tick"):live.find("def _slow_tick")]
        assert fast.find("finish_operator_stop(coord)") < fast.find("driver.finish(EXIT_OK")
        tail = live[live.find("root.mainloop()"):]
        assert "finally:" in tail[:200]
        assert tail.find("end_portfolio(coord, lifecycle)") < tail.find(
            "flush_portfolio_discord()") < tail.find("code = int(driver.exit_code")

    def test_post_without_notifier_logs_only(self):
        runner = type("R", (), {"bot_name": "a", "reports_dir": "X"})()
        logs: list[str] = []
        post_portfolio_daily_report(runner, {"date": "2026-12-07", "summary": {}},
                                    notifier=None, log=logs.append)
        assert any("notifier not initialized" in line for line in logs)

    def test_reports_dir_is_beside_log_dir_and_absolute(self, tmp_path):
        live = tmp_path / "root" / "data" / "live"
        assert portfolio_reports_dir(live) == str(tmp_path / "root" / "data" / "daily-reports")
        assert portfolio_reports_dir(str(live) + "/") == str(
            tmp_path / "root" / "data" / "daily-reports")
        rel = portfolio_reports_dir("data/live")
        assert Path(rel).is_absolute() and Path(rel).parts[-2:] == ("data", "daily-reports")

    def test_builder_sets_the_reports_dir(self, tmp_path):
        cfg = _write_cfg(tmp_path, ("a", "b"))
        coord = build_coordinator_from_config(
            cfg, mode_override="paper", strategy_catalog={"ShortOnce": _ShortOnce})
        want = str((tmp_path / "daily-reports").resolve())
        assert {r.reports_dir for r in coord.sleeves.values()} == {want}


class TestPerBotUnchanged:
    def test_per_bot_runner_keeps_the_default_reports_dir(self, tmp_path, monkeypatch, clock):
        import src.daily_report.report_generator as rg

        assert rg._REPORTS_DIR == Path("data/daily-reports")
        monkeypatch.setattr(rg, "_REPORTS_DIR", tmp_path / "default")
        runner = LiveRunner(strategy=_ShortOnce(), symbol="TMF00", point_value=10,
                            log_dir=str(tmp_path / "live"), bot_name="perbot")
        assert runner.reports_dir == ""
        events: list[dict] = []
        runner.on("on_daily_report", events.append)
        from src.backtest.broker import OrderSide

        # One closed trade without running a strategy.
        broker = runner.broker
        broker.position_side = OrderSide.SHORT
        broker.position_size = 1
        broker.entry_price = 39392
        broker.entry_tag = "ShortEntry"
        broker._entry_dt = "2026-12-07 09:45"
        broker.force_close(1, 38942, "2026-12-07 13:43")
        runner._generate_daily_report(now=_at(13, 43, 30))
        assert len(events) == 1
        assert (tmp_path / "default" / "2026-12-07_perbot.json").exists()

    def test_notifier_title_defaults_to_its_own_bot(self):
        from src.live.discord_notify import DiscordNotifier

        n = DiscordNotifier("", "", bot_name="PerBot")
        sent: list[str] = []
        n._send = lambda content, ch="": sent.append(content)
        report = {"date": "2026-12-07", "strategy": {"name": "S"}, "summary": {}}
        n.daily_report(report)
        n.daily_report(report, bot_name="sleeve")
        assert "**PerBot**" in sent[0]
        assert "**sleeve**" in sent[1]
