"""Four-layer news signal funnel (Filter -> Deduplicate -> Classify -> Route).

Public entry point :class:`NewsSignalPipeline` coordinates:
- Layer 1: :class:`NewsPreFilter` (hard regex rules, URL/title cleanup, source tiers)
- Layer 2: :class:`IncrementalEventClusterer` (SimHash + O(k) sliding-window centroid
  clustering + 24-48h cross-day archive)
- Layer 3: :class:`GeminiEventClassifier` (strict JSON event taxonomy + delta check)
- Layer 4: :class:`SignalRouter` (source tiering, asymmetric gates, market confirmation)
"""
from __future__ import annotations

import time
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any

from .classifier import (
    ClassifiedEvent,
    ClassifierAPIError,
    GeminiEventClassifier,
    build_classification_prompt,
    parse_classified_event,
)
from .config import (
    DEFAULT_CONFIG_PATH,
    ClassifierConfig,
    DedupConfig,
    PipelineConfig,
    PreFilterConfig,
    RouterConfig,
    SourceTierConfig,
    load_pipeline_config,
)
from .dedup import (
    DedupDecision,
    Embedder,
    EventCluster,
    GeminiEmbedder,
    IncrementalEventClusterer,
    LexicalFallbackEmbedder,
    PriorEventContext,
    build_embedder,
    cosine_similarity,
    hamming_distance,
    normalized_title_key,
    simhash64,
)
from .prefilter import (
    NewsPreFilter,
    PreFilterResult,
    clean_title,
    normalize_url,
    resolve_source_tier,
)
from .router import (
    ACTION_ADVISORY_LOW_TIER,
    ACTION_DROP,
    ACTION_RISK_OFF,
    ACTION_VOTE_BEARISH,
    ACTION_VOTE_BULLISH,
    MarketSnapshot,
    RouteBatchOutcome,
    RoutedSignal,
    SignalRouter,
    check_bearish_market_confirm,
    ema_decay_for,
    load_market_snapshot,
    write_risk_off_signal,
)


@dataclass
class PipelineRunReport:
    """Complete audit + routing result for one pass of the 4-layer funnel."""

    input_count: int
    l1_kept_count: int
    l1_dropped_count: int
    l1_drop_reasons: dict[str, int]
    l2_unique_count: int
    l2_duplicate_count: int
    l2_tier_upgraded_count: int
    l3_attempted: int
    l3_succeeded: int
    l3_schema_failures: int
    api_error: str | None
    classified_items: list[tuple[DedupDecision, ClassifiedEvent]]
    routing: RouteBatchOutcome
    elapsed_ms: float
    embedder_used: str = ""
    embedder_fallback_reason: str = ""
    l1_dropped_samples: list[dict[str, str]] = field(default_factory=list)
    l2_duplicate_samples: list[dict[str, Any]] = field(default_factory=list)
    l3_failure_reasons: list[str] = field(default_factory=list)
    attempted_guids: list[str] = field(default_factory=list)
    safe_seen_guids: list[str] = field(default_factory=list)
    raw_outcomes: list[dict[str, Any]] = field(default_factory=list)
    bearish_vote_threshold: float = 0.85
    bullish_vote_threshold: float = 0.85
    vote_withdraw_threshold: float = 0.45
    ema_half_life_hours: float = 10.0
    reweight_delta: float = 0.0

    @property
    def passed_count(self) -> int:
        return sum(1 for r in self.routing.routed_signals if r.passed)

    @property
    def llm_calls_saved(self) -> int:
        return max(0, self.input_count - self.l3_attempted)

    def stats_dict(self) -> dict[str, Any]:
        return {
            "input": self.input_count,
            "l1_kept": self.l1_kept_count,
            "l1_dropped": self.l1_dropped_count,
            "l1_drop_reasons": dict(self.l1_drop_reasons),
            "l2_unique": self.l2_unique_count,
            "l2_duplicates": self.l2_duplicate_count,
            "l2_tier_upgraded": self.l2_tier_upgraded_count,
            "l3_attempted": self.l3_attempted,
            "l3_succeeded": self.l3_succeeded,
            "l3_schema_failures": self.l3_schema_failures,
            "l4_passed": self.passed_count,
            "llm_calls_saved": self.llm_calls_saved,
            "elapsed_ms": round(self.elapsed_ms, 2),
            "embedder_used": self.embedder_used,
            "embedder_fallback_reason": self.embedder_fallback_reason,
            "run_net": self.routing.run_net,
            "session_net": self.routing.session_net,
            "vote_direction": self.routing.vote_direction or "",
            "bearish_vote_threshold": self.bearish_vote_threshold,
            "bullish_vote_threshold": self.bullish_vote_threshold,
            "vote_withdraw_threshold": self.vote_withdraw_threshold,
            "ema_half_life_hours": self.ema_half_life_hours,
        }


