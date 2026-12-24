"""市場脈動 (GET /api/news/pulse): what the W3 Discord embed used to say,
plus votes, events and the drivers of tonight's net.

The drivers must reproduce the scorer's own arithmetic (per-article ±0.5
clip, one EMA decay per scoring run) — a page that disagrees with the
number that fires the vote is worse than no page.
"""
from __future__ import annotations

import json
import math
import threading
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from scripts.dashboard import news_feed, news_pulse, server
from scripts.news_bridge import rss_scorer

TPE = timezone(timedelta(hours=8))
NOW = datetime(2026, 8, 4, 21, 0, tzinfo=TPE)          # Tue night session
SESSION = "2026-08-04|NIGHT"


def _row(title, score, scored_at, *, session=SESSION, run_net=0.0, session_net=0.0):
    direction = "bullish" if score > 0 else "bearish" if score < 0 else "neutral"
    return {"v": 1, "scored_at": scored_at, "published_at": scored_at, "session": session,
            "source": "Wire", "title": title, "link": "https://news.example/x",
            "summary": "s", "direction": direction, "confidence": abs(score),
            "score": score, "reason": f"why {title}", "run_net": run_net,
            "session_net": session_net}


def _write(path, rows):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows), encoding="utf-8")


def _reader(path):
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
        return data if isinstance(data, dict) else None
    except (OSError, ValueError):
        return None


def _items(tmp_path, rows):
    log = tmp_path / "news" / "news_log.jsonl"
    _write(log, rows)
    return news_feed.read_items(str(log)), str(log)


RUN1 = "2026-08-04T20:00:00+08:00"
RUN2 = "2026-08-04T20:30:00+08:00"


def test_drivers_match_the_scorers_ema(tmp_path):
    """Replay the scorer's own formula: net = prev*decay + Σclip(score)."""
    run1 = [0.9, -0.3]              # clipped 0.5, -0.3 → run net 0.2
    run2 = [-0.8]                   # clipped -0.5
    items, _ = _items(tmp_path, [_row(f"r1-{i}", s, RUN1) for i, s in enumerate(run1)]
                      + [_row("r2-0", run2[0], RUN2)])
    decay = rss_scorer.EMA_DECAY
    expected_net = (0.5 - 0.3) * decay + (-0.5)
    drivers = news_pulse.build_drivers(items, SESSION, decay)
    assert math.isclose(drivers["total"], expected_net, abs_tol=0.002)
    assert drivers["runs"] == 2
    assert [d["title"] for d in drivers["down"]] == ["r2-0", "r1-1"]
    assert drivers["up"][0]["title"] == "r1-0"
    assert math.isclose(drivers["up"][0]["contribution"], 0.5 * decay, abs_tol=0.001)
    assert drivers["up"][0]["reason"] == "why r1-0"
    assert drivers["rest_count"] == 0 and drivers["rest"] == 0


def test_drivers_ignore_other_sessions_and_neutral(tmp_path):
    items, _ = _items(tmp_path, [
        _row("other", 0.9, RUN1, session="2026-08-03|NIGHT"),
        _row("flat", 0.0, RUN2),
    ])
    d = news_pulse.build_drivers(items, SESSION, 0.84)
    assert d["up"] == [] and d["down"] == [] and d["total"] == 0


def test_drivers_v2_live_uses_weighted_score_and_v1_ignores_shadow_v2(tmp_path):
    """v2 live drivers reflect tier_weight * breadth_multiplier (weighted_score),
    not raw materiality/5.0; v1 mode still clips r['score'] even if shadow v2 is present."""
    row = _row("TSMC raises 2026 CapEx", 1.0, RUN1, run_net=0.425, session_net=0.425)
    row["v2"] = {"weighted_score": 0.425, "materiality": 5, "source_tier": 2, "passed": True}
    items, log = _items(tmp_path, [row])
    assert items[0]["weighted_score"] == pytest.approx(0.425)

    # v2 live (clip_scores=False) uses weighted_score (0.425, not 1.0)
    v2_drivers = news_pulse.build_drivers(items, SESSION, 0.966, clip_scores=False)
    assert v2_drivers["up"][0]["contribution"] == pytest.approx(0.425)
    assert v2_drivers["total"] == pytest.approx(0.425)

    # v1 live (clip_scores=True) keeps ±0.5 clip even when a shadow v2 block is attached
    v1_drivers = news_pulse.build_drivers(items, SESSION, rss_scorer.EMA_DECAY, clip_scores=True)
    assert v1_drivers["up"][0]["contribution"] == pytest.approx(0.5)

    # End-to-end through news_pulse.pulse() when pipeline_v2_mode == "live"
    bridge = _bridge(tmp_path)
    (bridge / "rss_scorer_state.json").write_text(json.dumps({
        "session_key": SESSION, "session_net": 0.425, "session_peak": 0.425,
        "recent_runs": [0.425], "last_check": NOW.isoformat(timespec="seconds"),
        "error_streak": 0, "pipeline_v2_mode": "live",
    }), encoding="utf-8")
    out = news_pulse.pulse(NOW, log, _paths(bridge, log), _reader)
    assert out["drivers"]["total"] == pytest.approx(0.425)
    assert out["drivers"]["up"][0]["contribution"] == pytest.approx(0.425)


