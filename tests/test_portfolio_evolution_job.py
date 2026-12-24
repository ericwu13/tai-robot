"""Offline weekly evolution for the portfolio sleeves (``evolve-portfolio``).

The job drives the per-bot pipeline (``BacktestApp._bot_evolution``) on an
offline host for each sleeve. These tests use a synthetic install
(``data/live/TMF00_<sleeve>``, ``strategies/``, ``portfolio.yaml``), a
fixed TPE clock, a stub model client, and stubbed validation backtests.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import threading
import time
import types
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock

import pytest

import run_backtest as rb
from src.evolution import portfolio_job as pj
from src.evolution.history import evolution_history_path, load_evolution_history
from src.utils import fileio

REPO = Path(__file__).resolve().parent.parent
TPE = timezone(timedelta(hours=8))
SAT = datetime(2026, 12, 12, 6, 0, tzinfo=TPE)      # 2026-W50, post-close
FAKE_TOKEN = "test-token"
FAKE_MAIN = "1000"
FAKE_EVO = "2000"

STRATEGY_15M = """
from src.backtest.strategy import BacktestStrategy


class FixtureFifteen(BacktestStrategy):
    kline_type = 0
    kline_minute = 15

    def required_bars(self):
        return 1

    def on_bar(self, bar, data_store, broker):
        return None
"""

CAND_15M = STRATEGY_15M.replace("FixtureFifteen", "FixtureFifteenEvo1")
PLAN = '```json\n{"action": "change"}\n```\n'
CODE = "```python\n" + CAND_15M + "\n```\n"


# ── synthetic install ────────────────────────────────────────────────


def _write_bars(bot_dir: Path, days: list, *, start=(8, 45), n=300) -> None:
    for day in days:
        rows = ["datetime,open,high,low,close,volume"]
        t0 = datetime(day.year, day.month, day.day, *start)
        for i in range(n):
            dt = t0 + timedelta(minutes=i)
            px = 20000 + (i % 30)
            rows.append(f"{dt:%Y/%m/%d %H:%M},{px},{px + 5},{px - 5},{px + 1},3")
        (bot_dir / f"bars_1m_{day:%Y%m%d}.csv").write_text(
            "\n".join(rows) + "\n", encoding="utf-8")


def _weekdays(first: datetime, count: int) -> list:
    out, day = [], first
    while len(out) < count:
        if day.weekday() < 5:
            out.append(day.date())
        day += timedelta(days=1)
    return out


def _session(bot_dir: Path, n_trades: int = 40) -> None:
    from src.backtest.broker import OrderSide, SimulatedBroker, Trade
    broker = SimulatedBroker(point_value=10)
    first = datetime(2026, 11, 2, 9, 0)
    for i in range(n_trades):
        entry = first + timedelta(hours=18 * i)
        broker.trades.append(Trade(
            tag="L", side=OrderSide.LONG, qty=1, entry_price=20000,
            exit_price=20000 + (10 if i % 2 else -8), entry_bar_index=i,
            exit_bar_index=i + 1, pnl=(100 if i % 2 else -80),
            exit_tag="x", entry_dt=f"{entry:%Y-%m-%d %H:%M}",
            exit_dt=f"{entry + timedelta(minutes=30):%Y-%m-%d %H:%M}",
            source="paper"))
    (bot_dir / "session.json").write_text(
        json.dumps({"broker": broker.to_dict(), "started_at": "2026-11-01"}),
        encoding="utf-8")


def make_install(root: Path, sleeves=(("alpha", "real"), ("beta", "paper")),
                 *, bar_days: int = 12) -> dict:
    """A tiny portfolio install. Returns its paths."""
    live = root / "data" / "live"
    strategies = root / "strategies"
    strategies.mkdir(parents=True)
    (strategies / "FixtureFifteen.py").write_text(STRATEGY_15M, encoding="utf-8")
    days = _weekdays(datetime(2026, 11, 23), bar_days)
    lines = ["portfolio:", '  symbol: "TMF00"', "  point_value: 10",
             f'  log_dir: "{live.as_posix()}"',
             f'  state_dir: "{(live / "_portfolio").as_posix()}"',
             f'  strategies_dir: "{strategies.as_posix()}"', "sleeves:"]
    dirs = {}
    for i, (sid, mode) in enumerate(sleeves):
        d = live / f"TMF00_{sid}"
        d.mkdir(parents=True)
        # Deeper history in the first sleeve: the merge must take it.
        _write_bars(d, days if i == 0 else days[-3:])
        _session(d)
        dirs[sid] = d
        lines += [f'  - id: "{sid}"', '    strategy: "FixtureFifteen"',
                  f'    mode: "{mode}"']
    config = root / "portfolio.yaml"
    config.write_text("\n".join(lines) + "\n", encoding="utf-8")
    return {"root": root, "live": live, "config": config, "dirs": dirs,
            "strategies": strategies, "days": days,
            "state": root / "data" / "evolution" / "portfolio"}


def settings(ledger: str = "", **extra) -> dict:
    base = {
        "evolution_auto_pipeline": True,
        "evolution_holdout_days": 14,
        "evolution_capital_base_twd": 100000,
        "evolution_validation": "simple",
        "evolution_min_design_trades": 0,
        "evolution_backtest_design_fallback": False,
        "evolution_forward_memory_enabled": False,
        "evolution_structural_lane": {"enabled": False, "ledger_path": ledger},
        "evolution_saturday_mode": "promote",   # the job forces propose
        "evolution_gate_raw": {"paper_gate": "relative", "real_gate": "absolute"},
        "ai_provider": "anthropic",
        "ultra_mode": False,
        "discord_bot_token": FAKE_TOKEN,
        "discord_channel_id": FAKE_MAIN,
        "discord_evolution_channel_id": FAKE_EVO,
    }
    base.update(extra)
    return base


def chat_ok(_sid=None):
    chat = MagicMock()
    chat.send_message.return_value = PLAN
    chat.one_shot.return_value = CODE
    chat.max_tokens = 1024
    chat.conversation = []
    return chat


class Recorder:
    """A DiscordNotifier stand-in: what each sleeve's notifier sent."""

    sent: dict

    def __init__(self):
        self.sent = {}

    def factory(self, sid, symbol):
        rec = self
        log = rec.sent.setdefault(sid, [])

        class _N:
            enabled = True

            def notify_evolution(self, msg):
                log.append(("evolution", msg))

            def evolution_verdict(self, passed, block):
                log.append(("verdict", passed, block))

            def flush(self, timeout_s=0):
                return True
        return _N()