class NewsSignalPipeline:
    """Stateful 4-layer news signal orchestrator (persists Layer-2 cluster window)."""

    def __init__(
        self,
        config: PipelineConfig,
        *,
        api_key: str = "",
        embedder: Embedder | None = None,
        embedder_provider_override: str = "",
        classifier: GeminiEventClassifier | None = None,
    ):
        self.config = config
        self.prefilter = NewsPreFilter(config)
        resolved_embedder = (
            embedder
            if embedder is not None
            else build_embedder(
                config.dedup,
                api_key=api_key,
                provider_override=embedder_provider_override,
            )
        )
        self.clusterer = IncrementalEventClusterer(config, embedder=resolved_embedder)
        self.classifier = classifier or GeminiEventClassifier(config, api_key=api_key)
        self.router = SignalRouter(config)

    def load_state(self, state_dict: Any) -> None:
        self.clusterer.load_dict(state_dict)

    def dump_state(self) -> dict[str, Any]:
        return self.clusterer.to_dict()

    def run(
        self,
        articles: list[dict],
        *,
        now: datetime,
        prev_session_net: float = 0.0,
        active_vote_direction: str = "",
        market: MarketSnapshot | None = None,
        emit_risk_off_enabled: bool = False,
        interval_minutes: float = 30.0,
        max_l3_workers: int = 1,
    ) -> PipelineRunReport:
        """Execute Layers 1 -> 2 -> 3 -> 4 over *articles*."""
        t0 = time.perf_counter()

        # Layer 1: Hard-rule pre-filter
        l1_kept, l1_dropped, l1_drop_reasons = self.prefilter.filter_batch(articles)
        l1_dropped_samples = [
            {
                "title": str(art.get("title") or "")[:120],
                "source": str(art.get("source") or ""),
                "reason": pf.drop_reason,
            }
            for art, pf in l1_dropped[:20]
        ]

        # Layer 2: 3-stage incremental sliding-window deduplication
        prev_tiers = {c.cluster_id: c.source_tier for c in self.clusterer.active}
        dedup_decisions = self.clusterer.process_batch(l1_kept, now=now)
        l2_dups = [d for d in dedup_decisions if d.is_duplicate]
        l2_tier_upgraded = [d for d in dedup_decisions if d.tier_upgraded]
        to_classify = [d for d in dedup_decisions if d.needs_llm]
        rep_titles = {c.cluster_id: c.representative_title for c in self.clusterer.active}
        l2_dup_samples = [
            {
                "title": d.prefilter.cleaned_title[:120],
                "cluster_id": d.cluster_id,
                "method": d.dup_method,
                "similarity": d.similarity,
                "representative_title": rep_titles.get(d.cluster_id, "")[:120],
                "mention_count": d.mention_count,
            }
            for d in l2_dups[:20]
        ]

        # Layer 3: Strict JSON classification (representatives only)
        classified_items: list[tuple[DedupDecision, ClassifiedEvent]] = []
        l3_failed_items: list[tuple[DedupDecision, str]] = []
        l3_attempted = 0
        l3_schema_failures = 0
        l3_failure_reasons: list[str] = []
        attempted_guids: list[str] = []
        unreached_cluster_ids: set[str] = set()
        api_error: str | None = None
        market_text = market.summary_text if market is not None else ""

        if max_l3_workers > 1 and len(to_classify) > 1:
            workers = min(int(max_l3_workers), len(to_classify))
            def _classify_one(dec):
                try:
                    ev, err = self.classifier.classify(dec, market_context_text=market_text)
                    return (dec, ev, err, None)
                except ClassifierAPIError as exc:
                    return (dec, None, "", str(exc))

            with ThreadPoolExecutor(max_workers=workers) as pool:
                results = list(pool.map(_classify_one, to_classify))

            for dec, ev, err, exc_msg in results:
                l3_attempted += 1
                if exc_msg is not None:
                    if api_error is None:
                        api_error = exc_msg
                    unreached_cluster_ids.add(dec.cluster_id)
                    continue
                guid = str(dec.article.get("guid") or "")
                if guid:
                    attempted_guids.append(guid)
                if ev is None:
                    l3_schema_failures += 1
                    l3_failed_items.append((dec, err))
                    if len(l3_failure_reasons) < 10:
                        l3_failure_reasons.append(f"{dec.cluster_id}: {err}")
                    continue
                classified_items.append((dec, ev))
        else:
            for idx, dec in enumerate(to_classify):
                l3_attempted += 1
                try:
                    ev, err = self.classifier.classify(dec, market_context_text=market_text)
                except ClassifierAPIError as exc:
                    api_error = str(exc)
                    unreached_cluster_ids = {d.cluster_id for d in to_classify[idx:]}
                    break
                guid = str(dec.article.get("guid") or "")
                if guid:
                    attempted_guids.append(guid)
                if ev is None:
                    l3_schema_failures += 1
                    l3_failed_items.append((dec, err))
                    if len(l3_failure_reasons) < 10:
                        l3_failure_reasons.append(f"{dec.cluster_id}: {err}")
                    continue
                classified_items.append((dec, ev))

        # Drop unclassified clusters that never got a vote: an API abort, or a
        # decode/schema failure. A cluster that already has classified_category
        # stays, so a later similar article is not stuck as a duplicate; if a
        # Tier-3 -> Tier-1/2 upgrade failed L3, revert its source_tier so the
        # next wire story can still upgrade and route it.
        drop_ids = unreached_cluster_ids | {dec.cluster_id for dec, _err in l3_failed_items}
        if drop_ids:
            upgraded_failed = {d.cluster_id for d in l2_tier_upgraded if d.cluster_id in drop_ids}
            kept_active = []
            for c in self.clusterer.active:
                if c.cluster_id in drop_ids and not c.classified_category:
                    continue
                if c.cluster_id in upgraded_failed and c.cluster_id in prev_tiers:
                    c.source_tier = prev_tiers[c.cluster_id]
                kept_active.append(c)
            self.clusterer.active = kept_active

        # Per-evidence decay; story age is not reset by later outlets.
        # Breadth deltas for clusters already routed; this run's new events are excluded.
        reweight_delta = 0.0
        fresh_ids = {d.cluster_id for d in to_classify}
        clusters = {c.cluster_id: c for c in self.clusterer.active}
        for c in self.clusterer.active:
            if not (c.routed and c.full_weight and c.cluster_id not in fresh_ids):
                continue
            target = round(
                c.full_weight
                * self.router.breadth_multiplier(
                    c.breadth_count(),
                    source_tier=c.source_tier,
                    materiality=c.classified_materiality,
                ),
                4,
            )
            reweight_delta = round(reweight_delta + target - c.applied_weight, 4)
            c.applied_weight = target
        outlets_by_event = {cid: clusters[cid].breadth_count() for cid in fresh_ids if cid in clusters}

        # Layer 4: one materiality floor, outlet breadth, bearish risk_off unchanged.
        events = [ev for _, ev in classified_items]
        routing = self.router.route_batch(
            events,
            prev_session_net=prev_session_net,
            active_vote_direction=active_vote_direction,
            market=market,
            emit_risk_off_enabled=emit_risk_off_enabled,
            interval_minutes=interval_minutes,
            outlets_by_event=outlets_by_event,
            reweight_delta=reweight_delta,
        )

        for (dec, ev), rsig in zip(classified_items, routing.routed_signals):
            self.clusterer.record_classification(
                dec.cluster_id,
                summary=ev.summary_one_line,
                category=ev.category,
                direction=ev.direction,
                materiality=ev.materiality,
                routed=rsig.passed,
                full_weight=rsig.full_score,
                applied_weight=rsig.weighted_score,
            )

        # GUIDs safe to mark seen + per-article raw audit records (excludes any
        # API-aborted articles that will be retried on the next pass).
        safe_seen_guids: list[str] = []
        raw_outcomes: list[dict[str, Any]] = []
        for art, pf in l1_dropped:
            g = str(art.get("guid") or "")
            if g:
                safe_seen_guids.append(g)
            raw_outcomes.append(
                {
                    "article": art,
                    "pipeline_stage": "l1_dropped",
                    "source_tier": pf.source_tier,
                    "drop_reason": pf.drop_reason,
                }
            )
        for d in l2_dups:
            if not d.needs_llm and d.cluster_id not in unreached_cluster_ids:
                g = str(d.article.get("guid") or "")
                if g:
                    safe_seen_guids.append(g)
                raw_outcomes.append(
                    {
                        "article": d.article,
                        "pipeline_stage": "l2_duplicate",
                        "source_tier": d.source_tier,
                        "cluster_id": d.cluster_id,
                        "dup_method": d.dup_method,
                        "similarity": d.similarity,
                        "matched_title": rep_titles.get(d.cluster_id, ""),
                    }
                )
        for dec, err in l3_failed_items:
            raw_outcomes.append(
                {
                    "article": dec.article,
                    "pipeline_stage": "l3_schema_failed",
                    "source_tier": dec.source_tier,
                    "cluster_id": dec.cluster_id,
                    "drop_reason": err,
                }
            )
        for (dec, ev), rsig in zip(classified_items, routing.routed_signals):
            raw_outcomes.append(
                {
                    "article": dec.article,
                    "pipeline_stage": "l3_classified",
                    "source_tier": ev.source_tier,
                    "cluster_id": dec.cluster_id,
                    "drop_reason": rsig.reject_reason,
                    "v2_action": rsig.action,
                    "v2_category": ev.category,
                    "v2_direction": ev.direction,
                    "v2_materiality": ev.materiality,
                }
            )
        safe_seen_guids.extend(attempted_guids)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        emb = self.clusterer.embedder
        emb_used = getattr(emb, "last_used_provider", emb.name) if emb is not None else "none"
        emb_fb = getattr(emb, "last_fallback_reason", "") if emb is not None else ""

        return PipelineRunReport(
            input_count=len(articles),
            l1_kept_count=len(l1_kept),
            l1_dropped_count=len(l1_dropped),
            l1_drop_reasons=l1_drop_reasons,
            l2_unique_count=len(to_classify),
            l2_duplicate_count=len(l2_dups),
            l2_tier_upgraded_count=len(l2_tier_upgraded),
            l3_attempted=l3_attempted,
            l3_succeeded=len(classified_items),
            l3_schema_failures=l3_schema_failures,
            api_error=api_error,
            classified_items=classified_items,
            routing=routing,
            elapsed_ms=elapsed_ms,
            embedder_used=emb_used,
            embedder_fallback_reason=emb_fb,
            l1_dropped_samples=l1_dropped_samples,
            l2_duplicate_samples=l2_dup_samples,
            l3_failure_reasons=l3_failure_reasons,
            attempted_guids=attempted_guids,
            safe_seen_guids=safe_seen_guids,
            raw_outcomes=raw_outcomes,
            bearish_vote_threshold=self.config.router.bearish_vote_threshold,
            bullish_vote_threshold=self.config.router.bullish_vote_threshold,
            vote_withdraw_threshold=self.config.router.vote_withdraw_threshold,
            ema_half_life_hours=self.config.router.ema_half_life_hours,
            reweight_delta=reweight_delta,
        )


