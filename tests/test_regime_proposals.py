"""#595: regime tuning scores each candidate under its own thresholds and
writes proposals only.

Every history here is written by the real RegimeManager, and every base
config comes from a real loader reading a YAML file.
"""

from __future__ import annotations

import builtins
import io
import json
import os
import re
from datetime import date, datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from src.daily_report.regime_classifier import RegimeResult
from src.evolution import regime_pipeline as rp
from src.evolution.regime_fitness import compute_regime_fitness
from src.evolution.regime_pipeline import (
    RegimeCandidate, candidate_config, evaluate_candidate, load_history,
    replay_candidate, run_regime_evolution,
)
from src.portfolio.config_loader import load_portfolio_config
from src.regime import config_loader, store
from src.regime.config_loader import build_regime_config
from src.regime.manager import RegimeManager
from src.regime.replay import replay
from src.regime.state_machine import RegimeConfig

ROOT = Path(__file__).resolve().parent.parent
TPE = timezone(timedelta(hours=8))
START = date(2026, 11, 2)


def _day(i: int, start: date = START) -> str:
    return (start + timedelta(days=i)).isoformat()


def _features(adx: float, up: bool = True) -> RegimeResult:
    return RegimeResult(
        label="", trend_strength="", volatility="",
        direction="bullish" if up else "bearish",
        adx_value=adx, plus_di_value=30.0 if up else 12.0,
        minus_di_value=12.0 if up else 30.0,
        atr_value=100.0, atr_ratio=1.0, ema_50=22000.0,
        last_close=22100.0 if up else 21900.0,
        ema_slope=40.0 if up else -40.0)


class _Bot:
    """A bot dir whose history the real writer produces."""

    def __init__(self, bot_dir: Path, cfg: RegimeConfig | None = None):
        bot_dir.mkdir(parents=True, exist_ok=True)
        self.dir = bot_dir
        self.path = str(bot_dir / "regime_history.csv")
        self.mgr = RegimeManager(str(bot_dir), cfg or RegimeConfig(enabled=True))

    def classify(self, day, adx, up=True, votes=()):
        self.mgr._get_regime_result = lambda: _features(adx, up)
        rec = self.mgr.classify_session(
            day, "NIGHT",
            vote_directions=[v.split(":")[1] for v in votes],
            vote_sources=list(votes))
        assert rec is not None

    def record(self, day, pnl, trades=1, slot="NIGHT"):
        self.mgr.do_record_session_result(day, slot, pnl, trades, "Strat", "paper")

    def night(self, day, adx, pnl, trades=1, up=True, votes=()):
        self.classify(day, adx, up, votes)
        self.record(day, pnl, trades)


def _history(bot_dir: Path, adx=45.0, pnl=5000.0, nights=12) -> str:
    bot = _Bot(bot_dir)
    for i in range(nights):
        bot.night(_day(i), adx, pnl)
    return bot.path


def _mixed_history(bot_dir: Path, start: date = START) -> str:
    """Strong up-trend nights pay, the weaker nights after them lose."""
    bot = _Bot(bot_dir)
    for i in range(20):
        if i % 4 < 2:
            bot.night(_day(i, start), 36.0, 4000.0)
        else:
            bot.night(_day(i, start), 14.0 if i % 4 == 2 else 24.0, -1500.0)
    return bot.path


def _files(root: Path) -> dict[str, bytes]:
    return {p.relative_to(root).as_posix(): p.read_bytes()
            for p in root.rglob("*") if p.is_file()}


def _proposals(root: Path) -> list[Path]:
    return sorted((root / "data" / "regime" / "proposals").glob("*"))


def _proposal(root: Path) -> dict:
    (path,) = _proposals(root)
    return json.loads(path.read_text(encoding="utf-8"))