@pytest.fixture
def stub_validation(monkeypatch):
    """Validation backtests stubbed; records the gate and the bars it saw."""
    from tests.test_evolution_history import _assembly
    import src.evolution.paper_gate as paper_gate
    import src.evolution.pipeline as pipeline

    seen = {"gates": [], "bars": []}
    side = types.SimpleNamespace(
        metrics=None, fitness=None, error="",
        result=types.SimpleNamespace(trades=[]))

    def _ab(cls, bars, *args, **kwargs):
        seen["bars"].append(list(bars))
        return side

    def _assemble(**kwargs):
        seen["gates"].append(kwargs["gate"].mode)
        return _assembly(True)

    monkeypatch.setattr(pipeline, "run_ab_backtest", _ab)
    monkeypatch.setattr(
        pipeline, "run_multifold_validation", lambda *a, **k: ([], side, side))
    monkeypatch.setattr(pipeline, "eligible_for_validated_pool", lambda v: True)
    monkeypatch.setattr(paper_gate, "assemble_promotion_verdict", _assemble)
    monkeypatch.setattr(rb, "STRATEGIES", dict(rb.STRATEGIES))
    monkeypatch.setattr(rb, "_discord", None)
    monkeypatch.setattr(rb, "_init_com", _no_com)
    monkeypatch.setattr(rb, "register_com_events", _no_com)
    # An aborted run keeps its changelog redirect alive: undo it per test.
    from src.daily_report import changelog as cl
    monkeypatch.setattr(cl, "_CHANGELOG_PATH", cl._CHANGELOG_PATH)
    monkeypatch.setattr(pj, "_KEPT_REDIRECTS", [])
    rb._evolution_guard_clear()
    yield seen
    rb._evolution_guard_clear()


def _no_com(*_a, **_k):
    raise AssertionError("the portfolio evolution job must never init COM")


def run(install, *, now=SAT, clock=None, chat_factory=chat_ok, rec=None,
        dry_run=False, discord=True, sleeves=(), cfg=None,
        real_notifier=False, **kw):
    """Run the job. Discord goes to a Recorder unless ``real_notifier``.

    The real clock stays at ``now`` unless ``real_clock`` is given;
    ``clock`` moves only the job's own (``--now``) clock.
    """
    logs: list[str] = []
    if rec is None and not real_notifier:
        rec = Recorder()
    opts = pj.JobOptions(
        config=str(install["config"]), dry_run=dry_run, discord=discord,
        sleeves=list(sleeves),
        changelog=str(install["root"] / "data" / "changelog.json"))
    code = pj.run_job(
        opts, now_fn=clock or (lambda: now),
        real_clock=kw.pop("real_clock", lambda: now),
        settings=cfg or settings(_ledger(install)),
        chat_factory=chat_factory,
        notifier_factory=(rec.factory if rec else None),
        log=logs.append, poll_s=0.01, grace_s=kw.pop("grace_s", 5.0), **kw)
    return code, logs


def _ledger(install) -> str:
    return str(install["root"] / "data" / "evolution" / "structural_lane.json")


def rows(install, sid, dry_run=False):
    root = install["state"] / ("dryrun" if dry_run else "")
    return load_evolution_history(evolution_history_path(root / sid))


def tree(path: Path) -> dict:
    out = {}
    for p in sorted(path.rglob("*")):
        st = p.stat()
        out[str(p)] = (p.is_dir(), st.st_size, st.st_mtime_ns)
    return out


# ── gates, outputs, and the D14 feed ─────────────────────────────────


def test_real_sleeve_gets_absolute_gate_paper_sleeve_relative(tmp_path, stub_validation):
    install = make_install(tmp_path)
    rec = Recorder()
    code, logs = run(install, rec=rec)
    assert code == pj.EXIT_OK, logs
    assert stub_validation["gates"] == ["absolute", "relative"]
    for sid in ("alpha", "beta"):
        r = rows(install, sid)
        assert len(r) == 1, logs
        assert r[0]["final_status"] == "pass"
        assert r[0]["reason_kind"] == "validation"
        assert r[0]["bot"] == "FixtureFifteen"
    assert rows(install, "alpha")[0]["gates"]["promotion_gate"]["mode"] == "absolute"
    assert rows(install, "beta")[0]["gates"]["promotion_gate"]["mode"] == "relative"
    # Propose mode forced: a PASS is recorded, never promoted to the pool.
    for sid in ("alpha", "beta"):
        verdicts = [m for m in rec.sent[sid] if m[0] == "verdict"]
        assert len(verdicts) == 1 and verdicts[0][1] is True
        assert "PROPOSAL" in verdicts[0][2] or "proposal" in verdicts[0][2]
        assert "pool validated" not in verdicts[0][2]
    # Retire marker for the paper (relative) sleeve went to its own changelog.
    cl = json.loads((install["state"] / "beta" / "changelog.json").read_text("utf-8"))
    assert any("passed=true" in e["change_summary"] for e in cl)
    assert not (install["state"] / "alpha" / "changelog.json").exists() or all(
        "passed=" not in e["change_summary"] for e in json.loads(
            (install["state"] / "alpha" / "changelog.json").read_text("utf-8")))
    # Snapshot dir removed; latch says done.
    assert not (install["state"] / pj.SNAPSHOT_DIRNAME).exists()
    assert pj.read_job_latch(str(install["state"]))["state"] == "done"


def test_validation_bars_are_the_merged_series_at_the_strategy_timeframe(
        tmp_path, stub_validation):
    install = make_install(tmp_path)
    code, logs = run(install, sleeves=["beta"])
    assert stub_validation["bars"], logs
    bars = stub_validation["bars"][0]
    # beta's own dir holds 3 days; the merge takes alpha's 12 (longest).
    assert {b.dt.date() for b in bars} == set(install["days"])
    assert {b.interval for b in bars} == {900}          # D14: 15m, not 1m
    assert len(bars) == 12 * 20


