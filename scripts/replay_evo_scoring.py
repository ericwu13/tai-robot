"""Replay evolution scoring under two fill models.

Read-only: this tool never writes under ``data/``, a bot directory, or
settings. It does not apply a promotion threshold.

The before/after comparison (master ``on_close`` / ``limit_first`` /
cost off, versus #410b ``next_open`` / ``stop_first`` / cost on) runs
on every requested Saturday from the bars. The default set is the ten
Saturdays 2026-09-26 through 2026-11-28. A Saturday with no bars in its
week is ``missing input``. A Saturday with bars but no recorded
pass/fail is ``no recorded baseline`` and is still compared when an
earlier attempt's strategies can be scored on those bars.
``--stale-input DATE`` (repeatable) labels a Saturday ``stale-input``
and still runs it.

Reproduction is checked only on ``--validate-weeks`` (default
2026-10-31, 11-07, 11-14, 11-21, 11-28), and only against the final
run of a Saturday that has several re-runs. The harness is VALID when
master reproduces at least 90% of those verdicts. Mismatches are
listed. That 90% checks the harness, not a candidate.

``--deployed-commits FILE`` is a CSV (``week,commit``). A missing week
or the value ``unknown`` is shown as unknown.

    python -m scripts.replay_evo_scoring <data_dir>
        [--saturday YYYY-MM-DD ...]
        [--validate-weeks YYYY-MM-DD ...]
        [--stale-input YYYY-MM-DD ...]
        [--deployed-commits weeks.csv]
        [--symbol TMF00 | --point-value N]
"""

from __future__ import annotations

import argparse
import csv
import io
import os
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1]))

from src.evolution.fill_model import HONEST_FILL_MODEL, MASTER_FILL_MODEL  # noqa: E402
from src.evolution.forward_ledger import (  # noqa: E402
    LedgerEntry,
    SourceResolver,
    _candidate_source,
)
from src.evolution.history import (  # noqa: E402
    evolution_history_path,
    load_evolution_history,
)
from src.market_data.kline_config import SYMBOL_CONFIG  # noqa: E402

DEFAULT_SATURDAYS = (
    "2026-09-26", "2026-10-03", "2026-10-10", "2026-10-17", "2026-10-24",
    "2026-10-31", "2026-11-07", "2026-11-14", "2026-11-21", "2026-11-28",
)
# Reproduction is checked on these weeks only, against each bot's final run.
DEFAULT_VALIDATE_WEEKS = (
    "2026-10-31", "2026-11-07", "2026-11-14", "2026-11-21", "2026-11-28",
)
_TPE_OFFSET_MIN = 480
_VERDICTS = ("pass", "fail")


def harness_invalid(matches: int, scored: int) -> bool:
    """True when nothing was re-scored, or the match rate is under 90%."""
    if scored <= 0:
        return True
    return matches * 100 < scored * 90


def tpe_date(ts, offset_min) -> str:
    """Calendar date of ``ts`` in TPE. Unknown offset is treated as TPE."""
    text = str(ts or "")
    if len(text) < 10:
        return ""
    try:
        stamp = datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return text[:10]
    try:
        offset = _TPE_OFFSET_MIN if offset_min is None else int(offset_min)
    except (TypeError, ValueError):
        offset = _TPE_OFFSET_MIN
    return (stamp + timedelta(minutes=_TPE_OFFSET_MIN - offset)).strftime("%Y-%m-%d")


def discover_bot_dirs(root: str) -> list[str]:
    """Bot dirs under ``root``, ``root`` itself, or ``root/live``."""
    root = os.fspath(root)
    found: list[str] = []

    def take(path: str) -> None:
        if os.path.isfile(os.path.join(path, "evolution_history.jsonl")):
            found.append(path)

    take(root)
    for base in (root, os.path.join(root, "live")):
        if not os.path.isdir(base):
            continue
        try:
            names = sorted(os.listdir(base))
        except OSError:
            continue
        for name in names:
            take(os.path.join(base, name))
    out: list[str] = []
    seen: set[str] = set()
    for path in found:
        key = os.path.normcase(os.path.abspath(path))
        if key not in seen:
            seen.add(key)
            out.append(path)
    return out


