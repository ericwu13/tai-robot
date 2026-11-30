"""Tests for W3 RSS+Gemini news scorer."""
from __future__ import annotations

import io
import json
import os
import sys
import urllib.error
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts" / "news_bridge"))
import rss_scorer
from src.regime.switch_logic import classification_due


@pytest.fixture
def tmp_vote(tmp_path):
    return str(tmp_path / "regime_vote.json")


def _w3_path(base_path):
    """Derive the per-source vote file path W3 writes to."""
    stem, ext = os.path.splitext(base_path)
    return f"{stem}_w3{ext}"


@pytest.fixture
def tmp_state(tmp_path):
    return str(tmp_path / "state.json")


def _make_article(guid: str, title: str, hours_ago: float = 0.5) -> dict:
    return {
        "guid": guid,
        "title": title,
        "summary": f"Summary for {title}",
        "published_dt": datetime.now(timezone.utc) - timedelta(hours=hours_ago),
    }


# ── Aggregation tests ───────────────────────────────────────────────────

class TestAggregation:
    def test_neutral_no_vote(self):
        scored = [
            {"article": {}, "score": {"direction": "neutral", "confidence": 0.5}},
            {"article": {}, "score": {"direction": "bullish", "confidence": 0.3}},
            {"article": {}, "score": {"direction": "bearish", "confidence": 0.2}},
        ]
        net = rss_scorer.aggregate_scores(scored)
        assert rss_scorer.net_score_to_vote(net) is None

    def test_bullish_above_threshold(self):
        scored = [
            {"article": {}, "score": {"direction": "bullish", "confidence": 0.5}},
            {"article": {}, "score": {"direction": "bullish", "confidence": 0.4}},
        ]
        net = rss_scorer.aggregate_scores(scored)
        assert net >= 0.8
        assert rss_scorer.net_score_to_vote(net) == "trending-up"

    def test_bearish_below_threshold(self):
        scored = [
            {"article": {}, "score": {"direction": "bearish", "confidence": 0.5}},
            {"article": {}, "score": {"direction": "bearish", "confidence": 0.4}},
        ]
        net = rss_scorer.aggregate_scores(scored)
        assert net <= -0.8
        assert rss_scorer.net_score_to_vote(net) == "trending-down"

    def test_mixed_cancels(self):
        scored = [
            {"article": {}, "score": {"direction": "bullish", "confidence": 0.9}},
            {"article": {}, "score": {"direction": "bearish", "confidence": 0.8}},
        ]
        net = rss_scorer.aggregate_scores(scored)
        assert -0.8 < net < 0.8
        assert rss_scorer.net_score_to_vote(net) is None

    def test_exact_threshold(self):
        scored = [
            {"article": {}, "score": {"direction": "bullish", "confidence": 0.8}},
        ]
        net = rss_scorer.aggregate_scores(scored)
        assert net == 0.5  # clipped to ±0.5 per article
        assert rss_scorer.net_score_to_vote(net) is None  # below VOTE_THRESHOLD

    def test_bearish_dominant_produces_negative_net(self):
        """Regression: bearish(0.9)+bearish(0.8)+3×neutral(0.1) must be -1.0 (clipped)."""
        scored = [
            {"article": {}, "score": {"direction": "bearish", "confidence": 0.9}},
            {"article": {}, "score": {"direction": "bearish", "confidence": 0.8}},
            {"article": {}, "score": {"direction": "neutral", "confidence": 0.1}},
            {"article": {}, "score": {"direction": "neutral", "confidence": 0.1}},
            {"article": {}, "score": {"direction": "neutral", "confidence": 0.1}},
        ]
        net = rss_scorer.aggregate_scores(scored)
        assert net == pytest.approx(-1.0)  # 2 bearish × -0.5 clip each
        assert rss_scorer.net_score_to_vote(net) == "trending-down"

    def test_case_insensitive_direction(self):
        """Gemini may return 'Bearish' — must still subtract."""
        scored = [
            {"article": {}, "score": {"direction": "Bearish", "confidence": 0.9}},
            {"article": {}, "score": {"direction": "BULLISH", "confidence": 0.3}},
        ]
        net = rss_scorer.aggregate_scores(scored)
        assert net == pytest.approx(-0.2)  # -0.5 (bearish clipped) + 0.3 (bullish under clip)


# ── Deduplication tests ──────────────────────────────────────────────────

class TestDedup:
    def test_new_articles_pass(self):
        state = {"seen_guids": []}
        articles = [_make_article("a1", "Title A"), _make_article("a2", "Title B")]
        new = rss_scorer.dedup_articles(articles, state)
        assert len(new) == 2

    def test_seen_guid_filtered(self):
        state = {"seen_guids": ["a1"]}
        articles = [_make_article("a1", "Title A"), _make_article("a2", "Title B")]
        new = rss_scorer.dedup_articles(articles, state)
        assert len(new) == 1
        assert new[0]["guid"] == "a2"

    def test_all_seen(self):
        state = {"seen_guids": ["a1", "a2"]}
        articles = [_make_article("a1", "Title A"), _make_article("a2", "Title B")]
        new = rss_scorer.dedup_articles(articles, state)
        assert len(new) == 0

    def test_mark_seen_caps_at_5000(self):
        state = {"seen_guids": [f"old-{i}" for i in range(4999)]}
        state = rss_scorer.mark_seen(state, ["new-1", "new-2"])
        assert len(state["seen_guids"]) == 5000
        assert "new-2" in state["seen_guids"]


# ── End-to-end check_once with mocked feeds + Gemini ─────────────────────

_TPE = timezone(timedelta(hours=8))
# Fixed weekday evening (Tue 2026-08-04 20:00 TPE) — inside the night
# session, on a day with a session, so tests never depend on wall time.
_WEEKDAY_EVE = datetime(2026, 8, 4, 20, 0, tzinfo=_TPE)


