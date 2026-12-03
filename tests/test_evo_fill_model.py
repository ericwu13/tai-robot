"""#410b evolution fill model: price-based cost, stop_first, master defaults.

The honest model (next_open / stop_first / cost on) is opt-in. Engine and
broker defaults stay on_close, limit_first, and cost off, which is what
live and the GUI construct.
"""

from __future__ import annotations

import hashlib
import inspect
import math
import os
from datetime import datetime, timedelta
from decimal import Decimal, ROUND_HALF_UP

import pytest
import yaml

from src.backtest.broker import (
    MTX_COMMISSION_RT,
    MTX_SLIPPAGE_RT,
    TMF_COMMISSION_RT,
    TMF_SLIPPAGE_RT,
    TX_COMMISSION_RT,
    TX_SLIPPAGE_RT,
    OrderSide,
    SimulatedBroker,
    Trade,
    commission_slippage_rt,
    round_trip_cost,
    tax_side,
)
from src.backtest.engine import BacktestEngine
from src.backtest.metrics import calculate_metrics
from src.backtest.strategy import BacktestStrategy
from src.evolution.evaluator import MC_TRIALS, monte_carlo_robustness
from src.evolution.fill_model import (
    HONEST_FILL_MODEL,
    MASTER_FILL_MODEL,
    FillModel,
    evolution_engine,
    load_fill_model,
)
from src.evolution.forward_ledger import backtest_trades
from src.evolution.history import build_evolution_record, store_source
from src.market_data.models import Bar


def _ref_tax(price: int, point_value: int) -> int:
    dec = Decimal(price) * Decimal(point_value) * Decimal("0.00002")
    return int(dec.quantize(Decimal("1"), rounding=ROUND_HALF_UP))


def _bar(i: int, price: int = 20000) -> Bar:
    return Bar(
        symbol="TX", dt=datetime(2026, 10, 9, 9, 0) + timedelta(minutes=i),
        open=price, high=price, low=price, close=price, volume=1, interval=60,
    )


class _FlatRoundTrip(BacktestStrategy):
    kline_type = 0
    kline_minute = 1

    def required_bars(self):
        return 1

    def on_bar(self, bar, data_store, broker):
        if broker.position_size == 0:
            broker.entry("L", OrderSide.LONG)
        else:
            broker.close("L")


class _ArmBoth(BacktestStrategy):
    """Enter, then park a stop and a limit the next bar can hit both of."""

    kline_type = 0
    kline_minute = 1

    def required_bars(self):
        return 1

    def on_bar(self, bar, data_store, broker):
        if broker.position_size == 0:
            broker.entry("L", OrderSide.LONG)
        else:
            broker.exit("X", "L", limit=110, stop=90)


class _Numeric(BacktestStrategy):
    kline_type = 0
    kline_minute = 1

    def __init__(self, n: int = 5):
        self.n = n

    def required_bars(self):
        return 1

    def on_bar(self, bar, data_store, broker):
        return None


def _close(point_value: int, entry: int, exit_price: int, *, enabled: bool, qty: int = 1):
    broker = SimulatedBroker(point_value=point_value, cost_enabled=enabled)
    broker.position_size = qty
    broker.position_side = OrderSide.LONG
    broker.entry_price = entry
    broker._close_position("x", exit_price, 1)
    return broker.trades[-1]


# ── tax and cost ─────────────────────────────────────────────────────


