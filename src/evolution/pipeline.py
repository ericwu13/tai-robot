"""Auto-evolution pipeline: plan directives → A/B validation → verdict.

Pure, testable logic only — the AI calls, threading, and Tk wiring live
in run_backtest.py. Flow when the user clicks 🧬 Bot Evolution with
auto-pipeline enabled:

  1. The evolution plan prompt requires a trailing machine-readable
     ```json directives block (action only — omit holdout criteria so
     the default not-worse-than-baseline verdict applies).
  2. ``plan_unusable_reason`` refuses a response that came back empty or
     truncated by the token limit (issue #108); ``parse_plan_directives``
     then extracts the block (tolerant of garbage).
  3. The GUI generates a candidate strategy via codegen, then backtests
     baseline and candidate on the same bars (``run_ab_backtest``).
  4. ``decide_verdict`` checks the plan's own criteria (or a default
     not-worse-than-baseline guard) plus hard floors.
  5. A clean PASS promotes the candidate in the StrategyPool to
     ``validated`` only. It does not write the StrategyStore and does
     not register the STRATEGIES dropdown (issue #153 — the EMA50→80
     auto-save). Deployment stays manual.

``run_multifold_validation`` / ``decide_multifold_verdict`` slice one
continuous backtest into consecutive rolling folds and compare the two
sides fold by fold, because a single 14-day holdout on a strategy that
trades ~30×/month decides on ~14 trades (issue #99). The Saturday /
deep path ANDs that verdict with ``decide_month_gates`` (prior-month
floor, latest-month edge share, holdout-in-latest-month rule).
"""

from __future__ import annotations

import json
import math
import re
from collections import Counter
from dataclasses import dataclass, field
from datetime import date, datetime, timedelta
from typing import Any

from ..ai.chat_client import TRUNCATION_WARNING, USAGE_LINE_PREFIX
from ..backtest.broker import default_cost_for_point_value
from ..backtest.engine import BacktestEngine, BacktestResult
from ..market_data.holidays import next_trading_day
from ..market_data.sessions import (
    DAY_CLOSE, DAY_OPEN, NIGHT_CLOSE, NIGHT_OPEN,
)
from ..backtest.metrics import PerformanceMetrics
from .fitness import (DEFAULT_CAPITAL_BASE_TWD, MIN_TRADES, FitnessResult,
                      compute_fitness_from_trades)
from .forward_ledger import bars_for_strategy

_JSON_FENCE = re.compile(r"```json\s*\n(.*?)```", re.DOTALL)

# Criteria keys the plan may specify. Units: max_drawdown_pct_max in
# percent (35 = 35%), win_rate_min as a 0-1 fraction (45 is accepted
# and normalized), profit_factor_min plain, total_pnl_min in points.
_CRITERIA_KEYS = (
    "max_drawdown_pct_max",
    "profit_factor_min",
    "win_rate_min",
    "total_pnl_min",
)

# Trade floor: a candidate that "filters everything away" trivially
# produces zero drawdown, so too few trades cannot pass — but "too few"
# must scale with the window. An absolute 10 was right for a 90-day
# test window and wrongly rejected an 8-trade candidate on a 14-day
# holdout where the baseline itself only made 18. The floor is now
# relative to the baseline's count in the SAME window (with an absolute
# minimum), falling back to the legacy absolute when no baseline exists.
MIN_CANDIDATE_TRADES = 10          # legacy absolute (no-baseline fallback)
MIN_CANDIDATE_TRADES_ABS = 5       # never pass with fewer than this
CANDIDATE_TRADES_RATIO = 0.25      # ≥ 25% of baseline's same-window count


def candidate_trade_floor(baseline_trades: int | None) -> int:
    """Minimum candidate trades for a valid verdict in this window."""
    if not baseline_trades or baseline_trades <= 0:
        return MIN_CANDIDATE_TRADES
    import math
    return max(MIN_CANDIDATE_TRADES_ABS,
               math.ceil(CANDIDATE_TRADES_RATIO * baseline_trades))

# Non-collapse gate on the DESIGN-side (train) window: the holdout
# decides the verdict, but a candidate that blows up on the very data
# its change was designed from is curve-fit to a sub-period. Generous
# ratios — this only catches collapse, not mild degradation (e.g. the
# observed atr-stop case: candidate train MaxDD 71% vs baseline 21%).
TRAIN_COLLAPSE_PF_RATIO = 0.8   # candidate PF < 80% of baseline's → collapse
TRAIN_COLLAPSE_DD_RATIO = 1.5   # candidate MaxDD > 150% of baseline's → collapse

# Holdout drawdown is gated RELATIVE to the baseline, not against the
# plan's absolute threshold: dd% used to be measured from a zero-based
# P&L curve, so a short window's tiny peak made the percentage explode
# (observed: baseline holdout dd% = 129 on 14 days while the long
# window reads 35). Issue #119 gave the metric a capital base
# (``evolution.capital_base_twd``), which removes that explosion, but
# the relative gate is KEPT: a 14-day holdout still sees far less
# drawdown than a 90-day window, so an absolute threshold anchored on
# the long window would be trivially easy there.
# Absolute dd criteria are therefore checked on the
# train window — the same long-window basis the AI's threshold was
# anchored on — and the holdout only requires "not materially worse
# than baseline".
HOLDOUT_DD_RATIO_MAX = 1.2

# ── Why every baseline-vs-candidate dd comparison uses max_drawdown
# ── (currency) and never max_drawdown_pct (issue #114).
#
# ``calculate_metrics`` computes ``max_drawdown_pct = max_dd / peak * 100
# if peak > 0 else 0.0`` with ``peak`` seeded from ``initial_balance``.
# The evolution backtests never pass a balance, so peak starts at 0: a
# window whose cumulative P&L never rises above zero reports MaxDD% =
# 0.00 — the BEST possible value — and a window with a small peak
# reports absurd percentages (107.9% and 174.5% seen on real data).
# Relative gates built on that number reject every candidate that has
# any drawdown whenever the baseline never went positive, and are
# trivially loose whenever the baseline's peak was tiny. (Why so few
# candidates ever reached a verdict is a separate problem — the plan
# prompt's sample rule, see ``plan_sample_rule``; this sentinel only
# decided the verdicts of the candidates that did get there.)
#
# ``max_drawdown`` is the same peak-to-trough figure BEFORE the division,
# so the initial_balance offset cancels out entirely: it is always
# defined, carries no sentinel, and both sides of an A/B ran on the same
# bars — making it directly comparable. The plan's own
# ``max_drawdown_pct_max`` criterion stays on dd%: that is a percent the
# model itself specified about the candidate, not a baseline comparison.
DD_RATIO_FLOOR = 1   # currency floor; only guards division by zero

# Absolute profitability floor (issue #99). Every gate above is RELATIVE
# — "not worse than the baseline" — which silently passes a candidate
# that lost every one of its 14 holdout trades because the baseline was
# equally broken in that window (PF 0 ≥ PF 0 ✓). A net-losing candidate
# is never an improvement worth saving, whatever the baseline did, so
# the candidate's own profit factor must clear 1.0 on its own. PF of
# float("inf") (wins, no losses) passes.
ABS_PF_FLOOR = 1.0

# No-op mutation gate (issue #99). The same incident's candidate made
# holdout trades nearly identical to the baseline's — the mutation
# barely changed behaviour, so the A/B had no discriminating power and
# the verdict was noise either way. Below this many DIVERGENT trades
# (present on exactly one side) there is nothing to judge; defer to the
# next window rather than PASS or FAIL on coincidence.
MIN_EXPRESSED_TRADES = 3

# Issue #153. Majority over a couple of folds is a coin flip, and a
# holdout that sits inside the latest calendar month can crown a
# September-only stretch (EMA50→80). These floors are ANDed with the
# walk-forward verdict on the Saturday / deep path.
MIN_NONEMPTY_FOLDS = 4          # folds with cand.n > 0
MIN_DIVERGENT_FOLDS = 3         # folds with Δ ≠ 0, required before majority
PRIOR_MONTH_SLACK_TWD = 5000    # cand prior-months net ≥ base − this
LATEST_MONTH_EDGE_SHARE_MAX = 0.50

# P5 (Nova Q1 / Q7). Defaults are the new rule: fold a newest month
# with fewer than 12 TAIFEX trading dates, and size gate 1 as one
# standard error clamped to [3000, 15000]. Gate 3 uses half of that.
# max_exit_month and flat are opt-outs.
MONTH_GATE_LATEST_MAX = "max_exit_month"
MONTH_GATE_LATEST_MERGE = "merge_stub"
MONTH_GATE_MIN_SESSIONS = 12
MONTH_SLACK_FLAT = "flat"
MONTH_SLACK_SCALED = "scaled"
MONTH_SLACK_K = 1.0
MONTH_SLACK_GATE3_K = 0.5
MONTH_SLACK_FLOOR_TWD = 3000
MONTH_SLACK_CAP_TWD = 15000
_MONTH_GATE_LATEST_DEFS = (MONTH_GATE_LATEST_MAX, MONTH_GATE_LATEST_MERGE)
_MONTH_SLACK_MODES = (MONTH_SLACK_FLAT, MONTH_SLACK_SCALED)


def _strip_client_annotations(plan_text: str) -> tuple[str, bool]:
    """``(body, was_truncated)`` — the model's own text, annotations removed.

    ``ChatClient`` appends two caller-only strings to what it returns: the
    MAX_TOKENS warning and the ``📊 tokens:`` usage line (a single trailing
    line). Both are imported constants, not copies, so this stays in sync
    with the client. Without stripping them, a response whose visible text
    was EMPTY still looks non-empty to every downstream check.
    """
    body = plan_text or ""
    idx = body.rfind(USAGE_LINE_PREFIX)
    if idx != -1 and "\n" not in body[idx + len(USAGE_LINE_PREFIX):]:
        body = body[:idx]
    truncated = TRUNCATION_WARNING in body
    if truncated:
        body = body.replace(TRUNCATION_WARNING, "")
    return body.strip(), truncated


def _has_directive_block(plan_text: str) -> bool:
    """True when a parseable ```json object closes the plan."""
    matches = _JSON_FENCE.findall(plan_text or "")
    if not matches:
        return False
    try:
        return isinstance(json.loads(matches[-1]), dict)
    except (json.JSONDecodeError, TypeError):
        return False


def plan_unusable_reason(plan_text: str) -> str:
    """"" when the plan can drive the pipeline, else why it cannot.

    The 2026-09-07 and 09-19 weekly runs both got an EVO 1/3 response with
    zero visible text — Gemini spent the whole ``maxOutputTokens`` pool on
    thinking tokens and finished with MAX_TOKENS (issue #108). HTTP was
    200, so the transient-status retry never fired, and
    ``parse_plan_directives``' deliberately tolerant default made that
    nothing look like a real ``action=change`` plan: the watermark burned
    the trade delta and codegen mutated the strategy from an empty plan.

    Unusable means: nothing left after the annotations are stripped, or a
    truncated response with no directive block to anchor it. A COMPLETE
    plan that merely forgot the JSON block stays usable — that is the
    formatting whim ``parse_plan_directives`` is tolerant of on purpose —
    and a truncated plan that still carries a valid directive block made
    it to the end, so it stays usable too.
    """
    body, truncated = _strip_client_annotations(plan_text)
    if not body:
        return ("empty plan response (no visible text — the model's "
                "output budget went to thinking tokens)")
    if truncated and not _has_directive_block(body):
        return ("plan response truncated by the token limit before the "
                "directives block")
    return ""


