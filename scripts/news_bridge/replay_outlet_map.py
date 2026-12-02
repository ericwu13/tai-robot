"""Offline compare of master's outlet key and the publisher map.

The new key is ``dedup.outlet_key`` (the function the scorer runs). The old
key is frozen in this file, so a later edit of ``outlet_key`` cannot rewrite
history's left-hand side. Weights, the breadth multiplier, the session EMA
and the vote come from ``SignalRouter`` — ``POLICY_VERSION`` is not bumped.

Reads JSONL only. Writes nothing, calls no model, and does not touch a bot.

    python -m scripts.news_bridge.replay_outlet_map --raw raw.jsonl --log news_log.jsonl
"""

from __future__ import annotations

import argparse
import json
import re
import sys
from datetime import datetime, timedelta, timezone

from src.news.pipeline.config import load_pipeline_config
from src.news.pipeline.dedup import outlet_key as mapped_outlet_key
from src.news.pipeline.router import SignalRouter, ema_decay_for

_TZ = timezone(timedelta(hours=8))
_LATEST = re.compile(r"\s*-\s*最新新聞$")


def master_outlet_key(article: dict) -> str:
    """Frozen #367 rule: title tail `` - ([^-]+)$``, else source."""
    title = str((article or {}).get("title") or "")
    source = str((article or {}).get("source") or "")
    matched = re.search(r" - ([^-]+)$", title or "")
    text = (matched.group(1) if matched else source or "").strip()
    text = _LATEST.sub("", text)
    return text.lower()