class TestCheckOnce:
    def _mock_cfg(self, webhook=""):
        return {
            "feeds": ["https://example.com/rss"],
            "interval_minutes": 30,
            "state_file": "data/state.json",
            "gemini_api_key": "fake-key",
            "discord_webhook_url": webhook,
            "pipeline_v2": "off",
        }

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_neutral_no_vote_written(self, mock_score, mock_feeds, tmp_vote):
        mock_feeds.return_value = [_make_article("n1", "Routine update")]
        mock_score.return_value = {"direction": "neutral", "confidence": 0.3, "reason": "routine"}

        state = {"seen_guids": []}
        state = rss_scorer.check_once(self._mock_cfg(), state, tmp_vote, now=_WEEKDAY_EVE)

        assert not os.path.exists(_w3_path(tmp_vote))

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_strong_single_run_votes_immediately(self, mock_score, mock_feeds, tmp_vote):
        """Requirement 1: a strong enough signal fires within ONE run.
        With ±0.5 clip per article, need 4 articles to reach 2.0 > SESSION_VOTE_THRESHOLD (1.5)."""
        mock_feeds.return_value = [
            _make_article("b1", "Markets surge"),
            _make_article("b2", "Tech rally extends"),
            _make_article("b3", "Chip stocks soar"),
            _make_article("b4", "TSMC guidance beat"),
        ]
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "surge"}

        state = {"seen_guids": []}
        state = rss_scorer.check_once(self._mock_cfg(), state, tmp_vote, now=_WEEKDAY_EVE)

        w3_file = _w3_path(tmp_vote)
        assert os.path.exists(w3_file)
        with open(w3_file) as f:
            vote = json.load(f)
        assert vote["direction"] == "trending-up"
        assert vote["source"] == "W3"
        assert vote["version"] == 1

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_single_below_threshold_run_does_not_vote(self, mock_score, mock_feeds, tmp_vote):
        """Requirement 2: one ±0.8-style run (old per-run threshold) must
        NOT set the standing vote anymore — that was the weekend
        flip-flop bug."""
        mock_feeds.return_value = [
            _make_article("c1", "Markets dip"),
            _make_article("c2", "Mild sell-off"),
        ]
        mock_score.return_value = {"direction": "bearish", "confidence": 0.5, "reason": "dip"}

        state = {"seen_guids": []}
        state = rss_scorer.check_once(self._mock_cfg(), state, tmp_vote, now=_WEEKDAY_EVE)

        assert not os.path.exists(_w3_path(tmp_vote))
        assert state["session_net"] == pytest.approx(-1.0)

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_session_accumulates_to_vote(self, mock_score, mock_feeds, tmp_vote):
        """Two below-threshold runs in the same session accumulate and
        fire the vote on the second run."""
        cfg = self._mock_cfg()
        state = {"seen_guids": []}
        mock_score.return_value = {"direction": "bearish", "confidence": 0.5, "reason": "down"}

        mock_feeds.return_value = [_make_article("s1", "A"), _make_article("s2", "B")]
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE)
        assert not os.path.exists(_w3_path(tmp_vote))

        mock_feeds.return_value = [_make_article("s3", "C"), _make_article("s4", "D")]
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=30))

        w3_file = _w3_path(tmp_vote)
        assert os.path.exists(w3_file)
        with open(w3_file) as f:
            vote = json.load(f)
        assert vote["direction"] == "trending-down"
        expected = -1.0 * rss_scorer.EMA_DECAY + (-1.0)
        assert state["session_net"] == pytest.approx(expected, abs=0.01)

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_flip_flop_runs_cancel(self, mock_score, mock_feeds, tmp_vote):
        """The weekend scenario: an up run followed by an equal down run
        nets to zero — no standing vote."""
        cfg = self._mock_cfg()
        state = {"seen_guids": []}

        mock_feeds.return_value = [_make_article("f1", "A"), _make_article("f2", "B")]
        mock_score.return_value = {"direction": "bullish", "confidence": 0.6, "reason": "up"}
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE)

        mock_feeds.return_value = [_make_article("f3", "C"), _make_article("f4", "D")]
        mock_score.return_value = {"direction": "bearish", "confidence": 0.6, "reason": "down"}
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=30))

        assert not os.path.exists(_w3_path(tmp_vote))
        expected = 1.0 * rss_scorer.EMA_DECAY + (-1.0)
        assert state["session_net"] == pytest.approx(expected, abs=0.01)

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_session_rollover_resets_accumulator(self, mock_score, mock_feeds, tmp_vote):
        """A new night session starts from zero — yesterday's near-miss
        must not leak into tonight's vote."""
        cfg = self._mock_cfg()
        state = {"seen_guids": []}
        mock_score.return_value = {"direction": "bearish", "confidence": 0.5, "reason": "down"}

        mock_feeds.return_value = [_make_article("r1", "A"), _make_article("r2", "B")]
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE)
        assert state["session_net"] == pytest.approx(-1.0)

        mock_feeds.return_value = [_make_article("r3", "C"), _make_article("r4", "D")]
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(days=1))
        assert state["session_net"] == pytest.approx(-1.0)
        assert not os.path.exists(_w3_path(tmp_vote))

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_weekend_run_scores_but_holds_vote(self, mock_score, mock_feeds, tmp_vote):
        """Sat 05:00 - Mon 05:00 TPE: fetch and score for Monday night, no vote."""
        saturday = datetime(2026, 8, 8, 10, 0, tzinfo=_TPE)
        mock_feeds.return_value = [_make_article(f"w{i}", f"Rally {i}") for i in range(4)]
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "x"}
        state = rss_scorer.check_once(self._mock_cfg(), {"seen_guids": []}, tmp_vote,
                                      now=saturday)
        assert mock_feeds.call_count == 1 and mock_score.call_count == 4
        assert state["session_key"] == "2026-08-10|NIGHT"
        assert state["session_net"] >= rss_scorer.SESSION_VOTE_THRESHOLD
        assert not os.path.exists(_w3_path(tmp_vote))

    def test_hold_window_boundaries(self):
        """Held Sat 05:00 → Mon 05:00, keyed to Monday night. Monday morning
        scores like any other weekday morning (regression: the old Mon-15:00
        boundary skipped Monday morning scoring while the day session was open)."""
        def held(dt):
            return bool(rss_scorer.w3_session_target(dt)[1])
        # 2026-08-14 is a Friday, 08-15 Sat, 08-16 Sun, 08-17 Mon.
        assert not held(datetime(2026, 8, 14, 23, 0, tzinfo=_TPE))  # Fri night
        assert not held(datetime(2026, 8, 15, 4, 59, tzinfo=_TPE))  # Sat, Fri night still open
        assert held(datetime(2026, 8, 15, 5, 0, tzinfo=_TPE))       # Sat 05:00 → hold
        assert held(datetime(2026, 8, 16, 12, 0, tzinfo=_TPE))      # Sunday
        assert held(datetime(2026, 8, 17, 4, 59, tzinfo=_TPE))      # Mon pre-05:00
        assert not held(datetime(2026, 8, 17, 5, 0, tzinfo=_TPE))   # Mon 05:00 → votes
        assert not held(datetime(2026, 8, 17, 10, 33, tzinfo=_TPE))  # Mon morning, day session
        assert not held(datetime(2026, 8, 17, 14, 0, tzinfo=_TPE))  # Mon before night open
        assert rss_scorer.w3_session_target(
            datetime(2026, 8, 16, 12, 0, tzinfo=_TPE))[0] == "2026-08-17|NIGHT"

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_dedup_scores_only_once(self, mock_score, mock_feeds, tmp_vote):
        articles = [_make_article("dup1", "Big news")]
        mock_feeds.return_value = articles
        mock_score.return_value = {"direction": "bullish", "confidence": 0.9, "reason": "big"}

        state = {"seen_guids": []}
        state = rss_scorer.check_once(self._mock_cfg(), state, tmp_vote, now=_WEEKDAY_EVE)
        assert mock_score.call_count == 1

        mock_feeds.return_value = articles
        mock_score.reset_mock()
        state = rss_scorer.check_once(self._mock_cfg(), state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=30))
        assert mock_score.call_count == 0

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    @patch("rss_scorer._get_write_regime_vote")
    def test_state_preserved_when_vote_write_fails(
        self, mock_get_vote, mock_score, mock_feeds, tmp_vote
    ):
        """Regression: if write_regime_vote raises, GUIDs must still be in
        the returned state so save_state() in main() persists them.
        Need 4 articles to cross SESSION_VOTE_THRESHOLD (1.5) with ±0.5 clip."""
        mock_feeds.return_value = [
            _make_article("fail1", "Big crash"),
            _make_article("fail2", "Markets tank"),
            _make_article("fail3", "Panic selling"),
            _make_article("fail4", "Circuit breaker"),
        ]
        mock_score.return_value = {"direction": "bearish", "confidence": 1.0, "reason": "crash"}
        mock_get_vote.side_effect = ImportError("regime_vote not found")

        state = {"seen_guids": []}
        state = rss_scorer.check_once(self._mock_cfg(), state, tmp_vote, now=_WEEKDAY_EVE)

        assert mock_get_vote.call_count == 1
        assert "fail1" in state["seen_guids"]
        assert "fail4" in state["seen_guids"]
        assert "last_check" in state


