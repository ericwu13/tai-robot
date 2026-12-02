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
        assert root in _STDLIB or name in {
            "src.news.pipeline.router", "src.news.pipeline.dedup",
        }, name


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
    from scripts.news_bridge.replay_outlet_map import _OUTLET_ALIASES as replay_aliases
    from src.news.pipeline.dedup import _OUTLET_ALIASES as live_aliases
    assert replay_aliases is live_aliases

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


def _router():
    from types import SimpleNamespace

    from src.news.pipeline.router import RouterConfig, SignalRouter, SourceTierConfig

    return SignalRouter(SimpleNamespace(
        router=RouterConfig(),
        source_tiers=SourceTierConfig(),
        classifier=SimpleNamespace(min_materiality_pass=4),
    ))


def test_reloaded_anue_headline_does_not_gain_an_outlet():
    """Master stored the flash headline. Reloading that article must not add a family key."""
    from src.news.pipeline.dedup import EventCluster, _remember_outlet

    article = {"title": "鉅亨速報 - 台積電法說會", "source": "Anue鉅亨"}
    loaded = EventCluster.from_dict({
        "cluster_id": "legacy-anue",
        "source_tier": 2,
        "outlets": ["台積電法說會", "聯發科上修展望"],
        "full_weight": 0.85,
        "applied_weight": 0.5667,
        "routed": True,
    })
    assert loaded is not None
    router = _router()
    before = router.breadth_multiplier(len(loaded.outlets))
    assert before == pytest.approx(0.6667, abs=5e-5)
    _remember_outlet(loaded, article)
    after = router.breadth_multiplier(len(loaded.outlets))
    # Master already has '台積電法說會' and stays at 2. 3 outlets would move
    # 0.6667 -> 0.8333, and 0.85 * that gap is +0.1416 on the applied weight.
    assert len(loaded.outlets) <= 2
    assert after == pytest.approx(before)
    delta = round(loaded.full_weight * after - loaded.applied_weight, 4)
    assert delta <= 0


def test_reloaded_legacy_count_never_exceeds_master():
    """Random saved master-keys, then the same articles again: branch count <= master."""
    import random

    from scripts.news_bridge.replay_outlet_map import master_outlet_key
    from src.news.pipeline.dedup import EventCluster, _MAX_CLUSTER_URLS, _remember_outlet

    rng = random.Random(368)
    sources = [
        "Anue鉅亨", "Bloomberg Markets", "Bloomberg", "Yahoo股市", "Yahoo新聞",
        "UDN", "經濟日報", "CNBC", "Reuters", "All News", "ETtoday", "",
    ]
    tails = [
        "台積電法說會", "聯發科上修展望", "report", "Bloomberg", "CNBC",
        "Reuters", "FT", "AP", "",
    ]

    def article() -> dict:
        tail = rng.choice(tails)
        title = f"headline - {tail}" if tail else "no separator here"
        return {"title": title, "source": rng.choice(sources)}

    articles = [article() for _ in range(40)]
    saved: list[str] = []
    for art in articles[:16]:
        key = master_outlet_key(art)
        if key and key not in saved:
            saved.append(key)
    saved = saved[:_MAX_CLUSTER_URLS]
    loaded = EventCluster.from_dict({
        "cluster_id": "prop", "source_tier": 2, "outlets": list(saved),
    })
    assert loaded is not None
    master = list(saved)
    for art in articles:
        key = master_outlet_key(art)
        if key and key not in master:
            master.append(key)
            del master[:-_MAX_CLUSTER_URLS]
        _remember_outlet(loaded, art)
        assert len(loaded.outlets) <= len(master)


def test_empty_l1_run_still_decays_the_session_net():
    from src.news.pipeline.router import ema_decay_for
    from scripts.news_bridge.replay_outlet_map import replay_rows

    t1 = "2026-11-06T09:00:00+08:00"
    t2 = "2026-11-06T09:30:00+08:00"
    t3 = "2026-11-06T10:00:00+08:00"
    raw = [
        {"scored_at": t1, "cluster_id": "c1", "title": "Story - CNBC", "source": "CNBC"},
        {"scored_at": t2, "title": "dropped at L1", "source": "CNBC"},
        {"scored_at": t3, "cluster_id": "c1", "title": "Story - CNBC", "source": "CNBC"},
    ]
    log = [{
        "scored_at": t1,
        "v2": {"event_id": "c1", "direction": "BULLISH", "materiality": 5,
               "source_tier": 1, "passed": True},
    }]
    report = replay_rows(raw, log)
    assert [run["scored_at"] for run in report["runs"]] == [t1, t2, t3]
    decay = ema_decay_for(10.0, 30.0)
    old = [run["old"]["session_net"] for run in report["runs"]]
    assert old[1] == pytest.approx(round(old[0] * decay, 4))
    assert old[2] == pytest.approx(round(old[1] * decay, 4))


def test_log_mismatch_checks_session_net_and_since_limits_the_gate(tmp_path, capsys):
    import json

    from scripts.news_bridge.replay_outlet_map import main, replay_rows

    stamp = "2026-11-06T09:00:00+08:00"
    later = "2026-11-26T09:00:00+08:00"
    raw = [
        {"scored_at": stamp, "cluster_id": "c1", "title": "Story - CNBC", "source": "CNBC"},
        {"scored_at": later, "cluster_id": "c2", "title": "Other - CNBC", "source": "CNBC"},
    ]
    log = [
        {"scored_at": stamp, "run_net": 0.5, "session_net": 9.9,
         "v2": {"event_id": "c1", "direction": "BULLISH", "materiality": 5,
                "source_tier": 1, "passed": True}},
        {"scored_at": later, "run_net": 0.5, "session_net": 9.9,
         "v2": {"event_id": "c2", "direction": "BULLISH", "materiality": 5,
                "source_tier": 1, "passed": True}},
    ]
    report = replay_rows(raw, log)
    assert report["log_mismatch"]
    assert any(row.get("logged_session_net") == 9.9 for row in report["log_mismatch"])

    raw_path = tmp_path / "raw.jsonl"
    log_path = tmp_path / "log.jsonl"
    raw_path.write_text("".join(json.dumps(row) + "\n" for row in raw), encoding="utf-8")
    log_path.write_text("".join(json.dumps(row) + "\n" for row in log), encoding="utf-8")
    # The early mismatch is outside the window; the later one is inside it.
    code = main(["--raw", str(raw_path), "--log", str(log_path),
                 "--since", "2026-11-25T05:00+08:00"])
    err = capsys.readouterr().err
    assert code == 1
    assert "GATE1 FAIL" in err
    # Both mismatches are before this instant, so the window is clean.
    assert main(["--raw", str(raw_path), "--log", str(log_path),
                 "--since", "2026-11-27T05:00+08:00"]) == 0
