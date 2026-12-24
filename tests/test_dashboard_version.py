"""Dashboard running version (issue #469).

The page header shows the dashboard process version, commit and start
time, plus the live portfolio's version when ``portfolio_state.json``
carries it. Git runs at process startup only, never on an HTTP poll.
"""
from __future__ import annotations

import json
import os
import shutil
import subprocess
import tempfile
import threading
import urllib.request
from datetime import datetime
from pathlib import Path

import pytest

from scripts.dashboard import real_book, server, snapshot
from scripts.monitor.common import TZ_TPE
from tests.test_dashboard import make_bot
from tests.test_dashboard_i18n import i18n_tables, page_html
from tests.test_dashboard_real_book import _book
from tests.test_portfolio_coordinator import _fresh_coord
from version import APP_VERSION

NOW = datetime(2026, 12, 9, 14, 0, tzinfo=TZ_TPE)


@pytest.fixture
def live_server(tmp_path, monkeypatch):
    make_bot(tmp_path)
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(tmp_path))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.status, r.headers.get("Content-Type"), r.read()


def test_api_fleet_includes_dashboard_runtime_without_calling_git(
        live_server, monkeypatch):
    from src.runtime_info import process_runtime_info

    info = process_runtime_info()
    git_calls = []

    def wrapped(cmd, *args, **kwargs):
        token = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else cmd
        if token == "git" or (isinstance(token, str) and token.endswith("git")):
            git_calls.append(cmd)
            raise AssertionError("git must not run on an HTTP request")
        return subprocess.run(cmd, *args, **kwargs)

    monkeypatch.setattr(subprocess, "run", wrapped)
    monkeypatch.setattr("src.runtime_info.subprocess.run", wrapped)

    status, ctype, body = _get(live_server + "/api/fleet")
    assert status == 200 and ctype.startswith("application/json")
    fleet = json.loads(body)
    dash = fleet["dashboard"]
    assert dash["version"] == APP_VERSION == info.version
    assert dash["commit"] == info.commit
    assert dash["started_at"] == info.started_at
    assert git_calls == []
    parsed = datetime.fromisoformat(dash["started_at"])
    assert parsed.tzinfo is not None
    # A second poll still does not shell out.
    fleet2 = json.loads(_get(live_server + "/api/fleet")[2])
    assert fleet2["dashboard"] == dash
    assert git_calls == []


def test_persist_state_writes_startup_runtime_and_does_not_call_git(
        tmp_path, monkeypatch):
    git_calls = []

    def wrapped(cmd, *args, **kwargs):
        token = cmd[0] if isinstance(cmd, (list, tuple)) and cmd else cmd
        if token == "git" or (isinstance(token, str) and str(token).endswith("git")):
            git_calls.append(cmd)
            raise AssertionError("persist_state must not shell out to git")
        return subprocess.run(cmd, *args, **kwargs)

    coord, _runner = _fresh_coord(tmp_path, bot_name="ver")
    monkeypatch.setattr(subprocess, "run", wrapped)
    monkeypatch.setattr("src.runtime_info.subprocess.run", wrapped)
    coord.persist_state(now=datetime(2026, 12, 22, 16, 0))
    raw = json.loads(
        (Path(coord.state_dir) / "portfolio_state.json").read_text(encoding="utf-8"))
    assert raw["app_version"] == APP_VERSION
    assert isinstance(raw["git_commit"], str)
    assert raw["started_at"]
    parsed = datetime.fromisoformat(raw["started_at"])
    assert parsed.tzinfo is not None
    assert git_calls == []
    # Same process: a later persist keeps the startup stamp.
    started = raw["started_at"]
    coord.persist_state(now=datetime(2026, 12, 22, 16, 5))
    raw2 = json.loads(
        (Path(coord.state_dir) / "portfolio_state.json").read_text(encoding="utf-8"))
    assert raw2["started_at"] == started
    assert raw2["app_version"] == APP_VERSION
    assert git_calls == []


