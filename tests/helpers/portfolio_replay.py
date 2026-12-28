"""Deterministic PortfolioCoordinator replay. Tests only; no COM, no Discord."""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.market_data.models import Bar
from src.news.regime_vote import write_regime_vote
from src.portfolio.coordinator import NET_ORDERS_FILENAME, PortfolioCoordinator
from src.portfolio.models import NetOrderIntent
from tests.helpers.fixture_sanitize import extract_event, remap_seq

_TPE = timezone(timedelta(hours=8))
_DEFAULT_NOW = datetime(2026, 12, 18, 17, 0)
FIXTURE_ROOT = Path(__file__).resolve().parents[1] / "fixtures" / "portfolio"


class AlwaysLong1m(BacktestStrategy):
    display_name = "AlwaysLong1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


class ExitOnDrop1m(BacktestStrategy):
    display_name = "ExitOnDrop1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0 and bar.close >= 41000:
            broker.entry("Long", OrderSide.LONG, qty=1)
        elif broker.position_size > 0 and bar.close < 40950:
            broker.close("Long", "SignalExit")


STRATEGY_CATALOG = {
    "AlwaysLong1m": AlwaysLong1m,
    "ExitOnDrop1m": ExitOnDrop1m,
}


class SeqExecutor:
    """Deterministic net_broker_executor: S1, S2, ... across restarts."""

    def __init__(self) -> None:
        self.n = 0
        self.intents: list[NetOrderIntent] = []

    def __call__(self, intent: NetOrderIntent) -> str:
        self.n += 1
        self.intents.append(intent)
        return f"S{self.n}"


@dataclass
class ReplayClock:
    now: datetime = _DEFAULT_NOW
    mono: float = 1_000.0

    def set(self, moment: datetime) -> None:
        self.now = moment
        self.mono += 1.0


@dataclass
class ReplayResult:
    coord: PortfolioCoordinator
    actual: list[dict[str, Any]]
    expected: list[dict[str, Any]]
    start_results: list[str] = field(default_factory=list)


def parse_t(value: str) -> datetime:
    return datetime.fromisoformat(str(value))


def load_jsonl(path: Path) -> list[dict[str, Any]]:
    rows = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            rows.append(json.loads(line))
    return rows


def render_config(src: Path, tmp_path: Path) -> Path:
    text = src.read_text(encoding="utf-8").replace("{tmp_path}", tmp_path.as_posix())
    dest = tmp_path / "config.yaml"
    dest.write_text(text, encoding="utf-8")
    return dest


def install_clock(monkeypatch, clock: ReplayClock) -> None:
    import time as time_mod

    import src.live.live_runner as live_runner
    import src.portfolio.coordinator as coordinator
    import src.regime.switch_logic as switch_logic

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            cur = clock.now
            if tz is None:
                return cur.replace(tzinfo=None) if cur.tzinfo else cur
            if cur.tzinfo is None:
                return cur.replace(tzinfo=tz)
            return cur.astimezone(tz)

    def _now_tpe(now=None):
        moment = clock.now if now is None else now
        if moment.tzinfo is None:
            return moment.replace(tzinfo=_TPE)
        return moment

    monkeypatch.setattr(live_runner, "datetime", _Clock)
    monkeypatch.setattr(switch_logic, "datetime", _Clock)
    monkeypatch.setattr(coordinator, "_now_tpe", _now_tpe)
    monkeypatch.setattr(time_mod, "monotonic", lambda: clock.mono)
    monkeypatch.setattr(time_mod, "sleep", lambda _s: None)
    monkeypatch.setattr(coordinator.time, "monotonic", lambda: clock.mono)
    monkeypatch.setattr(coordinator.time, "sleep", lambda _s: None)
    monkeypatch.setattr(live_runner.time, "monotonic", lambda: clock.mono)


def build_coord(config_path: Path, executor: SeqExecutor) -> PortfolioCoordinator:
    from scripts.run_portfolio import build_coordinator_from_config

    coord = build_coordinator_from_config(
        config_path,
        strategy_catalog=STRATEGY_CATALOG,
        net_broker_executor=executor,
    )
    coord._discord_notify = None
    coord._order_notify = None
    return coord


def _vote_direction(raw: str) -> str:
    text = str(raw or "").strip().lower()
    if text in {"down", "trending-down"}:
        return "trending-down"
    if text in {"up", "trending-up"}:
        return "trending-up"
    raise ValueError(f"unsupported w2 vote {raw!r}")


def _session_key(moment: datetime) -> str:
    open_date = moment.date()
    if moment.hour < 5:
        open_date = (moment - timedelta(days=1)).date()
    return f"{open_date.isoformat()}|NIGHT"


