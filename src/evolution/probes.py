"""Phase 3.3 & 3.4: Unified-Diff Patch Codegen, Invariance Check & Mechanical Probes.

Implements lessons 2 & 3 from ``docs/evo_redesign_plan.md``:
1. **Patch-based codegen (``apply_unified_diff``)**:
   Applies standard unified diffs (``@@ -a,b +c,d @@``) against the parent
   strategy source so the LLM never hallucinates silent rewrites of unrelated
   logic.
2. **Trade invariance check (``check_trade_invariance``)**:
   Verifies that when a candidate's new feature flag is disabled (or on a
   shared baseline path), the patched class reproduces the parent's trade list
   cleanly before spending a backtest or LLM-review budget.
3. **Mechanical probes (``run_mechanical_probes``)**:
   - Discovers every numeric ``kwargs.get("param", default)`` parameter via AST.
   - Runs one-at-a-time ±1-step sensitivity sweeps around the candidate's defaults.
   - **Dead-condition detector**: flags any parameter whose ±1 perturbation
     produces a byte-identical trade list. Rejects candidates whose *newly
     added* parameter is dead.
   - **N3 Spike rejection**: requires ≥ 60% (``DEFAULT_FOLD_MAJORITY``) of
     non-dead 1-step neighbours to also beat the parent (Δ > 0, within the
     50% plateau band).
   - Emits deterministic ground-truth facts for the LLM Critic prompt so the
     critic is *told* what is dead or spiky rather than asked to guess.
"""

from __future__ import annotations

import ast
import inspect
import re
from dataclasses import dataclass, field
from typing import Any

from ..backtest.broker import default_cost_for_point_value
from ..backtest.engine import BacktestEngine
from .pipeline import bars_for_strategy


class PatchApplyError(ValueError):
    """Raised when a unified diff cannot be cleanly applied to parent source."""


_HUNK_RE = re.compile(r"^@@\s+-(\d+)(?:,(\d+))?\s+\+(\d+)(?:,(\d+))?\s+@@")


def _extract_diff_text(raw: str) -> str:
    """Strip markdown ```diff / ```patch fences if present."""
    text = str(raw or "").strip()
    m = re.search(r"```(?:diff|patch)?\s*\n(.*?)```", text, flags=re.S | re.I)
    if m:
        return m.group(1)
    return text


def apply_unified_diff(parent_source: str, diff_text: str) -> str:
    """Apply a standard unified diff cleanly to *parent_source* (pure Python).

    Validates every context (`` ``) and deletion (``-``) line against the parent
    source; raises :class:`PatchApplyError` on any mismatch or empty diff.
    """
    raw = _extract_diff_text(diff_text)
    if not raw.strip():
        raise PatchApplyError("Empty unified diff")

    diff_lines = raw.splitlines()
    # Preserve original newline style
    nl = "\r\n" if "\r\n" in parent_source else "\n"
    trailing_nl = parent_source.endswith("\n")
    src_lines = parent_source.splitlines()

    hunks: list[tuple[int, int, list[str]]] = []
    i = 0
    while i < len(diff_lines):
        line = diff_lines[i]
        m = _HUNK_RE.match(line)
        if m:
            old_start = int(m.group(1))
            old_count = int(m.group(2)) if m.group(2) is not None else 1
            body: list[str] = []
            i += 1
            while i < len(diff_lines):
                dl = diff_lines[i]
                if _HUNK_RE.match(dl) or dl.startswith("diff --git "):
                    break
                if dl.startswith("\\ No newline at end of file"):
                    i += 1
                    continue
                if dl == "":
                    # Tolerate blank context line stripped of its leading space
                    body.append(" ")
                elif dl[0] in (" ", "+", "-"):
                    body.append(dl)
                else:
                    break
                i += 1
            hunks.append((old_start, old_count, body))
        else:
            i += 1

    if not hunks:
        raise PatchApplyError("No @@ unified diff hunks found")

    result: list[str] = []
    src_idx = 0  # 0-based index into src_lines

    for old_start, _old_count, body in hunks:
        target_idx = max(0, old_start - 1)
        expected_old = [hl[1:] for hl in body if hl[0] in (" ", "-")]

        # Allow ±5 line fuzzy search if line numbers shifted slightly
        match_idx: int | None = None
        if expected_old:
            candidates = [target_idx] + [
                target_idx + d
                for off in range(1, 6)
                for d in (-off, off)
                if target_idx + d >= src_idx
            ]
            for cidx in candidates:
                if cidx < src_idx or cidx + len(expected_old) > len(src_lines):
                    continue
                if src_lines[cidx : cidx + len(expected_old)] == expected_old:
                    match_idx = cidx
                    break
            if match_idx is None:
                raise PatchApplyError(
                    f"Hunk at line {old_start} failed context match "
                    f"(expected {expected_old[0]!r})"
                )
        else:
            match_idx = max(src_idx, min(target_idx, len(src_lines)))

        # Emit untouched lines before this hunk
        result.extend(src_lines[src_idx:match_idx])
        cur = match_idx
        for hl in body:
            op = hl[0]
            content = hl[1:]
            if op == " ":
                result.append(src_lines[cur])
                cur += 1
            elif op == "-":
                cur += 1
            elif op == "+":
                result.append(content)
        src_idx = cur

    result.extend(src_lines[src_idx:])
    out = nl.join(result)
    if trailing_nl:
        out += nl
    return out