def test_nothing_written_under_data_live_and_no_lock(
        tmp_path, stub_validation, monkeypatch):
    install = make_install(tmp_path)
    before = tree(install["live"])
    reads: list[str] = []
    real_open_shared = fileio.open_shared

    # On POSIX open_shared is a plain open(path, "rb"); an open made inside
    # it is still a shared read, not a plain one.
    inside = [0]

    def spy_shared(path):
        reads.append(os.path.abspath(path))
        inside[0] += 1
        try:
            return real_open_shared(path)
        finally:
            inside[0] -= 1

    live = os.path.normcase(str(install["live"]))
    real_open = open
    plain: list[str] = []

    def spy_open(file, *args, **kwargs):
        if not inside[0] and isinstance(file, (str, os.PathLike)) and os.path.normcase(
                os.path.abspath(file)).startswith(live):
            plain.append(os.fspath(file))
        return real_open(file, *args, **kwargs)

    from src.live.live_runner import LiveRunner
    monkeypatch.setattr(fileio, "open_shared", spy_shared)
    monkeypatch.setattr("builtins.open", spy_open)
    monkeypatch.setattr(LiveRunner, "check_lock", _no_com)
    code, logs = run(install)
    monkeypatch.setattr("builtins.open", real_open)
    assert code == pj.EXIT_OK, logs
    assert tree(install["live"]) == before
    assert not list(install["live"].rglob(".lock"))
    assert plain == []
    for sid in ("alpha", "beta"):
        assert str(install["dirs"][sid] / "session.json") in reads
    assert any(p.endswith(".csv") for p in reads)


def test_state_dir_inside_data_live_is_refused(tmp_path, stub_validation):
    install = make_install(tmp_path)
    opts = pj.JobOptions(config=str(install["config"]),
                         state_dir=str(install["live"] / "evo"))
    logs = []
    assert pj.run_job(opts, now_fn=lambda: SAT, settings=settings(_ledger(install)),
                      log=logs.append) == pj.EXIT_USAGE
    assert not (install["live"] / "evo").exists()
    assert "inside" in logs[-1]


# ── seeding ──────────────────────────────────────────────────────────


def test_seed_is_copy_only_and_idempotent(tmp_path):
    install = make_install(tmp_path, sleeves=(("alpha", "paper"),))
    d = install["dirs"]["alpha"]
    (d / "evolution_history.jsonl").write_text('{"final_status": "fail"}\n', "utf-8")
    (d / "evolution_weekly_slot.json").write_text(
        '{"week": "2026-W49", "state": "done", "at": "2026-12-05 06:00:00"}', "utf-8")
    (d / "evolution_watermark.json").write_text(
        '{"trade_count": 30, "at": "2026-12-05 06:10:00"}', "utf-8")
    (d / "evolution_sources").mkdir()
    (d / "evolution_sources" / ("a" * 64 + ".py")).write_text("x = 1\n", "utf-8")
    changelog = tmp_path / "data" / "changelog.json"
    changelog.parent.mkdir(parents=True, exist_ok=True)
    changelog.write_text(json.dumps([
        {"strategy": "FixtureFifteen", "change_summary": "EVO mark 1"},
        {"strategy": "Other", "change_summary": "not mine"},
    ]), "utf-8")
    before = tree(d)
    plan = pj.plan_sleeves(
        *_specs(install), str(install["state"]))[0]
    copied = pj.seed_state_dir(plan, changelog_src=str(changelog),
                               display_name="FixtureFifteen", now=SAT)
    assert "evolution_history.jsonl" in copied
    assert "evolution_weekly_slot.json" in copied
    assert f"evolution_sources/{'a' * 64}.py" in copied
    state = install["state"] / "alpha"
    for name in ("evolution_history.jsonl", "evolution_weekly_slot.json",
                 "evolution_watermark.json"):
        assert (state / name).read_bytes() == (d / name).read_bytes()
    mine = json.loads((state / "changelog.json").read_text("utf-8"))
    assert mine == [{"strategy": "FixtureFifteen", "change_summary": "EVO mark 1"}]
    assert tree(d) == before                    # copy, not move
    # Idempotent: a second seed copies nothing and keeps the state's own rows.
    (state / "evolution_history.jsonl").write_text("mine\n", "utf-8")
    assert pj.seed_state_dir(plan, changelog_src=str(changelog),
                             display_name="FixtureFifteen", now=SAT) == []
    assert (state / "evolution_history.jsonl").read_text("utf-8") == "mine\n"


def test_history_continues_from_the_seeded_file(tmp_path, stub_validation):
    install = make_install(tmp_path, sleeves=(("alpha", "paper"),))
    (install["dirs"]["alpha"] / "evolution_history.jsonl").write_text(
        json.dumps({"ts": "2026-12-05T06:00:00", "final_status": "fail",
                    "reason_kind": "validation", "bot": "FixtureFifteen"}) + "\n",
        "utf-8")
    code, logs = run(install)
    assert code == pj.EXIT_OK, logs
    r = rows(install, "alpha")
    assert [x["reason_kind"] for x in r] == ["validation", "validation"]
    assert r[0]["ts"] == "2026-12-05T06:00:00"


def _specs(install):
    from src.portfolio.config_loader import load_portfolio_config
    _risk, specs, _regime, opts = load_portfolio_config(install["config"])
    return specs, opts


# ── window, deadlines, latch ─────────────────────────────────────────


@pytest.mark.parametrize("now,dry,ok", [
    (datetime(2026, 12, 12, 5, 4, tzinfo=TPE), False, False),   # before 05:05
    (datetime(2026, 12, 12, 5, 5, tzinfo=TPE), False, True),
    (datetime(2026, 12, 13, 19, 59, tzinfo=TPE), False, False),  # Sunday: not the window
    (datetime(2026, 12, 13, 19, 59, tzinfo=TPE), True, True),    # dry run may
    (datetime(2026, 12, 13, 20, 0, tzinfo=TPE), True, False),    # past last start
    (datetime(2026, 12, 11, 10, 0, tzinfo=TPE), True, False),    # market open
    (datetime(2026, 12, 12, 4, 30, tzinfo=TPE), True, False),    # Friday night tail
    (datetime(2026, 12, 9, 14, 0, tzinfo=TPE), True, True),      # weekday gap
    (datetime(2026, 12, 9, 14, 0, tzinfo=TPE), False, False),
])
def test_start_refusal(now, dry, ok):
    assert (pj.start_refusal(now, dry_run=dry) == "") is ok


