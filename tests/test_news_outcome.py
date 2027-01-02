"""W3 news outcome (#594): each score against the next day session's move.

Fixtures go through the real writers (``rss_news_log``, ``CsvLogger``,
``BarBuilder``) and the real CLI. Expected counts are worked out by hand.
"""
from __future__ import annotations

import ast
import contextlib
import hashlib
import json
import os
import socket
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest
import yaml

from scripts.news_bridge import rss_news_log
from src.live.csv_logger import CsvLogger
from src.market_data.bar_builder import BarBuilder
from src.market_data.models import Bar, Tick
from src.regime.switch_logic import classification_due
from src.scorecard import news_outcome as no

try:
    import time_machine
except ImportError:
    time_machine = None

REPO = Path(__file__).resolve().parents[1]
RECORDED = REPO / "tests" / "fixtures" / "sessions" / "TX00_andy"
TPE = timezone(timedelta(hours=8))
MON, TUE, WED, THU, FRI = (f"2026-12-{d}" for d in (21, 22, 23, 24, 18))


def _t(text: str) -> datetime:
    return datetime.fromisoformat(text).replace(tzinfo=TPE)


class Install:
    def __init__(self, root: Path):
        self.root = root
        self.live = root / "data" / "live"
        self.live.mkdir(parents=True)
        self.config = root / "portfolio.yaml"
        self.config.write_text(yaml.safe_dump({
            "portfolio": {"symbol": "TMF00", "point_value": 10, "execution_mode": "paper",
                          "log_dir": "data/live", "state_dir": "data/portfolio_state"},
            "sleeves": [{"id": "a", "strategy": "A", "mode": "paper"}],
        }), encoding="utf-8")
        self.news = str(root / "data" / "news" / "news_log.jsonl")
        self.out = root / "data" / "scorecards" / "news_outcome"

    def score(self, when, session, direction="bullish", conf=0.5, net=0.5, title="t"):
        rec = rss_news_log.build_record(
            {"title": title, "source": "example.com", "link": "https://example.com/x"},
            {"direction": direction, "confidence": conf},
            scored_at=_t(when), session=f"{session}|NIGHT", run_net=net, session_net=net)
        assert rss_news_log.append(self.news, [rec])
        return rec

    def bars(self, first, last, start, end, bot="a"):
        """Every minute from ``first`` to ``last``: opens at ``start``, closes at ``end``."""
        log = CsvLogger(str(self.live), "TMF00", bot)
        t, stop = datetime.fromisoformat(first), datetime.fromisoformat(last)
        price = start
        while t <= stop:
            close = end if t == stop else start
            log.log_bar(Bar("TMF00", t, price, max(price, close), min(price, close), close, 1, 60))
            t += timedelta(minutes=1)
        log.close()

    def day(self, day, start, end, **kw):
        self.bars(f"{day} 08:45", f"{day} 13:44", start, end, **kw)

    def cli(self, *extra, month="2026-12"):
        import run_bot_cli
        argv = ["news-outcome", "--config", str(self.config), "--news-log", self.news, *extra]
        return run_bot_cli.main(argv + (["--month", month] if month else []))

    def report(self, month="2026-12", *extra):
        assert self.cli(*extra, month=month) == 0
        return json.loads((self.out / f"{month}.json").read_text(encoding="utf-8"))


@pytest.fixture
def inst(tmp_path):
    return Install(tmp_path)


def _counts(matched=0, not_matched=0, neutral=0, not_checked=0):
    return {"matched": matched, "not_matched": not_matched,
            "neutral": neutral, "not_checked": not_checked}


def _fixture(inst):
    # Mon night -> Tue +100: two bullish match, one bearish misses.
    inst.score(f"{MON} 16:00", MON, "bullish", 0.6, 0.5)
    inst.score(f"{MON} 16:00", MON, "bearish", 0.4, 0.5)
    inst.score(f"{MON} 20:00", MON, "bullish", 0.7, 1.0)
    inst.score(f"{MON} 20:00", MON, "neutral", 0.2, 1.0)
    inst.day(TUE, 40000, 40100)
    # Tue night -> Wed -50: bearish matches, bullish misses.
    inst.score(f"{TUE} 21:00", TUE, "bearish", 0.8, -0.5)
    inst.score(f"{TUE} 22:00", TUE, "bullish", 0.3, -0.2)
    inst.day(WED, 40200, 40150)
    # Wed night -> Thu flat: a zero move is not matched.
    inst.score(f"{WED} 21:00", WED, "bullish", 0.5, 0.5)
    inst.day(THU, 40150, 40150)