def parse_plan_directives(plan_text: str) -> dict[str, Any]:
    """Extract the machine-readable directives from an evolution plan.

    Returns ``{"action": "change"|"no_change", "criteria": dict|None}``.
    Tolerant by design: a missing or corrupt block degrades to
    ``action="change", criteria=None`` so the pipeline still runs with
    the default not-worse-than-baseline guard rather than dying on a
    formatting whim of the model.
    """
    out: dict[str, Any] = {"action": "change", "criteria": None, "knobs": None}
    matches = _JSON_FENCE.findall(plan_text or "")
    if not matches:
        return out
    try:
        data = json.loads(matches[-1])
    except (json.JSONDecodeError, TypeError):
        return out
    if not isinstance(data, dict):
        return out

    action = str(data.get("action", "change")).strip().lower()
    if action == "no_change":
        out["action"] = "no_change"

    criteria: dict[str, float] = {}
    for key in _CRITERIA_KEYS:
        if key in data:
            try:
                val = float(data[key])
            except (TypeError, ValueError):
                continue
            if key == "win_rate_min" and val > 1:
                val = val / 100.0  # model wrote 45 for 45%
            criteria[key] = val
    out["criteria"] = criteria or None
    raw_knobs = data.get("knobs")
    if isinstance(raw_knobs, dict) and raw_knobs:
        out["knobs"] = dict(raw_knobs)
    return out


def next_candidate_name(base_name: str, taken: set[str] | None = None) -> str:
    """``FooStrategy`` → first free ``FooStrategyEvoN``.

    An existing ``EvoN`` suffix is stripped first so evolving an evolved
    strategy yields ``FooStrategyEvo2``, not ``FooStrategyEvo1Evo1``.
    """
    taken = taken or set()
    root = re.sub(r"Evo\d+$", "", base_name)
    n = 1
    while f"{root}Evo{n}" in taken or f"{root}Evo{n}" == base_name:
        n += 1
    return f"{root}Evo{n}"


def check_candidate_name(cls, expected: str) -> str:
    """Empty string when the generated class carries ``expected``,
    otherwise the error message describing the mismatch.

    ``load_strategy_from_source`` returns the FIRST ``BacktestStrategy``
    subclass it finds, whatever it is called, and the codegen prompt's
    "the class MUST be named X" is only a request. On PASS the pipeline
    saves by ``candidate_cls.__name__`` and ``StrategyStore.save``
    overwrites by class name — so a model that kept the base class name
    would silently replace the LIVE strategy's stored source and its
    ``STRATEGIES`` registry entry (issue #114). The caller turns a
    non-empty return into ``last_err`` and retries.
    """
    if cls is None:
        return (f"generated code produced no strategy class "
                f"(expected {expected or 'a BacktestStrategy subclass'})")
    if not expected:
        return ""
    actual = getattr(cls, "__name__", "") or "<unnamed>"
    if actual == expected:
        return ""
    return f"class must be named {expected}, got {actual}"


def plan_sample_rule(design_total: int, new_count: int) -> str:
    """The evolution plan prompt's small-sample rule, on the right base.

    The rule ("too few trades → continue collecting data, no change")
    has to be measured against the DESIGN-WINDOW total, but the trade
    list the model receives is a DELTA: only the trades new since the
    previous run's watermark. The model kept applying the <30 rule to
    that short list and answering ``no_change`` almost every week — the
    09-12 run sent 3 trades of a 130-trade design window, and issue #94's
    run sent 1 of 14 (issue #114).

    ``design_total`` is the design-window trade count (the same number
    the context block reports as "Simulated (design window): N trades");
    ``new_count`` is how many of them appear in the list below.
    """
    applies = design_total < MIN_TRADES
    if 0 <= new_count < design_total:
        scope = (
            f"樣本大小規則 Sample-size rule — it applies to the "
            f"DESIGN-WINDOW TOTAL ({design_total} trades), NOT to the trade "
            f"list below. The list below is a DELTA: only the {new_count} "
            f"trade{'' if new_count == 1 else 's'} new since the previous "
            f"evolution run. The earlier "
            f"design-window trades were analysed in a previous run and are "
            f"already reflected in the aggregate metrics and fitness above, "
            f"so a short list is NOT a reason for 「no change」 and does not "
            f"trigger the small-sample rule.")
    else:
        scope = (
            f"樣本大小規則 Sample-size rule — it applies to the "
            f"DESIGN-WINDOW TOTAL ({design_total} trades); the trade list "
            f"below covers that whole window.")
    rule = (
        f"Only when the design window itself is too small (fitness "
        f"composite gated / fewer than {MIN_TRADES} design-window trades) "
        f"is「繼續收集數據，暫不修改 continue collecting data, no change」the "
        f"correct plan — say so explicitly then.")
    verdict = (
        f"With {design_total} design-window trades the rule DOES apply here."
        if applies else
        f"With {design_total} design-window trades the rule does NOT apply "
        f"here — propose one concrete change.")
    return f"{scope} {rule} {verdict}"


def plan_directives_block() -> str:
    """Machine-readable JSON trailer the evolution plan prompt requires.

    Must NOT ask the model for numeric holdout criteria. Copied example
    PF/WR bars (``profit_factor_min`` 1.2 / ``win_rate_min`` 0.45) were
    written into ``directives["criteria"]`` and FAILed Path A candidates
    that would have passed the default not-worse-than-baseline path
    (TMF00_0422 2026-09-19). Leave the JSON as ``action`` only so
    ``parse_plan_directives`` returns ``criteria=None``.
    """
    return (
        "## 機器可讀指令 Machine-readable directives (MANDATORY)\n"
        "END your reply with a fenced json block, nothing after it. Example:\n"
        "```json\n"
        '{"action": "change"}\n'
        "```\n"
        '- action: "change" when proposing a change; "no_change" when the '
        "plan is to keep running / collect data.\n"
        "- Do NOT emit numeric holdout pass/fail criteria. Leave the JSON "
        "as action only (omit any criteria object) so the pipeline uses "
        "its default not-worse-than-baseline verdict.\n"
    )


@dataclass
class ABResult:
    """One side of the A/B validation backtest."""
    name: str
    result: BacktestResult | None = None
    fitness: FitnessResult | None = None
    error: str = ""

    @property
    def metrics(self) -> PerformanceMetrics | None:
        return self.result.metrics if self.result else None


def run_ab_backtest(
    strategy_cls,
    bars,
    point_value: int,
    name: str,
    capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
    *,
    fill_mode: str = "next_open",
    cost_per_rt_twd: float | None = None,
    ambiguous_bar_policy: str = "stop_first",
    session_force_close: bool = False,
) -> ABResult:
    """Backtest one strategy class (default-constructed) on the given bars.

    Both sides of the A/B get identical treatment — default params, same
    bars, same fill mode — so the comparison isolates the code change.
    Never raises; failures come back in ``error``.

    Defaults reflect honest execution semantics:
    - ``fill_mode="next_open"`` (D8: live/GUI parity, no close-fill lookahead)
    - ``ambiguous_bar_policy="stop_first"`` (conservative intra-bar SL/TP)
    - ``cost_per_rt_twd`` defaults to ``default_cost_for_point_value(point_value)``
    - Raw 1-min feeds are automatically aggregated to the strategy's native
      timeframe via ``bars_for_strategy`` (D14).

    ``capital_base`` (TWD) is the starting equity both the engine's
    ``max_drawdown_pct`` and the fitness composite measure drawdown
    against, so the plan's ``max_drawdown_pct_max`` criterion means
    something (issue #119).
    """
    try:
        strategy = strategy_cls()
        feed = bars_for_strategy(strategy, bars)
        effective_cost = (
            default_cost_for_point_value(point_value)
            if cost_per_rt_twd is None
            else float(cost_per_rt_twd)
        )
        engine = BacktestEngine(
            strategy,
            point_value=point_value,
            max_bars=max(5000, len(feed)),
            fill_mode=fill_mode,
            initial_balance=capital_base,
            cost_per_rt_twd=effective_cost,
            ambiguous_bar_policy=ambiguous_bar_policy,
            session_force_close=session_force_close,
        )
        result = engine.run(feed)
        fitness = compute_fitness_from_trades(
            result.trades, result.equity_curve, capital_base=capital_base)
        return ABResult(name=name, result=result, fitness=fitness)
    except Exception as e:
        return ABResult(name=name, error=f"[{type(e).__name__}] {e}")


@dataclass
class EvolutionVerdict:
    passed: bool
    reasons: list[str] = field(default_factory=list)
    used_criteria: bool = False
    # Holdout sits in the latest calendar month and the prior-month OOS
    # check did not clear (issue #153). Never a pool promotion.
    provisional: bool = False
    # Observation only (per-month nets, latest label, edge, share,
    # ablation slack, reasons). Set by decide_month_gates. Does not
    # affect passed / provisional. Other verdicts leave it None.
    month_gates: dict | None = None
    # Sentence combine_evolution_verdicts appends when provisional.
    # Empty for layers that are not a month-gate verdict.
    provisional_rule: str = ""


def decide_verdict(baseline: ABResult, candidate: ABResult,
                   criteria: dict[str, float] | None, *,
                   require_abs_pf: bool = True) -> EvolutionVerdict:
    """PASS/FAIL the candidate.

    With plan criteria: every specified criterion must hold (absolute
    checks on the candidate). Without: default guard — candidate must
    not be worse than baseline on profit factor AND max drawdown.
    Either way the trade floor applies. The ABS_PF_FLOOR profitability
    floor applies unless ``require_abs_pf`` is false (paper relative
    path only — the real-money path never clears that flag). The plan's
    criteria cannot override either floor while it is in force.
    """
    if candidate.error:
        return EvolutionVerdict(False, [f"candidate backtest error: {candidate.error}"])
    cm = candidate.metrics
    if cm is None or cm.total_trades == 0:
        return EvolutionVerdict(False, ["candidate produced 0 trades — nothing to validate"])

    reasons: list[str] = []
    base_n = (baseline.metrics.total_trades
              if baseline.metrics is not None else None)
    floor = candidate_trade_floor(base_n)
    floor_ok = cm.total_trades >= floor
    if not floor_ok:
        reasons.append(
            f"hard floor: candidate has {cm.total_trades} trades "
            f"(< {floor}, floor = max({MIN_CANDIDATE_TRADES_ABS}, "
            f"{CANDIDATE_TRADES_RATIO:.0%} of baseline's "
            f"{base_n if base_n else '?'}) ) — looks like the change "
            f"filtered (nearly) everything away")

    # Absolute profitability floor — applies on the real-money path and
    # on the paper path while paper_gate is absolute. The plan's criteria
    # cannot relax it. The paper relative path drops it (P1); collapse
    # guards and the trade floor stay.
    cpf_abs = ("INF" if cm.profit_factor == float("inf")
               else f"{cm.profit_factor:.2f}")
    if require_abs_pf:
        pf_ok = cm.profit_factor >= ABS_PF_FLOOR
        reasons.append(
            f"hard floor: PF {cpf_abs} ≥ {ABS_PF_FLOOR:g} (absolute — a "
            f"net-losing candidate can never pass): {'✓' if pf_ok else '✗'}")
    else:
        pf_ok = True
        reasons.append(
            f"hard floor: PF {cpf_abs} — absolute PF ≥ {ABS_PF_FLOOR:g} "
            f"dropped on the paper relative path (real-money path keeps it)")

    if criteria:
        passed = floor_ok and pf_ok
        for key, val in criteria.items():
            if key == "max_drawdown_pct_max":
                ok = cm.max_drawdown_pct <= val
                reasons.append(f"MaxDD% {cm.max_drawdown_pct:.2f} ≤ {val:g}: {'✓' if ok else '✗'}")
            elif key == "profit_factor_min":
                ok = cm.profit_factor >= val
                pf = "INF" if cm.profit_factor == float("inf") else f"{cm.profit_factor:.2f}"
                reasons.append(f"PF {pf} ≥ {val:g}: {'✓' if ok else '✗'}")
            elif key == "win_rate_min":
                ok = cm.win_rate >= val
                reasons.append(f"WR {cm.win_rate * 100:.1f}% ≥ {val * 100:g}%: {'✓' if ok else '✗'}")
            elif key == "total_pnl_min":
                ok = cm.total_pnl >= val
                reasons.append(f"P&L {cm.total_pnl:+,} ≥ {val:+,.0f}: {'✓' if ok else '✗'}")
            else:
                continue
            passed = passed and ok
        return EvolutionVerdict(passed, reasons, used_criteria=True)

    # Default guard: not worse than baseline on PF and MaxDD.
    if baseline.error or baseline.metrics is None:
        return EvolutionVerdict(
            False, [f"baseline backtest error: {baseline.error or 'no result'}"])
    bm = baseline.metrics
    ok_pf = cm.profit_factor >= bm.profit_factor
    # Absolute drawdown, never dd% — see the DD_RATIO_FLOOR note above
    # (issue #114): a baseline that never went positive reports dd% 0.00
    # and no candidate with any drawdown could ever clear it.
    ok_dd = cm.max_drawdown <= bm.max_drawdown
    cpf = "INF" if cm.profit_factor == float("inf") else f"{cm.profit_factor:.2f}"
    bpf = "INF" if bm.profit_factor == float("inf") else f"{bm.profit_factor:.2f}"
    reasons.append(f"PF {cpf} vs baseline {bpf}: {'✓' if ok_pf else '✗'}")
    reasons.append(
        f"MaxDD {cm.max_drawdown:,} vs baseline {bm.max_drawdown:,} "
        f"(絕對值 absolute): {'✓' if ok_dd else '✗'}")
    return EvolutionVerdict(floor_ok and pf_ok and ok_pf and ok_dd, reasons)