def session_key_of(scored_at: str) -> str:
    """W3 night key. 05:00 TPE starts the new night; earlier stays on the previous one."""
    text = str(scored_at or "").strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(text)
    except ValueError:
        when = datetime.strptime(text.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
    if when.tzinfo is None:
        when = when.replace(tzinfo=_TZ)
    else:
        when = when.astimezone(_TZ)
    day = when.date() if when.hour >= 5 else (when - timedelta(days=1)).date()
    return f"{day.isoformat()}|NIGHT"


def _load_jsonl(path: str) -> list[dict]:
    rows = []
    with open(path, encoding="utf-8") as handle:
        for line in handle:
            line = line.strip()
            if not line:
                continue
            item = json.loads(line)
            if isinstance(item, dict):
                rows.append(item)
    return rows


def _full(router: SignalRouter, direction: str, materiality: int, tier: int) -> float:
    sign = -1.0 if str(direction).upper() == "BEARISH" else 1.0
    weight = router._tiers.weight_for(int(tier))
    return sign * round((int(materiality) / 5.0) * weight, 4)


def replay_rows(raw_rows: list[dict], log_rows: list[dict] | None = None,
                *, interval_minutes: float = 30.0) -> dict:
    """Per scoring run, old outlet key vs the publisher map.

    Classified clusters take direction, materiality and tier from the
    news-log ``v2`` dict (``event_id`` is the cluster id). ``passed`` rows
    enter the run net; a cluster already routed on an earlier run contributes
    only the breadth delta. The session net resets when the 05:00 key changes.
    """
    router = SignalRouter(load_pipeline_config())
    half_life = float(router._rt.ema_half_life_hours)
    logs = [row for row in (log_rows or []) if isinstance(row, dict)]
    by_time: dict[str, list[dict]] = {}
    for row in raw_rows:
        stamp = str(row.get("scored_at") or "")
        if stamp and row.get("cluster_id"):
            by_time.setdefault(stamp, []).append(row)
    classified: dict[str, list[dict]] = {}
    logged_net: dict[str, float] = {}
    for row in logs:
        stamp = str(row.get("scored_at") or "")
        v2 = row.get("v2") if isinstance(row.get("v2"), dict) else None
        if stamp and v2 and v2.get("passed") and v2.get("event_id"):
            classified.setdefault(stamp, []).append(v2)
        if stamp and isinstance(row.get("run_net"), (int, float)) and not isinstance(row.get("run_net"), bool):
            logged_net.setdefault(stamp, float(row["run_net"]))

    sides = ("old", "new")
    outlets = {side: {} for side in sides}          # cluster -> list of keys, first-seen order
    applied = {side: {} for side in sides}
    full_of = {side: {} for side in sides}
    routed = {side: set() for side in sides}
    session_net = {side: 0.0 for side in sides}
    active = {side: "" for side in sides}
    session = {side: "" for side in sides}
    runs = []
    log_mismatch = []

    def _add(side: str, cluster: str, key: str) -> None:
        if not key:
            return
        bucket = outlets[side].setdefault(cluster, [])
        if key not in bucket:
            bucket.append(key)

    for stamp in sorted(set(by_time) | set(classified)):
        for row in by_time.get(stamp, []):
            cluster = str(row.get("cluster_id") or "")
            if not cluster:
                continue
            article = {"title": row.get("title") or "", "source": row.get("source") or ""}
            _add("old", cluster, master_outlet_key(article))
            _add("new", cluster, mapped_outlet_key(article))
        # Newly classified this run (the log's passed v2 rows). Already-routed
        # clusters are a breadth delta only, the same split as the scorer.
        new_ids = {str(event.get("event_id") or "") for event in classified.get(stamp, [])}
        new_ids.discard("")
        key = session_key_of(stamp) if stamp else ""
        result = {"scored_at": stamp, "session_key": key, "old": {}, "new": {}}
        for side in sides:
            if key and session[side] != key:
                session[side] = key
                session_net[side] = 0.0
                active[side] = ""
            reweight = 0.0
            for cluster, keys in outlets[side].items():
                if (cluster not in routed[side] or cluster in new_ids
                        or cluster not in full_of[side]):
                    continue
                target = round(full_of[side][cluster] * router.breadth_multiplier(len(keys)), 4)
                reweight = round(reweight + target - applied[side].get(cluster, 0.0), 4)
                applied[side][cluster] = target
            run_net = 0.0
            for event in classified.get(stamp, []):
                cluster = str(event.get("event_id") or "")
                if not cluster or cluster in routed[side]:
                    continue
                full = _full(router, str(event.get("direction") or ""),
                             int(event.get("materiality") or 0),
                             int(event.get("source_tier") or 3))
                count = len(outlets[side].get(cluster) or []) or 1
                weighted = round(full * router.breadth_multiplier(count), 4)
                run_net = round(run_net + weighted, 4)
                full_of[side][cluster] = full
                applied[side][cluster] = weighted
                routed[side].add(cluster)
            run_net = round(run_net + reweight, 4)
            decay = ema_decay_for(half_life, interval_minutes)
            session_net[side] = round(session_net[side] * decay + run_net, 4)
            vote = router.resolve_vote_direction(session_net[side], active[side])
            active[side] = vote or ""
            result[side] = {
                "run_net": run_net,
                "session_net": session_net[side],
                "vote": vote,
                "outlets": {cid: len(keys) for cid, keys in outlets[side].items()},
            }
        if stamp in logged_net and abs(result["old"]["run_net"] - logged_net[stamp]) > 0.001:
            log_mismatch.append({"scored_at": stamp, "logged": logged_net[stamp],
                                 "old": result["old"]["run_net"]})
        runs.append(result)

    changes = []
    increased = []
    clusters = set(outlets["old"]) | set(outlets["new"])
    for cluster in sorted(clusters):
        old_n = len(outlets["old"].get(cluster) or [])
        new_n = len(outlets["new"].get(cluster) or [])
        if old_n != new_n:
            item = {"cluster_id": cluster, "old": old_n, "new": new_n}
            changes.append(item)
            if new_n > old_n:
                increased.append(item)
    vote_diffs = []
    unsafe = []
    for run in runs:
        old_vote, new_vote = run["old"]["vote"], run["new"]["vote"]
        if old_vote != new_vote:
            vote_diffs.append({"scored_at": run["scored_at"], "old": old_vote, "new": new_vote})
            if new_vote and not old_vote:
                unsafe.append(run["scored_at"])
    return {
        "runs": runs,
        "outlet_changes": changes,
        "count_increased": increased,
        "vote_diffs": vote_diffs,
        "new_vote_without_old": unsafe,
        "log_mismatch": log_mismatch,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare outlet-key votes offline")
    parser.add_argument("--raw", required=True, help="raw_news JSONL")
    parser.add_argument("--log", default="", help="news_log JSONL with v2 dicts")
    args = parser.parse_args(argv)
    report = replay_rows(_load_jsonl(args.raw), _load_jsonl(args.log) if args.log else [])
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    return 0


if __name__ == "__main__":
    sys.exit(main())
