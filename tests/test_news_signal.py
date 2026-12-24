"""新聞訊號：rules, records in W1 and W2, and the dashboard block."""
from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path
from types import SimpleNamespace

import pytest

from src.backtest.broker import OrderSide
from src.backtest.engine import BacktestEngine
from src.market_data.models import Bar
from src.strategy.examples.news_signal import NewsSignalStrategy, average_hourly_range, next_check

START = datetime(2026, 12, 1, 15, 0)       # Tuesday; 08:30 New York = 21:30 Taipei in winter


def tape(slot, moves, base=20000, days=4):
    """Night sessions (hourly range 100) up to *slot*, then one bar per move, then flat."""
    out, d0 = [], slot.replace(hour=15, minute=0) - timedelta(days=days)
    for d in range(days + 1):
        t = d0 + timedelta(days=d)
        end = min(t + timedelta(hours=14), slot)
        while t < end:
            hi = base + (100 if t.minute == 0 else 0)
            out.append(Bar("TMF00", t, base, hi, base, base, 10, 60))
            t += timedelta(minutes=1)
    p, t = base, slot
    for m in moves + [0] * 60:
        out.append(Bar("TMF00", t, p, max(p, p + m), min(p, p + m), p + m, 10, 60))
        p, t = p + m, t + timedelta(minutes=1)
    return out


class Recording(NewsSignalStrategy):
    """Collects each check the way the live runner does."""

    def on_bar(self, bar, data_store, broker):
        super().on_bar(bar, data_store, broker)
        check = self.take_check()
        if check:
            self.checks = getattr(self, "checks", []) + [check]


def run(bars, **kw):
    s = Recording(**kw)
    r = BacktestEngine(s, point_value=1, fill_mode="next_open", ambiguous_bar_policy="stop_first").run(bars)
    return r.broker.trades, s


@pytest.mark.parametrize("slot", [
    datetime(2026, 12, 2, 21, 30), datetime(2026, 12, 2, 23, 0),    # winter
    datetime(2026, 7, 14, 20, 30), datetime(2026, 7, 14, 22, 0),    # daylight saving
])
def test_follows_a_large_first_move_for_30_minutes(slot):
    (t,), s = run(tape(slot, [20, 20, 20]))
    assert t.side == OrderSide.LONG and t.exit_tag == "time_stop"
    assert t.entry_dt[:16] == (slot + timedelta(minutes=3)).strftime("%Y-%m-%d %H:%M")
    assert s.checks[-1] == ("08:30" if slot.minute else "10:00", "move=+60 need=50 enter")


def test_small_move_and_wrong_clock_time_do_nothing():
    trades, s = run(tape(datetime(2026, 12, 2, 21, 30), [15, 15, 15]))
    assert trades == [] and s.checks[-1][1].endswith("move_too_small")
    trades, s = run(tape(datetime(2026, 12, 2, 20, 30), [40, 40, 40]))   # summer time in winter
    assert trades == []


def test_down_move_goes_short_and_stops_one_range_away():
    (t,), _ = run(tape(datetime(2026, 12, 2, 21, 30), [-30, -30, 0, 0, 170]))
    assert t.side == OrderSide.SHORT and t.exit_tag == "Exit News"
    assert t.exit_price == 20000 - 60 + 100


def test_no_trade_without_enough_history_or_a_price_before_the_release():
    slot = datetime(2026, 12, 2, 21, 30)
    bars = tape(slot, [30, 30, 30])
    assert run(bars[-600:])[0] == []
    gap = [b for b in bars if b.dt != slot - timedelta(minutes=1)]
    trades, s = run(gap)
    assert trades == [] and s.checks[-1][1].endswith("no_price_before_release")


def test_range_uses_finished_full_hours_only():
    now = datetime(2026, 12, 2, 21, 33)
    bars = tape(datetime(2026, 12, 2, 21, 30), [5000, 0, 0])
    assert average_hourly_range(bars, now) == 100


def test_restart_keeps_the_open_plan():
    a, b = NewsSignalStrategy(), NewsSignalStrategy()
    a._side, a._stop, a._deadline, a._signal_at = -1, 20100, "2026-12-02T22:03:00", "2026-12-02T21:32:00"
    b.restore_state(json.loads(json.dumps(a.get_state())))
    assert (b._side, b._stop, b._deadline) == (-1, 20100, "2026-12-02T22:03:00")


TPE = timezone(timedelta(hours=8))


@pytest.mark.parametrize("now, want", [
    ("2026-12-24T12:00", "2026-12-24T21:33"), ("2026-12-24T21:33", "2026-12-24T23:03"),
    ("2026-12-25T23:30", "2026-12-28T21:33"), ("2026-07-14T12:00", "2026-07-14T20:33"),
])
def test_next_check_in_taipei_time(now, want):
    got = next_check(datetime.fromisoformat(now).replace(tzinfo=TPE))
    assert got.strftime("%Y-%m-%dT%H:%M") == want


# ── one pipeline: runner log -> dashboard, W1 forecasts, W2 history ──

def live_bot(base, bars):
    from src.live.live_runner import LiveRunner, LiveState
    s = NewsSignalStrategy()
    r = LiveRunner(strategy=s, symbol="TMF00", point_value=10, log_dir=str(base),
                   bot_name="news_signal_paper", strategy_display_name=s.display_name)
    r.state = LiveState.RUNNING
    seen = []
    r.on("on_decision", lambda d: seen.append(d["action"]))
    for b in bars:
        r.feed_1m_bar(b)
    r.stop()
    return seen