# ── acceptance ───────────────────────────────────────────────────────────

def test_counts_match_the_hand_computed_fixture(inst):
    _fixture(inst)
    doc = inst.report()
    total = doc["summary"]["articles"]
    assert total["counts"] == _counts(matched=3, not_matched=3, neutral=1)
    assert [s["counts"] for s in doc["sessions"]] == [
        _counts(matched=2, not_matched=1, neutral=1),
        _counts(matched=1, not_matched=1),
        _counts(not_matched=1)]
    assert doc["summary"]["session_net"]["counts"] == _counts(matched=2, not_matched=1)

    first = doc["sessions"][0]
    assert (first["session"], first["day_session"]) == (f"{MON}|NIGHT", f"{TUE}|DAY")
    assert first["articles"][1] == {
        "scored_at": f"{MON}T16:00:00+08:00", "title": "t", "direction": "bearish",
        "score": -0.4, "start_price": 40000, "end_price": 40100, "move": 100,
        "adjusted_move": -100, "outcome": "not_matched", "reason": ""}
    assert doc["sessions"][1]["articles"][0]["adjusted_move"] == 50


def test_bullish_bearish_and_neutral_are_kept_apart(inst):
    _fixture(inst)
    doc = inst.report()
    total = doc["summary"]["articles"]
    assert total["day_sessions"] == 3
    assert total["bullish"] == {"matched": 2, "not_matched": 2, "not_checked": 0, "day_sessions": 3}
    assert total["bearish"] == {"matched": 1, "not_matched": 1, "not_checked": 0, "day_sessions": 2}
    assert total["neutral"] == {"neutral": 1, "not_checked": 0}
    net = doc["summary"]["session_net"]
    assert net["bullish"] == {"matched": 1, "not_matched": 1, "not_checked": 0, "day_sessions": 2}
    assert net["bearish"] == {"matched": 1, "not_matched": 0, "not_checked": 0, "day_sessions": 1}
    neutral = doc["sessions"][0]["articles"][3]
    assert (neutral["outcome"], neutral["adjusted_move"], neutral["move"]) == ("neutral", None, 100)


def test_zero_session_net_is_neutral(inst):
    inst.score(f"{MON} 16:00", MON, net=0.0)
    inst.day(TUE, 100, 110)
    assert inst.report()["sessions"][0]["session_net"]["outcome"] == "neutral"


# ── which day ────────────────────────────────────────────────────────────

@pytest.mark.parametrize("night, closed, day", [
    (FRI, "2026-12-19", MON),                   # Friday night -> Monday
    ("2026-12-31", "2027-01-01", "2027-01-04"),  # New Year's Day, then a weekend
    (THU, "2026-12-25", "2026-12-28"),          # Constitution Day
    ("2026-02-11", "2026-02-12", "2026-02-23"),  # Lunar New Year closure
])
def test_next_day_session_skips_weekends_and_holidays(inst, night, closed, day):
    inst.score(f"{night} 20:00", night)
    inst.day(closed, 500, 400)      # stray bars on the closed date are ignored
    inst.day(day, 100, 130)
    (s,) = inst.report(night[:7])["sessions"]
    assert s["day_session"] == f"{day}|DAY"
    assert (s["move"], s["articles"][0]["outcome"]) == (30, "matched")


@pytest.mark.parametrize("span, reason", [
    (None, "bars_missing"),
    (("08:45", "11:00"), "bars_incomplete"),
    (("10:00", "13:44"), "bars_incomplete"),
    (("08:45", "13:43"), "bars_incomplete"),
])
def test_missing_or_incomplete_day_is_not_checked_and_never_skipped(inst, span, reason):
    inst.score(f"{MON} 20:00", MON)
    if span:
        inst.bars(f"{TUE} {span[0]}", f"{TUE} {span[1]}", 100, 200)
    inst.day(WED, 100, 200)
    doc = inst.report()
    (s,) = doc["sessions"]
    assert s["day_session"] == f"{TUE}|DAY"
    for row in (s["articles"][0], s["session_net"]):
        assert (row["outcome"], row["reason"], row["move"]) == ("not_checked", reason, None)
    assert doc["summary"]["articles"]["counts"] == _counts(not_checked=1)
    assert doc["summary"]["articles"]["day_sessions"] == 0