def trade_key(t) -> tuple:
    """Identity of a trade for baseline/candidate overlap counting.

    Two trades are "the same trade" when both sides opened and closed at
    the same time, the same price and the same bar. Timestamps alone are
    not enough (a strategy can re-enter on the same bar at a different
    price) and prices alone are not enough (the same price recurs).
    ``getattr`` with defaults keeps this usable on hand-built or
    deserialized trade-likes that lack some fields.
    """
    return (
        getattr(t, "entry_dt", "") or "",
        getattr(t, "exit_dt", "") or "",
        getattr(t, "entry_price", 0),
        getattr(t, "exit_price", 0),
        getattr(t, "entry_bar_index", -1),
        getattr(t, "exit_bar_index", -1),
    )


def split_trade_overlap(base_trades: list,
                        cand_trades: list) -> tuple[int, int, int]:
    """Returns ``(shared, base_only, cand_only)`` trade counts.

    Multiset intersection, not set intersection — a strategy that takes
    the identical trade twice must count as two shared trades, otherwise
    a repetitive baseline looks artificially divergent.
    """
    bc = Counter(trade_key(t) for t in (base_trades or []))
    cc = Counter(trade_key(t) for t in (cand_trades or []))
    shared = sum((bc & cc).values())
    return shared, sum(bc.values()) - shared, sum(cc.values()) - shared


def _side_trades(side: ABResult) -> list | None:
    """The trade list behind an ABResult, or None when there isn't one.

    Hand-built fixtures and error sides carry no result — callers use
    None to mean "skip the trade-level gate", never "zero trades".
    """
    res = getattr(side, "result", None)
    if res is None:
        return None
    trades = getattr(res, "trades", None)
    return list(trades) if trades is not None else None


def design_cutoff_index(trades: list, start: int, cut: str) -> int:
    """First index ≥ ``start`` whose exit_dt falls in the holdout (≥ cut).

    Trades are appended in close order, so the holdout is a suffix of
    the list: everything before the returned index is design evidence,
    everything from it on is withheld. Trades with no exit_dt can't be
    dated — they stay in the design set (conservative: the AI may see
    them, the verdict window never contains them since they predate
    the live session's recent tail).

    ``cut`` is a "YYYY-MM-DD HH:MM" string — zero-padded ISO ordering
    makes lexicographic comparison correct.
    """
    for i in range(start, len(trades)):
        ed = getattr(trades[i], "exit_dt", "")
        if ed and ed >= cut:
            return i
    return len(trades)


def compute_design_cut(trades: list, holdout_days: int) -> str:
    """The design/holdout boundary as a "YYYY-MM-DD HH:MM" string.

    Anchored at the LAST trade's exit (the evidence timeline), not the
    wall clock — a bot idle for weeks would otherwise put its entire
    history in the design set and leave an empty holdout. Falls back
    to "" (no holdout) when no trade is parseable.
    """
    last_exit = ""
    for t in reversed(trades):
        ed = getattr(t, "exit_dt", "")
        if ed:
            last_exit = ed
            break
    if not last_exit:
        return ""
    try:
        from datetime import datetime as _dt
        anchor = _dt.strptime(last_exit[:16], "%Y-%m-%d %H:%M")
    except ValueError:
        return ""
    return (anchor - timedelta(days=holdout_days)).strftime("%Y-%m-%d %H:%M")


def split_train_test(bars: list, train_days: int,
                     test_days: int) -> tuple[list, list]:
    """Walk-forward split anchored at the END of ``bars`` (same semantics
    as evaluator._split_train_test): the most recent ``test_days`` form
    the out-of-sample test window, the ``train_days`` before it the
    in-sample window. Older bars are discarded.
    """
    if not bars:
        return [], []
    end = bars[-1].dt
    test_start = end - timedelta(days=test_days)
    train_start = test_start - timedelta(days=train_days)
    train = [b for b in bars if train_start <= b.dt < test_start]
    test = [b for b in bars if b.dt >= test_start]
    return train, test


@dataclass
class DeepResult:
    """One side of the walk-forward validation."""
    name: str
    train: ABResult
    test: ABResult
    fragile: bool = False
    mc_variance: float = 0.0
    train_span: str = ""
    test_span: str = ""


def _span_desc(bars: list) -> str:
    if not bars:
        return "(empty)"
    return (f"{bars[0].dt:%Y-%m-%d} → {bars[-1].dt:%Y-%m-%d} "
            f"({len(bars)} bars)")


def run_deep_validation(strategy_cls, bars, point_value: int, name: str,
                        train_days: int, test_days: int,
                        monte_carlo: bool = True,
                        capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
                        *,
                        fill_mode: str = "next_open",
                        cost_per_rt_twd: float | None = None,
                        ambiguous_bar_policy: str = "stop_first",
                        session_force_close: bool = False,
                        ) -> DeepResult:
    """Walk-forward validation per the SEE spec: backtest the train and
    test windows separately; optionally Monte Carlo the train window
    (±10% jitter on numeric __init__ defaults — a candidate whose edge
    evaporates under tiny param changes is curve-fit, not improved).
    """
    train, test = split_train_test(bars, train_days, test_days)
    extra: dict[str, Any] = {}
    if fill_mode != "next_open":
        extra["fill_mode"] = fill_mode
    if cost_per_rt_twd is not None:
        extra["cost_per_rt_twd"] = cost_per_rt_twd
    if ambiguous_bar_policy != "stop_first":
        extra["ambiguous_bar_policy"] = ambiguous_bar_policy
    if session_force_close:
        extra["session_force_close"] = session_force_close
    tr = run_ab_backtest(strategy_cls, train, point_value, f"{name} train",
                         capital_base=capital_base, **extra)
    te = run_ab_backtest(strategy_cls, test, point_value, f"{name} test",
                         capital_base=capital_base, **extra)
    fragile = False
    mc_var = 0.0
    if monte_carlo and not tr.error and train:
        try:
            from .evaluator import MC_FRAGILE_VARIANCE, monte_carlo_robustness
            _, mc_var = monte_carlo_robustness(
                strategy_cls, train, point_value,
                fill_mode=fill_mode,
                capital_base=capital_base,
                cost_per_rt_twd=cost_per_rt_twd,
                ambiguous_bar_policy=ambiguous_bar_policy,
                session_force_close=session_force_close,
            )
            fragile = mc_var > MC_FRAGILE_VARIANCE
        except Exception:
            pass  # robustness check is best-effort, never kills the run
    return DeepResult(name=name, train=tr, test=te, fragile=fragile,
                      mc_variance=mc_var, train_span=_span_desc(train),
                      test_span=_span_desc(test))