def test_dashboard_shows_the_checks_the_live_bot_logged(tmp_path):
    from scripts.dashboard import news_bot
    seen = live_bot(tmp_path, tape(datetime(2026, 12, 2, 21, 30), [15, 15, 15]))
    assert "CHECK" not in seen                      # not an order event
    now = datetime(2026, 12, 2, 22, 40, tzinfo=TPE)
    (bot,) = news_bot.panel(now, str(tmp_path), {}, lambda p: None)["bots"]
    assert bot["trades"] == 0 and bot["trading_mode"] == "paper"
    assert bot["checks"][0] == {"at": "2026-12-02 21:33", "slot": "08:30", "move": 45,
                                "need": 50, "result": "move_too_small"}


def test_a_sleeve_shows_before_its_first_trade(tmp_path):
    """The coordinator writes no session.json until a sleeve trades."""
    from scripts.dashboard import news_bot
    live = tmp_path / "data" / "live"
    bot = live / "TMF00_news_signal_paper"
    bot.mkdir(parents=True)
    (bot / ".lock").write_text("1", encoding="utf-8")
    (live / "portfolio_state.json").write_text(json.dumps({"symbol": "TMF00", "sleeves": [
        {"sleeve_id": "news_signal_paper", "strategy_name": NewsSignalStrategy.display_name,
         "execution_mode": "paper"}]}), encoding="utf-8")
    (got,) = news_bot.panel(datetime(2026, 12, 2, 12, 0, tzinfo=TPE), str(live), {}, lambda p: None)["bots"]
    assert got["bot_name"] == "news_signal_paper" and got["trades"] == 0 and got["checks"] == []


def test_a_check_time_without_a_bar_is_logged_as_missed():
    slot = datetime(2026, 12, 2, 21, 30)
    bars = [b for b in tape(slot, [30, 30, 30]) if b.dt != slot + timedelta(minutes=2)]
    trades, s = run(bars)
    assert trades == [] and s.checks[-1] == ("08:30", "move=+0 need=0 bar_missing")


def forecast(at, title="Core PCE", country="USD", value="0.2%"):
    return {"title": title, "country": country, "date": at, "impact": "High",
            "forecast": value, "previous": "0.3%"}


def test_w1_saves_forecasts_before_the_release_and_the_dashboard_reads_them(tmp_path):
    from scripts.dashboard import news_bot
    from scripts.news_bridge import calendar_bridge as w1
    cfg = SimpleNamespace(release_forecasts_enabled=True, timeout_s=5)
    rows = [forecast("2026-12-23T08:30:00-05:00"), forecast("2026-12-22T08:30:00-05:00", "Old"),
            forecast("2026-12-23T08:30:00-05:00", "Ifo", "EUR"), forecast("bad date"), {}]
    now = datetime(2026, 12, 23, 10, 0, tzinfo=TPE)

    def save(at):
        return w1.record_forecasts(tmp_path, at, cfg, lambda *a: json.dumps(rows))

    assert save(now) == "" and save(now + timedelta(minutes=5)) == ""
    rows[0] = forecast("2026-12-23T08:30:00-05:00", value="0.4%")
    save(now + timedelta(hours=1))
    rows[0] = forecast("2026-12-23T08:30:00-05:00", value="0.9%")
    save(now + timedelta(hours=12))                                       # 22:00, after 21:30
    lines = (tmp_path / w1.FORECASTS_FILENAME).read_text(encoding="utf-8").splitlines()
    assert [json.loads(x)["forecast"] for x in lines] == ["0.2%", "0.4%"]
    got = news_bot.forecasts(now, {"events_path": str(tmp_path / "events.json")},
                             lambda p: Path(p).read_text(encoding="utf-8").splitlines())
    assert got == [{"at": "2026-12-23 21:30", "title": "Core PCE", "high": True,
                    "forecast": "0.4%", "previous": "0.3%"}]


def test_a_broken_forecast_feed_does_not_fail_w1(tmp_path):
    from scripts.news_bridge import calendar_bridge as w1
    cfg = SimpleNamespace(release_forecasts_enabled=True, timeout_s=5)
    err = w1.record_forecasts(tmp_path, datetime(2026, 12, 23, 10, 0, tzinfo=TPE), cfg, lambda *a: "<html>")
    assert err.startswith("JSONDecodeError")


def test_w2_keeps_fresh_quotes_only(tmp_path):
    from scripts.news_bridge import crossmarket_monitor as w2
    args = SimpleNamespace(signal_out=str(tmp_path / "signal.json"))
    now = datetime(2026, 12, 23, 21, 30, tzinfo=TPE)
    rec = {"SOXX": {"pct": -1.234, "fresh": True}, "TSM": {"pct": 2.0, "fresh": False},
           "QQQ": {"pct": None, "fresh": True}}
    assert w2.append_history(args, now, rec) and w2.append_history(args, now, rec)
    lines = (tmp_path / "crossmarket_history_202612.jsonl").read_text(encoding="utf-8").splitlines()
    assert len(lines) == 2 and json.loads(lines[0])["pct"] == {"SOXX": -1.23}


def test_example_sleeve_is_paper_and_outside_evo():
    from src.evolution.portfolio_job import plan_sleeves
    from src.portfolio.catalog import build_strategy_catalog
    from src.portfolio.config_loader import load_portfolio_config
    root = Path(__file__).resolve().parents[1]
    _risk, specs, _r, opts = load_portfolio_config(root / "portfolio.example.yaml")
    spec = next(s for s in specs if s.sleeve_id == "news_signal_paper")
    assert spec.execution_mode == "paper" and spec.evolve is False and spec.enabled is False
    assert build_strategy_catalog()[spec.strategy_name].__name__ == "NewsSignalStrategy"
    spec.enabled = True
    plan = next(p for p in plan_sleeves(specs, opts, "x") if p.sleeve_id == "news_signal_paper")
    assert "evolve" in plan.skip