def bars_asof(bars, ts, offset_min) -> list:
    """Bars whose open is at or before the attempt's TPE timestamp."""
    text = str(ts or "")
    try:
        stamp = datetime.strptime(text[:19], "%Y-%m-%dT%H:%M:%S")
    except ValueError:
        return list(bars or [])
    try:
        offset = _TPE_OFFSET_MIN if offset_min is None else int(offset_min)
    except (TypeError, ValueError):
        offset = _TPE_OFFSET_MIN
    cut = stamp + timedelta(minutes=_TPE_OFFSET_MIN - offset)
    return [bar for bar in bars or [] if getattr(bar, "dt", None) is not None and bar.dt <= cut]


def week_cutoff(saturday: str) -> datetime:
    """Saturday 05:00, the close the evolution run sees."""
    return datetime.strptime(saturday, "%Y-%m-%d").replace(hour=5, minute=0)


def week_has_bars(bars, saturday: str) -> bool:
    """True when the week ending Saturday 05:00 contains at least one bar."""
    try:
        end = week_cutoff(saturday)
    except ValueError:
        return False
    start = end - timedelta(days=7)
    for bar in bars or []:
        dt = getattr(bar, "dt", None)
        if dt is not None and start < dt <= end:
            return True
    return False


def load_deployed_commits(path) -> dict[str, str]:
    """``week,commit`` CSV. ``unknown`` and a missing file stay unknown.

    A header row is skipped. A blank commit is ``unknown``. Bad lines
    are skipped. This only reads.
    """
    if not path:
        return {}
    try:
        with open(path, "r", encoding="utf-8", newline="") as handle:
            text = handle.read()
    except OSError:
        return {}
    found: dict[str, str] = {}
    for row in csv.reader(io.StringIO(text)):
        if not row or not str(row[0]).strip():
            continue
        cell = str(row[0]).strip()
        if cell.lower() in ("week", "saturday", "date"):
            continue
        day = cell[:10]
        commit = str(row[1]).strip() if len(row) > 1 else ""
        found[day] = commit or "unknown"
    return found


def _int_or(value, default: int) -> int:
    try:
        number = int(value)
    except (TypeError, ValueError):
        return default
    return number if number > 0 else default


def failing_gate(assembled) -> str:
    """First failing gate, ``name: reason``, or ``""`` when the verdict passed."""
    if assembled is None or assembled.verdict.passed:
        return ""
    named = (
        ("month", assembled.month_verdict),
        ("multifold", assembled.multifold_verdict),
        ("deep", assembled.window_verdict),
        ("relative", assembled.relative_verdict),
    )
    for name, part in named:
        if part is None or part.passed:
            continue
        for line in part.reasons or []:
            if "✗" in str(line):
                return f"{name}: {line}"
        return name
    for line in assembled.verdict.reasons or []:
        if "✗" in str(line):
            return str(line)
    return "fail"


def _side_numbers(res) -> tuple[int, int, float | None]:
    side = getattr(res, "test", None) or res
    metrics = getattr(side, "metrics", None)
    fitness = getattr(side, "fitness", None)
    trades = int(getattr(metrics, "total_trades", 0) or 0) if metrics else 0
    pnl = int(getattr(metrics, "total_pnl", 0) or 0) if metrics else 0
    composite = None if fitness is None else float(fitness.composite)
    return trades, pnl, composite