def decide_deep_verdict(baseline: DeepResult, candidate: DeepResult,
                        criteria: dict[str, float] | None, *,
                        require_abs_pf: bool = True) -> EvolutionVerdict:
    """Walk-forward verdict: the OUT-OF-SAMPLE test window decides.

    Gates, in order: candidate must run in the test window; the mutation
    must actually express itself (enough holdout trades that differ from
    the baseline's); must not be Monte Carlo fragile; OOS fitness
    composite must not be below the baseline's (skipped when both are
    gated by small samples); then the plan's criteria / default guard
    apply to the test-window metrics via ``decide_verdict`` (which also
    enforces the trade floor AND, unless the paper relative path cleared
    ``require_abs_pf``, the absolute ABS_PF_FLOOR).
    """
    if candidate.test.error:
        return EvolutionVerdict(
            False, [f"candidate test-window error: {candidate.test.error}"])
    cm = candidate.test.metrics
    if cm is None or cm.total_trades == 0:
        return EvolutionVerdict(
            False, ["candidate produced 0 trades in the test window"])

    reasons: list[str] = []
    passed = True

    # No-op mutation gate (issue #99): when both sides expose their trade
    # lists, compare them trade-by-trade. Near-identical holdouts mean the
    # change never expressed — the metric comparison downstream is then
    # measuring noise, not the mutation. Silently skipped when either side
    # has no trade list (hand-built fixtures, error sides).
    base_test_trades = _side_trades(baseline.test)
    cand_test_trades = _side_trades(candidate.test)
    if base_test_trades is not None and cand_test_trades is not None:
        shared, base_only, cand_only = split_trade_overlap(
            base_test_trades, cand_test_trades)
        divergent = base_only + cand_only
        if divergent < MIN_EXPRESSED_TRADES:
            reasons.append(
                f"no-op mutation: only {divergent} divergent trades in the "
                f"holdout ({shared} identical) — the change did not express; "
                f"nothing to judge ✗ (defer to next window)")
            passed = False
        else:
            reasons.append(
                f"mutation expressed: {divergent} divergent holdout trades "
                f"({base_only} baseline-only / {cand_only} candidate-only, "
                f"{shared} identical) ✓")

    if candidate.fragile:
        reasons.append(
            f"Monte Carlo FRAGILE: CV {candidate.mc_variance:.2f} > 0.30 — "
            f"±10% param jitter destabilizes results (curve-fit)")
        passed = False
    elif candidate.mc_variance > 0:
        reasons.append(
            f"Monte Carlo robustness: CV {candidate.mc_variance:.2f} ≤ 0.30 ✓")

    cf, bf = candidate.test.fitness, baseline.test.fitness
    if cf is not None and bf is not None and not (cf.gated and bf.gated):
        ok = cf.composite >= bf.composite
        reasons.append(
            f"OOS composite {cf.composite:.3f} vs baseline "
            f"{bf.composite:.3f}: {'✓' if ok else '✗'}")
        passed = passed and ok
    else:
        reasons.append(
            "OOS composite gated on both sides (< 30 test-window trades) — "
            "composite gate skipped")

    # Design-window non-collapse gate: catastrophic in-sample degradation
    # means the change is curve-fit to a sub-period, no matter how the
    # (often small) holdout looks.
    ctm, btm = candidate.train.metrics, baseline.train.metrics
    if (ctm is not None and btm is not None
            and ctm.total_trades > 0 and btm.total_trades > 0):
        if btm.profit_factor not in (0.0, float("inf")):
            pf_ratio = ctm.profit_factor / btm.profit_factor
            ok = pf_ratio >= TRAIN_COLLAPSE_PF_RATIO
            reasons.append(
                f"design-window PF ratio {pf_ratio:.2f} ≥ "
                f"{TRAIN_COLLAPSE_PF_RATIO:g}: {'✓' if ok else '✗ (collapse)'}")
            passed = passed and ok
        # Absolute drawdown (issue #114) — dd% carries the zero-peak
        # sentinel; the floor here only guards division by zero.
        base_dd = max(btm.max_drawdown, DD_RATIO_FLOOR)
        dd_ratio = ctm.max_drawdown / base_dd
        ok = dd_ratio <= TRAIN_COLLAPSE_DD_RATIO
        reasons.append(
            f"design-window MaxDD ratio {dd_ratio:.2f} ≤ "
            f"{TRAIN_COLLAPSE_DD_RATIO:g} ({ctm.max_drawdown:,} vs baseline "
            f"{btm.max_drawdown:,} 絕對值 absolute): "
            f"{'✓' if ok else '✗ (collapse)'}")
        passed = passed and ok

    # The plan's absolute dd criterion is window-length sensitive —
    # check it on the train window (the long-window basis the AI's
    # threshold was anchored on) and replace it with a relative gate
    # on the holdout.
    holdout_criteria = dict(criteria) if criteria else None
    dd_max = (holdout_criteria.pop("max_drawdown_pct_max", None)
              if holdout_criteria else None)
    if dd_max is not None and candidate.train.metrics is not None \
            and candidate.train.metrics.total_trades > 0:
        tdd = candidate.train.metrics.max_drawdown_pct
        ok = tdd <= dd_max
        reasons.append(
            f"train-window MaxDD% {tdd:.2f} ≤ {dd_max:g} "
            f"(plan dd criterion, long-window basis): {'✓' if ok else '✗'}")
        passed = passed and ok
    btm_test = baseline.test.metrics
    if btm_test is not None and btm_test.total_trades > 0:
        # Absolute drawdown (issue #114) — see DD_RATIO_FLOOR.
        bdd = max(btm_test.max_drawdown, DD_RATIO_FLOOR)
        dd_ratio = cm.max_drawdown / bdd
        ok = dd_ratio <= HOLDOUT_DD_RATIO_MAX
        reasons.append(
            f"holdout MaxDD ratio {dd_ratio:.2f} ≤ "
            f"{HOLDOUT_DD_RATIO_MAX:g} ({cm.max_drawdown:,} vs baseline "
            f"{btm_test.max_drawdown:,} 絕對值 absolute): "
            f"{'✓' if ok else '✗'}")
        passed = passed and ok

    sub = decide_verdict(baseline.test, candidate.test,
                         holdout_criteria or None,
                         require_abs_pf=require_abs_pf)
    reasons.extend(sub.reasons)
    passed = passed and sub.passed

    if passed and cm.total_trades < 30:
        reasons.append(
            f"⚠ OOS 樣本少 small holdout sample ({cm.total_trades} trades "
            f"< 30) — PASS is PROVISIONAL; the rolling weekly holdout and "
            f"paper incubation provide the statistical confirmation")
    return EvolutionVerdict(passed, reasons, used_criteria=bool(criteria))


def format_deep_verdict_block(baseline: DeepResult, candidate: DeepResult,
                              verdict: EvolutionVerdict, data_desc: str,
                              saved_as: str = "") -> str:
    """Human-readable walk-forward verdict for the chat log."""
    lines = [
        f"🧬 EVO VERDICT (walk-forward) — {'PASS ✅' if verdict.passed else 'FAIL ❌'}",
        f"資料 Data: {data_desc}",
        f"訓練期 Train (design evidence): {candidate.train_span}",
        f"測試期 Test (holdout — UNSEEN by design, decides verdict): {candidate.test_span}",
        "── 訓練期 Design window (in-sample) ──",
        _side_summary(baseline.train),
        _side_summary(candidate.train),
        "── 測試期 Holdout (out-of-sample) ──",
        _side_summary(baseline.test),
        _side_summary(candidate.test),
        ("依計畫標準 plan criteria + walk-forward gates:" if verdict.used_criteria
         else "預設門檻 default guard + walk-forward gates:"),
    ]
    lines.extend(f"  {r}" for r in verdict.reasons)
    lines.extend(_verdict_trailer(verdict, saved_as))
    return "\n".join(lines)


def _verdict_trailer(verdict: EvolutionVerdict, saved_as: str, *,
                     pool_promoted: str = "") -> list[str]:
    """The saved-as / rejected footer shared by every verdict formatter.

    ``pool_promoted`` is the StrategyPool id when a clean PASS was
    recorded as ``validated``. That path does not touch StrategyStore
    or the STRATEGIES dropdown (issue #153).
    """
    if verdict.passed and pool_promoted:
        return [
            f"已晉升 StrategyPool status=validated ({pool_promoted}) — "
            f"未寫入 StrategyStore、未註冊 STRATEGIES 下拉選單。"
            f"部署仍需手動 Operator deploy stays manual.",
        ]
    if verdict.passed and saved_as:
        return [
            f"已存檔 Saved as「{saved_as}」— 部署仍需手動 deploy manually when ready.",
            "建議孵化 Forward incubation: deploy it in PAPER mode on the same "
            "session for ≥14 days / ≥30 trades before switching to "
            "semi_auto — the future is the only true out-of-sample test.",
        ]
    if not verdict.passed:
        lines = ["候選未通過，未存檔 Candidate rejected — nothing was saved."]
        if verdict.provisional:
            lines.append("PROVISIONAL — never auto-save.")
        return lines
    return []


def _side_summary(side: ABResult) -> str:
    if side.error:
        return f"  {side.name}: ERROR {side.error}"
    m = side.metrics
    pf = "INF" if m.profit_factor == float("inf") else f"{m.profit_factor:.2f}"
    comp = ""
    if side.fitness is not None:
        gated = " (gated)" if side.fitness.gated else ""
        comp = f" | composite {side.fitness.composite:.3f}{gated}"
    # Both drawdown figures: the gates compare the absolute one
    # (issue #114), so printing dd% alone made the reasons unreadable.
    return (f"  {side.name}: {m.total_trades} trades | "
            f"P&L {m.total_pnl:+,} | PF {pf} | "
            f"WR {m.win_rate * 100:.1f}% | MaxDD {m.max_drawdown:,} "
            f"({m.max_drawdown_pct:.2f}%){comp}")


def format_verdict_block(baseline: ABResult, candidate: ABResult,
                         verdict: EvolutionVerdict, window_desc: str,
                         saved_as: str = "") -> str:
    """Human-readable verdict for the chat log."""
    lines = [
        f"🧬 EVO VERDICT — {'PASS ✅' if verdict.passed else 'FAIL ❌'}",
        f"驗證範圍 Validation window: {window_desc}",
        _side_summary(baseline),
        _side_summary(candidate),
    ]
    header = ("依計畫標準 plan criteria:" if verdict.used_criteria
              else "預設門檻 default guard (not worse than baseline):")
    lines.append(header)
    lines.extend(f"  {r}" for r in verdict.reasons)
    lines.extend(_verdict_trailer(verdict, saved_as))
    return "\n".join(lines)


# ── Multi-fold paired validation (issue #99) ──────────────────────────
#
# A single 14-day holdout on a strategy that trades ~30×/month is
# statistically meaningless: 14 trades decide whether a change ships.
# This layer instead slices the SAME continuous backtest into
# consecutive rolling windows and compares the two sides fold by fold,
# so the evidence is paired (identical market data per fold) and pooled
# across months. It is additive — the walk-forward path above is
# untouched — and works on any trade list, including recorded live
# trades, because nothing here touches bars.


@dataclass
class WindowStats:
    """Trade statistics for one side inside one fold."""
    n: int = 0
    pnl: int = 0
    wins: int = 0
    gross_win: int = 0
    gross_loss: int = 0
    profit_factor: float = 0.0
    max_drawdown: int = 0   # points, peak-to-trough on cumulative P&L


def window_stats(trades: list) -> WindowStats:
    """Summarize a trade list.

    Deliberately independent of ``calculate_metrics`` (which needs an
    equity curve and a balance): a fold is a slice of trades with no
    equity curve of its own, and drawdown here is in POINTS, not the
    percentage that explodes on short windows (see HOLDOUT_DD_RATIO_MAX).
    Win/loss classification matches calculate_metrics: pnl > 0 wins,
    pnl ≤ 0 loses.
    """
    trades = list(trades or [])
    if not trades:
        return WindowStats()
    pnls = [int(getattr(t, "pnl", 0) or 0) for t in trades]
    wins = sum(1 for p in pnls if p > 0)
    gross_win = sum(p for p in pnls if p > 0)
    gross_loss = abs(sum(p for p in pnls if p <= 0))
    if gross_loss > 0:
        pf = gross_win / gross_loss
    else:
        pf = float("inf") if wins > 0 else 0.0
    peak = cum = mdd = 0
    for p in pnls:
        cum += p
        peak = max(peak, cum)
        mdd = max(mdd, peak - cum)
    return WindowStats(n=len(trades), pnl=sum(pnls), wins=wins,
                       gross_win=gross_win, gross_loss=gross_loss,
                       profit_factor=pf, max_drawdown=mdd)


@dataclass
class Fold:
    """One rolling ``[start, end)`` window with both sides' results."""
    start: str                  # "YYYY-MM-DD HH:MM", inclusive
    end: str                    # "YYYY-MM-DD HH:MM", exclusive
    base: WindowStats
    cand: WindowStats
    shared: int
    base_only: int
    cand_only: int
    delta: int                  # cand.pnl - base.pnl


_FOLD_DT_FMT = "%Y-%m-%d %H:%M"


def _last_exit_dt(*trade_lists: list) -> str:
    """Latest exit_dt across the given lists ("" when none is dated).

    String max, not datetime max — exit_dt is zero-padded ISO so
    lexicographic ordering is chronological (same trick as
    ``design_cutoff_index``), and undated trades sort to "" harmlessly.
    """
    latest = ""
    for trades in trade_lists:
        for t in (trades or []):
            ed = getattr(t, "exit_dt", "") or ""
            if ed > latest:
                latest = ed
    return latest


def _bucket_trades(trades: list, start: str, end: str) -> list:
    """Trades whose exit_dt falls in ``[start, end)``. Undated ones are
    dropped — they can't be assigned to a fold, and guessing would
    silently credit the wrong window."""
    out = []
    for t in trades:
        ed = getattr(t, "exit_dt", "") or ""
        if ed and start <= ed < end:
            out.append(t)
    return out


def _any_trade_before(trades: list, cut: str) -> bool:
    for t in trades:
        ed = getattr(t, "exit_dt", "") or ""
        if ed and ed < cut:
            return True
    return False


