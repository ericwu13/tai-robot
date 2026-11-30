"""W3 on a night with no TAIFEX session (weekend, holiday): score, hold effects.

``w3_session_target`` keys every run to ``upcoming_night_session``. When the
calendar ``night_session_key`` names a closed day, the run scores and logs.
A hold blocks only the vote write and risk_off, forces ``v2_active_vote``
to "", and still withdraws. The net carries into the real night.
"""
from __future__ import annotations

import dataclasses
import json
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest import mock

import pytest

_BRIDGE_DIR = str(Path(__file__).resolve().parents[1] / "scripts" / "news_bridge")
if _BRIDGE_DIR not in sys.path:
    sys.path.insert(0, _BRIDGE_DIR)

import rss_scorer  # noqa: E402
import src.news.pipeline as news_pipeline  # noqa: E402
from src.news.pipeline import (  # noqa: E402
    GeminiEventClassifier, LexicalFallbackEmbedder, NewsSignalPipeline, SignalRouter,
    load_pipeline_config,
)
from src.news.pipeline.router import ema_decay_for  # noqa: E402
from src.news.regime_vote import read_regime_vote, write_regime_vote  # noqa: E402

_TPE = timezone(timedelta(hours=8))
_TUE = datetime(2026, 11, 24, 21, 30, tzinfo=_TPE)       # normal weekday night
_SAT = datetime(2026, 11, 28, 10, 0, tzinfo=_TPE)        # weekend
_HOLIDAY = datetime(2026, 1, 1, 10, 0, tzinfo=_TPE)      # Thu, TAIFEX closed
_MON_05 = datetime(2026, 11, 30, 5, 0, tzinfo=_TPE)
_MON_KEY = "2026-11-30|NIGHT"

_EVENT = json.dumps({
    "event_id": "x", "is_duplicate": False, "is_price_recap_only": False,
    "has_new_fact_delta": True, "category": "GOVERNANCE_REGULATORY",
    "entities": ["NVDA"], "direction": "BEARISH", "materiality": 5,
    "horizon": "MULTI_DAY", "source_tier": 1, "mention_count": 1,
    "summary_one_line": "SEC probe.",
})


def _cfg(tmp_path, **extra) -> dict:
    cfg = {
        "feeds": ["https://example.com/rss"], "interval_minutes": 30,
        "state_file": str(tmp_path / "state.json"),
        "news_log_path": str(tmp_path / "news" / "news_log.jsonl"),
        "gemini_api_key": "fake-key", "discord_webhook_url": "", "discord_mode": "off",
        "shadow_score": False, "signal_path": str(tmp_path / "signal.json"),
        "pipeline_v2": "live", "filter_config": "", "emit_risk_off": True,
        "embedding_provider": "lexical", "rss_model": "",
    }
    cfg.update(extra)
    return cfg


def _articles(now):
    t = "Exclusive-Nvidia's accounting is a focus of US SEC investigation"
    return [{"guid": f"g{i}-{now:%m%d%H}", "title": t, "summary": "s", "source": src,
             "link": f"https://{src.lower()}.com/nvda-{now:%m%d%H}", "published_dt": now}
            for i, src in enumerate(("Reuters", "Bloomberg"))]


_NEUTRAL = json.loads(_EVENT) | {"direction": "NEUTRAL", "materiality": 1}


def _pipe(event: str = _EVENT):
    p_cfg = load_pipeline_config()
    return NewsSignalPipeline(
        p_cfg, embedder=LexicalFallbackEmbedder(64),
        classifier=GeminiEventClassifier(p_cfg, api_key="fake", transport=lambda _p: event))


def _forcing_pipe():
    """Real pipeline whose routing is forced to a bearish vote + risk_off,
    so every outside effect the code could write is on the table."""
    pipe = _pipe()
    real_run = pipe.run

    def run(*a, **k):
        rep = real_run(*a, **k)
        rep.routing = dataclasses.replace(
            rep.routing, vote_direction="trending-down",
            risk_off_event=rep.routing.routed_signals[0])
        return rep
    pipe.run = run
    return pipe


def _live_state(key: str, net: float, vote: str = "") -> dict:
    return {"seen_guids": [], "session_key": key, "session_net": net,
            "session_peak": net, "v2_active_vote": vote, "pipeline_v2_mode": "live",
            "pipeline_v2_policy": SignalRouter.POLICY_VERSION}


