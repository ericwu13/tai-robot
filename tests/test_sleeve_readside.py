"""Read-side coordinator sleeve labels.

session.json on a sleeve stays paper with real_entry_price 0. Readers
take mode and, when the sleeve is the only matching holder, the real
entry from portfolio_state.json. Per-bot directories and a missing or
corrupt book stay on the session values.
"""

from __future__ import annotations

import json
import os
import subprocess
from datetime import datetime

import pytest

from scripts.dashboard import snapshot
from scripts.monitor import daily_review
from scripts.monitor.common import TZ_TPE
from src.live import headless as hl
from src.utils import sleeve_book
from src.utils.sleeve_book import sleeve_view

NOW = datetime(2026, 11, 6, 10, 0, tzinfo=TZ_TPE)
ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))

# The live write path stays on origin/master. headless.py is the one
# src/live file this change edits, and only its read-side bot_info.
_ALLOWED = frozenset({
    "src/utils/sleeve_book.py",
    "scripts/dashboard/snapshot.py",
    "src/live/headless.py",
    "scripts/monitor/daily_review.py",
    "tests/test_sleeve_readside.py",
})
_WRITE_PATH = (
    "src/live/live_runner.py",
    "src/live/broker.py",
    "src/live/session_store.py",
    "src/portfolio/coordinator.py",
    "scripts/run_portfolio.py",
    "run_backtest.py",
)


def _alive(_pid):
    return False


def _sleeve(sid, mode, virt, *, name="Demo"):
    return {
        "sleeve_id": sid,
        "strategy_name": name,
        "family": "short_other",
        "execution_mode": mode,
        "role": "static",
        "virtual_position": virt,
        "trades": 0,
        "virtual_pnl": 0.0,
        "news_idle": False,
        "regime_idle": False,
    }


def _session(path, *, mode="paper", side="SHORT", size=1, sim=45100, real=0,
             trades=None, symbol="TMF00", bot_name="short_core"):
    path.mkdir(parents=True, exist_ok=True)
    (path / "session.json").write_text(json.dumps({
        "strategy": "Demo",
        "symbol": symbol,
        "bot_name": bot_name,
        "point_value": 10,
        "target_interval": 60,
        "trading_mode": mode,
        "broker": {
            "position_size": size,
            "position_side": side if size else None,
            "entry_price": sim,
            "real_entry_price": real,
            "trades": trades or [],
            "_cumulative_pnl": 0,
            "point_value": 10,
        },
    }), encoding="utf-8")
    (path / "bars_1m_20261106.csv").write_text(
        "datetime,open,high,low,close,volume\n"
        "2026/11/06 09:30,45000,45010,44990,45000,1\n",
        encoding="utf-8")
    (path / ".lock").write_text("4242")
    return path


def _state(directory, sleeves, *, symbol="TMF00", net=-1, avg=44000,
           portfolio_mode="auto", include_avg=True, stats_avg=None):
    directory.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1,
        "symbol": symbol,
        "execution_mode": portfolio_mode,
        "current_real_net_qty": net,
        "sleeves": sleeves,
        "stats": {},
    }
    if include_avg:
        payload["avg_real_entry_price"] = avg
    if stats_avg is not None:
        payload["stats"]["avg_real_entry_price"] = stats_avg
    elif include_avg:
        payload["stats"]["avg_real_entry_price"] = avg
    path = directory / "portfolio_state.json"
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _summary(bot_dir):
    return snapshot.bot_summary(NOW, str(bot_dir), pid_alive_fn=_alive)


def _book(base, sleeves, **kwargs):
    return _state(base / "_portfolio", sleeves, **kwargs)