# ── Embed gating, legacy ``rss_discord: all``: every scored run posts ─────

class TestEmbedGating:
    def _cfg(self):
        return {
            "feeds": ["https://example.com/rss"],
            "interval_minutes": 30,
            "state_file": "data/state.json",
            "gemini_api_key": "fake-key",
            "discord_webhook_url": "https://discord.example/webhook",
            "discord_mode": "all",
            "pipeline_v2": "off",
        }

    @patch("rss_scorer.post_discord_embed")
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_scored_run_posts(self, mock_score, mock_feeds, mock_embed, tmp_vote):
        mock_feeds.return_value = [_make_article("e1", "News")]
        mock_score.return_value = {"direction": "neutral", "confidence": 0.2, "reason": "x"}
        state = rss_scorer.check_once(self._cfg(), {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 1

    @patch("rss_scorer.post_discord_embed")
    @patch("rss_scorer.fetch_all_feeds")
    def test_no_new_articles_stays_silent(self, mock_feeds, mock_embed, tmp_vote):
        mock_feeds.return_value = []
        rss_scorer.check_once(self._cfg(), {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 0

    @patch("rss_scorer.post_discord_embed")
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_hold_all_mode_posts_one_notice_and_rearms(self, mock_score, mock_feeds,
                                                       mock_embed, tmp_vote):
        """``all`` posts one hold notice per window, not a per-run embed.
        A non-hold run clears the flag so the next window announces again."""
        saturday = datetime(2026, 8, 8, 10, 0, tzinfo=_TPE)
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "x"}
        state = {"seen_guids": []}
        for i, now in enumerate((
            saturday,
            saturday + timedelta(minutes=30),
            saturday + timedelta(minutes=60),
        )):
            mock_feeds.return_value = [_make_article(f"h{i}{n}", f"Rally {i}{n}") for n in range(4)]
            state = rss_scorer.check_once(self._cfg(), state, tmp_vote, now=now)
        assert mock_embed.call_count == 1
        args, kwargs = mock_embed.call_args
        assert args[1] is None and args[3] == []          # notice, not a scored-article embed
        assert "Scoring is running" in kwargs["note"]
        assert "votes are held" in kwargs["note"]
        assert "votes held for 2026-08-10|NIGHT" in kwargs["note"]
        assert state["vote_hold_notified"] is True
        assert not os.path.exists(_w3_path(tmp_vote))

        monday = datetime(2026, 8, 10, 10, 0, tzinfo=_TPE)
        mock_feeds.return_value = [_make_article(f"m{n}", f"Rally m{n}") for n in range(4)]
        state = rss_scorer.check_once(self._cfg(), state, tmp_vote, now=monday)
        assert state["vote_hold_notified"] is False
        assert mock_embed.call_count == 2                 # weekday per-run embed is back
        assert mock_embed.call_args.args[1] == "trending-up"
        assert mock_embed.call_args.args[3]

        next_saturday = datetime(2026, 8, 15, 10, 0, tzinfo=_TPE)
        mock_feeds.return_value = [_make_article(f"s{n}", f"Rally s{n}") for n in range(4)]
        state = rss_scorer.check_once(self._cfg(), state, tmp_vote, now=next_saturday)
        assert mock_embed.call_count == 3
        assert state["vote_hold_notified"] is True
        assert mock_embed.call_args.args[3] == []
        assert "Scoring is running" in mock_embed.call_args.kwargs["note"]
        assert "2026-08-17|NIGHT" in mock_embed.call_args.kwargs["note"]

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_hold_all_mode_still_posts_gemini_error_and_recovery(
            self, mock_score, mock_feeds, mock_embed, tmp_vote):
        """The one hold notice does not swallow Gemini error or recovery."""
        saturday = datetime(2026, 8, 8, 10, 0, tzinfo=_TPE)
        cfg = self._cfg()
        mock_feeds.return_value = [_make_article("e1", "News")]
        mock_score.side_effect = rss_scorer.GeminiAPIError(429, "rate limited")
        state = rss_scorer.check_once(cfg, {"seen_guids": []}, tmp_vote, now=saturday)
        notes = [c.kwargs.get("note") or "" for c in mock_embed.call_args_list]
        assert any("Scoring is running" in n and "votes are held" in n
                   and "2026-08-10|NIGHT" in n for n in notes)
        assert any("Gemini scoring failing" in n for n in notes)
        assert mock_embed.call_count == 2
        assert state["vote_hold_notified"] is True
        assert state["error_notified"] is True

        mock_feeds.return_value = [_make_article("e2", "News")]
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=saturday + timedelta(minutes=30))
        assert mock_embed.call_count == 2                 # still failing: no repeat

        mock_score.side_effect = None
        mock_score.return_value = {"direction": "neutral", "confidence": 0.2, "reason": "x"}
        mock_feeds.return_value = [_make_article("e3", "News")]
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=saturday + timedelta(minutes=60))
        assert mock_embed.call_count == 3
        assert "recovered" in mock_embed.call_args.kwargs["note"]
        assert state["error_notified"] is False

        mock_feeds.return_value = [_make_article("e4", "News")]
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=saturday + timedelta(minutes=90))
        assert mock_embed.call_count == 3                 # no per-run embed on the next hold pass

        monday = datetime(2026, 8, 10, 10, 0, tzinfo=_TPE)
        mock_feeds.return_value = [_make_article("e5", "News")]
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=monday)
        assert mock_embed.call_count == 4                 # weekday embed, not a second recovery
        assert "recovered" not in (mock_embed.call_args.kwargs.get("note") or "")
        assert state["vote_hold_notified"] is False

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_m17_latched_error_recovers_then_posts_the_run(
            self, mock_score, mock_feeds, mock_embed, tmp_vote):
        """A hold that latched error_notified delivers the recovery once
        on the next non-hold ``all`` run, then that run's normal embed."""
        mock_feeds.return_value = [_make_article("r1", "News")]
        mock_score.return_value = {"direction": "neutral", "confidence": 0.2, "reason": "x"}
        state = {"seen_guids": [], "error_notified": True}
        state = rss_scorer.check_once(self._cfg(), state, tmp_vote, now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 2
        first, second = mock_embed.call_args_list
        assert first.kwargs["note"] == "✅ Gemini scoring recovered"
        assert "recovered" not in (second.kwargs.get("note") or "")
        assert second.args[3]                          # the normal scored embed
        assert state["error_notified"] is False

        mock_feeds.return_value = [_make_article("r2", "Later")]
        state = rss_scorer.check_once(self._cfg(), state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=30))
        assert mock_embed.call_count == 3
        assert "recovered" not in (mock_embed.call_args.kwargs.get("note") or "")