def _run(tmp_path, now, state, cfg=None, articles=None, pipe=None):
    vote_base = str(tmp_path / "regime_vote.json")
    with mock.patch.object(rss_scorer, "fetch_all_feeds",
                           return_value=_articles(now) if articles is None else articles), \
         mock.patch.object(rss_scorer, "_build_v2_pipeline",
                           return_value=pipe or _forcing_pipe()), \
         mock.patch.object(news_pipeline, "write_risk_off_signal") as risk_off:
        state = rss_scorer.check_once(cfg or _cfg(tmp_path), state, vote_base, now=now)
    return state, risk_off, tmp_path / "regime_vote_w3.json"


# ── the rule ─────────────────────────────────────────────────────────────

@pytest.mark.parametrize("now, key", [
    (datetime(2026, 11, 27, 23, 0, tzinfo=_TPE), "2026-11-27|NIGHT"),   # Fri night
    (datetime(2026, 11, 28, 4, 59, tzinfo=_TPE), "2026-11-27|NIGHT"),   # Sat, Fri night open
    (datetime(2026, 11, 24, 2, 0, tzinfo=_TPE), "2026-11-23|NIGHT"),    # weekday 00-05
    (datetime(2026, 11, 24, 5, 0, tzinfo=_TPE), "2026-11-24|NIGHT"),    # weekday 05:00
    (datetime(2026, 11, 24, 15, 30, tzinfo=_TPE), "2026-11-24|NIGHT"),
    (datetime(2026, 12, 31, 10, 0, tzinfo=_TPE), "2026-12-31|NIGHT"),   # day before holiday
    (_MON_05, _MON_KEY),
])
def test_session_target_normal_runs_match_calendar_key(now, key):
    assert rss_scorer.night_session_key(now) == key
    assert rss_scorer.w3_session_target(now) == (key, "")


@pytest.mark.parametrize("now, key", [
    (datetime(2026, 11, 28, 5, 0, tzinfo=_TPE), _MON_KEY),
    (_SAT, _MON_KEY),
    (datetime(2026, 11, 29, 23, 0, tzinfo=_TPE), _MON_KEY),
    (datetime(2026, 11, 30, 4, 59, tzinfo=_TPE), _MON_KEY),
    (_HOLIDAY, "2026-01-02|NIGHT"),
    (datetime(2026, 1, 2, 2, 0, tzinfo=_TPE), "2026-01-02|NIGHT"),     # after the holiday
])
def test_session_target_holds_when_tonight_has_no_session(now, key):
    target, hold = rss_scorer.w3_session_target(now)
    assert target == key and hold and key in hold


def test_session_target_weekday_sweep_matches_calendar():
    t = datetime(2026, 11, 23, 5, 0, tzinfo=_TPE)                     # Mon 05:00
    while t < datetime(2026, 11, 28, 5, 0, tzinfo=_TPE):              # Sat 05:00
        assert rss_scorer.w3_session_target(t) == (rss_scorer.night_session_key(t), "")
        t += timedelta(minutes=15)


# ── no-session runs: score, hold every outside effect ────────────────────

@pytest.mark.parametrize("now, key", [(_SAT, _MON_KEY), (_HOLIDAY, "2026-01-02|NIGHT")])
def test_no_session_run_scores_but_writes_nothing(tmp_path, now, key):
    vote_file = tmp_path / "regime_vote_w3.json"
    # No direction (the hold) withdraws a W3 vote for the run's key, same
    # as master. Nothing new is written, and risk_off stays off.
    write_regime_vote(str(tmp_path / "regime_vote.json"), "trending-up", key, source="W3")
    state, risk_off, _ = _run(tmp_path, now, {"seen_guids": []})
    assert state["pipeline_v2_last_stats"]["l3_attempted"] == 1          # it scored
    assert state["session_key"] == key and state["session_net"] != 0.0
    assert state["v2_active_vote"] == ""
    assert not vote_file.exists()
    assert risk_off.call_count == 0
    rows = [json.loads(x) for p in (tmp_path / "news").glob("news_log_*.jsonl")
            for x in p.read_text(encoding="utf-8").splitlines()]
    assert rows and {r["session"] for r in rows} == {key}


def test_weekday_control_writes_vote_and_risk_off(tmp_path):
    state, risk_off, vote_file = _run(tmp_path, _TUE, {"seen_guids": []})
    vote = read_regime_vote(vote_file, "2026-11-24|NIGHT")
    assert vote is not None and vote.direction == "trending-down"
    assert risk_off.call_count == 1 and state["v2_active_vote"] == "trending-down"


