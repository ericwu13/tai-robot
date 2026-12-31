"""Monthly netting report part 1 (#572).

Dec 31 records go through the real PortfolioCoordinator, session.json and
the book/reconcile readers. Existing scorecard/book outputs stay byte-equal
to goldens captured from master.
"""
from __future__ import annotations

import json
import sys
from datetime import datetime, timedelta
from pathlib import Path

import pytest
import yaml

from src.backtest.broker import OrderSide
from src.backtest.strategy import BacktestStrategy
from src.scorecard import book
from src.scorecard.book import FEE_PER_SIDE, TAX_RATE, trade_cost
from src.scorecard.generate import generate_day, resolve_runtime_paths, scorecard_paths
from src.scorecard.monthly_netting import (
    PENDING, build_config_snapshot, build_report, monthly_paths,
    side_fee_tax, write_config_snapshot,
)
from tests.test_dashboard_real_book import NOW, _book
from tests.test_issue_555_same_side_handoff import (
    ENTRY_PX, EXIT_PX, HANDOFF_BAR, _bar, _coord, _fill, _recorder,
)
from tests.test_scorecard_book import _clear_caches
from tests.test_scorecard_build import TZ, _install

REPO = Path(__file__).resolve().parents[1]
GOLDENS = REPO / "tests" / "fixtures" / "scorecard_goldens"
WALL = (
    datetime(2026, 12, 31, 14, 59, tzinfo=TZ),
    datetime(2026, 12, 31, 15, 13, tzinfo=TZ),
    datetime(2026, 12, 22, 10, 0, tzinfo=TZ),
)


def _freeze_now(monkeypatch, when: datetime) -> None:
    real = datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            stamp = when
            if tz is None:
                return stamp.replace(tzinfo=None)
            if stamp.tzinfo is None:
                return stamp.replace(tzinfo=tz)
            return stamp.astimezone(tz)

    monkeypatch.setattr("src.scorecard.monthly_netting.datetime", _Frozen)
    monkeypatch.setattr("src.scorecard.generate.datetime", _Frozen)
    monkeypatch.setattr("src.scorecard.build.datetime", _Frozen)


class _V3(BacktestStrategy):
    display_name = "2.11BbandSmaShortV3"
    kline_type = 0
    kline_minute = 1

    def __init__(self):
        self.night = False
        self.eve = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker):
        t = bar.dt
        if t == datetime(2026, 12, 31, 0, 0) and broker.position_size == 0:
            broker.entry("V3", OrderSide.SHORT, qty=1)
            self.night = True
        elif (self.night and broker.position_size > 0
              and datetime(2026, 12, 31, 1, 1) <= t < datetime(2026, 12, 31, 12, 0)):
            broker.close("V3", tag="TP")
            self.night = False
        elif t == datetime(2026, 12, 31, 17, 0) and broker.position_size == 0:
            broker.entry("V3e", OrderSide.SHORT, qty=1)
            self.eve = True
        elif self.eve and broker.position_size > 0 and t >= datetime(2026, 12, 31, 18, 1):
            broker.close("V3e", tag="SL")
            self.eve = False


class _Short(BacktestStrategy):
    display_name = "BollingerBreakoutATRShortOnly"
    kline_type = 0
    kline_minute = 1

    def __init__(self):
        self.night = False

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker):
        t = bar.dt
        if (datetime(2026, 12, 31, 1, 1) <= t < datetime(2026, 12, 31, 12, 0)
                and broker.position_size == 0 and not self.night):
            broker.entry("SO", OrderSide.SHORT, qty=1)
            self.night = True
        elif t == datetime(2026, 12, 31, 22, 0) and broker.position_size == 0:
            broker.entry("SO2", OrderSide.SHORT, qty=1)


class _Dep(BacktestStrategy):
    display_name = "DynamicExitPullbackStrategyV2"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker):
        t = bar.dt
        if t == datetime(2026, 12, 31, 16, 31) and broker.position_size == 0:
            broker.entry("D", OrderSide.LONG, qty=1)
        elif (broker.position_size > 0 and t >= datetime(2026, 12, 31, 21, 1)
              and t < datetime(2026, 12, 31, 21, 30)):
            broker.close("D", tag="X")


class _Long(BacktestStrategy):
    display_name = "BollingerBreakoutATR_LongOnly"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker):
        if bar.dt == datetime(2026, 12, 31, 21, 30) and broker.position_size == 0:
            broker.entry("L", OrderSide.LONG, qty=1)


