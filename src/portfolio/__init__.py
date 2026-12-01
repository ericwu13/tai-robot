"""Single-SKCOM Multi-Sleeve Portfolio Coordinator (Mode B Overlay + Net Execution).

Consolidates N independent bot processes (and N redundant SKCOM logins) into
ONE process with ONE Capital API connection, ONE market-data fan-out, ONE
unified risk/regime/streaming overlay, and ONE net order executor — while
preserving per-sleeve ``data/live/<sleeve_id>/`` directories so the existing
dashboard, daily monitor, and Saturday evolution pipelines work unchanged.
"""

from .config_loader import load_portfolio_config
from .coordinator import PortfolioCoordinator
from .models import (
    DEFAULT_REGIME_MULTIPLIERS,
    NetAllocationPlan,
    NetOrderIntent,
    PortfolioOverlayState,
    PortfolioRiskConfig,
    PortfolioSnapshot,
    SleeveSpec,
    SleeveStateSnapshot,
)
from .overlay import compute_net_target

__all__ = [
    "DEFAULT_REGIME_MULTIPLIERS",
    "NetAllocationPlan",
    "NetOrderIntent",
    "PortfolioCoordinator",
    "PortfolioOverlayState",
    "PortfolioRiskConfig",
    "PortfolioSnapshot",
    "SleeveSpec",
    "SleeveStateSnapshot",
    "compute_net_target",
    "load_portfolio_config",
]