def analyze_folds(base_trades: list, cand_trades: list, fold_days: int = 14,
                  max_folds: int = 10,
                  span_end: str | None = None) -> list[Fold]:
    """Slice both trade lists into consecutive rolling folds.

    Anchored at ``span_end`` (exclusive) or, by default, at the latest
    exit across both sides — the evidence timeline, not the wall clock,
    for the same reason ``compute_design_cut`` uses it. The derived
    anchor is rounded UP to the next midnight: windows are half-open, so
    anchoring exactly on the last exit would push that trade out of its
    own fold, and day-aligned boundaries read better in the report.

    Windows walk backward until the trades run out or ``max_folds`` is
    reached, then come back in CHRONOLOGICAL order — ``folds[-1]`` is the
    most recent window, i.e. the true holdout. Leading (oldest) folds
    where neither side traded are dropped; interior and trailing empty
    folds are kept, because "the candidate stopped trading" is evidence.
    """
    base_trades = list(base_trades or [])
    cand_trades = list(cand_trades or [])
    if span_end:
        anchor_s = span_end
    else:
        anchor_s = _last_exit_dt(base_trades, cand_trades)
    if not anchor_s:
        return []
    try:
        anchor = datetime.strptime(anchor_s[:16], _FOLD_DT_FMT)
    except ValueError:
        return []
    if span_end:
        end = anchor
    else:
        end = (datetime(anchor.year, anchor.month, anchor.day)
               + timedelta(days=1))

    bounds: list[tuple[str, str]] = []
    while len(bounds) < max_folds:
        start = end - timedelta(days=fold_days)
        s_str, e_str = (start.strftime(_FOLD_DT_FMT),
                        end.strftime(_FOLD_DT_FMT))
        bounds.append((s_str, e_str))
        if not (_any_trade_before(base_trades, s_str)
                or _any_trade_before(cand_trades, s_str)):
            break
        end = start

    folds: list[Fold] = []
    for s_str, e_str in reversed(bounds):
        bt = _bucket_trades(base_trades, s_str, e_str)
        ct = _bucket_trades(cand_trades, s_str, e_str)
        bs, cs = window_stats(bt), window_stats(ct)
        shared, base_only, cand_only = split_trade_overlap(bt, ct)
        folds.append(Fold(start=s_str, end=e_str, base=bs, cand=cs,
                          shared=shared, base_only=base_only,
                          cand_only=cand_only, delta=cs.pnl - bs.pnl))
    while folds and folds[0].base.n == 0 and folds[0].cand.n == 0:
        folds.pop(0)
    return folds


def _fmt_pf(pf: float) -> str:
    return "INF" if pf == float("inf") else f"{pf:.2f}"


def decide_multifold_verdict(
        folds: list[Fold],
        criteria: dict[str, float] | None = None, *,
        require_abs_pf: bool = True,
        min_nonempty: int | None = None,
        min_divergent: int | None = None,
        majority: float | None = None) -> EvolutionVerdict:
    """PASS/FAIL from pooled, paired out-of-sample evidence.

    Gates (all ANDed, every one leaves a reason line): the most recent
    fold must be profitable in absolute terms (ABS_PF_FLOOR — the
    issue #99 loophole) unless ``require_abs_pf`` is false; the mutation
    must have expressed itself; at least ``min_nonempty`` (default
    ``MIN_NONEMPTY_FOLDS``) folds have candidate trades and at least
    ``min_divergent`` (default ``MIN_DIVERGENT_FOLDS``) folds actually
    differ (issue #153, checked before majority); the candidate must
    beat the baseline in at least
    half the folds where the two differ (or ``majority``, when given);
    and the paired total must be positive. Plan criteria, when given,
    apply to the candidate's AGGREGATE across all folds.

    The default arguments reproduce the real-money / absolute path.
    The paper relative path passes ``require_abs_pf=False``, a higher
    nonempty floor, and a 60% majority. It does not change fold
    construction.
    """
    if not folds:
        return EvolutionVerdict(
            False, ["no folds — not enough dated trade history to validate"])
    cand_total = sum(f.cand.n for f in folds)
    if cand_total == 0:
        return EvolutionVerdict(
            False, [f"candidate produced 0 trades across {len(folds)} folds "
                    f"— nothing to validate"])

    reasons: list[str] = []
    passed = True

    # 1. Holdout floor — the most recent fold is the real out-of-sample
    #    window. On the absolute path a net-losing one can never pass.
    #    The paper relative path drops that PF floor and keeps the
    #    "no trades in the holdout" failure.
    holdout = folds[-1]
    if holdout.cand.n == 0:
        reasons.append(
            f"holdout fold ({holdout.start} → {holdout.end}): candidate made "
            f"no trades in the holdout fold ✗")
        passed = False
    elif not require_abs_pf:
        reasons.append(
            f"holdout fold PF {_fmt_pf(holdout.cand.profit_factor)} — "
            f"absolute PF ≥ {ABS_PF_FLOOR:g} dropped on the paper relative "
            f"path (real-money path keeps it)")
    else:
        pf_ok = holdout.cand.profit_factor >= ABS_PF_FLOOR
        note = ("✓" if pf_ok else
                f"✗ — candidate is net-losing in the most recent window "
                f"({holdout.start} → {holdout.end})")
        reasons.append(
            f"holdout fold PF {_fmt_pf(holdout.cand.profit_factor)} ≥ "
            f"{ABS_PF_FLOOR:g}: {note}")
        passed = passed and pf_ok

    # 2. No-op gate, pooled over every fold.
    divergent = sum(f.base_only + f.cand_only for f in folds)
    shared = sum(f.shared for f in folds)
    if divergent < MIN_EXPRESSED_TRADES:
        reasons.append(
            f"no-op mutation: only {divergent} divergent trades across "
            f"{len(folds)} folds ({shared} identical) — the change did not "
            f"express; nothing to judge ✗ (defer to next window)")
        passed = False
    else:
        reasons.append(
            f"mutation expressed: {divergent} divergent trades across "
            f"{len(folds)} folds ({shared} identical) ✓")

    # 2b. Sample floors (issue #153) — before majority. Two divergent
    #     folds is a coin flip; a candidate that barely traded cannot
    #     claim a majority.
    nonempty = [f for f in folds if f.cand.n > 0]
    nonempty_floor = (MIN_NONEMPTY_FOLDS if min_nonempty is None
                      else int(min_nonempty))
    n_ok = len(nonempty) >= nonempty_floor
    reasons.append(
        f"non-empty folds: {len(nonempty)} ≥ {nonempty_floor} "
        f"(cand.n>0): {'✓' if n_ok else '✗'}")
    passed = passed and n_ok

    div_folds = [f for f in folds if f.delta != 0]
    divergent_floor = (MIN_DIVERGENT_FOLDS if min_divergent is None
                       else int(min_divergent))
    d_ok = len(div_folds) >= divergent_floor
    reasons.append(
        f"divergent folds: {len(div_folds)} ≥ {divergent_floor} "
        f"before majority: {'✓' if d_ok else '✗'}")
    passed = passed and d_ok

    # 3. Fold majority — consistency, not one lucky month. Folds where
    #    both sides scored identically carry no directional information
    #    and are excluded from the count.
    if div_folds:
        wins = sum(1 for f in div_folds if f.delta > 0)
        if majority is None:
            ok = wins * 2 >= len(div_folds)
            need = "需 ≥ half"
        else:
            # Integer compare: 3/5 >= 0.60 must not fail on binary rounding.
            threshold = float(majority)
            ok = wins * 1000 >= int(round(threshold * 1000)) * len(div_folds)
            need = f"需 ≥ {threshold:.0%}"
        reasons.append(
            f"fold majority: candidate wins {wins}/{len(div_folds)} divergent "
            f"folds ({need}): {'✓' if ok else '✗'}")
        passed = passed and ok
    else:
        reasons.append(
            "fold majority: no fold shows a P&L difference — no directional "
            "evidence ✗")
        passed = False

    # 4. Paired total across the identical fold set.
    total_delta = sum(f.delta for f in folds)
    ok = total_delta > 0
    reasons.append(
        f"paired total Δ {total_delta:+,} > 0 (candidate − baseline over the "
        f"same {len(folds)} folds): {'✓' if ok else '✗'}")
    passed = passed and ok

    # 5. Plan criteria on the pooled candidate aggregate.
    if criteria:
        agg_n = cand_total
        agg_pnl = sum(f.cand.pnl for f in folds)
        agg_wins = sum(f.cand.wins for f in folds)
        agg_gw = sum(f.cand.gross_win for f in folds)
        agg_gl = sum(f.cand.gross_loss for f in folds)
        if agg_gl > 0:
            agg_pf = agg_gw / agg_gl
        else:
            agg_pf = float("inf") if agg_gw > 0 else 0.0
        agg_wr = agg_wins / agg_n if agg_n else 0.0
        for key, val in criteria.items():
            if key == "max_drawdown_pct_max":
                # dd% is window-length sensitive (a 14-day fold's tiny
                # peak inflates it arbitrarily) — the long-window check
                # in decide_deep_verdict is where this criterion belongs.
                reasons.append(
                    f"MaxDD% ≤ {val:g} skipped here — dd% is window-length "
                    f"sensitive, checked on the long window instead")
                continue
            if key == "profit_factor_min":
                ok = agg_pf >= val
                reasons.append(
                    f"pooled PF {_fmt_pf(agg_pf)} ≥ {val:g}: "
                    f"{'✓' if ok else '✗'}")
            elif key == "win_rate_min":
                ok = agg_wr >= val
                reasons.append(
                    f"pooled WR {agg_wr * 100:.1f}% ≥ {val * 100:g}%: "
                    f"{'✓' if ok else '✗'}")
            elif key == "total_pnl_min":
                ok = agg_pnl >= val
                reasons.append(
                    f"pooled P&L {agg_pnl:+,} ≥ {val:+,.0f}: "
                    f"{'✓' if ok else '✗'}")
            else:
                continue
            passed = passed and ok

    if passed and cand_total < 30:
        reasons.append(
            f"⚠ OOS 樣本少 small pooled sample ({cand_total} trades across "
            f"{len(folds)} folds < 30) — PASS is PROVISIONAL; the rolling "
            f"weekly holdout and paper incubation provide the statistical "
            f"confirmation")
    return EvolutionVerdict(passed, reasons, used_criteria=bool(criteria))


def run_multifold_validation(baseline_cls, candidate_cls, bars,
                             point_value: int, fold_days: int = 14,
                             max_folds: int = 10,
                             capital_base: int = DEFAULT_CAPITAL_BASE_TWD,
                             *,
                             fill_mode: str = "next_open",
                             cost_per_rt_twd: float | None = None,
                             ambiguous_bar_policy: str = "stop_first",
                             session_force_close: bool = False,
                             ) -> tuple[list[Fold], ABResult, ABResult]:
    """Backtest both sides ONCE over all bars, then slice into folds.

    Deliberately a single continuous run per side rather than one run per
    window (as ``run_deep_validation`` does): re-running each window
    cold-starts the strategy, so every window pays a warm-up penalty and
    loses positions open across its boundary. Slicing the trades of one
    continuous run keeps the folds contiguous and comparable.

    Returns ``(folds, baseline_ab, candidate_ab)``. On either side
    erroring, ``folds`` is empty — inspect ``.error`` on the ABResults.
    """
    bars = list(bars)
    extra: dict[str, Any] = {}
    if fill_mode != "next_open":
        extra["fill_mode"] = fill_mode
    if cost_per_rt_twd is not None:
        extra["cost_per_rt_twd"] = cost_per_rt_twd
    if ambiguous_bar_policy != "stop_first":
        extra["ambiguous_bar_policy"] = ambiguous_bar_policy
    if session_force_close:
        extra["session_force_close"] = session_force_close
    base_ab = run_ab_backtest(baseline_cls, bars, point_value, "基準 baseline",
                              capital_base=capital_base, **extra)
    cand_ab = run_ab_backtest(candidate_cls, bars, point_value, "候選 candidate",
                              capital_base=capital_base, **extra)
    if (base_ab.error or cand_ab.error
            or base_ab.result is None or cand_ab.result is None):
        return [], base_ab, cand_ab
    folds = analyze_folds(base_ab.result.trades, cand_ab.result.trades,
                          fold_days=fold_days, max_folds=max_folds)
    return folds, base_ab, cand_ab