# ── State persistence ────────────────────────────────────────────────────

class TestState:
    def test_load_missing(self, tmp_path):
        state = rss_scorer.load_state(str(tmp_path / "nope.json"))
        assert "seen_guids" in state

    def test_save_and_load(self, tmp_path):
        path = str(tmp_path / "state.json")
        state = {"seen_guids": ["g1", "g2"], "last_check": "2026-08-07T10:00:00"}
        rss_scorer.save_state(path, state)
        loaded = rss_scorer.load_state(path)
        assert loaded["seen_guids"] == ["g1", "g2"]


# ── Night session key ────────────────────────────────────────────────────

class TestNightSessionKey:
    def test_evening(self):
        dt = datetime(2026, 8, 7, 20, 0, tzinfo=timezone(timedelta(hours=8)))
        assert rss_scorer.night_session_key(dt) == "2026-08-07|NIGHT"

    def test_after_midnight(self):
        dt = datetime(2026, 8, 8, 2, 0, tzinfo=timezone(timedelta(hours=8)))
        assert rss_scorer.night_session_key(dt) == "2026-08-07|NIGHT"

    def test_morning_targets_tonight(self):
        """Vote at 10:00 targets tonight, not last night (already classified)."""
        dt = datetime(2026, 8, 8, 10, 0, tzinfo=timezone(timedelta(hours=8)))
        assert rss_scorer.night_session_key(dt) == "2026-08-08|NIGHT"

    def test_boundary_0500_targets_tonight(self):
        """05:00 is the night close — vote targets the upcoming night."""
        dt = datetime(2026, 8, 8, 5, 0, tzinfo=timezone(timedelta(hours=8)))
        assert rss_scorer.night_session_key(dt) == "2026-08-08|NIGHT"

    def test_boundary_0459_targets_last_night(self):
        """04:59 is still inside the night that opened yesterday."""
        dt = datetime(2026, 8, 8, 4, 59, tzinfo=timezone(timedelta(hours=8)))
        assert rss_scorer.night_session_key(dt) == "2026-08-07|NIGHT"


# ── Gemini model id ────────────────────────────────────────────────────
# Google deprecated gemini-3.5-flash (changelog 2026-10-08). Requests to
# that id are routed to gemini-3.6-flash; pin the stable replacement so a
# stale constant fails here instead of in production.

def test_gemini_model_is_3_6_flash():
    assert rss_scorer.GEMINI_MODEL == "gemini-3.6-flash"


# ── Gemini request payload ─────────────────────────────────────────────
# Upcoming Gemini models return 400 INVALID_ARGUMENT when a request
# includes temperature / topP / topK / thinkingBudget (any casing).

_FORBIDDEN_GEMINI_KEY_NORMS = frozenset({
    "temperature",
    "topp",
    "topk",
    "thinkingbudget",
    "thinkingconfig",
})


def _norm_key(key: str) -> str:
    return "".join(ch for ch in key.lower() if ch.isalnum())


def forbidden_gemini_keys(obj) -> list[str]:
    """Forbidden sampling keys anywhere in a Gemini JSON payload.

    Walks dicts and lists. Matching ignores case and underscores, so
    ``temperature``, ``top_p``, ``topP``, ``thinkingBudget`` and
    ``thinkingConfig`` all count.
    """
    found: list[str] = []

    def walk(node) -> None:
        if isinstance(node, dict):
            for key, value in node.items():
                if _norm_key(str(key)) in _FORBIDDEN_GEMINI_KEY_NORMS:
                    found.append(str(key))
                walk(value)
        elif isinstance(node, (list, tuple)):
            for item in node:
                walk(item)

    walk(obj)
    return found


class _UrlopenBody(io.BytesIO):
    def __enter__(self):
        return self

    def __exit__(self, exc_type, exc, tb):
        self.close()
        return False


class TestScoreArticleGeminiPayload:
    def test_payload_keeps_max_output_tokens_and_omits_sampling_params(self):
        captured: dict = {}
        raw = json.dumps({
            "candidates": [{
                "content": {
                    "parts": [{
                        "text": '{"direction": "neutral", "confidence": 0.2, "reason": "routine"}',
                    }],
                },
            }],
        }).encode()

        def fake_urlopen(req, timeout=None):
            captured["url"] = req.full_url
            captured["body"] = json.loads(req.data.decode("utf-8"))
            return _UrlopenBody(raw)

        with patch("rss_scorer.urllib.request.urlopen", side_effect=fake_urlopen):
            result = rss_scorer.score_article("Headline", "Summary text", "fake-key")

        assert result == {"direction": "neutral", "confidence": 0.2, "reason": "routine"}
        assert "generativelanguage.googleapis.com" in captured["url"]
        assert ":generateContent" in captured["url"]
        assert f"/models/{rss_scorer.GEMINI_MODEL}:" in captured["url"]
        assert "gemini-3.5" not in captured["url"]
        body = captured["body"]
        assert body["generationConfig"]["maxOutputTokens"] == 1024
        assert forbidden_gemini_keys(body) == []
        assert body["generationConfig"] == {"maxOutputTokens": 1024}


# ── Gemini API error handling ──────────────────────────────────────────

