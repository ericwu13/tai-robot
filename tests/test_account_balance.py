"""Writer for the dashboard futures-balance snapshot."""

from __future__ import annotations

import json
import os
from datetime import datetime, timedelta, timezone

from src.live.account_balance import (
    SNAPSHOT_NAME, finite_number, live_base_dir, persist_from_rights,
    snapshot_path, snapshot_values,
)
from src.live.account_monitor import parse_future_rights
from src.paths import project_root

TPE = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 22, 11, 0, tzinfo=TPE)
FAKE_ACCOUNT = "F1111111112222"
FAKE_LOGIN = "A123456789"
FAKE_BRANCH = "F9999"


def _rights(**overrides):
    fields = ["0"] * 35
    mapping = {
        "balance": 0, "float_pnl": 1, "realized_cost": 2, "tax": 3,
        "equity": 6, "available": 31,
    }
    values = {"equity": "512000", "available": "308000", **overrides}
    for key, idx in mapping.items():
        if key in values:
            fields[idx] = str(values[key])
    # Trailing synthetic IDs sit past the parsed fields, as on a real reply.
    return ",".join(fields + [FAKE_LOGIN, FAKE_ACCOUNT, FAKE_BRANCH])


def _read(path):
    with open(path, encoding="utf-8") as handle:
        return json.load(handle)


def test_valid_reply_writes_only_equity_available_and_updated_at(tmp_path):
    path = tmp_path / SNAPSHOT_NAME
    parsed = parse_future_rights(_rights())
    assert persist_from_rights(parsed, path=str(path), now=NOW) is True
    got = _read(path)
    assert set(got) == {"equity", "available", "updated_at"}
    assert got["equity"] == 512000
    assert got["available"] == 308000
    assert got["updated_at"] == NOW.isoformat()
    stamp = datetime.fromisoformat(got["updated_at"])
    assert stamp.tzinfo is not None


def test_zero_is_a_valid_balance(tmp_path):
    path = tmp_path / SNAPSHOT_NAME
    parsed = parse_future_rights(_rights(equity="0", available="0"))
    assert persist_from_rights(parsed, path=str(path), now=NOW) is True
    got = _read(path)
    assert got["equity"] == 0 and got["available"] == 0


def test_invalid_reply_does_not_overwrite_or_advance_updated_at(tmp_path):
    path = tmp_path / SNAPSHOT_NAME
    assert persist_from_rights(
        parse_future_rights(_rights()), path=str(path), now=NOW) is True
    before = path.read_text(encoding="utf-8")
    later = NOW + timedelta(minutes=5)
    invalids = [
        None,
        parse_future_rights("##,end"),
        parse_future_rights("970" + ",0" * 34),
        parse_future_rights(""),
        {"equity": "", "available": "308000"},
        {"equity": "512000", "available": ""},
        {"equity": "abc", "available": "308000"},
        {"equity": "NaN", "available": "308000"},
        {"equity": "null", "available": "308000"},
        {"equity": "None", "available": "308000"},
        {"equity": "512000", "available": "nan"},
        {"equity": float("nan"), "available": 1},
        {"equity": True, "available": 1},
    ]
    for parsed in invalids:
        assert persist_from_rights(parsed, path=str(path), now=later) is False
        assert path.read_text(encoding="utf-8") == before


def test_write_failure_is_swallowed(tmp_path, monkeypatch):
    path = tmp_path / SNAPSHOT_NAME
    persist_from_rights(parse_future_rights(_rights()), path=str(path), now=NOW)
    before = path.read_text(encoding="utf-8")

    def boom(*_a, **_k):
        raise OSError("disk full")

    monkeypatch.setattr("src.live.account_balance.atomic_write_json", boom)
    assert persist_from_rights(
        {"equity": "1", "available": "2"}, path=str(path),
        now=NOW + timedelta(minutes=1)) is False
    assert path.read_text(encoding="utf-8") == before


def test_writer_path_matches_dashboard_live_base(monkeypatch):
    monkeypatch.delenv("TAI_ACCOUNT_BALANCE", raising=False)
    from scripts.dashboard.account_balance import snapshot_path as dash_path
    from scripts.monitor.common import default_base_dir

    live = os.path.join(project_root(), "data", "live")
    assert os.path.abspath(live_base_dir()) == os.path.abspath(live)
    assert os.path.abspath(default_base_dir()) == os.path.abspath(live)
    assert os.path.abspath(snapshot_path()) == os.path.abspath(dash_path(live_base_dir()))
    assert os.path.basename(snapshot_path()) == SNAPSHOT_NAME