def test_settlement_day_is_complete_at_its_1330_close(inst):
    inst.score("2026-12-15 20:00", "2026-12-15")
    inst.bars("2026-12-16 08:45", "2026-12-16 13:29", 100, 90)
    (s,) = inst.report()["sessions"]
    assert (s["bars_status"], s["move"]) == ("complete", -10)


def test_bars_of_one_symbol_are_merged_across_bots(inst):
    inst.score(f"{MON} 20:00", MON)
    inst.bars(f"{TUE} 08:45", f"{TUE} 10:00", 100, 100, bot="a")
    inst.bars(f"{TUE} 10:01", f"{TUE} 13:44", 100, 120, bot="b")
    assert inst.report()["sessions"][0]["move"] == 20
    only_a = inst.report("2026-12", "--bars-dir", str(inst.live / "TMF00_a"))
    assert only_a["sessions"][0]["bars_status"] == "incomplete"


def test_a_key_on_a_closed_day_is_not_checked(inst):
    """Before #388 W3 keyed weekend runs to Saturday and Sunday."""
    inst.score("2026-12-19 10:00", "2026-12-19")
    inst.day(MON, 100, 200)
    (s,) = inst.report()["sessions"]
    assert s["day_session"] is None
    assert s["articles"][0]["reason"] == s["session_net"]["reason"] == "no_night_session"


# ── the 04:58 cutoff ─────────────────────────────────────────────────────

def test_cutoff_is_when_classification_becomes_due():
    cutoff = no.classification_time(no.target_night(f"{MON}|NIGHT"))
    assert cutoff == _t(f"{TUE} 04:58")
    assert classification_due(cutoff, "").key == f"{MON}|NIGHT"
    assert classification_due(cutoff - timedelta(seconds=1), "") is None


def test_article_scored_after_0458_is_not_checked(inst):
    inst.score(f"{TUE} 04:58:00", MON)
    inst.score(f"{TUE} 04:58:01", MON)
    inst.score(f"{TUE} 04:59:00", MON, "neutral")
    inst.day(TUE, 100, 200)
    (s,) = inst.report()["sessions"]
    assert [(r["outcome"], r["reason"]) for r in s["articles"]] == [
        ("matched", ""), ("not_checked", "after_classification"),
        ("not_checked", "after_classification")]


def test_last_session_net_at_or_before_0458_is_used(inst):
    inst.score(f"{MON} 16:00", MON, net=0.4)
    inst.score(f"{TUE} 04:58", MON, "bearish", net=-1.2)
    inst.score(f"{TUE} 02:00", MON, net=0.9)        # logged out of order
    inst.score(f"{TUE} 04:59", MON, net=2.0)        # too late
    inst.day(TUE, 200, 100)
    (s,) = inst.report()["sessions"]
    net = s["session_net"]
    assert (net["value"], net["scored_at"], net["direction"], net["outcome"]) == (
        -1.2, f"{TUE}T04:58:00+08:00", "bearish", "matched")


def test_only_late_scores_leave_no_session_net(inst):
    inst.score(f"{TUE} 04:59", MON)
    inst.day(TUE, 100, 200)
    net = inst.report()["sessions"][0]["session_net"]
    assert (net["outcome"], net["reason"], net["value"]) == ("not_checked", "no_session_net", None)


def test_a_session_across_two_monthly_logs_stays_whole(inst):
    inst.score("2026-11-30 20:00", "2026-11-30", net=0.5)
    inst.score("2026-12-01 02:00", "2026-11-30", "bearish", net=-0.3)
    inst.day("2026-12-01", 200, 100)
    assert len(rss_news_log.log_files(inst.news)) == 2
    assert inst.cli(month="") == 0
    assert [p.name for p in inst.out.iterdir()] == ["2026-11.json"]
    (s,) = json.loads((inst.out / "2026-11.json").read_text(encoding="utf-8"))["sessions"]
    assert len(s["articles"]) == 2 and s["session_net"]["value"] == -0.3