class TestGeminiAPIError:
    def _cfg(self, webhook=""):
        return {
            "feeds": ["https://example.com/rss"],
            "interval_minutes": 30,
            "state_file": "data/state.json",
            "gemini_api_key": "fake-key",
            "discord_webhook_url": webhook,
            "pipeline_v2": "off",
        }

    def test_score_article_raises_on_http_429(self):
        with patch("rss_scorer.urllib.request.urlopen") as mock_open:
            mock_open.side_effect = urllib.error.HTTPError(
                "url", 429, "Too Many Requests", {}, None)
            with pytest.raises(rss_scorer.GeminiAPIError) as exc_info:
                rss_scorer.score_article("headline", "summary", "fake-key")
            assert exc_info.value.status == 429
            assert "credits depleted" in str(exc_info.value)

    def test_score_article_raises_on_http_500(self):
        with patch("rss_scorer.urllib.request.urlopen") as mock_open:
            mock_open.side_effect = urllib.error.HTTPError(
                "url", 500, "Internal Server Error", {}, None)
            with pytest.raises(rss_scorer.GeminiAPIError) as exc_info:
                rss_scorer.score_article("headline", "summary", "fake-key")
            assert exc_info.value.status == 500

    def test_score_article_raises_on_connection_error(self):
        with patch("rss_scorer.urllib.request.urlopen") as mock_open:
            mock_open.side_effect = urllib.error.URLError("Connection refused")
            with pytest.raises(rss_scorer.GeminiAPIError) as exc_info:
                rss_scorer.score_article("headline", "summary", "fake-key")
            assert exc_info.value.status == 0
            assert "connection error" in str(exc_info.value)

    def test_score_articles_returns_error_on_api_failure(self):
        with patch("rss_scorer.score_article",
                    side_effect=rss_scorer.GeminiAPIError(429, "rate limited")):
            articles = [_make_article("a1", "Test")]
            scored, guids, api_error = rss_scorer.score_articles(articles, "fake-key")
            assert scored == []
            assert guids == []
            assert api_error is not None
            assert "429" in api_error

    def test_score_articles_no_error_returns_none(self):
        with patch("rss_scorer.score_article",
                    return_value={"direction": "neutral", "confidence": 0.2, "reason": "x"}):
            articles = [_make_article("a1", "Test")]
            scored, guids, api_error = rss_scorer.score_articles(articles, "fake-key")
            assert api_error is None
            assert guids == ["a1"]
            assert len(scored) == 1

    def test_score_articles_partial_error(self):
        with patch("rss_scorer.score_article") as mock:
            mock.side_effect = [
                {"direction": "bullish", "confidence": 0.5, "reason": "up"},
                rss_scorer.GeminiAPIError(500, "server error"),
            ]
            articles = [_make_article("a1", "A"), _make_article("a2", "B"),
                        _make_article("a3", "C")]
            scored, guids, api_error = rss_scorer.score_articles(articles, "fake-key")
            assert len(scored) == 1
            assert guids == ["a1"]
            assert "a2" not in guids
            assert "a3" not in guids
            assert api_error is not None

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_api_error_articles_not_marked_seen(self, mock_score, mock_feeds, tmp_vote):
        mock_feeds.return_value = [
            _make_article("api1", "News A"),
            _make_article("api2", "News B"),
        ]
        mock_score.side_effect = rss_scorer.GeminiAPIError(429, "credits depleted")

        state = {"seen_guids": []}
        state = rss_scorer.check_once(self._cfg(), state, tmp_vote, now=_WEEKDAY_EVE)

        assert "api1" not in state["seen_guids"]
        assert "api2" not in state["seen_guids"]

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_partial_error_only_scored_marked_seen(self, mock_score, mock_feeds, tmp_vote):
        mock_feeds.return_value = [
            _make_article("p1", "News A"),
            _make_article("p2", "News B"),
            _make_article("p3", "News C"),
        ]
        mock_score.side_effect = [
            {"direction": "bullish", "confidence": 0.5, "reason": "up"},
            rss_scorer.GeminiAPIError(429, "credits depleted"),
        ]

        state = {"seen_guids": []}
        state = rss_scorer.check_once(self._cfg(), state, tmp_vote, now=_WEEKDAY_EVE)

        assert "p1" in state["seen_guids"]
        assert "p2" not in state["seen_guids"]
        assert "p3" not in state["seen_guids"]

    @patch("rss_scorer.post_discord_embed")
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_api_error_embed_shows_error(self, mock_score, mock_feeds, mock_embed, tmp_vote):
        mock_feeds.return_value = [_make_article("e1", "News")]
        mock_score.side_effect = rss_scorer.GeminiAPIError(429, "credits depleted / rate limited")

        state = {"seen_guids": []}
        rss_scorer.check_once(
            self._cfg(webhook="https://discord.example/webhook"),
            state, tmp_vote, now=_WEEKDAY_EVE)

        mock_embed.assert_called_once()
        kwargs = mock_embed.call_args.kwargs
        assert kwargs["api_error"] is not None
        assert "429" in kwargs["api_error"] or "credits" in kwargs["api_error"]
        assert kwargs["total_fetched"] == 1

    @patch("rss_scorer.post_discord_embed")
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_clean_run_no_api_error_in_embed(self, mock_score, mock_feeds, mock_embed, tmp_vote):
        mock_feeds.return_value = [_make_article("c1", "News")]
        mock_score.return_value = {"direction": "neutral", "confidence": 0.2, "reason": "x"}

        cfg = self._cfg(webhook="https://discord.example/webhook")
        cfg["discord_mode"] = "all"
        rss_scorer.check_once(cfg, {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)

        kwargs = mock_embed.call_args.kwargs
        assert kwargs.get("api_error") is None


# ── news.rss_discord: the dashboard replaces the per-run embed ───────────

class TestDiscordModeSetting:
    @pytest.mark.parametrize("raw,mode", [
        (None, "errors"), ("", "errors"), (False, "off"), ("off", "off"),
        ("ERRORS", "errors"), (" changes ", "changes"), ("all", "all"),
        ("bogus", "errors"), (True, "errors"),
    ])
    def test_parse(self, raw, mode):
        assert rss_scorer.discord_mode(raw) == mode

    def test_news_config_reads_setting(self):
        cfg = rss_scorer.get_news_config({"news": {"rss_discord": "changes"}})
        assert cfg["discord_mode"] == "changes"
        assert rss_scorer.get_news_config({})["discord_mode"] == "errors"


def _bull_articles(prefix, n=4):
    return [_make_article(f"{prefix}{i}", f"Rally {prefix}{i}") for i in range(n)]


_BULL = {"direction": "bullish", "confidence": 1.0, "reason": "surge"}
_NEUTRAL = {"direction": "neutral", "confidence": 0.2, "reason": "x"}


class TestDiscordModes:
    def _cfg(self, mode):
        return {
            "feeds": ["https://example.com/rss"],
            "interval_minutes": 30,
            "state_file": "data/state.json",
            "gemini_api_key": "fake-key",
            "discord_webhook_url": "https://discord.example/webhook",
            "discord_mode": mode,
            "pipeline_v2": "off",
        }

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_errors_mode_routine_run_is_silent(self, mock_score, mock_feeds, mock_embed,
                                               tmp_vote):
        mock_feeds.return_value = _bull_articles("r")
        mock_score.return_value = _BULL
        state = rss_scorer.check_once(self._cfg("errors"), {"seen_guids": []}, tmp_vote,
                                      now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 0
        assert os.path.exists(_w3_path(tmp_vote))   # the vote itself still fires
        assert state["error_streak"] == 0
        assert state["last_success_at"].startswith("2026-08-04T20:00")
        assert state["last_fetched"] == 4 and state["last_new"] == 4

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_all_unusable_responses_count_as_failing(self, mock_score, mock_feeds,
                                                     mock_embed, tmp_vote):
        """HTTP 200 but no usable score in any response (changed shape, safety
        block): not a GeminiAPIError, yet the vote has stopped just the same.
        It must not reset error_streak and read healthy."""
        mock_feeds.return_value = _bull_articles("u")
        mock_score.return_value = None                 # every article [SKIP]
        state = {"seen_guids": [], "error_streak": 0}
        state = rss_scorer.check_once(self._cfg("errors"), state, tmp_vote, now=_WEEKDAY_EVE)
        assert state["error_streak"] == 1
        assert state["last_error"] == "no usable score in 4 Gemini response(s)"
        assert state["last_skipped"] == 4
        assert mock_embed.call_count == 1              # the one failure notice

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_some_unusable_responses_are_not_a_failure(self, mock_score, mock_feeds,
                                                       mock_embed, tmp_vote):
        mock_feeds.return_value = _bull_articles("p")
        mock_score.side_effect = [None, _BULL, None, _BULL]
        state = rss_scorer.check_once(self._cfg("errors"), {"seen_guids": []}, tmp_vote,
                                      now=_WEEKDAY_EVE)
        assert state["error_streak"] == 0 and state["last_skipped"] == 2
        assert mock_embed.call_count == 0

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_error_posts_once_then_recovery_once(self, mock_score, mock_feeds, mock_embed,
                                                 tmp_vote):
        cfg = self._cfg("errors")
        mock_feeds.return_value = [_make_article("x1", "News")]
        mock_score.side_effect = rss_scorer.GeminiAPIError(404, "model not found")
        state = rss_scorer.check_once(cfg, {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 1
        assert mock_embed.call_args.kwargs["api_error"] == "HTTP 404: model not found"
        # Persisted: last_check alone would claim W3 is healthy.
        assert state["error_streak"] == 1
        assert state["last_error"] == "HTTP 404: model not found"
        assert state["last_error_at"].startswith("2026-08-04T20:00")
        assert "last_success_at" not in state

        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=30))
        assert mock_embed.call_count == 1            # still failing: no repeat
        assert state["error_streak"] == 2

        mock_score.side_effect = None
        mock_score.return_value = _NEUTRAL
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=60))
        assert mock_embed.call_count == 2
        assert "recovered" in mock_embed.call_args.kwargs["note"]
        assert state["error_streak"] == 0
        assert state["error_notified"] is False
        assert state["last_error"] == "HTTP 404: model not found"   # kept for history

        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=90))
        assert mock_embed.call_count == 2

    @patch("rss_scorer.post_discord_embed", return_value=False)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_failed_error_send_is_retried(self, mock_score, mock_feeds, mock_embed, tmp_vote):
        cfg = self._cfg("errors")
        mock_feeds.return_value = [_make_article("y1", "News")]
        mock_score.side_effect = rss_scorer.GeminiAPIError(429, "rate limited")
        state = rss_scorer.check_once(cfg, {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)
        assert not state.get("error_notified")
        rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE + timedelta(minutes=30))
        assert mock_embed.call_count == 2

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_off_mode_never_posts_but_still_records(self, mock_score, mock_feeds,
                                                    mock_embed, tmp_vote):
        mock_feeds.return_value = [_make_article("z1", "News")]
        mock_score.side_effect = rss_scorer.GeminiAPIError(429, "rate limited")
        state = rss_scorer.check_once(self._cfg("off"), {"seen_guids": []}, tmp_vote,
                                      now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 0
        assert state["error_streak"] == 1

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_changes_mode_posts_vote_once_per_session(self, mock_score, mock_feeds,
                                                      mock_embed, tmp_vote):
        cfg = self._cfg("changes")
        mock_score.return_value = _BULL
        mock_feeds.return_value = _bull_articles("a")
        state = rss_scorer.check_once(cfg, {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 1
        assert mock_embed.call_args.args[1] == "trending-up"
        mock_feeds.return_value = _bull_articles("b")
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=_WEEKDAY_EVE + timedelta(minutes=30))
        assert mock_embed.call_count == 1            # same session, same direction

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_errors_mode_does_not_post_votes(self, mock_score, mock_feeds, mock_embed,
                                             tmp_vote):
        mock_score.return_value = _BULL
        mock_feeds.return_value = _bull_articles("c")
        rss_scorer.check_once(self._cfg("errors"), {"seen_guids": []}, tmp_vote,
                              now=_WEEKDAY_EVE)
        assert mock_embed.call_count == 0

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds", return_value=[])
    def test_weekend_posts_nothing_outside_all_mode(self, mock_feeds, mock_embed, tmp_vote):
        saturday = datetime(2026, 8, 8, 10, 0, tzinfo=_TPE)
        for mode in ("off", "errors", "changes"):
            rss_scorer.check_once(self._cfg(mode), {"seen_guids": []}, tmp_vote, now=saturday)
        assert mock_embed.call_count == 0

    @patch("rss_scorer.post_discord_embed", return_value=True)
    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_hold_errors_and_changes_still_post_gemini_error(
            self, mock_score, mock_feeds, mock_embed, tmp_vote):
        """A hold does not add the window notice outside ``all``, and it
        does not suppress the Gemini error / recovery posts."""
        saturday = datetime(2026, 8, 8, 10, 0, tzinfo=_TPE)
        for mode in ("errors", "changes"):
            mock_embed.reset_mock()
            mock_score.side_effect = rss_scorer.GeminiAPIError(429, "rate limited")
            mock_feeds.return_value = [_make_article(f"{mode}-a", "News")]
            state = rss_scorer.check_once(self._cfg(mode), {"seen_guids": []}, tmp_vote,
                                          now=saturday)
            assert mock_embed.call_count == 1
            assert "Gemini scoring failing" in mock_embed.call_args.kwargs["note"]
            assert "Scoring is running" not in mock_embed.call_args.kwargs["note"]
            assert not state.get("vote_hold_notified")

            mock_feeds.return_value = [_make_article(f"{mode}-b", "News")]
            state = rss_scorer.check_once(self._cfg(mode), state, tmp_vote,
                                          now=saturday + timedelta(minutes=30))
            assert mock_embed.call_count == 1

            mock_score.side_effect = None
            mock_score.return_value = _NEUTRAL
            mock_feeds.return_value = [_make_article(f"{mode}-c", "News")]
            state = rss_scorer.check_once(self._cfg(mode), state, tmp_vote,
                                          now=saturday + timedelta(minutes=60))
            assert mock_embed.call_count == 2
            assert "recovered" in mock_embed.call_args.kwargs["note"]
            assert state["error_notified"] is False

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_skipped_count_recorded(self, mock_score, mock_feeds, tmp_vote):
        mock_feeds.return_value = [_make_article("s1", "A"), _make_article("s2", "B")]
        mock_score.side_effect = [_NEUTRAL, None]       # unparseable reply = skipped
        state = rss_scorer.check_once(self._cfg("off"), {"seen_guids": []}, tmp_vote,
                                      now=_WEEKDAY_EVE)
        assert state["last_skipped"] == 1
        assert state["last_articles_scored"] == 1


# ── W3 vote withdrawal + shadow score ────────────────────────────────────

def _logged_rows(news_dir):
    """Every history row, whatever the file layout (single or monthly)."""
    return [json.loads(x) for f in sorted(Path(news_dir).glob("news_log*.jsonl"))
            for x in f.read_text(encoding="utf-8").splitlines()]


class TestVoteWithdrawAndShadow:
    def _cfg(self, **extra):
        cfg = {"feeds": ["https://example.com/rss"], "interval_minutes": 30,
               "state_file": "data/state.json", "gemini_api_key": "fake-key",
               "discord_webhook_url": "", "pipeline_v2": "off"}
        cfg.update(extra)
        return cfg

    def _bull(self, n, tag):
        return [_make_article(f"{tag}{i}", f"{tag} rally {i}") for i in range(n)]

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_vote_is_withdrawn_when_the_session_score_fades(self, mock_score, mock_feeds, tmp_vote):
        cfg, state = self._cfg(), {"seen_guids": []}
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "up"}
        mock_feeds.return_value = self._bull(4, "a")                    # +2.0 -> vote up
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE)
        assert os.path.exists(_w3_path(tmp_vote))
        mock_score.return_value = {"direction": "bearish", "confidence": 0.2, "reason": "meh"}
        mock_feeds.return_value = self._bull(3, "b")                    # 2.0*decay - 0.6 < 1.5
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE + timedelta(minutes=30))
        assert abs(state["session_net"]) < rss_scorer.SESSION_VOTE_THRESHOLD
        assert not os.path.exists(_w3_path(tmp_vote))

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_standing_vote_survives_api_error(self, mock_score, mock_feeds, tmp_vote):
        """A Gemini outage decays the EMA but must not delete the vote."""
        cfg, state = self._cfg(), {"seen_guids": []}
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "up"}
        mock_feeds.return_value = self._bull(4, "p")
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE)
        assert state["session_net"] == pytest.approx(2.0)
        assert os.path.exists(_w3_path(tmp_vote))

        mock_score.side_effect = rss_scorer.GeminiAPIError(429, "credits depleted")
        mock_feeds.return_value = self._bull(3, "q")
        later = _WEEKDAY_EVE + timedelta(minutes=30)
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=later)
        state = rss_scorer.check_once(cfg, state, tmp_vote,
                                      now=later + timedelta(minutes=30))
        assert state["error_streak"] == 2
        assert os.path.exists(_w3_path(tmp_vote))
        vote = json.load(open(_w3_path(tmp_vote), encoding="utf-8"))
        assert vote["source"] == "W3"
        assert vote["expires_after_session"] == "2026-08-04|NIGHT"

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_previous_night_vote_survives_the_morning_rollover(self, mock_score, mock_feeds, tmp_vote):
        """05:15 scores tonight. Last night's file stays until classify."""
        cfg, state = self._cfg(), {"seen_guids": []}
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "up"}
        mock_feeds.return_value = self._bull(4, "n")
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=_WEEKDAY_EVE)
        assert state["session_net"] == pytest.approx(2.0)
        assert json.load(open(_w3_path(tmp_vote), encoding="utf-8"))["expires_after_session"] == \
            "2026-08-04|NIGHT"

        morning = datetime(2026, 8, 5, 5, 15, tzinfo=_TPE)
        mock_score.return_value = {"direction": "neutral", "confidence": 0.2, "reason": "flat"}
        mock_feeds.return_value = self._bull(1, "m")
        rss_scorer.check_once(cfg, state, tmp_vote, now=morning)
        assert os.path.exists(_w3_path(tmp_vote))
        due = classification_due(morning, "")
        assert due is not None and due.key == "2026-08-04|NIGHT"

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_friday_vote_survives_monday_morning(self, mock_score, mock_feeds, tmp_vote):
        friday = datetime(2026, 8, 14, 20, 0, tzinfo=_TPE)
        cfg, state = self._cfg(), {"seen_guids": []}
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "up"}
        mock_feeds.return_value = self._bull(4, "f")
        state = rss_scorer.check_once(cfg, state, tmp_vote, now=friday)
        assert json.load(open(_w3_path(tmp_vote), encoding="utf-8"))["expires_after_session"] == \
            "2026-08-14|NIGHT"

        monday = datetime(2026, 8, 17, 8, 0, tzinfo=_TPE)
        mock_score.return_value = {"direction": "neutral", "confidence": 0.2, "reason": "flat"}
        mock_feeds.return_value = self._bull(1, "g")
        rss_scorer.check_once(cfg, state, tmp_vote, now=monday)
        assert os.path.exists(_w3_path(tmp_vote))
        assert json.load(open(_w3_path(tmp_vote), encoding="utf-8"))["expires_after_session"] == \
            "2026-08-14|NIGHT"

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    def test_a_manual_w3_vote_is_never_withdrawn(self, mock_score, mock_feeds, tmp_vote):
        path = _w3_path(tmp_vote)
        with open(path, "w", encoding="utf-8") as f:
            json.dump({"version": 1, "direction": "trending-up", "source": "W3-manual",
                       "expires_after_session": "2026-08-04|NIGHT"}, f)
        mock_score.return_value = {"direction": "neutral", "confidence": 0.2, "reason": "x"}
        mock_feeds.return_value = self._bull(1, "c")
        rss_scorer.check_once(self._cfg(), {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)
        assert os.path.exists(path)

    def test_withdraw_never_raises(self, tmp_path):
        assert rss_scorer.withdraw_w3_vote("", "2026-08-04|NIGHT") is False
        assert rss_scorer.withdraw_w3_vote(
            str(tmp_path / "nope" / "regime_vote.json"), "2026-08-04|NIGHT") is False
        bad = tmp_path / "regime_vote_w3.json"
        bad.write_text("{not json", encoding="utf-8")
        assert rss_scorer.withdraw_w3_vote(
            str(tmp_path / "regime_vote.json"), "2026-08-04|NIGHT") is False
        assert bad.exists()

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    @patch("rss_scorer._gemini_json")
    def test_shadow_is_off_by_default(self, mock_gem, mock_score, mock_feeds, tmp_vote, tmp_path):
        mock_score.return_value = {"direction": "bullish", "confidence": 0.5, "reason": "x"}
        mock_feeds.return_value = self._bull(2, "d")
        log = tmp_path / "news" / "news_log.jsonl"
        state = rss_scorer.check_once(self._cfg(news_log_path=str(log)), {"seen_guids": []},
                                      tmp_vote, now=_WEEKDAY_EVE)
        mock_gem.assert_not_called()
        assert "shadow_session_net" not in state
        rows = _logged_rows(tmp_path / "news")
        assert rows and all("shadow_score" not in r for r in rows)

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    @patch("rss_scorer._gemini_json")
    def test_shadow_is_logged_and_never_votes(self, mock_gem, mock_score, mock_feeds, tmp_vote, tmp_path):
        signal = tmp_path / "bridge" / "signal.json"
        signal.parent.mkdir()
        (signal.parent / "crossmarket_quotes.json").write_text(json.dumps({"quotes": {
            "^TWII": {"pct": -3.2, "quote_time": 1785830400, "fresh": True},
            "^SOX": {"pct": None}}}), encoding="utf-8")
        mock_score.return_value = {"direction": "bearish", "confidence": 0.9, "reason": "crash report"}
        mock_gem.return_value = {"direction": "neutral", "confidence": 0.1, "reason": "already priced"}
        mock_feeds.return_value = self._bull(4, "e")
        log = tmp_path / "news" / "news_log.jsonl"
        cfg = self._cfg(news_log_path=str(log), shadow_score=True, signal_path=str(signal))
        state = rss_scorer.check_once(cfg, {"seen_guids": []}, tmp_vote, now=_WEEKDAY_EVE)
        # Live path unchanged: -2.0 votes down. Shadow is 0 and does not vote.
        assert state["session_net"] == pytest.approx(-2.0)
        assert json.load(open(_w3_path(tmp_vote)))["direction"] == "trending-down"
        assert state["shadow_session_net"] == 0.0 and state["shadow_error"] == ""
        prompt = mock_gem.call_args[0][0]
        assert "^TWII: -3.20%" in prompt and "^SOX" not in prompt and "min ago" in prompt
        rows = _logged_rows(tmp_path / "news")
        assert {r["shadow_score"] for r in rows} == {0.0}
        assert rows[0]["shadow_session_net"] == 0.0 and rows[0]["score"] == -0.9

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    @patch("rss_scorer._gemini_json")
    def test_shadow_api_failure_never_touches_the_live_score(self, mock_gem, mock_score, mock_feeds,
                                                            tmp_vote):
        mock_score.return_value = {"direction": "bullish", "confidence": 1.0, "reason": "up"}
        mock_gem.side_effect = rss_scorer.GeminiAPIError(429, "rate limited")
        mock_feeds.return_value = self._bull(4, "f")
        state = rss_scorer.check_once(self._cfg(shadow_score=True), {"seen_guids": []}, tmp_vote,
                                      now=_WEEKDAY_EVE)
        assert state["session_net"] == pytest.approx(2.0)
        assert os.path.exists(_w3_path(tmp_vote))
        assert "429" in state["shadow_error"] and state["shadow_session_net"] == 0.0

    def test_shadow_setting_must_be_literal_true(self):
        on = rss_scorer.get_news_config({"news": {"rss_shadow_score": True}})
        assert on["shadow_score"] is True
        for value in ("true", 1, "yes", None):
            assert rss_scorer.get_news_config({"news": {"rss_shadow_score": value}})["shadow_score"] is False

    @patch("rss_scorer.fetch_all_feeds")
    @patch("rss_scorer.score_article")
    @patch("rss_scorer._gemini_json")
    def test_shadow_uses_the_same_volume_scaling(self, mock_gem, mock_score, mock_feeds, tmp_vote):
        n = 2 * rss_scorer.REF_STORIES_PER_RUN                    # busy run: scale 0.5
        mock_feeds.return_value = [_make_article(f"v{i}", f"distinct story number {i}") for i in range(n)]
        mock_score.return_value = {"direction": "bearish", "confidence": 1.0, "reason": "x"}
        mock_gem.return_value = {"direction": "bearish", "confidence": 1.0, "reason": "x"}
        state = rss_scorer.check_once(self._cfg(shadow_score=True), {"seen_guids": []}, tmp_vote,
                                      now=_WEEKDAY_EVE)
        assert state["shadow_session_net"] == pytest.approx(state["session_net"])
        assert state["session_net"] == pytest.approx(-0.5 * rss_scorer.REF_STORIES_PER_RUN)


def test_l4_log_weekend_row_and_matched_title(tmp_path, capsys):
    from src.news.pipeline import (
        GeminiEventClassifier, LexicalFallbackEmbedder, NewsSignalPipeline, load_pipeline_config,
    )
    import rss_news_log
    p_cfg = load_pipeline_config()
    title = "Exclusive-Nvidia's accounting is a focus of US SEC investigation"
    articles = [
        {"guid": "g1", "title": title, "summary": "s", "source": "Reuters",
         "link": "https://www.reuters.com/nvda-1", "published_dt": _WEEKDAY_EVE},
        {"guid": "g2", "title": title, "summary": "s", "source": "Bloomberg",
         "link": "https://www.bloomberg.com/nvda-2", "published_dt": _WEEKDAY_EVE},
    ]
    pipe = NewsSignalPipeline(
        p_cfg, embedder=LexicalFallbackEmbedder(64),
        classifier=GeminiEventClassifier(
            p_cfg, api_key="fake",
            transport=lambda _p: json.dumps({
                "event_id": "x", "is_duplicate": False, "is_price_recap_only": False,
                "has_new_fact_delta": True, "category": "GOVERNANCE_REGULATORY",
                "entities": ["NVDA"], "direction": "BEARISH", "materiality": 5,
                "horizon": "MULTI_DAY", "source_tier": 1, "mention_count": 1,
                "summary_one_line": "SEC probe.",
            }),
        ),
    )
    log = tmp_path / "news" / "news_log.jsonl"
    cfg = {
        "feeds": ["https://example.com/rss"], "interval_minutes": 30,
        "state_file": str(tmp_path / "state.json"), "news_log_path": str(log),
        "gemini_api_key": "fake-key", "discord_webhook_url": "", "discord_mode": "off",
        "pipeline_v2": "live", "filter_config": "", "emit_risk_off": False,
        "embedding_provider": "lexical", "rss_model": "",
    }
    with patch("rss_scorer.fetch_all_feeds", return_value=articles), \
         patch("rss_scorer._build_v2_pipeline", return_value=pipe):
        rss_scorer.check_once(cfg, {"seen_guids": []}, str(tmp_path / "vote.json"), now=_WEEKDAY_EVE)
    line = next(ln for ln in capsys.readouterr().out.splitlines() if ln.startswith("    L4 "))
    assert "VOTE_BEARISH" in line and "M5" in line and "T1" in line and "BEARISH" in line
    assert "/" in line and "Nvidia" in line
    raw = rss_news_log.log_files(rss_news_log.default_raw_path(str(log)))
    rows = [json.loads(x) for x in Path(raw[0]).read_text(encoding="utf-8").splitlines()]
    dup = next(r for r in rows if r["pipeline_stage"] == "l2_duplicate")
    assert dup["similarity"] == 1.0 and dup["matched_title"]
    saturday = datetime(2026, 11, 14, 12, 0, tzinfo=_TPE)
    state_path = tmp_path / "bridge" / "rss_scorer_state.json"
    state_path.parent.mkdir(parents=True)
    held = "held: no session for 2026-11-14|NIGHT; votes held for 2026-11-16|NIGHT"
    with patch("rss_scorer.fetch_all_feeds", return_value=[]):
        rss_scorer._recorded_pass(
            {**cfg, "state_file": str(state_path), "pipeline_v2": "off"},
            {"session_net": 1.25, "last_fetched": 40}, "", str(state_path), now=saturday,
        )
    row = json.loads((state_path.parent / "runs" / "W3.jsonl").read_text(encoding="utf-8").splitlines()[-1])
    assert row["result"].startswith("fetched 0 | ") and row["result"].endswith(held)
    log_line = rss_scorer._loop_log_line(saturday, {"last_articles_scored": 7, "last_net_score": 1.25})
    assert log_line.endswith("scored 7 | net +1.25 | " + held)
    assert "held" not in rss_scorer._loop_log_line(_WEEKDAY_EVE, {})