def _evolved_file(root: Path, **genes) -> Path:
    path = root / "data" / "regime" / "regime_evolved_params.json"
    path.parent.mkdir(parents=True, exist_ok=True)
    # Recent for the loader's own 90-day gate, whatever the test clock.
    at = (datetime.now() - timedelta(days=1)).strftime("%Y-%m-%d")
    path.write_text(json.dumps({**genes, "evolved_at": at}), encoding="utf-8")
    return path


def _standalone_cfg(root: Path, monkeypatch, **regime) -> RegimeConfig:
    """settings.yaml → run_backtest._load_settings → build_regime_config."""
    import run_backtest as rb
    (root / "settings.yaml").write_text(yaml.safe_dump({"regime": regime}), encoding="utf-8")
    monkeypatch.setattr(rb, "project_root", str(root))
    return build_regime_config(rb._load_settings(), base_dir=str(root))


def _portfolio_cfg(root: Path, monkeypatch, **regime) -> RegimeConfig:
    """portfolio.yaml → load_portfolio_config."""
    path = root / "portfolio.yaml"
    path.write_text(yaml.safe_dump({"regime_overlay": regime}), encoding="utf-8")
    return load_portfolio_config(path)[2]


LOADERS = pytest.mark.parametrize("load", [_standalone_cfg, _portfolio_cfg],
                                  ids=["settings.yaml", "portfolio.yaml"])


def _genes(obj) -> tuple:
    get = obj.get if isinstance(obj, dict) else lambda k: getattr(obj, k)
    return tuple(get(k) for k in ("adx_enter", "adx_strong", "confirm_sessions"))


def _labels(sessions) -> list[str]:
    return [s.effective for s in sessions]


# ── scoring ──────────────────────────────────────────────────────────

def test_two_candidates_get_different_labels_and_scores(tmp_path):
    # ADX 26 sits between the two adx_enter values.
    history = load_history(_history(tmp_path / "bot", adx=26.0))
    low = RegimeCandidate(22.0, 35.0, 2)
    high = RegimeCandidate(30.0, 35.0, 2)

    assert _labels(replay_candidate(low, history)) == ["unknown"] + ["trending-up"] * 11
    assert _labels(replay_candidate(high, history)) == ["unknown"] * 12
    # 11 of 11 correct, 55,000 of the 100,000 cap.
    assert evaluate_candidate(low, history) == pytest.approx(0.6 + 0.4 * 0.55)
    assert evaluate_candidate(high, history) == 0.0


@pytest.mark.parametrize("other", [
    RegimeCandidate(22.0, 25.5, 3),   # adx_strong fast-tracks
    RegimeCandidate(22.0, 35.0, 1),   # shorter confirmation
])
def test_each_other_gene_changes_labels_and_score(tmp_path, other):
    history = load_history(_history(tmp_path / "bot", adx=26.0))
    base = RegimeCandidate(22.0, 35.0, 3)
    assert _labels(replay_candidate(base, history))[:3] == ["unknown", "unknown", "trending-up"]
    assert _labels(replay_candidate(other, history))[0] == "trending-up"
    assert evaluate_candidate(other, history) > evaluate_candidate(base, history)


def test_score_is_the_existing_fitness_over_replayed_labels(tmp_path):
    bot = _Bot(tmp_path / "bot")
    bot.night(_day(0), 45.0, 3000.0)
    bot.night(_day(1), 45.0, -1000.0)
    bot.night(_day(2), 45.0, 0.0, trades=0)   # no trades: skipped
    bot.classify(_day(3), 45.0)               # P&L not recorded yet: skipped
    expected = compute_regime_fitness([
        {"regime_switching": {"effective_regime": "trending-up"}, "trades": [{"pnl": p}]}
        for p in (3000.0, -1000.0)])
    score = evaluate_candidate(RegimeCandidate(25.0, 30.0, 2), load_history(bot.path))
    assert score == pytest.approx(expected) == pytest.approx(0.3 + 0.4 * 0.02)


