"""Real net bookings append a public position-log line. Nothing reads it back."""

from __future__ import annotations

import json
from datetime import datetime, timedelta, timezone
from pathlib import Path

from scripts.dashboard.position_log_view import position_log
from scripts.run_portfolio import handle_portfolio_new_data
from src.live.fill_poller import FillPoller
from src.live.fill_report import RealFillTracker
from src.live.position_log import _PUBLIC_KEYS
from tests.test_portfolio_live_fills import (
    SEQ,
    _bar,
    _cancel_row,
    _coord,
    _deal_row,
    _two_lot,
)

_FIXED = datetime(2026, 12, 1, 9, 1, 2)
_TPE = timezone(timedelta(hours=8))
_TS = "2026-12-01T09:01:02+08:00"
_PRODUCT = "TMFC6"


def _patch(monkeypatch) -> None:
    import src.live.live_runner as live_runner
    import src.portfolio.coordinator as coordinator

    class _Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            if tz is None:
                return _FIXED
            return _FIXED.replace(tzinfo=tz)

    monkeypatch.setattr(live_runner, "datetime", _Clock)

    def _now_tpe(now=None):
        if now is None:
            return _FIXED.replace(tzinfo=_TPE)
        if now.tzinfo is None:
            return now.replace(tzinfo=_TPE)
        return now

    monkeypatch.setattr(coordinator, "_now_tpe", _now_tpe)
    monkeypatch.setattr(
        "src.market_data.kline_config.resolve_order_symbol",
        lambda _symbol: _PRODUCT,
    )


def _log_path(tmp_path: Path) -> Path:
    return tmp_path / "portfolio" / "position_log.jsonl"


def _records(tmp_path: Path) -> list[dict]:
    return [
        json.loads(line)
        for line in _log_path(tmp_path).read_text(encoding="utf-8").splitlines()
        if line
    ]


def _deal(coord) -> None:
    poller = FillPoller(coord.guard)
    tracker = RealFillTracker()
    poller.start("entry", 0, com_available=True, order_seq=SEQ)
    tracker.register_order(SEQ, "entry", 0, 41005, product="TM0000", side="B")
    handle_portfolio_new_data(coord, tracker, poller, _deal_row(SEQ))


def _buy_pending(tmp_path: Path):
    coord = _coord(tmp_path, lambda _intent: SEQ)
    assert coord.on_1m_bar(_bar()) is not None
    assert coord.current_real_net_qty == 0
    return coord


def _net_order_rows(tmp_path: Path) -> list[dict]:
    path = tmp_path / "portfolio" / "net_orders.jsonl"
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line
    ]


def test_deal_appends_one_public_record(tmp_path, monkeypatch):
    _patch(monkeypatch)
    coord = _buy_pending(tmp_path)
    _deal(coord)

    expected = {
        "ts": _TS,
        "bot_id": "portfolio",
        "account": "",
        "product": _PRODUCT,
        "order_seq": SEQ,
        "side": "BUY",
        "qty": 1,
        "fill_price": 41005,
        "price_source": "deal",
        "action": "ENTRY",
        "net_position_after": None,
        "net_status": "unanswered",
        "bot_position_after": 1,
    }
    raw = _log_path(tmp_path).read_bytes()
    assert raw == (
        json.dumps(expected, ensure_ascii=False, separators=(",", ":")) + "\n"
    ).encode("utf-8")
    rec = json.loads(raw)
    assert tuple(rec) == _PUBLIC_KEYS
    assert "event" not in rec
    assert coord.current_real_net_qty == 1

    view = position_log(str(tmp_path / "portfolio"), "portfolio")
    assert view["bot_position"] == 1
    assert view["count"] == 1
    assert view["mismatch_count"] == 0


def test_two_deals_number_partial_entry_seqs(tmp_path, monkeypatch):
    _patch(monkeypatch)
    coord, poller, tracker = _two_lot(tmp_path, current=0, target=2)
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"))
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000002"))

    recs = _records(tmp_path)
    assert [r["order_seq"] for r in recs] == [SEQ, f"{SEQ}#2"]
    assert [r["bot_position_after"] for r in recs] == [1, 2]
    assert [r["side"] for r in recs] == ["BUY", "BUY"]
    assert [r["action"] for r in recs] == ["ENTRY", "ENTRY"]
    assert coord.current_real_net_qty == 2


