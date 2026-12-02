"""Offline compare of master's outlet key and the publisher map.

Scores each raw-news run twice: the frozen master key, and the publisher
map. Weights, the breadth multiplier, the session EMA and the vote come
from ``SignalRouter``. The publisher map is ``dedup.outlet_key`` and
``dedup._OUTLET_ALIASES`` (one source, so the table cannot drift). This
file imports the standard library and ``src.news.pipeline`` only. It does
not load a model or write a vote. ``POLICY_VERSION`` is not read and is
not bumped.

The new side calls ``dedup.record_outlet`` (family key and frozen master-style
key; breadth is the minimum). The master-style key is ``dedup._master_outlet_key``,
imported, not copied.

Reads JSONL only. Writes nothing.

    python -m scripts.news_bridge.replay_outlet_map \\
        --raw raw_news_202611.jsonl \\
        --log news_log_202611.jsonl

A shell glob works too (``--raw raw_news_*.jsonl --log news_log_*.jsonl``).
``--since 2026-11-25T05:00+08:00`` limits the gate-1 check to runs at or
after that time. Stderr prints ``gate1 compared N runs``. A logged
``run_net`` or ``session_net`` that disagrees with the old key inside the
window also prints ``GATE1 FAIL`` and the process exits non-zero.

The JSON report lists, per run, old and new outlet counts of routed
clusters, ``run_net``, ``session_net`` and ``vote``. ``new_vote_without_old``
is every run where the new map votes and the old key does not.
``count_increased`` is every cluster whose new outlet count is higher.
"""

from __future__ import annotations

import argparse
import json
import sys
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

from src.news.pipeline.dedup import (
    _OUTLET_ALIASES,
    _master_outlet_key as master_outlet_key,
    breadth_outlet_count,
    outlet_key,
    record_outlet,
)
from src.news.pipeline.router import (
    RouterConfig,
    SignalRouter,
    SourceTierConfig,
    ema_decay_for,
)

_TZ = timezone(timedelta(hours=8))

# The live key and the live alias table. Not copies.
mapped_outlet_key = outlet_key
outlet_aliases = _OUTLET_ALIASES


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


def _load_jsonl(paths: list[str]) -> list[dict]:
    rows = []
    for path in paths:
        with open(path, encoding="utf-8") as handle:
            for line in handle:
                line = line.strip()
                if not line:
                    continue
                item = json.loads(line)
                if isinstance(item, dict):
                    rows.append(item)
    return rows