def test_deadlines_weekend_and_weekday():
    last, abort = pj.job_deadlines(datetime(2026, 12, 12, 5, 5, tzinfo=TPE))
    assert last == datetime(2026, 12, 13, 20, 0, tzinfo=TPE)
    assert abort == datetime(2026, 12, 14, 7, 0, tzinfo=TPE)
    last, abort = pj.job_deadlines(datetime(2026, 12, 9, 14, 0, tzinfo=TPE))
    assert last == abort == datetime(2026, 12, 9, 14, 45, tzinfo=TPE)


def test_job_outside_window_does_nothing(tmp_path, stub_validation):
    install = make_install(tmp_path)
    code, logs = run(install, now=datetime(2026, 12, 11, 10, 0, tzinfo=TPE))
    assert code == pj.EXIT_REFUSED
    assert "market is open" in logs[-1]
    assert not install["state"].exists()


def test_no_new_sleeve_after_sunday_2000(tmp_path, stub_validation):
    install = make_install(tmp_path)
    times = iter([datetime(2026, 12, 13, 19, 58, tzinfo=TPE)] * 3
                 + [datetime(2026, 12, 13, 20, 1, tzinfo=TPE)] * 50)
    code, logs = run(install, clock=lambda: next(times), dry_run=True)
    assert code == pj.EXIT_OK, logs
    assert len(rows(install, "alpha", dry_run=True)) == 1
    assert rows(install, "beta", dry_run=True) == []
    assert any("beta [paper]: not started" in line for line in logs), logs


def test_abort_at_monday_0700_cancels_and_leaves_the_slot_open(
        tmp_path, stub_validation):
    install = make_install(tmp_path)
    release = threading.Event()
    entered = threading.Event()

    def slow_chat(_sid):
        chat = chat_ok()

        def _send(*a, **k):
            entered.set()
            release.wait(10)
            return PLAN
        chat.send_message.side_effect = _send
        return chat

    clock = {"now": SAT}

    def now_fn():
        if entered.is_set():
            return datetime(2026, 12, 14, 7, 0, tzinfo=TPE)
        return clock["now"]

    code, logs = run(install, clock=now_fn, chat_factory=slow_chat, grace_s=0.1)
    try:
        assert code == pj.EXIT_ABORTED, logs
        assert any("aborted" in line for line in logs)
        slot = json.loads((install["state"] / "alpha" /
                           "evolution_weekly_slot.json").read_text("utf-8"))
        assert slot["state"] == "started"     # retried after the guard window
        assert pj.read_job_latch(str(install["state"]))["state"] == "aborted"
        assert rows(install, "beta") == []
    finally:
        release.set()
        deadline = time.monotonic() + 10
        while rb._evolution_running(
                rb._evolution_run_key(None, str(install["state"] / "alpha"))) \
                and time.monotonic() < deadline:
            time.sleep(0.02)


def test_weekly_latch_survives_a_restart(tmp_path, stub_validation):
    install = make_install(tmp_path)
    code, logs = run(install)
    assert code == pj.EXIT_OK, logs
    code, logs = run(install, now=SAT + timedelta(hours=2))
    assert code == pj.EXIT_OK
    assert "already finished 2026-W50" in logs[-1]
    assert len(rows(install, "alpha")) == 1
    # A crashed job (latch "started", pid gone): each finished sleeve's own
    # slot still stops it from running again.
    pj.write_job_latch(str(install["state"]), "2026-W50", "started", SAT)
    latch = install["state"] / pj.JOB_LATCH_FILENAME
    data = json.loads(latch.read_text("utf-8"))
    data["pid"] = 999999
    latch.write_text(json.dumps(data), "utf-8")
    code, logs = run(install, now=SAT + timedelta(hours=3))
    assert code == pj.EXIT_OK, logs
    assert len(rows(install, "alpha")) == 1
    assert any("alpha [absolute (real)]: already done" in x for x in logs), logs
    # Next ISO week runs again.
    code, logs = run(install, now=SAT + timedelta(days=7))
    assert code == pj.EXIT_OK, logs
    assert len(rows(install, "alpha")) == 2


def test_latch_held_by_a_live_job_refuses():
    assert pj.job_latch_refusal("nowhere", "2026-W50") == ""


def test_live_other_job_refuses(tmp_path):
    pj.write_job_latch(str(tmp_path), "2026-W50", "started", SAT)
    data = json.loads((tmp_path / pj.JOB_LATCH_FILENAME).read_text("utf-8"))
    data["pid"] = os.getpid() + 1
    (tmp_path / pj.JOB_LATCH_FILENAME).write_text(json.dumps(data), "utf-8")
    no_clock = lambda pid: None  # noqa: E731
    assert "is running" in pj.job_latch_refusal(
        str(tmp_path), "2026-W50", pid_alive=lambda pid: True, create_time=no_clock)
    assert pj.job_latch_refusal(
        str(tmp_path), "2026-W50", pid_alive=lambda pid: False,
        create_time=no_clock) == ""


# ── crash recovery: no week stuck at "started" ───────────────────────

_T0 = datetime(2026, 12, 12, 6, 10, 0, 123000, tzinfo=timezone.utc)


def _started_latch(root: Path, *, pid: int, proc_started=None) -> dict:
    pj.write_job_latch(str(root), "2026-W50", "started", SAT)
    data = json.loads((root / pj.JOB_LATCH_FILENAME).read_text("utf-8"))
    data["pid"] = pid
    data.pop("proc_started", None)
    if proc_started is not None:
        data["proc_started"] = proc_started.isoformat(timespec="milliseconds")
    (root / pj.JOB_LATCH_FILENAME).write_text(json.dumps(data), "utf-8")
    return data


