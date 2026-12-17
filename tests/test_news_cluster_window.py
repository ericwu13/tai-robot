"""Cluster window, frozen anchor, and one JSON retry. Stub embedders only."""
import io
import json
import logging
import math
from datetime import timedelta

import pytest

from src.news.pipeline import (
    ClassifierConfig, DedupDecision, Embedder, EventCluster, GeminiEventClassifier,
    IncrementalEventClusterer, NewsSignalPipeline, PreFilterResult, cosine_similarity,
    load_pipeline_config,
)
from src.news.pipeline.config import _build_config
from tests import test_news_pipeline as ntp

import backfill_news_v2  # noqa: E402

_SEC = "Exclusive-Nvidia's accounting is a focus of US SEC investigation"
_NOW = ntp._FIXED_NOW


def _at(cos: float) -> list[float]:
    return [cos, math.sqrt(1.0 - cos * cos)]

class _Vec(Embedder):
    name, is_semantic = "vec", True

    def __init__(self, vecs):
        self.v, self.i = [list(x) for x in vecs], 0

    def embed_texts(self, texts):
        out = [list(self.v[min(self.i + n, len(self.v) - 1)]) for n in range(len(texts))]
        self.i += len(texts)
        return out

def _pair(title, when, n, source="Reuters", tier=1):
    url = f"https://news.example.com/i/{n}"
    art = {"guid": f"g{n}", "title": title, "summary": "TSMC NVDA", "source": source,
           "link": url, "published_dt": when}
    return art, PreFilterResult(True, "", title, "TSMC NVDA", url, tier)

def _cl(vecs):
    return IncrementalEventClusterer(load_pipeline_config(), embedder=_Vec(vecs))

def _cl_semantic_093(vecs):
    """SEMANTIC_SIMILARITY at 0.93, built in memory so the bundled yaml cannot move it."""
    cfg = _build_config(
        {"dedup": {"cosine_threshold": 0.93, "embedding_task_type": "SEMANTIC_SIMILARITY"}},
        "semantic-0.93",
    )
    return IncrementalEventClusterer(cfg, embedder=_Vec(vecs))

def _pipe(transport, vec=None):
    cfg = load_pipeline_config()
    return NewsSignalPipeline(
        cfg, embedder=_Vec([vec or [1.0, 0.0]]),
        classifier=GeminiEventClassifier(cfg, api_key="k", transport=transport),
    )


def _art(title, guid, link, source="Reuters"):
    return ntp._art(title, source=source, guid=guid, link=link)


def test_semantic_chain_expires_from_first_seen():
    clusterer, spans = _cl([[1.0, 0.0]]), {}
    for i in range(25):
        when = _NOW + timedelta(minutes=30 * i)
        dec = clusterer.process_batch([_pair(f"Wire {i:02d} nvidia sec qx{i}", when, i)], now=when)[0]
        spans.setdefault(dec.cluster_id, [when, when])[1] = when
    widths = [end - begin for begin, end in spans.values()]
    assert len(spans) == 3 and max(widths) >= timedelta(hours=3, minutes=30)
    assert all(w <= timedelta(hours=4) for w in widths)


def test_anchor_rejects_drifted_topic_after_merges():
    origin, step, far = [1.0, 0.0], _at(0.95), _at(0.866)
    assert cosine_similarity(step, origin) == pytest.approx(0.95)
    clusterer = _cl_semantic_093([origin, *([step] * 5), far])
    decisions = [
        clusterer.process_batch([_pair(f"Catalyst {i} alpha{i} beta{i}", _NOW + timedelta(minutes=i), i)],
                                now=_NOW + timedelta(minutes=i))[0]
        for i in range(7)
    ]
    assert all(d.is_duplicate for d in decisions[1:6])
    original = next(c for c in clusterer.active if c.mention_count == 6)
    assert cosine_similarity(far, original.anchor) == pytest.approx(0.866)
    assert cosine_similarity(far, original.centroid) >= 0.93
    assert decisions[-1].needs_llm and not decisions[-1].is_duplicate
    assert decisions[-1].cluster_id != original.cluster_id


def test_anchor_round_trip_and_old_sidecar_uses_centroid():
    clusterer = _cl([[1.0, 0.0]])
    clusterer.process_batch([_pair("First nvidia sec wire", _NOW, 1)], now=_NOW)
    saved = clusterer.to_dict()["active"][0]
    assert saved["anchor"]
    again = _cl([[1.0, 0.0]])
    again.load_dict({"version": 1, "active": [saved], "archived": []})
    assert again.active[0].anchor == saved["anchor"]
    far = _at(0.50)
    old = dict(saved, centroid=list(far))
    old.pop("anchor")
    assert EventCluster.from_dict(old).anchor is None
    follower = _cl([far])
    follower.load_dict({"version": 1, "active": [old], "archived": []})
    dec = follower.process_batch([_pair("Later wording zeta", _NOW, 2)], now=_NOW)[0]
    assert dec.is_duplicate and dec.dup_method == "semantic" and dec.cluster_id == old["cluster_id"]