def test_quiet_no_session_pass_withdraws_inside_the_band(tmp_path):
    """Net 0.1 is inside ±0.45, so the quiet pass has no direction and
    withdraws the run key's W3 vote, same as master. The active vote is
    still cleared."""
    write_regime_vote(str(tmp_path / "regime_vote.json"), "trending-up", _MON_KEY, source="W3")
    state, _, vote_file = _run(tmp_path, _SAT, _live_state(_MON_KEY, 0.1, "trending-up"),
                               articles=[])
    assert not vote_file.exists() and state["v2_active_vote"] == ""


@pytest.mark.parametrize("patch_kw", [{"return_value": None},
                                      {"side_effect": RuntimeError("calendar")}])
def test_no_upcoming_session_holds_on_a_weekday(tmp_path, patch_kw, capsys):
    import src.regime.switch_logic as sl
    with mock.patch.object(sl, "upcoming_night_session", **patch_kw):
        assert rss_scorer.w3_session_target(_TUE)[1]
        state, risk_off, vote_file = _run(tmp_path, _TUE, {"seen_guids": []})
    assert state["session_key"] == "2026-11-24|NIGHT"               # calendar fallback key
    assert not vote_file.exists() and risk_off.call_count == 0
    assert state["v2_active_vote"] == ""
    assert "outside effects held" in capsys.readouterr().out


# ── A1: the weekend net carries into Monday, faded ───────────────────────

@pytest.mark.parametrize("carried, votes", [(-0.6, False), (-1.0, True)])
def test_monday_first_run_carries_faded_net_and_votes_on_its_own_threshold(
        tmp_path, carried, votes):
    """Monday 05:00 continues the weekend net (decayed one step, not reset).
    -0.6 is past the 0.45 withdraw line but short of the 0.85 entry line:
    with no weekend active vote there is no hysteresis, so it must not vote.
    A neutral Monday story adds 0, so only the carried net decides."""
    decay = ema_decay_for(load_pipeline_config().router.ema_half_life_hours, 30)
    state, _, vote_file = _run(tmp_path, _MON_05, _live_state(_MON_KEY, carried),
                               pipe=_pipe(json.dumps(_NEUTRAL)))
    assert state["session_key"] == _MON_KEY
    assert state["session_net"] == pytest.approx(carried * decay, abs=1e-4)
    vote = read_regime_vote(vote_file, _MON_KEY)
    if votes:
        assert vote is not None and vote.direction == "trending-down"
    else:
        assert vote is None and state["v2_active_vote"] == ""


def test_monday_quiet_pass_continues_the_net(tmp_path):
    decay = ema_decay_for(load_pipeline_config().router.ema_half_life_hours, 30)
    state, _, _ = _run(tmp_path, _MON_05, _live_state(_MON_KEY, -0.6), articles=[])
    assert state["session_net"] == pytest.approx(-0.6 * decay, abs=1e-4)


def test_quiet_monday_writes_nothing_article_pass_writes_the_vote(tmp_path):
    """A hold can leave |session_net| past 0.85 with no vote on disk.
    The quiet Monday pass keeps v2_active_vote empty and writes nothing.
    The next pass that scores same-direction news writes Monday's vote."""
    state, _, vote_file = _run(
        tmp_path, _SAT, _live_state(_MON_KEY, -1.0, ""), articles=[])
    assert abs(state["session_net"]) > 0.85
    assert state["v2_active_vote"] == ""
    assert not vote_file.exists()

    state, _, vote_file = _run(tmp_path, _MON_05, state, articles=[])
    assert state["v2_active_vote"] == ""
    assert not vote_file.exists()

    state, _, vote_file = _run(
        tmp_path, _MON_05 + timedelta(minutes=30), state, pipe=_pipe(_EVENT))
    vote = read_regime_vote(vote_file, _MON_KEY)
    assert vote is not None and vote.direction == "trending-down"
    assert state["session_key"] == _MON_KEY
    assert state["v2_active_vote"] == "trending-down"


def test_weekend_sequence_holds_then_monday_continues(tmp_path):
    state, _, vote_file = _run(tmp_path, _SAT, {"seen_guids": []})
    sat_net = state["session_net"]
    state, _, _ = _run(tmp_path, _SAT + timedelta(minutes=30), state, articles=[])
    assert not vote_file.exists()
    state, _, _ = _run(tmp_path, _MON_05, state, articles=[])
    assert state["session_key"] == _MON_KEY
    assert 0 < abs(state["session_net"]) < abs(sat_net)                # carried, faded