def test_account_forwards_runtime_fields_and_older_state_is_clean(tmp_path):
    live, _ = _book(tmp_path, state_extra={
        "app_version": "2.19.42",
        "git_commit": "8146d3a",
        "started_at": "2026-12-22T14:28:00+08:00",
    })
    got = real_book.real_book(NOW, str(live))
    assert got["available"] is True
    assert got["app_version"] == "2.19.42"
    assert got["git_commit"] == "8146d3a"
    assert got["started_at"] == "2026-12-22T14:28:00+08:00"

    older = tmp_path / "older"
    live2, _ = _book(older)  # fixture state has no version keys
    got2 = real_book.real_book(NOW, str(live2))
    assert got2["available"] is True
    assert got2["app_version"] == ""
    assert got2["git_commit"] == ""
    assert got2["started_at"] == ""
    # Existing account fields stay intact.
    assert got2["symbol"] == "TMF00"
    assert got2["net_qty"] == 0


def test_account_sanitizes_runtime_text(tmp_path):
    live, _ = _book(tmp_path, state_extra={
        "app_version": "2.19.42<script>",
        "git_commit": "8146d3a",
        "started_at": "2026-12-22T14:28:00+08:00",
    })
    got = real_book._account(
        json.loads((tmp_path / "data" / "portfolio_state" / "portfolio_state.json")
                   .read_text(encoding="utf-8")),
        NOW)
    # Forwarded strings stay strings; the page uses textContent.
    assert isinstance(got["app_version"], str)
    assert got["git_commit"] == "8146d3a"
    assert got["app_version"] == snapshot.redact_line("2.19.42<script>")[:200]
    assert got["started_at"] == "2026-12-22T14:28:00+08:00"


def _node(prog: str) -> dict:
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page header renderer")
    fd, name = tempfile.mkstemp(suffix=".js")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(prog)
        run = subprocess.run([node, name], capture_output=True, text=True,
                             encoding="utf-8", timeout=30)
    finally:
        os.remove(name)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _header_prog(cases: list) -> str:
    html = page_html()
    # Pull the shipped helpers + renderHeader. LANG/t/I18N come from the page.
    start = html.index("const DEFAULT_LANG")
    i18n_end = html.index("const I18N = {")
    # Find end of I18N object: next top-level after the table is typically
    # a function or const. Use the same closer as i18n_block via a marker.
    from tests.test_dashboard_i18n import i18n_block, main_script
    script = main_script(html)
    block = i18n_block(html)
    # Helpers we add live just above renderHeader; extract by name after impl.
    helpers = []
    for name in ("runtimeVersionLabel", "runtimeStartedLabel", "runtimeHeaderText"):
        needle = f"\nfunction {name}("
        at = html.find(needle)
        assert at >= 0, f"function {name} missing"
        depth = 0
        for i in range(html.find("{", at), len(html)):
            if html[i] == "{":
                depth += 1
            elif html[i] == "}":
                depth -= 1
                if depth == 0:
                    helpers.append(html[at + 1:i + 1])
                    break
    render = html[html.index("  renderHeader() {"):]
    render = render[:render.index("\n  renderUpdated()")]
    t_fn = html[html.index("function t(key, params)"):html.index("const I18N = {")]
    return f"""
const nodes = {{}};
function $(id) {{
  if (!nodes[id]) nodes[id] = {{ textContent: "", innerHTML: "", hidden: false, className: "", classList: {{ toggle() {{}} }} }};
  return nodes[id];
}}
let LANG = "en";
{t_fn}
{block}
{chr(10).join(helpers)}
const self = {{
  fleet: null,
  book: null,
{render}
}};
const cases = {json.dumps(cases)};
const out = [];
for (const c of cases) {{
  LANG = c.lang;
  self.fleet = c.fleet;
  self.book = c.book;
  self.renderHeader();
  out.push({{
    host: nodes.host.textContent, drift: !nodes.drift.hidden,
    runtime: (nodes.runtime && nodes.runtime.textContent) || "",
    html: (nodes.runtime && nodes.runtime.innerHTML) || "",
  }});
}}
console.log(JSON.stringify(out));
"""


