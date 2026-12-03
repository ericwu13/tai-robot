"""Replay recorded evolution attempts under two fill models.

Read-only: this tool never writes under ``data/``, a bot directory, or
settings. It does not apply a promotion threshold. Each attempt on the
given TPE Saturdays is scored twice — master (``on_close``,
``limit_first``, cost off) and the #410b model (``next_open``,
``stop_first``, cost on). The report gives the verdict and failing
gate before and after, pass counts per Saturday, composite and rank,
every flip with its cause, trade-count and net-P&L deltas, and runtime.

The master run is compared with the recorded verdict. Below a 90%
reproduction rate the harness is marked INVALID and the mismatches are
listed. That 90% checks the harness, not a candidate.

Default Saturdays: 2026-09-26, 10-03, 10-10, 10-17, 10-24, 10-31,
11-07, 11-14, 11-21, 11-28.

    python -m scripts.replay_evo_scoring <data_dir>
        [--saturday YYYY-MM-DD ...]
        [--symbol TMF00 | --point-value N]
"""

from __future__ import annotations

import argparse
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


def replay(*, bot_dirs, bars, saturdays=None, point_value: int = 10,
           capital_base: int = 100_000) -> dict:
    """Score the recorded attempts. Does not write."""
    started = time.perf_counter()
    wanted = tuple(saturdays or DEFAULT_SATURDAYS)
    dates = set(wanted)
    resolver = SourceResolver(bot_dirs=bot_dirs)
    records = []
    for bot_dir in bot_dirs:
        for record in load_evolution_history(evolution_history_path(bot_dir)):
            if not isinstance(record, dict):
                continue
            if str(record.get("final_status") or "") not in _VERDICTS:
                continue
            offset = record.get("ts_utc_offset_min")
            if isinstance(offset, bool) or not isinstance(offset, int):
                offset = None
            if tpe_date(record.get("ts"), offset) not in dates:
                continue
            item = dict(record)
            item["_offset"] = offset
            records.append(item)
    records.sort(key=lambda row: (str(row.get("ts") or ""), str(row.get("bot") or "")))

    rows = []
    mismatches = []
    for record in records:
        label = f"{record.get('bot') or '?'} @ {record.get('ts')}"
        window = bars_asof(bars, record.get("ts"), record.get("_offset"))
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
            mismatches.append(f"{label}: not re-scored ({type(exc).__name__}: {exc})")
            rows.append({
                "bot": str(record.get("bot") or ""),
                "ts": str(record.get("ts") or ""),
                "saturday": tpe_date(record.get("ts"), record.get("_offset")),
                "recorded": str(record.get("final_status") or ""),
                "error": f"{type(exc).__name__}: {exc}",
                "scored": False,
            })
            continue
        m_status = "pass" if master.verdict.passed else "fail"
        b_status = "pass" if honest.verdict.passed else "fail"
        m_gate = failing_gate(master)
        b_gate = failing_gate(honest)
        m_n, m_pnl, m_comp = _side_numbers(master_cand)
        b_n, b_pnl, b_comp = _side_numbers(honest_cand)
        m_base_n, m_base_pnl, _m_base_comp = _side_numbers(master_base)
        b_base_n, b_base_pnl, _b_base_comp = _side_numbers(honest_base)
        recorded = str(record.get("final_status") or "")
        matched = m_status == recorded
        if not matched:
            mismatches.append(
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
        rows.append({
            "bot": str(record.get("bot") or ""),
            "ts": str(record.get("ts") or ""),
            "saturday": tpe_date(record.get("ts"), record.get("_offset")),
            "recorded": recorded,
            "scored": True,
            "matched": matched,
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
        })
    _assign_ranks(rows)
    scored_rows = [row for row in rows if row.get("scored")]
    matches = sum(1 for row in scored_rows if row.get("matched"))
    elapsed = time.perf_counter() - started
    return {
        "rows": rows,
        "mismatches": mismatches,
        "matches": matches,
        "scored": len(scored_rows),
        "recorded": len(records),
        "invalid": harness_invalid(matches, len(scored_rows)),
        "seconds": elapsed,
        "saturdays": wanted,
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


def format_report(report: dict) -> str:
    """Text report. No threshold is applied to a candidate."""
    lines = [
        "replay evo scoring (read-only, no threshold applied)",
        f"point value {report['point_value']}",
        "saturdays: " + ", ".join(report["saturdays"]),
        f"recorded attempts {report['recorded']}, re-scored {report['scored']}",
        f"runtime {report['seconds']:.2f}s",
        "",
    ]
    passes: dict[str, list[int]] = {}
    for row in report["rows"]:
        day = row["saturday"]
        if row.get("error"):
            lines.append(f"{day}  {row['bot']}  {row['ts']}")
            lines.append(f"  recorded {row['recorded']}  NOT SCORED {row['error']}")
            lines.append("")
            continue
        passes.setdefault(day, [0, 0])
        passes[day][0] += row["master_status"] == "pass"
        passes[day][1] += row["honest_status"] == "pass"
        comp_m = _fmt_comp(row["master_composite"])
        comp_b = _fmt_comp(row["honest_composite"])
        lines.append(f"{day}  {row['bot']}  {row['ts']}  ({row['seconds']:.2f}s)")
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
    for day in report["saturdays"]:
        count = passes.get(day)
        if count is None:
            lines.append(f"  {day}  —")
        else:
            lines.append(f"  {day}  {count[0]} / {count[1]}")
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
    parser.add_argument("--symbol", default="TMF00", choices=sorted(SYMBOL_CONFIG))
    parser.add_argument("--point-value", type=int, default=0)
    parser.add_argument("--capital-base", type=int, default=100_000)
    args = parser.parse_args(argv)
    bot_dirs = discover_bot_dirs(args.data_dir)
    point_value = args.point_value or int(SYMBOL_CONFIG[args.symbol]["pv"])
    saturdays = tuple(args.saturday) if args.saturday else DEFAULT_SATURDAYS
    bars = _merged_bars(bot_dirs, args.symbol) if bot_dirs else []
    report = replay(
        bot_dirs=bot_dirs, bars=bars, saturdays=saturdays,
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
