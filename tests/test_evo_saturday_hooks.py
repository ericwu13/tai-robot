"""Saturday-hook regressions for the Phase 2-3 evolution PR.

P2 forward memory: ``_bot_evolution`` must score ``evolution_memory.md``
on design-window bars only. A bar at or after
``bars[-1].dt - holdout_days`` must not reach ``score_entry``, and the
memory text must not carry that holdout's forward P&L.

P2 D12: a 40-trade backtest fallback must not replace the live
``cut_idx``. The watermark stays on the live split (never past the
live trade count). The next Saturday, after one more trade has aged
into the design window while the book is still shorter than that
backtest, must not skip with "no new design-window trades".
"""

from __future__ import annotations

import inspect
import json
import types
from datetime import datetime, timedelta
from unittest.mock import MagicMock

import run_backtest as rb
from src.backtest.broker import OrderSide, Trade
from src.evolution.forward_ledger import (
    SourceResolver, entries_from_history, score_entry)
from src.evolution.history import (
    evolution_history_path, load_evolution_history, store_source)
from src.evolution.memory import MEMORY_FILENAME
from src.evolution.notify import load_watermark, save_watermark
from src.market_data.models import Bar

_HOLDOUT_DAYS = 14
_DESIGN_EXIT = "2026-01-15 10:00"
_NEW_DESIGN_EXIT = "2026-02-01 10:00"
_HOLDOUT_EXIT = "2026-07-01 10:00"
_N_DESIGN = 10
_N_HOLDOUT = 15
_N_LIVE = _N_DESIGN + _N_HOLDOUT
_N_BACKTEST = 40
_SKIP = "No new design-window trades"

_PROBE_SOURCE = """\
from src.backtest.strategy import BacktestStrategy
from src.backtest.broker import OrderSide


class HoldProbe(BacktestStrategy):
    kline_type = 0
    kline_minute = 60

    def required_bars(self):
        return 1

    def on_bar(self, bar, data_store, broker):
        if broker.position_size == 0:
            broker.entry("H", OrderSide.LONG)
"""


class _PlainStrategy:
    """Not a knob-grid class, so Saturday settle falls through to the plan."""


class _InlineThread:
    def __init__(self, target=None, daemon=None, args=(), kwargs=None):
        self._target = target
        self._args = args
        self._kwargs = kwargs or {}

    def start(self):
        if self._target is not None:
            self._target(*self._args, **self._kwargs)


class _DiscordLog:
    def __init__(self):
        self.enabled = True
        self.msgs: list[str] = []

    def notify_evolution(self, msg):
        self.msgs.append(msg)


def _trade(exit_dt: str, pnl: int = 50):
    return Trade(
        tag="t", side=OrderSide.LONG, qty=1,
        entry_price=20000, exit_price=20010,
        entry_bar_index=0, exit_bar_index=1, pnl=pnl,
        entry_dt=exit_dt, exit_dt=exit_dt, source="paper",
    )


def _bar(dt: datetime, price: int) -> Bar:
    return Bar("TMF", dt, price, price, price, price, 1, 3600)


def _memory_bars() -> list[Bar]:
    """Flat design window, then a holdout price that pays +1,234 to hold."""
    return [
        _bar(datetime(2026, 5, 1, 9, 0), 10000),
        _bar(datetime(2026, 5, 1, 10, 0), 10000),
        _bar(datetime(2026, 6, 6, 14, 0), 10000),
        _bar(datetime(2026, 6, 6, 15, 0), 11234),
        _bar(datetime(2026, 6, 20, 15, 0), 11234),
    ]


def _chat(plan: str):
    chat = MagicMock()
    chat.send_message.return_value = plan
    chat.one_shot.return_value = ""
    chat.max_tokens = 1024
    chat.conversation = []
    return chat