def test_three_days_through_the_real_scorer(inst):
    """One scorer state across three nights; a later net does not move an earlier result."""
    sys.path.insert(0, str(REPO / "scripts" / "news_bridge"))
    try:
        import rss_scorer
    finally:
        sys.path.pop(0)
    cfg = {"feeds": ["https://example.com/rss"], "interval_minutes": 30,
           "state_file": str(inst.root / "data" / "state.json"), "news_log_path": inst.news,
           "gemini_api_key": "fake", "discord_webhook_url": "", "discord_mode": "off",
           "shadow_score": False, "pipeline_v2": "off"}
    state = {"seen_guids": []}

    def run(when, direction):
        nonlocal state
        art = {"guid": when, "title": f"story {when} {direction} unique{len(state['seen_guids'])}",
               "summary": "s", "source": "S", "link": "", "published_dt": _t(when)}
        scored = [{"article": art, "score": {"direction": direction, "confidence": 0.5}}]
        with mock.patch.object(rss_scorer, "fetch_all_feeds", return_value=[art]), \
                mock.patch.object(rss_scorer, "dedup_stories", return_value=([art], [])), \
                mock.patch.object(rss_scorer, "score_articles",
                                  return_value=(scored, [when], None)):
            state = rss_scorer.check_once(cfg, state, str(inst.root / "vote.json"), now=_t(when))
        return state["session_net"]

    inst.day(TUE, 100, 200)
    inst.day(WED, 200, 100)
    inst.day(THU, 100, 200)
    run(f"{MON} 16:00", "bullish")
    mon = run(f"{TUE} 01:00", "bullish")
    run(f"{TUE} 16:00", "bearish")
    tue = run(f"{WED} 01:00", "bearish")
    run(f"{WED} 16:00", "bearish")
    before = inst.report()["sessions"]
    run(f"{THU} 01:00", "bullish")
    wed = run(f"{THU} 01:30", "bullish")
    after = inst.report()["sessions"]
    assert after[:2] == before[:2]
    assert [s["session_net"]["value"] for s in after] == [mon, tue, wed]
    assert [s["session_net"]["outcome"] for s in after] == ["matched"] * 3


# ── bar stamps ───────────────────────────────────────────────────────────

def test_recorded_bars_are_open_stamped(inst):
    """A tick at 08:45:30 is recorded as the 08:45 bar; 13:44:59 as the last."""
    builder, log = BarBuilder("TMF00", 60), CsvLogger(str(inst.live), "TMF00", "a")
    for when, price in ((f"{TUE} 08:45:30", 100), (f"{TUE} 08:45:50", 105),
                        (f"{TUE} 13:44:10", 150), (f"{TUE} 13:44:59", 160),
                        (f"{TUE} 15:00:01", 999)):
        bar = builder.on_tick(Tick("TMF00", datetime.fromisoformat(when), price, 1))
        if bar:
            log.log_bar(bar)
    log.close()
    lines = (inst.live / "TMF00_a" / "bars_1m_20261222.csv").read_text().splitlines()
    assert [ln.split(",")[0] for ln in lines[1:]] == ["2026/12/22 08:45", "2026/12/22 13:44"]

    inst.score(f"{MON} 20:00", MON)
    doc = inst.report()
    (s,) = doc["sessions"]
    assert doc["bar_stamp"] == "open"
    assert (s["first_bar"], s["last_bar"]) == (f"{TUE}T08:45:00+08:00", f"{TUE}T13:44:00+08:00")
    assert (s["start_price"], s["end_price"]) == (100, 160)


def test_recorded_fixture_follows_the_open_stamp():
    """Real recorded bars: the night ends on 04:59 and the day starts on 08:45."""
    bars = no.RecordedBars([str(RECORDED)])
    night = no.target_night("2026-03-24|NIGHT")
    window = no.measure(bars, night, night.close_dt)
    assert window.status == "complete"
    assert window.bars[-1] == no.Bar(_t("2026-03-25 04:59"), 33459, 33459)
    day = no.next_day_session(night)
    window = no.measure(bars, day, day.close_dt)
    assert window.bars[0] == no.Bar(_t("2026-03-25 08:45"), 33786, 33832)
    assert window.status == "incomplete"        # the recording stops at 09:55


def test_module_quotes_the_stamp_convention():
    assert "dt: datetime        # bar open time" in (
        REPO / "src" / "market_data" / "models.py").read_text(encoding="utf-8")
    quote = "a 60s bar starting at 09:00:00 covers ticks from 09:00:00.000 up to " \
            "(but not including) 09:01:00.000"
    assert quote in " ".join(BarBuilder.__doc__.split())
    assert quote in " ".join(no.__doc__.split())


# ── secondary diagnostic ─────────────────────────────────────────────────