def test_unparsable_first_seen_expires():
    clusterer = _cl([[1.0, 0.0]])
    clusterer.process_batch([_pair("Nvidia sec wire", _NOW, 1)], now=_NOW)
    cluster = clusterer.active[0]
    cluster.first_seen_at, cluster.last_seen_at = "not-a-timestamp", _NOW.isoformat()
    clusterer.expire_windows(_NOW + timedelta(minutes=5))
    assert cluster.cluster_id not in {c.cluster_id for c in clusterer.active + clusterer.archived}


def test_unterminated_json_retries_once_then_classifies():
    calls = []

    def transport(_p):
        calls.append(1)
        return '{"category":' if len(calls) == 1 else ntp._valid_event_json()

    report = _pipe(transport).run([_art(_SEC, "r1", "https://reuters.com/sec-1")], now=_NOW)
    assert len(calls) == 2 and report.l3_succeeded == 1 and report.passed_count == 1


def test_always_bad_json_evicts_cluster_so_later_article_needs_llm():
    calls = []
    pipe = _pipe(lambda _p: calls.append(1) or '{"category":')
    report = pipe.run([_art(_SEC, "b1", "https://reuters.com/sec-1")], now=_NOW)
    assert len(calls) == 2 and report.l3_succeeded == 0 and report.passed_count == 0 and pipe.clusterer.active == []
    pipe.classifier._transport = lambda _p: ntp._valid_event_json()
    later = pipe.run(
        [_art("Fed Chair Warsh hikes rates 25 bps as 10-year Treasury yield tops 5.0%",
              "b2", "https://bloomberg.com/fed-1", source="Bloomberg Markets")],
        now=_NOW + timedelta(minutes=30),
    )
    assert later.l2_duplicate_count == 0 and later.l3_attempted == 1 and later.l3_succeeded == 1


def test_bad_enum_is_not_retried_and_unclassified_cluster_is_evicted():
    calls = []
    pipe = _pipe(lambda _p: calls.append(1) or ntp._valid_event_json(category="NOT_A_CATEGORY"))
    report = pipe.run([_art(_SEC, "e1", "https://reuters.com/sec-1")], now=_NOW)
    assert len(calls) == 1 and report.l3_succeeded == 0 and report.passed_count == 0
    assert pipe.clusterer.active == []


def test_classified_cluster_is_not_evicted_when_reclassification_fails():
    state = {"bad": False, "n": 0}

    def transport(_p):
        state["n"] += 1
        return "{" if state["bad"] else ntp._valid_event_json()

    pipe = _pipe(transport)
    assert pipe.run([_art("美國SEC傳啟動輝達會計審查", "t3", "https://etoday.com/1", source="ETtoday財經雲")], now=_NOW).l3_succeeded == 1
    assert pipe.clusterer.active[0].classified_category == "GOVERNANCE_REGULATORY"
    state.update(bad=True, n=0)
    second = pipe.run([_art(_SEC, "t1", "https://reuters.com/sec-2")], now=_NOW + timedelta(minutes=15))
    assert second.l2_tier_upgraded_count == 1 and state["n"] == 2 and second.l3_succeeded == 0
    assert second.passed_count == 0 and len(pipe.clusterer.active) == 1
    assert pipe.clusterer.active[0].classified_category == "GOVERNANCE_REGULATORY"
    assert pipe.clusterer.active[0].source_tier == 3

    # A later Tier-1 wire story can still upgrade and route the cluster
    state.update(bad=False, n=0)
    third = pipe.run(
        [_art(_SEC, "t1_b", "https://bloomberg.com/sec-3", source="Bloomberg Markets")],
        now=_NOW + timedelta(minutes=30),
    )
    assert third.l2_tier_upgraded_count == 1
    assert third.l3_attempted == 1 and third.l3_succeeded == 1 and third.passed_count == 1
    assert pipe.clusterer.active[0].source_tier == 1
    assert pipe.clusterer.active[0].routed is True