def _app(bot_dir, trades, chat, settings_extra=None, bars=None):
    from src.live.live_runner import LiveState

    runner = types.SimpleNamespace(
        state=LiveState.RUNNING,
        bot_dir=str(bot_dir),
        strategy=_PlainStrategy(),
        point_value=1,
        target_interval=3600,
        symbol="TMF00",
        get_bars=lambda: list(bars or []),
    )
    result = types.SimpleNamespace(
        trades=trades, strategy_name="Plain", metrics=None)
    settings = {
        "evolution_holdout_days": _HOLDOUT_DAYS,
        "evolution_auto_pipeline": True,
        "evolution_capital_base_twd": 100000,
        "evolution_min_design_trades": 30,
        "evolution_validation": "simple",
        "evolution_structural_lane": {"enabled": False},
        "evolution_backtest_design_fallback": True,
        "evolution_forward_memory_enabled": True,
        "ai_provider": "anthropic",
        "ultra_mode": False,
    }
    if settings_extra:
        settings.update(settings_extra)
    app = types.SimpleNamespace(
        _live_runner=runner,
        _settings=settings,
        _chat_client=chat,
        _REVIEW_SINGLE_SHOT_CHAR_LIMIT=600_000,
        _quote_connected=False,
        _live_warmup_mode=False,
        _evo_fetch_cb=None,
        _trading_mode="paper",
        _last_bars=[],
        _strategy_store=types.SimpleNamespace(list_strategies=lambda: []),
        strategy_var=types.SimpleNamespace(get=lambda: "Plain"),
        chat=[],
        root=types.SimpleNamespace(after=lambda delay, fn, *args: fn(*args)),
        btn_send=types.SimpleNamespace(config=lambda **kwargs: None),
        _result=result,
    )
    app._gather_analysis_payload = lambda: (
        result, "report", "timeframe", "",
        [f"trade {i}" for i in range(len(result.trades))])
    app._ensure_chat_client = lambda: True
    app._resolve_strategy_source = lambda name, cls: "class Plain:\n    pass\n"
    app._append_chat = lambda role, text: app.chat.append((role, text))
    app.set_status = lambda msg: None
    app._on_chat_response = lambda plan_text: None
    app._on_chat_error = lambda msg: None
    app._remove_last_system_line = lambda: None
    app._evolution_capital_base = types.MethodType(
        rb.BacktestApp._evolution_capital_base, app)
    app._build_evolution_context = types.MethodType(
        rb.BacktestApp._build_evolution_context, app)
    app._start_evolution_pipeline = types.MethodType(
        rb.BacktestApp._start_evolution_pipeline, app)
    return app


def _install_discord(monkeypatch):
    discord = _DiscordLog()
    monkeypatch.setattr(rb, "_discord", discord)
    monkeypatch.setattr(rb.threading, "Thread", _InlineThread)
    monkeypatch.setattr(rb.messagebox, "askyesno", lambda title, msg: False)
    return discord


def _chat_text(app, start: int = 0) -> str:
    return "\n".join(text for _role, text in app.chat[start:])


def test_quoted_yaml_false_stays_false_for_evolution_flags():
    """A quoted YAML ``false`` must not read as True."""
    assert rb._evolution_setting_bool("false") is False
    assert rb._evolution_setting_bool("False") is False
    assert rb._evolution_setting_bool(" true ") is True
    assert rb._evolution_setting_bool(False) is False
    assert rb._evolution_setting_bool(True) is True
    assert rb._evolution_setting_bool(0) is False
    assert rb._evolution_setting_bool(1) is True
    src = inspect.getsource(rb._load_settings)
    assert src.count("_evolution_setting_bool(") == 3