def test_reused_pid_does_not_block_the_week(tmp_path):
    """A hard-crashed job whose pid Windows gave to another process."""
    other = os.getpid() + 1
    _started_latch(tmp_path, pid=other, proc_started=_T0)
    alive = lambda pid: True  # noqa: E731

    def refusal(created):
        return pj.job_latch_refusal(str(tmp_path), "2026-W50", pid_alive=alive,
                                    create_time=lambda pid: created)

    # Same process (start within the tolerance) → still refused.
    assert "is running" in refusal(_T0 + timedelta(seconds=1))
    # The pid now belongs to a process started later → run.
    assert refusal(_T0 + timedelta(hours=1)) == ""
    # The new process's start cannot be read → keep the job out.
    assert "is running" in refusal(None)

    def raises(pid):
        raise OSError("boom")
    assert "is running" in pj.job_latch_refusal(
        str(tmp_path), "2026-W50", pid_alive=alive, create_time=raises)
    # A naive clock reading is UTC, compared, not ignored.
    naive = _T0.replace(tzinfo=None)
    assert refusal(naive + timedelta(hours=1)) == ""
    assert "is running" in refusal(naive)
    # Neither a non-datetime nor an unparseable record lets a job in.
    assert "is running" in refusal("2026-12-12")
    data = _started_latch(tmp_path, pid=other)
    data["proc_started"] = "not a time"
    (tmp_path / pj.JOB_LATCH_FILENAME).write_text(json.dumps(data), "utf-8")
    assert "is running" in refusal(_T0 + timedelta(hours=1))
    # An old latch without proc_started → the pid check alone decides.
    _started_latch(tmp_path, pid=other)
    assert "is running" in refusal(_T0 + timedelta(hours=1))


@pytest.mark.parametrize("state", ["partial", "aborted", "crashed"])
def test_finished_job_still_posting_keeps_a_rerun_out(tmp_path, state):
    """Its aborted worker may live until that process exits."""
    data = _started_latch(tmp_path, pid=os.getpid() + 4, proc_started=_T0)
    data["state"] = state
    (tmp_path / pj.JOB_LATCH_FILENAME).write_text(json.dumps(data), "utf-8")
    same = lambda pid: _T0  # noqa: E731
    assert "is running" in pj.job_latch_refusal(
        str(tmp_path), "2026-W50", pid_alive=lambda pid: True, create_time=same)
    assert pj.job_latch_refusal(
        str(tmp_path), "2026-W50", pid_alive=lambda pid: False, create_time=same) == ""


@pytest.mark.skipif(os.name != "nt", reason="process start time is read on Windows only")
def test_latch_records_this_process_start(tmp_path):
    pj.write_job_latch(str(tmp_path), "2026-W50", "started", SAT)
    data = pj.read_job_latch(str(tmp_path))
    assert data["proc_started"]
    # This process is running: the latch names it, whatever the clock says.
    assert pj.latch_owner_running(data)


def test_crash_outside_a_sleeve_posts_a_summary_and_leaves_the_week_open(
        tmp_path, stub_validation, monkeypatch):
    install = make_install(tmp_path)
    rec = Recorder()

    def boom(*_a, **_k):
        raise RuntimeError("disk gone")
    real_snapshot = pj.snapshot_bars
    monkeypatch.setattr(pj, "snapshot_bars", boom)
    code, logs = run(install, rec=rec)
    assert code == pj.EXIT_CRASHED, logs
    latch = pj.read_job_latch(str(install["state"]))
    assert latch["state"] == "crashed"
    assert "disk gone" in latch["error"]
    assert latch["pending"] == ["alpha", "beta"]
    summary = [m for m in rec.sent["portfolio"] if m[0] == "evolution"][0][1]
    assert "the job crashed: [RuntimeError] disk gone" in summary
    assert not (install["state"] / pj.SNAPSHOT_DIRNAME).exists()
    assert any("Traceback" in x for x in logs), logs
    # The next scheduled run that day is not refused and does the week.
    monkeypatch.setattr(pj, "snapshot_bars", real_snapshot)
    code, logs = run(install, now=SAT + timedelta(hours=2))
    assert code == pj.EXIT_OK, logs
    assert len(rows(install, "alpha")) == 1
    assert len(rows(install, "beta")) == 1
    assert pj.read_job_latch(str(install["state"]))["state"] == "done"


def test_seed_error_is_one_sleeve_error(tmp_path, stub_validation, monkeypatch):
    install = make_install(tmp_path)
    real_seed = pj.seed_state_dir

    def seed(plan, **kw):
        if plan.sleeve_id == "alpha":
            raise PermissionError("sleeve dir locked")
        return real_seed(plan, **kw)
    monkeypatch.setattr(pj, "seed_state_dir", seed)
    rec = Recorder()
    code, logs = run(install, rec=rec)
    assert code == pj.EXIT_OK, logs
    assert rows(install, "alpha") == []
    assert len(rows(install, "beta")) == 1
    latch = pj.read_job_latch(str(install["state"]))
    assert (latch["state"], latch["pending"]) == ("partial", ["alpha"])
    summary = [m for m in rec.sent["portfolio"] if m[0] == "evolution"][0][1]
    assert "alpha [absolute (real)]: error" in summary
    assert "sleeve dir locked" in summary


def test_failed_summary_post_still_finishes_the_week(tmp_path, stub_validation):
    install = make_install(tmp_path)
    rec = Recorder()
    per_sleeve = rec.factory

    def factory(sid, symbol):
        if sid == "portfolio":
            raise ConnectionError("discord down")
        return per_sleeve(sid, symbol)
    rec.factory = factory
    code, logs = run(install, rec=rec)
    assert code == pj.EXIT_OK, logs
    assert pj.read_job_latch(str(install["state"]))["state"] == "done"
    assert any("summary post failed" in x for x in logs), logs


