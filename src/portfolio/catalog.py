"""Strategy catalog for portfolio sleeves: class and display name -> class.

Shared by the live coordinator (``scripts/run_portfolio.py`` re-exports
it) and the offline evolution job (``src/evolution/portfolio_job.py``),
which must import it from ``src`` so the packaged EXE has it too.
"""

from __future__ import annotations

import os
from pathlib import Path

from src.ai.code_sandbox import load_strategy_from_source
from src.paths import bundle_root


def build_strategy_catalog(strategies_dir: str | os.PathLike = "") -> dict[str, type]:
    """Build class-name & display-name catalog from built-ins + strategies/*.py."""
    import importlib
    from src.backtest.engine import BacktestStrategy

    catalog: dict[str, type] = {}

    def _register(cls: type) -> None:
        catalog[cls.__name__] = cls
        dn = getattr(cls, "display_name", "")
        if dn:
            catalog[dn] = cls

    # 1. Built-in DEPV2
    try:
        from dynamic_exit_pullback_strategy_v2 import DynamicExitPullbackStrategyV2
        _register(DynamicExitPullbackStrategyV2)
    except Exception:
        pass

    # 2. Built-in BacktestStrategy examples (src/strategy/examples/*.py)
    # bundle_root: the repo, or _MEIPASS in the EXE (src/ is bundled as data).
    examples_dir = Path(bundle_root()) / "src" / "strategy" / "examples"
    if examples_dir.is_dir():
        for p in sorted(examples_dir.glob("*.py")):
            if p.name.startswith("_"):
                continue
            try:
                mod = importlib.import_module(f"src.strategy.examples.{p.stem}")
                for obj in vars(mod).values():
                    if (
                        isinstance(obj, type)
                        and issubclass(obj, BacktestStrategy)
                        and obj is not BacktestStrategy
                    ):
                        _register(obj)
            except Exception:
                continue

    # 3. External strategies/*.py directory
    if strategies_dir and os.path.isdir(strategies_dir):
        for p in sorted(Path(strategies_dir).glob("*.py")):
            if p.name.startswith("_"):
                continue
            try:
                cls = load_strategy_from_source(p.read_text(encoding="utf-8"))
                _register(cls)
            except Exception:
                continue
    return catalog