def apply_event(ctx: dict[str, Any], event: dict[str, Any]) -> None:
    now = parse_t(event["t"])
    ctx["clock"].set(now)
    kind = event["e"]
    coord: PortfolioCoordinator = ctx["coord"]
    if kind == "bar":
        bar = Bar(
            ctx["symbol"], now,
            int(event["o"]), int(event["h"]), int(event["l"]), int(event["c"]),
            int(event.get("v", 0)), 60,
        )
        coord.on_1m_bar(bar, now=now)
        return
    if kind == "tick":
        coord.on_tick(
            int(event["p"]), now=now,
            tick_dt=now.strftime("%Y-%m-%d %H:%M:%S"),
        )
        return
    if kind == "fill":
        coord.note_seq_fill(str(event["seq"]), int(event["p"]), qty=int(event.get("q", 1)), now=now)
        return
    if kind == "late_fill":
        coord.note_late_deal(str(event["seq"]), int(event["p"]), qty=int(event.get("q", 1)), now=now)
        return
    if kind == "reject":
        coord.note_order_rejected(str(event["seq"]), now=now)
        return
    if kind == "oi":
        coord.reconcile_account_net(int(event["net"]), now=now)
        return
    if kind == "vote":
        path = coord._regime_vote_path or str(ctx["tmp_path"] / "votes" / "regime_vote.json")
        write_regime_vote(
            path, _vote_direction(event.get("w2", "")),
            _session_key(now), source="W2", now=now.replace(tzinfo=_TPE),
        )
        return
    if kind == "restart":
        coord.persist_state(now=now)
        coord.stop_all(keep_position=True, now=now)
        fresh = build_coord(ctx["config_path"], ctx["executor"])
        ctx["coord"] = fresh
        if fresh.execution_mode == "auto":
            result = fresh.start_all(
                broker_net_qty=int(event.get("oi", 0)), oi_known=True, now=now,
            )
        else:
            result = fresh.start_all(now=now)
        ctx["start_results"].append(result)
        return
    if kind == "rebalance":
        coord.rebalance(price_hint=int(event.get("p", 0)), now=now)
        return
    raise ValueError(f"unknown replay event {kind!r}")


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return load_jsonl(path)


def project_outputs(coord: PortfolioCoordinator, now: datetime) -> list[dict[str, Any]]:
    """Project coordinator outputs onto the fixture allowlist."""
    seq_map: dict[str, str] = {}
    rows: list[dict[str, Any]] = []
    state_dir = Path(coord.state_dir)
    for rec in _read_jsonl(state_dir / NET_ORDERS_FILENAME):
        seq = remap_seq(rec.get("seq_no", ""), seq_map)
        if rec.get("event") == "late_fill":
            rows.append(extract_event({
                "t": rec.get("fill_time", ""),
                "e": "late_fill",
                "seq": seq,
                "p": rec.get("fill_price"),
                "q": rec.get("fill_qty"),
                "status": rec.get("price_source", ""),
            }, seq_map))
            continue
        rows.append(extract_event({
            "t": rec.get("fill_time") or rec.get("ts", ""),
            "e": "order",
            "seq": seq,
            "side": rec.get("buy_sell", ""),
            "q": rec.get("fill_qty"),
            "p": rec.get("fill_price"),
            "status": rec.get("price_source", ""),
        }, seq_map))
    for rec in _read_jsonl(state_dir / "position_log.jsonl"):
        rows.append(extract_event({
            "t": rec.get("ts", ""),
            "e": "position",
            "seq": remap_seq(rec.get("order_seq", ""), seq_map),
            "side": rec.get("side", ""),
            "q": rec.get("qty"),
            "p": rec.get("fill_price"),
            "status": rec.get("price_source", ""),
            "net": rec.get("bot_position_after"),
        }, seq_map))
    snap = coord.snapshot(now=now)
    rows.append({
        "e": "state",
        "net": int(snap.current_real_net_qty),
        "status": "halted" if snap.guard_halted else "ok",
    })
    for sleeve in snap.sleeves:
        rows.append({
            "e": "sleeve",
            "sleeve": sleeve["sleeve_id"],
            "q": int(sleeve["virtual_position"]),
        })
    return rows


def replay_case(
    case_dir: Path,
    tmp_path: Path,
    monkeypatch,
    *,
    events: list[dict[str, Any]] | None = None,
) -> ReplayResult:
    clock = ReplayClock()
    install_clock(monkeypatch, clock)
    config_path = render_config(case_dir / "config.yaml", tmp_path)
    executor = SeqExecutor()
    coord = build_coord(config_path, executor)
    stream = events if events is not None else load_jsonl(case_dir / "events.jsonl")
    first_now = parse_t(stream[0]["t"]) if stream else _DEFAULT_NOW
    clock.set(first_now)
    start = coord.start_all(now=first_now)
    ctx: dict[str, Any] = {
        "clock": clock,
        "coord": coord,
        "executor": executor,
        "config_path": config_path,
        "tmp_path": tmp_path,
        "symbol": coord.risk_cfg.symbol,
        "start_results": [start],
    }
    for event in stream:
        apply_event(ctx, event)
    coord = ctx["coord"]
    last_now = parse_t(stream[-1]["t"]) if stream else first_now
    actual = project_outputs(coord, last_now)
    expected_path = case_dir / "expected.jsonl"
    expected = load_jsonl(expected_path) if expected_path.is_file() else []
    return ReplayResult(
        coord=coord, actual=actual, expected=expected,
        start_results=list(ctx["start_results"]),
    )


def list_cases(root: Path | None = None) -> list[Path]:
    base = root or FIXTURE_ROOT
    return sorted(p for p in base.iterdir() if p.is_dir() and (p / "events.jsonl").is_file())
