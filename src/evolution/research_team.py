"""TradingAgents 4-Stage Offline/Monthly Evolution Orchestrator & N2 Shadow Ledger.

Adapts TradingAgents' proven research-team separation to ``tai-robot``'s
deterministic quantitative verification stack (``docs/evo_redesign_plan.md``
Phases 2-4):

- **Stage 1 — Deterministic Quant & Family Brief (Zero LLM):**
  Re-scores the strategy family roster (``family_roster.py``), computes
  ``exit_tag``/session attribution, pairwise fleet correlation, N4 shadow
  allocations, and injects point-in-time ``evolution_memory.md`` (``memory.py``).
- **Stage 2 — ``deep_think`` Strategy Architect (1 LLM call):**
  Proposes either a unified-diff patch against the incumbent (Phase 3.3) or a
  new uncorrelated strategy family, strictly grounded in Stage 1 facts and
  forbidden from repeating failed ideas in ``evolution_memory.md``.
- **Stage 3 — Deterministic Verification & Mechanical Probes (Zero LLM):**
  Sandbox compile -> optional trade invariance -> OAT ±1 mechanical probes
  (dead-condition gate + N3 >= 60% neighbour spike rejection) -> honest
  cost-aware ``next_open`` evaluation across design folds and an untouched
  **N1 56-day holdout** -> **N6 absolute holdout floor** -> **N7 cumulative
  DSR** -> pairwise fleet correlation check.
- **Stage 4 — 1-Round Bull/Bear Devil's Advocate Critic (1 ``quick_think`` LLM call):**
  Reviews ONLY the deterministic Stage 3 probe facts, holdout numbers, fleet
  correlation, and failed-idea memory; outputs strict JSON ``APPROVE`` /
  ``VETO`` (fail-closed on malformed output).
- **N2 Paired Paper-Shadow Incubation (``ShadowLedger``):**
  Approved candidates enter ``shadow_ledger.json`` for **6 weeks (42 days)**
  with a **4-week (28-day) minimum** before early rejection. All recommendations
  are strictly **recommend-only** — the owner promotes, never the agent.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from dataclasses import asdict, dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from ..ai.chat_client import (
    TRUNCATION_WARNING,
    USAGE_LINE_PREFIX,
    resolve_dual_models,
)
from ..ai.code_sandbox import (
    CodeExecutionError,
    CodeValidationError,
    extract_python_code,
    load_strategy_from_source,
)
from ..backtest.broker import default_cost_for_point_value
from ..backtest.engine import BacktestEngine
from .family_roster import (
    FamilyRosterReport,
    build_market_family_brief,
    classify_strategy_family,
    daily_pnl_series,
    score_family_roster,
)
from .memory import cumulative_trial_count, load_evolution_memory
from .paper_gate import (
    DEFAULT_RESEARCH_HOLDOUT_DAYS,
    DEFAULT_SHADOW_MIN_REJECT_WEEKS,
    DEFAULT_SHADOW_WEEKS,
    check_absolute_holdout_floor,
)
from .pipeline import bars_for_strategy
from .probes import (
    MechanicalProbeReport,
    PatchApplyError,
    apply_unified_diff,
    check_trade_invariance,
    run_mechanical_probes,
)
from .trial_penalty import (
    deflated_sharpe_ratio,
    effective_trial_count,
    sample_moments,
    sharpe_ratio,
)

_TZ_TPE = timezone(timedelta(hours=8))

SHADOW_LEDGER_FILENAME = "shadow_ledger.json"


def _strip_client_annotations(text: str) -> str:
    s = str(text or "")
    idx = s.find(USAGE_LINE_PREFIX)
    if idx >= 0:
        s = s[:idx]
    s = s.replace(TRUNCATION_WARNING, "")
    return s.strip()


def _sha256(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


# ── Stage 4: Bull/Bear Critic JSON parsing ────────────────────────────


@dataclass(frozen=True)
class CriticDecision:
    verdict: str             # "APPROVE" | "VETO"
    bull_case: str
    bear_case: str
    risk_flags: tuple[str, ...] = ()
    reason: str = ""
    raw_text: str = ""


def parse_critic_response(raw_text: str) -> CriticDecision:
    """Strictly parse Bull/Bear critic JSON; fail-closed to VETO on error."""
    cleaned = _strip_client_annotations(raw_text)
    m = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", cleaned, flags=re.S | re.I)
    json_str = m.group(1) if m else cleaned
    # Fallback: locate outermost {...}
    if not json_str.startswith("{"):
        start = json_str.find("{")
        end = json_str.rfind("}")
        if start >= 0 and end > start:
            json_str = json_str[start : end + 1]
    try:
        obj = json.loads(json_str)
    except ValueError as exc:
        return CriticDecision(
            verdict="VETO",
            bull_case="",
            bear_case=f"Critic returned non-JSON output ({exc})",
            risk_flags=("malformed_critic_json",),
            reason="Fail-closed VETO: critic response could not be parsed as JSON",
            raw_text=cleaned[:600],
        )
    if not isinstance(obj, dict):
        return CriticDecision(
            verdict="VETO",
            bull_case="",
            bear_case="Critic JSON root is not an object",
            risk_flags=("malformed_critic_json",),
            reason="Fail-closed VETO: invalid JSON root",
            raw_text=cleaned[:600],
        )
    verdict = str(obj.get("verdict") or "VETO").strip().upper()
    if verdict not in ("APPROVE", "VETO"):
        verdict = "VETO"
    raw_flags = obj.get("risk_flags") or []
    flags = tuple(str(x).strip() for x in raw_flags if str(x).strip()) if isinstance(raw_flags, list) else ()
    return CriticDecision(
        verdict=verdict,
        bull_case=str(obj.get("bull_case") or "").strip(),
        bear_case=str(obj.get("bear_case") or "").strip(),
        risk_flags=flags,
        reason=str(obj.get("reason") or "").strip(),
        raw_text=cleaned[:600],
    )


# ── N2: Paired Paper-Shadow Incubation Ledger ─────────────────────────


@dataclass
class ShadowCandidate:
    """One candidate incubating in paired paper-shadow next to its parent (N2)."""

    candidate_id: str
    bot_id: str
    family: str
    parent_class: str
    parent_hash: str
    candidate_class: str
    candidate_hash: str
    created_at: str
    target_weeks: int = DEFAULT_SHADOW_WEEKS
    min_reject_weeks: int = DEFAULT_SHADOW_MIN_REJECT_WEEKS
    status: str = "INCUBATING"  # INCUBATING | PROMOTE_RECOMMENDED | REJECT_SHADOW
    last_evaluated_at: str = ""
    elapsed_days: int = 0
    paired_inc_pnl: float = 0.0
    paired_cand_pnl: float = 0.0
    paired_delta: float = 0.0
    paired_cand_trades: int = 0
    note: str = ""


class ShadowLedger:
    """Persistent N2 paired paper-shadow ledger (recommend-only, never deploys)."""

    def __init__(self, path: str | os.PathLike) -> None:
        self.path = Path(path)
        self.candidates: list[ShadowCandidate] = []
        self._load()

    def _load(self) -> None:
        if not self.path.is_file():
            return
        try:
            data = json.loads(self.path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            return
        rows = data.get("candidates") if isinstance(data, dict) else None
        if not isinstance(rows, list):
            return
        loaded: list[ShadowCandidate] = []
        for r in rows:
            if not isinstance(r, dict) or not r.get("candidate_id"):
                continue
            try:
                loaded.append(ShadowCandidate(**{
                    k: v for k, v in r.items() if k in ShadowCandidate.__dataclass_fields__
                }))
            except TypeError:
                continue
        self.candidates = loaded

    def save(self) -> None:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        payload = {
            "version": 1,
            "policy": "recommend_only_owner_promotes",
            "candidates": [asdict(c) for c in self.candidates],
        }
        tmp = f"{self.path}.tmp.{os.getpid()}"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, ensure_ascii=False, indent=2)
        os.replace(tmp, self.path)

    def add_candidate(self, cand: ShadowCandidate) -> ShadowCandidate:
        self.candidates = [c for c in self.candidates if c.candidate_id != cand.candidate_id]
        self.candidates.append(cand)
        self.save()
        return cand

    def evaluate_shadow(
        self,
        candidate_id: str,
        parent_cls: type,
        cand_cls: type,
        bars: list,
        *,
        point_value: int = 10,
        cost_per_rt_twd: float | None = None,
        now: datetime | None = None,
    ) -> ShadowCandidate | None:
        """Score paired forward Δ on bars strictly AFTER ``created_at`` (N2 rule)."""
        cand = next((c for c in self.candidates if c.candidate_id == candidate_id), None)
        if cand is None:
            return None
        cost = (
            float(cost_per_rt_twd)
            if cost_per_rt_twd is not None
            else default_cost_for_point_value(point_value)
        )
        ref_now = now or (bars[-1].dt if bars else datetime.now(_TZ_TPE))
        created_dt = datetime.fromisoformat(cand.created_at.replace("Z", "+00:00"))
        if created_dt.tzinfo is None:
            created_dt = created_dt.replace(tzinfo=_TZ_TPE)
        if ref_now.tzinfo is None:
            ref_now = ref_now.replace(tzinfo=_TZ_TPE)
        elapsed_days = max(0, (ref_now.astimezone(timezone.utc) - created_dt.astimezone(timezone.utc)).days)
        cutoff_str = created_dt.astimezone(_TZ_TPE).strftime("%Y-%m-%d %H:%M")

        def _forward_pnl(cls: type) -> tuple[float, int]:
            s_bars = bars_for_strategy(cls, bars)
            eng = BacktestEngine(
                cls(),
                point_value=point_value,
                fill_mode="next_open",
                cost_per_rt_twd=cost,
                ambiguous_bar_policy="stop_first",
            )
            res = eng.run(s_bars)
            fwd = [t for t in res.trades if (t.entry_dt or "") > cutoff_str]
            return float(sum(t.pnl for t in fwd)), len(fwd)

        inc_pnl, _ = _forward_pnl(parent_cls)
        cand_pnl, cand_n = _forward_pnl(cand_cls)
        delta = cand_pnl - inc_pnl

        target_days = int(cand.target_weeks) * 7
        min_reject_days = int(cand.min_reject_weeks) * 7

        if elapsed_days < min_reject_days:
            status = "INCUBATING"
            note = f"N2 incubating ({elapsed_days}/{target_days}d; early reject locked until {min_reject_days}d)"
        elif elapsed_days < target_days:
            if delta < 0.0 and cand_pnl < 0.0:
                status = "REJECT_SHADOW"
                note = f"N2 early reject at {elapsed_days}d: paired Δ={delta:+,.0f}, cand={cand_pnl:+,.0f} < 0"
            else:
                status = "INCUBATING"
                note = f"N2 incubating ({elapsed_days}/{target_days}d): paired Δ={delta:+,.0f}"
        else:
            if delta > 0.0 and cand_pnl > 0.0:
                status = "PROMOTE_RECOMMENDED"
                note = (
                    f"N2 6-week shadow PASSED ({elapsed_days}d): paired Δ={delta:+,.0f} "
                    f"(cand={cand_pnl:+,.0f} vs inc={inc_pnl:+,.0f}) — RECOMMEND-ONLY, owner promotes"
                )
            else:
                status = "REJECT_SHADOW"
                note = (
                    f"N2 6-week shadow FAILED ({elapsed_days}d): paired Δ={delta:+,.0f} "
                    f"(cand={cand_pnl:+,.0f} vs inc={inc_pnl:+,.0f})"
                )

        cand.elapsed_days = elapsed_days
        cand.paired_inc_pnl = round(inc_pnl, 2)
        cand.paired_cand_pnl = round(cand_pnl, 2)
        cand.paired_delta = round(delta, 2)
        cand.paired_cand_trades = cand_n
        cand.status = status
        cand.last_evaluated_at = ref_now.isoformat(timespec="seconds")
        cand.note = note
        self.save()
        return cand


# ── Stage 1–4 Orchestrator ────────────────────────────────────────────


@dataclass
class ResearchConfig:
    holdout_days: int = DEFAULT_RESEARCH_HOLDOUT_DAYS
    fold_days: int = 14
    min_neighbour_fraction: float = 0.60
    plateau_band: float = 0.50
    max_fleet_corr: float = 0.65
    dsr_min: float = 0.70
    require_invariance: bool = False
    max_tokens_architect: int = 8192
    max_tokens_critic: int = 2048
    architect_temperature: float | None = None
    critic_temperature: float | None = None
    point_value: int = 10
    cost_per_rt_twd: float | None = None
    capital_base: float = 100_000.0


@dataclass
class ResearchProposalResult:
    stage_reached: str          # "stage1" | "stage2" | "stage3_compile" | "stage3_invariance" | "stage3_probes" | "stage3_holdout" | "stage4_critic" | "shadow_registered"
    approved: bool
    reason: str
    proposal_mode: str = "patch"  # "patch" | "new_family"
    candidate_class_name: str = ""
    candidate_source: str = ""
    brief_text: str = ""
    probe_report: MechanicalProbeReport | None = None
    inc_holdout_pnl: float = 0.0
    cand_holdout_pnl: float = 0.0
    holdout_delta: float = 0.0
    cumulative_trials: int = 1
    cumulative_dsr: float | None = None
    max_fleet_corr_member: str = ""
    max_fleet_corr: float | None = None
    critic: CriticDecision | None = None
    shadow_candidate: ShadowCandidate | None = None

    def format_summary(self) -> str:
        verdict = "APPROVED -> N2 PAPER SHADOW" if self.approved else f"REJECTED ({self.stage_reached})"
        dsr_s = f"{self.cumulative_dsr:.2f}" if self.cumulative_dsr is not None else "n/a"
        corr_s = (
            f"{self.max_fleet_corr:+.2f} ({self.max_fleet_corr_member})"
            if self.max_fleet_corr is not None
            else "n/a"
        )
        lines = [
            f"🔬 TradingAgents Research Team [{verdict}]",
            f"- Candidate: {self.candidate_class_name or '(none)'} (mode={self.proposal_mode})",
            (
                f"- Untouched N1 Holdout: cand={self.cand_holdout_pnl:+,.0f} vs "
                f"inc={self.inc_holdout_pnl:+,.0f} (Δ={self.holdout_delta:+,.0f})"
            ),
            f"- N7 Cumulative DSR: {dsr_s} (trials={self.cumulative_trials}) | Fleet max r: {corr_s}",
        ]
        if self.probe_report is not None:
            lines.append(
                f"- Probes: dead_new={self.probe_report.dead_new_params or 'none'}, "
                f"N3 neighbours={self.probe_report.beating_neighbours}/{self.probe_report.non_dead_neighbours} "
                f"({self.probe_report.neighbour_beat_fraction * 100:.0f}%)"
            )
        if self.critic is not None:
            lines.append(f"- Stage 4 Critic: {self.critic.verdict} — {self.critic.reason[:160]}")
        lines.append(f"- Reason: {self.reason}")
        return "\n".join(lines)


ARCHITECT_SYSTEM_PROMPT = (
    "You are the quantitative Strategy Architect for Taiwan equity index futures "
    "(TXF/TMF, pure Python BacktestStrategy, no pandas/numpy). "
    "You receive a deterministic Market & Family Brief plus Evolution Forward Memory. "
    "NEVER repeat a failed idea from memory. Keep logic minimal, transparent, and "
    "parameter-parsimonious. For patch mode, return ONLY a ```diff unified diff "
    "against the parent source. For new_family mode, return ONLY a ```python "
    "BacktestStrategy subclass."
)

CRITIC_SYSTEM_PROMPT = (
    "You are an adversarial Bull/Bear Devil's Advocate Quant Risk Critic. "
    "You receive deterministic backtest, N1 holdout, mechanical probe, dead-code, "
    "N3 neighbour-plateau, fleet correlation, and forward-memory facts. "
    "Respond with ONLY one JSON object (no markdown commentary outside JSON): "
    '{"verdict":"APPROVE"|"VETO","bull_case":"...","bear_case":"...",'
    '"risk_flags":["..."],"reason":"..."}. '
    "VETO if the candidate is redundant (r > 0.65), repeats a failed memory idea, "
    "shows fragile sensitivity, or lacks an economic rationale."
)


def _fold_pnls(trades: list, start_dt: datetime, end_dt: datetime, fold_days: int) -> list[float]:
    if end_dt <= start_dt or fold_days <= 0:
        return []
    out: list[float] = []
    cur = start_dt
    step = timedelta(days=fold_days)
    while cur < end_dt:
        nxt = min(end_dt, cur + step)
        lo = cur.strftime("%Y-%m-%d %H:%M")
        hi = nxt.strftime("%Y-%m-%d %H:%M")
        pnl = sum(float(t.pnl) for t in trades if lo <= (t.exit_dt or "") < hi)
        out.append(pnl)
        cur = nxt
    return out


class ResearchTeamOrchestrator:
    """Runs the full 4-stage TradingAgents + Phase 2-3 evolution cycle."""

    def __init__(
        self,
        chat_client: Any,
        *,
        config: ResearchConfig | None = None,
        ultra_mode: bool = False,
        shadow_ledger_path: str | os.PathLike | None = None,
        sources_store_dir: str | os.PathLike | None = None,
    ) -> None:
        self.chat = chat_client
        self.cfg = config or ResearchConfig()
        self.ultra_mode = bool(ultra_mode)
        self.shadow_ledger = ShadowLedger(shadow_ledger_path) if shadow_ledger_path else None
        self.sources_store_dir = Path(sources_store_dir) if sources_store_dir else None

    def _models(self) -> tuple[str | None, str | None]:
        provider = getattr(self.chat, "provider", "google")
        return resolve_dual_models(provider, ultra_mode=self.ultra_mode)

    def _call_llm(
        self,
        prompt: str,
        *,
        system_prompt: str,
        call_site: str,
        model: str | None,
        max_tokens: int,
        temperature: float | None,
    ) -> str:
        kwargs: dict[str, Any] = {
            "system_prompt": system_prompt,
            "max_tokens": max_tokens,
            "call_site": call_site,
            "model": model,
        }
        if temperature is not None:
            kwargs["temperature"] = temperature
        return self.chat.one_shot(prompt, **kwargs)

    def run_cycle(
        self,
        *,
        bot_id: str,
        parent_cls: type,
        parent_source: str,
        bars: list,
        roster_strategies: dict[str, type] | None = None,
        bot_dir: str | os.PathLike | None = None,
        memory_md: str | None = None,
        regime_history_rows: list[dict[str, Any]] = (),
        proposal_mode: str = "patch",
        disable_kwargs: dict[str, Any] | None = None,
        now: datetime | None = None,
    ) -> ResearchProposalResult:
        """Execute Stages 1 -> 2 -> 3 -> 4 and register N2 paper-shadow on APPROVE."""
        cfg = self.cfg
        moment = now or (bars[-1].dt if bars else datetime.now(_TZ_TPE))
        if moment.tzinfo is None:
            moment = moment.replace(tzinfo=_TZ_TPE)
        cost = (
            float(cfg.cost_per_rt_twd)
            if cfg.cost_per_rt_twd is not None
            else default_cost_for_point_value(cfg.point_value)
        )

        # ── Stage 1: Deterministic Quant & Family Brief ──
        if not bars or len(bars) < 50:
            return ResearchProposalResult(
                stage_reached="stage1",
                approved=False,
                reason="Insufficient bars for research cycle",
                proposal_mode=proposal_mode,
            )

        mem_text = memory_md if memory_md is not None else load_evolution_memory(bot_dir)
        # Split strictly into DESIGN window (LLM sees only this) and untouched N1 HOLDOUT
        holdout_cutoff = bars[-1].dt - timedelta(days=max(1, int(cfg.holdout_days)))
        design_bars = [b for b in bars if b.dt < holdout_cutoff]
        if len(design_bars) < 40:
            # Fallback if dataset shorter than holdout_days: keep 70/30 chronological split
            split_idx = max(30, int(len(bars) * 0.70))
            design_bars = bars[:split_idx]
            holdout_cutoff = bars[split_idx].dt

        roster_map = dict(roster_strategies or {parent_cls.__name__: parent_cls})
        if parent_cls.__name__ not in roster_map:
            roster_map[parent_cls.__name__] = parent_cls
        roster: FamilyRosterReport = score_family_roster(
            roster_map,
            design_bars,
            point_value=cfg.point_value,
            cost_per_rt_twd=cost,
            capital_base=cfg.capital_base,
        )
        brief = build_market_family_brief(
            roster,
            regime_history_rows=regime_history_rows,
            memory_md=mem_text,
        )

        # ── Stage 2: deep_think Strategy Architect ──
        quick_model, deep_model = self._models()
        if proposal_mode == "patch":
            arch_prompt = (
                f"{brief}\n"
                f"## Target Incumbent to Improve ({parent_cls.__name__})\n"
                f"Return ONLY a valid ```diff unified diff with EXACTLY ONE targeted improvement.\n"
                f"Do NOT touch unrelated methods.\n\n"
                f"```python\n{parent_source}\n```"
            )
        else:
            arch_prompt = (
                f"{brief}\n"
                f"## Task: Design a New Uncorrelated Strategy Family\n"
                f"Propose a clean pure-Python BacktestStrategy subclass in ```python fences "
                f"targeting a gap in the family roster above (low correlation with existing members).\n"
            )

        raw_arch = self._call_llm(
            arch_prompt,
            system_prompt=ARCHITECT_SYSTEM_PROMPT,
            call_site="evo_research_architect",
            model=deep_model,
            max_tokens=cfg.max_tokens_architect,
            temperature=cfg.architect_temperature,
        )
        cleaned_arch = _strip_client_annotations(raw_arch)

        if proposal_mode == "patch":
            try:
                cand_source = apply_unified_diff(parent_source, cleaned_arch)
            except PatchApplyError as exc:
                return ResearchProposalResult(
                    stage_reached="stage2",
                    approved=False,
                    reason=f"Unified diff patch failed to apply: {exc}",
                    proposal_mode=proposal_mode,
                    brief_text=brief,
                )
        else:
            cand_source = extract_python_code(cleaned_arch)
            if not cand_source:
                return ResearchProposalResult(
                    stage_reached="stage2",
                    approved=False,
                    reason="Architect returned no Python code block",
                    proposal_mode=proposal_mode,
                    brief_text=brief,
                )

        # ── Stage 3a: Sandbox Compile ──
        try:
            cand_cls = load_strategy_from_source(cand_source)
        except (CodeValidationError, CodeExecutionError) as exc:
            return ResearchProposalResult(
                stage_reached="stage3_compile",
                approved=False,
                reason=f"Sandbox validation/compile failed: {exc}",
                proposal_mode=proposal_mode,
                candidate_source=cand_source,
                brief_text=brief,
            )

        # ── Stage 3b: Optional Trade Invariance Check (Phase 3.3) ──
        if cfg.require_invariance and proposal_mode == "patch":
            inv = check_trade_invariance(
                parent_cls,
                cand_cls,
                design_bars,
                point_value=cfg.point_value,
                cost_per_rt_twd=cost,
                disable_kwargs=disable_kwargs,
            )
            if not inv.passed:
                return ResearchProposalResult(
                    stage_reached="stage3_invariance",
                    approved=False,
                    reason=f"Trade invariance failed: {inv.mismatch_detail}",
                    proposal_mode=proposal_mode,
                    candidate_class_name=cand_cls.__name__,
                    candidate_source=cand_source,
                    brief_text=brief,
                )

        # ── Stage 3c: Mechanical Probes on Design Window (Phase 3.4 + N3) ──
        probe = run_mechanical_probes(
            cand_cls,
            parent_cls,
            design_bars,
            cand_source=cand_source,
            parent_source=parent_source,
            point_value=cfg.point_value,
            cost_per_rt_twd=cost,
            min_neighbour_fraction=cfg.min_neighbour_fraction,
            plateau_band=cfg.plateau_band,
        )
        if not probe.passed_dead_gate:
            return ResearchProposalResult(
                stage_reached="stage3_probes",
                approved=False,
                reason=f"Dead newly introduced parameter(s): {probe.dead_new_params}",
                proposal_mode=proposal_mode,
                candidate_class_name=cand_cls.__name__,
                candidate_source=cand_source,
                brief_text=brief,
                probe_report=probe,
            )
        if not probe.passed_spike_gate:
            return ResearchProposalResult(
                stage_reached="stage3_probes",
                approved=False,
                reason=(
                    f"N3 spike rejection: candidate Δ={probe.candidate_delta:+,.0f}, "
                    f"neighbours={probe.beating_neighbours}/{probe.non_dead_neighbours} "
                    f"({probe.neighbour_beat_fraction * 100:.1f}% < {cfg.min_neighbour_fraction * 100:.0f}%)"
                ),
                proposal_mode=proposal_mode,
                candidate_class_name=cand_cls.__name__,
                candidate_source=cand_source,
                brief_text=brief,
                probe_report=probe,
            )

        # ── Stage 3d: Full-span backtest -> Untouched N1 Holdout + N6 Floor + N7 Cumulative DSR + Fleet Corr ──
        holdout_str = holdout_cutoff.strftime("%Y-%m-%d %H:%M")

        def _full_trades(cls: type) -> list:
            s_bars = bars_for_strategy(cls, bars)
            eng = BacktestEngine(
                cls(),
                point_value=cfg.point_value,
                fill_mode="next_open",
                cost_per_rt_twd=cost,
                ambiguous_bar_policy="stop_first",
            )
            return eng.run(s_bars).trades

        inc_all = _full_trades(parent_cls)
        cand_all = _full_trades(cand_cls)

        inc_holdout = sum(float(t.pnl) for t in inc_all if (t.entry_dt or "") >= holdout_str)
        cand_holdout = sum(float(t.pnl) for t in cand_all if (t.entry_dt or "") >= holdout_str)
        holdout_delta = cand_holdout - inc_holdout

        # N7 cumulative trial count & DSR across design folds
        design_folds = _fold_pnls(
            [t for t in cand_all if (t.exit_dt or "") < holdout_str],
            design_bars[0].dt,
            holdout_cutoff,
            cfg.fold_days,
        )
        cum_trials = cumulative_trial_count(bot_dir, now=moment, current_batch_trials=max(1, len(probe.outcomes) + 1))
        n_eff = effective_trial_count(cum_trials, rho_bar=0.5)
        cum_dsr: float | None = None
        if len(design_folds) >= 4:
            obs_sr = sharpe_ratio(design_folds)
            moms = sample_moments(design_folds)
            if obs_sr is not None and moms is not None:
                cum_dsr = deflated_sharpe_ratio(
                    observed_sharpe=obs_sr,
                    sharpe_std=0.5,
                    n_trials=n_eff,
                    n_obs=len(design_folds),
                    skew=moms[0],
                    kurtosis=moms[1],
                )

        # Fleet correlation on design window
        cand_design_daily = daily_pnl_series([t for t in cand_all if (t.exit_dt or "") < holdout_str])
        corr_member, max_corr = roster.max_correlation_with(cand_design_daily)

        ok_n6, n6_msg = check_absolute_holdout_floor(cand_holdout, inc_holdout)
        if not ok_n6:
            return ResearchProposalResult(
                stage_reached="stage3_holdout",
                approved=False,
                reason=n6_msg,
                proposal_mode=proposal_mode,
                candidate_class_name=cand_cls.__name__,
                candidate_source=cand_source,
                brief_text=brief,
                probe_report=probe,
                inc_holdout_pnl=inc_holdout,
                cand_holdout_pnl=cand_holdout,
                holdout_delta=holdout_delta,
                cumulative_trials=cum_trials,
                cumulative_dsr=cum_dsr,
                max_fleet_corr_member=corr_member,
                max_fleet_corr=max_corr,
            )

        if proposal_mode == "new_family" and max_corr is not None and max_corr > cfg.max_fleet_corr:
            return ResearchProposalResult(
                stage_reached="stage3_holdout",
                approved=False,
                reason=(
                    f"Redundant new family: daily PnL correlation r={max_corr:+.2f} "
                    f"with {corr_member} exceeds {cfg.max_fleet_corr:.2f}"
                ),
                proposal_mode=proposal_mode,
                candidate_class_name=cand_cls.__name__,
                candidate_source=cand_source,
                brief_text=brief,
                probe_report=probe,
                inc_holdout_pnl=inc_holdout,
                cand_holdout_pnl=cand_holdout,
                holdout_delta=holdout_delta,
                cumulative_trials=cum_trials,
                cumulative_dsr=cum_dsr,
                max_fleet_corr_member=corr_member,
                max_fleet_corr=max_corr,
            )

        # ── Stage 4: 1-Round Bull/Bear Devil's Advocate Critic ──
        critic_prompt = (
            f"Evaluate candidate `{cand_cls.__name__}` (mode={proposal_mode}, parent={parent_cls.__name__}).\n\n"
            f"{probe.to_prompt_facts()}\n"
            f"- Untouched N1 {cfg.holdout_days}d Holdout: cand={cand_holdout:+,.0f} vs "
            f"inc={inc_holdout:+,.0f} (Δ={holdout_delta:+,.0f}) [{n6_msg}]\n"
            f"- N7 Cumulative trials={cum_trials}, DSR={cum_dsr if cum_dsr is not None else 'n/a'}\n"
            f"- Fleet max correlation: r={max_corr if max_corr is not None else 'n/a'} with {corr_member or 'none'}\n\n"
            f"### Evolution Forward Memory\n{mem_text or '(empty)'}\n\n"
            f"### Candidate Source\n```python\n{cand_source[:6000]}\n```"
        )
        raw_critic = self._call_llm(
            critic_prompt,
            system_prompt=CRITIC_SYSTEM_PROMPT,
            call_site="evo_research_critic",
            model=quick_model,
            max_tokens=cfg.max_tokens_critic,
            temperature=cfg.critic_temperature,
        )
        critic = parse_critic_response(raw_critic)
        if critic.verdict != "APPROVE":
            return ResearchProposalResult(
                stage_reached="stage4_critic",
                approved=False,
                reason=f"Critic VETO: {critic.reason or critic.bear_case}",
                proposal_mode=proposal_mode,
                candidate_class_name=cand_cls.__name__,
                candidate_source=cand_source,
                brief_text=brief,
                probe_report=probe,
                inc_holdout_pnl=inc_holdout,
                cand_holdout_pnl=cand_holdout,
                holdout_delta=holdout_delta,
                cumulative_trials=cum_trials,
                cumulative_dsr=cum_dsr,
                max_fleet_corr_member=corr_member,
                max_fleet_corr=max_corr,
                critic=critic,
            )

        # ── Register in N2 Paired Paper-Shadow Ledger (recommend-only) ──
        cand_hash = _sha256(cand_source)
        parent_hash = _sha256(parent_source)
        if self.sources_store_dir is not None:
            self.sources_store_dir.mkdir(parents=True, exist_ok=True)
            for digest, text in ((parent_hash, parent_source), (cand_hash, cand_source)):
                dst = self.sources_store_dir / f"{digest}.py"
                if not dst.exists():
                    dst.write_text(text, encoding="utf-8")

        shadow_entry: ShadowCandidate | None = None
        if self.shadow_ledger is not None:
            shadow_entry = ShadowCandidate(
                candidate_id=f"{bot_id}_{cand_hash[:10]}",
                bot_id=bot_id,
                family=classify_strategy_family(cand_cls),
                parent_class=parent_cls.__name__,
                parent_hash=parent_hash,
                candidate_class=cand_cls.__name__,
                candidate_hash=cand_hash,
                created_at=moment.isoformat(timespec="seconds"),
                status="INCUBATING",
                note=f"Registered after passing Stages 1-4 (N1 holdout Δ={holdout_delta:+,.0f})",
            )
            self.shadow_ledger.add_candidate(shadow_entry)

        return ResearchProposalResult(
            stage_reached="shadow_registered",
            approved=True,
            reason=f"Approved by Stages 1-4 -> N2 paper shadow ({critic.reason[:120]})",
            proposal_mode=proposal_mode,
            candidate_class_name=cand_cls.__name__,
            candidate_source=cand_source,
            brief_text=brief,
            probe_report=probe,
            inc_holdout_pnl=inc_holdout,
            cand_holdout_pnl=cand_holdout,
            holdout_delta=holdout_delta,
            cumulative_trials=cum_trials,
            cumulative_dsr=cum_dsr,
            max_fleet_corr_member=corr_member,
            max_fleet_corr=max_corr,
            critic=critic,
            shadow_candidate=shadow_entry,
        )