def test_forward_memory_does_not_score_holdout_bars(tmp_path, monkeypatch):
    """No bar at or after the holdout start reaches score_entry."""
    bars = _memory_bars()
    holdout_start = bars[-1].dt - timedelta(days=_HOLDOUT_DAYS)
    assert holdout_start == datetime(2026, 6, 6, 15, 0)
    assert any(b.dt == holdout_start for b in bars)
    design_bars = [b for b in bars if b.dt < holdout_start]

    digest = store_source(tmp_path, _PROBE_SOURCE)
    row = {
        "ts": "2026-05-01T08:00:00",
        "ts_utc_offset_min": 480,
        "bot": "HoldProbe",
        "class": "HoldProbe",
        "source_hash": digest,
        "final_status": "fail",
        "reason_kind": "validation",
        "reason": "probe",
    }
    with open(evolution_history_path(tmp_path), "w", encoding="utf-8") as handle:
        handle.write(json.dumps(row) + "\n")

    entry = entries_from_history(load_evolution_history(
        evolution_history_path(tmp_path)))[0]
    resolver = SourceResolver(bot_dirs=[tmp_path])
    full = score_entry(entry, bars, resolver, point_value=1, fill_mode=None)
    design = score_entry(
        entry, design_bars, resolver, point_value=1, fill_mode=None)
    assert full.status == "scored" and design.status == "scored"
    assert full.inc_pnl != design.inc_pnl
    leaked = f"{full.inc_pnl:+,}"
    kept = f"inc_fwd={design.inc_pnl:+,}"

    import src.evolution.memory as memory_mod
    seen: list[list] = []
    real = memory_mod.score_entry

    def _spy(entry, scored_bars, scored_resolver, **kwargs):
        seen.append(list(scored_bars))
        return real(entry, scored_bars, scored_resolver, **kwargs)

    monkeypatch.setattr(memory_mod, "score_entry", _spy)
    _install_discord(monkeypatch)
    trades = [_trade("2026-05-15 10:00"), _trade(_HOLDOUT_EXIT)]
    app = _app(
        tmp_path, trades, _chat("plan"),
        settings_extra={"evolution_min_design_trades": 0},
        bars=bars,
    )
    captured: dict = {}

    def _send(message, **kwargs):
        captured["message"] = message
        return "Keep it.\n```json\n{\"action\": \"no_change\"}\n```\n"

    app._chat_client.send_message.side_effect = _send
    try:
        rb.BacktestApp._bot_evolution(app, auto_run=True)
    finally:
        rb._evolution_guard_clear()

    assert seen, "score_entry was not called"
    for batch in seen:
        assert batch, "score_entry received no design-window bars"
        assert all(b.dt < holdout_start for b in batch)
        assert any(b.dt == datetime(2026, 6, 6, 14, 0) for b in batch)

    mem_path = tmp_path / MEMORY_FILENAME
    mem_text = mem_path.read_text(encoding="utf-8")
    prompt = captured["message"]
    assert "## Evolution Forward Memory" in prompt
    injected = prompt.split("## Evolution Forward Memory", 1)[1]
    for text in (mem_text, injected):
        assert leaked not in text
        assert kept in text
        assert "status=scored" in text


def test_d12_fallback_keeps_watermark_on_the_live_split(tmp_path, monkeypatch):
    """25 live trades, most in the holdout; backtest fallback has 40.

    The watermark must stay within the live trade count. After one more
    design-window trade ages in (book still under 40), the next run must
    not skip with 'no new design-window trades'.
    """
    assert _N_HOLDOUT > _N_DESIGN
    assert _N_LIVE == 25
    trades = (
        [_trade(_DESIGN_EXIT) for _ in range(_N_DESIGN)]
        + [_trade(_HOLDOUT_EXIT) for _ in range(_N_HOLDOUT)]
    )
    bt = [_trade(_DESIGN_EXIT, pnl=80) for _ in range(_N_BACKTEST)]
    passed: list[int] = []

    def _fallback(live, cls, bars, **kwargs):
        passed.append(len(live))
        return list(bt), "backtest_fallback"

    monkeypatch.setattr(
        "src.evolution.paper_gate.design_trades_with_backtest_fallback",
        _fallback)
    # A previous run already consumed the first 3 live design trades.
    # The fallback must not clear that omission or jump the watermark to 40.
    save_watermark(tmp_path, 3, at="2026-02-01 08:00:00")
    _install_discord(monkeypatch)
    plan = (
        "Performance summary: one change.\n"
        "```json\n"
        '{"action": "change"}\n'
        "```\n"
    )
    chat = _chat(plan)
    app = _app(
        tmp_path, trades, chat,
        settings_extra={"evolution_forward_memory_enabled": False},
    )
    cuts: list[int] = []
    real_pipe = app._start_evolution_pipeline

    def _pipe(preamble, sent_lines, source_section, result, **kwargs):
        cuts.append(kwargs["design_cut_idx"])
        # The Tk thread has not run the backtest yet. The live slice is
        # what it hands the worker; the 40-trade sample is applied there.
        assert len(sent_lines) < _N_BACKTEST
        for line in preamble.splitlines():
            if "Design data range" in line:
                assert _HOLDOUT_EXIT not in line
                assert _DESIGN_EXIT in line
        if len(cuts) == 1:
            # omitted stays the live watermark (3), not the backtest count.
            assert "#1\u2013#3" in preamble
        return real_pipe(
            preamble, sent_lines, source_section, result, **kwargs)

    app._start_evolution_pipeline = _pipe
    try:
        rb.BacktestApp._bot_evolution(app, auto_run=True)
        mark = load_watermark(tmp_path)
        assert mark is not None
        assert mark["trade_count"] == _N_DESIGN
        assert mark["trade_count"] <= _N_LIVE
        assert cuts == [_N_DESIGN]
        assert passed == [_N_DESIGN]

        # One trade ages out of the holdout. The book is still 26 < 40,
        # which is exactly when a watermark of 40 would skip.
        trades.insert(_N_DESIGN, _trade(_NEW_DESIGN_EXIT))
        before = len(app.chat)
        rb.BacktestApp._bot_evolution(app, auto_run=True)
        nxt = _chat_text(app, before)
        assert _SKIP not in nxt
        assert "訓練窗無新交易" not in nxt
        mark = load_watermark(tmp_path)
        assert mark["trade_count"] == _N_DESIGN + 1
        assert mark["trade_count"] <= len(trades)
        assert cuts == [_N_DESIGN, _N_DESIGN + 1]
        assert passed == [_N_DESIGN, _N_DESIGN + 1]
        assert chat.send_message.call_count == 2
    finally:
        rb._evolution_guard_clear()