def _feed(coord, sent, hour, minute, close):
    dt = datetime(2026, 12, 31, hour, minute)
    before = len(sent)
    coord.on_1m_bar(_bar(dt, close), now=dt)
    if len(sent) > before:
        _fill(coord, close, dt)


def _write_cfg(tmp_path: Path, sleeves: list[dict], extra=None) -> dict:
    cfg = tmp_path / "portfolio.yaml"
    body = {
        "portfolio": {
            "symbol": "TMF00", "point_value": 10, "execution_mode": "auto",
            "log_dir": str(tmp_path / "live"),
            "state_dir": str(tmp_path / "portfolio"),
        },
        "risk": {"max_net_lots": 2, "max_gross_lots": 2},
        "sleeves": sleeves,
    }
    if extra:
        body.update(extra)
    cfg.write_text(yaml.safe_dump(body), encoding="utf-8")
    return resolve_runtime_paths(str(cfg))


def _dec31(tmp_path: Path, monkeypatch):
    clock = {"t": datetime(2026, 12, 31, 0, 0)}
    real = datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            stamp = clock["t"]
            if tz is None:
                return stamp.replace(tzinfo=None)
            return stamp.replace(tzinfo=tz) if stamp.tzinfo is None else stamp.astimezone(tz)

    monkeypatch.setattr("src.live.live_runner.datetime", _Frozen)
    sent = []
    coord = _coord(
        tmp_path,
        {"v3": _V3(), "short": _Short(), "depv2": _Dep(), "long": _Long()},
        real=("v3", "short", "depv2", "long"),
        executor=_recorder(sent), max_lots=2,
    )
    coord.start_all()
    for hour, minute, close in (
        (0, 0, ENTRY_PX), (1, 1, HANDOFF_BAR), (4, 58, EXIT_PX),
        (16, 31, 38815), (17, 0, 38752), (18, 1, 38885),
        (21, 1, 38738), (21, 30, 38740), (22, 0, 38720),
    ):
        clock["t"] = datetime(2026, 12, 31, hour, minute)
        _feed(coord, sent, hour, minute, close)
    coord.persist_state(now=datetime(2026, 12, 31, 22, 0, tzinfo=TZ))
    runtime = _write_cfg(tmp_path, [
        {"id": "v3", "strategy": "2.11BbandSmaShortV3", "mode": "real",
         "params": {"lookback": 20}},
        {"id": "short", "strategy": "BollingerBreakoutATRShortOnly", "mode": "real"},
        {"id": "depv2", "strategy": "DynamicExitPullbackStrategyV2", "mode": "real"},
        {"id": "long", "strategy": "BollingerBreakoutATR_LongOnly", "mode": "real"},
    ])
    return runtime, sent


def test_side_cost_matches_trade_cost_and_issue_tax_rule():
    price = ENTRY_PX
    got = side_fee_tax(10, price)
    assert got == trade_cost(10, price, price, 1, charge_entry=True, charge_exit=False)
    assert got == FEE_PER_SIDE[10] + int(price * 10 * TAX_RATE + 0.5)
    assert round(price * 10 * 0.00002) == int(price * 10 * TAX_RATE + 0.5)