@dataclass(frozen=True)
class NumericParamSpec:
    name: str
    default: int | float
    is_int: bool

    def neighbors(self, step_pct: float = 0.15) -> list[int | float]:
        """Return ``[minus_step, plus_step]`` distinct valid ±1-step neighbours."""
        val = self.default
        if self.is_int:
            step = max(1, int(round(abs(val) * step_pct)))
            lo = int(val) - step
            hi = int(val) + step
            out: list[int | float] = []
            if lo > 0 and lo != val:
                out.append(lo)
            elif int(val) > 1 and (int(val) - 1) != val:
                out.append(int(val) - 1)
            if hi != val:
                out.append(hi)
            return out
        else:
            step = max(0.05, round(abs(float(val)) * step_pct, 4))
            lo = round(float(val) - step, 4)
            hi = round(float(val) + step, 4)
            out = []
            if lo > 0 and lo != val:
                out.append(lo)
            if hi != val:
                out.append(hi)
            return out


def discover_numeric_params(source_code: str) -> list[NumericParamSpec]:
    """Discover numeric ``kwargs.get("param", default)`` knobs via AST."""
    if not source_code:
        return []
    try:
        tree = ast.parse(source_code)
    except SyntaxError:
        return []

    found: dict[str, NumericParamSpec] = {}
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if not (isinstance(func, ast.Attribute) and func.attr == "get"):
            continue
        if not (isinstance(func.value, ast.Name) and func.value.id == "kwargs"):
            continue
        if len(node.args) < 2:
            continue
        key_node, def_node = node.args[0], node.args[1]
        if not (isinstance(key_node, ast.Constant) and isinstance(key_node.value, str)):
            continue
        key = key_node.value.strip()
        if not key or key in found:
            continue
        # Extract literal numeric constant (handle UnaryOp USub)
        val: int | float | None = None
        if isinstance(def_node, ast.Constant) and isinstance(def_node.value, (int, float)) and not isinstance(def_node.value, bool):
            val = def_node.value
        elif (
            isinstance(def_node, ast.UnaryOp)
            and isinstance(def_node.op, ast.USub)
            and isinstance(def_node.operand, ast.Constant)
            and isinstance(def_node.operand.value, (int, float))
            and not isinstance(def_node.operand.value, bool)
        ):
            val = -def_node.operand.value
        if val is None:
            continue
        found[key] = NumericParamSpec(
            name=key,
            default=val,
            is_int=isinstance(val, int),
        )
    return list(found.values())


def _trade_signature(trades: list) -> tuple[tuple[str, str, str, int], ...]:
    return tuple(
        (
            str(getattr(t, "entry_dt", "") or ""),
            str(getattr(t, "exit_dt", "") or ""),
            str(getattr(getattr(t, "side", ""), "value", getattr(t, "side", ""))),
            int(getattr(t, "pnl", 0) or 0),
        )
        for t in trades
    )


def _run_honest_backtest(
    strategy_cls: type,
    bars: list,
    *,
    point_value: int,
    cost_per_rt_twd: float,
    kwargs: dict[str, Any] | None = None,
) -> tuple[list, float]:
    strat = strategy_cls(**(kwargs or {}))
    s_bars = bars_for_strategy(strategy_cls, bars)
    eng = BacktestEngine(
        strat,
        point_value=point_value,
        fill_mode="next_open",
        cost_per_rt_twd=cost_per_rt_twd,
        ambiguous_bar_policy="stop_first",
    )
    res = eng.run(s_bars)
    pnl = float(sum(t.pnl for t in res.trades))
    return res.trades, pnl