def score_attempt(record, bars, *, point_value: int, model, capital_base: int,
                  baseline_cls, candidate_cls):
    """The Saturday validation block, under one fill ``model``.

    No grid-trial evidence is stored on the history row, so a recorded
    relative gate falls back to absolute inside ``assemble_promotion_verdict``.
    That fallback is reported; it is not given a synthetic trial.
    """
    from src.evolution.evaluator import DEEP_TRAIN_DAYS
    from src.evolution.paper_gate import (
        PromotionGate,
        abs_pf_required,
        assemble_promotion_verdict,
        evolution_gate_config_from_mapping,
    )
    from src.evolution.pipeline import (
        decide_deep_verdict,
        decide_verdict,
        holdout_window_start,
        month_gate_config_from_mapping,
        run_ab_backtest,
        run_deep_validation,
        run_multifold_validation,
    )

    thresholds = record.get("thresholds") if isinstance(record.get("thresholds"), dict) else {}
    gates = record.get("gates") if isinstance(record.get("gates"), dict) else {}
    promo = gates.get("promotion_gate") if isinstance(gates.get("promotion_gate"), dict) else {}
    cfg = evolution_gate_config_from_mapping(thresholds)
    mode = str(promo.get("mode") or "")
    if mode not in ("absolute", "relative"):
        mode = "relative" if cfg.paper_gate == "relative" else "absolute"
    gate = PromotionGate(mode, str(promo.get("note") or ""))
    directives = record.get("directives") if isinstance(record.get("directives"), dict) else {}
    criteria = directives.get("criteria") if isinstance(directives.get("criteria"), dict) else None
    holdout_days = _int_or(thresholds.get("holdout_days"), 14)
    relative = thresholds.get("relative") if isinstance(thresholds.get("relative"), dict) else {}
    fold_days = _int_or(relative.get("fold_days"), 14)
    span_days = 0
    if len(bars) >= 2 and bars[0].dt is not None and bars[-1].dt is not None:
        span_days = (bars[-1].dt - bars[0].dt).days
    kind = ""
    deep = gates.get("deep")
    if isinstance(deep, dict):
        kind = str(deep.get("kind") or "")
    train_days = 0
    if kind != "ab":
        train_days = min(DEEP_TRAIN_DAYS, max(0, span_days - holdout_days))
        if train_days < 14:
            train_days = 0
    require = abs_pf_required(gate)
    if train_days:
        baseline_res = run_deep_validation(
            baseline_cls, bars, point_value, "基準 baseline",
            train_days, holdout_days, monte_carlo=False,
            capital_base=capital_base, model=model)
        candidate_res = run_deep_validation(
            candidate_cls, bars, point_value, "候選 candidate",
            train_days, holdout_days, monte_carlo=True,
            capital_base=capital_base, model=model)
        window = decide_deep_verdict(
            baseline_res, candidate_res, criteria, require_abs_pf=require)
    else:
        baseline_res = run_ab_backtest(
            baseline_cls, bars, point_value, "基準 baseline",
            capital_base=capital_base, model=model)
        candidate_res = run_ab_backtest(
            candidate_cls, bars, point_value, "候選 candidate",
            capital_base=capital_base, model=model)
        window = decide_verdict(
            baseline_res, candidate_res, criteria, require_abs_pf=require)
    folds, base_ab, cand_ab = run_multifold_validation(
        baseline_cls, candidate_cls, bars, point_value,
        fold_days=fold_days, capital_base=capital_base, model=model)
    base_trades = list(base_ab.result.trades) if base_ab.result is not None else []
    cand_trades = list(cand_ab.result.trades) if cand_ab.result is not None else []
    assembled = assemble_promotion_verdict(
        gate=gate,
        gate_cfg=cfg,
        folds=folds,
        base_trades=base_trades,
        cand_trades=cand_trades,
        holdout_start=holdout_window_start(bars, holdout_days),
        criteria=criteria,
        window_verdict=window,
        bars=bars,
        month_gate=month_gate_config_from_mapping(thresholds),
        trial=None,
    )
    return assembled, baseline_res, candidate_res