def test_header_runtime_labels_zh_and_en():
    zh, en = i18n_tables(page_html())
    for key in ("header.dashboard", "header.started", "header.portfolio"):
        assert key in zh and key in en
        assert zh[key] != en[key]
    html = page_html()
    assert 'id="runtime"' in html
    assert "innerHTML" not in html[html.index("  renderHeader() {"):html.index("  renderUpdated()")]


def test_header_renders_runtime_with_and_without_commit_and_portfolio():
    html = page_html()
    # Fail before implementation if helpers are absent.
    assert "function runtimeVersionLabel(" in html
    cases = [
        {   # commit present, portfolio present, English
            "lang": "en",
            "fleet": {
                "host": "STEVEN",
                "market": {"session": None, "closes_at": "", "degraded": False},
                "dashboard": {"version": "2.19.42", "commit": "8d32332",
                              "started_at": "2026-12-22T16:00:00+08:00"},
            },
            "book": {"available": True, "app_version": "2.19.42",
                     "git_commit": "8146d3a",
                     "started_at": "2026-12-22T14:28:00+08:00"},
        },
        {   # empty commit, no portfolio version, Chinese
            "lang": "zh",
            "fleet": {
                "host": "STEVEN",
                "market": {"session": "DAY", "closes_at": "13:45", "degraded": False},
                "dashboard": {"version": "2.19.42", "commit": "",
                              "started_at": "2026-12-22T16:00:00+08:00"},
            },
            "book": {"available": True, "app_version": "", "git_commit": "",
                     "started_at": ""},
        },
        {   # missing dashboard object, missing book: no null/undefined
            "lang": "en",
            "fleet": {
                "host": "",
                "market": {"session": None, "closes_at": "", "degraded": False},
            },
            "book": None,
        },
        {   # XSS payload stays text
            "lang": "en",
            "fleet": {
                "host": "STEVEN",
                "market": {"session": None, "closes_at": "", "degraded": False},
                "dashboard": {"version": "<img src=x onerror=alert(1)>",
                              "commit": "8d32332",
                              "started_at": "2026-12-22T16:00:00+08:00"},
            },
            "book": {"available": True,
                     "app_version": "<script>alert(1)</script>",
                     "git_commit": "8146d3a"},
        },
    ]
    out = _node(_header_prog(cases))
    en_full, zh_plain, empty, xss = out
    assert "v2.19.42 · 8d32332" in en_full["runtime"]
    assert "8146d3a" in en_full["runtime"]
    assert "null" not in en_full["runtime"] and "undefined" not in en_full["runtime"]
    zh, en = i18n_tables(html)
    assert zh["header.dashboard"].split("{")[0].strip() in zh_plain["runtime"] or \
        "v2.19.42" in zh_plain["runtime"]
    assert "v2.19.42" in zh_plain["runtime"]
    assert "8d32332" not in zh_plain["runtime"]
    assert "8146d3a" not in zh_plain["runtime"]
    assert zh["header.started"].split("{")[0].strip() in zh_plain["runtime"]
    assert empty["runtime"] == ""
    assert "null" not in empty["runtime"] and "undefined" not in empty["runtime"]
    assert "<img" in xss["runtime"]
    assert "<script>" in xss["runtime"]
    # textContent assignment: innerHTML in the mock stays empty unless set.
    assert xss["html"] == ""
    # Host and versions are the page footer; a mismatch is also said on top.
    footer = html[html.index("<footer>"):html.index("</footer>")]
    assert 'id="host"' in footer and 'id="runtime"' in footer
    assert zh_plain["host"] == "STEVEN" and not zh_plain["drift"]
    assert en_full["drift"] and not empty["drift"] and empty["host"] == ""


# ── 群益 API version beside the tai-robot versions (#489) ──


def test_login_reads_and_logs_the_capital_api_version(monkeypatch):
    import run_backtest as rb
    from tests.test_skcom_cert_recovery import LOGIN_ID, _login_app

    app, calls, logged = _login_app(monkeypatch)
    monkeypatch.setattr(rb.skC, "SKCenterLib_GetSKAPIVersionAndBit",
                        lambda user: "2.13.57_x64", raising=False)
    app._do_login(LOGIN_ID, "pw")
    assert app._capital_api_version == "2.13.57_x64"
    assert "GetSKAPIVersionAndBit" in calls
    assert any("Capital API version: 2.13.57_x64" in line for line in logged)
    assert LOGIN_ID not in "\n".join(logged)