def test_w3_state_failing_eroding_and_threshold():
    st = news_pulse.w3_state({
        "session_key": SESSION, "session_net": 1.1, "session_peak": 2.9,
        "recent_runs": [0.4, -0.9, -0.2], "last_check": "2026-08-04T20:30:00+08:00",
        "error_streak": 2, "last_error": "HTTP 404: model not found",
        "last_fetched": 30, "last_new": 3, "last_articles_scored": 0, "last_skipped": 0,
    }, NOW, SESSION, 1.5)
    assert st["current"] and st["session_net"] == 1.1
    assert st["eroding"]                                   # 2.9 → 1.1 dropped > 1.5
    assert st["to_threshold"] == 0.4 and st["direction"] == ""
    assert st["momentum"] == -0.7
    assert st["failing"] and st["error_streak"] == 2
    assert st["last_error"] == "HTTP 404: model not found"
    assert st["last_fetched"] == 30 and st["last_scored"] == 0


def test_w3_state_timestamps_keep_their_offset():
    """The page ages these with Date.parse: an offset-less ISO string would be
    read in the VIEWER's timezone (wrong anywhere outside Asia/Taipei)."""
    st = news_pulse.w3_state({"session_key": SESSION, "last_check": "2026-08-04T20:30:00+08:00",
                              "error_streak": 1, "last_error": "x",
                              "last_error_at": "2026-08-04T20:30:00+08:00",
                              "last_success_at": "2026-08-04T19:00:00+08:00"}, NOW, SESSION, 1.5)
    assert st["last_check"] == "2026-08-04T20:30:00+08:00"
    assert st["last_error_at"].endswith("+08:00") and st["last_success_at"].endswith("+08:00")


def test_clip_and_erosion_come_from_the_scorer(monkeypatch):
    monkeypatch.setattr(rss_scorer, "ARTICLE_CLIP", 0.4)
    assert news_pulse.clip(0.9) == 0.4 and news_pulse.clip(-0.9) == -0.4
    out = news_pulse.pulse(NOW, None, None, _reader)
    assert out["article_clip"] == 0.4
    st = news_pulse.w3_state({"session_key": SESSION, "session_net": 1.2, "session_peak": 2.0},
                             NOW, SESSION, 1.5, erosion=0.5)
    assert st["eroding"]                       # 2.0 → 1.2 is past a 0.5 erosion rule


def test_read_items_reparses_when_the_log_changes(tmp_path):
    log = tmp_path / "news" / "news_log.jsonl"
    _write(log, [_row("a", 0.5, RUN1)])
    assert [r["title"] for r in news_feed.read_items(str(log))] == ["a"]
    _write(log, [_row("a", 0.5, RUN1), _row("b", -0.5, RUN2)])
    assert sorted(r["title"] for r in news_feed.read_items(str(log))) == ["a", "b"]


def test_w3_state_from_an_earlier_session_reads_as_zero_tonight():
    st = news_pulse.w3_state({"session_key": "2026-08-03|NIGHT", "session_net": -2.0,
                              "session_peak": -2.5, "recent_runs": [-1.0]},
                             NOW, SESSION, 1.5)
    assert not st["current"]
    assert st["session_net"] == 0 and st["recent_runs"] == [] and not st["eroding"]
    assert not st["failing"] and st["last_error"] == ""