@pytest.mark.parametrize("wall", WALL, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_existing_scorecard_and_book_outputs_are_byte_equal_to_master(
        tmp_path, monkeypatch, wall):
    _freeze_now(monkeypatch, wall)
    inst = _install(tmp_path / "sc")
    now = datetime(2026, 12, 21, 14, 0, tzinfo=TZ)
    generate_day(inst["runtime"], "2026-12-21", now=now, overwrite=True)
    json_path, fills_path = scorecard_paths(inst["runtime"]["log_dir"], "2026-12-21")
    got = json.loads(Path(json_path).read_text(encoding="utf-8"))
    golden = json.loads((GOLDENS / "scorecard_2026-12-21.json").read_text(encoding="utf-8"))
    assert json.dumps(got, sort_keys=True) == json.dumps(golden, sort_keys=True)
    assert Path(fills_path).read_text(encoding="utf-8") == (
        GOLDENS / "scorecard_2026-12-21.fills.jsonl").read_text(encoding="utf-8")

    live, _state = _book(tmp_path / "bk")
    _clear_caches()
    payload = book.real_book(NOW, str(live))
    payload.pop("revision", None)
    payload.pop("mtime_ns", None)
    book_golden = json.loads((GOLDENS / "real_book_2026-12-09.json").read_text(encoding="utf-8"))
    assert json.dumps(payload, sort_keys=True, default=str) == json.dumps(
        book_golden, sort_keys=True, default=str)


@pytest.mark.parametrize("wall", WALL, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_dec31_fixture_saved_sides_bridge_and_account_net(tmp_path, monkeypatch, wall):
    _freeze_now(monkeypatch, wall)
    runtime, _sent = _dec31(tmp_path, monkeypatch)
    dec = build_report(runtime, "2026-12", as_of=datetime(2026, 12, 31, 14, 0, tzinfo=TZ))
    assert dec["saved_sides"]["count"] == 2
    assert dec["saved_sides"]["fee_tax"] == 46
    handoff = [e for e in dec["saved_sides"]["events"] if e["kind"] == "handoff"]
    assert len(handoff) == 1 and handoff[0]["saved"] == 2
    assert dec["headline"]["S"] == PENDING
    assert dec["headline"]["A_minus_S"] == PENDING
    assert dec["measure_only"] is True

    at_1830 = build_report(
        runtime, "2027-01", as_of=datetime(2026, 12, 31, 18, 30, tzinfo=TZ))
    point = next(p for p in at_1830["bridge"]["points"] if p["at"].endswith("18:30"))
    assert point["bridge"] == 700
    assert point["timing_gap"] == 700
    assert point["residual"] == 0
    assert at_1830["conflicts"]["episodes"] >= 1
    assert at_1830["conflicts"]["entries_per_sleeve"]

    after = build_report(
        runtime, "2027-01", as_of=datetime(2026, 12, 31, 21, 5, tzinfo=TZ))
    assert after["headline"]["A"] == -2192
    assert after["bridge"]["month_timing_gap"] == 0
    assert after["bridge"]["month_residual"] == 0
    assert after["bridge"]["as_of_bridge"] == 0

    late = build_report(
        runtime, "2027-01", as_of=datetime(2026, 12, 31, 22, 0, tzinfo=TZ))
    netted = [e for e in late["saved_sides"]["events"] if "netted=" in (e.get("reason") or "")]
    assert {e["time"][11:16] for e in netted} >= {"17:00", "22:00"}
    assert all(e["saved"] == 0 for e in netted)


def test_unattributed_row_lists_day_bridge(tmp_path):
    from tests.test_scorecard_build import _install as install
    from tests.test_scorecard_build import _order
    inst = install(
        tmp_path, day="2026-12-21",
        orders=[
            _order("U1", 0, 1, 39000, "2026-12-21 09:01:00"),
            _order("U2", 1, 0, 39010, "2026-12-21 09:16:00"),
        ],
        trades={"depv2": [{
            "tag": "Long", "side": "LONG", "qty": 1,
            "entry_price": 39000, "exit_price": 39010,
            "entry_dt": "2026-12-21 09:01", "exit_dt": "2026-12-21 09:16",
            "pnl": 100, "real_entry_price": 0, "real_exit_price": 0,
            "source": "real", "entry_order_seq": "", "exit_order_seq": "",
            "seq_tracked": True, "real_lots": 1,
        }]})
    runtime = inst["runtime"]
    runtime["state_dir"] = str(inst["state"])
    doc = build_report(runtime, "2026-12", as_of=datetime(2026, 12, 21, 14, 0, tzinfo=TZ))
    assert doc["unattributed"]["count"] >= 1
    assert any(s.get("trading_day") == "2026-12-21" for s in doc["unattributed"]["sides"])
    assert any(n["check"] == "unattributed" for n in doc["data_quality"])


def test_config_snapshot_whitelist_drops_planted_secrets(tmp_path):
    cfg = tmp_path / "portfolio.yaml"
    cfg.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": 10, "execution_mode": "auto",
            "log_dir": str(tmp_path / "live"), "state_dir": str(tmp_path / "st"),
            "broker_login_id": "LOGIN123", "account_number": "ACC999",
        },
        "risk": {"max_net_lots": 2, "max_gross_lots": 2},
        "sleeves": [{
            "id": "depv2", "strategy": "DEPV2", "mode": "real",
            "params": {
                "lookback": 12,
                "api_token": "tok_secret",
                "webhook_url": "https://example.invalid/hook",
                "channel_id": "123456789012345678",
                "hostname": "trade-host",
                "broker_ip": "10.0.0.8",
            },
        }],
        "discord_bot_token": "should-not-copy",
    }), encoding="utf-8")
    (tmp_path / "live").mkdir()
    snap = build_config_snapshot(str(cfg))
    dumped = json.dumps(snap)
    for needle in ("LOGIN123", "ACC999", "tok_secret", "example.invalid",
                   "123456789012345678", "trade-host", "10.0.0.8",
                   "should-not-copy", "broker_login_id", "account_number"):
        assert needle not in dumped
    assert snap["sleeves"][0]["params"] == {"lookback": 12}
    # Absent risk.max_same_strategy_lots uses the live loader default
    # (src/portfolio/config_loader.py:51).
    assert snap["caps"] == {"max_net": 2, "max_gross": 2, "max_same_strategy_lots": 1}
    assert "app_version" in snap

    cfg.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": 10, "execution_mode": "auto",
            "log_dir": str(tmp_path / "live"), "state_dir": str(tmp_path / "st"),
        },
        "risk": {"max_net_lots": 2, "max_gross_lots": 2, "max_same_strategy_lots": 4},
        "sleeves": [{"id": "depv2", "strategy": "DEPV2", "mode": "real"}],
    }), encoding="utf-8")
    configured = build_config_snapshot(str(cfg))
    assert configured["caps"]["max_same_strategy_lots"] == 4