__all__ = [
    "DEFAULT_CONFIG_PATH",
    "PipelineConfig",
    "PreFilterConfig",
    "SourceTierConfig",
    "DedupConfig",
    "ClassifierConfig",
    "RouterConfig",
    "load_pipeline_config",
    "PreFilterResult",
    "NewsPreFilter",
    "clean_title",
    "normalize_url",
    "resolve_source_tier",
    "Embedder",
    "GeminiEmbedder",
    "LexicalFallbackEmbedder",
    "build_embedder",
    "EventCluster",
    "PriorEventContext",
    "DedupDecision",
    "IncrementalEventClusterer",
    "normalized_title_key",
    "simhash64",
    "hamming_distance",
    "cosine_similarity",
    "ClassifiedEvent",
    "ClassifierAPIError",
    "GeminiEventClassifier",
    "build_classification_prompt",
    "parse_classified_event",
    "ACTION_DROP",
    "ACTION_ADVISORY_LOW_TIER",
    "ACTION_RISK_OFF",
    "ACTION_VOTE_BEARISH",
    "ACTION_VOTE_BULLISH",
    "MarketSnapshot",
    "RoutedSignal",
    "RouteBatchOutcome",
    "SignalRouter",
    "load_market_snapshot",
    "check_bearish_market_confirm",
    "ema_decay_for",
    "write_risk_off_signal",
    "PipelineRunReport",
    "NewsSignalPipeline",
]
