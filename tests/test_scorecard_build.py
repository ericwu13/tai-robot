"""Daily per-sleeve scorecard builder and generator (issue #536).

Fixtures write the same files the live coordinator writes, then the
builder reads them through the real loaders. Internal builder state is
never planted.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
import yaml

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.live_runner import LiveRunner
from src.live.session_store import load_session, save_session
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import PortfolioRiskConfig, SleeveSpec
from src.scorecard.book import classify, trade_cost
from src.scorecard.build import build_scorecard, night_open_date
from src.scorecard.events import start_recorder
from src.scorecard.generate import (
    already_written,
    generate_day,
    generate_due,
    maybe_generate_from_tick,
    resolve_runtime_paths,
    scorecard_paths,
)

TZ = timezone(timedelta(hours=8))
REPO = Path(__file__).resolve().parents[1]
PV = 10


def _tpe(text: str) -> datetime:
    return datetime.strptime(text, "%Y-%m-%d %H:%M").replace(tzinfo=TZ)


def _trade(*, side, entry_dt, exit_dt, sim_in, sim_out, real_in, real_out,
           seq_in, seq_out, exit_tag="Close", source="real",
           real_exit_dt=""):
    sign = 1 if side == "LONG" else -1
    pnl = (sim_out - sim_in) * sign * PV
    return {
        "tag": side.title(), "side": side, "qty": 1,
        "entry_price": sim_in, "exit_price": sim_out,
        "entry_dt": entry_dt, "exit_dt": exit_dt, "pnl": pnl,
        "exit_tag": exit_tag, "cost": 0,
        "real_entry_price": real_in, "real_exit_price": real_out,
        "real_entry_dt": entry_dt + ":02",
        "real_exit_dt": real_exit_dt or (exit_dt + ":03"),
        "real_exit_estimated": False, "source": source,
        "entry_order_seq": seq_in, "exit_order_seq": seq_out,
        "seq_tracked": True, "real_lots": 1,
    }


def _write_session(live: Path, sid: str, trades: list, *, saved_at: str,
                   position=0):
    bot = live / f"TMF00_{sid}"
    bot.mkdir(parents=True, exist_ok=True)
    save_session(str(bot / "session.json"), {
        "strategy": sid, "symbol": "TMF00", "bot_name": sid,
        "point_value": PV, "target_interval": 60, "trading_mode": "paper",
        "saved_at": saved_at,
        "broker": {
            "position_size": position, "position_side": None,
            "trades": trades, "_cumulative_pnl": sum(t["pnl"] for t in trades),
            "point_value": PV, "cost_enabled": False,
        },
    })
    return bot


def _write_state(state_dir: Path, sleeves: list[dict], *, extra=None,
                 updated_at="2026-12-21T13:45:01+08:00"):
    state_dir.mkdir(parents=True, exist_ok=True)
    payload = {
        "version": 1, "updated_at": updated_at, "symbol": "TMF00",
        "execution_mode": "auto", "current_real_net_qty": 0,
        "target_net_qty": 0, "guard_halted": False, "guard_paused": False,
        "guard_reason": "", "sleeves": sleeves, "stats": {},
        "trading_guard": {"fill_pending": False},
    }
    payload.update(extra or {})
    (state_dir / "portfolio_state.json").write_text(
        json.dumps(payload), encoding="utf-8")


def _write_orders(state_dir: Path, orders: list[dict]):
    state_dir.mkdir(parents=True, exist_ok=True)
    (state_dir / "net_orders.jsonl").write_text(
        "".join(json.dumps(o, ensure_ascii=False) + "\n" for o in orders),
        encoding="utf-8")


def _order(seq, cur, tgt, price, when):
    delta = tgt - cur
    return {
        "symbol": "TMF00", "current_net_qty": cur, "target_net_qty": tgt,
        "delta_qty": delta, "buy_sell": "BUY" if delta > 0 else "SELL",
        "qty": abs(delta), "seq_no": seq, "fill_price": price,
        "fill_qty": abs(delta), "fill_time": when, "price_source": "deal",
        "execution_mode": "auto",
        "ts": when.replace(" ", "T") + "+08:00",
    }


def _record_events(state_dir: Path, events: list[tuple[str, dict]]):
    rec = start_recorder(str(state_dir))
    assert rec is not None
    try:
        for name, payload in events:
            rec.enqueue(name, payload)
        rec.flush(timeout=2.0)
    finally:
        rec.stop()


def _rights(day: str, read_at: str | None = None):
    return ("rights", {
        "realized_pnl": "0", "fee": "0", "tax": "0", "float_pnl": "0",
        "equity": "100000", "oi_net": 0,
        "read_at": read_at or f"{day}T13:50:00+08:00",
    })


def _install(tmp_path: Path, *, day="2026-12-21", sleeves=None, trades=None,
             orders=None, events=None, state_extra=None, paper=False):
    live = tmp_path / "data" / "live"
    state = tmp_path / "data" / "portfolio_state"
    live.mkdir(parents=True)
    sleeves = sleeves or [
        {"sleeve_id": "depv2", "strategy_name": "DEPV2",
         "execution_mode": "paper" if paper else "real",
         "virtual_position": 0, "trades": 0},
    ]
    trades = trades if trades is not None else {"depv2": []}
    saved = f"{day} 13:45:01"
    state_sleeves = []
    for row in sleeves:
        sid = row["sleeve_id"]
        rows = trades.get(sid, [])
        _write_session(live, sid, rows, saved_at=saved)
        state_sleeves.append({
            **row,
            "trades": row.get("trades", len(rows)),
            "virtual_position": row.get("virtual_position", 0),
        })
    extra = dict(state_extra or {})
    if paper:
        extra.setdefault("execution_mode", "paper")
    _write_state(state, state_sleeves, extra=extra,
                 updated_at=f"{day}T13:45:01+08:00")
    if orders is None:
        orders = []
    _write_orders(state, orders)
    ev = list(events or [])
    if not any(name == "rights" for name, _ in ev) and not paper:
        ev.append(_rights(day))
    ev.insert(0, ("run_start", {"execution_mode": "paper" if paper else "auto"}))
    _record_events(state, ev)
    config = tmp_path / "portfolio.yaml"
    config.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": 10,
            "execution_mode": "paper" if paper else "auto",
            "log_dir": str(live), "state_dir": str(state),
        },
        "sleeves": [
            {"id": s["sleeve_id"], "strategy": s.get("strategy_name") or s["sleeve_id"],
             "mode": s.get("execution_mode") or "real"}
            for s in sleeves
        ],
    }), encoding="utf-8")
    return {
        "live": live, "state": state, "config": config,
        "runtime": resolve_runtime_paths(str(config)),
    }


def _build(inst, day, now=None):
    rt = inst["runtime"]
    return build_scorecard(
        trading_day=day, log_dir=rt["log_dir"], state_dir=rt["state_dir"],
        symbol=rt["symbol"], point_value=rt["point_value"],
        sleeves=rt["sleeves"], config_path=rt["config_path"],
        now=now or _tpe(f"{day} 14:00"),
        execution_mode=rt["execution_mode"],
    )


def test_scorecard_modules_import_no_dashboard():
    code = (
        "import sys\n"
        "import src.scorecard.build, src.scorecard.generate, src.scorecard.reconcile\n"
        "leaked = sorted(n for n in sys.modules "
        "if n == 'scripts' or n.startswith('scripts.'))\n"
        "assert not leaked, leaked\n"
    )
    subprocess.check_call([sys.executable, "-c", code], cwd=str(REPO))


def test_friday_night_and_pre_holiday_night_land_on_next_open_day(tmp_path):
    friday_trade = _trade(
        side="LONG", entry_dt="2026-12-18 17:17", exit_dt="2026-12-18 23:01",
        sim_in=39010, sim_out=39023, real_in=39010, real_out=39023,
        seq_in="F1", seq_out="F2")
    monday_trade = _trade(
        side="LONG", entry_dt="2026-12-21 09:01", exit_dt="2026-12-21 09:16",
        sim_in=39273, sim_out=39265, real_in=39273, real_out=39265,
        seq_in="F3", seq_out="F4")
    inst = _install(
        tmp_path / "friday",
        day="2026-12-21",
        trades={"depv2": [friday_trade, monday_trade]},
        orders=[
            _order("F1", 0, 1, 39010, "2026-12-18 17:17:00"),
            _order("F2", 1, 0, 39023, "2026-12-18 23:01:00"),
            _order("F3", 0, 1, 39273, "2026-12-21 09:01:00"),
            _order("F4", 1, 0, 39265, "2026-12-21 09:16:00"),
        ],
        sleeves=[{"sleeve_id": "depv2", "strategy_name": "DEPV2",
                  "execution_mode": "real", "virtual_position": 0, "trades": 2}],
    )
    doc, _fills = _build(inst, "2026-12-21")
    assert doc["trading_day"] == "2026-12-21"
    assert doc["night_open_date"] == "2026-12-18"
    assert night_open_date("2026-12-21") == "2026-12-18"
    assert doc["sleeves"][0]["sim"]["trades"] == 2

    holiday_trade = _trade(
        side="SHORT", entry_dt="2026-12-31 20:00", exit_dt="2027-01-04 09:16",
        sim_in=38531, sim_out=38480, real_in=38531, real_out=38480,
        seq_in="H1", seq_out="H2")
    inst_h = _install(
        tmp_path / "holiday",
        day="2027-01-04",
        trades={"depv2": [holiday_trade]},
        orders=[
            _order("H1", 0, -1, 38531, "2026-12-31 20:00:00"),
            _order("H2", -1, 0, 38480, "2027-01-04 09:16:00"),
        ],
        sleeves=[{"sleeve_id": "depv2", "strategy_name": "DEPV2",
                  "execution_mode": "real", "virtual_position": 0, "trades": 1}],
    )
    doc_h, _ = _build(inst_h, "2027-01-04", now=_tpe("2027-01-04 14:00"))
    assert doc_h["night_open_date"] == "2026-12-31"
    assert doc_h["sleeves"][0]["sim"]["trades"] == 1
    # Friday's own day session does not include Friday night.
    doc_fri, _ = _build(inst, "2026-12-18", now=_tpe("2026-12-18 14:00"))
    assert doc_fri["sleeves"][0]["sim"]["trades"] == 0


def test_cost_mdd_win_rate_and_slippage_signs(tmp_path):
    win = _trade(
        side="LONG", entry_dt="2026-12-21 09:16", exit_dt="2026-12-21 12:01",
        sim_in=38640, sim_out=38870, real_in=38645, real_out=38868,
        seq_in="E1", seq_out="X1", exit_tag="Trail")
    loss = _trade(
        side="LONG", entry_dt="2026-12-21 12:10", exit_dt="2026-12-21 13:00",
        sim_in=38870, sim_out=38850, real_in=38870, real_out=38850,
        seq_in="E2", seq_out="X2", exit_tag="Stop")
    inst = _install(
        tmp_path, day="2026-12-21",
        trades={"depv2": [win, loss]},
        orders=[
            _order("E1", 0, 1, 38645, "2026-12-21 09:16:00"),
            _order("X1", 1, 0, 38868, "2026-12-21 12:01:00"),
            _order("E2", 0, 1, 38870, "2026-12-21 12:10:00"),
            _order("X2", 1, 0, 38850, "2026-12-21 13:00:00"),
        ],
        sleeves=[{"sleeve_id": "depv2", "strategy_name": "DEPV2",
                  "execution_mode": "real", "virtual_position": 0, "trades": 2}],
    )
    doc, fills = _build(inst, "2026-12-21")
    row = doc["sleeves"][0]
    cost_win = trade_cost(PV, 38640, 38870, 1)
    cost_loss = trade_cost(PV, 38870, 38850, 1)
    gross_win = (38870 - 38640) * PV
    gross_loss = (38850 - 38870) * PV
    net_win = gross_win - cost_win
    net_loss = gross_loss - cost_loss
    assert row["sim"]["gross"] == gross_win + gross_loss
    assert row["sim"]["cost"] == cost_win + cost_loss
    assert row["sim"]["net"] == net_win + net_loss
    assert row["sim"]["trades"] == 2
    assert row["sim"]["wins"] == 1
    assert row["sim"]["win_rate"] == 0.5
    # equity: net_win then net_win+net_loss; MDD is the drop after the win
    assert row["sim"]["mdd"] == abs(net_loss)
    # LONG entry buy: real 38645 vs sim 38640 → +5 worse
    # LONG exit sell: sim 38870 vs real 38868 → +2 worse
    entry = next(f for f in fills if f["seq"] == "E1")
    exit_ = next(f for f in fills if f["seq"] == "X1")
    assert entry["slippage"] == 5
    assert exit_["slippage"] == 2
    assert row["slippage"]["sum"] == 5 + 2 + 0 + 0
    assert row["exit_mix"]["Trail"] == 1
    assert "Trail" in row["raw_exit_tags"]
    real_cost = trade_cost(PV, 38645, 38868, 1) + trade_cost(PV, 38870, 38850, 1)
    real_gross = (38868 - 38645) * PV + (38850 - 38870) * PV
    assert row["real"]["gross"] == real_gross
    assert row["real"]["cost"] == real_cost
    assert row["primary"] == "real"


def test_win_rate_null_with_no_trades_and_quiet_day_complete(tmp_path):
    inst = _install(tmp_path, day="2026-12-21", trades={"depv2": []})
    doc, fills = _build(inst, "2026-12-21")
    assert fills == []
    row = doc["sleeves"][0]
    assert row["sim"]["trades"] == 0
    assert row["sim"]["win_rate"] is None
    assert row["real"]["win_rate"] is None
    assert doc["status"] == "complete"
    assert doc["incomplete_reasons"] == []
    recon = doc["reconciliation"]
    assert isinstance(recon, dict)
    assert recon["band_twd"] == 20
    assert recon["status"] == "ok"
    assert recon["mismatches"] == []


@pytest.mark.parametrize("kind,reason", [
    ("missing_state", "missing_portfolio_state"),
    ("malformed_state", "malformed_portfolio_state"),
    ("missing_session", "missing_session:depv2"),
    ("malformed_session", "malformed_session:depv2"),
    ("missing_events", "missing_events"),
    ("malformed_events", "malformed_events"),
    ("dropped", "dropped_events"),
    ("mismatch", "trade_count_mismatch:depv2"),
    ("estimated", "real_trade_not_real:depv2"),
    ("open", "open_book"),
    ("halted", "halted_book"),
    ("pending", "pending_book"),
])
def test_missing_or_malformed_source_is_incomplete(tmp_path, kind, reason):
    trade = _trade(
        side="LONG", entry_dt="2026-12-21 09:16", exit_dt="2026-12-21 12:01",
        sim_in=38645, sim_out=38868, real_in=38645, real_out=38868,
        seq_in="E1", seq_out="X1")
    kwargs = dict(
        day="2026-12-21",
        trades={"depv2": [trade]},
        orders=[
            _order("E1", 0, 1, 38645, "2026-12-21 09:16:00"),
            _order("X1", 1, 0, 38868, "2026-12-21 12:01:00"),
        ],
        sleeves=[{"sleeve_id": "depv2", "strategy_name": "DEPV2",
                  "execution_mode": "real", "virtual_position": 0, "trades": 1}],
    )
    inst = _install(tmp_path, **kwargs)
    if kind == "missing_state":
        (inst["state"] / "portfolio_state.json").unlink()
    elif kind == "malformed_state":
        (inst["state"] / "portfolio_state.json").write_text("{bad", encoding="utf-8")
    elif kind == "missing_session":
        (inst["live"] / "TMF00_depv2" / "session.json").unlink()
    elif kind == "malformed_session":
        (inst["live"] / "TMF00_depv2" / "session.json").write_text("{bad", encoding="utf-8")
    elif kind == "missing_events":
        folder = inst["state"] / "exec_events"
        for path in folder.glob("*"):
            path.unlink()
        folder.rmdir()
    elif kind == "malformed_events":
        path = next((inst["state"] / "exec_events").glob("*.jsonl"))
        path.write_text(path.read_text(encoding="utf-8") + "{bad\n", encoding="utf-8")
    elif kind == "dropped":
        path = next((inst["state"] / "exec_events").glob("*.jsonl"))
        with path.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"event": "dropped", "count": 2,
                                 "recv_at": "2026-12-21T10:00:00+08:00"}) + "\n")
    elif kind == "mismatch":
        state = json.loads((inst["state"] / "portfolio_state.json").read_text())
        state["sleeves"][0]["trades"] = 9
        (inst["state"] / "portfolio_state.json").write_text(json.dumps(state))
    elif kind == "estimated":
        trade["real_exit_price"] = 0
        _write_session(inst["live"], "depv2", [trade], saved_at="2026-12-21 13:45:01")
    elif kind == "open":
        state = json.loads((inst["state"] / "portfolio_state.json").read_text())
        state["current_real_net_qty"] = 1
        (inst["state"] / "portfolio_state.json").write_text(json.dumps(state))
    elif kind == "halted":
        state = json.loads((inst["state"] / "portfolio_state.json").read_text())
        state["guard_halted"] = True
        (inst["state"] / "portfolio_state.json").write_text(json.dumps(state))
    elif kind == "pending":
        state = json.loads((inst["state"] / "portfolio_state.json").read_text())
        state["pending_target_net"] = 1
        (inst["state"] / "portfolio_state.json").write_text(json.dumps(state))
    doc, _ = _build(inst, "2026-12-21")
    assert doc["status"] == "incomplete"
    assert reason in doc["incomplete_reasons"]
    if kind in ("missing_session", "malformed_session"):
        assert doc["sleeves"][0]["sim"]["gross"] is None


def test_news_read_error_marks_incomplete(tmp_path):
    inst = _install(tmp_path, day="2026-12-21")
    settings = tmp_path / "settings.yaml"
    bad = tmp_path / "signal.json"
    bad.write_text("{bad", encoding="utf-8")
    settings.write_text(yaml.safe_dump({
        "news": {"signal_path": str(bad), "regime_vote_path": "", "events_path": ""},
    }), encoding="utf-8")
    doc, _ = _build(inst, "2026-12-21")
    assert doc["status"] == "incomplete"
    assert "news_read_error" in doc["incomplete_reasons"]


def test_generation_is_idempotent_and_catches_up(tmp_path):
    inst = _install(tmp_path, day="2026-12-21")
    rt = inst["runtime"]
    now = _tpe("2026-12-21 14:00")
    first = generate_due(rt, now=now)
    assert "2026-12-21" in first
    json_path, fills_path = scorecard_paths(rt["log_dir"], "2026-12-21")
    before = Path(json_path).read_text(encoding="utf-8")
    second = generate_due(rt, now=now)
    assert second == []
    assert Path(json_path).read_text(encoding="utf-8") == before
    assert already_written(rt["log_dir"], "2026-12-21")
    # restart catch-up: delete outputs, generate again
    os.remove(json_path)
    os.remove(fills_path)
    caught = generate_due(rt, now=now)
    assert caught == ["2026-12-21"]
    assert already_written(rt["log_dir"], "2026-12-21")


def test_builder_exception_does_not_raise_from_tick(tmp_path, monkeypatch):
    inst = _install(tmp_path, day="2026-12-21")
    logs = []

    def boom(*_a, **_k):
        raise RuntimeError("builder exploded")

    monkeypatch.setattr("src.scorecard.generate.build_scorecard", boom)
    maybe_generate_from_tick(
        runtime=inst["runtime"], now=_tpe("2026-12-21 14:00"),
        log=logs.append, background=False)
    assert any("builder exploded" in line or "build failed" in line for line in logs)
    json_path, _ = scorecard_paths(inst["runtime"]["log_dir"], "2026-12-21")
    assert not os.path.isfile(json_path)


def test_cli_offline_never_imports_com(tmp_path):
    inst = _install(tmp_path, day="2026-12-21")
    script = f"""
