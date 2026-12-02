"""Outlet-key map (#368). Synthetic rows only; no news logs."""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_STDLIB = {"argparse", "json", "re", "sys", "datetime", "types", "__future__"}


def test_replay_imports_the_router_only():
    """The offline replay must not import dedup, the yaml loader, or a model."""
    path = Path(__file__).resolve().parents[1] / "scripts" / "news_bridge" / "replay_outlet_map.py"
    tree = ast.parse(path.read_text(encoding="utf-8"))
    modules = []
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            modules.extend(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom) and node.module:
            modules.append(node.module)
    assert modules
    for name in modules:
        root = name.split(".", 1)[0]
        assert root in _STDLIB or name == "src.news.pipeline.router", name


def test_policy_version_stays_p3():
    """A bump would drop standing W3 votes. The map must not do that."""
    from src.news.pipeline.router import SignalRouter

    assert SignalRouter.POLICY_VERSION == "p3"


def test_outlet_key_uses_source_unless_the_feed_is_an_aggregator():
    from src.news.pipeline.dedup import outlet_key

    # Title-only wire (no source) still reads the tail.
    assert outlet_key({"title": "Ban lifted - Reuters"}) == "reuters"
    # Junk All News tails are not publishers.
    assert outlet_key({
        "title": "Jensen Huang may return as Nvidia chief executive - report",
        "source": "All News",
    }) == "all news"
    # A known wire tail on the aggregator feed joins the direct feed.
    via_tail = outlet_key({"title": "Stocks rise - Bloomberg", "source": "All News"})
    via_source = outlet_key({"title": "No separator here", "source": "Bloomberg Markets"})
    assert via_tail == via_source == "bloomberg"
    # Anue flash headlines are one family, not one outlet per headline.
    assert outlet_key({
        "title": "營收速報 - 台積電法說會上修資本支出",
        "source": "Anue鉅亨",
    }) == "anue"
    # Owner-level family merges the spec seeds (flagged in the PR).
    assert outlet_key({"source": "Yahoo股市"}) == outlet_key({"source": "Yahoo新聞"}) == "yahoo"
    assert outlet_key({"source": "經濟日報"}) == outlet_key({"source": "UDN"}) == "udn"
    # Unknown names pass through, lowercased, with the 最新新聞 mark removed.
    assert outlet_key({"source": "CNBC"}) == "cnbc"
    assert outlet_key({"source": "Yahoo股市 - 最新新聞"}) == "yahoo"


def test_anue_flash_headlines_stay_under_full_weight():
    """Reuters plus three Anue 速報 used to be four outlets (full weight)."""
    from src.news.pipeline.config import load_pipeline_config
    from src.news.pipeline.dedup import outlet_key
    from src.news.pipeline.router import SignalRouter

    arts = [
        {"title": "Chip controls tighten - Reuters", "source": "Reuters"},
        {"title": "營收速報 - 台積電上修資本支出", "source": "Anue鉅亨"},
        {"title": "盤中速報 - 聯發科法說優於預期", "source": "Anue鉅亨"},
        {"title": "鉅亨速報 - 鴻海上調出貨展望", "source": "Anue鉅亨"},
    ]
    keys: list[str] = []
    for art in arts:
        key = outlet_key(art)
        if key not in keys:
            keys.append(key)
    mult = SignalRouter(load_pipeline_config()).breadth_multiplier(len(keys))
    assert len(keys) < 4
    assert mult < 1.0


def test_saved_outlet_list_collapses_aliases():
    from src.news.pipeline.dedup import EventCluster

    loaded = EventCluster.from_dict({
        "cluster_id": "legacy",
        "source_tier": 1,
        "outlets": ["bloomberg markets", "bloomberg", "reuters"],
    })
    assert loaded is not None
    assert loaded.outlets == ["bloomberg", "reuters"]
    seeded = EventCluster.from_dict({
        "cluster_id": "seed",
        "representative_source": "Bloomberg Markets",
        "source_tier": 1,
    })
    assert seeded is not None and seeded.outlets == ["bloomberg"]


def test_replay_matches_dedup_and_reports_alias_deltas(tmp_path):
    from scripts.news_bridge.replay_outlet_map import (
        mapped_outlet_key, master_outlet_key, replay_rows, session_key_of,
    )
    from src.news.pipeline.dedup import outlet_key

    assert master_outlet_key({
        "title": "Jensen Huang may return - report", "source": "All News",
    }) == "report"
    samples = [
        {"title": "Ban lifted - Reuters"},
        {"title": "X - report", "source": "All News"},
        {"title": "Stocks rise - Bloomberg", "source": "All News"},
        {"source": "Bloomberg Markets"},
        {"title": "營收速報 - 台積電", "source": "Anue鉅亨"},
        {"source": "Yahoo股市 - 最新新聞"},
        {"source": "經濟日報"},
        {"source": "CNBC"},
        {"title": "No separator here", "source": "ETtoday"},
    ]
    for art in samples:
        assert mapped_outlet_key(art) == outlet_key(art)

    # 05:00 starts the new night key; 04:30 still belongs to the previous one.
    assert session_key_of("2026-11-06T04:30:00+08:00") == "2026-11-05|NIGHT"
    assert session_key_of("2026-11-06T05:00:00+08:00") == "2026-11-06|NIGHT"

    same_raw = [
        {"scored_at": "2026-11-06T09:00:00+08:00", "cluster_id": "c1",
         "title": "Story - CNBC", "source": "CNBC"},
    ]
    same_log = [{
        "scored_at": "2026-11-06T09:00:00+08:00",
        "run_net": 0.5, "session_net": 0.5,
        "v2": {"event_id": "c1", "direction": "BULLISH", "materiality": 5,
               "source_tier": 1, "passed": True},
    }]
    same = replay_rows(same_raw, same_log)
    assert same["outlet_changes"] == []
    assert same["count_increased"] == []
    assert same["vote_diffs"] == []
    assert same["new_vote_without_old"] == []
    assert same["runs"][0]["old"]["run_net"] == pytest.approx(same["runs"][0]["new"]["run_net"])

    split_raw = [
        {"scored_at": "2026-11-06T09:00:00+08:00", "cluster_id": "bb",
         "title": "Markets - Bloomberg Markets", "source": "Bloomberg Markets"},
        {"scored_at": "2026-11-06T09:00:00+08:00", "cluster_id": "bb",
         "title": "Markets - Bloomberg", "source": "Bloomberg"},
    ]
    split_log = [{
        "scored_at": "2026-11-06T09:00:00+08:00",
        "v2": {"event_id": "bb", "direction": "BULLISH", "materiality": 5,
               "source_tier": 1, "passed": True},
    }]
    split = replay_rows(split_raw, split_log)
    assert split["count_increased"] == []
    assert split["outlet_changes"] == [{"cluster_id": "bb", "old": 2, "new": 1}]
    assert split["new_vote_without_old"] == []