def test_replay_matches_the_live_manager_including_vote_acceleration(tmp_path):
    cfg = RegimeConfig(enabled=True)
    bot = _Bot(tmp_path / "bot", cfg)
    bot.night(_day(0), 15.0, 0.0, 0)
    bot.night(_day(1), 15.0, 0.0, 0)
    # One agreeing vote confirms a down-trend at once; the writer marks it "*".
    bot.night(_day(2), 27.0, 800.0, up=False, votes=["W2:trending-down"])
    bot.night(_day(3), 27.0, -200.0, up=False)
    bot.night(_day(4), 28.0, 500.0, votes=["W2:trending-up", "W3:trending-up"])
    bot.night(_day(5), 22.0, 100.0)
    assert "W2:trending-down*" in Path(bot.path).read_text(encoding="utf-8")

    history = load_history(bot.path)
    sessions = replay_candidate(RegimeCandidate(25.0, 30.0, 2), history)
    assert _labels(sessions) == [s.row.recorded_effective for s in history]
    assert _labels(sessions)[2] == "trending-down"


def test_pnl_joins_by_date_and_session_across_days_and_rewrites(tmp_path):
    bot = _Bot(tmp_path / "bot")
    for i in range(4):
        bot.record(_day(i), 99_999.0, slot="DAY")     # same date, other session
        if i == 1:   # stopped mid-night: result row first, catch-up classify later
            bot.record(_day(i), 200.0)
            bot.classify(_day(i), 45.0)
        else:
            bot.night(_day(i), 45.0, 100.0 * (i + 1))
    bot.record(_day(4), 700.0)                        # never classified
    bot.record(_day(3), -50.0, trades=2)              # stop() re-records in place

    history = load_history(bot.path)
    assert [(s.row.date, s.pnl, s.trades) for s in history] == [
        (_day(0), 100.0, 1), (_day(1), 200.0, 1),
        (_day(2), 300.0, 1), (_day(3), -50.0, 2)]


def test_only_the_rolling_window_is_scored_on_a_warm_state(tmp_path, monkeypatch):
    monkeypatch.setattr(rp, "ROLLING_WINDOW_SESSIONS", 3)
    bot = _Bot(tmp_path / "bot")
    bot.night(_day(0), 26.0, -9000.0)
    bot.night(_day(1), 26.0, -9000.0)
    for i in range(2, 5):
        bot.night(_day(i), 26.0, 1000.0)
    score = evaluate_candidate(RegimeCandidate(25.0, 30.0, 2), load_history(bot.path))
    # All three window nights are trending-up: the state carried over.
    assert score == pytest.approx(0.6 + 0.4 * 0.03)


# ── config injection through the real loaders ────────────────────────

@LOADERS
def test_candidate_genes_win_over_a_loaded_base(tmp_path, monkeypatch, load):
    base = load(tmp_path, monkeypatch, adx_enter=31.0, adx_strong=39.0,
                confirm_sessions=3, adx_exit=15.0)
    assert _genes(base) == (31.0, 39.0, 3) and base.adx_exit == 15.0
    history = load_history(_history(tmp_path / "bot", adx=26.0))
    cand = RegimeCandidate(22.0, 35.0, 1)

    cfg = candidate_config(cand, base)
    assert _genes(cfg) == (22.0, 35.0, 1)
    assert cfg.adx_exit == 15.0
    assert _genes(base) == (31.0, 39.0, 3)            # base untouched

    same = load(tmp_path, monkeypatch, adx_enter=22.0, adx_strong=35.0,
                confirm_sessions=1, adx_exit=15.0)
    assert cfg == same
    assert _labels(replay_candidate(cand, history, base)) == ["trending-up"] * 12
    assert evaluate_candidate(cand, history, base) > 0.6


def test_candidate_genes_win_over_an_evolved_overlay(tmp_path, monkeypatch):
    _evolved_file(tmp_path, adx_enter=31.0, adx_strong=39.0, confirm_sessions=3)
    base = _standalone_cfg(tmp_path, monkeypatch, adx_enter=24.0)
    assert _genes(base) == (31.0, 39.0, 3)
    monkeypatch.chdir(tmp_path)

    history = load_history(_history(tmp_path / "bot", adx=26.0))
    cand = RegimeCandidate(22.0, 35.0, 1)
    for b in (base, None):
        assert _genes(candidate_config(cand, b)) == (22.0, 35.0, 1)
        assert _labels(replay_candidate(cand, history, b)) == ["trending-up"] * 12