def test_d12_and_memory_do_not_backtest_on_the_tk_thread(tmp_path, monkeypatch):
    """The UI thread only snapshots. BacktestEngine.run stays at zero."""
    from src.backtest.engine import BacktestEngine
    from src.backtest.strategy import BacktestStrategy

    class _Hold(BacktestStrategy):
        kline_type = 0
        kline_minute = 60

        def required_bars(self):
            return 1

        def on_bar(self, bar, data_store, broker):
            if broker.position_size == 0:
                broker.entry("H", OrderSide.LONG)

    runs = []

    def _run(self, bars):
        runs.append(1)
        raise AssertionError("backtest ran on the Tk path")

    monkeypatch.setattr(BacktestEngine, "run", _run)

    class _NotStarted:
        def __init__(self, target=None, daemon=None, args=(), kwargs=None):
            self.target = target

        def start(self):
            return None

    monkeypatch.setattr(rb.threading, "Thread", _NotStarted)
    monkeypatch.setattr(rb, "_discord", _DiscordLog())
    monkeypatch.setattr(rb.messagebox, "askyesno", lambda title, msg: False)
    (tmp_path / "evolution_history.jsonl").write_text("{}\n", encoding="utf-8")
    trades = [_trade(_DESIGN_EXIT) for _ in range(8)]
    trades.append(_trade(_HOLDOUT_EXIT))
    app = _app(tmp_path, trades, _chat("plan"), bars=_memory_bars())
    app._live_runner.strategy = _Hold()
    try:
        rb.BacktestApp._bot_evolution(app, auto_run=True)
    finally:
        rb._evolution_guard_clear()
    assert runs == []


def test_phase2_modules_do_not_construct_backtest_engine():
    """#411 modules go through evolution_engine, not BacktestEngine(...)."""
    from pathlib import Path
    root = Path("src/evolution")
    for name in (
        "family_roster.py", "memory.py", "probes.py",
        "research_team.py", "paper_gate.py",
    ):
        text = (root / name).read_text(encoding="utf-8")
        assert "BacktestEngine(" not in text, name
        assert "default_cost_for_point_value" not in text, name


def test_d12_uses_deployed_params_and_master_fill(tmp_path, monkeypatch):
    """D12 trades match a backtest of the deployed kwargs, not class defaults."""
    from src.backtest.strategy import BacktestStrategy
    from src.evolution.fill_model import evolution_engine
    from src.evolution.paper_gate import (
        design_trades_with_backtest_fallback, evolution_backtest_result)

    class _Bias(BacktestStrategy):
        kline_type = 0
        kline_minute = 60

        def __init__(self, **kwargs):
            self.bias = int(kwargs.get("bias", 0))

        def required_bars(self):
            return 1

        def on_bar(self, bar, data_store, broker):
            if not self.bias:
                return
            if broker.position_size == 0:
                broker.entry("H", OrderSide.LONG)
            else:
                broker.close("H")

    bars = _memory_bars()
    deployed = _Bias(bias=5)
    runner = types.SimpleNamespace(strategy=deployed, bot_dir=str(tmp_path))
    params = rb._deployed_constructor_params(runner)
    assert params == {"bias": 5}

    seen = {}
    real = evolution_engine

    def _spy(cls, feed, point_value, **kwargs):
        seen["kwargs"] = kwargs
        eng = real(cls, feed, point_value, **kwargs)
        seen["fill_mode"] = eng.broker.fill_mode
        seen["policy"] = eng.broker.ambiguous_bar_policy
        seen["cost"] = eng.broker.cost_enabled
        return eng

    monkeypatch.setattr("src.evolution.fill_model.evolution_engine", _spy)
    trades, origin = design_trades_with_backtest_fallback(
        [], _Bias, bars, min_design_trades=1, holdout_days=14, point_value=1,
        param_overrides=params, require_deployed_params=True,
    )
    assert origin == "backtest_fallback"
    assert seen["kwargs"]["param_overrides"] == {"bias": 5}
    assert seen["fill_mode"] == "on_close"
    assert seen["policy"] == "limit_first"
    assert seen["cost"] is False
    direct = evolution_backtest_result(
        _Bias, bars, 1, param_overrides={"bias": 5})
    assert [t.pnl for t in trades] == [
        t.pnl for t in direct.trades
        if t.exit_dt and t.exit_dt < (
            bars[-1].dt - timedelta(days=14)
        ).strftime("%Y-%m-%d %H:%M")
    ]
    empty, origin_unknown = design_trades_with_backtest_fallback(
        [], _Bias, bars, min_design_trades=1, holdout_days=14, point_value=1,
        param_overrides=None, require_deployed_params=True,
    )
    assert origin_unknown == "live"
    assert empty == []