def test_w3_state_missing_file():
    assert news_pulse.w3_state(None, NOW, SESSION, 1.5) == {"known": False}


def test_w3_state_partial_is_only_the_current_session():
    row = {"title": "限空令", "direction": "BULLISH", "materiality": 5, "tier": 2,
           "outlets": 1, "weight": 0.425, "full": 0.85}
    st = news_pulse.w3_state({"session_key": SESSION, "v2_partial": [row, "nope"]}, NOW, SESSION, 1.5)
    assert st["partial"] == [row]
    old = news_pulse.w3_state(
        {"session_key": "2026-08-03|NIGHT", "v2_partial": [row]}, NOW, SESSION, 1.5)
    assert old["partial"] == []


def _bridge(tmp_path):
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    (bridge / "rss_scorer_state.json").write_text(json.dumps({
        "session_key": SESSION, "session_net": -1.7, "session_peak": -1.9,
        "recent_runs": [-0.6], "last_check": NOW.isoformat(timespec="seconds"),
        "error_streak": 0}), encoding="utf-8")
    (bridge / "regime_vote_w3.json").write_text(json.dumps({
        "version": 1, "direction": "trending-down", "source": "W3",
        "expires_after_session": SESSION}), encoding="utf-8")
    (bridge / "events.json").write_text(json.dumps({
        "version": 1, "updated_at": NOW.isoformat(), "events": [
            {"date": "2026-08-01", "name": "past", "severity": "high", "sessions": ["NIGHT"]},
            {"date": "2026-08-12", "name": "CPI", "severity": "high", "sessions": ["NIGHT"]},
            {"date": "2026-08-05", "name": "FOMC minutes", "severity": "medium",
             "sessions": ["NIGHT"]},
        ]}), encoding="utf-8")
    return bridge


def _paths(bridge, log):
    return {"regime_vote_path": str(bridge / "regime_vote.json"),
            "signal_path": str(bridge / "signal.json"),
            "rss_state_file": str(bridge / "rss_scorer_state.json"),
            "rss_news_log": log, "events_path": str(bridge / "events.json")}


def test_pulse_payload(tmp_path):
    bridge = _bridge(tmp_path)
    _, log = _items(tmp_path, [_row("a", -0.9, RUN1)])
    out = news_pulse.pulse(NOW, log, _paths(bridge, log), _reader)
    assert out["available"] and out["threshold"] == rss_scorer.SESSION_VOTE_THRESHOLD
    assert out["session"] == SESSION and out["vote_hold"] is False
    assert out["w3"]["session_net"] == -1.7 and out["w3"]["direction"] == "trending-down"
    w3 = next(v for v in out["votes"] if v["source"] == "W3")
    assert w3["vote"] == "trending-down"
    assert {v["source"] for v in out["votes"]} == {"W2", "W3", "W4"}
    assert [e["name"] for e in out["events"]["items"]] == ["FOMC minutes", "CPI"]
    assert "runs" not in out and out["drivers"]["down"][0]["title"] == "a"
    assert str(bridge) not in json.dumps(out)              # paths never reach a client


def test_pulse_without_settings_or_log():
    out = news_pulse.pulse(NOW, None, None, _reader)
    assert out["available"] is False
    assert out["w3"] == {"known": False} and out["votes"] == []
    assert out["events"] == {"configured": False, "items": [], "error": ""}


@pytest.mark.parametrize("now, session", [
    (datetime(2026, 8, 8, 10, 0, tzinfo=TPE), "2026-08-10|NIGHT"),    # Saturday
    (datetime(2026, 1, 1, 10, 0, tzinfo=TPE), "2026-01-02|NIGHT"),    # TAIFEX holiday
])
def test_pulse_vote_hold_flag(now, session):
    out = news_pulse.pulse(now, None, None, _reader)
    assert out["vote_hold"] is True and out["session"] == session


@pytest.fixture
def pulse_server(tmp_path, monkeypatch):
    bridge = _bridge(tmp_path)
    _, log = _items(tmp_path, [_row("a", -0.9, RUN1)])
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(tmp_path))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server.DashboardHandler, "news_log_path", log)
    monkeypatch.setattr(server.DashboardHandler, "news_paths", _paths(bridge, log))
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def test_pulse_endpoint(pulse_server):
    with urllib.request.urlopen(pulse_server + "/api/news/pulse", timeout=10) as r:
        assert r.status == 200
        assert r.headers.get("Content-Type").startswith("application/json")
        body = json.loads(r.read())
    assert body["threshold"] == rss_scorer.SESSION_VOTE_THRESHOLD
    assert {"w3", "votes", "events", "drivers"} <= set(body)


