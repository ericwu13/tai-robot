"""Standalone Offline Research & Evolution CLI (Phase 2-3 + TradingAgents).

Supports four offline/batch modes with zero side effects on live bots:
  - ``ledger``:  Run Phase 2 forward ledger over bot directories, write
                 ``evolution_memory.md`` and print PASS vs FAIL gate lift.
  - ``roster``:  Re-score a directory of strategy files with honest cost-aware
                 ``next_open`` backtesting, output family attribution,
                 pairwise correlation matrix, N4 paper-shadow weights, and
                 deterministic Stage-1 Market & Family Brief.
  - ``shadow``:  Evaluate N2 6-week paired paper-shadow candidates in
                 ``shadow_ledger.json`` (recommend-only).
  - ``propose``: Run the full 4-stage TradingAgents research cycle
                 (Stage 1 Brief -> Stage 2 Architect -> Stage 3 Probes/Holdout
                 -> Stage 4 Bull/Bear Critic -> N2 shadow registration).
  - ``full``:    Run ``ledger`` + ``roster`` + ``shadow`` (+ ``propose`` when
                 not ``--dry-run``).

Usage::
    python -m scripts.evo_research --mode ledger --bots-dir data/live --bars data/bars_1m.csv
    python -m scripts.evo_research --mode roster --strategies-dir strategies --bars data/bars_1m.csv --out research_out
    python -m scripts.evo_research --mode full --bots-dir data/live --strategies-dir strategies --bars data/bars_1m.csv --dry-run
"""

from __future__ import annotations

import argparse
import json
import os
import sys
from pathlib import Path
from typing import Any

_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.ai.code_sandbox import load_strategy_from_source
from src.backtest.data_loader import load_bars_from_csv
from src.evolution.family_roster import build_market_family_brief, score_family_roster
from src.evolution.memory import format_ledger_discord_summary, update_bot_evolution_memory
from src.evolution.research_team import (
    SHADOW_LEDGER_FILENAME,
    ResearchConfig,
    ResearchTeamOrchestrator,
    ShadowLedger,
)
from src.evolution.session_gene import evaluate_fleet_session_genes, format_session_gene_summary

_KNOWN_INTERVALS_S = (60, 300, 900, 1800, 3600, 14400, 86400)


def detect_bar_interval_seconds(bars: list) -> int:
    """Infer native bar spacing in seconds from consecutive bar timestamps.

    Prevents ``load_bars_from_csv``'s default ``interval=14400`` from causing
    ``bars_for_strategy`` to silently skip 1-min -> 15m/30m/60m aggregation.
    """
    if len(bars) < 2:
        return 60
    min_delta: float | None = None
    sample_limit = min(len(bars), 500)
    for i in range(1, sample_limit):
        d1 = getattr(bars[i - 1], "dt", None)
        d2 = getattr(bars[i], "dt", None)
        if d1 is None or d2 is None:
            continue
        sec = (d2 - d1).total_seconds()
        if sec > 0 and (min_delta is None or sec < min_delta):
            min_delta = sec
            if min_delta <= 60:
                return 60
    if min_delta is None:
        return 60
    return min(_KNOWN_INTERVALS_S, key=lambda k: abs(k - min_delta))


def load_bars_auto(path_str: str, *, interval: int = 0) -> list:
    """Load bars from a CSV file OR a directory of ``bars_1m_*.csv`` files.

    When ``interval <= 0``, auto-detects the true bar interval from timestamps
    and stamps ``bar.interval`` so downstream ``bars_for_strategy`` aggregates
    1-minute feeds accurately to 15m/30m/60m strategies.
    """
    from dataclasses import replace

    p = Path(path_str)
    if p.is_dir():
        csvs = sorted(p.glob("bars_1m_*.csv")) or sorted(p.glob("*.csv"))
        by_dt = {}
        eff_interval = int(interval) if int(interval or 0) > 0 else 60
        for fp in csvs:
            for b in load_bars_from_csv(fp, interval=eff_interval):
                by_dt[b.dt] = b
        bars = [by_dt[k] for k in sorted(by_dt.keys())]
    else:
        raw_interval = int(interval) if int(interval or 0) > 0 else 60
        bars = load_bars_from_csv(p, interval=raw_interval)
        if int(interval or 0) <= 0 and bars:
            detected = detect_bar_interval_seconds(bars)
            if detected != raw_interval:
                # Re-load with true interval so COM close-time normalization matches
                bars = load_bars_from_csv(p, interval=detected)
                bars = [replace(b, interval=detected) for b in bars]
    return bars