def test_forward_ledger_skips_research_team_rows():
    from src.evolution.history import build_evolution_record
    rows = [
        build_evolution_record(
            ts="2026-05-01T08:00:00", bot="B", final_status="pass",
            reason_kind="research_team"),
        build_evolution_record(
            ts="2026-05-08T08:00:00", bot="B", final_status="fail",
            reason_kind="validation"),
    ]
    entries = entries_from_history(rows)
    assert [e.reason_kind for e in entries] == ["validation"]


_NO_CHANGE = "```json\n{\"action\": \"no_change\"}\n```\n"


def _book(design: int):
    return (
        [_trade(_DESIGN_EXIT) for _ in range(design)]
        + [_trade(_HOLDOUT_EXIT)]
    )


def _watch_d12(monkeypatch):
    calls = []

    def _fallback(*_args, **_kwargs):
        calls.append(1)
        return [_trade(_DESIGN_EXIT) for _ in range(30)], "backtest_fallback"

    monkeypatch.setattr(
        "src.evolution.paper_gate.design_trades_with_backtest_fallback",
        _fallback)
    return calls


def _lane_app(tmp_path, monkeypatch, trades):
    """Lane enabled (the code default) and an empty ledger on the real path."""
    from src.evolution.structural_lane import load_ledger

    calls = _watch_d12(monkeypatch)
    _install_discord(monkeypatch)
    ledger = tmp_path / "lane.json"
    app = _app(
        tmp_path / "bot", trades, _chat(_NO_CHANGE),
        settings_extra={
            "evolution_structural_lane": {
                "enabled": True,
                "ledger_path": str(ledger),
            },
            "evolution_forward_memory_enabled": False,
        },
        bars=_memory_bars(),
    )
    return app, calls, ledger, load_ledger


def _run_saturday(app):
    try:
        rb.BacktestApp._bot_evolution(app, auto_run=True)
    finally:
        rb._evolution_guard_clear()


def test_thin_sample_runs_d12_two_saturdays_with_an_empty_ledger(
        tmp_path, monkeypatch):
    """12/30 on default settings. A thin sample is never a structural Saturday."""
    app, calls, ledger, load_ledger = _lane_app(
        tmp_path, monkeypatch, _book(12))
    _run_saturday(app)
    _run_saturday(app)
    assert calls == [1, 1]
    assert "waiting for sample" not in _chat_text(app)
    assert not ledger.exists()
    assert load_ledger(ledger).get("slots") in (None, [])


def test_above_floor_keeps_its_structural_saturday_then_runs_d12(
        tmp_path, monkeypatch):
    """Above the floor the lane reserves its slot. The next thin Saturday runs D12."""
    app, calls, ledger, load_ledger = _lane_app(
        tmp_path, monkeypatch, _book(31))
    _run_saturday(app)
    assert calls == []
    slots = load_ledger(ledger).get("slots") or []
    assert len(slots) == 1
    assert slots[0].get("bot_id") == rb.BacktestApp._structural_bot_id(app)

    app._result.trades = _book(12)
    _run_saturday(app)
    assert calls == [1]
    assert len(load_ledger(ledger).get("slots") or []) == 1
    assert "waiting for sample" not in _chat_text(app)