def test_pulse_flags_all_expired_events(tmp_path):
    bridge = _bridge(tmp_path)
    (bridge / "events.json").write_text(json.dumps({
        "version": 1, "updated_at": NOW.isoformat(), "events": [
            {"date": "2026-08-01", "name": "Old CPI", "severity": "high", "sessions": ["NIGHT"]},
        ]}), encoding="utf-8")
    out = news_pulse.pulse(NOW, None, _paths(bridge, ""), _reader)
    assert out["events"]["items"] == []
    assert "皆已過期" in out["events"]["error"]


# ── the news page: a running bridge that gets nothing is trouble ───────

def _status(source, **over):
    from src.news.vote_status import SourceStatus
    return SourceStatus(source=source, last_check="2026-08-04T20:58:00+08:00", **over)


def _pulse_votes(monkeypatch, statuses, raw=None, limits=None, lang="zh"):
    from src.news import vote_status
    report = vote_status.VoteStatusReport(tonight_key=SESSION, sources=statuses)
    monkeypatch.setattr(vote_status, "collect_vote_status", lambda *a, **k: report)
    monkeypatch.setattr(vote_status, "read_pending_votes", lambda *a, **k: raw or {})
    _, votes = news_pulse._votes(NOW, {"regime_vote_path": "x.json",
                                       "vote_age_limits_h": limits or {}}, _reader, lang)
    return {v["source"]: v for v in votes}


def test_votes_say_when_a_live_bridge_cannot_fetch(monkeypatch):
    got = _pulse_votes(monkeypatch, [
        _status("W3", fetch_failing=True, fetch_error_streak=6, error="DNS failure"),
        _status("W4", degraded=True, feeds_failed=2)])
    assert got["W3"]["stale"] is False and got["W3"]["failing"] is False
    assert got["W3"]["fetch_failing"] is True and got["W3"]["fetch_error_streak"] == 6
    assert got["W4"]["degraded"] is True and got["W4"]["feeds_failed"] == 2


@pytest.mark.parametrize("fired, admitted, counts", [
    ("2026-08-04T22:00:00+08:00", None, False),    # 6.97 h old at the 04:58 classify
    ("2026-08-05T02:00:00+08:00", None, True),
    ("2026-08-04T22:00:00+08:00", "2026-08-04T22:01:00+08:00", True),
])
def test_votes_say_when_the_classification_will_drop_one(monkeypatch, fired, admitted, counts):
    raw = {"W2": {"source": "W2", "direction": "trending-down", "fired_at": fired,
                  **({"admitted_at": admitted} if admitted else {})}}
    got = _pulse_votes(monkeypatch, [_status("W2", vote="trending-down")], raw, {"W2": 4.0}, "en")["W2"]
    assert got["will_count"] is counts and bool(got["why_not"]) is not counts
    assert counts or got["why_not"].startswith("Older than 4 h")