def _load_strategies_from_dir(strategies_dir: Path) -> tuple[dict[str, type], dict[str, str]]:
    """Safely load BacktestStrategy subclasses from ``*.py`` files in *strategies_dir*."""
    classes: dict[str, type] = {}
    sources: dict[str, str] = {}
    if not strategies_dir.is_dir():
        return classes, sources
    for p in sorted(strategies_dir.glob("*.py")):
        if p.name.startswith("_"):
            continue
        try:
            src = p.read_text(encoding="utf-8")
            cls = load_strategy_from_source(src)
            classes[cls.__name__] = cls
            sources[cls.__name__] = src
        except Exception:
            continue
    return classes, sources


def _discover_bot_dirs(bots_root: Path) -> list[Path]:
    if not bots_root.is_dir():
        return []
    if (bots_root / "evolution_history.jsonl").is_file():
        return [bots_root]
    return sorted(
        p for p in bots_root.iterdir()
        if p.is_dir() and (p / "evolution_history.jsonl").is_file()
    )


def run_cli(argv: list[str] | None = None) -> dict[str, Any]:
    parser = argparse.ArgumentParser(description="tai-robot offline Phase 2-3 & TradingAgents research CLI")
    parser.add_argument("--mode", choices=("ledger", "roster", "shadow", "propose", "full"), default="full")
    parser.add_argument("--bots-dir", default="", help="Bot dir or parent dir containing bot subdirs")
    parser.add_argument("--strategies-dir", default="strategies", help="Directory of strategy .py files")
    parser.add_argument("--bars", required=True, help="Path to 1-min (or native) OHLCV CSV file or dir of bars_1m_*.csv")
    parser.add_argument("--interval", type=int, default=0, help="Bar interval in seconds (0 = auto-detect from timestamps)")
    parser.add_argument("--out", default="", help="Output directory for JSON/markdown research reports")
    parser.add_argument("--point-value", type=int, default=10, help="Contract point value (10=TMF, 50=MTX, 200=TX)")
    parser.add_argument("--holdout-days", type=int, default=56, help="N1 untouched holdout days (default 56)")
    parser.add_argument("--lookback-days", type=int, default=60, help="N4 family trailing P&L lookback days")
    parser.add_argument("--target-strategy", default="", help="Parent strategy class name for --mode propose")
    parser.add_argument("--proposal-mode", choices=("patch", "new_family"), default="patch")
    parser.add_argument("--provider", default="google", choices=("google", "anthropic"))
    parser.add_argument("--ultra", action="store_true", help="Enable ultra model for deep_think Architect")
    parser.add_argument("--dry-run", action="store_true", help="Skip LLM calls (Stages 1 & deterministic checks only)")
    args = parser.parse_args(argv)

    bars = load_bars_auto(args.bars, interval=args.interval)
    out_dir = Path(args.out) if args.out else Path("data") / "evo_research"
    out_dir.mkdir(parents=True, exist_ok=True)
    strategies_dir = Path(args.strategies_dir)

    result: dict[str, Any] = {
        "mode": args.mode,
        "bars_loaded": len(bars),
        "bar_interval_s": bars[0].interval if bars else 0,
    }
    combined_memory = ""

    # 1. Phase 2 Forward Ledger
    if args.mode in ("ledger", "full") and args.bots_dir:
        bot_dirs = _discover_bot_dirs(Path(args.bots_dir))
        ledger_out: dict[str, Any] = {}
        mem_blocks: list[str] = []
        for bdir in bot_dirs:
            md, summary, _scores = update_bot_evolution_memory(
                bdir,
                bars,
                extra_source_dirs=(strategies_dir,) if strategies_dir.is_dir() else (),
                point_value=args.point_value,
            )
            ledger_out[bdir.name] = {
                "summary": summary,
                "discord_line": format_ledger_discord_summary(summary),
            }
            mem_blocks.append(f"### Bot: {bdir.name}\n{md}")
        combined_memory = "\n\n".join(mem_blocks)
        result["ledger"] = ledger_out
        (out_dir / "ledger_summary.json").write_text(
            json.dumps(ledger_out, ensure_ascii=False, indent=2), encoding="utf-8"
        )

    # 2. Phase 3 Family Roster & N4 Shadow Allocator
    classes, sources = _load_strategies_from_dir(strategies_dir)
    if args.mode in ("roster", "propose", "full"):
        roster = score_family_roster(
            classes,
            bars,
            point_value=args.point_value,
            lookback_days=args.lookback_days,
        )
        brief = build_market_family_brief(roster, memory_md=combined_memory)
        # Deterministic Session Gene (DAY / NIGHT / BOTH) reusing roster trades
        trades_by_strat = {e.name: e.trades for e in roster.entries if not e.error}
        sg_report = evaluate_fleet_session_genes(
            trades_by_strat,
            as_of=(bars[-1].dt if bars else None),
            holdout_days=args.holdout_days,
        )
        sg_summary = format_session_gene_summary(sg_report)
        brief = brief + "\n" + sg_summary + "\n"
        result["roster"] = roster.to_dict()
        result["session_gene"] = sg_report.to_dict()
        (out_dir / "family_roster.json").write_text(
            json.dumps(roster.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "session_gene_report.json").write_text(
            json.dumps(sg_report.to_dict(), ensure_ascii=False, indent=2), encoding="utf-8"
        )
        (out_dir / "market_family_brief.md").write_text(brief, encoding="utf-8")

    # 3. N2 Paired Paper-Shadow Scoring
    shadow_path = out_dir / SHADOW_LEDGER_FILENAME
    sources_dir = out_dir / "shadow_sources"
    if args.mode in ("shadow", "full") and shadow_path.is_file():
        ledger = ShadowLedger(shadow_path)
        shadow_updates: list[dict[str, Any]] = []
        for cand in list(ledger.candidates):
            if cand.status != "INCUBATING":
                continue
            p_file = sources_dir / f"{cand.parent_hash}.py"
            c_file = sources_dir / f"{cand.candidate_hash}.py"
            if not (p_file.is_file() and c_file.is_file()):
                continue
            try:
                p_cls = load_strategy_from_source(p_file.read_text(encoding="utf-8"))
                c_cls = load_strategy_from_source(c_file.read_text(encoding="utf-8"))
                updated = ledger.evaluate_shadow(
                    cand.candidate_id, p_cls, c_cls, bars, point_value=args.point_value
                )
                if updated is not None:
                    shadow_updates.append({
                        "candidate_id": updated.candidate_id,
                        "status": updated.status,
                        "paired_delta": updated.paired_delta,
                        "note": updated.note,
                    })
            except Exception:
                continue
        result["shadow_updates"] = shadow_updates

    # 4. Stage 1-4 TradingAgents Proposal Cycle
    if args.mode in ("propose", "full") and not args.dry_run and classes:
        from src.ai.chat_client import ChatClient

        api_key = (
            os.environ.get("GEMINI_API_KEY", "").strip()
            if args.provider == "google"
            else os.environ.get("ANTHROPIC_API_KEY", "").strip()
        )
        if not api_key:
            result["proposal"] = {"skipped": f"missing API key for provider={args.provider}"}
        else:
            target = args.target_strategy or sorted(classes.keys())[0]
            if target in classes:
                client = ChatClient(provider=args.provider, api_key=api_key)
                try:
                    orch = ResearchTeamOrchestrator(
                        client,
                        config=ResearchConfig(
                            holdout_days=args.holdout_days,
                            point_value=args.point_value,
                        ),
                        ultra_mode=args.ultra,
                        shadow_ledger_path=shadow_path,
                        sources_store_dir=sources_dir,
                    )
                    prop = orch.run_cycle(
                        bot_id=target,
                        parent_cls=classes[target],
                        parent_source=sources[target],
                        bars=bars,
                        roster_strategies=classes,
                        memory_md=combined_memory,
                        proposal_mode=args.proposal_mode,
                    )
                    result["proposal"] = {
                        "approved": prop.approved,
                        "stage_reached": prop.stage_reached,
                        "candidate_class": prop.candidate_class_name,
                        "reason": prop.reason,
                        "summary": prop.format_summary(),
                    }
                    (out_dir / "last_proposal.md").write_text(prop.format_summary(), encoding="utf-8")
                finally:
                    client.close()

    return result


def main(argv: list[str] | None = None) -> int:
    res = run_cli(argv)
    print(json.dumps(res, ensure_ascii=False, indent=2))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