def test_real_sleeve_sole_holder_shows_auto_and_avg(tmp_path, monkeypatch):
    """The sleeve holding the whole real book shows auto and the average."""
    short = _session(tmp_path / "TMF00_short_core", side="SHORT", sim=45100, real=0)
    paper = _session(
        tmp_path / "TMF00_paper_shadow", side="LONG", size=0, sim=45100, real=0,
        bot_name="paper_shadow")
    _book(tmp_path, [
        _sleeve("short_core", "real", -1),
        _sleeve("paper_shadow", "paper", 0),
    ], net=-1, avg=44000, portfolio_mode="paper")
    before = (tmp_path / "_portfolio" / "portfolio_state.json").read_bytes()

    got = _summary(short)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 44000
    assert got["position"]["entry_price"] == 45100
    assert got["position"]["unrealized"] == (45000 - 44000) * -1 * 10
    assert _summary(paper)["trading_mode"] == "paper"
    assert _summary(paper)["position"] is None

    info = hl.bot_info(str(tmp_path), "TMF00", "short_core")
    assert info.trading_mode == "auto"
    assert info.position == "SHORT @ 44,000"

    monkeypatch.setattr(daily_review, "pid_alive", lambda pid: True)
    lines, idle = daily_review._bot_one_liners(str(tmp_path))
    assert idle == 0
    assert "• TMF00_short_core: -/Demo | auto | pnl +0 | lock pid 4242" in lines
    assert "• TMF00_paper_shadow: -/Demo | paper | pnl +0 | lock pid 4242" in lines
    assert (tmp_path / "_portfolio" / "portfolio_state.json").read_bytes() == before


def test_fleet_trade_row_uses_the_sleeve_mode(tmp_path):
    trade = {
        "side": "SHORT", "qty": 1, "entry_price": 45100, "exit_price": 45000,
        "entry_dt": "2026-11-06 09:00", "exit_dt": "2026-11-06 09:30",
        "pnl": 1000, "exit_tag": "tp", "source": "paper", "real_entry_price": 0,
    }
    plain_trade = {
        "side": "LONG", "qty": 1, "entry_price": 25000, "exit_price": 25010,
        "entry_dt": "2026-11-06 09:00", "exit_dt": "2026-11-06 09:30",
        "pnl": 100, "exit_tag": "tp", "source": "paper",
    }
    _session(tmp_path / "TMF00_short_core", trades=[trade])
    _session(
        tmp_path / "TX00_plain", mode="semi_auto", side="LONG", sim=25000,
        real=123, symbol="TX00", bot_name="plain", trades=[plain_trade])
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    got = snapshot.fleet_trades(NOW, str(tmp_path), pid_alive_fn=_alive)
    rows = {(r["bot_id"], r["trading_mode"], r["real_status"]) for r in got["trades"]}
    assert ("TMF00_short_core", "auto", "") in rows
    assert ("TX00_plain", "semi_auto", "") in rows


def test_long_sole_holder_uses_the_signed_book(tmp_path):
    bot = _session(tmp_path / "TMF00_long_core", side="LONG", sim=45100, real=0,
                   bot_name="long_core")
    _book(tmp_path, [_sleeve("long_core", "Real", 1)], net=1, avg=44000.0)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["side"] == "LONG"
    assert got["position"]["real_entry_price"] == 44000
    assert got["position"]["unrealized"] == (45000 - 44000) * 10


@pytest.mark.parametrize("virt,net", [(-1, 1), (-1, -2), (-2, -1)])
def test_direction_or_qty_mismatch_keeps_the_session_entry(tmp_path, virt, net):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", virt)], net=net, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 0
    assert got["position"]["unrealized"] == (45000 - 45100) * -1 * 10