def format_multifold_block(folds: list[Fold], verdict: EvolutionVerdict,
                           data_desc: str, saved_as: str = "") -> str:
    """Human-readable multi-fold verdict for the chat log."""
    lines = [
        f"🧬 EVO VERDICT (multi-fold) — "
        f"{'PASS ✅' if verdict.passed else 'FAIL ❌'}",
        f"資料 Data: {data_desc}",
        f"滾動折數 Rolling folds: {len(folds)} "
        f"(最新在最後 newest last — that fold is the true holdout)",
    ]
    for i, f in enumerate(folds, 1):
        lines.append(
            f"  #{i} {f.start} → {f.end} | "
            f"base {f.base.n}/{f.base.pnl:+,} | "
            f"cand {f.cand.n}/{f.cand.pnl:+,} | "
            f"Δ {f.delta:+,} | shared {f.shared}")
    lines.append("依計畫標準 plan criteria + paired fold gates:"
                 if verdict.used_criteria
                 else "預設門檻 default paired fold gates:")
    lines.extend(f"  {r}" for r in verdict.reasons)
    lines.extend(_verdict_trailer(verdict, saved_as))
    return "\n".join(lines)


# ── Month gates (issue #153) ──────────────────────────────────────────
#
# A single recent holdout can be entirely inside the latest calendar
# month. EMA50→80 cleared that window because September carried more
# than the whole full-sample edge while May–Aug fell through the
# baseline−5k floor. These checks use exit-month nets from one
# continuous run (the same trades ``run_multifold_validation`` slices).

_MINUS = "−"  # U+2212 — matches the Kai calibration fail lines
_MONTH_ABBR = (
    "", "Jan", "Feb", "Mar", "Apr", "May", "Jun",
    "Jul", "Aug", "Sep", "Oct", "Nov", "Dec",
)


def _signed(n: int) -> str:
    """``+35670`` / ``−8430`` with no thousands separator."""
    n = int(n)
    if n < 0:
        return f"{_MINUS}{abs(n)}"
    return f"+{n}"


def _month_of(stamp: str) -> str:
    """``YYYY-MM`` from an exit/holdout stamp, or ``""``."""
    s = stamp or ""
    if len(s) >= 7 and s[4] == "-" and s[:4].isdigit() and s[5:7].isdigit():
        month = int(s[5:7])
        if 1 <= month <= 12 and int(s[:4]) > 0:
            return s[:7]
    return ""


def _month_label(ym: str) -> str:
    month = int(ym[5:7]) if len(ym) >= 7 else 0
    if 1 <= month <= 12:
        return _MONTH_ABBR[month]
    return ym


def _by_month(trades: list) -> dict[str, list]:
    buckets: dict[str, list] = {}
    for t in trades or []:
        mk = _month_of(getattr(t, "exit_dt", "") or "")
        if not mk:
            continue
        buckets.setdefault(mk, []).append(t)
    return buckets


def _pnl_of(trades: list) -> int:
    return sum(int(getattr(t, "pnl", 0) or 0) for t in trades)


def holdout_window_start(bars, test_days: int) -> str:
    """Start of the deep holdout, ``YYYY-MM-DD HH:MM``.

    Same anchor as ``split_train_test``: the last bar minus
    ``test_days``. Empty when the window can't be dated.
    """
    if not bars or not test_days or test_days <= 0:
        return ""
    end = getattr(bars[-1], "dt", None)
    if end is None:
        return ""
    try:
        start = end - timedelta(days=int(test_days))
    except (TypeError, ValueError):
        return ""
    try:
        return start.strftime("%Y-%m-%d %H:%M")
    except (TypeError, ValueError, AttributeError):
        return ""


def _month_rows(base_b: dict[str, list], cand_b: dict[str, list],
                months: set[str]) -> list[dict]:
    """Per-month base/cand nets, oldest month first."""
    rows = []
    for month in sorted(months):
        base_net = _pnl_of(base_b.get(month, []))
        cand_net = _pnl_of(cand_b.get(month, []))
        rows.append({
            "month": month,
            "label": _month_label(month),
            "base_net": base_net,
            "cand_net": cand_net,
            "delta": cand_net - base_net,
        })
    return rows


def _share_pct(latest_delta: int, edge: int) -> float | None:
    """Displayed share in percent, same rounding as the reason line."""
    if edge == 0:
        return None
    return float(f"{(latest_delta / edge) * 100:.1f}")


def _month_gates_observation(
        month_rows: list[dict],
        *,
        latest: str,
        latest_label: str,
        edge: int | None,
        latest_delta: int | None,
        share_pct: float | None,
        share_applied: bool,
        ablation_slack: int | None,
        base_prior_net: int | None,
        cand_prior_net: int | None,
        floor: int | None,
        holdout_start: str | None,
        passed: bool,
        provisional: bool,
        reasons: list[str],
        slack_mode: str = MONTH_SLACK_FLAT,
        slack_allowance: int | None = None,
        gate3_slack: int = 0,
        sigma_per_trade: float | None = None,
        n_prior_cand: int | None = None,
        latest_sessions: int | None = None,
        latest_def: str = MONTH_GATE_LATEST_MAX,
        folded_from: str = "") -> dict:
    """Inputs and reasons behind one month-gate verdict.

    Observability only — callers must not treat this dict as a second
    decision. ``passed`` is copied from the verdict that was already
    decided.

    ``ablation_slack`` is the margin above the floor (candidate prior
    net minus floor), the same field the #154 log pinned. The allowance
    itself is ``slack_allowance``.
    """
    return {
        "months": month_rows,
        "latest": latest,
        "latest_label": latest_label,
        "edge": edge,
        "latest_delta": latest_delta,
        "share_pct": share_pct,
        "share_applied": share_applied,
        "ablation_slack": ablation_slack,
        "base_prior_net": base_prior_net,
        "cand_prior_net": cand_prior_net,
        "floor": floor,
        "holdout_start": holdout_start or "",
        "passed": bool(passed),
        "provisional": bool(provisional),
        "reasons": list(reasons),
        "slack_mode": slack_mode,
        "slack_allowance": slack_allowance,
        "gate3_slack": int(gate3_slack),
        "sigma_per_trade": sigma_per_trade,
        "n_prior_cand": n_prior_cand,
        "latest_sessions": latest_sessions,
        "latest_def": latest_def,
        "folded_from": folded_from or "",
    }


def format_month_gates_debug(block: dict | None) -> str:
    """One debug.log record: inputs, derived share/slack, and reasons."""
    if not block:
        return "EVO month gates: (no observation)"
    if block.get("passed"):
        verdict = "PASS"
    elif block.get("provisional"):
        verdict = "FAIL provisional"
    else:
        verdict = "FAIL"
    edge = block.get("edge")
    slack = block.get("ablation_slack")
    share = block.get("share_pct")
    share_txt = "n/a" if share is None else f"{share:.1f}%"
    bits = []
    for row in block.get("months") or []:
        bits.append(
            f"{row['month']} base={_signed(row['base_net'])} "
            f"cand={_signed(row['cand_net'])} Δ={_signed(row['delta'])}")
    extra = ""
    if block.get("folded_from"):
        extra += f" folded_from={block['folded_from']}"
        sessions = block.get("latest_sessions")
        if sessions is not None:
            extra += f" sessions={sessions}"
    if block.get("slack_mode") == MONTH_SLACK_SCALED:
        extra += (
            f" slack_mode=scaled"
            f" allowance={block.get('slack_allowance')}"
            f" gate3_slack={block.get('gate3_slack')}"
        )
    head = (
        f"EVO month gates: verdict={verdict} "
        f"latest={block.get('latest_label') or '-'} "
        f"({block.get('latest') or '-'}) "
        f"edge={_signed(edge) if edge is not None else 'n/a'} "
        f"share={share_txt} "
        f"ablation_slack={_signed(slack) if slack is not None else 'n/a'} "
        f"holdout={block.get('holdout_start') or '-'}"
        f"{extra}"
    )
    detail = "per-month: " + ("; ".join(bits) if bits else "(none)")
    reasons = " | ".join(block.get("reasons") or [])
    return f"{head}\n  {detail}\n  reasons: {reasons}"


@dataclass(frozen=True)
class MonthSlackConfig:
    """Gate-1 allowance and the stricter gate-3 slice of it.

    ``mode="scaled"`` (the default) sizes the allowance as one standard
    error of summed PnL, clamped, and gate 3 uses ``gate3_k`` times
    that allowance (default half). ``mode="flat"`` is the opt-out:
    gate 1 uses ``flat_twd`` and gate 3 stays Δ ≥ 0.
    """

    mode: str = MONTH_SLACK_SCALED
    flat_twd: int = PRIOR_MONTH_SLACK_TWD
    k: float = MONTH_SLACK_K
    gate3_k: float = MONTH_SLACK_GATE3_K
    floor: int = MONTH_SLACK_FLOOR_TWD
    cap: int = MONTH_SLACK_CAP_TWD


@dataclass(frozen=True)
class MonthGateConfig:
    """P5 month-gate policy. Defaults fold stubs and scale the slack."""

    latest_def: str = MONTH_GATE_LATEST_MERGE
    min_sessions: int = MONTH_GATE_MIN_SESSIONS
    slack: MonthSlackConfig = field(default_factory=MonthSlackConfig)
    warnings: tuple[str, ...] = ()


def _sample_stdev(values: list[float]) -> float | None:
    """Sample standard deviation (divisor n−1). None when n < 2."""
    n = len(values)
    if n < 2:
        return None
    mu = sum(values) / n
    var = sum((x - mu) ** 2 for x in values) / (n - 1)
    if var < 0:
        var = 0.0
    return math.sqrt(var)


def scaled_slack_twd(sigma: float, n_trades: int, *,
                     k: float = MONTH_SLACK_K,
                     floor: int = MONTH_SLACK_FLOOR_TWD,
                     cap: int = MONTH_SLACK_CAP_TWD) -> int:
    """``clamp(k × σ × sqrt(n), floor, cap)`` in TWD.

    ``sigma`` is the per-trade standard deviation. ``n_trades`` is the
    trade count the standard error is taken over. A non-finite product
    is treated as 0 and then clamped, so the result is the floor.
    """
    try:
        n = int(n_trades)
    except (TypeError, ValueError):
        n = 0
    if isinstance(n_trades, bool) or n < 0:
        n = 0
    try:
        raw = float(k) * float(sigma) * math.sqrt(n)
    except (TypeError, ValueError):
        raw = 0.0
    if not math.isfinite(raw) or raw < 0:
        raw = 0.0
    value = int(round(raw))
    lo = int(floor)
    hi = int(cap)
    if value < lo:
        return lo
    if value > hi:
        return hi
    return value