@LOADERS
def test_proposal_fed_back_through_the_loader_reproduces_its_score(
        tmp_path, monkeypatch, load):
    path = _mixed_history(tmp_path / "bot")
    base = load(tmp_path, monkeypatch, adx_enter=20.0, adx_strong=38.0,
                confirm_sessions=3, adx_exit=16.0)
    assert run_regime_evolution(path, str(tmp_path), base_cfg=base) is not None
    prop = _proposal(tmp_path)
    assert _genes(prop["baseline"]) == (20.0, 38.0, 3)
    assert prop["fixed_config"]["adx_exit"] == 16.0
    assert prop["fitness_score"] > prop["baseline"]["fitness_score"]

    enter, strong, confirm = _genes(prop)
    applied = load(tmp_path, monkeypatch, adx_enter=enter, adx_strong=strong,
                   confirm_sessions=confirm, adx_exit=16.0)
    history = load_history(path)
    cand = RegimeCandidate(enter, strong, confirm)
    assert candidate_config(cand, base) == applied
    assert _labels(replay([s.row for s in history], applied)) == \
        _labels(replay_candidate(cand, history, base))
    assert round(evaluate_candidate(cand, history, applied), 4) == prop["fitness_score"]


def test_default_base_is_the_dataclass_defaults():
    assert candidate_config(RegimeCandidate(25.0, 30.0, 2)) == RegimeConfig()


# ── output: proposals only ───────────────────────────────────────────

def _is_evolved(path) -> bool:
    return (isinstance(path, (str, os.PathLike))
            and "regime_evolved_params" in str(os.fspath(path)))


def test_no_write_to_evolved_params_or_live_state_is_attempted(tmp_path, monkeypatch):
    history = _history(tmp_path / "data" / "live" / "TMF00_bot")
    _evolved_file(tmp_path, adx_enter=20.0)
    attempts: list[str] = []

    def forbid(name):
        def _raise(*a, **k):
            attempts.append(name)
            raise AssertionError(f"{name} called")
        return _raise

    def guard(name, real):
        def _guarded(*a, **k):
            if any(_is_evolved(x) for x in (*a[:2], *k.values())):
                forbid(name)()
            return real(*a, **k)
        return _guarded

    with monkeypatch.context() as m:
        # The pre-#595 writer of regime_evolved_params.json.
        m.setattr(rp, "_write_evolved_params", forbid("_write_evolved_params"),
                  raising=False)
        for name in ("save_state", "append_history", "record_session_result",
                     "write_placeholder_state", "migrate_legacy_history"):
            m.setattr(store, name, forbid(name))
        for mod, name in ((builtins, "open"), (io, "open"), (os, "open"),
                          (os, "replace"), (os, "rename"), (os, "remove"),
                          (os, "unlink")):
            m.setattr(mod, name, guard(name, getattr(mod, name)))
        with pytest.raises(AssertionError):   # the guard itself bites
            open(tmp_path / "regime_evolved_params.json", "w")
        attempts.clear()
        result = run_regime_evolution(history, str(tmp_path))

    assert attempts == []
    assert result is not None


def test_proposals_land_only_under_the_proposals_dir(tmp_path, monkeypatch):
    root = tmp_path / "install"
    bot_dir = root / "data" / "live" / "TMF00_bot"
    history = _history(bot_dir)
    for rel in ("settings.yaml", "portfolio.yaml", "data/regime_vote.json",
                "data/live/TMF00_bot/.lock", "data/live/TMF00_bot/session.json"):
        (root / rel).write_text("{}", encoding="utf-8")
    monkeypatch.chdir(root)
    before = _files(tmp_path)

    assert run_regime_evolution(history) is not None   # default base_dir = cwd

    after = _files(tmp_path)
    assert {k: after[k] for k in before} == before
    assert set(after) - set(before) == {
        f"install/data/regime/proposals/{_day(11)}_TMF00_bot_regime_proposal.json"}
    assert _proposal(root)["proposal"] is True
    assert not (root / config_loader.EVOLVED_PARAMS_PATH).exists()


