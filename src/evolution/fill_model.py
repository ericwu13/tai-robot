"""One fill model for every evolution backtest.

``evolution.fill_model`` selects fill mode, ambiguous-bar policy, and
whether cost is deducted. Missing or junk values stay on master:
``on_close``, ``limit_first``, cost off. Live and GUI engines do not
come through here.
"""

from __future__ import annotations

import os
from dataclasses import dataclass

import yaml

from ..backtest.engine import BacktestEngine
from ..paths import project_root

_FILL_MODES = ("on_close", "next_open")
_POLICIES = ("limit_first", "stop_first")


@dataclass(frozen=True)
class FillModel:
    """How an evolution backtest fills and what it deducts."""

    fill_mode: str = "on_close"
    fill_policy: str = "limit_first"
    cost_enabled: bool = False


# Master's behaviour. The helper returns this unless settings say otherwise.
MASTER_FILL_MODEL = FillModel()
# The #410b model. The replay harness passes it explicitly. Settings do not.
HONEST_FILL_MODEL = FillModel(
    fill_mode="next_open",
    fill_policy="stop_first",
    cost_enabled=True,
)


def fill_model_from_mapping(raw) -> FillModel:
    """Parse ``evolution`` or the ``fill_model`` mapping itself.

    Only a boolean ``cost_enabled: true`` turns cost on. A string, a
    number, or any other value stays off. An unknown fill mode or
    policy is the master value for that field.
    """
    keys = ("fill_mode", "fill_policy", "cost_enabled")
    block = None
    if isinstance(raw, dict) and isinstance(raw.get("fill_model"), dict):
        block = raw["fill_model"]
    elif isinstance(raw, dict) and any(key in raw for key in keys):
        block = raw
    if not isinstance(block, dict):
        return MASTER_FILL_MODEL
    mode = block.get("fill_mode", MASTER_FILL_MODEL.fill_mode)
    policy = block.get("fill_policy", MASTER_FILL_MODEL.fill_policy)
    if mode not in _FILL_MODES:
        mode = MASTER_FILL_MODEL.fill_mode
    if policy not in _POLICIES:
        policy = MASTER_FILL_MODEL.fill_policy
    cost = block.get("cost_enabled", False)
    if not isinstance(cost, bool):
        cost = False
    return FillModel(mode, policy, cost)


def load_fill_model(path=None) -> FillModel:
    """Read ``evolution.fill_model``. A missing or unreadable file is master."""
    if path is None:
        path = os.path.join(project_root(), "settings.yaml")
    try:
        with open(path, "r", encoding="utf-8") as handle:
            data = yaml.safe_load(handle) or {}
    except (OSError, yaml.YAMLError):
        return MASTER_FILL_MODEL
    if not isinstance(data, dict):
        return MASTER_FILL_MODEL
    evo = data.get("evolution")
    return fill_model_from_mapping(evo if isinstance(evo, dict) else None)


def resolve_fill_model(model: FillModel | None = None, *,
                       fill_mode: str | None = None,
                       settings_path=None) -> FillModel:
    """Explicit ``model`` wins. Otherwise the settings block.

    ``fill_mode="next_open"`` overrides only the fill mode (the forward
    ledger's own default). ``None`` and ``"on_close"`` leave the
    settings value, so a later flip of the block is not pinned back to
    master by every caller's historical default argument.
    """
    if model is not None:
        return model
    loaded = load_fill_model(settings_path)
    if fill_mode == "next_open" and loaded.fill_mode != "next_open":
        return FillModel("next_open", loaded.fill_policy, loaded.cost_enabled)
    if fill_mode not in (None, "on_close", "next_open"):
        return FillModel(str(fill_mode), loaded.fill_policy, loaded.cost_enabled)
    return loaded


def evolution_engine(cls, bars, point_value, *, max_bars, capital_base: int = 0,
                     param_overrides: dict | None = None,
                     model: FillModel | None = None,
                     fill_mode: str | None = None,
                     settings_path=None) -> BacktestEngine:
    """Build the engine every evolution backtest runs.

    ``bars`` is the feed the caller passes to ``engine.run``. This
    helper does not aggregate it and does not run it. ``max_bars`` is
    required so a caller cannot silently keep the engine's 5000-bar
    window. Defaults, with no settings override, match master.
    """
    if bars is None:
        raise TypeError("bars is required")
    from .evaluator import _instantiate

    chosen = resolve_fill_model(
        model, fill_mode=fill_mode, settings_path=settings_path)
    strategy = _instantiate(cls, param_overrides)
    return BacktestEngine(
        strategy,
        point_value=int(point_value),
        max_bars=int(max_bars),
        fill_mode=chosen.fill_mode,
        initial_balance=int(capital_base),
        cost_enabled=chosen.cost_enabled,
        ambiguous_bar_policy=chosen.fill_policy,
    )
