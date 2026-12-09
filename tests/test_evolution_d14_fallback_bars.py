"""D14: weekly validation's fallback bars reach a single-TF strategy at its timeframe.

``_fallback_bars`` (no Capital API fetch) hands the bot's 1-min CSVs to
the validation backtests. ``BacktestEngine`` aggregates a 1-min feed only
for ``htf_intervals`` strategies, so before this fix a 15m or 60m
single-TF strategy was validated on 1-min bars. These tests drive the real
worker (``_start_evolution_pipeline``) and fail on the pre-fix code.
"""

from __future__ import annotations

import types
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import pytest

import run_backtest as rb
from src.live.bar_aggregator import aggregate_bars
from src.live.live_runner import LiveState, load_1m_bars_from_csvs
from tests.test_evolution_history import _assembly
from tests.test_evolution_min_design_trades import _InlineThread

_SRC = """
from src.backtest.strategy import BacktestStrategy


class D14Probe(BacktestStrategy):
    kline_type = 0
    kline_minute = {minute}
    htf_intervals = {htf}

    def required_bars(self):
        return 1

    def on_bar(self, bar, data_store, broker):
        return None
"""


def _write_csvs(bot_dir, days: int = 40) -> None:
    day = datetime(2026, 9, 1)
    written = 0
    while written < days:
        if day.weekday() < 5:
            rows = ["datetime,open,high,low,close,volume"]
            for i in range(300):
                dt = day.replace(hour=8, minute=45) + timedelta(minutes=i)
                rows.append(f"{dt:%Y/%m/%d %H:%M},20000,20010,19990,20005,1")
            (bot_dir / f"bars_1m_{day:%Y%m%d}.csv").write_text(
                "\n".join(rows) + "\n", encoding="utf-8")
            written += 1
        day += timedelta(days=1)


def _run(tmp_path, monkeypatch, *, minute: int, htf: list, mem_bars=()):
    from src.ai.code_sandbox import load_strategy_from_source
    import src.daily_report.changelog as changelog
    import src.evolution.paper_gate as paper_gate
    import src.evolution.pipeline as pipeline

    source = _SRC.format(minute=minute, htf=htf)
    cand = source.replace("D14Probe", "D14ProbeEvo1")
    cls = load_strategy_from_source(source)
    _write_csvs(tmp_path)
    seen = []
    side = types.SimpleNamespace(
        metrics=None, fitness=None, error="",
        result=types.SimpleNamespace(trades=[]))

    def _ab(strategy_cls, bars, *args, **kwargs):
        seen.append(list(bars))
        return side

    monkeypatch.setattr(pipeline, "run_ab_backtest", _ab)
    monkeypatch.setattr(
        pipeline, "run_multifold_validation", lambda *a, **k: ([], side, side))
    monkeypatch.setattr(pipeline, "eligible_for_validated_pool", lambda v: False)
    monkeypatch.setattr(
        paper_gate, "assemble_promotion_verdict", lambda **k: _assembly(False))
    monkeypatch.setattr(changelog, "append_changelog", lambda **k: None)
    monkeypatch.setattr(changelog, "load_changelog", lambda: [])
    monkeypatch.setattr(rb.threading, "Thread", _InlineThread)
    monkeypatch.setattr(rb, "_discord", None)
    chat = MagicMock()
    chat.send_message.return_value = '```json\n{"action": "change"}\n```\n'
    chat.one_shot.return_value = "```python\n" + cand + "\n```\n"
    chat.max_tokens = 1024
    chat.conversation = []
    runner = types.SimpleNamespace(
        state=LiveState.RUNNING, bot_dir=str(tmp_path), strategy=cls(),
        trading_mode="paper", point_value=10, target_interval=minute * 60,
        symbol="TMF00", get_bars=lambda: list(mem_bars))
    app = types.SimpleNamespace(
        _live_runner=runner,
        _settings={
            "evolution_holdout_days": 14, "evolution_auto_pipeline": True,
            "evolution_capital_base_twd": 100000, "evolution_validation": "simple",
            "evolution_gate_raw": {"paper_gate": "relative"},
            "evolution_structural_lane": {
                "enabled": False,
                "ledger_path": str(tmp_path / "lane" / "structural_lane.json")},
            "ai_provider": "anthropic", "ultra_mode": False,
        },
        _chat_client=chat, _REVIEW_SINGLE_SHOT_CHAR_LIMIT=600_000,
        _quote_connected=False, _live_warmup_mode=False, _evo_fetch_cb=None,
        _trading_mode="paper", _last_bars=[],
        _strategy_store=types.SimpleNamespace(list_strategies=lambda: []),
        strategy_var=types.SimpleNamespace(get=lambda: "D14Probe"),
        chat=[], errors=[],
        root=types.SimpleNamespace(after=lambda delay, fn, *args: fn(*args)),
        btn_send=types.SimpleNamespace(config=lambda **kwargs: None),
    )
    app._resolve_strategy_source = lambda name, c: source
    app._append_chat = lambda role, text: app.chat.append((role, text))
    app.set_status = lambda msg: None
    app._on_chat_response = lambda plan: None
    app._on_chat_error = lambda msg: app.errors.append(msg)
    app._remove_last_system_line = lambda: None
    app._evolution_capital_base = types.MethodType(
        rb.BacktestApp._evolution_capital_base, app)
    rb.BacktestApp._start_evolution_pipeline(
        app, "preamble", ["design trade"], "",
        types.SimpleNamespace(trades=[], strategy_name="D14Probe", metrics=None),
        auto_run=False, holdout_days=14, bot_dir=str(tmp_path), design_cut_idx=1)
    assert app.errors == [], app.chat
    assert seen, app.chat
    return seen[0], load_1m_bars_from_csvs(str(tmp_path), "TMF00"), app


@pytest.mark.parametrize("minute", [15, 60])
def test_single_tf_strategy_validates_on_its_own_timeframe(
        tmp_path, monkeypatch, minute):
    bars, csv_1m, app = _run(tmp_path, monkeypatch, minute=minute, htf=[])
    assert {b.interval for b in bars} == {minute * 60}
    expected = aggregate_bars(csv_1m, minute * 60)
    assert [(b.dt, b.close) for b in bars] == [(b.dt, b.close) for b in expected]
    assert any("bot 1m CSV history" in text for _role, text in app.chat)


def test_mtf_strategy_keeps_the_1m_feed_for_the_engine(tmp_path, monkeypatch):
    bars, csv_1m, _app = _run(tmp_path, monkeypatch, minute=15, htf=[3600])
    assert {b.interval for b in bars} == {60}
    assert len(bars) == len(csv_1m)


def test_longer_in_memory_bars_still_win_unchanged(tmp_path, monkeypatch):
    from src.market_data.models import Bar
    start = datetime(2026, 1, 5, 9, 0)
    mem = [Bar(symbol="TMF00", dt=start + timedelta(minutes=15 * i), open=1,
               high=2, low=0, close=1, volume=1, interval=900)
           for i in range(30000)]
    bars, _csv, app = _run(tmp_path, monkeypatch, minute=15, htf=[], mem_bars=mem)
    assert bars == mem
    assert any("in-memory session bars" in text for _role, text in app.chat)