def _load_pair(record, resolver: SourceResolver):
    directives = record.get("directives") if isinstance(record.get("directives"), dict) else {}
    knobs = directives.get("knobs") if isinstance(directives.get("knobs"), dict) else None
    offset = record.get("ts_utc_offset_min")
    if isinstance(offset, bool) or not isinstance(offset, int):
        offset = None
    entry = LedgerEntry(
        bot=str(record.get("bot") or ""),
        ts=str(record.get("ts") or ""),
        final_status=str(record.get("final_status") or ""),
        reason_kind=str(record.get("reason_kind") or ""),
        incumbent_class=str(record.get("class") or ""),
        incumbent_hash=str(record.get("source_hash") or ""),
        candidate_class=str(record.get("candidate_class") or ""),
        candidate_hash=str(record.get("candidate_source_hash") or ""),
        knobs=knobs,
        ts_utc_offset_min=offset,
    )
    incumbent = resolver.by_hash(entry.incumbent_hash)
    if incumbent is None:
        incumbent = resolver.by_class(entry.incumbent_class)
    if incumbent is None:
        return None, None, "no incumbent source"
    candidate, origin = _candidate_source(entry, resolver, incumbent)
    if candidate is None:
        return None, None, origin or "no candidate source"
    from src.ai.code_sandbox import load_strategy_from_source
    return (load_strategy_from_source(incumbent),
            load_strategy_from_source(candidate), "")


def _gate_name(text: str) -> str:
    return (text or "").split(":", 1)[0].strip()


def _record_offset(record) -> int | None:
    offset = record.get("ts_utc_offset_min")
    if isinstance(offset, bool) or not isinstance(offset, int):
        return None
    return offset


def counts_toward_n7(record) -> bool:
    """Pass/fail counts for N7, including research_team. Skips do not."""
    return str((record or {}).get("final_status") or "").lower() in _VERDICTS


def _load_records(bot_dirs) -> list[dict]:
    records = []
    for bot_dir in bot_dirs or []:
        for record in load_evolution_history(evolution_history_path(bot_dir)):
            if not isinstance(record, dict):
                continue
            if not counts_toward_n7(record):
                continue
            item = dict(record)
            item["_offset"] = _record_offset(record)
            item["_day"] = tpe_date(record.get("ts"), item["_offset"])
            records.append(item)
    records.sort(key=lambda row: (str(row.get("ts") or ""), str(row.get("bot") or "")))
    return records


def _final_by_bot(records: list[dict]) -> list[dict]:
    """Last run per bot. ``records`` are already in timestamp order."""
    by_bot: dict[str, dict] = {}
    for record in records:
        by_bot[str(record.get("bot") or "")] = record
    return list(by_bot.values())


def _score_record(record, window, *, resolver, point_value, capital_base,
                  validate_target: bool, show_recorded: bool = False) -> dict:
    """One master-vs-#410b comparison. Never raises."""
    label = f"{record.get('bot') or '?'} @ {record.get('ts')}"
    day = record.get("_day") or tpe_date(record.get("ts"), record.get("_offset"))
    recorded = str(record.get("final_status") or "")
    base = {
        "bot": str(record.get("bot") or ""),
        "ts": str(record.get("ts") or ""),
        "saturday": day,
        "recorded": recorded if (validate_target or show_recorded) else "",
        "validate_target": validate_target,
        "scored": False,
        "matched": False,
    }
    try:
        baseline_cls, candidate_cls, detail = _load_pair(record, resolver)
        if baseline_cls is None or candidate_cls is None:
            raise RuntimeError(detail or "source unavailable")
        if not window:
            raise RuntimeError("no bars at or before the attempt")
        t0 = time.perf_counter()
        master, master_base, master_cand = score_attempt(
            record, window, point_value=point_value, model=MASTER_FILL_MODEL,
            capital_base=capital_base, baseline_cls=baseline_cls,
            candidate_cls=candidate_cls)
        honest, honest_base, honest_cand = score_attempt(
            record, window, point_value=point_value, model=HONEST_FILL_MODEL,
            capital_base=capital_base, baseline_cls=baseline_cls,
            candidate_cls=candidate_cls)
        elapsed = time.perf_counter() - t0
    except Exception as exc:
        base["error"] = f"{type(exc).__name__}: {exc}"
        base["mismatch"] = (
            f"{label}: not re-scored ({base['error']})"
            + (f", recorded {recorded}" if validate_target else ""))
        return base
    m_status = "pass" if master.verdict.passed else "fail"
    b_status = "pass" if honest.verdict.passed else "fail"
    m_gate = failing_gate(master)
    b_gate = failing_gate(honest)
    m_n, m_pnl, m_comp = _side_numbers(master_cand)
    b_n, b_pnl, b_comp = _side_numbers(honest_cand)
    m_base_n, m_base_pnl, _m_base_comp = _side_numbers(master_base)
    b_base_n, b_base_pnl, _b_base_comp = _side_numbers(honest_base)
    matched = m_status == recorded
    mismatch = ""
    if validate_target and not matched:
        mismatch = (
            f"{label}: recorded {recorded}, master re-run {m_status}"
            + (f" ({m_gate})" if m_gate else ""))
    flip = m_status != b_status or _gate_name(m_gate) != _gate_name(b_gate)
    cause = ""
    if flip:
        cause = (
            f"{m_status}→{b_status}; gate {m_gate or '-'} → {b_gate or '-'}; "
            f"cand trades {m_n}→{b_n} (Δ {b_n - m_n}); "
            f"cand pnl {m_pnl}→{b_pnl} (Δ {b_pnl - m_pnl})"
        )
    base.update({
        "scored": True,
        "matched": matched if validate_target else False,
        "master_status": m_status,
        "honest_status": b_status,
        "master_gate": m_gate,
        "honest_gate": b_gate,
        "master_trades": m_n,
        "honest_trades": b_n,
        "master_pnl": m_pnl,
        "honest_pnl": b_pnl,
        "master_composite": m_comp,
        "honest_composite": b_comp,
        "trade_delta": b_n - m_n,
        "pnl_delta": b_pnl - m_pnl,
        "baseline_trade_delta": b_base_n - m_base_n,
        "baseline_pnl_delta": b_base_pnl - m_base_pnl,
        "flip": flip,
        "cause": cause,
        "seconds": elapsed,
        "mismatch": mismatch,
        "recorded": recorded if (validate_target or show_recorded) else "",
        "matched": matched if validate_target else False,
    })
    return base