def test_tax_matches_half_up_table():
    assert (TMF_COMMISSION_RT, TMF_SLIPPAGE_RT) == (16, 36)
    assert (MTX_COMMISSION_RT, MTX_SLIPPAGE_RT) == (40, 90)
    assert (TX_COMMISSION_RT, TX_SLIPPAGE_RT) == (90, 160)
    assert commission_slippage_rt(10) == (16, 36)
    assert commission_slippage_rt(50) == (40, 90)
    assert commission_slippage_rt(200) == (90, 160)

    # TX 42,022 → 168/side, 336 round trip. MTX 42/84. TMF 8/16.
    assert tax_side(42022, 200) == _ref_tax(42022, 200) == 168
    assert tax_side(42022, 50) == _ref_tax(42022, 50) == 42
    assert tax_side(42022, 10) == _ref_tax(42022, 10) == 8
    assert tax_side(42022, 200) * 2 == 336
    assert tax_side(42022, 50) * 2 == 84
    assert tax_side(42022, 10) * 2 == 16
    # 41,400 → TX 332 round trip, MTX 82.
    assert tax_side(41400, 200) * 2 == 332
    assert tax_side(41400, 50) * 2 == 82
    # Half up, not banker's round. 0.5 → 1, 2.5 → 3.
    assert tax_side(125, 200) == 1
    assert tax_side(625, 200) == 3
    assert round(0.5) == 0
    assert round(2.5) == 2


def test_cost_from_prices_and_off_matches_gross():
    gross = (41400 - 42022) * 200
    off = _close(200, 42022, 41400, enabled=False)
    assert off.pnl == gross
    assert off.cost == 0

    on = _close(200, 42022, 42022, enabled=True)
    assert on.cost == 168 + 168 + 90 + 160
    assert on.pnl == -on.cost

    mtx = _close(50, 42022, 42022, enabled=True)
    assert mtx.cost == 42 + 42 + 40 + 90
    tmf = _close(10, 42022, 42022, enabled=True)
    assert tmf.cost == 8 + 8 + 16 + 36
    two = _close(200, 42022, 42022, enabled=True, qty=2)
    assert two.cost == on.cost * 2
    assert two.pnl == -two.cost
    assert round_trip_cost(42022, 42022, 200, 1) == on.cost


def test_stop_first_takes_the_stop_unless_the_open_gapped_the_limit():
    bars = [
        Bar("TX", datetime(2026, 1, 5, 9, 0), 100, 100, 100, 100, 1, 60),
        Bar("TX", datetime(2026, 1, 5, 9, 1), 100, 120, 80, 100, 1, 60),
    ]
    limit = BacktestEngine(
        _ArmBoth(), point_value=1, ambiguous_bar_policy="limit_first").run(bars)
    stop = BacktestEngine(
        _ArmBoth(), point_value=1, ambiguous_bar_policy="stop_first").run(bars)
    assert limit.trades[0].exit_price == 110
    assert stop.trades[0].exit_price == 90
    assert limit.trades[0].pnl == 10
    assert stop.trades[0].pnl == -10

    broker = SimulatedBroker(ambiguous_bar_policy="stop_first")
    # Open gapped through the limit: the limit still fills.
    assert broker._resolve_exit(120, 121, 80, 110, 90, OrderSide.LONG) == 120


def test_cost_off_pnl_matches_a_direct_engine_and_defaults_are_master():
    bars = [_bar(0, 42022), _bar(1, 42022)]
    default = BacktestEngine(_FlatRoundTrip(), point_value=200).run(bars)
    explicit = BacktestEngine(
        _FlatRoundTrip(), point_value=200, fill_mode="on_close",
        cost_enabled=False, ambiguous_bar_policy="limit_first").run(bars)
    gui = BacktestEngine(
        _FlatRoundTrip(), point_value=200, fill_mode="next_open").run(bars)
    assert [t.pnl for t in default.trades] == [t.pnl for t in explicit.trades]
    assert all(t.cost == 0 and t.pnl == 0 for t in default.trades)
    assert all(t.cost == 0 for t in gui.trades)
    assert default.broker.cost_enabled is False
    assert default.broker.ambiguous_bar_policy == "limit_first"
    assert default.broker.fill_mode == "on_close"
    assert gui.broker.fill_mode == "next_open"
    assert gui.broker.cost_enabled is False
    assert gui.broker.ambiguous_bar_policy == "limit_first"

    broker_sig = inspect.signature(SimulatedBroker.__init__)
    engine_sig = inspect.signature(BacktestEngine.__init__)
    assert broker_sig.parameters["fill_mode"].default == "on_close"
    assert broker_sig.parameters["cost_enabled"].default is False
    assert broker_sig.parameters["ambiguous_bar_policy"].default == "limit_first"
    assert engine_sig.parameters["fill_mode"].default == "on_close"
    assert engine_sig.parameters["cost_enabled"].default is False
    assert engine_sig.parameters["ambiguous_bar_policy"].default == "limit_first"
    assert "session_force_close" not in engine_sig.parameters
    with pytest.raises(ValueError):
        SimulatedBroker(ambiguous_bar_policy="market")