# ── v1 path (rss_pipeline_v2: off) follows the same rule ─────────────────

def test_v1_no_session_run_scores_without_vote(tmp_path):
    cfg = _cfg(tmp_path, pipeline_v2="off")
    strong = {"direction": "bullish", "confidence": 1.0, "reason": "x"}
    arts = [{"guid": f"b{i}", "title": f"Rally {i}", "summary": "", "source": "R",
             "link": f"https://r.com/{i}", "published_dt": _SAT} for i in range(4)]
    with mock.patch.object(rss_scorer, "fetch_all_feeds", return_value=arts), \
         mock.patch.object(rss_scorer, "score_article", return_value=strong):
        state = rss_scorer.check_once(cfg, {"seen_guids": []},
                                      str(tmp_path / "regime_vote.json"), now=_SAT)
    assert state["session_key"] == _MON_KEY
    assert state["session_net"] >= rss_scorer.SESSION_VOTE_THRESHOLD
    assert not (tmp_path / "regime_vote_w3.json").exists()


# ── backfill replays the same rule ───────────────────────────────────────

def test_backfill_counts_no_vote_for_no_session_batches():
    import backfill_news_v2
    res = backfill_news_v2.backfill_batches(
        [(_SAT, _articles(_SAT))], pipeline=_forcing_pipe(), progress_every=0)
    assert res.l3_attempted == 1
    assert res.votes_up == res.votes_down == 0
    assert res.final_session_state["session_key"] == _MON_KEY
    assert res.final_session_state["v2_active_vote"] == ""
    res = backfill_news_v2.backfill_batches(
        [(_TUE, _articles(_TUE))], pipeline=_forcing_pipe(), progress_every=0)
    assert res.votes_down == 1                                          # weekday control


# ── Discord: one notice per hold window, errors still post ──────────────

def _tagged(now, tag):
    rows = _articles(now)
    for i, row in enumerate(rows):
        row["guid"] = f"{tag}-{i}"
        row["link"] = f"https://example.com/{tag}-{i}"
    return rows


def test_v2_all_mode_hold_posts_one_notice_and_rearms(tmp_path):
    """Live path: several hold passes post one notice and no per-run embed.
    A non-hold run re-arms the next window."""
    cfg = _cfg(tmp_path, discord_mode="all",
               discord_webhook_url="https://discord.example/hook")
    vote = str(tmp_path / "regime_vote.json")
    embed = mock.Mock(return_value=True)

    def once(now, state, tag):
        with mock.patch.object(rss_scorer, "fetch_all_feeds", return_value=_tagged(now, tag)), \
             mock.patch.object(rss_scorer, "_build_v2_pipeline", return_value=_forcing_pipe()), \
             mock.patch.object(rss_scorer, "post_discord_embed", embed):
            return rss_scorer.check_once(cfg, state, vote, now=now)

    state = once(_SAT, {"seen_guids": []}, "sat")
    assert embed.call_count == 1
    assert embed.call_args.args[1] is None and embed.call_args.args[3] == []
    note = embed.call_args.kwargs["note"]
    assert "Scoring is running" in note and "votes are held" in note and _MON_KEY in note
    assert state["vote_hold_notified"] is True
    assert not (tmp_path / "regime_vote_w3.json").exists()

    state = once(_SAT + timedelta(minutes=30), state, "sat2")
    assert embed.call_count == 1

    monday = datetime(2026, 11, 30, 10, 0, tzinfo=_TPE)
    state = once(monday, state, "mon")
    assert state["vote_hold_notified"] is False
    assert embed.call_count == 2
    assert embed.call_args.args[1] == "trending-down"
    assert embed.call_args.args[3]

    next_sat = datetime(2026, 12, 5, 10, 0, tzinfo=_TPE)
    state = once(next_sat, state, "ns")
    assert embed.call_count == 3 and state["vote_hold_notified"] is True
    assert embed.call_args.args[3] == []
    assert "Scoring is running" in embed.call_args.kwargs["note"]
    assert "2026-12-07|NIGHT" in embed.call_args.kwargs["note"]


