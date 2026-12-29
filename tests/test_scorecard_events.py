"""Record-only execution events (flywheel Phase 1, issue #535).

The known-bad behaviour: a recorder that raises into OnNewData, writes
from the trading thread, or changes the orders a replay would send.
"""

from __future__ import annotations

import builtins
import json
import logging
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest

from src.backtest.broker import BrokerContext, OrderSide
from src.backtest.strategy import BacktestStrategy
from src.live.fill_poller import FillPoller
from src.live.fill_report import RealFillTracker
from src.live.live_runner import LiveRunner
from src.market_data.models import Bar
from src.portfolio.coordinator import PortfolioCoordinator
from src.portfolio.models import PortfolioRiskConfig, SleeveSpec
from src.scorecard.context import refresh_context
from src.scorecard.events import (
    ExecEventRecorder,
    attach_coordinator,
    deal_identity,
    dedupe_broker_fills,
    parse_broker_fill,
    reset_failure_log_for_tests,
    start_recorder,
)

TZ_TPE = timezone(timedelta(hours=8))
SEQ = "2315600000099"
FOREIGN = "2315600000888"


class _AlwaysLong1m(BacktestStrategy):
    display_name = "AlwaysLong1m"
    kline_type = 0
    kline_minute = 1

    def required_bars(self) -> int:
        return 1

    def on_bar(self, bar, data_store, broker: BrokerContext):
        if broker.position_size == 0:
            broker.entry("Long", OrderSide.LONG, qty=1)


def _deal_row(seq: str, price: str = "41005.000000", *, qty: str = "1",
              deal: str = "0000001133", product: str = "TM2701",
              side_code: str = "BNI10", account: str = "") -> str:
    fields = [""] * 48
    fields[2] = "D"
    fields[3] = "N"
    fields[4] = account
    fields[6] = side_code
    fields[8] = product
    fields[10] = "u2967"
    fields[11] = price
    fields[20] = qty
    fields[23] = "20261201"
    fields[24] = "09:01:02"
    fields[38] = deal
    fields[47] = seq
    return ",".join(fields)


def _read_events(state_dir: Path) -> list[dict]:
    folder = Path(state_dir) / "exec_events"
    if not folder.is_dir():
        return []
    rows = []
    for path in sorted(folder.glob("*.jsonl")):
        for line in path.read_text(encoding="utf-8").splitlines():
            if line.strip():
                rows.append(json.loads(line))
    return rows


def _wait_events(state_dir: Path, pred, timeout: float = 2.0) -> list[dict]:
    deadline = time.monotonic() + timeout
    rows: list[dict] = []
    while time.monotonic() < deadline:
        rows = _read_events(state_dir)
        if pred(rows):
            return rows
        time.sleep(0.02)
    return rows


def _coord(tmp_path, executor, *, mode="auto"):
    runner = LiveRunner(
        strategy=_AlwaysLong1m(),
        symbol="TMF00",
        point_value=10,
        log_dir=str(tmp_path / "live"),
        bot_name="sleeve",
    )
    spec = SleeveSpec(
        "sleeve", "AlwaysLong1m", family="pullback_long", execution_mode="real",
    )
    coord = PortfolioCoordinator(
        risk_config=PortfolioRiskConfig(
            symbol="TMF00", point_value=10, max_net_lots=2,
            enable_regime_overlay=False,
        ),
        specs=[spec],
        sleeves={"sleeve": runner},
        state_dir=tmp_path / "portfolio",
        execution_mode=mode,
        net_broker_executor=executor,
    )
    coord.start_all()
    return coord


def _bar(minute: int = 0) -> Bar:
    return Bar(
        "TMF00", datetime(2026, 12, 1, 9, minute),
        41000, 41010, 40990, 41005, 50, 60,
    )


def test_parse_broker_fill_stores_whitelist_and_raw_side_code():
    raw = _deal_row(SEQ, account="F123456789")
    parsed = parse_broker_fill(raw, "2026-12-01T09:01:02.000+08:00")
    assert parsed is not None
    assert set(parsed) >= {
        "seq", "book_no", "deal_no", "product", "side_code",
        "price", "qty", "deal_ts", "recv_at",
    }
    assert parsed["seq"] == SEQ
    assert parsed["product"] == "TM2701"
    assert parsed["side_code"] == "BNI10"
    assert parsed["price"] == 41005
    assert "F123456789" not in json.dumps(parsed)
    assert raw not in json.dumps(parsed)


def test_own_and_foreign_deal_rows_are_recorded(tmp_path):
    rec = start_recorder(str(tmp_path))
    assert rec is not None
    try:
        rec.enqueue_fill(_deal_row(SEQ, deal="0001"))
        rec.enqueue_fill(_deal_row(FOREIGN, deal="0002", price="41006.000000"))
        rows = _wait_events(tmp_path, lambda r: len(
            [e for e in r if e.get("event") == "broker_fill"]) >= 2)
        fills = [e for e in rows if e.get("event") == "broker_fill"]
        seqs = {e["seq"] for e in fills}
        assert SEQ in seqs and FOREIGN in seqs
    finally:
        rec.stop()


