"""Application configuration via nested dataclasses + YAML loader."""

from __future__ import annotations

import os
from dataclasses import dataclass, field
from pathlib import Path

import yaml

from ..utils.errors import ConfigError


@dataclass
class CredentialConfig:
    user_id: str = ""
    authority_flag: int = 2  # 0=prod, 1=test+prod, 2=test only

    def get_password(self) -> str:
        """Read password from env var, then try keyring."""
        pwd = os.environ.get("CAPITAL_API_PASSWORD")
        if pwd:
            return pwd
        try:
            import keyring
            pwd = keyring.get_password("tai-robot", self.user_id)
            if pwd:
                return pwd
        except ImportError:
            pass
        raise ConfigError(
            "Password not found. Set CAPITAL_API_PASSWORD env var "
            "or store in keyring: keyring.set_password('tai-robot', '<user_id>', '<password>')"
        )


@dataclass
class AccountConfig:
    branch: str = ""
    account: str = ""

    @property
    def full_account(self) -> str:
        return f"{self.branch}{self.account}"


@dataclass
class TradingConfig:
    mode: str = "paper"       # paper | semi_auto | full_auto
    symbol: str = "TXFD0"
    market_no: int = 2        # 2=T-session, 7=full-session
    default_qty: int = 1
    order_type: str = "2"     # "2"=auto new/close
    trade_type: int = 0       # 0=ROD, 1=IOC, 2=FOK
    price_flag: int = 0       # 0=market, 1=limit
    allow_live_override: bool = False  # GUI: mode_override.json may set "auto". Headless refuses it. Dashboard auto is also refused while this is false.
    # Bot name -> true to allow a dashboard switch into real orders.
    # Only boolean true opts in. Missing names stay off.
    dashboard_auto_opt_in: dict = field(default_factory=dict)
    # Bot name -> max loss limit (NT$) for that switch. May only lower
    # MAX_MODE_SWITCH_LOSS_LIMIT_NTD. A higher number is ignored.
    mode_switch_max_loss_ntd: dict = field(default_factory=dict)
    # Bot name -> true when other real bots trade the same product on
    # this account: only the bot's own deal rows confirm its fills.
    shared_book_opt_in: dict = field(default_factory=dict)


@dataclass
class RiskConfig:
    max_position: int = 2
    max_daily_loss: float = 20000.0
    max_drawdown_pct: float = 5.0
    order_rate_limit: int = 10  # per minute


@dataclass
class StrategyConfig:
    name: str = "ma_crossover"
    params: dict = field(default_factory=dict)
    bar_interval: int = 60  # seconds


@dataclass
class NewsConfig:
    """News/event framework paths and gates (see ``src.news``).

    All paths are empty by default — the feature is off until an operator
    points them at the files the external n8n workflow writes. Nothing
    here is ever hardcoded: real paths live only in settings.yaml.
    """
    enabled: bool = False
    signal_path: str = ""          # circuit-breaker signal JSON
    events_path: str = ""          # scheduled-event calendar JSON
    ledger_path: str = ""          # consumed signal_id ledger JSON
    regime_vote_path: str = ""     # regime-vote sidecar JSON (confirmation acceleration)
    max_signal_age_sec: int = 900
    tier2_enabled: bool = False    # forced-entry event strategies
    calendar_min_severity: str = "high"
    # "both": any risk_off gates every leg (legacy behavior, default).
    # "conflicting_leg": a directional risk_off gates only the leg it
    # would hurt (bearish → long legs) — a bearish shock no longer
    # silences a short strategy. Direction-less or severity=critical
    # signals still gate both. Deliberate policy choice; see
    # BreakerState.gates_leg.
    suppress_scope: str = "both"
    regime_vote_thresholds: dict = field(default_factory=lambda: {
        "soxx_pct": 2.5, "tsm_pct": 2.0, "qqq_pct": 2.0,
    })
    # Per-source max age (HOURS) for a vote reaching the NIGHTLY lane.
    # The nightly lane reads votes at the ~04:58 classification, which
    # for a W2 fire during the US session is up to ~20 h later — and over
    # that lag W2 was right 3 times in 10.  Its edge lives in the ~4 h
    # after the fire, so a W2 vote older than that is consumed (deleted
    # with the rest) but NOT passed to the classifier.  A source absent
    # from this dict has no age limit; {} disables the gate entirely.
    nightly_vote_max_age_h: dict = field(default_factory=lambda: {"W2": 4.0})
    # W2 hot-lane (Option C): stamp admitted_at at write if the fire is
    # still inside this window, so the ~04:58 classify can keep that W2
    # even when wall-clock age exceeds nightly_vote_max_age_h. Flag is
    # OFF by default until ship — admit ≠ deploy.
    w2_hot_lane_admit_max_age_h: float = 4.0
    w2_hot_lane_enabled: bool = False
    # Streaming signal push bus (Branch 3: LocalPushClient + Best-5 microstructure
    # + plain LiveRunner sub-second circuit breaker / calendar sit-out)
    stream_enabled: bool = False
    stream_host: str = "127.0.0.1"
    stream_port: int = 18765
    live_runner_breaker_enabled: bool = False
    microstructure_enabled: bool = False


@dataclass
class LoggingConfig:
    level: str = "INFO"
    log_dir: str = "logs"
    trade_csv: str = "logs/trades.csv"


@dataclass
class AppConfig:
    credentials: CredentialConfig = field(default_factory=CredentialConfig)
    account: AccountConfig = field(default_factory=AccountConfig)
    trading: TradingConfig = field(default_factory=TradingConfig)
    risk: RiskConfig = field(default_factory=RiskConfig)
    strategy: StrategyConfig = field(default_factory=StrategyConfig)
    logging: LoggingConfig = field(default_factory=LoggingConfig)
    news: NewsConfig = field(default_factory=NewsConfig)


def _build_dataclass(cls, data: dict):
    """Recursively build a dataclass from a dict, ignoring unknown keys."""
    if data is None:
        return cls()
    filtered = {}
    for f in cls.__dataclass_fields__:
        if f in data:
            field_type = cls.__dataclass_fields__[f].type
            val = data[f]
            # Recurse into nested dataclasses
            if isinstance(val, dict) and hasattr(field_type, "__dataclass_fields__"):
                val = _build_dataclass(field_type, val)
            filtered[f] = val
    return cls(**filtered)


def load_config(path: str | Path = "settings.yaml") -> AppConfig:
    """Load configuration from YAML file."""
    path = Path(path)
    if not path.exists():
        raise ConfigError(f"Config file not found: {path}. Copy settings.example.yaml to settings.yaml")

    with open(path, "r", encoding="utf-8") as f:
        raw = yaml.safe_load(f) or {}

    cfg = AppConfig(
        credentials=_build_dataclass(CredentialConfig, raw.get("credentials")),
        account=_build_dataclass(AccountConfig, raw.get("account")),
        trading=_build_dataclass(TradingConfig, raw.get("trading")),
        risk=_build_dataclass(RiskConfig, raw.get("risk")),
        strategy=_build_dataclass(StrategyConfig, raw.get("strategy")),
        logging=_build_dataclass(LoggingConfig, raw.get("logging")),
        news=_build_dataclass(NewsConfig, raw.get("news")),
    )
    return cfg