def replay(*, bot_dirs, bars, saturdays=None, validate_weeks=None,
           stale_inputs=None, deployed_commits=None, point_value: int = 10,
           capital_base: int = 100_000) -> dict:
    """Score every Saturday from the bars. Does not write.

    ``deployed_commits`` is a ``{week: commit}`` map. Missing weeks are
    ``unknown``. Reproduction uses only ``validate_weeks`` that have a
    recorded final run.
    """
    started = time.perf_counter()
    wanted = tuple(saturdays or DEFAULT_SATURDAYS)
    validate = tuple(validate_weeks or DEFAULT_VALIDATE_WEEKS)
    validate_set = set(validate)
    stale = set(stale_inputs or ())
    deployed = dict(deployed_commits or {})
    resolver = SourceResolver(bot_dirs=bot_dirs)
    records = _load_records(bot_dirs)
    weeks = []
    rows = []
    mismatches = []
    for day in wanted:
        labels = []
        if day in stale:
            labels.append("stale-input")
        commit = deployed.get(day, "unknown") or "unknown"
        if not week_has_bars(bars, day):
            labels.append("missing input")
            finals = [r for r in records if r.get("_day") == day]
            week_rows = []
            if day in validate_set:
                for record in _final_by_bot(finals):
                    label = f"{record.get('bot') or '?'} @ {record.get('ts')}"
                    text = (f"{label}: missing input, recorded "
                            f"{record.get('final_status')}")
                    mismatches.append(text)
                    week_rows.append({
                        "bot": str(record.get("bot") or ""),
                        "ts": str(record.get("ts") or ""),
                        "saturday": day,
                        "recorded": str(record.get("final_status") or ""),
                        "validate_target": True,
                        "scored": False,
                        "matched": False,
                        "error": "missing input",
                        "mismatch": text,
                    })
            weeks.append({
                "saturday": day, "labels": labels, "deployed": commit,
                "rows": week_rows,
            })
            rows.extend(week_rows)
            continue
        on_day = [r for r in records if r.get("_day") == day]
        finals = _final_by_bot(on_day)
        show_recorded = bool(finals)
        if not finals:
            labels.append("no recorded baseline")
            prior = [r for r in records if r.get("_day") and r["_day"] < day]
            finals = _final_by_bot(prior)
        window = bars_asof(bars, f"{day}T05:00:00", _TPE_OFFSET_MIN)
        week_rows = []
        for record in finals:
            scored = _score_record(
                record, window, resolver=resolver, point_value=point_value,
                capital_base=capital_base,
                validate_target=show_recorded and day in validate_set,
                show_recorded=show_recorded)
            scored["saturday"] = day
            if scored.get("validate_target") and scored.get("mismatch"):
                mismatches.append(scored["mismatch"])
            week_rows.append(scored)
        weeks.append({
            "saturday": day, "labels": labels, "deployed": commit,
            "rows": week_rows,
        })
        rows.extend(week_rows)
    _assign_ranks(rows)
    targets = [row for row in rows if row.get("validate_target")]
    matches = sum(1 for row in targets if row.get("matched"))
    elapsed = time.perf_counter() - started
    return {
        "rows": rows,
        "weeks": weeks,
        "mismatches": mismatches,
        "matches": matches,
        "scored": len(targets),
        "recorded": len(targets),
        "invalid": harness_invalid(matches, len(targets)),
        "seconds": elapsed,
        "saturdays": wanted,
        "validate_weeks": validate,
        "point_value": point_value,
    }