import sys
sys.path.insert(0, {str(REPO)!r})
import run_bot_cli
code = run_bot_cli.main(["scorecard", "--config", {str(inst['config'])!r},
                         "--day", "2026-12-21"])
assert "comtypes" not in sys.modules, "comtypes imported"
print("EXIT", code)
"""
    proc = subprocess.run(
        [sys.executable, "-c", script], cwd=str(tmp_path),
        capture_output=True, text=True, encoding="utf-8", timeout=60,
        env=dict(os.environ, PYTHONUTF8="1"))
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert "EXIT 0" in proc.stdout
    json_path, fills_path = scorecard_paths(str(inst["live"]), "2026-12-21")
    assert os.path.isfile(json_path)
    assert os.path.isfile(fills_path)
    doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
    assert doc["trading_day"] == "2026-12-21"


def test_cli_route_and_offline_flag():
    from src import paths
    from src.live import headless as hl
    argv = ["tai_backtest.exe", "scorecard", "--config", "p.yaml", "--day", "2026-12-21"]
    assert paths.dispatch_entry(argv) == ("cli", argv[1:])
    assert paths.skips_gui_and_com(argv)
    import runtime_hook_comtypes as hook
    assert not hook.should_install_comtypes(argv)
    args = hl.build_parser().parse_args(
        ["scorecard", "--config", "p.yaml", "--day", "2026-12-21"])
    assert (args.config, args.day) == ("p.yaml", "2026-12-21")


# ── #493 capped paper leg vs a real order that is not classify-real ──

_CAP_DAY = datetime(2026, 12, 22)
_CAP_ENTRY = 38645
_CAP_EXIT = 38737  # +92 pt → 920 gross; TMF trade_cost 46 → 874 net


class _Plan(BacktestStrategy):
    kline_type = 0
    kline_minute = 1

    def __init__(self, plan: dict[int, str]) -> None:
        self.plan = plan
        self.n = 0

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        self.n += 1
        act = self.plan.get(self.n)
        if act == "long" and broker.position_size == 0:
            broker.entry("L", OrderSide.LONG, qty=1)
        elif act == "exit" and broker.position_size > 0:
            broker.close("L", tag="X")


class _Alpha(_Plan):
    display_name = "Alpha"


class _Beta(_Plan):
    display_name = "Beta"


def _cap_bar(hour: int, minute: int, price: int) -> tuple[Bar, datetime]:
    when = _CAP_DAY.replace(hour=hour, minute=minute)
    return Bar("TMF00", when, price, price + 10, price - 10, price, 50, 60), when


def _freeze_live_clock(monkeypatch, clock: dict) -> None:
    """LiveRunner stamps trade exit_dt from TPE wall clock. Pin that clock."""
    real = datetime

    class _Frozen(real):
        @classmethod
        def now(cls, tz=None):
            stamp = clock["t"]
            if tz is None:
                return stamp.replace(tzinfo=None)
            if stamp.tzinfo is None:
                return stamp.replace(tzinfo=tz)
            return stamp.astimezone(tz)

    monkeypatch.setattr("src.live.live_runner.datetime", _Frozen)


def _cap_coord(tmp_path: Path, strategies: dict, order: tuple[str, ...]):
    sent = []

    def _exec(intent):
        sent.append(intent)
        return f"536{len(sent):010d}"

    sleeves = {
        sid: LiveRunner(
            strategy=strategies[sid], symbol="TMF00", point_value=PV,
            log_dir=str(tmp_path / "live"), bot_name=sid,
        )
        for sid in order
    }
    specs = [
        SleeveSpec(sid, type(strategies[sid]).__name__,
                   family="pullback_long", execution_mode="real")
        for sid in order
    ]
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=PV, max_net_lots=1,
            max_gross_lots=6, max_same_strategy_lots=2,
            enable_regime_overlay=False,
        ),
        specs=specs,
        sleeves=sleeves,
        state_dir=tmp_path / "portfolio",
        execution_mode="auto",
        net_broker_executor=_exec,
    )
    coord.start_all()
    return coord, sent


def _fill_pending(coord, price: int, when: datetime) -> None:
    pending = coord._pending_order
    assert pending is not None
    assert coord.note_seq_fill(
        pending["seq"], price, qty=abs(int(pending["delta"])),
        now=when, fill_dt=when.strftime("%Y%m%d %H:%M:%S"))


def _write_rights_and_config(tmp_path: Path, day: str) -> dict:
    state = tmp_path / "portfolio"
    rec = start_recorder(str(state))
    assert rec is not None
    try:
        rec.enqueue("rights", {
            "realized_pnl": "874", "fee": "30", "tax": "16",
            "float_pnl": "0", "equity": "100000", "oi_net": 0,
            "read_at": f"{day}T13:50:00+08:00",
        })
        rec.flush(timeout=2.0)
    finally:
        rec.stop()
    config = tmp_path / "portfolio.yaml"
    config.write_text(yaml.safe_dump({
        "portfolio": {
            "symbol": "TMF00", "point_value": 10, "execution_mode": "auto",
            "log_dir": str(tmp_path / "live"),
            "state_dir": str(state),
        },
        "risk": {"max_net_lots": 1},
        "sleeves": [
            {"id": "beta", "strategy": "Beta", "mode": "real"},
            {"id": "alpha", "strategy": "Alpha", "mode": "real"},
        ],
    }), encoding="utf-8")
    return resolve_runtime_paths(str(config))


def test_capped_paper_leg_does_not_null_real_metrics(tmp_path, monkeypatch):
    """#493: a real sleeve can close a capped paper leg beside a real trade.

    ``max_net_lots=1``, two real sleeves. Alpha's first round trip is the
    real fill (920 / 46 / 874). The later shared entry is capped, so alpha
    also closes a paper leg with ``real_lots: 0``. That paper row is not a
    real order and must not mark the day incomplete.
    """
    clock = {"t": _CAP_DAY.replace(hour=9, minute=16)}
    _freeze_live_clock(monkeypatch, clock)
    coord, _sent = _cap_coord(
        tmp_path,
        {
            "beta": _Beta({3: "long", 4: "exit"}),
            "alpha": _Alpha({1: "long", 2: "exit", 3: "long", 4: "exit"}),
        },
        ("beta", "alpha"),
    )
    steps = ((9, 16, _CAP_ENTRY), (9, 46, _CAP_EXIT),
             (10, 16, _CAP_ENTRY), (10, 46, _CAP_EXIT))
    for hour, minute, price in steps:
        bar, when = _cap_bar(hour, minute, price)
        clock["t"] = when
        coord.on_1m_bar(bar, now=when)
        _fill_pending(coord, price, when)
    # note_seq_fill clears the guard after the booking persist; save again
    # so portfolio_state.json matches the confirmed book.
    coord.persist_state(now=when)

    alpha_trades = load_session(coord.sleeves["alpha"]._session_path)["broker"]["trades"]
    assert len(alpha_trades) == 2
    real_trade, paper_trade = alpha_trades
    assert real_trade["source"] == "real" and real_trade["real_lots"] == 1
    assert paper_trade["source"] == "paper" and paper_trade["real_lots"] == 0
    assert not paper_trade.get("entry_order_seq")
    assert classify(paper_trade, PV)["status"] == ""
    assert trade_cost(PV, real_trade["real_entry_price"],
                      real_trade["real_exit_price"], 1) == 46

    runtime = _write_rights_and_config(tmp_path, "2026-12-22")
    written = generate_due(runtime, now=_tpe("2026-12-22 14:00"))
    assert "2026-12-22" in written
    json_path, _fills = scorecard_paths(runtime["log_dir"], "2026-12-22")
    doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
    assert doc["status"] == "complete", doc["incomplete_reasons"]
    alpha = next(row for row in doc["sleeves"] if row["sleeve_id"] == "alpha")
    assert alpha["real"]["gross"] == 920
    assert alpha["real"]["cost"] == 46
    assert alpha["real"]["net"] == 874
    assert alpha["real_quality"]["paper"] == 1
    assert alpha["real_quality"]["real"] == 1
    assert "real_trade_not_real:alpha" not in doc["incomplete_reasons"]


def test_real_order_without_trusted_price_stays_incomplete(tmp_path, monkeypatch):
    """A real-mode trade with an order seq but no trusted real price is incomplete."""
    clock = {"t": _CAP_DAY.replace(hour=9, minute=16)}
    _freeze_live_clock(monkeypatch, clock)
    coord, _sent = _cap_coord(
        tmp_path,
        {"alpha": _Alpha({1: "long", 2: "exit"}),
         "beta": _Beta({})},
        ("beta", "alpha"),
    )
    bar, when = _cap_bar(9, 16, _CAP_ENTRY)
    clock["t"] = when
    coord.on_1m_bar(bar, now=when)
    _fill_pending(coord, _CAP_ENTRY, when)

    bar, when = _cap_bar(9, 46, _CAP_EXIT)
    clock["t"] = when
    coord.on_1m_bar(bar, now=when)
    # Exit order is accepted (seq stamped) but the fill is never confirmed.
    assert coord._pending_order is not None
    trade = load_session(coord.sleeves["alpha"]._session_path)["broker"]["trades"][-1]
    assert trade.get("exit_order_seq")
    assert classify(trade, PV)["status"] != "real"

    runtime = _write_rights_and_config(tmp_path, "2026-12-22")
    generate_due(runtime, now=_tpe("2026-12-22 14:00"))
    json_path, _fills = scorecard_paths(runtime["log_dir"], "2026-12-22")
    doc = json.loads(Path(json_path).read_text(encoding="utf-8"))
    assert doc["status"] == "incomplete"
    assert "real_trade_not_real:alpha" in doc["incomplete_reasons"]
    alpha = next(row for row in doc["sleeves"] if row["sleeve_id"] == "alpha")
    assert alpha["real"]["gross"] is None