def test_login_replay_counts_once():
    first = parse_broker_fill(_deal_row(SEQ, deal="0000001133"), "t1")
    replay = parse_broker_fill(_deal_row(SEQ, deal="0000001133"), "t2")
    kept = dedupe_broker_fills([first, replay])
    fills = [e for e in kept if e.get("event") == "broker_fill"]
    assert len(fills) == 1
    assert deal_identity(first) == deal_identity(replay)


def test_raising_writer_and_full_queue_never_raise_and_log_once(tmp_path, caplog):
    reset_failure_log_for_tests()
    caplog.set_level(logging.WARNING)

    def boom(_path, _line):
        raise OSError("disk full")

    rec = ExecEventRecorder(str(tmp_path / "raise"), append_fn=boom)
    rec.start()
    try:
        rec.enqueue_fill(_deal_row(SEQ))
        rec.enqueue("signal", {"sleeve": "sleeve"})
        time.sleep(0.3)
        rec.enqueue_fill(_deal_row(FOREIGN, deal="0002"))
        time.sleep(0.3)
    finally:
        rec.stop()
    warnings = [r for r in caplog.records if r.levelno >= logging.WARNING
                and "exec_events" in r.getMessage()]
    assert len(warnings) == 1

    reset_failure_log_for_tests()
    held = threading.Event()
    release = threading.Event()
    written: list[dict] = []

    def block_append(_path, line):
        held.set()
        release.wait(2.0)
        written.append(json.loads(line))

    full = ExecEventRecorder(
        str(tmp_path / "full"), queue_max=1, append_fn=block_append)
    full.start()
    try:
        full.enqueue_fill(_deal_row(SEQ, deal="a"))
        assert held.wait(1.0)
        full.enqueue_fill(_deal_row(SEQ, deal="b"))
        full.enqueue_fill(_deal_row(SEQ, deal="c"))
        release.set()
        deadline = time.monotonic() + 2.0
        while time.monotonic() < deadline and not any(
                e.get("event") == "dropped" for e in written):
            time.sleep(0.02)
        dropped = [e for e in written if e.get("event") == "dropped"]
        assert dropped and dropped[0]["count"] >= 1
    finally:
        release.set()
        full.stop()


def test_producer_enqueue_does_no_file_io(tmp_path, monkeypatch):
    rec = start_recorder(str(tmp_path))
    assert rec is not None
    producer = threading.current_thread()
    opens: list = []
    real_open = builtins.open

    def spy_open(file, *args, **kwargs):
        if threading.current_thread() is producer:
            opens.append(file)
        return real_open(file, *args, **kwargs)

    monkeypatch.setattr(builtins, "open", spy_open)
    try:
        rec.enqueue_fill(_deal_row(SEQ))
        rec.enqueue("send", {"seq": SEQ})
        rec.set_quote({"last": 1, "bid": 1, "ask": 2, "quote_ts": "", "tick_symbol": "TX00"})
    finally:
        rec.stop()
    assert opens == []


def test_output_contains_no_account_or_login_identifiers(tmp_path):
    rec = start_recorder(str(tmp_path))
    assert rec is not None
    account = "F123456789"
    login = "A123456789"
    try:
        rec.enqueue_fill(_deal_row(SEQ, account=account))
        rec.enqueue("reject", {
            "reason": f"account {account} login {login}",
            "seq": SEQ,
        })
        rec.enqueue("rights", {
            "realized_pnl": "10",
            "fee": "15",
            "tax": "2",
            "float_pnl": "0",
            "equity": "100000",
            "oi_net": 0,
        })
        rows = _wait_events(tmp_path, lambda r: len(r) >= 3)
        blob = json.dumps(rows)
        assert account not in blob
        assert login not in blob
        assert "F123456789" not in blob
    finally:
        rec.stop()