def _as_datetime(value) -> datetime | None:
    if isinstance(value, datetime):
        return value
    if isinstance(value, date):
        return datetime(value.year, value.month, value.day)
    if isinstance(value, str):
        s = value.strip()
        for fmt, n in (("%Y-%m-%d %H:%M:%S", 19), ("%Y-%m-%d %H:%M", 16),
                       ("%Y-%m-%dT%H:%M:%S", 19), ("%Y-%m-%dT%H:%M", 16),
                       ("%Y-%m-%d", 10)):
            if len(s) < n:
                continue
            try:
                return datetime.strptime(s[:n], fmt)
            except ValueError:
                continue
    return None


def taifex_trading_date(dt: datetime) -> date | None:
    """TAIFEX trading date of a bar open, or None when it is off-session.

    Day session (08:45–13:45) belongs to that calendar date, rolled
    forward only when the date itself is closed. Night session
    (15:00 through 05:00 the next morning) belongs to the next trading
    day, so the evening half and the after-midnight half of one night
    are the same date. Friday night therefore lands on Monday when
    Saturday and Sunday are closed.
    """
    minutes = dt.hour * 60 + dt.minute
    if DAY_OPEN <= minutes < DAY_CLOSE:
        anchor = dt.date()
    elif minutes >= NIGHT_OPEN:
        anchor = dt.date() + timedelta(days=1)
    elif minutes < NIGHT_CLOSE:
        anchor = dt.date()
    else:
        return None
    return next_trading_day(anchor)


def trading_date_of_bar(bar) -> str | None:
    """``YYYY-MM-DD`` trading date of a bar, or None off-session."""
    dt = _as_datetime(getattr(bar, "dt", None))
    if dt is None:
        return None
    day = taifex_trading_date(dt)
    if day is None:
        return None
    return day.isoformat()


def count_month_sessions(bars, ym: str) -> int | None:
    """Distinct TAIFEX trading dates in calendar month ``ym``.

    ``None`` when ``bars`` is None: the caller did not supply price
    data, and a stub must not be inferred from trades or from how many
    days the calendar month has. An empty list counts as 0. Several
    bars on one trading date count once. A night that crosses midnight
    is one date, and that date is the next trading day.
    """
    if bars is None:
        return None
    seen: set[str] = set()
    for bar in bars:
        day = trading_date_of_bar(bar)
        if day is not None and day[:7] == ym:
            seen.add(day)
    return len(seen)


def _previous_month(ym: str) -> str:
    year = int(ym[:4])
    month = int(ym[5:7])
    if month == 1:
        return f"{year - 1:04d}-12"
    return f"{year:04d}-{month - 1:02d}"


def _mg_warn_choice(block: dict, key: str, allowed: tuple[str, ...],
                    default: str, warnings: list[str], label: str) -> str:
    if key not in block:
        return default
    value = block[key]
    if isinstance(value, str) and value.strip().lower() in allowed:
        return value.strip().lower()
    warnings.append(f"{label} {value!r} invalid; using default {default}")
    return default


def _mg_warn_int(block: dict, key: str, default: int, *, lo: int,
                 hi: int | None, warnings: list[str], label: str) -> int:
    if key not in block:
        return default
    value = block[key]
    if isinstance(value, bool) or not isinstance(value, int):
        warnings.append(f"{label} {value!r} invalid; using default {default}")
        return default
    if value < lo or (hi is not None and value > hi):
        warnings.append(
            f"{label} {value!r} outside [{lo}, {hi}]; using default {default}")
        return default
    return value


def _mg_warn_float(block: dict, key: str, default: float, *,
                   lo: float, hi: float, lo_inclusive: bool,
                   warnings: list[str], label: str) -> float:
    if key not in block:
        return default
    value = block[key]
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        warnings.append(f"{label} {value!r} invalid; using default {default}")
        return default
    n = float(value)
    below = n < lo if lo_inclusive else n <= lo
    if not math.isfinite(n) or below or n > hi:
        warnings.append(
            f"{label} {value!r} outside the allowed range; "
            f"using default {default}")
        return default
    return n


def month_gate_config_from_mapping(evo: dict | None) -> MonthGateConfig:
    """Parse ``evolution.month_gate``. Missing keys keep the defaults.

    A missing ``month_gate`` block is not a warning. A present but
    unusable value falls back and leaves one string in ``warnings``.
    """
    evo = evo if isinstance(evo, dict) else {}
    warnings: list[str] = []
    if "month_gate" not in evo:
        return MonthGateConfig()
    block = evo.get("month_gate")
    if not isinstance(block, dict):
        warnings.append(
            f"evolution.month_gate {block!r} invalid; using defaults")
        return MonthGateConfig(warnings=tuple(warnings))
    latest = _mg_warn_choice(
        block, "latest_def", _MONTH_GATE_LATEST_DEFS, MONTH_GATE_LATEST_MERGE,
        warnings, "evolution.month_gate.latest_def")
    min_sessions = _mg_warn_int(
        block, "min_sessions", MONTH_GATE_MIN_SESSIONS, lo=1, hi=31,
        warnings=warnings, label="evolution.month_gate.min_sessions")
    if "slack" not in block:
        return MonthGateConfig(
            latest_def=latest, min_sessions=min_sessions,
            warnings=tuple(warnings))
    slack_raw = block.get("slack")
    if not isinstance(slack_raw, dict):
        warnings.append(
            f"evolution.month_gate.slack {slack_raw!r} invalid; "
            f"using default scaled slack")
        return MonthGateConfig(
            latest_def=latest, min_sessions=min_sessions,
            warnings=tuple(warnings))
    mode = _mg_warn_choice(
        slack_raw, "mode", _MONTH_SLACK_MODES, MONTH_SLACK_SCALED,
        warnings, "evolution.month_gate.slack.mode")
    flat_twd = _mg_warn_int(
        slack_raw, "flat_twd", PRIOR_MONTH_SLACK_TWD, lo=0, hi=None,
        warnings=warnings, label="evolution.month_gate.slack.flat_twd")
    k = _mg_warn_float(
        slack_raw, "k", MONTH_SLACK_K, lo=0.0, hi=100.0, lo_inclusive=False,
        warnings=warnings, label="evolution.month_gate.slack.k")
    gate3_k = _mg_warn_float(
        slack_raw, "gate3_k", MONTH_SLACK_GATE3_K, lo=0.0, hi=1.0,
        lo_inclusive=True, warnings=warnings,
        label="evolution.month_gate.slack.gate3_k")
    floor = _mg_warn_int(
        slack_raw, "floor", MONTH_SLACK_FLOOR_TWD, lo=0, hi=None,
        warnings=warnings, label="evolution.month_gate.slack.floor")
    cap = _mg_warn_int(
        slack_raw, "cap", MONTH_SLACK_CAP_TWD, lo=0, hi=None,
        warnings=warnings, label="evolution.month_gate.slack.cap")
    if floor > cap:
        warnings.append(
            f"evolution.month_gate.slack floor {floor} > cap {cap}; "
            f"using defaults {MONTH_SLACK_FLOOR_TWD} and {MONTH_SLACK_CAP_TWD}")
        floor = MONTH_SLACK_FLOOR_TWD
        cap = MONTH_SLACK_CAP_TWD
    return MonthGateConfig(
        latest_def=latest,
        min_sessions=min_sessions,
        slack=MonthSlackConfig(
            mode=mode, flat_twd=flat_twd, k=k, gate3_k=gate3_k,
            floor=floor, cap=cap),
        warnings=tuple(warnings))


def _resolve_latest_block(months: set[str], bars,
                          cfg: MonthGateConfig | None,
                          ) -> tuple[str, str, int | None, str]:
    """``(anchor, folded_from, sessions, note)``.

    ``folded_from`` is empty when the newest exit month stays latest.
    ``sessions`` is None when price bars were not supplied. ``note`` is
    empty on the default ``max_exit_month`` path so existing reason
    lists stay unchanged.
    """
    newest = max(months)
    if cfg is None or cfg.latest_def != MONTH_GATE_LATEST_MERGE:
        return newest, "", None, ""
    sessions = count_month_sessions(bars, newest)
    if sessions is None:
        return newest, "", None, (
            "latest-month definition: price bars not supplied — "
            "session count unavailable, newest exit month kept")
    if sessions < cfg.min_sessions:
        anchor = _previous_month(newest)
        return anchor, newest, sessions, (
            f"latest-month definition: {newest} has {sessions} trading "
            f"sessions in the price bars (< {cfg.min_sessions}) — "
            f"folded into {anchor}")
    return newest, "", sessions, (
        f"latest-month definition: {newest} has {sessions} trading "
        f"sessions in the price bars (≥ {cfg.min_sessions}) — "
        f"kept as latest")


def _prior_allowance(base_prior_trades: list, cand_prior_trades: list,
                     cfg: MonthGateConfig | None, legacy_slack: int,
                     ) -> tuple[int, int, float | None, int, str]:
    """``(gate1_allowance, gate3_slack, sigma, n_prior_cand, mode)``.

    Flat mode (and a missing config) uses the flat allowance and a
    gate-3 slack of 0, so Δ ≥ 0 is unchanged. Scaled mode uses
    ``clamp(k × σ × sqrt(n), floor, cap)`` with σ the baseline's
    prior-block sample standard deviation and n the candidate's
    prior-block trade count. Gate 3 then allows ``gate3_k`` of that
    clamped allowance. Fewer than two baseline prior trades cannot
    estimate σ, so the allowance is the floor.
    """
    n_cand = len(cand_prior_trades or [])
    slack_cfg = cfg.slack if cfg is not None else None
    if slack_cfg is None or slack_cfg.mode != MONTH_SLACK_SCALED:
        allowance = int(slack_cfg.flat_twd) if slack_cfg is not None else int(legacy_slack)
        return allowance, 0, None, n_cand, MONTH_SLACK_FLAT
    pnls = [float(int(getattr(t, "pnl", 0) or 0)) for t in base_prior_trades]
    sigma = _sample_stdev(pnls)
    if sigma is None:
        allowance = int(slack_cfg.floor)
    else:
        allowance = scaled_slack_twd(
            sigma, n_cand, k=slack_cfg.k,
            floor=slack_cfg.floor, cap=slack_cfg.cap)
    gate3 = int(round(float(slack_cfg.gate3_k) * allowance))
    if gate3 < 0:
        gate3 = 0
    return allowance, gate3, sigma, n_cand, MONTH_SLACK_SCALED


def _allowance_label(allowance: int, mode: str) -> str:
    """Historical ``5k`` text for the flat default; TWD otherwise."""
    if mode == MONTH_SLACK_FLAT and int(allowance) == PRIOR_MONTH_SLACK_TWD:
        return "5k"
    return str(int(allowance))


def _provisional_rule(mode: str, allowance: int, gate3_slack: int) -> str:
    """Trailer sentence for the slack rule actually in force."""
    if mode == MONTH_SLACK_SCALED:
        return (
            "PROVISIONAL — never auto-save (scaled allowance "
            f"{int(allowance)}, strict check uses half "
            f"({int(gate3_slack)}))"
        )
    return (
        "PROVISIONAL — never auto-save (flat allowance "
        f"{int(allowance)}, strict check is Δ ≥ 0)"
    )


def _delta_bound(gate3_slack: int) -> str:
    """The right-hand side of ``Δ ≥ …``. Zero keeps the historical ``0``."""
    if int(gate3_slack) <= 0:
        return "0"
    return f"{_MINUS}{int(gate3_slack)}"