def test_rerun_after_a_dead_job_says_so(tmp_path, stub_validation, monkeypatch):
    monkeypatch.setattr(pj, "_pid_alive", lambda pid: pid == os.getpid())
    install = make_install(tmp_path)
    install["state"].mkdir(parents=True, exist_ok=True)
    _started_latch(install["state"], pid=999999)
    rec = Recorder()
    code, logs = run(install, rec=rec, now=SAT + timedelta(hours=2))
    assert code == pj.EXIT_OK, logs
    summary = [m for m in rec.sent["portfolio"] if m[0] == "evolution"][0][1]
    assert "previous run (pid 999999" in summary
    assert "ended without finishing" in summary
    assert pj.read_job_latch(str(install["state"]))["state"] == "done"
    # A normal rerun after a finished week adds no such note.
    assert pj.dead_run_note(pj.read_job_latch(str(install["state"])), "2026-W50") == ""


def test_error_while_the_worker_runs_stops_the_job(
        tmp_path, stub_validation, monkeypatch):
    """The next sleeve must never run beside an orphaned worker."""
    install = make_install(tmp_path)

    def wait_raises(rb_, key, host, **_k):
        raise RuntimeError("poll failed")
    cancelled = []

    def cancel(rb_, key, host, **kw):
        cancelled.append((key, host, kw["grace_s"]))
        host._evolution_cancel = True
    monkeypatch.setattr(pj, "_wait_for_worker", wait_raises)
    monkeypatch.setattr(pj, "_cancel_worker", cancel)
    monkeypatch.setattr(rb, "_evolution_running", lambda key: True)
    rec = Recorder()
    code, logs = run(install, rec=rec)
    assert code == pj.EXIT_ABORTED, logs
    assert len(cancelled) == 1
    key, host, grace = cancelled[0]
    assert host._evolution_cancel and grace == 5.0
    assert key == rb._evolution_run_key(host, str(install["state"] / "alpha"))
    summary = [m for m in rec.sent["portfolio"] if m[0] == "evolution"][0][1]
    assert "alpha [absolute (real)]: error" in summary
    assert "cancelled and later sleeves were not started" in summary
    assert "beta" not in summary
    assert pj.read_job_latch(str(install["state"]))["state"] == "aborted"


def test_crash_between_sleeves_keeps_what_finished(tmp_path, stub_validation, monkeypatch):
    import src.live.headless as headless
    install = make_install(tmp_path)
    alpha_ended = []
    real_new_rows = pj._new_rows

    def new_rows(state_dir, before):
        alpha_ended.append(state_dir)   # alpha's wait is over
        return real_new_rows(state_dir, before)

    def stop_requested(_root):
        if alpha_ended:
            raise OSError("STOP check failed")
        return False
    monkeypatch.setattr(pj, "_new_rows", new_rows)
    monkeypatch.setattr(headless, "stop_requested", stop_requested)
    rec = Recorder()
    code, logs = run(install, rec=rec)
    assert code == pj.EXIT_CRASHED, logs
    latch = pj.read_job_latch(str(install["state"]))
    assert (latch["state"], latch["pending"]) == ("crashed", ["beta"])
    summary = [m for m in rec.sent["portfolio"] if m[0] == "evolution"][0][1]
    assert "alpha [absolute (real)]: pass/validation" in summary
    assert "the job crashed: [OSError] STOP check failed; the week stays open" in summary


def test_failed_pending_scan_is_a_crash(tmp_path, stub_validation, monkeypatch):
    install = make_install(tmp_path)
    real_done = pj._slot_done

    def slot_done(state_dir, week):
        if rows(install, "alpha") and rows(install, "beta"):
            raise OSError("slot unreadable")
        return real_done(state_dir, week)
    monkeypatch.setattr(pj, "_slot_done", slot_done)
    code, logs = run(install)
    assert code == pj.EXIT_CRASHED, logs
    latch = pj.read_job_latch(str(install["state"]))
    assert latch["state"] == "crashed" and "slot unreadable" in latch["error"]
    assert "pending" not in latch
    assert any("could not list the unfinished sleeves" in x for x in logs), logs


def test_dry_run_crash_posts_and_writes_no_latch(tmp_path, stub_validation, monkeypatch):
    install = make_install(tmp_path)
    monkeypatch.setattr(pj, "snapshot_bars",
                        lambda *a, **k: (_ for _ in ()).throw(RuntimeError("x")))
    rec = Recorder()
    code, logs = run(install, rec=rec, dry_run=True, now=SAT)
    assert code == pj.EXIT_CRASHED, logs
    summary = [m for m in rec.sent["portfolio"] if m[0] == "evolution"][0][1]
    assert "(dry run)" in summary
    assert "the job crashed: [RuntimeError] x" in summary
    assert "stays open" not in summary
    assert pj.read_job_latch(str(install["state"] / "dryrun")) is None
    assert pj.read_job_latch(str(install["state"])) is None


def test_sleeve_filtered_run_leaves_the_week_partial(tmp_path, stub_validation):
    install = make_install(tmp_path)
    code, logs = run(install, sleeves=["alpha"])
    assert code == pj.EXIT_OK, logs
    latch = pj.read_job_latch(str(install["state"]))
    assert (latch["state"], latch["pending"]) == ("partial", ["beta"])
    # The scheduled full run later the same week still runs beta.
    code, logs = run(install, now=SAT + timedelta(hours=1))
    assert code == pj.EXIT_OK, logs
    assert len(rows(install, "alpha")) == 1
    assert len(rows(install, "beta")) == 1
    assert pj.read_job_latch(str(install["state"]))["state"] == "done"


def test_dry_run_now_never_overrides_the_real_market_clock(
        tmp_path, stub_validation, monkeypatch):
    """``--now`` = a Saturday while the real clock is a weekday 10:00."""
    install = make_install(tmp_path)
    monkeypatch.setattr(rb, "_taipei_now",
                        lambda: datetime(2026, 12, 9, 10, 0, tzinfo=TPE))
    monkeypatch.setattr(rb, "_load_settings", lambda: settings(_ledger(install)))
    args = types.SimpleNamespace(
        config=str(install["config"]), dry_run=True, no_discord=True,
        sleeve=[], state_dir="", changelog="",
        now="2026-12-12T06:00:00+08:00")
    assert pj.main(args) == pj.EXIT_REFUSED
    assert not (install["state"] / "dryrun" / "alpha").exists()
    assert stub_validation["gates"] == []