def test_tier3_upgrade_api_error_reverts_tier_so_retry_routes():
    from src.news.pipeline import ClassifierAPIError

    state = {"fail": False}

    def transport(_p):
        if state["fail"]:
            raise ClassifierAPIError(503, "unavailable")
        return ntp._valid_event_json()

    pipe = _pipe(transport)
    first = pipe.run(
        [_art("美國SEC傳啟動輝達會計審查", "t3", "https://etoday.com/1", source="ETtoday財經雲")],
        now=_NOW,
    )
    assert first.l3_succeeded == 1 and first.passed_count == 0

    state["fail"] = True
    reuters = _art(_SEC, "t1", "https://reuters.com/sec-2", source="Reuters")
    second = pipe.run([reuters], now=_NOW + timedelta(minutes=15))
    assert second.api_error is not None and second.passed_count == 0
    assert "t1" not in second.safe_seen_guids
    assert pipe.clusterer.active[0].source_tier == 3

    # Retrying the same Reuters article after 503 recovery upgrades and routes
    state["fail"] = False
    third = pipe.run([reuters], now=_NOW + timedelta(minutes=30))
    assert third.l2_tier_upgraded_count == 1 and third.l3_succeeded == 1 and third.passed_count == 1
    assert pipe.clusterer.active[0].source_tier == 1 and pipe.clusterer.active[0].routed is True


def _urlopen(monkeypatch, bodies, sink=None):
    calls = {"n": 0}

    class _Body(io.BytesIO):
        def __enter__(self):
            return self
        def __exit__(self, *_a):
            return False

    def fake(req, timeout=None):
        calls["n"] += 1
        if sink is not None:
            sink["body"] = json.loads(req.data.decode())
        return _Body(json.dumps(bodies[calls["n"] - 1]).encode())
    monkeypatch.setattr("src.news.pipeline.classifier.urllib.request.urlopen", fake)
    return calls


def _cand(text, finish):
    return {"candidates": [{"finishReason": finish, "content": {"parts": [{"text": text}]}}]}


def _dec():
    return DedupDecision(
        {"guid": "g", "title": _SEC, "source": "Reuters"},
        PreFilterResult(True, "", _SEC, "SEC probe.", "https://news.example.com/sec", 1),
        "cluster_x", False, "", 0.0, 1, 1,
    )


def test_generation_config_uses_temperature_zero_and_minimal_thinking(monkeypatch):
    valid, sink = ntp._valid_event_json(), {}
    _urlopen(monkeypatch, [_cand(valid, "STOP")], sink)
    text, finish = GeminiEventClassifier(load_pipeline_config(), api_key="k")._call_gemini("classify")
    gen = sink["body"]["generationConfig"]
    assert (text, finish) == (valid, "STOP")
    assert gen["temperature"] == 0 and gen["responseMimeType"] == "application/json"
    assert gen["maxOutputTokens"] == 8192 and gen["thinkingConfig"] == {"thinkingLevel": "minimal"}
    assert ClassifierConfig().max_output_tokens == _build_config({}, "mem").classifier.max_output_tokens == 8192


def test_max_tokens_finish_retries_once(monkeypatch):
    valid = ntp._valid_event_json()
    calls = _urlopen(monkeypatch, [_cand("{", "MAX_TOKENS"), _cand(valid, "STOP")])
    ev, err = GeminiEventClassifier(load_pipeline_config(), api_key="k").classify(_dec())
    assert calls["n"] == 2 and err == "" and ev is not None


def test_max_tokens_with_bad_enum_is_not_retried():
    calls, bad = [], ntp._valid_event_json(category="NOT_A_CATEGORY")
    clf = GeminiEventClassifier(load_pipeline_config(), api_key="k", transport=lambda _p: calls.append(1) or (bad, "MAX_TOKENS"))
    ev, err = clf.classify(_dec())
    assert len(calls) == 1 and ev is None and err.startswith("invalid category")


def test_dry_run_embedder_override_matches_live_and_summary_names_it():
    resolve = backfill_news_v2.resolve_embedder_override
    assert resolve("", "") == "" and resolve("lexical", "gemini") == "lexical" and resolve("", "gemini") == "gemini"
    text = backfill_news_v2.format_summary(backfill_news_v2.BackfillResult(embedder_used="gemini"), dry_run=True)
    assert "Embedder used" in text and "gemini" in text


# ── Bundled yaml is CLUSTERING @ 0.82. The 0.93 cases pin that cutoff themselves. ──