def test_context_from_cache_does_not_touch_overlay_or_ledger(tmp_path):
    vote = tmp_path / "regime_vote.json"
    signal = tmp_path / "signal.json"
    events = tmp_path / "events.json"
    (tmp_path / "regime_vote_w2.json").write_text("{not json", encoding="utf-8")
    signal.write_text("{bad", encoding="utf-8")
    events.write_text("{bad", encoding="utf-8")
    paths = {
        "news_regime_vote_path": str(vote),
        "news_signal_path": str(signal),
        "news_events_path": str(events),
    }
    snap = refresh_context(paths, overlay={"regime": "transitional"})
    assert snap["status"] == "error"

    calls = []
    coord = _coord(tmp_path, lambda intent: calls.append(intent) or "SEQ1")
    overlay_before = coord.overlay.to_dict()
    ledger_path = Path(coord.state_dir) / "portfolio_signal_ledger.json"
    ledger_before = ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else None
    rec = start_recorder(str(tmp_path / "ctx"), context_paths=paths)
    attach_coordinator(coord, rec)
    try:
        rec.request_context_refresh()
        rec.enqueue("signal", {"sleeve": "sleeve", "action": "ENTRY"})
        rows = _wait_events(tmp_path / "ctx", lambda r: any(
            e.get("event") == "signal" for e in r))
        signal_ev = [e for e in rows if e.get("event") == "signal"][-1]
        assert signal_ev["context"]["status"] in ("error", "unconfigured", "none", "ok")
        assert coord.overlay.to_dict() == overlay_before
        ledger_after = ledger_path.read_text(encoding="utf-8") if ledger_path.exists() else None
        assert ledger_after == ledger_before
        assert coord._signal_ledger is None
    finally:
        rec.stop()
        coord.stop_all(keep_position=True)


def test_replay_session_identical_with_recording_on_and_off(tmp_path):
    def run(record: bool, folder: Path):
        calls = []

        def executor(intent):
            calls.append((intent.buy_sell, intent.qty, intent.current_net_qty,
                          intent.target_net_qty))
            return f"SEQ{len(calls)}"

        coord = _coord(folder, executor)
        rec = None
        if record:
            rec = start_recorder(str(folder / "portfolio"))
            attach_coordinator(coord, rec)
        try:
            for minute in range(3):
                coord.on_1m_bar(_bar(minute), now=_bar(minute).dt)
            guard = {
                "halted": coord.guard.halted,
                "paused": coord.guard.paused,
                "fill_pending": coord.guard.fill_pending,
                "net": coord.current_real_net_qty,
            }
            net_path = Path(coord.state_dir) / "net_orders.jsonl"
            net = net_path.read_text(encoding="utf-8") if net_path.exists() else ""
            return calls, guard, net
        finally:
            if rec is not None:
                rec.stop()
            coord.stop_all(keep_position=True)

    off = run(False, tmp_path / "off")
    on = run(True, tmp_path / "on")
    assert on[0] == off[0]
    assert on[1] == off[1]
    assert on[2] == off[2]


def test_handler_exception_still_propagates_and_fill_is_recorded(tmp_path, monkeypatch):
    """The real nested ``_on_new_data`` must still raise, and still record."""
    import scripts.run_portfolio as rp

    captured: dict = {}
    raised = {"ok": False}

    def boom(*_a, **_k):
        raise RuntimeError("handler boom")

    monkeypatch.setattr(rp, "handle_portfolio_new_data", boom)

    def _after_boot_mainloop(self, n=0):
        app = captured.get("app")
        raw = _deal_row(SEQ, deal="exc1")
        try:
            app._on_new_data(raw)
        except RuntimeError as exc:
            raised["ok"] = "handler boom" in str(exc)
        return None

    raw = _deal_row(SEQ, deal="queued")
    state = _boot_live_with_queued_deal(
        tmp_path, monkeypatch, raw,
        mainloop=_after_boot_mainloop, captured=captured)
    assert raised["ok"]
    rows = _wait_events(state, lambda r: any(
        e.get("event") == "broker_fill" and e.get("deal_no") == "exc1" for e in r),
        timeout=3.0)
    assert any(e.get("seq") == SEQ for e in rows if e.get("event") == "broker_fill")


def test_source_on_new_data_keeps_body_and_records_in_finally():
    text = Path("scripts/run_portfolio.py").read_text(encoding="utf-8")
    over = text[text.find("def _on_new_data(self, raw: str)"):]
    over = over[:over.find("def _process_ui_queue")]
    assert "try:" in over and "finally:" in over
    assert over.find("return super()._on_new_data(raw)") < over.find(
        "log_portfolio_new_data(raw, self._futures_account)") < over.find(
        "handle_portfolio_new_data(")
    assert "enqueue_fill" in over
    assert over.find("finally:") < over.find("enqueue_fill")


def test_reject_copies_legs_before_unwind(tmp_path):
    from scripts.run_portfolio import bind_portfolio_rejection
    from src.live.fill_report import TrackedRejection

    calls = []
    coord = _coord(tmp_path, lambda intent: calls.append(intent) or SEQ)
    rec = start_recorder(str(tmp_path / "portfolio"))
    attach_coordinator(coord, rec)
    coord.on_1m_bar(_bar(0), now=_bar(0).dt)
    coord.on_1m_bar(_bar(1), now=_bar(1).dt)
    assert coord._pending_order is not None
    tracker = RealFillTracker()
    poller = FillPoller(coord.guard)
    bind_portfolio_rejection(coord, tracker, poller)
    tracker.register_order(SEQ, "entry", 0, 41005, qty=1)
    try:
        tracker._on_order_rejected(TrackedRejection(
            seq_no=SEQ, action_type="entry", row_type="C", order_err="N",
            bar_index=0, sim_price=41005,
        ))
        rows = _wait_events(tmp_path / "portfolio", lambda r: any(
            e.get("event") == "reject" for e in r))
        reject = [e for e in rows if e.get("event") == "reject"][-1]
        assert reject["seq"] == SEQ
        assert isinstance(reject["legs"], list)
    finally:
        rec.stop()
        coord.stop_all(keep_position=True)