def test_running_job_aborts_when_the_real_clock_nears_the_open(
        tmp_path, stub_validation):
    """Job clock frozen on Saturday; the real clock runs into 14:45 Tue."""
    install = make_install(tmp_path)
    release = threading.Event()
    entered = threading.Event()

    def slow_chat(_sid):
        chat = chat_ok()

        def _send(*a, **k):
            entered.set()
            release.wait(10)
            return PLAN
        chat.send_message.side_effect = _send
        return chat

    def real_clock():
        if entered.is_set():
            return datetime(2026, 12, 8, 14, 50, tzinfo=TPE)
        return datetime(2026, 12, 8, 14, 0, tzinfo=TPE)

    code, logs = run(install, dry_run=True, chat_factory=slow_chat,
                     real_clock=real_clock, grace_s=0.1)
    try:
        assert code == pj.EXIT_ABORTED, logs
        assert any("aborted" in line and "real clock" in line for line in logs), logs
        assert rows(install, "beta", dry_run=True) == []
    finally:
        release.set()
        deadline = time.monotonic() + 10
        while rb._evolution_running(rb._evolution_run_key(
                None, str(install["state"] / "dryrun" / "alpha"))) \
                and time.monotonic() < deadline:
            time.sleep(0.02)


def test_changelog_stays_redirected_while_an_aborted_worker_lives(
        tmp_path, stub_validation, monkeypatch):
    from src.daily_report import changelog as cl
    install = make_install(tmp_path)
    release = threading.Event()
    entered = threading.Event()

    def slow_chat(_sid):
        chat = chat_ok()

        def _send(*a, **k):
            entered.set()
            release.wait(10)
            return PLAN
        chat.send_message.side_effect = _send
        return chat

    def now_fn():
        return datetime(2026, 12, 14, 7, 0, tzinfo=TPE) if entered.is_set() else SAT

    code, logs = run(install, clock=now_fn, chat_factory=slow_chat, grace_s=0.1)
    try:
        assert code == pj.EXIT_ABORTED, logs
        assert cl._CHANGELOG_PATH == (
            install["state"] / "alpha" / pj.CHANGELOG_FILENAME)
    finally:
        release.set()
        deadline = time.monotonic() + 10
        while rb._evolution_running(rb._evolution_run_key(
                None, str(install["state"] / "alpha"))) \
                and time.monotonic() < deadline:
            time.sleep(0.02)


def test_sleeve_dir_is_where_the_coordinator_writes(tmp_path):
    spec = types.SimpleNamespace(
        sleeve_id="alpha", strategy_name="X", symbol="TMF00", enabled=True,
        long_strategy="", short_strategy="", execution_mode="real",
        strategy_kwargs={}, bot_dir=str(tmp_path / "elsewhere"))
    plan = pj.plan_sleeves([spec], {"log_dir": str(tmp_path / "live")},
                           str(tmp_path / "state"))[0]
    assert plan.sleeve_dir == str(tmp_path / "live" / "TMF00_alpha")


def test_plan_sleeves_skips_evolve_false_and_defaults_omitted_evolve(tmp_path):
    def spec(**extra):
        return types.SimpleNamespace(
            sleeve_id="alpha", strategy_name="X", symbol="TMF00", enabled=True,
            long_strategy="", short_strategy="", execution_mode="paper",
            strategy_kwargs={}, **extra)

    skipped = pj.plan_sleeves(
        [spec(evolve=False)], {"log_dir": str(tmp_path / "live")},
        str(tmp_path / "state"))[0]
    assert skipped.skip == "evolve: false in the config"

    allowed = pj.plan_sleeves(
        [spec()], {"log_dir": str(tmp_path / "live")},
        str(tmp_path / "state"))[0]
    assert allowed.skip == ""


def test_missing_changelog_is_seeded_by_a_later_run(tmp_path):
    install = make_install(tmp_path, sleeves=(("alpha", "paper"),))
    plan = pj.plan_sleeves(*_specs(install), str(install["state"]))[0]
    missing = tmp_path / "data" / "changelog.json"
    pj.seed_state_dir(plan, changelog_src=str(missing),
                      display_name="FixtureFifteen", now=SAT)
    state = install["state"] / "alpha"
    assert not (state / "changelog.json").exists()
    marker = json.loads((state / pj.SEED_MARKER_FILENAME).read_text("utf-8"))
    assert not [c for c in marker["copied"] if c.startswith("changelog")]
    missing.parent.mkdir(parents=True, exist_ok=True)
    missing.write_text(json.dumps([{"strategy": "FixtureFifteen", "n": 1}]), "utf-8")
    copied = pj.seed_state_dir(plan, changelog_src=str(missing),
                               display_name="FixtureFifteen", now=SAT)
    assert copied == ["changelog.json (1 rows)"]
    assert json.loads((state / "changelog.json").read_text("utf-8")) == [
        {"strategy": "FixtureFifteen", "n": 1}]


# ── model errors and Discord ─────────────────────────────────────────


def test_llm_429_is_recorded_posted_and_the_next_sleeve_runs(tmp_path, stub_validation):
    install = make_install(tmp_path)
    rec = Recorder()

    def factory(sid):
        chat = chat_ok()
        if sid == "alpha":
            chat.send_message.side_effect = RuntimeError(
                "Gemini API error 429: RESOURCE_EXHAUSTED")
        return chat

    code, logs = run(install, chat_factory=factory, rec=rec)
    assert code == pj.EXIT_OK, logs
    a = rows(install, "alpha")
    assert [x["reason_kind"] for x in a] == ["pipeline_error"]
    assert "429" in a[0]["reason"]
    assert any(m[0] == "evolution" and "EVO ERROR" in m[1] and "429" in m[1]
               for m in rec.sent["alpha"])
    assert [x["reason_kind"] for x in rows(install, "beta")] == ["validation"]
    # A retryable error keeps alpha's slot "started" and the job latch
    # "partial", so a later run this week retries alpha only.
    slot = json.loads((install["state"] / "alpha" /
                       "evolution_weekly_slot.json").read_text("utf-8"))
    assert slot["state"] == "started"
    latch = pj.read_job_latch(str(install["state"]))
    assert (latch["state"], latch["pending"]) == ("partial", ["alpha"])
    summary = [m for m in rec.sent["portfolio"] if m[0] == "evolution"][0][1]
    assert "alpha [absolute (real)]: fail/pipeline_error" in summary
    assert "beta [paper]: pass/validation" in summary
    code, logs = run(install, now=SAT + timedelta(minutes=30))
    assert code == pj.EXIT_OK, logs
    assert [x["reason_kind"] for x in rows(install, "alpha")] == [
        "pipeline_error", "validation"]
    assert len(rows(install, "beta")) == 1
    assert any("beta [paper]: already done" in x for x in logs), logs
    assert pj.read_job_latch(str(install["state"]))["state"] == "done"