def test_bundled_config_is_clustering_0_82_and_payload_uses_it():
    cfg = load_pipeline_config()
    assert cfg.dedup.cosine_threshold == 0.82
    assert cfg.dedup.embedding_task_type == "CLUSTERING"
    from src.news.pipeline.dedup import GeminiEmbedder, build_embedder
    emb = build_embedder(cfg.dedup, api_key="k")
    assert emb.task_type == "CLUSTERING" and emb.name == "gemini"
    assert GeminiEmbedder("k", task_type="SEMANTIC_SIMILARITY").name == "gemini_semantic_similarity"
    seen = {}

    class _Resp(io.BytesIO):
        def __enter__(self):
            return self

        def __exit__(self, *a):
            return False

    def _fake_urlopen(req, timeout=0):
        seen.update(json.loads(req.data))
        return _Resp(json.dumps({"embeddings": [{"values": [1.0, 0.0]}]}).encode())

    import urllib.request
    orig, urllib.request.urlopen = urllib.request.urlopen, _fake_urlopen
    try:
        emb.embed_texts(["x"])
    finally:
        urllib.request.urlopen = orig
    assert seen["requests"][0]["taskType"] == "CLUSTERING"
    with pytest.raises(ValueError):
        _build_config({"dedup": {"embedding_task_type": "RETRIEVAL_QUERY"}}, "t")


def test_gemini_embedder_rejects_unknown_task_type():
    from src.news.pipeline.dedup import GeminiEmbedder
    with pytest.raises(ValueError):
        GeminiEmbedder("k", task_type="RETRIEVAL_QUERY")
    emb = GeminiEmbedder("k", task_type=" clustering ")
    assert emb.task_type == "CLUSTERING" and emb.name == "gemini"


def test_cosine_threshold_without_task_type_warns_once_and_keeps_values(caplog):
    msg = ("cosine_threshold set without embedding_task_type; "
           "defaulting to SEMANTIC_SIMILARITY, which expects ~0.93")
    with caplog.at_level(logging.WARNING, logger="src.news.pipeline.config"):
        cfg = _build_config({"dedup": {"cosine_threshold": 0.82}}, "custom.yaml")
    assert cfg.dedup.cosine_threshold == pytest.approx(0.82)
    assert cfg.dedup.embedding_task_type == "SEMANTIC_SIMILARITY"
    assert [r.getMessage() for r in caplog.records] == [msg]
    caplog.clear()
    with caplog.at_level(logging.WARNING, logger="src.news.pipeline.config"):
        both = _build_config(
            {"dedup": {"cosine_threshold": 0.82, "embedding_task_type": "CLUSTERING"}},
            "custom.yaml",
        )
        load_pipeline_config()
    assert both.dedup.embedding_task_type == "CLUSTERING"
    assert both.dedup.cosine_threshold == pytest.approx(0.82)
    assert caplog.records == []


@pytest.mark.parametrize("cos,dup", [(0.92, False), (0.93, True), (0.931, True)])
def test_semantic_cutoff_boundary_0_93(cos, dup):
    clusterer = _cl_semantic_093([[1.0, 0.0], _at(cos)])
    clusterer.process_batch([_pair("Seed story alpha", _NOW, 1)], now=_NOW)
    dec = clusterer.process_batch([_pair("Other wording omega", _NOW, 2)], now=_NOW)[0]
    assert dec.is_duplicate is dup and (dec.dup_method == "semantic") is dup


@pytest.mark.parametrize("cos,dup", [(0.81, False), (0.82, True), (0.821, True)])
def test_clustering_cutoff_boundary_0_82(cos, dup):
    assert cosine_similarity(_at(0.82), [1.0, 0.0]) >= 0.82
    clusterer = _cl([[1.0, 0.0], _at(cos)])
    clusterer.process_batch([_pair("Seed story alpha", _NOW, 1)], now=_NOW)
    dec = clusterer.process_batch([_pair("Other wording omega", _NOW, 2)], now=_NOW)[0]
    assert dec.is_duplicate is dup and (dec.dup_method == "semantic") is dup


def test_near_miss_similarity_keeps_four_decimals():
    # 0.9296 is under the 0.93 cutoff but rounds to 0.930 at 3 decimals.
    raw = cosine_similarity(_at(0.9296), [1.0, 0.0])
    assert raw < 0.93 and round(raw, 3) != round(raw, 4)
    clusterer = _cl_semantic_093([[1.0, 0.0], _at(0.9296)])
    clusterer.process_batch([_pair("Seed story alpha", _NOW, 1)], now=_NOW)
    dec = clusterer.process_batch([_pair("Other wording omega", _NOW, 2)], now=_NOW)[0]
    assert not dec.is_duplicate
    assert dec.similarity == round(raw, 4)