def test_legacy_session_stays_limit_first_and_cost_off():
    restored = SimulatedBroker.from_dict({
        "point_value": 200,
        "fill_mode": "on_close",
        "position_size": 0,
        "trades": [],
        "equity_curve": [],
    })
    assert restored.cost_enabled is False
    assert restored.ambiguous_bar_policy == "limit_first"
    junk = SimulatedBroker.from_dict({
        "point_value": 200,
        "ambiguous_bar_policy": "nope",
        "cost_enabled": "yes",
        "trades": [{"tag": "L", "side": "LONG", "qty": 1,
                    "entry_price": 1, "exit_price": 1,
                    "entry_bar_index": 0, "exit_bar_index": 1, "pnl": 5}],
    })
    assert junk.ambiguous_bar_policy == "limit_first"
    assert junk.cost_enabled is False
    assert junk.trades[0].cost == 0
    assert junk.trades[0].pnl == 5

    live = SimulatedBroker(point_value=200)
    live.position_size = 1
    live.position_side = OrderSide.LONG
    live.entry_price = 42022
    live.cost_enabled = True
    live.ambiguous_bar_policy = "stop_first"
    live._close_position("x", 42022, 1)
    again = SimulatedBroker.from_dict(live.to_dict())
    assert again.cost_enabled is True
    assert again.ambiguous_bar_policy == "stop_first"
    assert again.trades[0].cost == live.trades[0].cost
    assert again.trades[0].pnl == live.trades[0].pnl


# ── master statistics that #410 changed and this PR does not ─────────


def test_mc_trials_and_sharpe_stay_on_master():
    assert MC_TRIALS == 3
    trades = [
        Trade("a", OrderSide.LONG, 1, 100, 110, 0, 1, pnl=10),
        Trade("b", OrderSide.LONG, 1, 100, 130, 1, 2, pnl=30),
    ]
    metrics = calculate_metrics(trades, [10, 40])
    returns = [10, 30]
    mean = sum(returns) / len(returns)
    var = sum((r - mean) ** 2 for r in returns) / (len(returns) - 1)
    assert metrics.sharpe_ratio == pytest.approx((mean / math.sqrt(var)) * math.sqrt(len(returns)))
    assert metrics.sharpe_ratio == pytest.approx(2.0)


def test_monte_carlo_zero_mean_and_population_variance(monkeypatch):
    bars = [_bar(i) for i in range(4)]
    monkeypatch.setattr(
        "src.evolution.evaluator.compute_fitness",
        lambda result: type("F", (), {"composite": 0.0})(),
    )
    assert monte_carlo_robustness(_Numeric, bars, trials=3, seed=1) == (0.0, 0.0)

    seq = [1.0, 2.0, 3.0]
    monkeypatch.setattr(
        "src.evolution.evaluator.compute_fitness",
        lambda result: type("F", (), {"composite": seq.pop(0)})(),
    )
    _mean, cv = monte_carlo_robustness(_Numeric, bars, trials=3, seed=1)
    population = ((1.0 + 0.0 + 1.0) / 3) ** 0.5 / 2
    sample = (1.0) ** 0.5 / 2
    assert cv == pytest.approx(population)
    assert cv != pytest.approx(sample)


# ── helper wiring ────────────────────────────────────────────────────