def test_login_without_the_version_call_logs_unknown(monkeypatch):
    from tests.test_skcom_cert_recovery import LOGIN_ID, _login_app

    app, _calls, logged = _login_app(monkeypatch)
    app._do_login(LOGIN_ID, "pw")
    assert app._capital_api_version == ""
    assert any("Capital API version: ?" in line for line in logged)


def test_portfolio_carries_the_login_version_to_the_coordinator():
    from types import SimpleNamespace

    from scripts.run_portfolio import carry_capital_api_version

    coord = SimpleNamespace(capital_api_version="")
    carry_capital_api_version(SimpleNamespace(
        _portfolio_coord=coord, _capital_api_version="2.13.57_x64"))
    assert coord.capital_api_version == "2.13.57_x64"
    # A failed read keeps the known version; no coordinator is a no-op.
    carry_capital_api_version(SimpleNamespace(
        _portfolio_coord=coord, _capital_api_version=""))
    assert coord.capital_api_version == "2.13.57_x64"
    carry_capital_api_version(SimpleNamespace(
        _portfolio_coord=None, _capital_api_version="2.13.59_x64"))
    carry_capital_api_version(SimpleNamespace())


def test_persist_state_writes_the_capital_api_version(tmp_path):
    coord, _runner = _fresh_coord(tmp_path, bot_name="capi")
    path = Path(coord.state_dir) / "portfolio_state.json"
    coord.persist_state(now=datetime(2026, 12, 23, 10, 0))
    assert json.loads(path.read_text(encoding="utf-8"))["capital_api_version"] == ""
    coord.capital_api_version = "2.13.59_x64"
    coord.persist_state(now=datetime(2026, 12, 23, 10, 1))
    raw = json.loads(path.read_text(encoding="utf-8"))
    assert raw["capital_api_version"] == "2.13.59_x64"
    assert raw["app_version"] == APP_VERSION


def test_account_forwards_the_capital_api_version(tmp_path):
    live, _ = _book(tmp_path, state_extra={"capital_api_version": "2.13.57_x64"})
    assert real_book.real_book(NOW, str(live))["capital_api_version"] == "2.13.57_x64"
    live2, _ = _book(tmp_path / "older")
    assert real_book.real_book(NOW, str(live2))["capital_api_version"] == ""


def test_header_capital_api_label_zh_and_en():
    zh, en = i18n_tables(page_html())
    assert zh["header.capital_api"] == "群益API {p0}"
    assert en["header.capital_api"] == "Capital API {p0}"


def test_header_shows_the_capital_api_version_as_a_separate_block():
    dash = {"version": "2.19.44", "commit": "6a368f0",
            "started_at": "2026-12-23T06:01:00+08:00"}
    market = {"session": None, "closes_at": "", "degraded": False}
    book = {"available": True, "app_version": "2.19.44", "git_commit": "6a368f0"}
    cases = [
        {"lang": "en", "fleet": {"host": "STEVEN", "market": market, "dashboard": dash},
         "book": dict(book, capital_api_version="2.13.57_x64")},
        {"lang": "zh", "fleet": {"host": "STEVEN", "market": market, "dashboard": dash},
         "book": dict(book, capital_api_version="2.13.59_x64")},
        {"lang": "en", "fleet": {"host": "STEVEN", "market": market, "dashboard": dash},
         "book": dict(book)},
        {"lang": "en", "fleet": {"host": "STEVEN", "market": market},
         "book": {"available": True, "app_version": "",
                  "capital_api_version": "2.13.57_x64"}},
    ]
    en_api, zh_api, no_api, api_only = _node(_header_prog(cases))
    assert en_api["runtime"].endswith(
        "Portfolio v2.19.44 · 6a368f0 ｜ Capital API 2.13.57 x64")
    assert zh_api["runtime"].endswith("｜ 群益API 2.13.59 x64")
    assert "｜" not in no_api["runtime"] and "API" not in no_api["runtime"]
    assert api_only["runtime"] == "Capital API 2.13.57 x64"