def _boot_live_with_queued_deal_custom_mainloop(
        tmp_path, monkeypatch, deal_raw, mainloop, captured):
    state = _boot_live_with_queued_deal(
        tmp_path, monkeypatch, deal_raw, mainloop=mainloop, captured=captured)
    return state


def _boot_live_with_queued_deal(tmp_path, monkeypatch, deal_raw: str,
                               mainloop=None, captured=None):
    import queue as queue_mod

    import run_backtest as rb
    import scripts.run_portfolio as rp
    import src.live.headless_app as ha
    from tests.test_portfolio_live_fills import (
        _ComLib,
        _no_signals,
        install_headless_tk,
    )

    _no_signals(monkeypatch)
    monkeypatch.setattr(rb, "_log", lambda msg: None)
    monkeypatch.setattr(rb, "_safe_log", lambda msg: None)
    monkeypatch.setattr(rb, "_log_debug", lambda msg: None)
    monkeypatch.setattr(rb, "_discord", None)
    monkeypatch.setattr(rb, "_load_settings", lambda: {
        "user_id": "U1",
        "password": "secret",
        "discord_bot_token": "token",
        "discord_channel_id": "1",
        "news_regime_vote_path": "",
        "news_signal_path": "",
        "news_events_path": "",
    })
    monkeypatch.setenv("TAI_USER_ID", "U1")
    monkeypatch.setenv("TAI_PASSWORD", "secret")

    def _init_com() -> None:
        rb._com_available = True
        rb._com_released = False
        rb.skC = _ComLib()
        rb.skQ = _ComLib(SKQuoteLib_IsConnected=1)
        rb.skR = _ComLib()
        rb.skO = _ComLib()

    monkeypatch.setattr(rb, "_init_com", _init_com)
    monkeypatch.setattr(rb, "register_com_events", lambda: None)
    install_headless_tk(monkeypatch)
    if mainloop is not None:
        import tkinter as tk
        tk.Tk.mainloop = mainloop
    if captured is not None:
        real_boot = ha._boot

        def _boot(policy, need_com, app_cls=None):
            app, code = real_boot(policy, need_com, app_cls=app_cls)
            captured["app"] = app
            return app, code

        monkeypatch.setattr(ha, "_boot", _boot)

    while True:
        try:
            rb._ui_queue.get_nowait()
        except queue_mod.Empty:
            break
    rb._ui_queue.put(("conn", "ready"))
    rb._ui_queue.put(("account", "TF,0001,,123456"))
    rb._ui_queue.put(("new_data", deal_raw))

    cfg = tmp_path / "portfolio.yaml"
    cfg.write_text(
        "portfolio:\n"
        "  symbol: TMF00\n"
        f"  log_dir: \"{(tmp_path / 'live').as_posix()}\"\n"
        f"  state_dir: \"{(tmp_path / 'state').as_posix()}\"\n"
        "sleeves:\n"
        "  - id: s1\n"
        "    strategy: M1SmaCrossStrategy\n"
        "    mode: real\n",
        encoding="utf-8",
    )
    saved = (
        rb._com_available, rb._com_released, rb.skC, rb.skQ, rb.skR, rb.skO, rb._discord,
    )
    try:
        rp._run_live_single_skcom(cfg, "paper", login_timeout_s=8)
    finally:
        (
            rb._com_available, rb._com_released, rb.skC, rb.skQ, rb.skR, rb.skO, rb._discord,
        ) = saved
    return tmp_path / "state"


def test_rows_drained_during_construction_are_recorded(tmp_path, monkeypatch):
    raw = _deal_row(SEQ, deal="drain1", account="F123456789")
    state = _boot_live_with_queued_deal(tmp_path, monkeypatch, raw)
    rows = _wait_events(state, lambda r: any(
        e.get("event") == "broker_fill" and e.get("seq") == SEQ for e in r), timeout=3.0)
    fills = [e for e in rows if e.get("event") == "broker_fill"]
    assert fills, rows
    assert fills[0]["seq"] == SEQ
    assert fills[0]["product"] == "TM2701"
    blob = json.dumps(rows)
    assert "F123456789" not in blob
    assert raw not in blob