@dataclass(frozen=True)
class InvarianceResult:
    passed: bool
    parent_trade_count: int
    candidate_trade_count: int
    mismatch_detail: str = ""


def check_trade_invariance(
    parent_cls: type,
    cand_cls: type,
    bars: list,
    *,
    point_value: int = 10,
    cost_per_rt_twd: float | None = None,
    disable_kwargs: dict[str, Any] | None = None,
) -> InvarianceResult:
    """Phase 3.3 invariance check: untouched logic reproduces parent's trades.

    Pass ``disable_kwargs`` (e.g., ``{"enable_new_filter": False}``) to disable
    the patched branch; if omitted, compares both classes directly on *bars*
    (useful when testing on a sub-window where the new condition never fires).
    """
    cost = (
        float(cost_per_rt_twd)
        if cost_per_rt_twd is not None
        else default_cost_for_point_value(point_value)
    )
    p_trades, _ = _run_honest_backtest(parent_cls, bars, point_value=point_value, cost_per_rt_twd=cost)
    c_trades, _ = _run_honest_backtest(
        cand_cls, bars, point_value=point_value, cost_per_rt_twd=cost, kwargs=disable_kwargs
    )
    p_sig = _trade_signature(p_trades)
    c_sig = _trade_signature(c_trades)
    if p_sig == c_sig:
        return InvarianceResult(True, len(p_trades), len(c_trades))
    return InvarianceResult(
        False,
        len(p_trades),
        len(c_trades),
        mismatch_detail=f"parent={len(p_trades)} trades vs candidate={len(c_trades)} trades diverged",
    )


@dataclass(frozen=True)
class ParamProbeOutcome:
    param: str
    default: int | float
    tested_value: int | float
    pnl: float
    delta_vs_parent: float
    identical_to_candidate: bool
    beats_parent: bool
    within_plateau: bool
    error: str = ""


@dataclass
class MechanicalProbeReport:
    parent_pnl: float
    candidate_pnl: float
    candidate_delta: float
    parent_trades: int
    candidate_trades: int
    params_probed: list[str]
    new_params: list[str]
    dead_params: list[str]
    dead_new_params: list[str]
    outcomes: list[ParamProbeOutcome] = field(default_factory=list)
    non_dead_neighbours: int = 0
    beating_neighbours: int = 0
    neighbour_beat_fraction: float = 0.0
    min_neighbour_fraction: float = 0.60
    passed_dead_gate: bool = True
    passed_spike_gate: bool = True

    @property
    def passed(self) -> bool:
        return self.passed_dead_gate and self.passed_spike_gate

    def to_prompt_facts(self) -> str:
        """Render ground-truth probe facts to inject into the LLM Critic prompt."""
        lines = [
            "### Deterministic Mechanical Probe Facts (Ground Truth)",
            (
                f"- Backtest P&L (next_open, cost-adjusted): candidate={self.candidate_pnl:+,.0f} "
                f"({self.candidate_trades} trades) vs parent={self.parent_pnl:+,.0f} "
                f"({self.parent_trades} trades) | Δ={self.candidate_delta:+,.0f}"
            ),
            f"- Parameters probed ({len(self.params_probed)}): {', '.join(self.params_probed) or '(none)'}",
            f"- Newly introduced parameters: {', '.join(self.new_params) or '(none)'}",
            f"- Dead parameters (byte-identical trades on ±1 step): {', '.join(self.dead_params) or '(none)'}",
            f"- Dead NEW parameters (hard reject): {', '.join(self.dead_new_params) or '(none)'}",
            (
                f"- N3 Neighbour spike check: {self.beating_neighbours}/{self.non_dead_neighbours} "
                f"non-dead ±1 neighbours beat parent ({self.neighbour_beat_fraction * 100:.1f}%, "
                f"floor={self.min_neighbour_fraction * 100:.0f}%) -> "
                f"{'PASS' if self.passed_spike_gate else 'FAIL (SPIKE)'}"
            ),
        ]
        return "\n".join(lines)


def _source_of(cls: type, explicit_source: str | None = None) -> str:
    if explicit_source:
        return explicit_source
    try:
        return inspect.getsource(cls)
    except (OSError, TypeError):
        return ""