def _assign_ranks(rows: list[dict]) -> None:
    by_day: dict[str, list[dict]] = {}
    for row in rows:
        if row.get("scored"):
            by_day.setdefault(row["saturday"], []).append(row)
    for group in by_day.values():
        for key, rank_key in (("master_composite", "master_rank"),
                              ("honest_composite", "honest_rank")):
            ordered = sorted(
                group,
                key=lambda row: (
                    -(row[key] if row[key] is not None else float("-inf")),
                    row["bot"], row["ts"]))
            for index, row in enumerate(ordered, 1):
                row[rank_key] = index


def _week_rows(report: dict) -> list[dict]:
    weeks = report.get("weeks")
    if weeks:
        return weeks
    grouped: dict[str, dict] = {}
    for row in report.get("rows") or []:
        day = row["saturday"]
        grouped.setdefault(day, {
            "saturday": day, "labels": [], "deployed": "unknown", "rows": [],
        })["rows"].append(row)
    return [grouped[day] for day in report.get("saturdays") or grouped
            if day in grouped]


def format_report(report: dict) -> str:
    """Text report. No threshold is applied to a candidate."""
    lines = [
        "replay evo scoring (read-only, no threshold applied)",
        f"point value {report['point_value']}",
        "saturdays: " + ", ".join(report["saturdays"]),
        "validate weeks: " + ", ".join(report.get("validate_weeks") or ()),
        (f"validate-week finals {report['recorded']}, "
         f"reproduced {report['matches']}"),
        f"runtime {report['seconds']:.2f}s",
        "",
    ]
    passes: dict[str, list[int]] = {}
    weeks = _week_rows(report)
    for week in weeks:
        day = week["saturday"]
        labels = "  ".join(week.get("labels") or [])
        head = f"{day}  deployed {week.get('deployed', 'unknown')}"
        if labels:
            head += f"  {labels}"
        lines.append(head)
        for row in week.get("rows") or []:
            if row.get("error") and not row.get("scored"):
                lines.append(f"  {row.get('bot') or ''}  {row.get('ts') or ''}")
                lines.append(
                    f"  recorded {row.get('recorded') or '-'}  "
                    f"NOT SCORED {row['error']}")
                continue
            if not row.get("scored"):
                continue
            passes.setdefault(day, [0, 0])
            passes[day][0] += row["master_status"] == "pass"
            passes[day][1] += row["honest_status"] == "pass"
            comp_m = _fmt_comp(row["master_composite"])
            comp_b = _fmt_comp(row["honest_composite"])
            lines.append(
                f"  {row['bot']}  {row['ts']}  ({row.get('seconds', 0):.2f}s)")
            if row.get("recorded"):
                lines.append(f"  recorded {row['recorded']}")
            lines.append(
                f"  master {row['master_status']}  gate {row['master_gate'] or '-'}")
            lines.append(
                f"  410b   {row['honest_status']}  gate {row['honest_gate'] or '-'}")
            lines.append(
                f"  composite master {comp_m} rank {row.get('master_rank')}  "
                f"410b {comp_b} rank {row.get('honest_rank')}")
            lines.append(
                f"  cand trades Δ {row['trade_delta']:+d}  "
                f"cand net P&L Δ {row['pnl_delta']:+d}  "
                f"base trades Δ {row['baseline_trade_delta']:+d}  "
                f"base net P&L Δ {row['baseline_pnl_delta']:+d}")
        lines.append("")
    lines.append("pass counts per Saturday (master / 410b):")
    for week in weeks:
        day = week["saturday"]
        labels = week.get("labels") or []
        extra = "".join(f"  {label}" for label in labels)
        count = passes.get(day)
        if count is None:
            lines.append(f"  {day}  —{extra}")
        else:
            lines.append(f"  {day}  {count[0]} / {count[1]}{extra}")
    flips = [row for row in report["rows"] if row.get("flip")]
    lines.append(f"flips {len(flips)}:")
    if not flips:
        lines.append("  (none)")
    for row in flips:
        lines.append(f"  {row['bot']} @ {row['ts']}: {row['cause']}")
    scored = report["scored"]
    matches = report["matches"]
    rate = (matches / scored) if scored else 0.0
    mark = "INVALID" if report["invalid"] else "OK"
    lines.append(
        f"master reproduction {matches}/{scored} = {rate * 100:.1f}%  {mark}")
    if report["invalid"]:
        lines.append("HARNESS INVALID: master reproduction is below 90%")
        if report["scored"] == 0:
            lines.append("no attempts were re-scored")
        lines.append("mismatches:")
        if report["mismatches"]:
            lines.extend(f"  {line}" for line in report["mismatches"])
        else:
            lines.append("  (none listed)")
    return "\n".join(lines)


