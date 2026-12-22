"""Dashboard reader, API, and page rendering for futures account balance."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import threading
import urllib.request
from datetime import datetime, timedelta, timezone

import pytest

from scripts.dashboard import account_balance, server
from src.live.account_balance import STALE_AFTER_S, persist_from_rights
from src.live.account_monitor import parse_future_rights

TPE = timezone(timedelta(hours=8))
NOW = datetime(2026, 12, 22, 11, 0, tzinfo=TPE)
FAKE_ACCOUNT = "F1111111112222"
FAKE_LOGIN = "A123456789"
FAKE_BRANCH = "F9999"


def _rights_raw():
    fields = ["0"] * 35
    fields[6] = "512000"
    fields[31] = "308000"
    return ",".join(fields + [FAKE_LOGIN, FAKE_ACCOUNT, FAKE_BRANCH])


def _write(base, *, equity=512000, available=308000, when=NOW, extra=None):
    os.makedirs(base, exist_ok=True)
    path = account_balance.snapshot_path(str(base))
    payload = {"equity": equity, "available": available,
               "updated_at": when.isoformat()}
    if extra:
        payload.update(extra)
    with open(path, "w", encoding="utf-8") as handle:
        json.dump(payload, handle)
    return path


def _get_json(url):
    with urllib.request.urlopen(url, timeout=10) as resp:
        assert resp.status == 200
        return json.loads(resp.read())


@pytest.fixture
def account_server(tmp_path, monkeypatch):
    live = tmp_path / "data" / "live"
    live.mkdir(parents=True)
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(live))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server, "now_tpe", lambda: NOW)
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", live
    srv.shutdown()
    srv.server_close()


def test_reader_fresh(tmp_path):
    live = tmp_path / "live"
    _write(live, when=NOW - timedelta(seconds=30))
    got = account_balance.read_account_balance(NOW, str(live))
    assert got == {
        "status": "fresh", "equity": 512000, "available": 308000,
        "updated_at": (NOW - timedelta(seconds=30)).isoformat(),
    }


def test_reader_stale_keeps_last_values(tmp_path):
    live = tmp_path / "live"
    when = NOW - timedelta(seconds=STALE_AFTER_S + 1)
    _write(live, when=when)
    got = account_balance.read_account_balance(NOW, str(live))
    assert got["status"] == "stale"
    assert got["equity"] == 512000 and got["available"] == 308000
    assert got["updated_at"] == when.isoformat()
    assert set(got) == {"status", "equity", "available", "updated_at"}


def test_reader_missing_corrupt_and_non_numeric_are_unavailable(tmp_path):
    live = tmp_path / "live"
    live.mkdir()
    assert account_balance.read_account_balance(NOW, str(live)) == {
        "status": "unavailable"}

    path = account_balance.snapshot_path(str(live))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("{not json")
    assert account_balance.read_account_balance(NOW, str(live)) == {
        "status": "unavailable"}

    cases = [
        {"equity": 1, "available": 2},
        {"equity": 1, "updated_at": NOW.isoformat()},
        {"available": 2, "updated_at": NOW.isoformat()},
        {"equity": "abc", "available": 2, "updated_at": NOW.isoformat()},
        {"equity": 1, "available": "NaN", "updated_at": NOW.isoformat()},
        {"equity": None, "available": 2, "updated_at": NOW.isoformat()},
        {"equity": "null", "available": 2, "updated_at": NOW.isoformat()},
        {"equity": 1, "available": 2, "updated_at": "2026-12-22 11:00:00"},
        {"equity": 1, "available": 2, "updated_at": None},
    ]
    for payload in cases:
        with open(path, "w", encoding="utf-8") as handle:
            json.dump(payload, handle)
        got = account_balance.read_account_balance(NOW, str(live))
        assert got == {"status": "unavailable"}
        dumped = json.dumps(got)
        for token in ("null", "None", "NaN"):
            assert token not in dumped


def test_api_fresh_stale_missing_and_no_extra_fields(account_server):
    url, live = account_server
    assert _get_json(url + "/api/account") == {"status": "unavailable"}

    persist_from_rights(parse_future_rights(_rights_raw()),
                        path=account_balance.snapshot_path(str(live)), now=NOW)
    fresh = _get_json(url + "/api/account")
    assert set(fresh) == {"status", "equity", "available", "updated_at"}
    assert fresh["status"] == "fresh"
    assert fresh["equity"] == 512000 and fresh["available"] == 308000

    old = NOW - timedelta(seconds=STALE_AFTER_S + 5)
    persist_from_rights({"equity": 400000, "available": 200000},
                        path=account_balance.snapshot_path(str(live)), now=old)
    stale = _get_json(url + "/api/account")
    assert set(stale) == {"status", "equity", "available", "updated_at"}
    assert stale["status"] == "stale"
    assert stale["equity"] == 400000

    path = account_balance.snapshot_path(str(live))
    with open(path, "w", encoding="utf-8") as handle:
        handle.write("[]")
    assert _get_json(url + "/api/account") == {"status": "unavailable"}


def test_api_and_file_never_carry_synthetic_account_ids(account_server):
    url, live = account_server
    raw = _rights_raw()
    parsed = parse_future_rights(raw)
    parsed = dict(parsed)
    parsed["account"] = FAKE_ACCOUNT
    persist_from_rights(parsed, path=account_balance.snapshot_path(str(live)),
                        now=NOW)
    text = open(account_balance.snapshot_path(str(live)), encoding="utf-8").read()
    body = json.dumps(_get_json(url + "/api/account"))
    for secret in (FAKE_ACCOUNT, FAKE_LOGIN, FAKE_BRANCH, raw):
        assert secret not in text
        assert secret not in body


def test_page_places_balance_beside_the_book_and_polls_account():
    html = open(os.path.join(os.path.dirname(server.__file__), "static",
                             "index.html"), encoding="utf-8").read()
    assert 'id="acct-box"' in html
    assert html.index('id="acct-box"') < html.index('id="rb-box"')
    assert 'data-i18n="acct.title"' in html
    refresh = html[html.index("async refreshFleet()"):html.index("renderHeader() {")]
    assert '"/api/account"' in refresh
    assert "this.renderBalance()" in refresh
    assert 'getJson("/api/account").catch(' in refresh
    render = html[html.index("renderBalance() {"):html.index("renderBook() {")]
    assert "accountBalanceState(" in render
    assert "acct.unavailable" in render and "acct.stale" in render
    assert "setInterval(() => this.renderBalance(), 1000)" in html
    from tests.test_dashboard_i18n import i18n_tables
    zh, en = i18n_tables(html)
    for key in ("acct.title", "acct.equity", "acct.available", "acct.updated",
                "acct.stale", "acct.unavailable"):
        assert key in zh and key in en
    assert zh["acct.equity"] == "權益數"
    assert zh["acct.available"] == "可用餘額"


def _page_balance_state(payload, now_ms):
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page balance state")
    html = open(os.path.join(os.path.dirname(server.__file__), "static",
                             "index.html"), encoding="utf-8").read()
    stale = re.search(r"const ACCT_STALE_S = (\d+);", html)
    body = re.search(
        r"function accountBalanceState\(payload, nowMs\) \{([\s\S]*?)\n\}", html)
    assert stale and body, "accountBalanceState() not found in index.html"
    prog = (
        f"const ACCT_STALE_S = {stale.group(1)};\n"
        f"function accountBalanceState(payload, nowMs) {{{body.group(1)}\n}}\n"
        "const [payload, nowMs] = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
        "console.log(JSON.stringify(accountBalanceState(payload, nowMs)));\n"
    )
    run = subprocess.run([node, "-e", prog],
                         input=json.dumps([payload, now_ms]),
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_page_state_fresh_stale_unavailable_and_never_nan():
    now_ms = int(NOW.timestamp() * 1000)
    fresh = {"status": "fresh", "equity": 512000, "available": 308000,
             "updated_at": NOW.isoformat()}
    got = _page_balance_state(fresh, now_ms)
    assert got["status"] == "fresh"
    assert got["equity"] == 512000 and got["available"] == 308000

    old = NOW - timedelta(seconds=STALE_AFTER_S + 1)
    stale = {"status": "fresh", "equity": 512000, "available": 308000,
             "updated_at": old.isoformat()}
    got = _page_balance_state(stale, now_ms)
    assert got["status"] == "stale"
    assert got["equity"] == 512000

    for payload in (
        None,
        {"status": "unavailable"},
        {"status": "fresh", "equity": None, "available": 1,
         "updated_at": NOW.isoformat()},
        {"status": "fresh", "equity": "NaN", "available": 1,
         "updated_at": NOW.isoformat()},
        {"status": "fresh", "equity": 1, "available": "null",
         "updated_at": NOW.isoformat()},
        {"status": "fresh", "equity": 1, "available": 2, "updated_at": "nope"},
    ):
        got = _page_balance_state(payload, now_ms)
        assert got == {"status": "unavailable"}
        dumped = json.dumps(got)
        for token in ("null", "None", "NaN"):
            assert token not in dumped