def test_v2_all_mode_hold_still_posts_gemini_error_and_recovery(tmp_path):
    cfg = _cfg(tmp_path, discord_mode="all",
               discord_webhook_url="https://discord.example/hook")
    vote = str(tmp_path / "regime_vote.json")
    embed = mock.Mock(return_value=True)

    def pipe(api_error=None):
        built = _forcing_pipe()
        if not api_error:
            return built
        real_run = built.run

        def run(*a, **k):
            rep = real_run(*a, **k)
            rep.api_error = api_error
            return rep
        built.run = run
        return built

    def once(now, state, tag, api_error=None):
        with mock.patch.object(rss_scorer, "fetch_all_feeds", return_value=_tagged(now, tag)), \
             mock.patch.object(rss_scorer, "_build_v2_pipeline", return_value=pipe(api_error)), \
             mock.patch.object(rss_scorer, "post_discord_embed", embed):
            return rss_scorer.check_once(cfg, state, vote, now=now)

    state = once(_SAT, {"seen_guids": []}, "e1", "HTTP 429: rate limited")
    notes = [c.kwargs.get("note") or "" for c in embed.call_args_list]
    assert any("Scoring is running" in n and "votes are held" in n and _MON_KEY in n
               for n in notes)
    assert any("Gemini scoring failing" in n for n in notes)
    assert embed.call_count == 2
    assert state["error_notified"] is True
    assert not (tmp_path / "regime_vote_w3.json").exists()

    state = once(_SAT + timedelta(hours=1), state, "e2", "HTTP 429: rate limited")
    assert embed.call_count == 2

    state = once(_SAT + timedelta(hours=2), state, "e3")
    assert embed.call_count == 3
    assert "recovered" in embed.call_args.kwargs["note"]
    assert state["error_notified"] is False


# ── withdraws stay on during a hold; hysteresis does not ────────────────

def test_m13_hold_quiet_routing_does_not_latch_monday_vote(tmp_path):
    """Carried net between the 0.45 withdraw line and the 0.85 entry line.
    A hold quiet pass still routes the standing vote, then forces
    v2_active_vote to "". Monday must not keep or create a vote."""
    state = _live_state(_MON_KEY, -0.6, "trending-down")
    state, _, vote_file = _run(tmp_path, _SAT, state, articles=[])
    assert state["v2_active_vote"] == ""
    assert not vote_file.exists()
    assert 0.45 < abs(state["session_net"]) < 0.85

    state, _, vote_file = _run(tmp_path, _MON_05, state, pipe=_pipe(json.dumps(_NEUTRAL)))
    assert state["session_key"] == _MON_KEY
    assert state["v2_active_vote"] == ""
    assert read_regime_vote(vote_file, _MON_KEY) is None
    assert 0.45 < abs(state["session_net"]) < 0.85


def test_m16_v1_hold_withdraws_like_master(tmp_path):
    cfg = _cfg(tmp_path, pipeline_v2="off")
    vote_base = str(tmp_path / "regime_vote.json")
    write_regime_vote(vote_base, "trending-up", _MON_KEY, source="W3")
    arts = [{"guid": "b0", "title": "Quiet tape", "summary": "", "source": "R",
             "link": "https://r.com/0", "published_dt": _SAT}]
    with mock.patch.object(rss_scorer, "fetch_all_feeds", return_value=arts), \
         mock.patch.object(rss_scorer, "score_article",
                           return_value={"direction": "neutral", "confidence": 0.2, "reason": "x"}):
        state = rss_scorer.check_once(cfg, {"seen_guids": []}, vote_base, now=_SAT)
    assert state["session_key"] == _MON_KEY
    assert not (tmp_path / "regime_vote_w3.json").exists()


def test_calendar_error_withdraws_stale_weekday_vote(tmp_path):
    """switch_logic raises on a weekday after a W3 vote was written for
    the calendar key. The run holds on that key and withdraws the vote,
    the same as a no-direction pass on master."""
    import src.regime.switch_logic as sl
    key = "2026-11-24|NIGHT"
    write_regime_vote(str(tmp_path / "regime_vote.json"), "trending-down", key, source="W3")
    with mock.patch.object(sl, "upcoming_night_session", side_effect=RuntimeError("calendar")):
        state, risk_off, vote_file = _run(tmp_path, _TUE, _live_state(key, -0.2, "trending-down"))
    assert state["session_key"] == key
    assert state["v2_active_vote"] == ""
    assert not vote_file.exists()
    assert risk_off.call_count == 0