def test_snapshot_writer_is_idempotent_across_trading_days_and_1500(tmp_path):
    runtime = _write_cfg(tmp_path, [
        {"id": "depv2", "strategy": "DEPV2", "mode": "real"},
    ])
    cfg = runtime["config_path"]
    log_dir = runtime["log_dir"]
    Path(log_dir).mkdir(parents=True, exist_ok=True)
    # Two consecutive TAIFEX days, no restart; 15:00 TPE is the day boundary.
    first = book.taifex_trading_date(datetime(2026, 12, 30, 14, 59, tzinfo=TZ))
    second = book.taifex_trading_date(datetime(2026, 12, 30, 15, 0, tzinfo=TZ))
    assert first == "2026-12-30" and second == "2026-12-31"
    p1 = write_config_snapshot(cfg, log_dir, first)
    before = Path(p1).read_text(encoding="utf-8")
    write_config_snapshot(cfg, log_dir, first)
    assert Path(p1).read_text(encoding="utf-8") == before
    p2 = write_config_snapshot(cfg, log_dir, second)
    assert Path(p1).is_file() and Path(p2).is_file()
    assert p1 != p2


def test_cli_writes_monthly_files_and_posts_only_with_flag(tmp_path, monkeypatch):
    runtime, _sent = _dec31(tmp_path, monkeypatch)
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump({
        "notifications": {
            "discord_bot_token": "tok",
            "discord_channel_id": "1",
            "discord_daily_report_channel_id": "2",
        },
    }), encoding="utf-8")
    sent = []

    def fake_deliver(self, content, target):
        sent.append((content, target))
        return True

    monkeypatch.setattr("src.live.discord_notify.DiscordNotifier._deliver", fake_deliver)
    import run_bot_cli
    code = run_bot_cli.main([
        "monthly-netting", "--config", runtime["config_path"],
        "--month", "2026-12", "--as-of", "2026-12-31 14:00",
    ])
    assert code == 0
    json_path, md_path = monthly_paths(runtime["log_dir"], "2026-12")
    assert Path(json_path).is_file() and Path(md_path).is_file()
    text = Path(md_path).read_text(encoding="utf-8")
    assert "Monthly netting report" in text
    assert "pending replay (part 2)" in text
    assert "Measure only" in text
    assert sent == []
    code = run_bot_cli.main([
        "monthly-netting", "--config", runtime["config_path"],
        "--month", "2026-12", "--as-of", "2026-12-31 14:00",
        "--post", "--settings", str(settings),
    ])
    assert code == 0
    assert sent and sent[0][1] == "2"


def _month_open_runtime(tmp_path, day, fill_time):
    from tests.test_scorecard_build import _install, _order
    inst = _install(
        tmp_path, day=day, paper=True,
        orders=[_order("M1", 0, 1, 39000, fill_time)],
    )
    settings = tmp_path / "settings.yaml"
    settings.write_text(yaml.safe_dump({
        "notifications": {
            "discord_bot_token": "tok",
            "discord_channel_id": "1",
            "discord_daily_report_channel_id": "2",
        },
    }), encoding="utf-8")
    return inst