def test_structural_only_skips_d12(tmp_path, monkeypatch):
    """A knob-ineligible class admitted to the lane does not run D12."""

    class DynamicExitPullbackThin:
        def __init__(self, **kwargs):
            self.ema_period = int(kwargs.get("ema_period", 50))

    app, calls, ledger, _load = _lane_app(tmp_path, monkeypatch, _book(12))
    app._live_runner.strategy = DynamicExitPullbackThin()
    app._resolve_strategy_source = (
        lambda name, cls: inspect.getsource(DynamicExitPullbackThin))
    app._settings["evolution_knob_ineligible_fallback"] = "structural_lane"
    _run_saturday(app)
    assert calls == []
    assert "waiting for sample" in _chat_text(app)
    assert not ledger.exists()


def test_structural_only_skips_d12_when_the_month_slot_is_used(
        tmp_path, monkeypatch):
    """A used slot does not reopen D12 while structural_only is set.

    Divert would refuse the used slot and clear the flag before the
    gate. The flag stays set here. Dropping ``structural_only`` from
    ``saturday_sample_decision`` skips the sample-floor return.
    """
    from src.evolution.structural_lane import (
        lane_config_from_settings, reserve_structural_slot)

    class DynamicExitPullbackThin:
        def __init__(self, **kwargs):
            self.ema_period = int(kwargs.get("ema_period", 50))

    app, calls, ledger, load_ledger = _lane_app(
        tmp_path, monkeypatch, _book(12))
    app._live_runner.strategy = DynamicExitPullbackThin()
    app._resolve_strategy_source = (
        lambda name, cls: inspect.getsource(DynamicExitPullbackThin))
    app._settings["evolution_knob_ineligible_fallback"] = "structural_lane"
    reserved = reserve_structural_slot(
        ledger,
        bot_id=rb.BacktestApp._structural_bot_id(app),
        month=rb._taipei_now().strftime("%Y-%m"),
        config=lane_config_from_settings(app._settings),
        now=rb._taipei_now(),
        ineligible=True,
        fallback="structural_lane",
    )
    assert reserved.admit
    assert len(load_ledger(ledger).get("slots") or []) == 1

    def _still_structural_only(*_args, **_kwargs):
        return True

    monkeypatch.setattr(
        "src.evolution.structural_lane.ineligible_structural_divert",
        _still_structural_only)
    _run_saturday(app)
    assert calls == []
    assert "waiting for sample" in _chat_text(app)
    assert len(load_ledger(ledger).get("slots") or []) == 1


def test_saturday_sample_decision_table():
    """The one Saturday gate. Values match the bb9c8c0 behaviour."""
    common = dict(
        min_design=30, fallback_on=True, has_strategy=True,
        structural_only=False, lane_on=True, memory_on=True,
    )
    cases = {
        "thin": (dict(auto_run=True, live_trades=12), dict(
            defer_d12=True, run_memory=True, master_skip=False, launch=False)),
        "above_floor": (dict(auto_run=True, live_trades=31, lane_on=False), dict(
            defer_d12=False, run_memory=True, master_skip=False, launch=False)),
        "structural_only": (dict(
            auto_run=True, live_trades=12, structural_only=True), dict(
            defer_d12=False, run_memory=False, master_skip=True, launch=False)),
        "lane_launch": (dict(auto_run=True, live_trades=31), dict(
            defer_d12=False, run_memory=True, master_skip=False, launch=True)),
        "manual": (dict(auto_run=False, live_trades=31), dict(
            defer_d12=False, run_memory=True, master_skip=False, launch=False)),
        "fallback_off": (dict(
            auto_run=True, live_trades=12, fallback_on=False), dict(
            defer_d12=False, run_memory=False, master_skip=True, launch=False)),
    }
    for name, (over, expect) in cases.items():
        got = rb.saturday_sample_decision(**{**common, **over})
        assert got == expect, name


def test_manual_run_does_not_launch_the_lane_on_a_free_slot(
        tmp_path, monkeypatch):
    """Dropping auto_run from the launch condition would reserve this slot."""
    app, calls, ledger, load_ledger = _lane_app(
        tmp_path, monkeypatch, _book(31))
    try:
        rb.BacktestApp._bot_evolution(app, auto_run=False)
    finally:
        rb._evolution_guard_clear()
    assert calls == []
    assert not ledger.exists()
    assert load_ledger(ledger).get("slots") in (None, [])