def test_regression_different_story_at_sem_0_92_reaches_l3():
    # 0335ae61: national-fund TSMC buying was merged into a semiconductor-ETF
    # seed under CLUSTERING 0.82. A distinct story at SEM 0.92 must stay new.
    clusterer = _cl_semantic_093([[1.0, 0.0], _at(0.92)])
    a = clusterer.process_batch([_pair("台股半導體ETF受益人10月來增逾4成", _NOW, 1)], now=_NOW)[0]
    b = clusterer.process_batch([_pair("選前最後一天…國安基金砸300億買台積台股黑翻紅", _NOW, 2)], now=_NOW)[0]
    assert not b.is_duplicate and b.needs_llm and b.cluster_id != a.cluster_id


def test_exact_title_repeat_drops_without_embedding_even_below_cutoff():
    vecs = _Vec([[1.0, 0.0], [0.0, 1.0]])
    clusterer = IncrementalEventClusterer(load_pipeline_config(), embedder=vecs)
    first = clusterer.process_batch([_pair("國安基金狂敲台積 台股尾盤翻紅", _NOW, 1)], now=_NOW)[0]
    rep = clusterer.process_batch(
        [_pair("國安基金狂敲台積！台股尾盤翻紅", _NOW + timedelta(hours=1), 2, source="UDN", tier=2)],
        now=_NOW + timedelta(hours=1),
    )[0]
    assert rep.is_duplicate and rep.dup_method == "title_key" and rep.similarity == 1.0
    assert rep.cluster_id == first.cluster_id and vecs.i == 1  # repeat never embedded


def test_mode_switch_never_compares_clustering_vectors():
    from src.news.pipeline.dedup import GeminiEmbedder
    old = _cl([[1.0, 0.0]])
    old.embedder.name = GeminiEmbedder("", task_type="CLUSTERING").name
    old.process_batch([_pair("Seed story alpha", _NOW, 1)], now=_NOW)
    saved = old.to_dict()
    assert saved["active"][0]["embedder_name"] == "gemini"
    new = _cl([[1.0, 0.0]])
    new.embedder.name = GeminiEmbedder("", task_type="SEMANTIC_SIMILARITY").name
    new.load_dict(saved)
    dec = new.process_batch([_pair("Other wording omega", _NOW + timedelta(minutes=5), 2)],
                            now=_NOW + timedelta(minutes=5))[0]
    assert not dec.is_duplicate and dec.cluster_id != saved["active"][0]["cluster_id"]
    old_cluster = next(c for c in new.active if c.cluster_id == saved["active"][0]["cluster_id"])
    assert old_cluster.centroid == saved["active"][0]["centroid"]  # never blended across types
    later = _NOW + timedelta(hours=6)
    dec2 = new.process_batch([_pair("Third wording sigma", later, 3)], now=later)[0]
    assert dec2.prior_event is not None  # follow-up context comes from the same-type cluster
    assert dec2.prior_event.prior_cluster_id == dec.cluster_id != saved["active"][0]["cluster_id"]


def _burst(clusterer):
    """Seed, a JSON restart, then 16 Tier-1 merges that evict the seed's keys first."""
    seed = clusterer.process_batch([_pair("國安基金狂敲台積 台股尾盤翻紅", _NOW, 0, tier=2)], now=_NOW)[0]
    clusterer.load_dict(json.loads(json.dumps(clusterer.to_dict())))
    later = _NOW + timedelta(minutes=30)
    words = "alpha bravo charlie delta echo foxtrot golf hotel india juliet kilo lima mike nova oscar papa".split()
    burst = [_pair(f"{w} wire {w} story {i} {w}", later, i + 1) for i, w in enumerate(words)]
    burst.append(_pair("國安基金狂敲台積！台股尾盤翻紅", later, 99, source="UDN", tier=2))
    burst.append(_pair("Different story entirely omega", later, 98, source="UDN", tier=2))
    return seed.cluster_id, clusterer.process_batch(burst, now=later)


def test_prepass_stage1_hit_survives_key_cap_eviction_in_same_batch():
    clusterer = _cl([[1.0, 0.0]] * 17 + [[0.0, 1.0]])
    seed, decs = _burst(clusterer)
    assert all(d.is_duplicate and d.cluster_id == seed for d in decs[:16])
    rep = decs[16]
    assert rep.is_duplicate and rep.dup_method == "title_key" and rep.cluster_id == seed
    assert clusterer.embedder.i == 18  # seed + 16 + the distinct story; the repeat is never embedded


def test_distinct_story_in_burst_stays_new_and_every_cluster_has_a_vector():
    clusterer = _cl([[1.0, 0.0]] * 17 + [[0.0, 1.0]])
    other = _burst(clusterer)[1][17]
    assert not other.is_duplicate and other.needs_llm
    assert all(c.embedder_name == "vec" and c.anchor for c in clusterer.active)