def test_missing_settings_are_master_and_example_does_not_flip():
    assert load_fill_model("/no/such/settings.yaml") == MASTER_FILL_MODEL
    example = os.path.join(
        os.path.dirname(os.path.dirname(__file__)), "settings.example.yaml")
    block = yaml.safe_load(open(example, encoding="utf-8"))["evolution"]["fill_model"]
    assert block == {
        "fill_mode": "on_close",
        "fill_policy": "limit_first",
        "cost_enabled": False,
    }


def test_forward_ledger_uses_helper_cost_and_max_bars(monkeypatch):
    seen = {}
    real = evolution_engine

    def spy(cls, bars, point_value, *, max_bars, **kwargs):
        seen["max_bars"] = max_bars
        seen["n"] = len(list(bars))
        seen["model"] = kwargs.get("model")
        return real(cls, bars, point_value, max_bars=max_bars, **kwargs)

    monkeypatch.setattr("src.evolution.fill_model.evolution_engine", spy)
    bars = [_bar(0, 20000), _bar(1, 20000)]
    model = FillModel("on_close", "limit_first", True)
    trades = backtest_trades(_FlatRoundTrip, bars, 200, model=model)
    assert seen["max_bars"] == max(5000, seen["n"])
    assert seen["model"] == model
    assert len(trades) == 1
    assert trades[0].cost == 80 + 80 + 90 + 160
    assert trades[0].pnl == -trades[0].cost

    plain = backtest_trades(_FlatRoundTrip, bars, 200, fill_mode="on_close",
                            model=MASTER_FILL_MODEL)
    assert plain[0].pnl == 0
    assert plain[0].cost == 0


def test_run_ab_default_matches_master_engine(monkeypatch):
    from src.evolution.pipeline import run_ab_backtest

    bars = [_bar(i, 20000) for i in range(6)]
    direct = BacktestEngine(
        _FlatRoundTrip(), point_value=200, max_bars=max(5000, len(bars))).run(bars)
    via = run_ab_backtest(_FlatRoundTrip, bars, 200, "flat")
    assert [t.pnl for t in via.result.trades] == [t.pnl for t in direct.trades]
    assert all(t.cost == 0 for t in via.result.trades)

    monkeypatch.setattr(
        "src.evolution.fill_model.load_fill_model",
        lambda path=None: HONEST_FILL_MODEL)
    honest = run_ab_backtest(_FlatRoundTrip, bars, 200, "flat")
    assert sum(t.pnl for t in honest.result.trades) < sum(t.pnl for t in direct.trades)


# ── replay harness ───────────────────────────────────────────────────


_BASE_SRC = """
from src.backtest.strategy import BacktestStrategy
from src.backtest.broker import OrderSide


class ReplayBase(BacktestStrategy):
    kline_type = 0
    kline_minute = 1

    def required_bars(self):
        return 1

    def on_bar(self, bar, data_store, broker):
        if broker.position_size == 0:
            broker.entry("L", OrderSide.LONG)
        else:
            broker.close("L")
"""

_CAND_SRC = _BASE_SRC.replace("ReplayBase", "ReplayCand")


def _tree(root: str) -> list[tuple[str, str]]:
    found = []
    for dirpath, dirs, files in os.walk(root):
        dirs.sort()
        for name in sorted(files):
            path = os.path.join(dirpath, name)
            digest = hashlib.sha256(open(path, "rb").read()).hexdigest()
            found.append((os.path.relpath(path, root), digest))
    return found