def test_utc_aware_now_maps_to_the_taipei_session_key(tmp_path):
    """21:30 UTC Friday is 05:30 Saturday in Taipei. The session key and
    the hold follow Taipei. A naive clock and a +08:00 clock stay as they
    are today."""
    utc = datetime(2026, 11, 27, 21, 30, tzinfo=timezone.utc)
    tpe = datetime(2026, 11, 28, 5, 30, tzinfo=_TPE)
    naive = datetime(2026, 11, 28, 5, 30)
    assert rss_scorer.night_session_key(utc) == rss_scorer.night_session_key(tpe)
    assert rss_scorer.w3_session_target(utc) == rss_scorer.w3_session_target(tpe)
    assert rss_scorer.night_session_key(naive) == rss_scorer.night_session_key(tpe)
    assert rss_scorer.w3_session_target(naive) == rss_scorer.w3_session_target(tpe)
    key, hold = rss_scorer.w3_session_target(tpe)
    assert key == "2026-11-30|NIGHT" and "2026-11-28|NIGHT" in hold
    state, risk_off, vote_file = _run(tmp_path, utc, {"seen_guids": []})
    assert state["session_key"] == key
    assert not vote_file.exists() and risk_off.call_count == 0


def test_quiet_hold_run_row_labels_previous_session_net_carried(tmp_path):
    """A quiet hold that never adopts the new key still has the previous
    session's net in state. The run row says so. The stored net, key and
    active vote — what the next vote pass reads — stay as the pass left them."""
    state_path = str(tmp_path / "state.json")
    friday = "2026-11-27|NIGHT"
    seeded = _live_state(friday, 0.62, "trending-up")
    with mock.patch.object(rss_scorer, "fetch_all_feeds", return_value=[]):
        state = rss_scorer._recorded_pass(
            _cfg(tmp_path), seeded, str(tmp_path / "regime_vote.json"),
            state_path, now=_SAT)
    assert state["session_net"] == pytest.approx(0.62)
    assert state["session_key"] == friday
    assert state["v2_active_vote"] == ""
    row = json.loads((tmp_path / "runs" / "W3.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert "net +0.62 (carried)" in row["result"]
    assert not (tmp_path / "regime_vote_w3.json").exists()


def test_weekday_rollover_run_row_does_not_label_net_carried(tmp_path):
    state_path = str(tmp_path / "state.json")
    seeded = _live_state("2026-11-29|NIGHT", 0.62, "")
    with mock.patch.object(rss_scorer, "fetch_all_feeds", return_value=[]):
        state = rss_scorer._recorded_pass(
            _cfg(tmp_path), seeded, str(tmp_path / "regime_vote.json"),
            state_path, now=_MON_05)
    row = json.loads((tmp_path / "runs" / "W3.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert "net +0.62" in row["result"] and "(carried)" not in row["result"]
    assert state["session_net"] == pytest.approx(0.62)
    assert state["session_key"] == "2026-11-29|NIGHT"


def test_hold_clears_active_vote_so_next_weekday_needs_full_entry(tmp_path):
    """A weekday vote is active, then a hold runs. After the hold
    v2_active_vote is "". The next weekday article pass is still between
    the 0.45 withdraw line and the 0.85 entry line, so it must not vote."""
    state, _, _ = _run(tmp_path, _SAT, _live_state(_MON_KEY, -0.70, "trending-down"),
                       articles=[])
    assert state["v2_active_vote"] == ""
    assert 0.45 < abs(state["session_net"]) < 0.85
    state, _, vote_file = _run(
        tmp_path, _MON_05, state, pipe=_pipe(json.dumps(_NEUTRAL)))
    assert 0.45 < abs(state["session_net"]) < 0.85
    assert state["v2_active_vote"] == ""
    assert read_regime_vote(vote_file, _MON_KEY) is None


def test_quiet_hold_snapshots_active_vote_before_clearing_it(tmp_path):
    """Net is between 0.45 and 0.85 and a vote is already on disk. The
    quiet hold routes with that standing vote, so hysteresis keeps a
    direction and the file stays. v2_active_vote is still forced to "".
    Snapshotting the vote after the clear would withdraw the file."""
    write_regime_vote(str(tmp_path / "regime_vote.json"), "trending-down",
                      _MON_KEY, source="W3")
    state, _, vote_file = _run(
        tmp_path, _SAT, _live_state(_MON_KEY, -0.60, "trending-down"), articles=[])
    assert state["v2_active_vote"] == ""
    assert 0.45 < abs(state["session_net"]) < 0.85
    vote = read_regime_vote(vote_file, _MON_KEY)
    assert vote is not None and vote.direction == "trending-down"