def _page_node(prog: str, arg):
    import os
    import shutil
    import subprocess
    import tempfile
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    fd, name = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prog)
        run = subprocess.run([node, name, json.dumps(arg)], capture_output=True, text=True,
                             encoding="utf-8", timeout=30)
    finally:
        os.remove(name)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_page_alerts_only_on_trouble_and_never_misses_it():
    from tests.test_dashboard_pnl_history import _method_body
    prog = (
        "function t(k, p) { return k + (p ? '(' + Object.values(p).join(',') + ')' : ''); }\n"
        "const W_LABEL = {}; function mapLabel(tab, k) { return k; }\n"
        "function ago(s) { return s + 's'; } function tpeShort(x) { return x; }\n"
        f"const App = {{ newsIssues(p) {{{_method_body('newsIssues')}}} }};\n"
        "const cases = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "console.log(JSON.stringify(cases.map(([p, fleet]) => {\n"
        "  App.fleet = fleet; return App.newsIssues(p).map((i) => i.what); })));\n")
    ok = [{"source": s, "known": True, "stale": False} for s in ("W2", "W3", "W4")]

    def votes(source, **over):
        return [dict(v, **(over if v["source"] == source else {})) for v in ok]
    held = {"bots": [{"active": True, "bot_name": "A", "regime": {"news_suppressed": True}}]}
    got = _page_node(prog, [
        [{"votes": ok}, None],
        [{"votes": ok, "w2": {"stale": True, "age_s": 10800}}, None],
        [{"votes": votes("W4", fetch_failing=True, fetch_error_streak=3)}, None],
        [{"votes": votes("W4", stale=True, last_check="08-01")}, None],
        [{"votes": votes("W3", fetch_failing=True, fetch_error_streak=6)}, None],
        [{"votes": votes("W3", stale=True, last_check="08-01")}, None],
        [{"votes": ok, "w3": {"failing": True, "error_streak": 2, "last_error": "404"}}, None],
        [{"votes": ok, "events": {"error": "missing"}}, None],
        [{"votes": ok}, held]])
    assert got[0] == []
    assert got[1] == ["nt.w2_quotes(10800s)"]
    assert got[2] == ["nt.fetch_fail(W4,3)"]
    assert got[3] == ["nt.stopped(W4,08-01)"]
    assert got[4] == ["nt.fetch_fail(W3,6)"]
    assert got[5] == ["pulse.w3_stale(08-01)"]
    assert got[6] == ["pulse.w3_fail_a(2,404)pulse.w3_fail_b(—)"]
    assert got[7] == ["nt.calendar"]
    assert got[8] == ["nt.held(A)"]


def test_sentiment_pane_follows_the_candles_and_one_spike_cannot_flatten_it():
    from tests.test_dashboard_pnl_history import _function_src
    prog = (
        _function_src("sentimentSteps") + "\n" + _function_src("sentimentCap") + "\n"
        "const [bars, runs] = JSON.parse(process.argv[process.argv.length - 1]);\n"
        "console.log(JSON.stringify({\n"
        "  steps: sentimentSteps(bars, runs, 'session_net', -1.58),\n"
        "  logged: sentimentSteps(bars, runs, 'session_net', null).map((x) => x.value ?? null),\n"
        "  quiet: sentimentCap([0.1, -0.2], 1.5),\n"
        "  spike: sentimentCap([...Array(99).fill(4), 400], 1.5) }));\n")
    bars = [{"time": 1800 * i} for i in (10, 11, 20)]           # a closed gap between 11 and 20
    runs = [{"t": 1800 * 10 + 1900, "session_net": 1.0}, {"t": 1800 * 15, "session_net": -2.23}]
    got = _page_node(prog, [bars, runs])
    assert [s["time"] for s in got["steps"]] == [b["time"] for b in bars]   # no slots of its own
    assert got["logged"] == [None, 1.0, -2.23]
    assert got["steps"][-1]["value"] == -1.58                    # the live net, not the last log line
    assert got["quiet"] == 3.0                                   # the vote band stays in view
    assert got["spike"] < 5


def test_w2_doubtful_close_has_a_short_label_and_stays_in_view():
    """Live 2026-12-24: the monitor's whole SUSPECT sentence became the row's
    label and pushed the page 183 px wide on a narrow window."""
    from scripts.dashboard import bridge_panels
    from tests.test_dashboard_pnl_history import _method_body
    reason = "SUSPECT prev close — last daily close is 2026-12-22 (1 trading day(s) missing before 2026-12-24)"
    assert bridge_panels._stale_label(reason) == "前收盤價存疑"
    assert bridge_panels._stale_label(reason, "en") == "Previous close in doubt"
    fold = _method_body("renderStrip")
    keep = fold[fold.index("const closed = all.filter("):fold.index("const open = ")]
    prog = ("const all = JSON.parse(process.argv[process.argv.length - 1]);\n" + keep +
            "\nconsole.log(JSON.stringify(closed.map((r) => r.id)));\n")
    rows = [{"id": "live", "fresh": True, "stale_reason": ""},
            {"id": "us_closed", "fresh": False, "stale_reason": "quote older than its allowance"},
            {"id": "old_period", "fresh": False, "stale_reason": "last bar is not in the current period"},
            {"id": "failed", "fresh": False, "stale_reason": "fetch_failed"},
            {"id": "suspect", "fresh": False, "stale_reason": reason}]
    assert _page_node(prog, rows) == ["us_closed", "old_period"]
