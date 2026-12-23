"""net_orders.jsonl appends flush, fsync, and log write failures (#499)."""

from __future__ import annotations

import os
from pathlib import Path

from src.portfolio.coordinator import NET_ORDERS_FILENAME
from tests.test_portfolio_live_fills import SEQ
from tests.test_portfolio_position_log import (
    _buy_pending,
    _deal,
    _net_order_rows,
    _patch,
)

_LOGGER = "src.portfolio.coordinator"
_MASTER_DEAL_BYTES = (
    b'{"symbol": "TMF00", "current_net_qty": 0, "target_net_qty": 1, '
    b'"delta_qty": 1, "buy_sell": "BUY", "qty": 1, "is_risk_reducing": false, '
    b'"price_hint": 41005, "reason": "bar: regime=transitional; session=DAY", '
    b'"ts": "2026-12-01T09:00:00+08:00", "seq_no": "2315600000099", '
    b'"execution_mode": "auto", "fill_price": 41005, "fill_qty": 1, '
    b'"fill_time": "2026-12-01 09:01:02", "price_source": "deal", '
    b'"realized_net_pnl_twd": 0.0}' + os.linesep.encode("ascii")
)


def _orders_path(tmp_path: Path) -> Path:
    return tmp_path / "portfolio" / NET_ORDERS_FILENAME


def _warnings(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


def test_booking_write_failure_still_books_and_warns(tmp_path, monkeypatch, caplog):
    _patch(monkeypatch)
    coord = _buy_pending(tmp_path)
    status: list[str] = []
    coord.on("on_status", status.append)
    _orders_path(tmp_path).mkdir()

    with caplog.at_level("WARNING", logger=_LOGGER):
        _deal(coord)

    assert coord.current_real_net_qty == 1
    assert coord._pending_order is None
    assert coord.guard.fill_pending is False
    assert coord.guard.halted is False
    warned = _warnings(caplog)
    assert any("net_orders.jsonl not written" in m for m in warned)
    assert any("net_orders.jsonl not written" in m for m in status)


def test_late_fill_write_failure_warns(tmp_path, monkeypatch, caplog):
    _patch(monkeypatch)
    coord = _buy_pending(tmp_path)
    assert coord.reconcile_account_net(1, reply_gen=1) is True
    path = _orders_path(tmp_path)
    path.unlink()
    path.mkdir()
    status: list[str] = []
    coord.on("on_status", status.append)

    with caplog.at_level("WARNING", logger=_LOGGER):
        assert coord.note_late_deal(
            SEQ, 41012, qty=1, fill_dt="20261201 09:01:02") is True

    assert coord._avg_real_entry_price == 41012
    warned = _warnings(caplog)
    assert any("net_orders.jsonl not written" in m for m in warned)
    assert any("net_orders.jsonl not written" in m for m in status)


def test_normal_deal_fsyncs_net_orders_fd(tmp_path, monkeypatch):
    _patch(monkeypatch)
    coord = _buy_pending(tmp_path)
    seen: list[tuple[int, int]] = []
    real_fsync = os.fsync

    def _spy(fd):
        st = os.fstat(fd)
        seen.append((st.st_ino, st.st_dev))
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _spy)
    _deal(coord)

    st = _orders_path(tmp_path).stat()
    assert (st.st_ino, st.st_dev) in seen
    assert coord.current_real_net_qty == 1


def test_fsync_oserror_keeps_line_and_warns(tmp_path, monkeypatch, caplog):
    _patch(monkeypatch)
    coord = _buy_pending(tmp_path)
    path = _orders_path(tmp_path)
    real_fsync = os.fsync
    status: list[str] = []
    coord.on("on_status", status.append)

    def _boom(fd):
        st = os.fstat(fd)
        if path.exists():
            pst = path.stat()
            if (st.st_ino, st.st_dev) == (pst.st_ino, pst.st_dev):
                raise OSError("fsync not supported")
        return real_fsync(fd)

    monkeypatch.setattr(os, "fsync", _boom)
    with caplog.at_level("WARNING", logger=_LOGGER):
        _deal(coord)

    assert coord.current_real_net_qty == 1
    assert coord._pending_order is None
    rows = _net_order_rows(tmp_path)
    assert len(rows) == 1
    assert rows[0]["seq_no"] == SEQ
    assert rows[0]["fill_price"] == 41005
    warned = _warnings(caplog)
    assert any("fsync failed" in m for m in warned)
    assert not any("not written" in m for m in warned)
    assert not any("not written" in m for m in status)


def test_normal_deal_bytes_match_master_with_no_warning(
        tmp_path, monkeypatch, caplog):
    _patch(monkeypatch)
    coord = _buy_pending(tmp_path)
    status: list[str] = []
    coord.on("on_status", status.append)

    with caplog.at_level("WARNING", logger=_LOGGER):
        _deal(coord)

    assert _orders_path(tmp_path).read_bytes() == _MASTER_DEAL_BYTES
    warned = _warnings(caplog)
    assert not any("net_orders.jsonl" in m for m in warned)
    assert not any("net_orders.jsonl" in m for m in status)
    assert coord.current_real_net_qty == 1