def test_exit_partials_are_sells(tmp_path, monkeypatch):
    _patch(monkeypatch)
    coord, poller, tracker = _two_lot(tmp_path, current=2, target=0)
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"))
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000002"))

    recs = _records(tmp_path)
    assert [r["side"] for r in recs] == ["SELL", "SELL"]
    assert [r["action"] for r in recs] == ["EXIT", "EXIT"]
    assert [r["bot_position_after"] for r in recs] == [1, 0]
    assert [r["order_seq"] for r in recs] == [SEQ, f"{SEQ}#2"]
    assert coord.current_real_net_qty == 0


def test_partial_then_ioc_cancel_logs_only_the_fill(tmp_path, monkeypatch):
    _patch(monkeypatch)
    coord, poller, tracker = _two_lot(tmp_path, current=0, target=2)
    handle_portfolio_new_data(
        coord, tracker, poller, _deal_row(SEQ, deal="0000000001"))
    handle_portfolio_new_data(coord, tracker, poller, _cancel_row(SEQ))

    recs = _records(tmp_path)
    assert len(recs) == 1
    assert recs[0]["order_seq"] == SEQ
    assert recs[0]["bot_position_after"] == 1
    assert coord.current_real_net_qty == 1
    assert coord._pending_order is None


def test_oi_confirm_logs_the_hint_as_fill_poller(tmp_path, monkeypatch):
    _patch(monkeypatch)
    coord = _buy_pending(tmp_path)
    assert coord.reconcile_account_net(1, reply_gen=1) is True

    recs = _records(tmp_path)
    assert len(recs) == 1
    assert recs[0]["price_source"] == "fill_poller"
    assert recs[0]["fill_price"] == 41005
    assert recs[0]["qty"] == 1
    assert recs[0]["side"] == "BUY"
    assert recs[0]["action"] == "ENTRY"
    assert recs[0]["bot_position_after"] == 1
    assert coord._pending_order is None


def _booked_despite(coord, tmp_path: Path) -> None:
    _deal(coord)
    assert coord.current_real_net_qty == 1
    assert coord._pending_order is None
    assert coord.guard.halted is False
    rows = _net_order_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["seq_no"] == SEQ
    assert rows[0]["fill_qty"] == 1


def test_log_failures_leave_the_book_and_net_order(tmp_path, monkeypatch):
    _patch(monkeypatch)

    blocked = tmp_path / "blocked"
    coord = _buy_pending(blocked)
    log_path = _log_path(blocked)
    log_path.mkdir()
    _booked_despite(coord, blocked)
    assert log_path.is_dir()

    raised = tmp_path / "raised"
    coord = _buy_pending(raised)

    def _boom(*_args, **_kwargs):
        raise RuntimeError("position log failed")

    coord._append_position_log = _boom
    _booked_despite(coord, raised)
    assert not _log_path(raised).exists()


def test_paper_mode_writes_no_file(tmp_path, monkeypatch):
    _patch(monkeypatch)
    coord = _coord(tmp_path, lambda _intent: SEQ)
    coord.execution_mode = "paper"
    assert coord.on_1m_bar(_bar()) is not None
    assert coord.current_real_net_qty == 1
    assert list(tmp_path.rglob("position_log.jsonl")) == []


def _tree(root: Path) -> dict[str, bytes]:
    return {
        p.relative_to(root).as_posix(): p.read_bytes()
        for p in root.rglob("*")
        if p.is_file()
    }


def test_session_and_state_match_when_the_write_is_patched_out(tmp_path, monkeypatch):
    _patch(monkeypatch)

    def _run(root: Path, *, write: bool) -> dict[str, bytes]:
        coord = _coord(root, lambda _intent: SEQ)
        if not write:
            coord._append_position_log = lambda *_a, **_k: None
        assert coord.on_1m_bar(_bar()) is not None
        _deal(coord)
        assert coord.current_real_net_qty == 1
        return _tree(root)

    written = _run(tmp_path / "with", write=True)
    skipped = _run(tmp_path / "without", write=False)
    assert set(written) - set(skipped) == {"portfolio/position_log.jsonl"}
    assert set(skipped) - set(written) == set()
    sessions = [name for name in written if name.endswith("/session.json")]
    assert sessions == [name for name in skipped if name.endswith("/session.json")]
    assert len(sessions) == 1
    assert written["portfolio/portfolio_state.json"] == skipped["portfolio/portfolio_state.json"]
    assert written[sessions[0]] == skipped[sessions[0]]
    for name, blob in skipped.items():
        assert written[name] == blob
