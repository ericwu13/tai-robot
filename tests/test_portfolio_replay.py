"""Replay PortfolioCoordinator from JSONL fixtures and match expected outputs."""

from __future__ import annotations

from pathlib import Path

import pytest

from tests.helpers.portfolio_replay import FIXTURE_ROOT, list_cases, replay_case

CASES = list_cases()


@pytest.mark.parametrize("case_dir", CASES, ids=[p.name for p in CASES])
def test_replay_fixture_matches_expected(case_dir: Path, tmp_path, monkeypatch):
    result = replay_case(case_dir, tmp_path, monkeypatch)
    assert result.actual == result.expected, (
        f"{case_dir.name} replay drifted from expected.jsonl\n"
        f"actual={result.actual}\nexpected={result.expected}"
    )


def test_auto_restart_matching_oi_resumes(tmp_path, monkeypatch):
    result = replay_case(FIXTURE_ROOT / "auto_restart_flat", tmp_path, monkeypatch)
    assert result.start_results[0] == "started"
    assert "resumed" in result.start_results
    assert result.coord.current_real_net_qty == 0
    assert result.coord.guard.halted is False


def test_oi_mismatch_restart_halts(tmp_path, monkeypatch):
    result = replay_case(FIXTURE_ROOT / "restart_oi_mismatch", tmp_path, monkeypatch)
    assert result.start_results[-1] == "halted"
    assert result.coord.guard.halted is True
    assert result.coord.current_real_net_qty == 1


def test_vote_event_writes_w2_file(tmp_path, monkeypatch):
    case = FIXTURE_ROOT / "auto_restart_flat"
    events = [
        {"t": "2026-12-18T17:00", "e": "vote", "w2": "down"},
    ]
    replay_case(case, tmp_path, monkeypatch, events=events)
    vote = tmp_path / "votes" / "regime_vote_w2.json"
    assert vote.is_file()
    text = vote.read_text(encoding="utf-8")
    assert "trending-down" in text