def _fixture(tmp_path, status: str):
    from scripts.replay_evo_scoring import score_attempt

    bot = tmp_path / "replay-bot"
    bot.mkdir(parents=True)
    (bot / "settings.yaml").write_text("evolution:\n  fill_model:\n    cost_enabled: false\n",
                                       encoding="utf-8")
    inc = store_source(str(bot), _BASE_SRC)
    cand = store_source(str(bot), _CAND_SRC)
    from src.ai.code_sandbox import load_strategy_from_source
    bars = [_bar(i, 20000) for i in range(40)]
    skeleton = {
        "thresholds": {"paper_gate": "absolute", "real_gate": "absolute",
                       "relative": {"fold_days": 14}},
        "gates": {"promotion_gate": {"mode": "absolute"}},
        "directives": {"action": "change"},
    }
    assembled, _base, _cand = score_attempt(
        skeleton, bars, point_value=200, model=MASTER_FILL_MODEL,
        capital_base=100_000,
        baseline_cls=load_strategy_from_source(_BASE_SRC),
        candidate_cls=load_strategy_from_source(_CAND_SRC))
    real_status = "pass" if assembled.verdict.passed else "fail"
    record = build_evolution_record(
        ts="2026-10-10T05:06:00",
        bot="replay-bot",
        class_name="ReplayBase",
        source_hash=inc,
        candidate_class="ReplayCand",
        candidate_source_hash=cand,
        final_status=status or real_status,
        thresholds=skeleton["thresholds"],
        gates=skeleton["gates"],
        directives=skeleton["directives"],
    )
    record["ts_utc_offset_min"] = 480
    path = bot / "evolution_history.jsonl"
    path.write_text(
        __import__("json").dumps(record, ensure_ascii=False) + "\n",
        encoding="utf-8")
    return bot, bars, real_status


def test_replay_harness_reproduces_and_stays_read_only(tmp_path):
    from scripts.replay_evo_scoring import (
        format_report,
        harness_invalid,
        replay,
    )

    bot, bars, real_status = _fixture(tmp_path, "")
    before = _tree(str(tmp_path))
    report = replay(
        bot_dirs=[str(bot)], bars=bars, saturdays=("2026-10-10",),
        validate_weeks=("2026-10-10",), point_value=200)
    assert _tree(str(tmp_path)) == before
    assert report["scored"] == 1
    assert report["matches"] == 1
    assert report["invalid"] is False
    row = report["rows"][0]
    assert row["recorded"] == real_status
    assert row["master_status"] == real_status
    assert row["honest_pnl"] < row["master_pnl"]
    text = format_report(report)
    assert "no threshold applied" in text
    assert "2026-10-10" in text
    assert "INVALID" not in text
    assert "cand net P&L" in text
    assert harness_invalid(9, 10) is False
    assert harness_invalid(8, 10) is True

    # A recorded verdict the master re-run does not produce marks INVALID.
    flipped = "fail" if real_status == "pass" else "pass"
    bot2, bars2, _same = _fixture(tmp_path / "other", flipped)
    # _fixture nests the bot dir; point the replay at that bot.
    nested = bot2
    before2 = _tree(str(tmp_path / "other"))
    bad = replay(
        bot_dirs=[str(nested)], bars=bars2, saturdays=("2026-10-10",),
        validate_weeks=("2026-10-10",), point_value=200)
    assert _tree(str(tmp_path / "other")) == before2
    assert bad["invalid"] is True
    assert bad["matches"] == 0
    bad_text = format_report(bad)
    assert "HARNESS INVALID" in bad_text
    assert "replay-bot" in bad_text
    assert any("recorded" in line for line in bad["mismatches"])


def _bars_at(day: str, n: int = 24, price: int = 20000) -> list[Bar]:
    start = datetime.strptime(day, "%Y-%m-%d").replace(hour=10)
    return [
        Bar("TX", start + timedelta(minutes=i), price, price, price, price, 1, 60)
        for i in range(n)
    ]


def _history_line(bot, inc, cand, ts, status) -> dict:
    record = build_evolution_record(
        ts=ts, bot="replay-bot", class_name="ReplayBase", source_hash=inc,
        candidate_class="ReplayCand", candidate_source_hash=cand,
        final_status=status,
        thresholds={"paper_gate": "absolute", "real_gate": "absolute",
                    "relative": {"fold_days": 14}},
        gates={"promotion_gate": {"mode": "absolute"}},
        directives={"action": "change"},
    )
    record["ts_utc_offset_min"] = 480
    return record