def test_discord_posts_name_the_sleeve_on_the_evolution_channel(
        tmp_path, stub_validation, monkeypatch):
    from src.live.discord_notify import DiscordNotifier
    sent = []
    monkeypatch.setattr(
        DiscordNotifier, "_send",
        lambda self, content, channel_id="", **k: sent.append((content, channel_id)))
    monkeypatch.setattr(DiscordNotifier, "flush", lambda self, timeout_s=0: True)
    install = make_install(tmp_path)
    code, logs = run(install, real_notifier=True)   # _send patched above
    assert code == pj.EXIT_OK, logs
    verdicts = [(c, ch) for c, ch in sent if "Evolution PASS" in c]
    assert len(verdicts) == 2
    assert all(ch == FAKE_EVO for _c, ch in sent)
    assert "`alpha` `TMF00`" in verdicts[0][0]
    assert "`beta` `TMF00`" in verdicts[1][0]
    assert any("`portfolio`" in c and "EVO portfolio 2026-W50" in c for c, _ in sent)


def test_no_discord_sends_nothing(tmp_path, stub_validation):
    install = make_install(tmp_path)
    rec = Recorder()
    code, logs = run(install, rec=rec, discord=False)
    assert code == pj.EXIT_OK, logs
    assert rec.sent == {}
    assert rb._discord is None


def test_dry_run_uses_its_own_state_root_and_no_latch(tmp_path, stub_validation):
    install = make_install(tmp_path)
    code, logs = run(install, now=datetime(2026, 12, 9, 14, 0, tzinfo=TPE),
                     dry_run=True, discord=False)
    assert code == pj.EXIT_OK, logs
    assert len(rows(install, "alpha", dry_run=True)) == 1
    assert not (install["state"] / "alpha").exists()
    assert pj.read_job_latch(str(install["state"])) is None


def test_dry_run_never_touches_the_real_structural_ledger(tmp_path):
    install = make_install(tmp_path)
    real = Path(_ledger(install))
    real.parent.mkdir(parents=True, exist_ok=True)
    real.write_text('{"months": {}}', encoding="utf-8")
    cfg = settings(str(real))
    cfg["evolution_structural_lane"]["enabled"] = True
    root = str(install["state"] / "dryrun")
    lane = pj._dry_run_lane(cfg, root)
    assert Path(lane["ledger_path"]) == Path(root) / "structural_lane.json"
    assert lane["enabled"] is True
    assert Path(lane["ledger_path"]).read_text(encoding="utf-8") == '{"months": {}}'
    assert cfg["evolution_structural_lane"]["ledger_path"] == str(real)


# ── no COM, CLI wiring ───────────────────────────────────────────────


def test_cli_route_and_offline_flag():
    from src import paths
    from src.live import headless as hl
    argv = ["tai_backtest.exe", "evolve-portfolio", "--config", "p.yaml"]
    assert paths.dispatch_entry(argv) == ("cli", argv[1:])
    assert paths.skips_gui_and_com(argv)
    import runtime_hook_comtypes as hook
    assert not hook.should_install_comtypes(argv)
    args = hl.build_parser().parse_args(
        ["evolve-portfolio", "--config", "p.yaml", "--dry-run", "--no-discord",
         "--sleeve", "a", "b", "--state-dir", "s"])
    assert (args.config, args.dry_run, args.no_discord, args.sleeve,
            args.state_dir) == ("p.yaml", True, True, ["a", "b"], "s")


def test_cli_end_to_end_never_imports_com(tmp_path):
    """A real interpreter through ``run_bot_cli.main``: no comtypes, no _init_com."""
    install = make_install(tmp_path)
    script = f"""
import sys
sys.path.insert(0, {str(REPO)!r})
import run_backtest as rb
def _boom(*a, **k):
    raise SystemExit("COM init attempted")
rb._init_com = _boom
rb.register_com_events = _boom
from datetime import datetime, timedelta, timezone
rb._taipei_now = lambda: datetime(2026, 12, 12, 6, 0,
                                  tzinfo=timezone(timedelta(hours=8)))
rb._load_settings = lambda: {{"evolution_auto_pipeline": True,
                             "evolution_min_design_trades": 0,
                             "evolution_validation": "simple",
                             "ai_provider": "anthropic",
                             "anthropic_api_key": ""}}
import run_bot_cli
code = run_bot_cli.main(["evolve-portfolio", "--config", {str(install['config'])!r},
                         "--dry-run", "--no-discord",
                         "--now", "2026-12-12T06:00:00+08:00"])
assert "comtypes" not in sys.modules, "comtypes imported"
print("EXIT", code)
"""
    env = dict(os.environ, PYTHONUTF8="1", PYTHONIOENCODING="utf-8",
               TAI_EVO_GRID_SLOT=str(tmp_path / "slot"))
    proc = subprocess.run([sys.executable, "-c", script], cwd=tmp_path,
                          capture_output=True, text=True, encoding="utf-8",
                          timeout=120, env=env)
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXIT 0" in proc.stdout
    # No API key: each sleeve records the retryable no_chat_client skip.
    assert "no API key" in proc.stdout
    assert "alpha [absolute (real)]: skip/no_chat_client" in proc.stdout


def test_now_flag_needs_dry_run():
    args = types.SimpleNamespace(now="2026-12-12T06:00", dry_run=False)
    assert pj.main(args) == pj.EXIT_USAGE