def test_target_night_uses_the_last_fully_closed_bar(inst):
    log = CsvLogger(str(inst.live), "TMF00", "a")
    t, price = datetime.fromisoformat(f"{MON} 15:00"), 1000
    while t < datetime.fromisoformat(f"{TUE} 05:00"):
        log.log_bar(Bar("TMF00", t, price, price, price, price, 1, 60))
        t, price = t + timedelta(minutes=1), price + 1
    log.close()
    inst.score(f"{MON} 15:10:30", MON)      # 15:10 is still open -> 15:09
    inst.score(f"{MON} 15:20:00", MON)      # 15:19 has just closed
    inst.day(TUE, 5000, 4000)
    doc = inst.report()
    rows = doc["target_night"]["sessions"][0]["articles"]
    assert [r["start_bar"] for r in rows] == [f"{MON}T15:09:00+08:00", f"{MON}T15:19:00+08:00"]
    assert [(r["start_price"], r["end_price"], r["move"]) for r in rows] == [
        (1009, 1839, 830), (1019, 1839, 820)]
    # The two horizons disagree here and stay apart.
    assert doc["target_night"]["summary"]["articles"]["counts"] == _counts(matched=2)
    assert doc["summary"]["articles"]["counts"] == _counts(not_matched=2)


def test_target_night_without_an_earlier_bar_is_not_checked(inst):
    inst.score(f"{MON} 10:00", MON)
    inst.bars(f"{MON} 15:00", f"{TUE} 04:59", 100, 200)
    row = inst.report()["target_night"]["sessions"][0]["articles"][0]
    assert (row["outcome"], row["reason"]) == ("not_checked", "no_start_bar")


# ── no clock, no side effects ────────────────────────────────────────────

@contextlib.contextmanager
def _frozen(when):
    class Frozen(datetime):
        @classmethod
        def now(cls, tz=None):
            return when.astimezone(tz) if tz else when.replace(tzinfo=None)

    with contextlib.ExitStack() as stack:
        if time_machine is not None:
            stack.enter_context(time_machine.travel(when, tick=False))
        for mod in ("src.scorecard.news_outcome", "src.scorecard.generate",
                    "src.scorecard.build", "src.regime.switch_logic", "src.live.live_runner"):
            stack.enter_context(mock.patch(f"{mod}.datetime", Frozen))
        yield


def test_output_does_not_depend_on_the_wall_clock(inst):
    _fixture(inst)
    inst.score("2026-12-31 10:00", "2026-12-31")
    inst.day("2027-01-04", 100, 150)
    out = inst.out / "2026-12.json"
    seen = set()
    for when in ("2026-12-31 14:59", "2026-12-31 15:01", "2026-12-31 06:30",
                 "2026-12-22 10:00", "2027-06-05 12:00"):
        out.unlink(missing_ok=True)
        with _frozen(_t(when)):
            assert inst.cli() == 0
        seen.add(out.read_bytes())
    assert len(seen) == 1


def _tree(root: Path) -> dict:
    return {p.relative_to(root).as_posix():
            (hashlib.sha256(p.read_bytes()).hexdigest(), p.stat().st_mtime_ns)
            for p in root.rglob("*") if p.is_file()}


def test_only_its_own_file_is_written(inst, monkeypatch):
    _fixture(inst)
    data = inst.root / "data"
    (data / "portfolio_state").mkdir()
    (data / "scorecards").mkdir()
    for path in (inst.root / "settings.yaml", data / "regime_vote_w3.json",
                 data / "rss_scorer_state.json", data / "portfolio_state" / "net_orders.jsonl",
                 data / "portfolio_state" / "portfolio_state.json",
                 data / "scorecards" / f"{TUE}.json", inst.live / "TMF00_a" / ".lock",
                 inst.live / "TMF00_a" / "session.json"):
        path.write_text("{}", encoding="utf-8")
    before = _tree(inst.root)

    def no_network(*_a, **_k):
        raise AssertionError("network used")
    monkeypatch.setattr(socket.socket, "connect", no_network)
    monkeypatch.setattr(socket, "getaddrinfo", no_network)
    inst.report()
    after = _tree(inst.root)
    assert set(after) - set(before) == {"data/scorecards/news_outcome/2026-12.json"}
    assert {k: after[k] for k in before} == before