def run_mechanical_probes(
    cand_cls: type,
    parent_cls: type,
    bars: list,
    *,
    cand_source: str = "",
    parent_source: str = "",
    point_value: int = 10,
    cost_per_rt_twd: float | None = None,
    min_neighbour_fraction: float = 0.60,
    plateau_band: float = 0.50,
    step_pct: float = 0.15,
    max_params: int = 12,
) -> MechanicalProbeReport:
    """Phase 3.4 mechanical probes: OAT ±1 sweep, dead-condition gate, N3 spike rejection."""
    cost = (
        float(cost_per_rt_twd)
        if cost_per_rt_twd is not None
        else default_cost_for_point_value(point_value)
    )
    p_trades, p_pnl = _run_honest_backtest(parent_cls, bars, point_value=point_value, cost_per_rt_twd=cost)
    c_trades, c_pnl = _run_honest_backtest(cand_cls, bars, point_value=point_value, cost_per_rt_twd=cost)
    c_sig = _trade_signature(c_trades)
    c_delta = c_pnl - p_pnl

    c_src = _source_of(cand_cls, cand_source)
    p_src = _source_of(parent_cls, parent_source)
    cand_specs = discover_numeric_params(c_src)[:max_params]
    parent_param_names = {s.name for s in discover_numeric_params(p_src)}
    new_params = [s.name for s in cand_specs if s.name not in parent_param_names]

    outcomes: list[ParamProbeOutcome] = []
    dead_params: list[str] = []

    for spec in cand_specs:
        neigh_vals = spec.neighbors(step_pct=step_pct)
        if not neigh_vals:
            continue
        all_identical = True
        for nv in neigh_vals:
            try:
                n_trades, n_pnl = _run_honest_backtest(
                    cand_cls,
                    bars,
                    point_value=point_value,
                    cost_per_rt_twd=cost,
                    kwargs={spec.name: nv},
                )
                n_sig = _trade_signature(n_trades)
                identical = (n_sig == c_sig)
                if not identical:
                    all_identical = False
                n_delta = n_pnl - p_pnl
                beats = n_delta > 0.0
                within = (
                    beats and (n_delta >= c_delta * (1.0 - plateau_band))
                    if c_delta > 0.0
                    else beats
                )
                outcomes.append(
                    ParamProbeOutcome(
                        param=spec.name,
                        default=spec.default,
                        tested_value=nv,
                        pnl=n_pnl,
                        delta_vs_parent=n_delta,
                        identical_to_candidate=identical,
                        beats_parent=beats,
                        within_plateau=within,
                    )
                )
            except Exception as exc:
                all_identical = False
                outcomes.append(
                    ParamProbeOutcome(
                        param=spec.name,
                        default=spec.default,
                        tested_value=nv,
                        pnl=0.0,
                        delta_vs_parent=-abs(p_pnl) - 1.0,
                        identical_to_candidate=False,
                        beats_parent=False,
                        within_plateau=False,
                        error=f"{type(exc).__name__}: {exc}",
                    )
                )
        if all_identical:
            dead_params.append(spec.name)

    dead_new = [p for p in new_params if p in dead_params]
    # N3: dead neighbours are reported, NOT counted in denominator
    non_dead = [o for o in outcomes if not o.identical_to_candidate]
    beating = [o for o in non_dead if o.beats_parent and o.within_plateau]
    frac = (len(beating) / len(non_dead)) if non_dead else (1.0 if c_delta > 0 else 0.0)

    passed_dead = len(dead_new) == 0
    # Spike gate passes if candidate actually beats parent AND >= min_neighbour_fraction of non-dead neighbours do too
    if not cand_specs:
        passed_spike = c_delta > 0.0
    elif not non_dead:
        # All parameters dead -> candidate has no active numeric sensitivity
        passed_spike = False
    else:
        passed_spike = (c_delta > 0.0) and (frac >= float(min_neighbour_fraction))

    return MechanicalProbeReport(
        parent_pnl=p_pnl,
        candidate_pnl=c_pnl,
        candidate_delta=c_delta,
        parent_trades=len(p_trades),
        candidate_trades=len(c_trades),
        params_probed=[s.name for s in cand_specs],
        new_params=new_params,
        dead_params=dead_params,
        dead_new_params=dead_new,
        outcomes=outcomes,
        non_dead_neighbours=len(non_dead),
        beating_neighbours=len(beating),
        neighbour_beat_fraction=round(frac, 4),
        min_neighbour_fraction=float(min_neighbour_fraction),
        passed_dead_gate=passed_dead,
        passed_spike_gate=passed_spike,
    )