def decide_month_gates(base_trades: list, cand_trades: list, *,
                       holdout_start: str | None = None,
                       slack_twd: int = PRIOR_MONTH_SLACK_TWD,
                       share_max: float = LATEST_MONTH_EDGE_SHARE_MAX,
                       drop_prior_pf_floor: bool = False,
                       bars=None,
                       month_gate: MonthGateConfig | None = None,
                       ) -> EvolutionVerdict:
    """Prior-month floor, latest-month edge share, holdout placement.

    The default policy (``month_gate`` omitted) is ``merge_stub`` plus
    scaled slack. ``max_exit_month`` and ``flat`` are opt-outs.

    Latest calendar month is the newest ``YYYY-MM`` among dated exits
    on either side (September in the #153 window), unless
    ``latest_def`` is ``merge_stub`` and that month has fewer than
    ``min_sessions`` TAIFEX trading dates in ``bars``. A night session
    counts as the next trading day, so one night is one date. The
    count is not a trade count and not the length of the calendar
    month. The stub folds into the previous month once; it is not
    folded again. Prior months are everything outside the latest block.

    1. ``cand_prior_net >= base_prior_net - allowance``. Scaled mode
       (the default) sets the allowance to one standard error, clamped.
       Flat mode uses ``flat_twd`` (5k unless changed). A miss is
       ``prior-months collapse``.
    2. When full-window edge (cand − base) is positive, the latest
       block's share of that edge must be ≤ 50%. A miss is
       ``calendar-month dominated``.
    3. If the deep holdout starts inside the latest block, the
       prior-month block must show candidate PF ≥ 1 and Δ at least
       ``-gate3_slack``. Flat mode keeps gate3_slack at 0 (Δ ≥ 0).
       Scaled mode uses half the clamped allowance by default.
       Otherwise the verdict is provisional and must never auto-save.
       An unknown holdout start fails closed the same way.

    ``slack_twd`` is ignored. The allowance comes from ``month_gate``
    (the default config when it is omitted). ``drop_prior_pf_floor``
    (paper relative path only) skips gate 3's PF ≥ 1 requirement.

    ``verdict.month_gates`` records the inputs and these reasons. It
    does not change ``passed``. ``provisional_rule`` states the slack
    rule in force so a combined trailer does not claim Δ ≥ 0 under
    the scaled policy.
    """
    if month_gate is None:
        month_gate = MonthGateConfig()
    base_b = _by_month(base_trades)
    cand_b = _by_month(cand_trades)
    months = set(base_b) | set(cand_b)
    if not months:
        reasons = [
            "month gates: no dated exits — cannot assess prior months ✗"]
        allowance, gate3_slack, _, _, slack_mode = _prior_allowance(
            [], [], month_gate, slack_twd)
        rule = _provisional_rule(slack_mode, allowance, gate3_slack)
        return EvolutionVerdict(
            False, reasons, provisional=True, provisional_rule=rule,
            month_gates=_month_gates_observation(
                [],
                latest="", latest_label="",
                edge=None, latest_delta=None, share_pct=None,
                share_applied=False, ablation_slack=None,
                base_prior_net=None, cand_prior_net=None, floor=None,
                holdout_start=holdout_start,
                passed=False, provisional=True, reasons=reasons,
                latest_def=month_gate.latest_def,
                slack_mode=slack_mode, slack_allowance=int(allowance),
                gate3_slack=int(gate3_slack)))

    anchor, folded_from, sessions, note = _resolve_latest_block(
        months, bars, month_gate)
    latest_keys = {anchor}
    if folded_from:
        latest_keys.add(folded_from)
    label = _month_label(anchor)
    if folded_from:
        label = f"{label}+{_month_label(folded_from)}"

    base_prior_trades = [
        t for m, ts in base_b.items() if m not in latest_keys for t in ts]
    cand_prior_trades = [
        t for m, ts in cand_b.items() if m not in latest_keys for t in ts]
    base_latest_trades = [
        t for m, ts in base_b.items() if m in latest_keys for t in ts]
    cand_latest_trades = [
        t for m, ts in cand_b.items() if m in latest_keys for t in ts]

    base_prior = _pnl_of(base_prior_trades)
    cand_prior = _pnl_of(cand_prior_trades)
    base_latest = _pnl_of(base_latest_trades)
    cand_latest = _pnl_of(cand_latest_trades)
    base_full = base_prior + base_latest
    cand_full = cand_prior + cand_latest
    allowance, gate3_slack, sigma, n_cand, slack_mode = _prior_allowance(
        base_prior_trades, cand_prior_trades, month_gate, slack_twd)
    floor = base_prior - int(allowance)
    slack = cand_prior - floor
    bound = _delta_bound(gate3_slack)
    allow_label = _allowance_label(allowance, slack_mode)

    reasons: list[str] = []
    passed = True
    provisional = False
    if note:
        reasons.append(note)

    abl_ok = cand_prior >= floor
    collapse = "" if abl_ok else " — prior-months collapse"
    reasons.append(
        f"month ablation: prior-months net {_signed(cand_prior)} ≥ "
        f"baseline{_MINUS}{allow_label} ({_signed(floor)}): "
        f"{'✓' if abl_ok else '✗'} (slack {_signed(slack)}){collapse}")
    passed = passed and abl_ok

    edge = cand_full - base_full
    latest_delta = cand_latest - base_latest
    if edge > 0:
        share_ok = latest_delta * 100 <= edge * int(round(share_max * 100))
        pct = f"{(latest_delta / edge) * 100:.1f}%"
        dominated = "" if share_ok else " — calendar-month dominated"
        reasons.append(
            f"latest-month edge share: edge {_signed(edge)} > 0; "
            f"{label} share {int(latest_delta)}/{int(edge)} = {pct} ≤ "
            f"{share_max * 100:.0f}%: "
            f"{'✓' if share_ok else '✗'}{dominated}")
        passed = passed and share_ok
    else:
        reasons.append(
            f"latest-month edge share: edge {_signed(edge)} ≤ 0 — "
            f"share gate not applied ✓")

    ho_month = _month_of(holdout_start or "")
    prior_stats = window_stats(cand_prior_trades)
    pf = prior_stats.profit_factor
    pf_txt = "INF" if pf == float("inf") else f"{pf:.3f}"
    delta = cand_prior - base_prior
    pf_ok = prior_stats.n > 0 and pf >= ABS_PF_FLOOR
    delta_ok = delta >= -int(gate3_slack)
    if not ho_month:
        reasons.append(
            "holdout≠latest-month-only: deep holdout start unknown — "
            "provisional, never auto-save ✗")
        passed = False
        provisional = True
    elif ho_month not in latest_keys:
        reasons.append(
            f"holdout≠latest-month-only: deep holdout starts "
            f"{holdout_start} outside latest calendar month {label} — "
            f"gate not applied ✓")
    elif drop_prior_pf_floor:
        if delta_ok:
            reasons.append(
                f"holdout≠latest-month-only: paper relative drops prior-month "
                f"PF ≥ 1 (measured {pf_txt}); Δ {_signed(delta)} ≥ {bound} ✓")
        else:
            reasons.append(
                f"holdout≠latest-month-only: paper relative drops prior-month "
                f"PF ≥ 1 (measured {pf_txt}); Δ {_signed(delta)} ≥ {bound}: ✗ — "
                f"provisional, never auto-save")
            passed = False
            provisional = True
    elif pf_ok and delta_ok:
        reasons.append(
            f"holdout≠latest-month-only: prior-month OOS PF {pf_txt} ≥ 1 ✓ "
            f"and Δ {_signed(delta)} ≥ {bound} ✓")
    elif pf_ok:
        reasons.append(
            f"holdout≠latest-month-only: prior-month OOS PF {pf_txt} ≥ 1 ✓ "
            f"but Δ {_signed(delta)} ≥ {bound}: ✗ — provisional, never auto-save")
        passed = False
        provisional = True
    else:
        reasons.append(
            f"holdout≠latest-month-only: prior-month OOS PF {pf_txt} ≥ 1 ✗ "
            f"and Δ {_signed(delta)} ≥ {bound}: {'✓' if delta_ok else '✗'} — "
            f"provisional, never auto-save")
        passed = False
        provisional = True

    observation = _month_gates_observation(
        _month_rows(base_b, cand_b, months),
        latest=anchor, latest_label=label,
        edge=int(edge), latest_delta=int(latest_delta),
        share_pct=_share_pct(int(latest_delta), int(edge)),
        share_applied=edge > 0,
        ablation_slack=int(slack),
        base_prior_net=int(base_prior), cand_prior_net=int(cand_prior),
        floor=int(floor), holdout_start=holdout_start,
        passed=passed, provisional=provisional, reasons=reasons,
        slack_mode=slack_mode, slack_allowance=int(allowance),
        gate3_slack=int(gate3_slack), sigma_per_trade=sigma,
        n_prior_cand=n_cand, latest_sessions=sessions,
        latest_def=month_gate.latest_def,
        folded_from=folded_from)
    rule = _provisional_rule(slack_mode, allowance, gate3_slack)
    return EvolutionVerdict(
        passed, reasons, provisional=provisional, month_gates=observation,
        provisional_rule=rule)


def combine_evolution_verdicts(*parts: EvolutionVerdict) -> EvolutionVerdict:
    """AND every layer. Month reasons should be passed first so a
    truncated Discord body still shows them (issue #153).

    A provisional layer is not a clean PASS: pool promotion stays off.
    """
    reasons: list[str] = []
    passed = True
    provisional = False
    used = False
    rule = ""
    for part in parts:
        reasons.extend(part.reasons)
        passed = passed and part.passed
        provisional = provisional or part.provisional
        used = used or part.used_criteria
        if not rule and part.provisional_rule:
            rule = part.provisional_rule
    if provisional:
        if passed:
            passed = False
        reasons.append(rule or "PROVISIONAL — never auto-save.")
    return EvolutionVerdict(passed, reasons, used_criteria=used,
                            provisional=provisional, provisional_rule=rule)


def eligible_for_validated_pool(verdict: EvolutionVerdict) -> bool:
    """Clean PASS only. Provisional and FAIL never auto-save."""
    return bool(verdict.passed) and not bool(verdict.provisional)


def format_weekend_verdict_block(verdict: EvolutionVerdict, folds: list,
                                 data_desc: str, *,
                                 pool_promoted: str = "") -> str:
    """Chat + Discord block: month gates, multi-fold, then walk-forward.

    Reasons are printed before the fold table so Discord's 1700-char
    cap keeps the #153 fail lines.
    """
    tag = "PASS ✅" if verdict.passed else "FAIL ❌"
    if verdict.provisional:
        tag += " (PROVISIONAL — never auto-save)"
    lines = [
        f"🧬 EVO VERDICT (walk-forward + multi-fold + month) — {tag}",
        f"資料 Data: {data_desc}",
        "多折 + 月閘門 + walk-forward reasons:",
    ]
    lines.extend(f"  {r}" for r in verdict.reasons)
    lines.append(
        f"滾動折數 Rolling folds: {len(folds or [])} "
        f"(最新在最後 newest last — that fold is the true holdout)")
    for i, f in enumerate(folds or [], 1):
        lines.append(
            f"  #{i} {f.start} → {f.end} | "
            f"base {f.base.n}/{f.base.pnl:+,} | "
            f"cand {f.cand.n}/{f.cand.pnl:+,} | "
            f"Δ {f.delta:+,} | shared {f.shared}")
    lines.extend(_verdict_trailer(verdict, "", pool_promoted=pool_promoted))
    return "\n".join(lines)