def _router() -> SignalRouter:
    """Router defaults are the news_filter.yaml weights. The yaml is not read."""
    config = SimpleNamespace(
        router=RouterConfig(),
        source_tiers=SourceTierConfig(),
        classifier=SimpleNamespace(min_materiality_pass=4),
    )
    return SignalRouter(config)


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
    router = _router()
    half_life = float(router._rt.ema_half_life_hours)
    logs = [row for row in (log_rows or []) if isinstance(row, dict)]
    by_time: dict[str, list[dict]] = {}
    for row in raw_rows:
        stamp = str(row.get("scored_at") or "")
        # A run whose rows were all dropped at L1 still has a stamp. Keep the
        # empty bucket so that run's EMA decay is not skipped.
        if stamp:
            bucket = by_time.setdefault(stamp, [])
            if row.get("cluster_id"):
                bucket.append(row)
    classified: dict[str, list[dict]] = {}
    logged_run: dict[str, float] = {}
    logged_session: dict[str, float] = {}
    for row in logs:
        stamp = str(row.get("scored_at") or "")
        v2 = row.get("v2") if isinstance(row.get("v2"), dict) else None
        if stamp and v2 and v2.get("passed") and v2.get("event_id"):
            classified.setdefault(stamp, []).append(v2)
        if stamp and _is_number(row.get("run_net")):
            logged_run.setdefault(stamp, float(row["run_net"]))
        if stamp and _is_number(row.get("session_net")):
            logged_session.setdefault(stamp, float(row["session_net"]))

    sides = ("old", "new")
    old_outlets: dict[str, list[str]] = {}
    # New side: family keys and master-style keys, scored by dedup's min.
    new_keys: dict[str, tuple[list[str], list[str]]] = {}
    applied = {side: {} for side in sides}
    full_of = {side: {} for side in sides}
    routed = {side: set() for side in sides}
    session_net = {side: 0.0 for side in sides}
    active = {side: "" for side in sides}
    session = {side: "" for side in sides}
    runs = []
    log_mismatch = []
    gate1_compared: list[str] = []

    def _count(side: str, cluster: str) -> int:
        if side == "old":
            return len(old_outlets.get(cluster) or [])
        pair = new_keys.get(cluster)
        if not pair:
            return 0
        return breadth_outlet_count(pair[0], pair[1])

    def _clusters(side: str):
        if side == "old":
            return list(old_outlets)
        return list(new_keys)

    for stamp in sorted(set(by_time) | set(classified)):
        for row in by_time.get(stamp, []):
            cluster = str(row.get("cluster_id") or "")
            if not cluster:
                continue
            article = {"title": row.get("title") or "", "source": row.get("source") or ""}
            bucket = old_outlets.setdefault(cluster, [])
            key = master_outlet_key(article)
            if key and key not in bucket:
                bucket.append(key)
            pair = new_keys.setdefault(cluster, ([], []))
            record_outlet(pair[0], pair[1], article)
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
            for cluster in _clusters(side):
                if (cluster not in routed[side] or cluster in new_ids
                        or cluster not in full_of[side]):
                    continue
                seen = _count(side, cluster)
                target = round(full_of[side][cluster] * router.breadth_multiplier(seen), 4)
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
                count = _count(side, cluster) or 1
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
                "outlets": {cid: _count(side, cid) for cid in sorted(routed[side])},
            }
        if stamp in logged_run or stamp in logged_session:
            gate1_compared.append(stamp)
        mismatch: dict = {}
        if stamp in logged_run and abs(result["old"]["run_net"] - logged_run[stamp]) > 0.001:
            mismatch["logged_run_net"] = logged_run[stamp]
            mismatch["old_run_net"] = result["old"]["run_net"]
        if stamp in logged_session and abs(result["old"]["session_net"] - logged_session[stamp]) > 0.001:
            mismatch["logged_session_net"] = logged_session[stamp]
            mismatch["old_session_net"] = result["old"]["session_net"]
        if mismatch:
            mismatch["scored_at"] = stamp
            log_mismatch.append(mismatch)
        runs.append(result)

    changes = []
    increased = []
    clusters = set(old_outlets) | set(new_keys)
    for cluster in sorted(clusters):
        old_n = _count("old", cluster)
        new_n = _count("new", cluster)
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
        "gate1_compared": gate1_compared,
    }


def _is_number(value: object) -> bool:
    return isinstance(value, (int, float)) and not isinstance(value, bool)


def _aware(text: str) -> datetime:
    raw = str(text or "").strip()
    if raw.endswith("Z"):
        raw = raw[:-1] + "+00:00"
    try:
        when = datetime.fromisoformat(raw)
    except ValueError:
        when = datetime.strptime(raw.replace("T", " ")[:16], "%Y-%m-%d %H:%M")
    if when.tzinfo is None:
        when = when.replace(tzinfo=_TZ)
    return when.astimezone(_TZ)


def _in_window(stamp: str, since: str) -> bool:
    if not since:
        return True
    return _aware(stamp) >= _aware(since)


def gate1_compared_stamps(report: dict, since: str = "") -> list[str]:
    return [stamp for stamp in (report.get("gate1_compared") or []) if _in_window(str(stamp), since)]


def gate1_failures(report: dict, since: str = "") -> list[dict]:
    """Logged run_net/session_net mismatches at or after ``since`` (or all)."""
    rows = report.get("log_mismatch") or []
    return [row for row in rows if _in_window(str(row.get("scored_at") or ""), since)]


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Compare outlet-key votes offline")
    parser.add_argument("--raw", required=True, nargs="+",
                        help="raw_news JSONL files (a shell glob is fine)")
    parser.add_argument("--log", nargs="*", default=[],
                        help="news_log JSONL files with v2 dicts")
    parser.add_argument("--since", default="",
                        help="ISO8601 start of the gate-1 window, e.g. 2026-11-25T05:00+08:00")
    args = parser.parse_args(argv)
    report = replay_rows(_load_jsonl(args.raw), _load_jsonl(args.log))
    json.dump(report, sys.stdout, ensure_ascii=False, indent=2)
    sys.stdout.write("\n")
    compared = gate1_compared_stamps(report, args.since)
    sys.stderr.write(f"gate1 compared {len(compared)} runs\n")
    if gate1_failures(report, args.since):
        sys.stderr.write("GATE1 FAIL\n")
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
