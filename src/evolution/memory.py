"""Phase 2 Forward-Ledger Memory (``evolution_memory.md``) and N7 cumulative trials.

Turns the read-only forward ledger (``src/evolution/forward_ledger.py``) into
a persistent, point-in-time memory file (TradingAgents ``TradingMemoryLog``
pattern, human-inspectable markdown, zero vector-DB bloat) so every Saturday
evolution run and offline research session sees:

1. **Gate calibration**: PASS vs FAIL forward hit-rate and gate lift (did
   PASS actually beat FAIL on later bars?).
2. **Failed & passed idea log**: 1-line compact lessons per past attempt
   (proposal date, bot, strategy class, verdict, knobs/change, forward Δ)
   strictly filtered by ``as_of_ts`` to prevent look-ahead leakage.
3. **N7 Cumulative trial count**: counts evaluated Saturday trials across
   overlapping selection windows from ``evolution_history.jsonl`` so DSR
   reflects cumulative data snooping rather than a single Saturday's batch.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from .forward_ledger import (
    SCORED,
    ForwardScore,
    SourceResolver,
    entries_from_changelog,
    entries_from_history,
    merge_entries,
    score_entry,
    summarize,
)
from .history import HISTORY_FILENAME, evolution_history_path, load_evolution_history

MEMORY_FILENAME = "evolution_memory.md"
_TZ_TPE = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class MemoryRecord:
    """One compact point-in-time evolution lesson derived from a forward score."""

    ts: str
    bot: str
    verdict: str         # pass | fail
    reason_kind: str
    incumbent_class: str
    candidate_class: str
    knobs_summary: str
    inc_pnl: int
    cand_pnl: int | None
    delta: int | None
    status: str

    def format_line(self) -> str:
        date_part = (self.ts or "")[:10] or "unknown"
        cand = self.candidate_class or "(no-pick)"
        knobs = f" knobs={self.knobs_summary}" if self.knobs_summary else ""
        if self.status == SCORED and self.delta is not None and self.cand_pnl is not None:
            outcome = "BEAT" if self.delta > 0 else ("TIE" if self.delta == 0 else "LOST")
            return (
                f"- [{date_part}] {self.bot} | {self.verdict.upper()} ({self.reason_kind}) | "
                f"{self.incumbent_class} -> {cand}{knobs} | "
                f"fwd Δ={self.delta:+,} ({outcome}; cand={self.cand_pnl:+,} vs inc={self.inc_pnl:+,})"
            )
        return (
            f"- [{date_part}] {self.bot} | {self.verdict.upper()} ({self.reason_kind}) | "
            f"{self.incumbent_class} -> {cand}{knobs} | "
            f"status={self.status} (inc_fwd={self.inc_pnl:+,})"
        )


def _format_knobs(knobs: dict | None) -> str:
    if not isinstance(knobs, dict) or not knobs:
        return ""
    parts = [f"{k}={knobs[k]}" for k in sorted(knobs)[:6]]
    return "{" + ", ".join(parts) + "}"


def _parse_ts_for_filter(raw: str) -> datetime | None:
    if not raw:
        return None
    s = str(raw).strip().replace("Z", "+00:00")
    try:
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=_TZ_TPE)
        return dt.astimezone(timezone.utc)
    except ValueError:
        try:
            dt = datetime.strptime(s[:19], "%Y-%m-%d %H:%M:%S").replace(tzinfo=_TZ_TPE)
            return dt.astimezone(timezone.utc)
        except ValueError:
            return None


def build_memory_records(
    scores: list[ForwardScore],
    *,
    as_of_ts: datetime | None = None,
) -> list[MemoryRecord]:
    """Convert forward scores to point-in-time memory records (no future leakage)."""
    cutoff_utc: datetime | None = None
    if as_of_ts is not None:
        cutoff_utc = (
            as_of_ts.replace(tzinfo=_TZ_TPE).astimezone(timezone.utc)
            if as_of_ts.tzinfo is None
            else as_of_ts.astimezone(timezone.utc)
        )

    out: list[MemoryRecord] = []
    for sc in scores:
        ent = sc.entry
        if cutoff_utc is not None:
            ent_dt = _parse_ts_for_filter(ent.ts)
            if ent_dt is not None and ent_dt > cutoff_utc:
                continue
        out.append(
            MemoryRecord(
                ts=ent.ts,
                bot=ent.bot,
                verdict=ent.final_status,
                reason_kind=ent.reason_kind,
                incumbent_class=ent.incumbent_class,
                candidate_class=ent.candidate_class,
                knobs_summary=_format_knobs(ent.knobs),
                inc_pnl=int(sc.inc_pnl or 0),
                cand_pnl=int(sc.cand_pnl) if sc.cand_pnl is not None else None,
                delta=sc.delta,
                status=sc.status,
            )
        )
    out.sort(key=lambda r: r.ts, reverse=True)
    return out


def _stats_fields(v) -> tuple[int, float | None, float | None]:
    """Extract (n, hit_rate, mean_or_median_delta) from VerdictStats or dict."""
    if v is None:
        return 0, None, None
    if isinstance(v, dict):
        n = int(v.get("scored") or v.get("n") or 0)
        hr = v.get("hit_rate")
        md = v.get("median_delta") if v.get("median_delta") is not None else v.get("mean_delta")
        return n, hr, md
    return int(getattr(v, "n", 0) or 0), getattr(v, "hit_rate", None), getattr(v, "mean_delta", None)


def compute_gate_lift(summary: dict[str, Any]) -> dict[str, Any]:
    """Extract PASS vs FAIL forward hit-rate and gate lift from ledger summary."""
    by_v = (summary or {}).get("by_verdict")
    if isinstance(by_v, dict):
        p_raw = by_v.get("pass")
        f_raw = by_v.get("fail")
    else:
        p_raw = (summary or {}).get("pass")
        f_raw = (summary or {}).get("fail")

    p_scored, p_rate, p_delta = _stats_fields(p_raw)
    f_scored, f_rate, f_delta = _stats_fields(f_raw)
    lift = (
        round(float(p_rate) - float(f_rate), 4)
        if (p_rate is not None and f_rate is not None)
        else None
    )
    return {
        "pass_scored": p_scored,
        "pass_hit_rate": p_rate,
        "pass_median_delta": p_delta,
        "fail_scored": f_scored,
        "fail_hit_rate": f_rate,
        "fail_median_delta": f_delta,
        "gate_lift": lift,
    }


def render_evolution_memory(
    scores: list[ForwardScore],
    summary: dict[str, Any],
    *,
    max_entries: int = 30,
    as_of_ts: datetime | None = None,
) -> str:
    """Render deterministic, bounded ``evolution_memory.md`` markdown."""
    records = build_memory_records(scores, as_of_ts=as_of_ts)[: max(1, int(max_entries))]
    cal = compute_gate_lift(summary)

    def _fmt_pct(v) -> str:
        return f"{float(v) * 100:.1f}%" if v is not None else "n/a"

    def _fmt_num(v) -> str:
        return f"{float(v):+,.0f}" if v is not None else "n/a"

    def _fmt_signed_pct(v) -> str:
        return f"{float(v) * 100:+.1f}%" if v is not None else "n/a"

    lines = [
        "# Evolution Forward Memory (Point-in-Time)",
        "",
        "## Gate Calibration (Forward Ledger)",
        (
            f"- PASS forward hit rate: {_fmt_pct(cal['pass_hit_rate'])} "
            f"(n={cal['pass_scored']}, median Δ={_fmt_num(cal['pass_median_delta'])})"
        ),
        (
            f"- FAIL forward hit rate: {_fmt_pct(cal['fail_hit_rate'])} "
            f"(n={cal['fail_scored']}, median Δ={_fmt_num(cal['fail_median_delta'])})"
        ),
        f"- Gate lift (PASS - FAIL): {_fmt_signed_pct(cal['gate_lift'])}",
        "",
        "## Recent Proposals & Forward Outcomes (Do NOT repeat failed ideas)",
    ]
    if not records:
        lines.append("- (no scored historical proposals yet)")
    else:
        for rec in records:
            lines.append(rec.format_line())
    lines.append("")
    return "\n".join(lines)


def format_ledger_discord_summary(summary: dict[str, Any]) -> str:
    """Compact 2-line forward-ledger calibration block for Saturday Discord notices."""
    cal = compute_gate_lift(summary)
    if cal["pass_scored"] == 0 and cal["fail_scored"] == 0:
        return ""
    p_str = f"{cal['pass_hit_rate'] * 100:.0f}%" if cal["pass_hit_rate"] is not None else "n/a"
    f_str = f"{cal['fail_hit_rate'] * 100:.0f}%" if cal["fail_hit_rate"] is not None else "n/a"
    lift_str = f"{cal['gate_lift'] * 100:+.0f}pp" if cal["gate_lift"] is not None else "n/a"
    return (
        f"📒 Forward Ledger: PASS hit {p_str} (n={cal['pass_scored']}) vs "
        f"FAIL hit {f_str} (n={cal['fail_scored']}) | lift {lift_str}"
    )


def update_bot_evolution_memory(
    bot_dir: str | os.PathLike,
    bars: list,
    *,
    extra_source_dirs: tuple[str | os.PathLike, ...] = (),
    changelog_path: str | os.PathLike | None = None,
    point_value: int = 10,
    fill_mode: str | None = None,
    ts_offset_hours: float = 0.0,
    max_entries: int = 30,
    as_of_ts: datetime | None = None,
) -> tuple[str, dict[str, Any], list[ForwardScore]]:
    """Run forward ledger for *bot_dir*, persist ``evolution_memory.md`` atomically."""
    bot_path = Path(bot_dir)
    hist_entries = entries_from_history(load_evolution_history(evolution_history_path(str(bot_path))))
    cl_entries = []
    if changelog_path and os.path.isfile(changelog_path):
        try:
            raw_cl = json.loads(Path(changelog_path).read_text(encoding="utf-8"))
            if isinstance(raw_cl, list):
                cl_entries = entries_from_changelog(raw_cl)
        except (OSError, ValueError):
            pass
    entries = merge_entries(hist_entries, cl_entries)
    resolver = SourceResolver(bot_dirs=[bot_path], extra_dirs=list(extra_source_dirs))
    cache: dict = {}
    bar_list = list(bars)
    scores = [
        score_entry(
            ent,
            bar_list,
            resolver,
            point_value=point_value,
            fill_mode=fill_mode,
            ts_offset_hours=ts_offset_hours,
            cache=cache,
        )
        for ent in entries
    ]
    raw_summary = summarize(scores)
    cal = compute_gate_lift(raw_summary)
    summary_json: dict[str, Any] = {
        "by_verdict": {
            "pass": {
                "scored": cal["pass_scored"],
                "hit_rate": cal["pass_hit_rate"],
                "mean_delta": cal["pass_median_delta"],
            },
            "fail": {
                "scored": cal["fail_scored"],
                "hit_rate": cal["fail_hit_rate"],
                "mean_delta": cal["fail_median_delta"],
            },
        },
        "gate_lift": cal["gate_lift"],
        "incumbent_only": raw_summary.get("incumbent_only", 0),
        "statuses": raw_summary.get("statuses", {}),
    }
    md = render_evolution_memory(scores, summary_json, max_entries=max_entries, as_of_ts=as_of_ts)

    mem_path = bot_path / MEMORY_FILENAME
    try:
        os.makedirs(bot_path, exist_ok=True)
        tmp = f"{mem_path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            f.write(md)
        os.replace(tmp, mem_path)
    except OSError:
        pass
    return md, summary_json, scores


def load_evolution_memory(bot_dir: str | os.PathLike | None, *, max_chars: int = 4000) -> str:
    """Load persisted ``evolution_memory.md`` for prompt injection ('' if absent)."""
    if not bot_dir:
        return ""
    path = Path(bot_dir) / MEMORY_FILENAME
    if not path.is_file():
        return ""
    try:
        text = path.read_text(encoding="utf-8").strip()
    except OSError:
        return ""
    if not text:
        return ""
    if len(text) > max_chars:
        text = text[: max_chars - 24].rstrip() + "\n... (memory truncated)"
    return text


def cumulative_trial_count(
    bot_dir: str | os.PathLike | None,
    *,
    design_window_days: int = 180,
    now: datetime | None = None,
    current_batch_trials: int = 1,
) -> int:
    """N7: count cumulative evaluated trials across overlapping Saturdays.

    Reads ``evolution_history.jsonl`` inside *bot_dir* and sums all evaluated
    candidates (grid configurations + structural/LLM proposals) whose proposal
    timestamp falls within ``design_window_days`` of *now* (so their selection
    folds overlap the current design window), then adds ``current_batch_trials``.
    """
    base = max(1, int(current_batch_trials))
    if not bot_dir:
        return base
    hist_path = Path(bot_dir) / HISTORY_FILENAME
    if not hist_path.is_file():
        return base

    ref_now = now or datetime.now(_TZ_TPE)
    ref_utc = (
        ref_now.replace(tzinfo=_TZ_TPE).astimezone(timezone.utc)
        if ref_now.tzinfo is None
        else ref_now.astimezone(timezone.utc)
    )
    cutoff_utc = ref_utc - timedelta(days=max(1, int(design_window_days)))

    prior_trials = 0
    try:
        with open(hist_path, "r", encoding="utf-8") as f:
            for line in f:
                line = line.strip()
                if not line:
                    continue
                try:
                    row = json.loads(line)
                except ValueError:
                    continue
                if not isinstance(row, dict):
                    continue
                status = str(row.get("final_status") or "").lower()
                if status not in ("pass", "fail"):
                    continue
                ts_dt = _parse_ts_for_filter(str(row.get("ts") or ""))
                if ts_dt is not None and (ts_dt < cutoff_utc or ts_dt > ref_utc):
                    continue
                # Extract trial count if recorded (grid n_trials or structural attempts); else 1
                n = None
                for key in ("n_trials", "grid_evaluated", "trial_count"):
                    val = row.get(key)
                    if isinstance(val, (int, float)) and val >= 1:
                        n = int(val)
                        break
                if n is None:
                    ev = row.get("trial_evidence") or row.get("evidence") or {}
                    if isinstance(ev, dict) and isinstance(ev.get("n_trials"), (int, float)) and ev["n_trials"] >= 1:
                        n = int(ev["n_trials"])
                prior_trials += n if n is not None else 1
    except OSError:
        return base

    return base + prior_trials