def test_replay_week_rules_on_a_synthetic_fixture(tmp_path):
    """Validation weeks, the final re-run, missing input, and stale input."""
    import json
    from scripts.replay_evo_scoring import (
        DEFAULT_SATURDAYS,
        bars_asof,
        format_report,
        load_deployed_commits,
        replay,
        score_attempt,
    )
    from src.ai.code_sandbox import load_strategy_from_source

    bot = tmp_path / "replay-bot"
    bot.mkdir()
    inc = store_source(str(bot), _BASE_SRC)
    cand = store_source(str(bot), _CAND_SRC)
    bars = (_bars_at("2026-10-16") + _bars_at("2026-10-23")
            + _bars_at("2026-10-30"))
    skeleton = {
        "thresholds": {"paper_gate": "absolute", "real_gate": "absolute",
                       "relative": {"fold_days": 14}},
        "gates": {"promotion_gate": {"mode": "absolute"}},
        "directives": {"action": "change"},
    }
    assembled, _b, _c = score_attempt(
        skeleton, bars_asof(bars, "2026-10-31T05:00:00", 480),
        point_value=200, model=MASTER_FILL_MODEL, capital_base=100_000,
        baseline_cls=load_strategy_from_source(_BASE_SRC),
        candidate_cls=load_strategy_from_source(_CAND_SRC))
    real = "pass" if assembled.verdict.passed else "fail"
    flipped = "fail" if real == "pass" else "pass"
    lines = [
        _history_line(bot, inc, cand, "2026-10-17T05:06:00", flipped),
        _history_line(bot, inc, cand, "2026-10-31T05:01:00", flipped),
        _history_line(bot, inc, cand, "2026-10-31T05:20:00", real),
    ]
    (bot / "evolution_history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in lines), encoding="utf-8")
    commits = tmp_path / "deployed.csv"
    commits.write_text(
        "week,commit\n2026-10-31,abc123\n2026-11-07,unknown\n",
        encoding="utf-8")
    assert load_deployed_commits(commits) == {
        "2026-10-31": "abc123", "2026-11-07": "unknown",
    }
    before = _tree(str(tmp_path))
    report = replay(
        bot_dirs=[str(bot)], bars=bars,
        stale_inputs=("2026-10-24",),
        deployed_commits=load_deployed_commits(commits),
        point_value=200)
    assert _tree(str(tmp_path)) == before
    by_day = {week["saturday"]: week for week in report["weeks"]}
    assert [week["saturday"] for week in report["weeks"]] == list(DEFAULT_SATURDAYS)
    assert "missing input" in by_day["2026-10-03"]["labels"]
    assert "missing input" in by_day["2026-10-10"]["labels"]
    assert "no recorded baseline" in by_day["2026-10-24"]["labels"]
    assert "stale-input" in by_day["2026-10-24"]["labels"]
    assert by_day["2026-10-24"]["rows"]
    assert by_day["2026-10-24"]["rows"][0]["scored"] is True
    assert by_day["2026-10-31"]["deployed"] == "abc123"
    assert by_day["2026-11-07"]["deployed"] == "unknown"
    assert by_day["2026-09-26"]["deployed"] == "unknown"
    final = by_day["2026-10-31"]["rows"][0]
    assert final["ts"].startswith("2026-10-31T05:20:00")
    assert final["recorded"] == real
    assert final["matched"] is True
    assert report["invalid"] is False
    assert report["scored"] == 1
    text = format_report(report)
    assert "missing input" in text
    assert "no recorded baseline" in text
    assert "stale-input" in text
    assert "2026-10-31T05:01:00" not in "\n".join(report["mismatches"])
    assert "2026-10-17" not in "\n".join(report["mismatches"])

    lines[-1]["final_status"] = flipped
    (bot / "evolution_history.jsonl").write_text(
        "".join(json.dumps(row) + "\n" for row in lines), encoding="utf-8")
    bad = replay(
        bot_dirs=[str(bot)], bars=bars,
        stale_inputs=("2026-10-24",), point_value=200)
    assert bad["invalid"] is True
    assert any("2026-10-31T05:20:00" in line for line in bad["mismatches"])
    assert all("2026-10-31T05:01:00" not in line for line in bad["mismatches"])
    assert "HARNESS INVALID" in format_report(bad)