def _fmt_comp(value) -> str:
    if value is None:
        return "-"
    return f"{value:.3f}"


def _merged_bars(dirs, symbol: str) -> list:
    from src.live.live_runner import load_1m_bars_from_csvs
    by_dt = {}
    for directory in dirs:
        for bar in load_1m_bars_from_csvs(directory, symbol):
            old = by_dt.get(bar.dt)
            if old is None or bar.volume > old.volume:
                by_dt[bar.dt] = bar
    return [by_dt[key] for key in sorted(by_dt)]


def run(argv=None, out=print) -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter)
    parser.add_argument("data_dir")
    parser.add_argument("--saturday", action="append", default=None)
    parser.add_argument("--validate-weeks", action="append", default=None)
    parser.add_argument("--stale-input", action="append", default=None)
    parser.add_argument("--deployed-commits", default="")
    parser.add_argument("--symbol", default="TMF00", choices=sorted(SYMBOL_CONFIG))
    parser.add_argument("--point-value", type=int, default=0)
    parser.add_argument("--capital-base", type=int, default=100_000)
    args = parser.parse_args(argv)
    bot_dirs = discover_bot_dirs(args.data_dir)
    point_value = args.point_value or int(SYMBOL_CONFIG[args.symbol]["pv"])
    saturdays = tuple(args.saturday) if args.saturday else DEFAULT_SATURDAYS
    validate = (tuple(args.validate_weeks) if args.validate_weeks
                else DEFAULT_VALIDATE_WEEKS)
    bars = _merged_bars(bot_dirs, args.symbol) if bot_dirs else []
    report = replay(
        bot_dirs=bot_dirs, bars=bars, saturdays=saturdays,
        validate_weeks=validate, stale_inputs=tuple(args.stale_input or ()),
        deployed_commits=load_deployed_commits(args.deployed_commits),
        point_value=point_value, capital_base=args.capital_base)
    out(format_report(report))
    return 0


if __name__ == "__main__":
    for stream in (sys.stdout, sys.stderr):
        try:
            stream.reconfigure(errors="replace")
        except (AttributeError, ValueError):
            pass
    raise SystemExit(run())