@pytest.mark.parametrize("wall", WALL, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_month_rollover_posts_finished_month_once(tmp_path, monkeypatch, wall):
    from src.scorecard.generate import generate_due
    from src.scorecard.monthly_netting import posted_marker

    _freeze_now(monkeypatch, wall)
    inst = _month_open_runtime(tmp_path, "2026-12-01", "2026-12-01 10:00:00")
    sent = []

    def fake_deliver(self, content, target):
        sent.append(target)
        return True

    monkeypatch.setattr("src.live.discord_notify.DiscordNotifier._deliver", fake_deliver)
    now = datetime(2026, 12, 1, 14, 0)
    generate_due(inst["runtime"], now=now.replace(tzinfo=TZ))
    assert sent == ["2"]
    marker = posted_marker(inst["runtime"]["log_dir"], "2026-11")
    assert Path(marker).is_file()
    generate_due(inst["runtime"], now=now.replace(tzinfo=TZ))
    assert sent == ["2"]

    from tests.test_scorecard_build import _order
    state = Path(inst["state"])
    orders = state / "net_orders.jsonl"
    orders.write_text(
        orders.read_text(encoding="utf-8")
        + json.dumps(_order("M2", 1, 0, 39010, "2026-12-02 10:00:00")) + "\n",
        encoding="utf-8")
    generate_due(inst["runtime"], now=datetime(2026, 12, 2, 14, 0, tzinfo=TZ))
    assert sent == ["2"]


def test_generate_due_writes_one_snapshot_per_trading_day_across_1500(tmp_path):
    from src.scorecard.generate import generate_due
    from src.scorecard.monthly_netting import snapshot_path
    from tests.test_scorecard_build import _install, _order

    inst = _install(
        tmp_path, day="2026-12-30", paper=True,
        orders=[_order("S1", 0, 1, 39000, "2026-12-30 14:00:00")],
    )
    runtime = inst["runtime"]
    generate_due(runtime, now=datetime(2026, 12, 30, 14, 0, tzinfo=TZ))
    first = snapshot_path(runtime["log_dir"], "2026-12-30")
    assert Path(first).is_file()
    before = Path(first).read_text(encoding="utf-8")

    orders = Path(inst["state"]) / "net_orders.jsonl"
    orders.write_text(
        orders.read_text(encoding="utf-8")
        + json.dumps(_order("S2", 1, 0, 39010, "2026-12-30 15:30:00")) + "\n",
        encoding="utf-8")
    generate_due(runtime, now=datetime(2026, 12, 31, 14, 0, tzinfo=TZ))
    second = snapshot_path(runtime["log_dir"], "2026-12-31")
    assert Path(second).is_file()
    assert first != second

    cfg = Path(runtime["config_path"])
    text = cfg.read_text(encoding="utf-8").replace("max_net_lots: 3", "max_net_lots: 1")
    cfg.write_text(text + "\n# changed\n", encoding="utf-8")
    generate_due(runtime, now=datetime(2026, 12, 31, 14, 0, tzinfo=TZ))
    assert Path(first).read_text(encoding="utf-8") == before
    assert Path(second).is_file()


def test_failed_send_same_day_does_not_reread_the_month(tmp_path, monkeypatch):
    from src.scorecard.generate import generate_due
    from src.scorecard import monthly_netting

    inst = _month_open_runtime(tmp_path, "2026-12-01", "2026-12-01 10:00:00")
    monkeypatch.setattr(
        "src.live.discord_notify.DiscordNotifier._deliver",
        lambda *a, **k: False)
    now = datetime(2026, 12, 1, 14, 0, tzinfo=TZ)
    generate_due(inst["runtime"], now=now)
    reads = {"n": 0}
    real = monthly_netting.build_report

    def counted(*args, **kwargs):
        reads["n"] += 1
        return real(*args, **kwargs)

    monkeypatch.setattr(monthly_netting, "build_report", counted)
    generate_due(inst["runtime"], now=now)
    assert reads["n"] == 0


@pytest.mark.parametrize("wall", WALL, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_failed_monthly_post_leaves_no_marker_and_retries(tmp_path, monkeypatch, wall):
    from src.scorecard.generate import generate_due
    from src.scorecard.monthly_netting import posted_marker

    _freeze_now(monkeypatch, wall)
    inst = _month_open_runtime(tmp_path / "fail", "2026-12-01", "2026-12-01 10:00:00")
    calls = {"n": 0}

    def flaky(self, content, target):
        calls["n"] += 1
        return calls["n"] > 1

    monkeypatch.setattr("src.live.discord_notify.DiscordNotifier._deliver", flaky)
    now = datetime(2026, 12, 1, 14, 0, tzinfo=TZ)
    generate_due(inst["runtime"], now=now)
    marker = posted_marker(inst["runtime"]["log_dir"], "2026-11")
    assert not Path(marker).is_file()
    builds = {"n": 0}
    real_build = __import__("src.scorecard.monthly_netting", fromlist=["build_report"]).build_report

    def counted(*args, **kwargs):
        builds["n"] += 1
        return real_build(*args, **kwargs)

    monkeypatch.setattr("src.scorecard.monthly_netting.build_report", counted)
    generate_due(inst["runtime"], now=now)
    assert builds["n"] == 0
    assert not Path(marker).is_file()

    generate_due(inst["runtime"], now=datetime(2026, 12, 2, 14, 0, tzinfo=TZ))
    assert not Path(marker).is_file()
    assert calls["n"] == 1
    assert builds["n"] == 0


@pytest.mark.parametrize("wall", WALL, ids=lambda t: t.strftime("%Y-%m-%d %H:%M"))
def test_generate_due_skips_record_reads_when_gate_is_closed(tmp_path, monkeypatch, wall):
    from src.scorecard.generate import generate_due
    from src.scorecard.monthly_netting import posted_marker
    from tests.test_scorecard_build import _install, _order

    _freeze_now(monkeypatch, wall)
    quiet = _install(
        tmp_path / "quiet", day="2026-12-21", paper=True,
        orders=[_order("Q1", 0, 1, 39000, "2026-12-21 10:00:00")],
    )
    generate_due(quiet["runtime"], now=datetime(2026, 12, 21, 14, 0, tzinfo=TZ))

    rolled = _month_open_runtime(tmp_path / "rolled", "2026-12-01", "2026-12-01 10:00:00")
    monkeypatch.setattr(
        "src.live.discord_notify.DiscordNotifier._deliver",
        lambda *a, **k: True)
    generate_due(rolled["runtime"], now=datetime(2026, 12, 1, 14, 0, tzinfo=TZ))
    assert Path(posted_marker(rolled["runtime"]["log_dir"], "2026-11")).is_file()

    def boom(*_a, **_k):
        raise AssertionError("record reader called")

    monkeypatch.setattr("src.scorecard.book.read_session", boom)
    monkeypatch.setattr("src.scorecard.book.read_orders", boom)
    monkeypatch.setattr("src.scorecard.monthly_netting.record_clock", boom)
    monkeypatch.setattr("src.scorecard.monthly_netting.build_report", boom)
    monkeypatch.setattr("src.scorecard.monthly_netting.build_config_snapshot", boom)
    from src.scorecard.monthly_netting import (
        maybe_post_finished_month, maybe_write_daily_snapshot,
    )
    for _ in range(25):
        maybe_write_daily_snapshot(
            quiet["runtime"], now=datetime(2026, 12, 21, 14, 0, tzinfo=TZ))
        maybe_post_finished_month(
            quiet["runtime"], now=datetime(2026, 12, 21, 14, 0, tzinfo=TZ))
        maybe_write_daily_snapshot(
            rolled["runtime"], now=datetime(2026, 12, 1, 14, 0, tzinfo=TZ))
        maybe_post_finished_month(
            rolled["runtime"], now=datetime(2026, 12, 1, 14, 0, tzinfo=TZ))
        generate_due(quiet["runtime"], now=datetime(2026, 12, 21, 14, 0, tzinfo=TZ))
        generate_due(rolled["runtime"], now=datetime(2026, 12, 1, 14, 0, tzinfo=TZ))


def test_post_marker_follows_delivery_outcome(tmp_path, monkeypatch):
    from src.scorecard.generate import generate_due
    from src.scorecard.monthly_netting import posted_marker

    def run(name, deliver):
        inst = _month_open_runtime(tmp_path / name, "2026-12-01", "2026-12-01 10:00:00")
        monkeypatch.setattr("src.live.discord_notify.DiscordNotifier._deliver", deliver)
        generate_due(inst["runtime"], now=datetime(2026, 12, 1, 14, 0, tzinfo=TZ))
        return Path(posted_marker(inst["runtime"]["log_dir"], "2026-11")).is_file()

    assert run("ok", lambda *a, **k: True) is True
    assert run("fail", lambda *a, **k: False) is False

    def slow(*_a, **_k):
        import time
        time.sleep(11)
        return True

    assert run("unknown", slow) is True


def _conflict_report_reference(sleeve_events, real_ids, as_of, month, sleeve_trips):
    """Pre-sweep minute walk. Kept so the event sweep can be checked against it."""
    from src.scorecard.monthly_netting import _month, _pos_at

    stamps = [e["t"] for e in sleeve_events if e["sid"] in real_ids]
    empty = {"episodes": 0, "bars": 0, "entries_per_sleeve": {}, "net_per_sleeve": {}}
    if not stamps:
        return empty
    sids = sorted(real_ids)
    cursor = min(stamps).replace(second=0, microsecond=0)
    end = as_of.replace(second=0, microsecond=0)
    minutes = {}
    while cursor <= end:
        minutes[cursor] = {sid: _pos_at(sleeve_events, sid, cursor) for sid in sids}
        cursor += timedelta(minutes=1)
    episodes = bars = 0
    run = False
    entries = {sid: 0 for sid in sids}
    nets = {sid: 0.0 for sid in sids}
    prev = {sid: 0 for sid in sids}
    for t in sorted(minutes):
        vals = list(minutes[t].values())
        flag = any(v > 0 for v in vals) and any(v < 0 for v in vals)
        if flag:
            bars += 1
            if not run:
                episodes += 1
            run = True
        else:
            run = False
        if _month(book.taifex_trading_date(t)) == month:
            for sid in sids:
                now_pos, was = minutes[t][sid], prev.get(sid, 0)
                others = [minutes[t][o] for o in sids if o != sid]
                if was == 0 and now_pos != 0 and (
                        (now_pos > 0 and any(v < 0 for v in others))
                        or (now_pos < 0 and any(v > 0 for v in others))):
                    entries[sid] += 1
                    key = t.strftime("%Y-%m-%d %H:%M")
                    for trip in sleeve_trips:
                        if str(trip.get("entry_time") or "")[:16] == key and trip.get("net_pnl") is not None:
                            nets[sid] += float(trip["net_pnl"])
        prev = dict(minutes[t])
    return {"episodes": episodes, "bars": bars,
            "entries_per_sleeve": {k: v for k, v in entries.items() if v},
            "net_per_sleeve": {k: round(v, 2) for k, v in nets.items() if entries.get(k)}}


def _conflict_inputs(runtime, as_of):
    from src.scorecard.monthly_netting import _real_ids, _sessions, _sleeve_events

    log_dir = runtime["log_dir"]
    _status, state_path, state = book.find_state(log_dir)
    raw = book.read_orders(str(Path(state_path).parent / book.ORDERS_NAME))
    grouped = book.group_orders(raw)
    legs = book.leg_index(log_dir, state)
    names = {sid: name for _p, sid, name in book._sleeve_dirs(log_dir, state)}
    built = book.build_trips(
        log_dir, grouped, legs, symbol=runtime["symbol"], now=as_of,
        sleeve_strategies=names)
    sessions = _sessions(log_dir, state)
    real_ids = _real_ids(state)
    return _sleeve_events(sessions, real_ids), real_ids, built["sleeve_trips"]


def test_conflict_sweep_matches_minute_reference_on_dec31_fixture(tmp_path, monkeypatch):
    from src.scorecard.monthly_netting import conflict_report

    runtime, _sent = _dec31(tmp_path, monkeypatch)
    cases = (
        ("2026-12", datetime(2026, 12, 31, 14, 0, tzinfo=TZ)),
        ("2027-01", datetime(2026, 12, 31, 18, 30, tzinfo=TZ)),
        ("2027-01", datetime(2026, 12, 31, 21, 5, tzinfo=TZ)),
        ("2027-01", datetime(2026, 12, 31, 22, 0, tzinfo=TZ)),
    )
    for month, as_of in cases:
        events, real_ids, trips = _conflict_inputs(runtime, as_of)
        got = conflict_report(events, real_ids, as_of, month, trips)
        expect = _conflict_report_reference(events, real_ids, as_of, month, trips)
        assert got == expect, (month, as_of, got, expect)

    # Seconds past the minute count from the following minute, same as the walk.
    stamp = datetime(2026, 12, 31, 17, 0, 30, tzinfo=TZ)
    events = [
        {"t": datetime(2026, 12, 31, 16, 31, tzinfo=TZ), "sid": "depv2",
         "kind": "entry", "side": "LONG", "lots": 1},
        {"t": stamp, "sid": "v3", "kind": "entry", "side": "SHORT", "lots": 1},
        {"t": datetime(2026, 12, 31, 18, 1, tzinfo=TZ), "sid": "v3",
         "kind": "exit", "side": "SHORT", "lots": 1},
    ]
    as_of = datetime(2026, 12, 31, 18, 30, tzinfo=TZ)
    real_ids = {"depv2", "v3"}
    assert conflict_report(events, real_ids, as_of, "2027-01", []) == (
        _conflict_report_reference(events, real_ids, as_of, "2027-01", []))


def test_flat_points_follow_log_order_when_times_are_out_of_order():
    from src.scorecard.monthly_netting import flat_points

    def at(hour):
        return datetime(2026, 12, 1, hour, 0, tzinfo=TZ)

    # The 10:00 row is logged last, so it still sets the net at 11:00.
    orders = [{"time": f"2026-12-01 {hh}:00", "net_to": net}
              for hh, net in (("09", 1), ("11", 1), ("bad", 5), ("12", 0), ("10", 0))]
    assert flat_points(orders, [], set(), {}, at(13), None) == [
        at(10), at(11), at(12), at(13)]
    assert flat_points(orders[:3], [], set(), {}, at(13), None) == []
    assert flat_points([], [], set(), {}, at(13), None) == [at(13)]


def _daily_history(tmp_path, first, last):
    """Four real sleeves, one round trip each per weekday."""
    from tests.test_scorecard_build import _trade, _write_orders, _write_session, _write_state

    live = tmp_path / "live"
    state = tmp_path / "portfolio"
    live.mkdir(parents=True)
    sids = ("v3", "short", "depv2", "long")
    sides = {"v3": "SHORT", "short": "SHORT", "depv2": "LONG", "long": "LONG"}
    trades = {sid: [] for sid in sids}
    orders = []
    seq = 1
    day = first
    while day <= last:
        if day.weekday() < 5:
            for i, sid in enumerate(sids):
                entry = day.replace(hour=9, minute=10 + i)
                exit_at = day.replace(hour=11, minute=10 + i)
                entry_s = entry.strftime("%Y-%m-%d %H:%M")
                exit_s = exit_at.strftime("%Y-%m-%d %H:%M")
                trades[sid].append(_trade(
                    side=sides[sid], entry_dt=entry_s, exit_dt=exit_s,
                    sim_in=39000, sim_out=39010, real_in=39000, real_out=39010,
                    seq_in=f"{seq:013d}", seq_out=f"{seq + 1:013d}"))
                orders.append({
                    "symbol": "TMF00", "current_net_qty": 0, "target_net_qty": 1,
                    "delta_qty": 1, "buy_sell": "BUY", "qty": 1,
                    "seq_no": f"{seq:013d}", "fill_price": 39000, "fill_qty": 1,
                    "fill_time": entry_s + ":00", "price_source": "deal",
                    "execution_mode": "auto",
                    "ts": entry_s.replace(" ", "T") + ":00+08:00",
                })
                seq += 2
        day += timedelta(days=1)
    sleeves = []
    for sid in sids:
        _write_session(live, sid, trades[sid], saved_at="2026-12-31 13:45:01")
        sleeves.append({
            "sleeve_id": sid, "strategy_name": sid, "execution_mode": "real",
            "virtual_position": 0, "trades": len(trades[sid]),
        })
    _write_state(state, sleeves, updated_at="2026-12-31T13:45:01+08:00")
    _write_orders(state, orders)
    return _write_cfg(tmp_path, [
        {"id": sid, "strategy": sid, "mode": "real"} for sid in sids
    ])


def test_month_build_work_is_bounded_by_history_not_days(tmp_path, monkeypatch):
    """Counts work, not seconds: a cold process spends most of a build
    importing ``holidays``, so a wall-clock limit measured the machine."""
    from src.utils import fileio

    as_of = datetime(2026, 12, 31, 14, 0, tzinfo=TZ)
    opened = []
    real_open = fileio.open_shared
    monkeypatch.setattr(
        fileio, "open_shared", lambda path: opened.append(path) or real_open(path))

    def measure(name, first, last):
        runtime = _daily_history(tmp_path / name, first, last)
        build_report(runtime, "2026-12", as_of=as_of)  # imports, calendar memos
        opened.clear()
        calls = 0

        def count(_frame, event, _arg):
            nonlocal calls
            calls += event in ("call", "c_call")

        previous = sys.getprofile()
        sys.setprofile(count)
        try:
            doc = build_report(runtime, "2026-12", as_of=as_of)
        finally:
            sys.setprofile(previous)
        assert doc["month"] == "2026-12"
        assert doc["conflicts"]["episodes"] >= 1
        return len(doc["bridge"]["days"]), len(opened), calls

    end = datetime(2026, 12, 31)
    one_day = measure("day", datetime(2026, 10, 1), datetime(2026, 12, 1))
    three_months = measure("three", datetime(2026, 10, 1), end)
    six_months = measure("six", datetime(2026, 7, 1), end)

    # Files are read a fixed number of times, not once per trading day.
    assert one_day[0] == 1 and six_months[0] > 20
    assert one_day[1] == three_months[1] == six_months[1] > 0
    # Twice the history is about twice the work (1.95x). Rescanning every
    # order at every timestamp made it 2.9x.
    assert six_months[2] < 2.4 * three_months[2], (three_months, six_months)