def test_overlapping_holders_keep_the_session_entry(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [
        _sleeve("short_core", "real", -1),
        _sleeve("other", "paper", -1),
    ], net=-1, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 0
    assert hl.bot_info(str(tmp_path), "TMF00", "short_core").position == "SHORT @ 45,100"


def test_avg_zero_keeps_the_session_entry(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=0)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 0


def test_top_level_zero_does_not_use_the_stats_average(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=0,
          stats_avg=44000)
    assert _summary(bot)["position"]["real_entry_price"] == 0


def test_stats_average_when_the_top_level_key_is_absent(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1,
          include_avg=False, stats_avg=44000)
    assert _summary(bot)["position"]["real_entry_price"] == 44000
    raw = json.loads((tmp_path / "_portfolio" / "portfolio_state.json").read_text())
    raw["avg_real_entry_price"] = None
    (tmp_path / "_portfolio" / "portfolio_state.json").write_text(
        json.dumps(raw), encoding="utf-8")
    assert _summary(bot)["position"]["real_entry_price"] == 44000


def test_fractional_average_truncates_like_other_prices(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000.9)
    assert _summary(bot)["position"]["real_entry_price"] == 44000


def test_paper_sleeve_sole_holder_is_unchanged(tmp_path):
    paper = _session(tmp_path / "TMF00_paper_shadow", bot_name="paper_shadow")
    real = _session(tmp_path / "TMF00_short_core", size=0, bot_name="short_core")
    _book(tmp_path, [
        _sleeve("paper_shadow", "paper", -1),
        _sleeve("short_core", "real", 0),
    ], net=-1, avg=44000)
    got = _summary(paper)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0
    assert got["position"]["unrealized"] == (45000 - 45100) * -1 * 10
    assert _summary(real)["trading_mode"] == "auto"
    assert _summary(real)["position"] is None
    assert hl.bot_info(str(tmp_path), "TMF00", "paper_shadow").position == "SHORT @ 45,100"


def test_per_bot_dir_is_unchanged_beside_a_portfolio(tmp_path):
    plain = _session(
        tmp_path / "TX00_plain", mode="semi_auto", side="LONG", sim=25000,
        real=123, symbol="TX00", bot_name="plain")
    _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    got = _summary(plain)
    assert got["trading_mode"] == "semi_auto"
    assert got["position"]["real_entry_price"] == 123
    assert got["position"]["entry_price"] == 25000
    assert got["position"]["unrealized"] == (45000 - 123) * 10
    info = hl.bot_info(str(tmp_path), "TX00", "plain")
    assert info.trading_mode == "semi_auto"
    assert info.position == "LONG @ 25,000"


def test_missing_portfolio_state_keeps_the_session(tmp_path, monkeypatch):
    bot = _session(tmp_path / "TMF00_short_core", mode="paper", real=0)
    assert sleeve_view(str(bot)) is None
    got = _summary(bot)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0
    info = hl.bot_info(str(tmp_path), "TMF00", "short_core")
    assert info.trading_mode == "paper"
    assert info.position == "SHORT @ 45,100"
    monkeypatch.setattr(daily_review, "pid_alive", lambda pid: True)
    lines, _idle = daily_review._bot_one_liners(str(tmp_path))
    assert lines == ["• TMF00_short_core: -/Demo | paper | pnl +0 | lock pid 4242"]


def test_corrupt_portfolio_state_keeps_the_session(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    state = tmp_path / "_portfolio"
    state.mkdir()
    (state / "portfolio_state.json").write_text("{not json", encoding="utf-8")
    assert sleeve_view(str(bot)) is None
    got = _summary(bot)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0


def test_non_object_portfolio_state_keeps_the_session(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    state = tmp_path / "_portfolio"
    state.mkdir()
    (state / "portfolio_state.json").write_text("[]", encoding="utf-8")
    assert sleeve_view(str(bot)) is None
    assert _summary(bot)["trading_mode"] == "paper"


def test_two_state_files_are_not_guessed(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    sleeves = [_sleeve("short_core", "real", -1)]
    _state(tmp_path / "_portfolio", sleeves, net=-1, avg=44000)
    _state(tmp_path / "_other", sleeves, net=-1, avg=43000)
    assert sleeve_view(str(bot)) is None
    got = _summary(bot)
    assert got["trading_mode"] == "paper"
    assert got["position"]["real_entry_price"] == 0


def test_symbol_or_id_mismatch_is_not_a_sleeve(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], symbol="MTX00",
          net=-1, avg=44000)
    assert sleeve_view(str(bot)) is None
    assert _summary(bot)["trading_mode"] == "paper"
    _book(tmp_path, [_sleeve("other_core", "real", -1)], symbol="TMF00",
          net=-1, avg=44000)
    assert sleeve_view(str(bot)) is None


def test_unreadable_position_does_not_invent_an_entry(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core")
    row = _sleeve("short_core", "real", -1)
    del row["virtual_position"]
    _book(tmp_path, [row, _sleeve("other", "paper", 0)], net=-1, avg=44000)
    got = _summary(bot)
    assert got["trading_mode"] == "auto"
    assert got["position"]["real_entry_price"] == 0

    frac = _session(tmp_path / "TMF00_frac_core", bot_name="frac_core")
    _book(tmp_path, [_sleeve("frac_core", "real", 1.5)], net=1, avg=44000)
    assert _summary(frac)["trading_mode"] == "auto"
    assert _summary(frac)["position"]["real_entry_price"] == 0


def test_quiet_poll_opens_the_book_once(tmp_path, monkeypatch):
    """Sleeves share one parse; a later poll with the same stat does not open."""
    short = _session(tmp_path / "TMF00_short_core")
    paper = _session(tmp_path / "TMF00_paper_shadow", size=0, bot_name="paper_shadow")
    state = _book(tmp_path, [
        _sleeve("short_core", "real", -1),
        _sleeve("paper_shadow", "paper", 0),
    ], net=-1, avg=44000)
    calls = []
    real = sleeve_book.fileio.read_json

    def counting(path):
        calls.append(os.path.abspath(path))
        return real(path)

    monkeypatch.setattr(sleeve_book.fileio, "read_json", counting)
    assert sleeve_view(str(short)).mode == "auto"
    assert sleeve_view(str(paper)).mode == "paper"
    assert sleeve_view(str(short)).real_entry == 44000
    assert len(calls) == 1

    os.utime(state, (state.stat().st_atime, state.stat().st_mtime + 5))
    raw = json.loads(state.read_text(encoding="utf-8"))
    raw["avg_real_entry_price"] = 43000
    raw["stats"]["avg_real_entry_price"] = 43000
    state.write_text(json.dumps(raw), encoding="utf-8")
    os.utime(state, (state.stat().st_atime, state.stat().st_mtime + 5))
    assert sleeve_view(str(short)).real_entry == 43000
    assert sleeve_view(str(paper)).mode == "paper"
    assert len(calls) == 2


def test_failed_read_is_not_stuck(tmp_path, monkeypatch):
    bot = _session(tmp_path / "TMF00_short_core")
    _book(tmp_path, [_sleeve("short_core", "real", -1)], net=-1, avg=44000)
    real = sleeve_book.fileio.read_json
    calls = {"n": 0}

    def flaky(path):
        calls["n"] += 1
        if calls["n"] == 1:
            return None
        return real(path)

    monkeypatch.setattr(sleeve_book.fileio, "read_json", flaky)
    assert sleeve_view(str(bot)) is None
    got = sleeve_view(str(bot))
    assert got is not None and got.mode == "auto" and got.real_entry == 44000
    assert calls["n"] == 2


def test_unknown_execution_mode_keeps_the_session(tmp_path):
    bot = _session(tmp_path / "TMF00_short_core", mode="paper")
    _book(tmp_path, [_sleeve("short_core", "shadow", -1)], net=-1, avg=44000)
    assert sleeve_view(str(bot)) is None
    assert _summary(bot)["trading_mode"] == "paper"
    assert _summary(bot)["position"]["real_entry_price"] == 0


def test_diff_against_origin_master_leaves_the_write_path_untouched():
    """``git diff origin/master...HEAD`` stays off the live writer.

    A shallow CI checkout has no ``origin/master``; the PR body carries
    the same stat. headless.py is the only ``src/live`` path allowed,
    and only because ``bot_info`` is a reader.
    """
    probe = subprocess.run(
        ["git", "rev-parse", "--verify", "--quiet", "origin/master"],
        cwd=ROOT, capture_output=True, text=True)
    if probe.returncode != 0:
        pytest.skip("origin/master is not in this checkout")
    names: list[str] = []
    for args in (
        ["git", "diff", "--name-only", "origin/master...HEAD"],
        ["git", "diff", "--name-only", "HEAD"],
        ["git", "diff", "--name-only", "--cached"],
        ["git", "ls-files", "--others", "--exclude-standard"],
    ):
        out = subprocess.check_output(args, cwd=ROOT, text=True)
        names.extend(line.strip() for line in out.splitlines() if line.strip())
    extra = sorted(set(names) - _ALLOWED)
    assert extra == []
    for forbidden in _WRITE_PATH:
        assert forbidden not in names
    live = [name for name in names if name.startswith("src/live/")]
    assert set(live) <= {"src/live/headless.py"}