def test_roundtrip_uses_the_real_path_functions(tmp_path, monkeypatch):
    monkeypatch.delenv("TAI_ACCOUNT_BALANCE", raising=False)
    install = tmp_path / "install"
    monkeypatch.setattr("src.live.account_balance.project_root", lambda: str(install))
    from scripts.dashboard.account_balance import read_account_balance

    parsed = parse_future_rights(_rights())
    assert persist_from_rights(parsed, now=NOW) is True
    got = read_account_balance(NOW, live_base_dir())
    assert got["status"] == "fresh"
    assert got["equity"] == 512000
    assert got["available"] == 308000
    written = snapshot_path()
    assert os.path.isfile(written)
    text = open(written, encoding="utf-8").read()
    for secret in (FAKE_ACCOUNT, FAKE_LOGIN, FAKE_BRANCH):
        assert secret not in text
        assert secret not in json.dumps(got)


def test_parsed_extra_fields_never_reach_the_file(tmp_path):
    path = tmp_path / SNAPSHOT_NAME
    parsed = parse_future_rights(_rights())
    parsed = dict(parsed)
    parsed["account"] = FAKE_ACCOUNT
    parsed["login"] = FAKE_LOGIN
    parsed["branch"] = FAKE_BRANCH
    parsed["raw"] = _rights()
    assert persist_from_rights(parsed, path=str(path), now=NOW) is True
    text = path.read_text(encoding="utf-8")
    for secret in (FAKE_ACCOUNT, FAKE_LOGIN, FAKE_BRANCH, "raw"):
        assert secret not in text


def test_finite_number_rejects_sentinels_and_keeps_zero():
    assert finite_number(0) == 0
    assert finite_number("0") == 0
    assert finite_number("-12.5") == -12.5
    for bad in (None, "", "  ", "null", "None", "NaN", "nan", "--",
                float("nan"), float("inf"), True, False, "abc"):
        assert finite_number(bad) is None
    assert snapshot_values({"equity": "1", "available": "2"}) == (1, 2)
    assert snapshot_values({"equity": "1"}) is None


def test_ui_handler_persists_after_hold_release_and_swallows_write_errors(
        tmp_path, monkeypatch):
    """The future_rights handler writes only after the existing hold path."""
    import queue
    from types import SimpleNamespace

    import run_backtest as rb
    from src.live.account_monitor import AccountMonitor

    order = []
    path = tmp_path / "from_handler.json"
    monkeypatch.setenv("TAI_ACCOUNT_BALANCE", str(path))

    app = rb.BacktestApp.__new__(rb.BacktestApp)
    app._account_monitor = AccountMonitor()
    app._equity_refresh_owed = True
    app._equity_refresh_held_alerted = True
    app._equity_refresh_retry_at = "pending"
    app._trading_mode = "paper"
    blank = SimpleNamespace(set=lambda _value: None)
    for name in (
        "real_equity_var", "real_available_var", "real_pnl_var",
        "real_realized_var", "real_fees_var", "real_net_var",
        "real_loss_limit_var", "real_maint_var", "real_pos_var",
    ):
        setattr(app, name, blank)
    app._update_real_account_display = lambda: order.append("display") or True
    app._release_equity_entry_hold = lambda: order.append("release")
    app._apply_link_gate = lambda: order.append("gate")

    real_persist = persist_from_rights

    def tracking_persist(parsed, **kwargs):
        order.append("persist")
        return real_persist(parsed, **kwargs)

    monkeypatch.setattr(rb, "_persist_account_balance", tracking_persist)
    while True:
        try:
            rb._ui_queue.get_nowait()
        except queue.Empty:
            break
    rb._ui_queue.put_nowait(("future_rights", _rights()))
    app._process_ui_queue()
    assert order == ["display", "release", "gate", "persist"]
    got = _read(path)
    assert got["equity"] == 512000 and got["available"] == 308000
    before = path.read_text(encoding="utf-8")

    def boom(_parsed, **_kwargs):
        order.append("persist-fail")
        raise RuntimeError("write exploded")

    monkeypatch.setattr(rb, "_persist_account_balance", boom)
    rb._ui_queue.put_nowait(("future_rights", _rights(equity="1", available="2")))
    app._process_ui_queue()
    assert "persist-fail" in order
    assert path.read_text(encoding="utf-8") == before

    monkeypatch.setattr(rb, "_persist_account_balance", tracking_persist)
    rb._ui_queue.put_nowait(("future_rights", "##,end"))
    app._process_ui_queue()
    assert path.read_text(encoding="utf-8") == before


def test_two_writers_leave_valid_json(tmp_path):
    path = str(tmp_path / SNAPSHOT_NAME)
    persist_from_rights({"equity": 10, "available": 4}, path=path, now=NOW)
    persist_from_rights({"equity": 11, "available": 5}, path=path,
                        now=NOW + timedelta(seconds=30))
    got = _read(path)
    assert got["equity"] == 11 and got["available"] == 5
    leftovers = [n for n in os.listdir(tmp_path) if n.endswith(".tmp")]
    assert leftovers == []