def test_existing_evolved_params_keep_their_bytes(tmp_path):
    evolved = _evolved_file(tmp_path, adx_enter=20.0)
    before = evolved.read_bytes()
    assert run_regime_evolution(_history(tmp_path / "bot"), str(tmp_path)) is not None
    assert evolved.read_bytes() == before


@pytest.mark.parametrize("existing", [False, True])
def test_loader_config_is_unchanged_by_a_run(tmp_path, monkeypatch, existing):
    if existing:
        _evolved_file(tmp_path, adx_enter=21.0)
    # History ends today, so an old-style evolved file would be live.
    start = datetime.now().date() - timedelta(days=19)
    history = _mixed_history(tmp_path / "bot", start)
    before = _standalone_cfg(tmp_path, monkeypatch, adx_enter=23.0)

    assert run_regime_evolution(history, str(tmp_path)) is not None

    assert _standalone_cfg(tmp_path, monkeypatch, adx_enter=23.0) == before
    # Even copied onto the loader's path, a proposal is not applied.
    target = tmp_path / config_loader.EVOLVED_PARAMS_PATH
    target.write_bytes(_proposals(tmp_path)[0].read_bytes())
    assert config_loader._load_evolved_params(str(tmp_path)) is None


@pytest.mark.parametrize("kind", ["unset", "missing", "directory", "short"])
def test_no_usable_history_writes_nothing(tmp_path, kind):
    path = {"unset": "", "missing": str(tmp_path / "nope.csv"),
            "directory": str(tmp_path)}.get(kind)
    if kind == "short":
        path = _history(tmp_path / "bot", nights=9)
    before = _files(tmp_path)
    assert run_regime_evolution(path, str(tmp_path)) is None
    assert _files(tmp_path) == before
    assert not (tmp_path / "data").exists()


# ── determinism ──────────────────────────────────────────────────────

@pytest.mark.parametrize("hour,minute", [(14, 59), (15, 1), (6, 30)])
def test_proposal_date_comes_from_the_last_history_row(tmp_path, hour, minute):
    import time_machine
    history = _mixed_history(tmp_path / "bot")
    # A later DAY row is not an assessed row and does not date the proposal.
    store.record_session_result(history, _day(20), "DAY", 100.0, 1)
    with time_machine.travel(datetime(2026, 12, 31, hour, minute, tzinfo=TPE), tick=False):
        assert run_regime_evolution(history, str(tmp_path / "a")) is not None
    with time_machine.travel(datetime(2027, 6, 1, hour, minute, tzinfo=TPE), tick=False):
        assert run_regime_evolution(history, str(tmp_path / "b")) is not None

    prop = _proposal(tmp_path / "a")
    assert prop["date"] == _day(19)
    assert prop["window"] == {"first_date": _day(0), "last_date": _day(19),
                              "sessions": 20, "traded_sessions": 20}
    assert _files(tmp_path / "a") == _files(tmp_path / "b")


def test_nothing_in_the_app_starts_the_pipeline_or_reads_proposals():
    sources = [p for d in ("src", "scripts") for p in (ROOT / d).rglob("*.py")]
    sources += list(ROOT.glob("*.py"))
    users = set()
    for p in sources:
        text = p.read_text(encoding="utf-8", errors="replace")
        if re.search(r"\b(run_regime_evolution|PROPOSALS_DIR)\b|_regime_proposal", text):
            users.add(p.relative_to(ROOT).as_posix())
    assert users <= {"src/evolution/regime_pipeline.py", "scripts/dashboard/loops.py"}