def test_output_carries_no_paths_links_or_ids(inst):
    inst.score(f"{MON} 20:00", MON, title="leak A123456789")
    inst.day(TUE, 100, 200)
    inst.report()
    text = (inst.out / "2026-12.json").read_text(encoding="utf-8")
    for bad in (str(inst.root), "example.com", "A123456789"):
        assert bad not in text


def test_report_touches_no_prompt_threshold_or_live_path():
    """The report neither imports the scorer nor is imported by any live path."""
    source = (REPO / "src" / "scorecard" / "news_outcome.py").read_text(encoding="utf-8")
    tree = ast.parse(source)
    names = {n.id for n in ast.walk(tree) if isinstance(n, ast.Name)}
    names |= {n.attr for n in ast.walk(tree) if isinstance(n, ast.Attribute)}
    assert not {n for n in names if "threshold" in n.lower() or "prompt" in n.lower()}
    assert not names & {"now", "today", "utcnow", "write_regime_vote"}
    users = [p.relative_to(REPO).as_posix()
             for d in ("src", "scripts") for p in (REPO / d).rglob("*.py")
             if "news_outcome" in p.read_text(encoding="utf-8", errors="replace")]
    users += [p.name for p in REPO.glob("run_*.py")
              if "news_outcome" in p.read_text(encoding="utf-8")]
    assert set(users) <= {"src/scorecard/news_outcome.py", "src/live/headless.py",
                          "scripts/dashboard/loops.py", "run_bot_cli.py"}


# ── inputs, errors, packaging ────────────────────────────────────────────

def test_history_layout_matches_the_writer(tmp_path):
    for name in ("news_log.jsonl", "news_log_202612.jsonl", "news_log_202611.jsonl",
                 "news_log_2026.jsonl", "other_202611.jsonl", "news_log_202610.jsonl.bak"):
        (tmp_path / name).write_text("", encoding="utf-8")
    base = str(tmp_path / "news_log.jsonl")
    assert no.news_log_files(base) == rss_news_log.log_files(base)
    assert len(no.news_log_files(base)) == 3


def test_unreadable_lines_are_skipped(inst, capsys):
    inst.score(f"{MON} 20:00", MON)
    with open(rss_news_log.month_path(inst.news, "202612"), "a", encoding="utf-8") as f:
        f.write('[]\n{"scored_at": "x", "session": "2026-12-21|NIGHT"}\n{"scored_at"')
    inst.day(TUE, 100, 200)
    assert inst.report()["summary"]["articles"]["counts"] == _counts(matched=1)
    assert "skipped 3" in capsys.readouterr().out


def test_failures_exit_1_and_write_nothing(inst, monkeypatch, capsys):
    assert inst.cli() == 1                      # no history
    inst.score(f"{MON} 20:00", MON)
    assert inst.cli() == 1                      # no bars
    inst.day(TUE, 100, 200)
    assert inst.cli(month="December") == 1
    monkeypatch.setattr(no, "holiday_calendar_degraded", lambda _when: True)
    assert inst.cli() == 1
    assert "holiday calendar unavailable" in capsys.readouterr().out
    assert not inst.out.exists()


def test_command_is_routed_offline_in_the_exe():
    from src import paths
    import runtime_hook_comtypes as hook
    argv = ["tai_backtest.exe", "news-outcome", "--config", "p.yaml", "--news-log", "n.jsonl"]
    assert paths.dispatch_entry(argv) == ("cli", argv[1:])
    assert paths.skips_gui_and_com(argv)
    assert not hook.should_install_comtypes(argv)
    assert "'src.scorecard.news_outcome'" in (REPO / "tai_backtest.spec").read_text(encoding="utf-8")


def test_cli_process_loads_no_com_tk_or_scripts(inst):
    inst.score(f"{MON} 20:00", MON)
    inst.day(TUE, 100, 200)
    code = (f"import sys; sys.path.insert(0, {str(REPO)!r}); import run_bot_cli\n"
            f"rc = run_bot_cli.main(['news-outcome', '--config', {str(inst.config)!r},"
            f" '--news-log', {inst.news!r}])\n"
            "bad = [m for m in sys.modules if m.split('.')[0] in ('comtypes', 'tkinter', 'scripts')]\n"
            "assert rc == 0 and not bad, (rc, bad)\n")
    proc = subprocess.run([sys.executable, "-c", code], cwd=str(inst.root), capture_output=True,
                          text=True, encoding="utf-8", timeout=60,
                          env=dict(os.environ, PYTHONUTF8="1"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
