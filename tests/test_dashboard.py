"""Tests for scripts/dashboard — the read-only bot dashboard.

The dashboard polls live bot directories every few seconds, so the
properties that matter most are: it never blocks a bot's own writes, it
never changes a bot directory, it agrees with the monitor about
liveness, and nothing sensitive leaves through the page.
"""

import json
import os
import re
import shutil
import subprocess
import threading
import urllib.error
import urllib.request
from datetime import datetime

import pytest

from scripts.dashboard import fileio, server, snapshot
from scripts.monitor.common import TZ_TPE

NOW = datetime(2026, 10, 26, 10, 0, tzinfo=TZ_TPE)
ALIVE_PID = 4242
DEAD_PID = 9999
FAKE_CHANNEL = "1111111111111111111"     # placeholder snowflake
FAKE_USER_ID = "F111111111"              # placeholder TW-ID shape


def _alive(pid):
    return pid == ALIVE_PID


def make_bot(base, name="TMF00_alpha", *, lock_pid=ALIVE_PID, hb_age_s=3.0,
             position=None, trades=None, point_value=10, mode="paper"):
    d = base / name
    d.mkdir(parents=True)
    broker = {"trades": trades or [], "_cumulative_pnl": sum(
        t["pnl"] for t in (trades or [])), "position_size": 0}
    if position:
        broker.update(position)
    (d / "session.json").write_text(json.dumps({
        "strategy": "Demo", "symbol": "TMF00", "bot_name": name.split("_", 1)[1],
        "point_value": point_value, "target_interval": 900,
        "trading_mode": mode, "broker": broker}), encoding="utf-8")
    if lock_pid is not None:
        (d / ".lock").write_text(str(lock_pid))
    if hb_age_s is not None:
        (d / "heartbeat.json").write_text(json.dumps({
            "ts": NOW.timestamp() - hb_age_s, "pid": lock_pid,
            "inflight_com_call": None}))
    (d / "decisions.csv").write_text(
        "datetime,bar_dt,strategy,action,side,tag,price,reason\n"
        # column 0 is the machine clock: deliberately nonsense here
        "1999-01-01 00:00:00,2026-10-26 09:15,Demo,ENTRY_FILL,LONG,Long,45000,"
        "filled at next-open\n", encoding="utf-8")
    (d / "bars_1m_20261026.csv").write_text(
        "datetime,open,high,low,close,volume\n"
        "2026/10/26 09:16,45010,45020,45000,45015,9\n"
        "2026/10/26 09:15,45000,45010,44990,45005,7\n"   # out of order
        "2026/10/26 09:16,45010,45030,45000,45100,11\n",  # duplicate: last wins
        encoding="utf-8")
    (d / "debug_20261026.log").write_text(
        f"[2026-10-26 09:00:00.000 TPE] Discord send attempt: channel={FAKE_CHANNEL}\n"
        "[2026-10-26 09:00:01.000 TPE] Traceback (most recent call last)\n"
        f"[2026-10-26 09:00:02.000 TPE] login user {FAKE_USER_ID} ok\n",
        encoding="utf-8")
    return d


# ── fileio: never block the bot's writes ────────────────────────────────

windows_only = pytest.mark.skipif(os.name != "nt", reason="Windows sharing semantics")


@windows_only
def test_plain_open_reader_makes_save_session_raise(tmp_path):
    """The hazard the shared opener exists for (fail-first baseline)."""
    from src.live.session_store import save_session
    target = tmp_path / "session.json"
    save_session(str(target), {"old": 1})
    with open(target, "rb"):
        with pytest.raises(PermissionError):
            save_session(str(target), {"new": 1})


@windows_only
def test_save_session_succeeds_while_dashboard_reads(tmp_path):
    from src.live.session_store import load_session, save_session
    target = tmp_path / "session.json"
    save_session(str(target), {"old": 1})
    with fileio.open_shared(str(target)) as f:
        save_session(str(target), {"new": 1})
        assert json.loads(f.read()) == {"old": 1}    # reader keeps old data
    assert load_session(str(target)) == {"new": 1}


@windows_only
def test_lock_removal_succeeds_while_dashboard_reads(tmp_path):
    lock = tmp_path / ".lock"
    lock.write_text("1")
    with fileio.open_shared(str(lock)):
        os.remove(lock)                              # clean-stop lock removal
    assert not lock.exists()


@windows_only
def test_heartbeat_replace_retry_outlasts_one_read(tmp_path):
    """os.replace fails against any open handle; the writer's retry wins
    once the dashboard's single read closes its handle."""
    from src.live.main_heartbeat import atomic_write_json
    target = tmp_path / "heartbeat.json"
    target.write_text('{"ts": 1}')
    reader = fileio.open_shared(str(target))
    sleeps = []

    def _sleep(s):
        sleeps.append(s)
        reader.close()

    atomic_write_json(str(target), {"ts": 2}, sleep=_sleep)
    assert sleeps and json.loads(target.read_text()) == {"ts": 2}


def test_fileio_missing_and_garbage(tmp_path):
    assert fileio.read_json(str(tmp_path / "nope.json")) is None
    bad = tmp_path / "half.json"
    bad.write_text('{"broker": {"tra')
    assert fileio.read_json(str(bad)) is None


def test_tail_lines_drops_partial_first_line(tmp_path):
    p = tmp_path / "x.log"
    p.write_text("".join(f"line-{i:04d}\n" for i in range(1000)))
    lines = fileio.tail_lines(str(p), 5, max_bytes=100)
    assert lines == [f"line-{i:04d}" for i in range(995, 1000)]
    assert all(line.startswith("line-")
               for line in fileio.tail_lines(str(p), 50, max_bytes=95))


# ── liveness agrees with the monitor ────────────────────────────────────

def test_state_running(tmp_path):
    d = make_bot(tmp_path)
    assert snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive)["state"] == "RUNNING"


def test_state_hung_when_heartbeat_old(tmp_path):
    d = make_bot(tmp_path, hb_age_s=600)
    st = snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive)
    assert st["state"] == "HUNG"
    assert st["heartbeat_age_s"] == pytest.approx(600)


def test_state_lagging(tmp_path):
    d = make_bot(tmp_path, hb_age_s=60)
    assert snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive)["state"] == "LAGGING"


def test_state_no_heartbeat(tmp_path):
    d = make_bot(tmp_path, hb_age_s=None)
    assert snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive)["state"] == "NO_HEARTBEAT"


def test_state_stopped_without_lock(tmp_path):
    d = make_bot(tmp_path, lock_pid=None, hb_age_s=None)
    assert snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive)["state"] == "STOPPED"


def test_dead_lock_is_crash_only_when_recent(tmp_path):
    d = make_bot(tmp_path, lock_pid=DEAD_PID)
    recent = NOW.timestamp() - 3600
    old = NOW.timestamp() - 30 * 86400
    assert snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive,
                              activity_ts=recent)["state"] == "CRASHED"
    assert snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive,
                              activity_ts=old)["state"] == "STOPPED"


# ── summary numbers ─────────────────────────────────────────────────────

def _trade(pnl, exit_dt):
    return {"side": "LONG", "qty": 1, "entry_price": 45000,
            "exit_price": 45000 + pnl // 10, "entry_dt": "2026-10-23 09:00:00",
            "exit_dt": exit_dt, "pnl": pnl, "exit_tag": "force_close",
            "source": "paper"}


def test_summary_pnl_today_and_win_rate(tmp_path):
    trades = [_trade(500, "2026-10-26 09:30:00"), _trade(-200, "2026-10-26 09:50:00"),
              _trade(1000, "2026-10-23 13:40:00")]
    d = make_bot(tmp_path, trades=trades)
    s = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
    assert s["pnl_today"] == 300
    assert s["trades_today"] == 2
    assert s["pnl_total"] == 1300
    assert s["win_rate"] == pytest.approx(0.667)
    assert s["last_decision"]["bar_dt"] == "2026-10-26 09:15"   # bar_dt, not col 0


@pytest.mark.parametrize("side,real,expected", [
    ("LONG", 0, (45100 - 45000) * 2 * 10),
    ("LONG", 45050, (45100 - 45050) * 2 * 10),   # confirmed real fill wins
    ("SHORT", 0, (45000 - 45100) * 2 * 10),
])
def test_unrealized_uses_last_bar_close(tmp_path, side, real, expected):
    d = make_bot(tmp_path, position={"position_size": 2, "position_side": side,
                                     "entry_price": 45000, "real_entry_price": real})
    s = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
    assert s["last_price"] == 45100
    assert s["position"]["unrealized"] == expected


def test_retired_bot_is_inactive(tmp_path):
    d = make_bot(tmp_path, lock_pid=None, hb_age_s=None)
    old = NOW.timestamp() - 30 * 86400
    for name in os.listdir(d):
        os.utime(d / name, (old, old))
    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)["active"] is False


# ── detail ──────────────────────────────────────────────────────────────

def test_bars_sorted_and_deduplicated(tmp_path):
    d = make_bot(tmp_path)
    bars = snapshot.read_bars(str(d / "bars_1m_20261026.csv"))
    times = [b["time"] for b in bars]
    assert times == sorted(times) and len(times) == len(set(times)) == 2
    assert bars[-1]["close"] == 45100


def test_chart_time_is_tpe_wall_clock():
    t = snapshot.chart_time(datetime(2026, 10, 26, 9, 15, tzinfo=TZ_TPE))
    assert (t // 60) % (24 * 60) == 9 * 60 + 15


def test_markers_only_inside_charted_day():
    trades = [snapshot._trade_row(_trade(500, "2026-10-26 09:16:30")),
              snapshot._trade_row(_trade(500, "2026-10-20 09:16:00"))]
    t0 = snapshot.chart_time(datetime(2026, 10, 26, 9, 0, tzinfo=TZ_TPE))
    t1 = snapshot.chart_time(datetime(2026, 10, 26, 13, 45, tzinfo=TZ_TPE))
    marks = snapshot.trade_markers(trades, t0, t1)
    assert [m["kind"] for m in marks] == ["exit"]
    assert marks[0]["time"] % 60 == 0


def test_detail_log_is_redacted_and_flagged(tmp_path):
    d = make_bot(tmp_path)
    det = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)
    text = "\n".join(line["text"] for line in det["log"])
    assert FAKE_CHANNEL not in text
    assert FAKE_USER_ID not in text
    assert [line["sev"] for line in det["log"]] == ["", "P1", ""]
    assert "bars" not in det and det["log_file"] == "debug_20261026.log"


def test_find_bot_dir_exact_match_only(tmp_path):
    make_bot(tmp_path)
    assert snapshot.find_bot_dir(str(tmp_path), "TMF00_alpha")
    for bad in ("../TMF00_alpha", "TMF00_alpha/..", "TMF00_", "", "..", "C:\\Windows"):
        assert snapshot.find_bot_dir(str(tmp_path), bad) is None


def test_snapshot_never_modifies_bot_dir(tmp_path):
    d = make_bot(tmp_path, lock_pid=DEAD_PID)     # a stale lock must survive
    before = {n: (os.path.getmtime(d / n), os.path.getsize(d / n)) for n in os.listdir(d)}
    snapshot.fleet(NOW, str(tmp_path), pid_alive_fn=_alive)
    snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)
    after = {n: (os.path.getmtime(d / n), os.path.getsize(d / n)) for n in os.listdir(d)}
    assert after == before


# ── server ──────────────────────────────────────────────────────────────

@pytest.mark.parametrize("addr,ok", [
    ("127.0.0.1", True), ("::1", True), ("100.101.102.103", True),
    ("fd7a:115c:a1e0::1", True), ("::ffff:100.64.0.1", True),
    ("192.168.1.20", False), ("10.0.0.5", False), ("8.8.8.8", False), ("junk", False),
])
def test_client_allowed(addr, ok):
    assert server.client_allowed(addr) is ok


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


def test_server_routes(live_server):
    status, ctype, body = _get(live_server + "/")
    assert status == 200 and ctype.startswith("text/html")
    assert "機器人監控".encode("utf-8") in body
    _, _, body = _get(live_server + "/api/fleet")
    assert [b["id"] for b in json.loads(body)["bots"]] == ["TMF00_alpha"]
    _, _, body = _get(live_server + "/api/bot?id=TMF00_alpha")
    assert json.loads(body)["bot"]["id"] == "TMF00_alpha"


def test_figures_are_named_by_session_never_by_a_day_to_come(live_server):
    """The page's current figures cover one session, named by the date it opened.

    "This trading day" hid which sessions were in the number, and before a
    holiday its official date is still to come. The calendar words 今日 / Today
    stay banned too.
    """
    status, ctype, body = _get(live_server + "/")
    assert status == 200 and ctype.startswith("text/html")
    page = body.decode("utf-8")
    from tests.test_dashboard_i18n import i18n_tables
    zh, en = i18n_tables(page)
    for word in ("本交易日", "今日", "Today"):
        assert word not in page
    # 交易日 is left only where trading days are counted.
    assert {k for k, v in zh.items() if "交易日" in v} == {"nb.no_checks", "mb.span", "chips.trend_note"}
    assert (zh["sess.day"], zh["sess.night"]) == ("{p0} 日盤", "{p0} 夜盤")
    for key in ("hero.today_net", "hero.today_sim", "col.day_real", "trades.today_n"):
        assert "{p0}" in zh[key] and "{p0}" in en[key], key
    # The broker's figure is shown over the same sessions, never raw.
    assert "broker_loss_today" not in page and "brokerLine(book.broker_period)" in page


@pytest.mark.parametrize("path", ["/api/bot?id=../TMF00_alpha", "/api/bot?id=",
                                  "/etc/passwd", "/static/../server.py"])
def test_server_rejects_unknown_paths(live_server, path):
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(live_server + path)
    assert exc.value.code == 404


def test_server_is_get_only(live_server):
    req = urllib.request.Request(live_server + "/api/fleet", data=b"x", method="POST")
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 405


def _post_headers_only(url, length):
    """A raw POST whose body has not been sent yet."""
    import socket
    host, port = url.removeprefix("http://").split(":")
    s = socket.create_connection((host, int(port)), timeout=10)
    s.sendall(f"POST /api/control HTTP/1.0\r\nHost: {host}:{port}\r\n"
              f"Content-Length: {length}\r\n\r\n".encode())
    return s


def test_a_refused_post_is_read_before_the_reply(live_server):
    """Closing with the body unread makes Windows reset the connection, and the
    client gets WinError 10053 instead of the refusal."""
    with _post_headers_only(live_server, 4) as s:
        s.settimeout(0.3)
        with pytest.raises(TimeoutError):      # the body is still on its way
            s.recv(1)
        s.settimeout(10)
        s.sendall(b"body")
        assert s.recv(64).startswith(b"HTTP/1.0 405")


def test_a_body_that_never_comes_does_not_hold_the_reply(live_server, monkeypatch):
    monkeypatch.setattr(server, "BODY_TIMEOUT_S", 0.2)
    with _post_headers_only(live_server, 4) as s:
        assert s.recv(64).startswith(b"HTTP/1.0 405")


def test_refuses_non_tailscale_bind(capsys):
    assert server.main(["--bind", "0.0.0.0"]) == 2
    assert "refusing" in capsys.readouterr().err


def test_cdn_fallback_defined_before_local_chart_script():
    """onerror on /static/lwc.js fires before later <script> blocks parse,
    so the fallback must already exist (blank chart on Steven otherwise)."""
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    assert html.index("function loadCdnCharts") < html.index('src="/static/lwc.js"')


def test_missing_local_chart_bundle_is_404(live_server, monkeypatch):
    monkeypatch.setattr(server.DashboardHandler, "lwc_path", None)
    with pytest.raises(urllib.error.HTTPError) as exc:
        _get(live_server + "/static/lwc.js")
    assert exc.value.code == 404


class _FakeClock:
    def __init__(self):
        self.t = 0.0

    def monotonic(self):
        return self.t

    def sleep(self, s):
        self.t += s


class _FakeServer:
    def __init__(self, addr):
        self.addr, self.closed = addr, False

    def server_close(self):
        self.closed = True


def test_bind_waits_for_tailscale_ip_at_boot():
    clock, attempts = _FakeClock(), []

    def make(addr, port):
        attempts.append(addr)
        if addr.startswith("100.") and clock.t < 20:
            raise OSError(10049, "address not available yet")
        return _FakeServer(addr)

    servers = server.bind_servers(["127.0.0.1", "100.74.0.1"], 8765, 60, make=make,
                                  sleep=clock.sleep, monotonic=clock.monotonic)
    assert [s.addr for s in servers] == ["127.0.0.1", "100.74.0.1"]
    assert attempts.count("100.74.0.1") == 5


def test_bind_gives_up_after_wait_and_closes_bound_servers():
    clock, made = _FakeClock(), []

    def make(addr, port):
        if addr.startswith("100."):
            raise OSError(10049, "address not available")
        made.append(_FakeServer(addr))
        return made[-1]

    with pytest.raises(OSError):
        server.bind_servers(["127.0.0.1", "100.74.0.1"], 8765, 30, make=make,
                            sleep=clock.sleep, monotonic=clock.monotonic)
    assert made and all(s.closed for s in made)


def test_bind_without_wait_fails_fast():
    clock = _FakeClock()

    def make(addr, port):
        raise OSError(10049, "address not available")

    with pytest.raises(OSError):
        server.bind_servers(["100.74.0.1"], 8765, 0, make=make,
                            sleep=clock.sleep, monotonic=clock.monotonic)
    assert clock.t == 0


# ── review fixes (PR #200) ──────────────────────────────────────────────

@pytest.mark.parametrize("text,leak", [
    ("acct F1111111112222 ok", "1111111112222"),          # futures account shape
    ("order L11112222 sent", "L11112222"),                 # client/order id
    (f"channel_{FAKE_CHANNEL} send", FAKE_CHANNEL),        # no \b before the id
    ("user f111111111 login", "f111111111"),               # lowercase TW-id shape
])
def test_redaction_covers_repo_id_shapes(text, leak):
    assert leak not in snapshot.redact_line(text)


def test_dead_lock_without_any_activity_is_crash(tmp_path):
    d = make_bot(tmp_path, lock_pid=DEAD_PID)
    assert snapshot.bot_state(NOW, str(d), pid_alive_fn=_alive,
                              activity_ts=None)["state"] == "CRASHED"


def test_one_malformed_bot_does_not_blank_the_fleet(tmp_path):
    make_bot(tmp_path, name="TMF00_good")
    bad = make_bot(tmp_path, name="TMF00_bad")
    (bad / "session.json").write_text(
        '{"point_value": 10, "broker": {"_cumulative_pnl": Infinity, '
        '"position_size": 1, "position_side": "LONG", "entry_price": 45000, '
        '"trades": [null, {"pnl": Infinity, "exit_dt": "2026-10-26 09:00"}]}}',
        encoding="utf-8")
    (bad / "bars_1m_20261026.csv").write_text(
        "datetime,open,high,low,close,volume\n2026/10/26 09:15,inf,inf,inf,inf,1\n",
        encoding="utf-8")
    bots = {b["id"]: b for b in snapshot.fleet(NOW, str(tmp_path), pid_alive_fn=_alive)["bots"]}
    assert bots["TMF00_good"]["state"] == "RUNNING"
    assert "TMF00_bad" in bots
    snapshot.bot_detail(NOW, str(bad), pid_alive_fn=_alive)


def test_one_bot_raising_is_isolated(tmp_path, monkeypatch):
    make_bot(tmp_path, name="TMF00_good")
    make_bot(tmp_path, name="TMF00_bad")
    real = snapshot.bot_summary

    def flaky(now, bot_dir, **kw):
        if bot_dir.endswith("TMF00_bad"):
            raise RuntimeError(f"boom {FAKE_CHANNEL}")
        return real(now, bot_dir, **kw)

    monkeypatch.setattr(snapshot, "bot_summary", flaky)
    bots = {b["id"]: b for b in snapshot.fleet(NOW, str(tmp_path), pid_alive_fn=_alive)["bots"]}
    assert bots["TMF00_bad"]["state"] == "UNKNOWN"
    assert FAKE_CHANNEL not in bots["TMF00_bad"]["error"]
    assert bots["TMF00_good"]["state"] == "RUNNING"


def test_pnl_today_is_the_taifex_trading_day(tmp_path):
    # Monday 10:00: the trading day began Friday 15:00 (night session).
    trades = [_trade(700, "2026-10-23 16:30:00"),     # Fri night → counts
              _trade(-200, "2026-10-26 09:50:00"),    # Mon day → counts
              _trade(1000, "2026-10-23 13:40:00")]    # Fri day → previous day
    d = make_bot(tmp_path, trades=trades)
    s = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
    assert (s["pnl_today"], s["trades_today"]) == (500, 2)
    assert s["trading_day_start"] == "2026-10-23 15:00"


def test_pnl_session_is_monday_alone_not_friday_night(tmp_path):
    trades = [_trade(700, "2026-12-18 16:30:00"),     # Fri night: same trading day
              _trade(-200, "2026-12-21 09:50:00"),    # Mon day
              _trade(1000, "2026-12-18 13:40:00")]    # Fri day
    s = snapshot.bot_summary(datetime(2026, 12, 21, 10, 0, tzinfo=TZ_TPE),
                             str(make_bot(tmp_path, trades=trades)), pid_alive_fn=_alive)
    assert (s["pnl_today"], s["trades_today"]) == (500, 2)
    assert (s["pnl_session"], s["trades_session"]) == (-200, 1)
    assert s["session_start"] == "2026-12-21 08:45"


@pytest.mark.parametrize("now, start, shown, opens", [
    ("2026-12-24 07:00", "2026-12-23 15:00", ("2026-12-23", "NIGHT"), "2026-12-24 08:45"),
    ("2026-12-24 08:45", "2026-12-24 08:45", ("2026-12-24", "DAY"), ""),
    ("2026-12-24 14:30", "2026-12-24 08:45", ("2026-12-24", "DAY"), "2026-12-24 15:00"),
    ("2026-12-25 02:00", "2026-12-24 15:00", ("2026-12-24", "NIGHT"), ""),     # past midnight
    ("2026-12-25 10:19", "2026-12-24 15:00", ("2026-12-24", "NIGHT"), "2026-12-28 08:45"),   # holiday
    ("2026-12-25 16:00", "2026-12-24 15:00", ("2026-12-24", "NIGHT"), "2026-12-28 08:45"),   # no night opens
    ("2026-12-28 09:00", "2026-12-28 08:45", ("2026-12-28", "DAY"), ""),
])
def test_shown_session_is_the_open_one_or_the_last_closed(now, start, shown, opens):
    at = datetime.strptime(now, "%Y-%m-%d %H:%M").replace(tzinfo=TZ_TPE)
    assert snapshot.session_start(at).strftime("%Y-%m-%d %H:%M") == start
    m = snapshot.market_state(at)
    assert (m["shown"]["date"], m["shown"]["slot"]) == shown and m["next_open"] == opens


def test_shown_session_without_a_calendar(monkeypatch):
    def boom(*_a, **_k):
        raise RuntimeError("calendar unavailable")
    monkeypatch.setattr("src.regime.switch_logic.current_session", boom)
    at = datetime(2026, 12, 24, 10, 0, tzinfo=TZ_TPE)
    assert snapshot.session_start(at) == snapshot.trading_day_start(at)
    assert snapshot.market_state(at)["shown"] is None and snapshot.market_state(at)["degraded"] is True


def test_session_json_reopened_only_when_it_changes(tmp_path, monkeypatch):
    d = make_bot(tmp_path)
    snapshot._stat_cache.clear()
    opens = []
    real = fileio.read_json
    monkeypatch.setattr(fileio, "read_json", lambda p: opens.append(p) or real(p))
    for _ in range(3):
        snapshot.read_session(str(d))
    assert len(opens) == 1
    sj = d / "session.json"
    sj.write_text(json.dumps({"strategy": "Changed", "broker": {}}), encoding="utf-8")
    os.utime(sj, ns=(os.stat(sj).st_atime_ns, os.stat(sj).st_mtime_ns + 10**9))
    assert snapshot.read_session(str(d))["strategy"] == "Changed"
    assert len(opens) == 2


def test_session_garbage_keeps_last_good_copy(tmp_path):
    d = make_bot(tmp_path)
    snapshot._stat_cache.clear()
    assert snapshot.read_session(str(d))["strategy"] == "Demo"
    sj = d / "session.json"
    sj.write_text('{"strategy": "Dem', encoding="utf-8")
    os.utime(sj, ns=(os.stat(sj).st_atime_ns, os.stat(sj).st_mtime_ns + 10**9))
    assert snapshot.read_session(str(d))["strategy"] == "Demo"


@pytest.mark.parametrize("host,ok", [
    (None, True), ("localhost:8765", True), ("127.0.0.1:8765", True), ("[::1]:8765", True),
    ("100.74.0.1:8765", True), ("steven:8765", True), ("Steven.tail1234.ts.net", True),
    ("attacker.example", False), ("attacker.example:8765", False),
    ("steven.attacker.example", False), ("evil.ts.net", False),
])
def test_host_allowed_blocks_dns_rebinding(host, ok):
    assert server.host_allowed(host, {"127.0.0.1", "100.74.0.1"}, "Steven") is ok


def test_server_rejects_foreign_host_header(live_server):
    req = urllib.request.Request(live_server + "/api/fleet",
                                 headers={"Host": "attacker.example"})
    with pytest.raises(urllib.error.HTTPError) as exc:
        urllib.request.urlopen(req, timeout=10)
    assert exc.value.code == 403


def test_bound_address_serves_before_later_ones_bind():
    clock, served = _FakeClock(), []

    def make(addr, port):
        if addr.startswith("100.") and clock.t < 20:
            raise OSError(10049, "not yet")
        return _FakeServer(addr)

    def on_bound(addr, srv):
        served.append((addr, clock.t))

    server.bind_servers(["127.0.0.1", "100.74.0.1"], 8765, 60, make=make,
                        on_bound=on_bound, sleep=clock.sleep, monotonic=clock.monotonic)
    assert served[0] == ("127.0.0.1", 0)       # localhost up immediately
    assert served[1][0] == "100.74.0.1" and served[1][1] >= 20


def test_tailscale_lookup_waits_at_boot():
    clock, answers = _FakeClock(), iter([None, None, "100.74.0.1"])
    ip = server.wait_for_tailscale_ip(60, lookup=lambda: next(answers),
                                      sleep=clock.sleep, monotonic=clock.monotonic)
    assert ip == "100.74.0.1" and clock.t == 10


def test_tailscale_lookup_gives_up_after_wait():
    clock = _FakeClock()
    assert server.wait_for_tailscale_ip(12, lookup=lambda: None, sleep=clock.sleep,
                                        monotonic=clock.monotonic) is None


def test_cdn_fallback_is_pinned_with_sri():
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    assert 'integrity = "sha384-' in html and 'crossOrigin = "anonymous"' in html
    assert "lightweight-charts@4.1.3/" in html


def _index_html() -> str:
    return open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()


def _sorted_ids_under_node(bots):
    """Order ``bots`` with the page's own ``visibleBots()`` comparator.

    The fleet sort lives in index.html and this repo has no JS test runner, so
    the comparator is extracted from the shipped file and executed verbatim.
    A source-text assertion alone would still pass with the key order
    reverted, which is the failure that matters here.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page comparator")
    html = _index_html()
    order = re.search(r"const STATE_ORDER = (\[[^\]]*\]);", html)
    held = re.search(r"const held = (\(b\) => [^;]+);", html)
    real = re.search(r"const real = (\(b\) => [^;]+);", html)
    cmp_ = re.search(r"\.sort\((\(a, b\) =>[\s\S]*?)\);", html)
    assert order and held and real and cmp_, "could not extract the fleet comparator"
    prog = (f"const STATE_ORDER = {order.group(1)};\n"
            f"{_page_function(html, 'maybeReal')}\n"
            f"const held = {held.group(1)};\n"
            f"const real = {real.group(1)};\n"
            f"const cmp = {cmp_.group(1)};\n"
            "const bots = JSON.parse(process.argv[1]);\n"
            "console.log(JSON.stringify(bots.sort(cmp).map((b) => b.id)));\n")
    run = subprocess.run([node, "-e", prog, json.dumps(bots)],
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_running_bot_with_position_sorts_above_flat(tmp_path):
    """A holder floats over a flat bot in the same health tier.

    The flat bot is named so that the name tiebreaker would put it FIRST —
    only the position key can move the holder above it.
    """
    live = tmp_path / "live"
    make_bot(live, "TMF00_aflat")
    make_bot(live, "TMF00_zheld", position={"position_size": 1,
                                            "position_side": "LONG",
                                            "entry_price": 45900})
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    assert {b["state"] for b in bots} == {"RUNNING"}, "premise: same health tier"
    assert [b["id"] for b in bots if b["position"]] == ["TMF00_zheld"]

    assert _sorted_ids_under_node(bots) == ["TMF00_zheld", "TMF00_aflat"]


def test_health_tier_still_outranks_an_open_position(tmp_path):
    """Tier stays the OUTER key — position only reorders inside a tier.

    The unhealthy bot is flat AND named last, so neither the position key nor
    the name tiebreaker would lift it: only the tier can.
    """
    live = tmp_path / "live"
    make_bot(live, "TMF00_aheld", position={"position_size": 1,
                                            "position_side": "LONG",
                                            "entry_price": 45900})
    # live PID, no usable heartbeat -> NO_HEARTBEAT, a tier above RUNNING.
    make_bot(live, "TMF00_zstale", lock_pid=ALIVE_PID, hb_age_s=None)
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    states = {b["id"]: b["state"] for b in bots}
    assert states == {"TMF00_aheld": "RUNNING", "TMF00_zstale": "NO_HEARTBEAT"}
    assert [b["id"] for b in bots if b["position"]] == ["TMF00_aheld"]

    assert _sorted_ids_under_node(bots) == ["TMF00_zstale", "TMF00_aheld"]


def test_real_order_bot_sorts_above_an_unhealthy_paper_bot(tmp_path):
    """Real-order bots are the OUTER key: a paper bot with no heartbeat, named
    first, still sorts below a healthy flat real bot."""
    live = tmp_path / "live"
    make_bot(live, "TMF00_apaper", lock_pid=ALIVE_PID, hb_age_s=None)
    make_bot(live, "TMF00_zreal", mode="auto")
    make_bot(live, "TMF00_mpaper")
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    assert {b["id"]: b["state"] for b in bots}["TMF00_apaper"] == "NO_HEARTBEAT"

    assert _sorted_ids_under_node(bots) == ["TMF00_zreal", "TMF00_apaper", "TMF00_mpaper"]


def test_fleet_sort_keys_are_ordered_real_then_tier_then_position_then_name():
    """CI without node still pins the key ORDER (not just the key's presence)."""
    html = _index_html()
    block = html[html.index("visibleBots()"):]
    block = block[:block.index("},")]
    real = block.index("real(b) - real(a)")
    tier = block.index("STATE_ORDER.indexOf")
    pos = block.index("held(b) - held(a)")
    name = block.index("localeCompare")
    assert real < tier < pos < name, block


def _shown_ids_under_node(bots, *, real_only, show_retired=False):
    """Run the page's own visibleBots() filter (``shown``) under node."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page filter")
    html = _index_html()
    real = re.search(r"const real = (\(b\) => [^;]+);", html)
    shown = re.search(r"const shown = (\(b\) => [^;]+);", html)
    assert real and shown, "could not extract the fleet filter"
    prog = (f"{_page_function(html, 'maybeReal')}\n"
            f"const realOnly = {json.dumps(real_only)};\n"
            f"const showRetired = {json.dumps(show_retired)};\n"
            f"const real = {real.group(1)};\n"
            f"const shown = {shown.group(1)};\n"
            "const bots = JSON.parse(process.argv[1]);\n"
            "console.log(JSON.stringify(bots.filter(shown).map((b) => b.id)));\n")
    run = subprocess.run([node, "-e", prog, json.dumps(bots)],
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_real_only_keeps_an_unreadable_bot(tmp_path):
    """只看實單 drops paper bots only. A bot the dashboard cannot read (a
    broken row, or no session.json yet) has no mode and may be a real bot
    holding a position, so it stays in the view and sorts with the real
    group."""
    live = tmp_path / "live"
    make_bot(live, "TMF00_paper")
    make_bot(live, "TMF00_real", mode="auto")
    make_bot(live, "TMF00_semi", mode="semi_auto")
    gone = make_bot(live, "TMF00_unread", mode="auto")
    (gone / "session.json").unlink()
    bots = snapshot.fleet(NOW, str(live), pid_alive_fn=_alive)["bots"]
    bots.append(snapshot._broken_bot(str(live / "TMF00_broken"), ValueError("x")))
    modes = {b["id"]: b.get("trading_mode", "") for b in bots}
    assert modes["TMF00_unread"] == "" and modes["TMF00_broken"] == ""

    assert sorted(_shown_ids_under_node(bots, real_only=True)) == [
        "TMF00_broken", "TMF00_real", "TMF00_semi", "TMF00_unread"]
    assert len(_shown_ids_under_node(bots, real_only=False)) == 5
    assert _sorted_ids_under_node(bots)[-1] == "TMF00_paper"


def test_real_only_picker_filters_the_fleet_and_the_chart():
    """只看實單 hides paper bots from the table and tiles, says how many it
    hid, and the fleet P&L chart asks the server for the same set (real=1);
    both toggles are remembered, and only the newest chart fetch draws."""
    html = _index_html()
    assert '<input type="checkbox" id="real-only">' in html
    assert '"fleet.real_only": "只看實單"' in html
    assert '"fleet.real_only": "Real only"' in html
    assert '$("real-only-hidden").textContent' in html
    block = html[html.index("visibleBots()"):]
    block = block[:block.index("},")]
    assert '$("real-only").checked' in block and "return all.filter(shown)" in block
    assert 'if ($("real-only").checked) q.set("real", "1");' in html
    assert '["real-only", "fleetRealOnly"]' in html
    assert "if (tok !== this.fleetPnlTok) return;" in html


def test_held_position_gets_a_fleet_row_marker():
    """The 持倉 pill must be neutral — 紅/綠 are P&L, 藍/橙 are health."""
    html = _index_html()
    assert 'class: "held"' in html
    assert re.search(r"\.held\s*\{[^}]*--off-bg", html), "held pill is not neutral"


def test_up_is_green_unless_the_viewer_picks_red():
    """Green up by default, as in the desktop app (src/ui/theme.py); 紅漲綠跌 swaps all of it."""
    html = _index_html()
    hexes = re.findall(r"--(green|red): #([0-9a-f]{6})", html)
    tokens = [(n, int(h[:2], 16), int(h[2:4], 16)) for n, h in hexes]
    tokens += [(n, *map(int, rgb.split(",")[:2]))
               for n, rgb in re.findall(r"--(green|red)-rgb: (\d+,\d+,\d+)", html)]
    assert sorted(t[0] for t in tokens) == ["green"] * 4 + ["red"] * 4      # day and night
    for name, red, green in tokens:
        assert (green > red) == (name == "green"), (name, red, green)

    def pairs(block):
        return dict(re.findall(r"--((?:up|down)(?:-rgb|-bg)?): var\(--([a-z-]+)\)", block))
    default = pairs(html[html.index(":root {"):html.index("@media (prefers-color-scheme: dark)")])
    swapped = pairs(html[html.index(':root[data-rise="red"] {'):html.index("* { box-sizing")])
    assert default == {"up": "green", "up-rgb": "green-rgb", "up-bg": "off-bg",
                       "down": "red", "down-rgb": "red-rgb", "down-bg": "bad-bg"}
    flip = {"up": "down", "down": "up"}
    assert swapped == {k.replace(k.split("-")[0], flip[k.split("-")[0]], 1): v for k, v in default.items()}
    # Only the switch itself names a fixed colour.
    rest = html.replace(html[html.index("#rise-switch i"):html.index("\n", html.index("#rise-switch i"))], "")
    assert len(re.findall(r"var\(--(?:green|red)\)", rest)) == 4


def test_detail_log_applies_monitor_redact(tmp_path):
    d = make_bot(tmp_path)
    secret_hook = "https://discord.com/api/webhooks/" + FAKE_CHANNEL + "/" + "X" * 60
    (d / "debug_20261026.log").write_text(
        f"[2026-10-26 09:00:00.000 TPE] post {secret_hook}\n"
        "[2026-10-26 09:00:01.000 TPE] key sk-ant-placeholder-value\n", encoding="utf-8")
    text = "\n".join(line["text"] for line in
                     snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["log"])
    assert "discord.com/api/webhooks" not in text
    assert "sk-ant-placeholder-value" not in text


# ── continuous K-lines (bars_window) ────────────────────────────────────

def _bars_file(d, day, rows):
    (d / f"bars_1m_{day}.csv").write_text(
        "datetime,open,high,low,close,volume\n"
        + "".join(f"{t},100,101,99,{c},1\n" for t, c in rows), encoding="utf-8")


def test_bars_window_stitches_the_night_across_midnight(tmp_path):
    d = make_bot(tmp_path)
    _bars_file(d, "20261022", [("2026/10/22 23:58", 1), ("2026/10/22 23:59", 2)])
    _bars_file(d, "20261023", [("2026/10/23 00:00", 3), ("2026/10/23 00:01", 4)])
    w = snapshot.bars_window(str(d), before="20261024", days=2)
    assert [b["close"] for b in w["bars"]] == [1, 2, 3, 4]
    times = [b["time"] for b in w["bars"]]
    assert times == sorted(times) and len(set(times)) == 4
    assert (w["oldest_day"], w["newest_day"], w["has_more"]) == ("20261022", "20261023", False)


def test_bars_window_pages_backwards_without_overlap(tmp_path):
    d = make_bot(tmp_path)
    for day in ("20261020", "20261021", "20261022", "20261023"):
        _bars_file(d, day, [(f"{day[:4]}/{day[4:6]}/{day[6:]} 09:00", int(day[-2:]))])
    first = snapshot.bars_window(str(d), days=2)
    assert first["newest_day"] == "20261026" and first["has_more"] is True
    seen = {b["time"] for b in first["bars"]}
    older = snapshot.bars_window(str(d), before=first["oldest_day"], days=2)
    assert not seen & {b["time"] for b in older["bars"]}
    last = snapshot.bars_window(str(d), before=older["oldest_day"], days=2)
    assert last["has_more"] is False and [b["close"] for b in last["bars"]] == [20]


def test_bars_window_caps_days_and_carries_markers(tmp_path):
    d = make_bot(tmp_path, trades=[_trade(500, "2026-10-26 09:16:20")])
    w = snapshot.bars_window(str(d), days=999)
    assert [m["kind"] for m in w["markers"]] == ["exit"]
    for day in range(1, 16):
        _bars_file(d, f"202610{day:02d}", [(f"2026/10/{day:02d} 09:00", day)])
    w = snapshot.bars_window(str(d), days=999)
    assert w["has_more"] is True
    assert len({b["time"] for b in w["bars"]}) <= snapshot.BARS_DAYS_MAX * 2


@pytest.mark.parametrize("query,code", [
    ("id=TMF00_alpha", 200), ("id=TMF00_alpha&before=20261027&days=2", 200),
    ("id=TMF00_alpha&days=x", 200), ("id=TMF00_alpha&before=../etc", 400),
    ("id=TMF00_alpha&before=2026102", 400), ("id=../TMF00_alpha", 404),
])
def test_bars_route_validates_input(live_server, query, code):
    url = live_server + "/api/bars?" + query
    if code == 200:
        assert _get(url)[0] == 200
    else:
        with pytest.raises(urllib.error.HTTPError) as exc:
            _get(url)
        assert exc.value.code == code


# ── K-line intervals (client-side aggregation) ──────────────────────────

def _interval_buttons(html, lang="zh"):
    """Interval buttons, labels resolved through the page's language table.

    The markup carries ``data-i18n`` keys; zh is still 1分/5分/… and en is 1m/5m/….
    """
    from tests.test_dashboard_i18n import i18n_tables
    seg = re.search(r'<span class="seg" id="d-iv">([\s\S]*?)</span>', html)
    assert seg, "interval selector not found"
    buttons = re.findall(
        r'<button data-iv="(\d+)" data-i18n="([^"]+)"></button>', seg.group(1))
    zh, en = i18n_tables(html)
    table = zh if lang == "zh" else en
    return [(int(iv), table[key]) for iv, key in buttons]


def test_chart_offers_30m_interval():
    """A 30-min bot (e.g. DonchianBreakoutStrategy, kline_minute=30) needs 30分."""
    html = _index_html()
    assert _interval_buttons(html) == [(60, "1分"), (300, "5分"), (900, "15分"),
                                       (1800, "30分"), (3600, "60分")]
    assert _interval_buttons(html, "en") == [(60, "1m"), (300, "5m"), (900, "15m"),
                                             (1800, "30m"), (3600, "60m")]
    # The opening view has a span for every offered interval (none falls back).
    span = re.search(r"const span = (\{[^}]*\})\[this\.iv\]", html)
    assert span, "showRecent span table not found"
    spans = {int(k) for k in re.findall(r"(\d+):", span.group(1))}
    assert {iv for iv, _ in _interval_buttons(html)} <= spans


def test_default_interval_follows_bot_timeframe_for_every_offered_interval():
    """The bot's own timeframe picks the first view whenever the page offers it.

    Executes the shipped default rule (no JS runner in this repo) with the
    buttons from the shipped markup, so a hard-coded list that drifts from the
    buttons — the way 30分 would have been ignored — fails here.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page's default rule")
    html = _index_html()
    rule = re.search(r"if \(this\.ivInit\) \{([\s\S]*?) this\.ivInit = false; \}", html)
    assert rule, "default-interval rule not found"
    ivs = [iv for iv, _ in _interval_buttons(html)]
    assert 1800 in ivs, "30分 not offered"
    prog = ("const ivs = JSON.parse(process.argv[1]);\n"
            "const $ = () => ({ children: ivs.map((iv) => ({ dataset: { iv: String(iv) } })) });\n"
            "const out = {};\n"
            "for (const s of [...ivs, 120, 14400, 0]) {\n"
            "  const self = { iv: 60 }; const b = { interval_s: s };\n"
            f"  (function () {{ {rule.group(1)} }}).call(self);\n"
            "  out[s] = self.iv;\n"
            "}\n"
            "console.log(JSON.stringify(out));\n")
    run = subprocess.run([node, "-e", prog, json.dumps(ivs)],
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert run.returncode == 0, run.stderr
    got = {int(k): v for k, v in json.loads(run.stdout).items()}
    assert got == {**{iv: iv for iv in ivs}, 120: 60, 14400: 60, 0: 60}


def _page_aggregate(bars, iv):
    """Run the page's own ``aggregate(bars, iv)`` under node."""
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page aggregator")
    html = _index_html()
    body = re.search(r"\n  aggregate\(bars, iv\) \{([\s\S]*?)\n  \},\n", html)
    assert body, "aggregate() not found in index.html"
    prog = (f"function aggregate(bars, iv) {{{body.group(1)}\n}}\n"
            "const [bars, iv] = JSON.parse(require('fs').readFileSync(0, 'utf8'));\n"
            "console.log(JSON.stringify(aggregate(bars, iv)));\n")
    run = subprocess.run([node, "-e", prog], input=json.dumps([bars, iv]),
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def _minute_rows(start, minutes, seed):
    """Deterministic 1-min OHLC rows (TPE naive datetimes) from ``start``."""
    from datetime import timedelta
    rows, price = [], 45000 + seed
    for i in range(minutes):
        dt = start + timedelta(minutes=i)
        step = ((i * 37 + seed * 11) % 23) - 11
        o, c = price, price + step
        rows.append((dt, o, max(o, c) + (i % 5), min(o, c) - (i % 3), c))
        price = c
    return rows


# A Thu day session tail, the night across midnight and its close, then Fri's
# open. ``stray`` adds minutes outside both sessions (13:45, 14:30, 06:10),
# where session_align uses the previous night's 15:00 as its epoch.
_SESSION_SPANS = [((2026, 10, 22, 12, 31), 74), ((2026, 10, 22, 15, 0), 71),
                  ((2026, 10, 22, 23, 17), 80), ((2026, 10, 23, 4, 2), 58),
                  ((2026, 10, 23, 8, 45), 67)]
_STRAY = [((2026, 10, 22, 13, 45), 1), ((2026, 10, 22, 14, 30), 2),
          ((2026, 10, 23, 6, 10), 1)]


@pytest.mark.parametrize("iv", [300, 900, 1800, 3600])
@pytest.mark.parametrize("stray", [False, True], ids=["sessions", "stray-minutes"])
def test_page_aggregation_matches_live_bar_aggregator(tmp_path, iv, stray):
    """/api/bars → page ``aggregate`` == ``aggregate_bars`` (what the bot sees).

    Candles are labelled by session-aligned OPEN time, and the day close /
    night open and night close / day open gaps stay split.
    """
    from datetime import datetime as _dt

    from src.live.bar_aggregator import aggregate_bars
    from src.market_data.models import Bar

    rows = []
    for k, (start, n) in enumerate(_SESSION_SPANS + (_STRAY if stray else [])):
        rows += _minute_rows(_dt(*start), n, seed=k)
    rows.sort()
    d = make_bot(tmp_path)
    by_day = {}
    for dt, o, h, lo, c in rows:
        by_day.setdefault(dt.strftime("%Y%m%d"), []).append(
            f"{dt:%Y/%m/%d %H:%M},{o},{h},{lo},{c},1\n")
    for day, lines in by_day.items():
        (d / f"bars_1m_{day}.csv").write_text(
            "datetime,open,high,low,close,volume\n" + "".join(lines), encoding="utf-8")

    served = snapshot.bars_window(str(d), before="20261024", days=3)["bars"]
    assert len(served) == len(rows), "premise: every minute reaches the page"
    page = _page_aggregate(served, iv)

    live = aggregate_bars([Bar("TMF00", dt, o, h, lo, c, 1, 60)
                           for dt, o, h, lo, c in rows], iv)
    want = [{"time": snapshot.chart_time(b.dt.replace(tzinfo=TZ_TPE)),
             "open": b.open, "high": b.high, "low": b.low, "close": b.close}
            for b in live]
    assert page == want
    if iv == 1800 and not stray:
        labels = [f"{b.dt:%d %H:%M}" for b in live]
        # Day bars end on the 13:15 open; the night starts fresh at 15:00.
        assert labels[labels.index("22 13:15") + 1] == "22 15:00"
        # The night's last bar opens 04:30; the next day starts at 08:45.
        assert labels[labels.index("23 04:30") + 1] == "23 08:45"


# ── regime panel ────────────────────────────────────────────────────────

REGIME_HEADER = ("date,session,adx,plus_di,minus_di,atr_ratio,ema_slope,close,raw_regime,"
                 "effective_regime,confirm_count,decision,strategy_deployed,dry_run,override,"
                 "pnl,trades,strategy_active,applied,applied_at,trading_mode,votes,vote_rule")


def make_regime_bot(base, *, state=None, history_rows=(), **kw):
    d = make_bot(base, name="TMF00_regime", **kw)
    sess = json.loads((d / "session.json").read_text(encoding="utf-8"))
    sess.update(regime_mode=True, active_leg="short", long_strategy="LongS",
                short_strategy="ShortS", news_enabled=False)
    (d / "session.json").write_text(json.dumps(sess), encoding="utf-8")
    st = {"effective_regime": "trending-down", "effective_since": "2026-10-07",
          "raw_regime": "trending-down", "pending_label": "trending-down",
          "pending_count": 2, "paused_until_session": 50, "session_count": 49,
          "manual_override": "auto", "last_assessed": "2026-10-23|NIGHT",
          "key_format": "open-date",
          "last_features": {"adx": 57.2, "plus_di": 8.8, "minus_di": 34.7,
                            "atr_ratio": 0.94, "ema_slope": -337.5, "_vote_sources": []},
          "next_session": {"date": "2026-10-23", "action": "hold", "strategy": "",
                           "reason": "pause", "executed": False}}
    st.update(state or {})
    (d / "regime_state.json").write_text(json.dumps(st), encoding="utf-8")
    (d / "regime_history.csv").write_text(
        REGIME_HEADER + "\n" + "".join(r + "\n" for r in history_rows), encoding="utf-8")
    return d


def test_non_regime_bot_has_no_regime_view(tmp_path):
    d = make_bot(tmp_path)
    (d / "regime_state.json").write_text('{"effective_regime": "trending-up"}')  # leftover
    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)["regime"] is None
    assert snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["regime"] is None


def test_regime_summary_for_fleet_row(tmp_path):
    d = make_regime_bot(tmp_path)
    rg = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)["regime"]
    assert rg == {"effective": "trending-down", "since": "2026-10-07", "active_leg": "short",
                  "pause": {"until_session": 50, "session_count": 49},
                  "next_action": "hold", "classified": True, "news_suppressed": False}


def test_pause_matches_monitor_rule():
    assert snapshot._pause({"paused_until_session": 49, "session_count": 49}) is not None
    assert snapshot._pause({"paused_until_session": 48, "session_count": 49}) is None
    assert snapshot._pause({"paused_until_session": True, "session_count": 0}) is None


def test_regime_detail_history_band_and_monitor_flags(tmp_path):
    rows = ["2026-10-22,NIGHT,48.4,10.2,47.6,0.92,-347.7,46291.0,trending-down,trending-down,1,"
            "hold,,,auto,0.0,0,ShortS,false,,paper,,",
            "2026-10-23,DAY,,,,,,,,,,,,,,1200.0,2,ShortS,,,paper,,",
            "2026-10-23,NIGHT,57.2,8.8,34.7,0.94,-337.5,45654.0,trending-down,trending-down,2,"
            "hold,,,auto,-300.0,1,ShortS,false,,paper,,"]
    d = make_regime_bot(tmp_path, history_rows=rows)
    r = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["regime"]
    assert [h["date"] + h["session"] for h in r["history"]] == \
        ["2026-10-23NIGHT", "2026-10-23DAY", "2026-10-22NIGHT"]          # newest first
    assert r["history"][1]["pnl"] == 1200
    # NIGHT classifications take effect at that night's close (open + 14 h).
    assert [b["time"] for b in r["band"]] == [
        snapshot.chart_time(datetime(2026, 10, 23, 5, 0, tzinfo=TZ_TPE)),
        snapshot.chart_time(datetime(2026, 10, 24, 5, 0, tzinfo=TZ_TPE))]
    assert r["features"]["adx"] == 57.2 and "_vote_sources" not in r["features"]
    texts = " ".join(f["text"] for f in r["flags"])
    assert "flip-counter pause active" in texts                      # check_regime's own rule
    assert {f["sev"] for f in r["flags"]} <= {"P1", "P2", "P3"}


def _age_bot(d, day="2026-10-20"):
    """Make every activity marker predate the last completed night (10-23)."""
    old = datetime.fromisoformat(f"{day}T09:00:00+08:00").timestamp()
    (d / "debug_20261026.log").write_text(f"[{day} 09:00:00.000 TPE] last line\n",
                                          encoding="utf-8")
    for p in d.iterdir():
        os.utime(p, (old, old))


def _monitor_findings(base, bot):
    from scripts.monitor.check_regime import check_regime
    findings, _ = check_regime(NOW, str(base))
    return {(f.level, snapshot.redact_line(f.message)) for f in findings
            if f.message.split(": ", 1)[0].endswith(bot) or f"{bot}:" in f.message}


@pytest.mark.parametrize("scenario", ["active", "stopped-before-the-night",
                                      "active-corrupt", "stopped-corrupt"])
def test_regime_flags_match_the_monitor(tmp_path, scenario):
    """Every flag the page shows is a finding check_regime reports for the
    same directory, at the same severity (including its stopped-bot demotion,
    which keys on activity since the last completed night, not on the lock)."""
    d = make_regime_bot(tmp_path)
    if "corrupt" in scenario:
        (d / "regime_state.json").write_text("{not json", encoding="utf-8")
    if scenario.startswith("stopped"):
        (d / ".lock").unlink()
        _age_bot(d)
    flags = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["regime"]["flags"]
    assert flags
    monitor = _monitor_findings(tmp_path, "TMF00_regime")
    for f in flags:
        assert (f["sev"], f["text"]) in monitor, (f, monitor)
    if scenario.startswith("stopped"):
        assert {f["sev"] for f in flags} == {"P3"}
    else:
        assert {f["sev"] for f in flags} != {"P3"}
    if scenario == "active-corrupt":
        assert flags[0]["sev"] == "P1"


def test_clean_stop_during_the_night_is_not_demoted(tmp_path):
    """No lock, but active since the last night opened: the monitor still
    grades it (a bot that stopped mid-night can have missed its run)."""
    d = make_regime_bot(tmp_path, lock_pid=None, hb_age_s=None)
    flags = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["regime"]["flags"]
    assert any(f["sev"] != "P3" for f in flags)


def test_regime_files_are_reread_only_when_they_change(tmp_path, monkeypatch):
    d = make_regime_bot(tmp_path, history_rows=[
        "2026-10-23,NIGHT,,,,,,,x,trending-up,1,hold,,,auto,0,0,S,false,,paper,,"])
    snapshot._stat_cache.clear()
    opened = []
    real_json, real_head = fileio.read_json, fileio.head_line
    monkeypatch.setattr(fileio, "read_json", lambda p: opened.append(os.path.basename(p)) or real_json(p))
    monkeypatch.setattr(fileio, "head_line", lambda p, *a: opened.append(os.path.basename(p)) or real_head(p, *a))
    for _ in range(3):
        snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
        snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)
    assert opened.count("regime_state.json") == 1
    assert opened.count("regime_history.csv") == 1
    st = d / "regime_state.json"
    st.write_text(st.read_text(encoding="utf-8").replace("2026-10-07", "2026-10-08"),
                  encoding="utf-8")
    os.utime(st, ns=(os.stat(st).st_atime_ns, os.stat(st).st_mtime_ns + 10**9))
    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)["regime"]["since"] == "2026-10-08"
    assert opened.count("regime_state.json") == 2


def test_regime_reason_and_history_are_redacted(tmp_path):
    d = make_regime_bot(tmp_path, state={"next_session": {
        "action": "hold", "reason": f"note channel={FAKE_CHANNEL}"}},
        history_rows=[f"2026-10-23,NIGHT,,,,,,,x,trending-up,1,hold,,,auto,0,0,"
                      f"user {FAKE_USER_ID},false,,paper,,"])
    r = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["regime"]
    blob = json.dumps(r, ensure_ascii=False)
    assert FAKE_CHANNEL not in blob and FAKE_USER_ID not in blob


def test_corrupt_regime_files_do_not_break_detail(tmp_path):
    d = make_regime_bot(tmp_path)
    (d / "regime_state.json").write_text("{not json", encoding="utf-8")
    (d / "regime_history.csv").write_bytes(b"\xff\xfe garbage\n,,\n")
    r = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive)["regime"]
    assert r["flags"][0]["sev"] == "P1" and r["history"] == []     # as check_regime


def test_bars_after_returns_every_day_since_and_flags_long_gaps(tmp_path):
    """The 10 s refresh asks for every file from its newest loaded day on, so
    a tab that slept across midnight fills the gap instead of skipping it."""
    d = make_bot(tmp_path)
    _bars_file(d, "20261024", [("2026/10/24 04:58", 7)])
    w = snapshot.bars_window(str(d), after="20261024", days=10)
    assert [b["close"] for b in w["bars"]][0] == 7 and w["complete"] is True
    assert w["newest_day"] == "20261026"
    for day in range(1, 12):
        _bars_file(d, f"202610{day:02d}", [(f"2026/10/{day:02d} 09:00", day)])
    w = snapshot.bars_window(str(d), after="20261001", days=10)
    assert w["complete"] is False             # page reloads instead of leaving a hole


def test_head_line_reads_csv_header_with_bom(tmp_path):
    p = tmp_path / "h.csv"
    p.write_bytes("﻿date,session\n1,2\n".encode("utf-8"))
    assert fileio.head_line(str(p)) == "date,session"
    assert fileio.head_line(str(tmp_path / "missing.csv")) is None


# ── controls (--enable-control) ─────────────────────────────────────────

def _set_mode(d, mode, position=None):
    sess = json.loads((d / "session.json").read_text(encoding="utf-8"))
    sess["trading_mode"] = mode
    if position:
        sess["broker"].update(position)
    (d / "session.json").write_text(json.dumps(sess), encoding="utf-8")


@pytest.fixture
def control_server(tmp_path, monkeypatch):
    base = tmp_path / "live"
    base.mkdir()
    make_bot(base)                                    # paper, running
    auto = make_bot(base, name="TMF00_real")
    _set_mode(auto, "auto")
    make_bot(base, name="TMF00_gone", lock_pid=None, hb_age_s=None)
    # Controls are judged against the real clock: give the live fixtures a
    # heartbeat that is fresh now, not relative to the fixed test NOW.
    import time as _time
    for hb in base.glob("*/heartbeat.json"):
        data = json.loads(hb.read_text())
        data["ts"] = _time.time()
        hb.write_text(json.dumps(data))
    log = tmp_path / "control_log.csv"
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(base))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server.DashboardHandler, "control_enabled", True)
    monkeypatch.setattr(server.DashboardHandler, "control_log", str(log))
    # The fixtures' lock PID is fake; treat it as alive for both modules.
    monkeypatch.setattr(snapshot, "pid_alive", _alive)
    monkeypatch.setattr(snapshot, "pid_alive_strict", _alive)
    monkeypatch.setattr(snapshot.bot_summary, "__kwdefaults__",
                        {"pid_alive_fn": _alive, "fresh": False, "book": None})
    # fleet() binds pid_alive_fn at definition. The page must use the
    # same fake liveness as control.handle, or mode_request looks unsupported.
    monkeypatch.setattr(snapshot.fleet, "__kwdefaults__",
                        {"host": "", "pid_alive_fn": _alive})
    # The lock pid is fake. Do not ask the OS when that pid was created:
    # a live process that happens to own it would fail the marker check.
    monkeypatch.setattr(snapshot, "process_create_time", lambda pid: None)
    # alpha and real are headless (live marker). gone is a stopped GUI bot.
    from src.live.headless import write_headless_marker
    for name in ("TMF00_alpha", "TMF00_real"):
        assert write_headless_marker(
            str(base / name), pid=ALIVE_PID, started_at="2026-10-29T21:00:00+08:00")
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}", base, log
    srv.shutdown()
    srv.server_close()


def _post(url, payload, *, headers=None, raw=None):
    h = {"Content-Type": "application/json", "X-Dashboard-Control": "1"}
    h.update(headers or {})
    req = urllib.request.Request(url + "/api/control", method="POST", headers=h,
                                 data=raw if raw is not None else json.dumps(payload).encode())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        body = exc.read()
        try:
            return exc.code, json.loads(body)
        except ValueError:
            return exc.code, {}


def _log_rows(log):
    import csv
    with open(log, encoding="utf-8") as f:
        return list(csv.DictReader(f))


def test_controls_are_off_by_default(live_server):
    status, _ = _post(live_server, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha", "position_ack": "flat"})
    assert status == 405
    assert json.loads(_get(live_server + "/api/fleet")[2])["control_enabled"] is False


def test_stop_writes_the_headless_stop_file(control_server):
    from src.live.headless import stop_requested
    url, base, log = control_server
    status, body = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha", "position_ack": "flat"})
    assert (status, body["ok"]) == (200, True)
    assert stop_requested(str(base / "TMF00_alpha"))          # what headless_app polls
    fleet = json.loads(_get(url + "/api/fleet")[2])
    alpha = next(b for b in fleet["bots"] if b["id"] == "TMF00_alpha")
    assert alpha["pending"] == {"stop": True, "mode": None, "request": None, "result": None}
    assert fleet["control_enabled"] is True
    rows = _log_rows(log)
    assert [(r["bot"], r["action"], r["result"]) for r in rows] == [("TMF00_alpha", "stop", "accepted")]


def test_stop_needs_the_typed_bot_name(control_server):
    url, base, log = control_server
    status, body = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "yes"})
    assert (status, body["ok"]) == (409, False)
    assert not (base / "TMF00_alpha" / "STOP").exists()
    assert _log_rows(log)[0]["result"] == "refused"


def test_stop_refused_for_a_bot_that_is_not_running(control_server):
    url, base, _ = control_server
    status, _ = _post(url, {"id": "TMF00_gone", "action": "stop", "confirm": "gone"})
    assert status == 409 and not (base / "TMF00_gone" / "STOP").exists()


def test_switch_to_paper_writes_what_live_runner_consumes(control_server):
    from src.live.live_runner import LiveRunner
    url, base, _ = control_server
    status, body = _post(url, {"id": "TMF00_real", "action": "paper", "confirm": "paper"})
    assert (status, body["ok"]) == (200, True)
    real = base / "TMF00_real"
    assert snapshot.pending(str(real))["mode"] == "paper"
    # The bot's own reader accepts the file and removes it.
    runner = object.__new__(LiveRunner)
    runner.bot_dir = str(real)
    runner._reloading_flag = False
    runner._reload_started_at = None
    # Harmless on master. Required once #207's headless file guard reads them.
    runner._headless = False
    runner._ignored_mode_override = None
    runner._mode_override_remove_warn_at = None
    runner._mode_override_error_warn_at = None
    assert runner._check_mode_override() == "paper"
    assert not (real / "mode_override.json").exists()


@pytest.mark.parametrize("action", ["auto", "semi_auto", "real", "full_auto", "AUTO", ""])
def test_nothing_can_switch_a_bot_up_to_real_orders(control_server, action):
    url, base, log = control_server
    for bot in ("TMF00_alpha", "TMF00_real"):
        for confirm in (action, "paper", bot.split("_", 1)[1]):   # every confirm the UI sends
            status, body = _post(url, {"id": bot, "action": action, "confirm": confirm})
            assert status == 409 and body["ok"] is False
            assert not (base / bot / "mode_override.json").exists()
            assert not (base / bot / "mode_request.json").exists()
            assert not (base / bot / "STOP").exists()


def test_apply_writes_nothing_for_an_unknown_action(tmp_path):
    from scripts.dashboard import control
    with pytest.raises(control.ControlRefused):
        control.apply("auto", str(tmp_path), "127.0.0.1")
    assert list(tmp_path.iterdir()) == []


def test_paper_refused_when_already_paper_pending_or_holding(control_server):
    url, base, _ = control_server
    assert _post(url, {"id": "TMF00_alpha", "action": "paper", "confirm": "paper"})[0] == 409
    assert _post(url, {"id": "TMF00_real", "action": "paper", "confirm": "paper"})[0] == 200
    assert _post(url, {"id": "TMF00_real", "action": "paper", "confirm": "paper"})[0] == 409
    (base / "TMF00_real" / "mode_override.json").unlink()
    _set_mode(base / "TMF00_real", "auto", position={
        "position_size": 1, "position_side": "LONG", "entry_price": 45000})
    status, body = _post(url, {"id": "TMF00_real", "action": "paper", "confirm": "paper"})
    assert status == 409 and "持倉" in body["message"]
    assert not (base / "TMF00_real" / "mode_override.json").exists()


@pytest.mark.parametrize("headers,raw,code", [
    ({"X-Dashboard-Control": ""}, None, 403),                     # no custom header
    ({"Content-Type": "text/plain"}, None, 403),                  # form-able content type
    ({"Origin": "http://attacker.example"}, None, 403),           # cross-site page
    ({"Host": "attacker.example"}, None, 403),                    # DNS rebinding
    ({}, b"{not json", 400),
    ({}, b"x" * 5000, 400),
    ({}, json.dumps({"id": "TMF00_alpha", "action": "stop", "confirm": 1}).encode(), 400),
])
def test_control_rejects_cross_site_and_malformed_requests(control_server, headers, raw, code):
    url, base, _ = control_server
    status, _ = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha", "position_ack": "flat"},
                      headers=headers, raw=raw)
    assert status == code
    assert not (base / "TMF00_alpha" / "STOP").exists()


def test_same_origin_request_is_accepted(control_server):
    url, base, _ = control_server
    status, _ = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha", "position_ack": "flat"},
                      headers={"Origin": url})
    assert status == 200 and (base / "TMF00_alpha" / "STOP").exists()


def test_control_cannot_reach_outside_the_bot_root(control_server):
    url, base, _ = control_server
    for bot in ("../TMF00_alpha", "..", "TMF00_alpha/..", "C:\\Windows"):
        status, body = _post(url, {"id": bot, "action": "stop", "confirm": "alpha"})
        assert status == 409 and body["ok"] is False
    assert not any(p.name == "STOP" for p in base.rglob("STOP"))


def test_control_log_defaults_outside_data(tmp_path, monkeypatch):
    calls = {}
    monkeypatch.setattr(server, "bind_servers",
                        lambda *a, **k: calls.setdefault("bound", True) and (_ for _ in ()).throw(OSError("stop")))
    base = tmp_path / "data" / "live"
    assert server.main(["--base-dir", str(base), "--enable-control"]) == 3
    assert server.DashboardHandler.control_enabled is True
    # <install>/dashboard_control_log.csv, not inside data/.
    assert server.DashboardHandler.control_log == str(tmp_path / "dashboard_control_log.csv")
    assert os.path.basename(os.path.dirname(server.DashboardHandler.control_log)) != "data"
    custom = tmp_path / "audit" / "controls.csv"
    assert server.main(["--base-dir", str(base), "--enable-control",
                        "--control-log", str(custom)]) == 3
    assert server.DashboardHandler.control_log == str(custom)
    monkeypatch.setattr(server.DashboardHandler, "control_enabled", False)


def test_control_log_redacts_and_survives_unwritable_path(tmp_path):
    from scripts.dashboard import control
    log = tmp_path / "log.csv"
    control.log_request(str(log), client="127.0.0.1", bot_id="b", action="stop",
                        result="error", detail=f"channel={FAKE_CHANNEL}")
    assert FAKE_CHANNEL not in log.read_text(encoding="utf-8")
    control.log_request(str(tmp_path / "missing" / "dir" / "log.csv"), client="x",
                        bot_id="b", action="stop", result="ok", detail="")   # no raise


# ── #212 review fixes ───────────────────────────────────────────────────

def test_stop_refused_when_position_changed_since_the_dialog(control_server):
    """The market-close warning came from a snapshot; a stale ack is refused."""
    url, base, _ = control_server
    real = base / "TMF00_real"
    _set_mode(real, "auto", position={"position_size": 1, "position_side": "LONG",
                                      "entry_price": 45000})
    status, body = _post(url, {"id": "TMF00_real", "action": "stop", "confirm": "real",
                               "position_ack": "flat"})
    assert status == 409 and "持倉" in body["message"]
    assert not (real / "STOP").exists()
    status, _ = _post(url, {"id": "TMF00_real", "action": "stop", "confirm": "real",
                            "position_ack": "LONG:1"})
    assert status == 200 and (real / "STOP").exists()


_CONTROL_FILES = ("STOP", "CONTROL", "mode_override.json")


def _assert_no_control_files(bot):
    for name in _CONTROL_FILES:
        assert not (bot / name).exists(), name


@pytest.mark.parametrize("bot_id,payload", [
    ("TMF00_alpha", {"action": "stop", "confirm": "alpha", "position_ack": "flat"}),
    ("TMF00_real", {"action": "paper", "confirm": "paper"}),
    ("TMF00_real", {"action": "stop", "confirm": "real", "position_ack": "flat"}),
])
def test_gui_bot_without_marker_is_refused_and_writes_nothing(control_server, bot_id, payload):
    """A GUI bot never polls STOP. Refusing must not leave an orphan file."""
    url, base, log = control_server
    bot = base / bot_id
    (bot / "headless.json").unlink()
    before = {p.name for p in bot.iterdir()}
    status, body = _post(url, {"id": bot_id, **payload})
    assert status == 409 and body["ok"] is False
    assert body["message"] == "GUI 機器人，請在程式中操作"
    _assert_no_control_files(bot)
    assert {p.name for p in bot.iterdir()} == before
    row = _log_rows(log)[-1]
    assert (row["bot"], row["action"], row["result"]) == (bot_id, payload["action"], "refused")
    assert row["detail"] == "GUI 機器人，請在程式中操作"


def test_live_headless_marker_allows_stop_and_paper(control_server):
    url, base, log = control_server
    status, body = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha",
                               "position_ack": "flat"})
    assert (status, body["ok"]) == (200, True)
    assert (base / "TMF00_alpha" / "STOP").is_file()
    assert not (base / "TMF00_alpha" / "CONTROL").exists()
    assert not (base / "TMF00_alpha" / "mode_override.json").exists()
    status, body = _post(url, {"id": "TMF00_real", "action": "paper", "confirm": "paper"})
    assert (status, body["ok"]) == (200, True)
    assert (base / "TMF00_real" / "mode_override.json").is_file()
    assert not (base / "TMF00_real" / "STOP").exists()
    assert not (base / "TMF00_real" / "CONTROL").exists()
    assert [r["result"] for r in _log_rows(log)] == ["accepted", "accepted"]


@pytest.mark.parametrize("bot_id,payload", [
    ("TMF00_alpha", {"action": "stop", "confirm": "alpha", "position_ack": "flat"}),
    ("TMF00_real", {"action": "paper", "confirm": "paper"}),
])
def test_stale_marker_with_dead_pid_is_refused(control_server, bot_id, payload):
    """The lock pid is alive; only the marker pid is dead. That is not headless."""
    from src.live.headless import write_headless_marker
    url, base, log = control_server
    bot = base / bot_id
    assert write_headless_marker(str(bot), pid=DEAD_PID, started_at="2026-10-29T21:00:00+08:00")
    status, body = _post(url, {"id": bot_id, **payload})
    assert status == 409 and body["ok"] is False
    assert body["message"] == "GUI 機器人，請在程式中操作"
    _assert_no_control_files(bot)
    assert _log_rows(log)[-1]["result"] == "refused"


@pytest.mark.parametrize("text", [
    "{",
    "[]",
    "{}",
    '{"pid": "4242", "started_at": "2026-10-29T21:00:00+08:00"}',
    '{"pid": 0, "started_at": "2026-10-29T21:00:00+08:00"}',
    '{"pid": 4242}',
    '{"started_at": "2026-10-29T21:00:00+08:00"}',
    '{"pid": true, "started_at": "2026-10-29T21:00:00+08:00"}',
])
def test_malformed_marker_is_refused(control_server, text):
    url, base, log = control_server
    bot = base / "TMF00_real"
    (bot / "headless.json").write_text(text, encoding="utf-8")
    for payload in ({"action": "stop", "confirm": "real", "position_ack": "flat"},
                    {"action": "paper", "confirm": "paper"}):
        status, body = _post(url, {"id": "TMF00_real", **payload})
        assert status == 409 and body["ok"] is False
        assert body["message"] == "GUI 機器人，請在程式中操作"
    _assert_no_control_files(bot)
    assert all(r["result"] == "refused" for r in _log_rows(log))


def test_gui_bot_with_a_wrong_confirm_still_says_gui(control_server):
    """The GUI refusal is decided before the typed-name check.

    Removing the marker check from ``check`` (and leaving it only in
    ``apply``) would report the name mismatch instead.
    """
    url, base, log = control_server
    bot = base / "TMF00_alpha"
    (bot / "headless.json").unlink()
    status, body = _post(url, {"id": "TMF00_alpha", "action": "stop",
                               "confirm": "not-the-name", "position_ack": "flat"})
    assert status == 409 and body["ok"] is False
    assert body["message"] == "GUI 機器人，請在程式中操作"
    _assert_no_control_files(bot)
    assert _log_rows(log)[-1]["detail"] == "GUI 機器人，請在程式中操作"


def test_live_pid_that_is_not_the_lock_pid_is_refused(control_server, monkeypatch):
    """A reused pid that is alive, but is not the process holding .lock."""
    from src.live.headless import write_headless_marker
    monkeypatch.setattr(snapshot, "pid_alive_strict",
                        lambda pid: pid in (ALIVE_PID, 7777))
    url, base, _ = control_server
    bot = base / "TMF00_alpha"
    assert write_headless_marker(str(bot), pid=7777, started_at="2026-10-29T21:00:00+08:00")
    status, body = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha",
                               "position_ack": "flat"})
    assert status == 409 and body["message"] == "GUI 機器人，請在程式中操作"
    _assert_no_control_files(bot)


def test_reused_pid_with_mismatched_creation_time_is_refused(control_server, monkeypatch):
    from datetime import datetime, timezone
    from src.live.headless import write_headless_marker
    monkeypatch.setattr(
        snapshot, "process_create_time",
        lambda pid: datetime(2020, 1, 1, tzinfo=timezone.utc))
    url, base, _ = control_server
    bot = base / "TMF00_real"
    assert write_headless_marker(
        str(bot), pid=ALIVE_PID, started_at="2026-10-29T21:00:00+08:00")
    status, body = _post(url, {"id": "TMF00_real", "action": "paper", "confirm": "paper"})
    assert status == 409 and body["message"] == "GUI 機器人，請在程式中操作"
    _assert_no_control_files(bot)
    # The same pid with a matching creation time is still headless.
    monkeypatch.setattr(
        snapshot, "process_create_time",
        lambda pid: datetime.fromisoformat("2026-10-29T21:00:00+08:00"))
    status, body = _post(url, {"id": "TMF00_real", "action": "paper", "confirm": "paper"})
    assert (status, body["ok"]) == (200, True)
    assert (bot / "mode_override.json").is_file()


def test_access_denied_is_refused(control_server, monkeypatch):
    """Strict liveness: a pid we cannot inspect is not a headless bot.

    The bot state still uses the loose helper (the fixture's ``_alive``),
    so the row stays RUNNING. Only the marker gate goes strict.
    """
    monkeypatch.setattr(snapshot, "pid_alive_strict", lambda pid: False)
    url, base, _ = control_server
    for bot_id, payload in (
            ("TMF00_alpha", {"action": "stop", "confirm": "alpha", "position_ack": "flat"}),
            ("TMF00_real", {"action": "paper", "confirm": "paper"})):
        status, body = _post(url, {"id": bot_id, **payload})
        assert status == 409 and body["message"] == "GUI 機器人，請在程式中操作"
        _assert_no_control_files(base / bot_id)


def test_headless_live_treats_a_raising_pid_check_as_not_live(tmp_path):
    from src.live.headless import write_headless_marker
    d = make_bot(tmp_path, lock_pid=ALIVE_PID)
    assert write_headless_marker(str(d), pid=ALIVE_PID, started_at="2026-10-29T21:00:00+08:00")

    def boom(pid):
        raise RuntimeError("probe failed")

    assert snapshot.headless_live(str(d), pid_alive_fn=boom) is False


def test_apply_refuses_a_gui_bot_without_writing(tmp_path):
    """The write path itself refuses. Removing the check in apply() writes STOP."""
    from scripts.dashboard import control
    bot = tmp_path / "TMF00_gui"
    bot.mkdir()
    for action in ("stop", "paper"):
        with pytest.raises(control.ControlRefused, match="GUI 機器人"):
            control.apply(action, str(bot), "127.0.0.1")
    _assert_no_control_files(bot)
    assert list(bot.iterdir()) == []


@pytest.mark.parametrize("bot_id,payload", [
    ("TMF00_alpha", {"action": "stop", "confirm": "alpha", "position_ack": "flat"}),
    ("TMF00_real", {"action": "paper", "confirm": "paper"}),
])
def test_apply_rechecks_the_marker_and_writes_nothing(control_server, monkeypatch,
                                                     bot_id, payload):
    """check() saw a live marker. apply() must read it again before writing."""
    from scripts.dashboard import control
    url, base, log = control_server
    bot = base / bot_id
    real_apply = control.apply

    def drop_marker_then_apply(action, bot_dir, client, **kwargs):
        os.remove(os.path.join(bot_dir, "headless.json"))
        return real_apply(action, bot_dir, client, **kwargs)

    monkeypatch.setattr(control, "apply", drop_marker_then_apply)
    status, body = _post(url, {"id": bot_id, **payload})
    assert status == 409 and body["ok"] is False
    assert body["message"] == "GUI 機器人，請在程式中操作"
    _assert_no_control_files(bot)
    assert _log_rows(log)[-1]["result"] == "refused"


def test_summary_headless_flag_follows_the_marker(tmp_path, monkeypatch):
    from src.live.headless import write_headless_marker
    # Creation time is unavailable here; the lock pid decides. The mismatch
    # test covers the clock when it can be read.
    monkeypatch.setattr(snapshot, "process_create_time", lambda pid: None)
    d = make_bot(tmp_path, lock_pid=os.getpid())

    def alive(pid):
        return pid == os.getpid()

    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=alive)["headless"] is False
    assert write_headless_marker(str(d), pid=os.getpid(), started_at="2026-10-29T21:00:00+08:00")
    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=alive)["headless"] is True
    assert write_headless_marker(str(d), pid=DEAD_PID, started_at="2026-10-29T21:00:00+08:00")
    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=alive)["headless"] is False
    (d / "headless.json").write_text("{", encoding="utf-8")
    assert snapshot.bot_summary(NOW, str(d), pid_alive_fn=alive)["headless"] is False


def test_fleet_reports_the_headless_marker(tmp_path, monkeypatch):
    """The page's flag comes from the API, judged with the real pid helper."""
    from src.live.headless import write_headless_marker
    monkeypatch.setattr(snapshot, "process_create_time", lambda pid: None)
    base = tmp_path / "live"
    alpha = make_bot(base, lock_pid=os.getpid())
    make_bot(base, name="TMF00_gui", lock_pid=os.getpid())
    assert write_headless_marker(
        str(alpha), pid=os.getpid(), started_at="2026-10-29T21:00:00+08:00")
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(base))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    try:
        url = f"http://127.0.0.1:{srv.server_address[1]}"
        fleet = json.loads(_get(url + "/api/fleet")[2])
        by_id = {b["id"]: b for b in fleet["bots"]}
        assert by_id["TMF00_alpha"]["headless"] is True
        assert by_id["TMF00_gui"]["headless"] is False
        detail = json.loads(_get(url + "/api/bot?id=TMF00_alpha")[2])
        assert detail["bot"]["headless"] is True
    finally:
        srv.shutdown()
        srv.server_close()


def test_page_disables_controls_unless_the_marker_is_live():
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    assert 'id="d-controls-hint"' in html
    from tests.test_dashboard_i18n import i18n_tables
    zh, _en = i18n_tables(html)
    assert 'data-i18n="ctrl.gui"' in html
    assert zh["ctrl.gui"] == "GUI 機器人，請在程式中操作"
    assert "const headless = !!b.headless;" in html
    # Hint is hidden only for a live headless bot. Removing this line
    # leaves the hint up on a headless bot (or hides it on a GUI bot).
    assert '$("d-controls-hint").hidden = headless;' in html
    assert "!headless || !!p.stop" in html
    assert ("!headless || !!(p.stop || p.mode || p.request || checkingNow(p.result))"
            in html)


def test_hung_bot_is_refused(control_server):
    url, base, _ = control_server
    hb = base / "TMF00_alpha" / "heartbeat.json"
    data = json.loads(hb.read_text())
    data["ts"] -= 3600
    hb.write_text(json.dumps(data))
    status, body = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha",
                               "position_ack": "flat"})
    assert status == 409 and "卡住" in body["message"]
    assert not (base / "TMF00_alpha" / "STOP").exists()


@pytest.mark.parametrize("origin,code", [
    ("http://localhost:5678", 403),      # same host, other port
    ("https://{host}", 403),             # other scheme
    ("null", 403),                       # sandboxed / file:// page
    ("http://{host}", 200),              # this page
])
def test_origin_must_be_exactly_this_page(control_server, origin, code):
    url, base, _ = control_server
    host = url.split("://", 1)[1]
    status, _ = _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha",
                            "position_ack": "flat"},
                      headers={"Origin": origin.format(host=host)})
    assert status == code
    assert (base / "TMF00_alpha" / "STOP").exists() is (code == 200)


def test_every_rejected_request_is_audited(control_server):
    url, _, log = control_server
    _post(url, {"id": "nope", "action": "stop", "confirm": "x"})                  # unknown bot
    _post(url, {"id": "TMF00_alpha", "action": "stop", "confirm": "alpha"},
          headers={"X-Dashboard-Control": ""})                                     # 403
    _post(url, None, raw=b"{bad")                                                  # 400
    results = [r["result"] for r in _log_rows(log)]
    assert results == ["refused", "forbidden", "bad request"]


def test_audit_log_neutralises_spreadsheet_formulas(tmp_path):
    from scripts.dashboard import control
    log = tmp_path / "log.csv"
    control.log_request(str(log), client="127.0.0.1", bot_id="=HYPERLINK(1)",
                        action="+cmd", result="refused", detail="@x")
    rows = _log_rows(log)
    assert rows[0]["bot"] == "'=HYPERLINK(1)" and rows[0]["action"] == "'+cmd"
    assert rows[0]["detail"] == "'@x"


def test_unwritable_audit_log_is_reported(tmp_path, capsys):
    from scripts.dashboard import control
    control.log_request(str(tmp_path), client="c", bot_id="b", action="stop",
                        result="accepted", detail="d")
    assert "control log" in capsys.readouterr().err


def test_flip_pause_is_labelled_as_a_switch_lock_not_a_trading_halt():
    """The flip-counter pause freezes trend ENTRIES (switching legs); the
    active leg keeps trading. A bare 「⏸ 暫停」 beside 多方 read as a halt."""
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    assert "⏸ 暫停" not in html
    from tests.test_dashboard_i18n import i18n_tables
    zh, _en = i18n_tables(html)
    assert zh["regime.lock"] == "🔒 方向鎖定"
    assert "暫停" not in zh["regime.lock"]
    helper = html[html.index("function pauseInfo"):]
    helper = helper[:helper.index("\n}\n")]
    assert 't("regime.pause_title"' in helper
    assert "照常交易" in zh["regime.pause_title"]    # says the leg still trades
    assert "until_session - p.session_count" in helper   # nights left, not a raw index
    assert "pauseInfo(rg.pause)" in html and "pauseInfo(r.pause)" in html


def test_loss_status_paused_shows_the_badge_and_the_numbers():
    view = snapshot.loss_status({
        "loss_paused": True, "loss_net": -21340, "loss_limit": 20000,
    })
    assert view["paused"] is True
    assert view["badge"] == "PAUSED"
    assert view["title"] == "Daily loss limit reached"
    assert view["text"] == "net -21,340 / limit 20,000"


def test_loss_status_not_paused_has_no_badge():
    view = snapshot.loss_status({
        "loss_paused": False, "loss_net": -10, "loss_limit": 10000,
    })
    assert view["paused"] is False
    assert view["badge"] == ""
    assert view["title"] == ""
    assert view["text"] == "net -10 / limit 10,000"


def test_loss_status_limit_zero_is_off():
    view = snapshot.loss_status({
        "loss_paused": False, "loss_net": -100, "loss_limit": 0,
    })
    assert view["badge"] == ""
    assert view["text"] == "net -100 / limit off"


def test_loss_status_missing_fields_shows_nothing():
    assert snapshot.loss_status(None) is None
    assert snapshot.loss_status({}) is None
    assert snapshot.loss_status({"ts": 1, "pid": 2}) is None
    assert snapshot.loss_status("older-heartbeat") is None


def test_fleet_row_reads_the_loss_pause_from_the_heartbeat(tmp_path):
    d = make_bot(tmp_path)
    hb = json.loads((d / "heartbeat.json").read_text(encoding="utf-8"))
    hb.update({"loss_paused": True, "loss_net": -21340, "loss_limit": 20000})
    (d / "heartbeat.json").write_text(json.dumps(hb), encoding="utf-8")
    row = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
    assert row["loss"]["badge"] == "PAUSED"
    assert row["loss"]["text"] == "net -21,340 / limit 20,000"
    bare = make_bot(tmp_path, name="TX00_plain")
    assert snapshot.bot_summary(NOW, str(bare), pid_alive_fn=_alive)["loss"] is None


def test_fleet_page_renders_the_paused_badge_on_the_bot_row():
    html = open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()
    assert "function lossBadge" in html
    assert 'class: "chip loss-paused"' in html
    assert "Daily loss limit reached" in html
    assert "lossBadge(b.loss)" in html
    assert "lossText(b.loss)" in html


# ── coordinator sleeves: the page agrees with the corrected row (#432) ──

def _page_function(html: str, name: str) -> str:
    start = html.index(f"function {name}(")
    return html[start:html.index("\n}\n", start) + 2]


def _sleeve_page_view(bots):
    """Run the page's 實單機器人 count, stop-dialog warning and stale badge.

    The expressions are cut from the shipped index.html and run under
    node against the fleet API rows, so a page that went back to reading
    anything but the corrected ``trading_mode`` / ``position`` fails here.
    """
    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable — cannot execute the page's fleet logic")
    html = _index_html()
    # The fleet table's 實單 section: its bots, and the count in its title.
    tile = re.search(r'const real = (bots\.filter\(\(b\) => maybeReal\(b\.trading_mode\)\)), paper = ', html)
    assert 'section(t("fleet.sect_real", {p0: real.length}), real,' in html
    real = re.search(r'const real = (b\.trading_mode !== "paper");', html)
    assert tile and real, "could not extract the real-bot tile or the stop-dialog rule"
    assert "if (real && b.position) body.push(" in html
    assert 'if (b.session_stale) body.push(el("p", { class: "warn" }, t("dlg.stale",' in html
    assert "modeBadge(b.trading_mode), staleBadge(b), lossBadge(b.loss)" in html
    assert ('$("d-mode").replaceChildren(modeBadge(b.trading_mode), '
            'staleBadge(b) || "");') in html
    prog = "\n".join([
        "function t(key, params) { return key + (params ? JSON.stringify(params) : ''); }",
        "function mapLabel(table, key) { return key; }",
        "const SIDE = {};",
        "function el(tag, props, ...kids) {",
        "  return {tag, props: props || {},",
        "          kids: kids.filter((k) => k !== null && k !== undefined)};",
        "}",
        _page_function(html, "isRealMode"),
        _page_function(html, "maybeReal"),
        _page_function(html, "signedLots"),
        _page_function(html, "staleText"),
        _page_function(html, "staleBadge"),
        "const bots = JSON.parse(process.argv[1]);",
        f"const realBots = {tile.group(1)}.length;",
        "const rows = {};",
        "for (const b of bots) {",
        f"  const real = {real.group(1)};",
        "  rows[b.id] = {warn: !!(real && b.position), badge: staleBadge(b)};",
        "}",
        "console.log(JSON.stringify({realBots, rows}));",
    ])
    run = subprocess.run([node, "-e", prog, json.dumps(bots)],
                         capture_output=True, text=True, encoding="utf-8",
                         timeout=30)
    assert run.returncode == 0, run.stderr
    return json.loads(run.stdout)


def test_real_bot_tile_and_stop_warning_follow_the_book(tmp_path):
    from tests.test_sleeve_readside import NOW_1207, _incident
    _incident(tmp_path)
    bots = snapshot.fleet(NOW_1207, str(tmp_path), pid_alive_fn=lambda _pid: True)["bots"]
    page = _sleeve_page_view(bots)
    # Before: ShortOnly's session said paper, so the tile read 1, and it
    # said SHORT 1, so the page showed a phantom short with live P&L.
    assert page["realBots"] == 2
    short = page["rows"]["TMF00_ShortOnly"]
    assert short["warn"] is False                 # flat in the book: nothing to close
    assert short["badge"]["kids"] == ["sleeve.stale"]
    assert short["badge"]["props"]["class"] == "chip s-warn"
    title = short["badge"]["props"]["title"]
    assert "sleeve.stale_pos" in title and "sleeve.stale_trades" in title
    assert "sleeve.today_missing" not in title    # the +4,500 is in today's figure
    assert page["rows"]["TMF00_DEPV2"] == {"warn": False, "badge": None}


def test_stop_warning_uses_the_book_position_of_a_stale_flat_session(tmp_path):
    from tests.test_sleeve_readside import NOW_1207, _book, _session, _sleeve
    _session(tmp_path / "TMF00_late", size=0, bot_name="late",
             saved_at="2026-12-07T09:00:00")
    _book(tmp_path, [_sleeve("late", "real", -1)], net=-1, avg=44000,
          updated_at="2026-12-07T14:10:00+08:00")
    bots = snapshot.fleet(NOW_1207, str(tmp_path), pid_alive_fn=lambda _pid: True)["bots"]
    page = _sleeve_page_view(bots)
    assert page["realBots"] == 1
    assert page["rows"]["TMF00_late"]["warn"] is True


def test_paper_portfolio_counts_no_real_bot(tmp_path):
    from tests.test_sleeve_readside import NOW_1207, _incident
    _incident(tmp_path, portfolio_mode="paper")
    bots = snapshot.fleet(NOW_1207, str(tmp_path), pid_alive_fn=lambda _pid: True)["bots"]
    assert {b["trading_mode"] for b in bots} == {"paper"}
    page = _sleeve_page_view(bots)
    assert page["realBots"] == 0
    assert not any(row["warn"] for row in page["rows"].values())


def test_session_today_missing_note_when_the_close_time_is_unknown(tmp_path):
    from tests.test_sleeve_readside import NOW_1207, _incident
    _incident(tmp_path, short_saved="2026-12-03T10:00:00")
    bots = snapshot.fleet(NOW_1207, str(tmp_path), pid_alive_fn=lambda _pid: True)["bots"]
    title = _sleeve_page_view(bots)["rows"]["TMF00_ShortOnly"]["badge"]["props"]["title"]
    assert 'sleeve.today_missing{"p0":1}' in title


def test_per_bot_row_carries_no_sleeve_fields(tmp_path):
    d = make_bot(tmp_path, position={"position_size": 1, "position_side": "LONG",
                                     "entry_price": 45000})
    row = snapshot.bot_summary(NOW, str(d), pid_alive_fn=_alive)
    assert row["session_stale"] is False and row["sleeve"] is None
    assert row["position"]["source"] == "session"
    broken = snapshot._broken_bot(str(d), ValueError("x"))
    assert broken["session_stale"] is False and broken["sleeve"] is None


def _netted_book(tmp_path, *, session_real, paper_pos=0):
    """12/09: ShortOnly's own entry filled 38,531; netting left the book
    average at 38,530 (DEPV2's 10:46 exit order). DEPV2 is flat now."""
    from tests.test_sleeve_readside import _book, _session, _sleeve
    bot = _session(tmp_path / "TMF00_ShortOnly", side="SHORT", sim=38535,
                   real=session_real, bot_name="ShortOnly")
    _session(tmp_path / "TMF00_DEPV2", size=0, bot_name="DEPV2")
    _book(tmp_path, [
        _sleeve("ShortOnly", "real", -1),
        _sleeve("DEPV2", "real", 0),
        _sleeve("PaperShadow", "paper", paper_pos),
    ], net=-1, avg=38530)
    return bot


def _sleeve_entry(tmp_path, bot):
    from src.live import headless as hl
    pos = snapshot.bot_summary(NOW, str(bot), pid_alive_fn=_alive)["position"]
    listed = hl.bot_info(str(tmp_path), "TMF00", "ShortOnly").position
    return pos["real_entry_price"], pos["unrealized"], listed


def test_sleeve_own_real_entry_beats_the_netted_book_average(tmp_path):
    bot = _netted_book(tmp_path, session_real=38531)
    real, unrealized, listed = _sleeve_entry(tmp_path, bot)
    assert real == 38531
    # last close in the fixture bars is 45,000
    assert unrealized == (45000 - 38531) * -1 * 10
    assert listed == "SHORT @ 38,531"


def test_sleeve_without_a_real_entry_falls_back_to_the_book_average(tmp_path):
    bot = _netted_book(tmp_path, session_real=0)
    real, _unrealized, listed = _sleeve_entry(tmp_path, bot)
    assert real == 38530
    assert listed == "SHORT @ 38,530"


@pytest.mark.parametrize("session_real,expected", [(38531, 38531), (0, 38530)])
@pytest.mark.parametrize("paper_pos", [-1, 1])
def test_a_paper_sleeve_position_does_not_change_the_entry(
        tmp_path, session_real, expected, paper_pos):
    bot = _netted_book(tmp_path, session_real=session_real, paper_pos=paper_pos)
    assert _sleeve_entry(tmp_path, bot)[0] == expected


def test_two_real_holders_keep_the_session_entry(tmp_path):
    # The account average belongs to both real sleeves: never shown as
    # either one's entry.
    from tests.test_sleeve_readside import _book, _session, _sleeve
    bot = _session(tmp_path / "TMF00_ShortOnly", side="SHORT", sim=38535,
                   real=0, bot_name="ShortOnly")
    _book(tmp_path, [_sleeve("ShortOnly", "real", -1),
                     _sleeve("Other", "real", -1)], net=-2, avg=38530)
    pos = snapshot.bot_summary(NOW, str(bot), pid_alive_fn=_alive)["position"]
    assert pos["real_entry_price"] == 0


def _cache_get(cache, key, build, timeout=1.0):
    """``cache.get`` on a daemon thread. Fails if it is still blocked."""
    box = {}

    def run():
        try:
            box["body"] = cache.get(key, build)
        except Exception as exc:  # noqa: BLE001 — the assertion reports it
            box["err"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    worker.join(timeout)
    assert not worker.is_alive(), f"get({key!r}) still blocked after {timeout}s"
    if "err" in box:
        raise box["err"]
    return box["body"]


def test_cache_other_keys_are_not_blocked_by_a_slow_build():
    """A fleet rebuild in progress must not stall news or portfolio."""
    cache = server._Cache(30.0)
    started = threading.Event()
    release = threading.Event()

    def slow_fleet():
        started.set()
        assert release.wait(2.0)
        return b"fleet"

    holder = {}

    def run_fleet():
        try:
            holder["body"] = cache.get("fleet", slow_fleet)
        except Exception as exc:  # noqa: BLE001
            holder["err"] = exc

    worker = threading.Thread(target=run_fleet, daemon=True)
    worker.start()
    assert started.wait(2.0)
    try:
        assert _cache_get(cache, "news:pulse", lambda: b"news") == b"news"
        assert _cache_get(cache, "portfolio", lambda: b"port") == b"port"
    finally:
        release.set()
        worker.join(2.0)
    assert holder.get("body") == b"fleet"
    assert "err" not in holder


def test_cache_same_missing_key_builds_once():
    cache = server._Cache(30.0)
    entered = threading.Event()
    release = threading.Event()
    calls = []

    def build():
        calls.append(1)
        entered.set()
        assert release.wait(2.0)
        return b"once"

    results = []
    errors = []

    def run():
        try:
            results.append(cache.get("k", build))
        except Exception as exc:  # noqa: BLE001
            errors.append(exc)

    workers = [threading.Thread(target=run, daemon=True) for _ in range(2)]
    for worker in workers:
        worker.start()
    assert entered.wait(2.0)
    release.set()
    for worker in workers:
        worker.join(2.0)
        assert not worker.is_alive()
    assert errors == []
    assert calls == [1]
    assert sorted(results) == [b"once", b"once"]


def test_cache_raising_build_stores_nothing_and_the_next_get_rebuilds():
    cache = server._Cache(30.0)

    def boom():
        raise RuntimeError("nope")

    with pytest.raises(RuntimeError, match="nope"):
        cache.get("k", boom)
    assert cache._items == {}
    assert "k" in cache._key_locks
    assert _cache_get(cache, "k", lambda: b"ok") == b"ok"
    assert cache._items["k"][1] == b"ok"


def test_cache_clear_during_build_drops_the_result_and_the_next_get_rebuilds():
    cache = server._Cache(30.0)
    started = threading.Event()
    release = threading.Event()

    def build():
        started.set()
        assert release.wait(2.0)
        return b"built"

    holder = {}

    def run():
        try:
            holder["body"] = cache.get("k", build)
        except Exception as exc:  # noqa: BLE001
            holder["err"] = exc

    worker = threading.Thread(target=run, daemon=True)
    worker.start()
    assert started.wait(2.0)
    cache.clear()
    assert "k" in cache._key_locks
    release.set()
    worker.join(2.0)
    assert not worker.is_alive()
    assert holder.get("body") == b"built"
    assert "err" not in holder
    assert "k" not in cache._items
    calls = []

    def rebuild():
        calls.append(1)
        return b"next"

    assert cache.get("k", rebuild) == b"next"
    assert calls == [1]
    assert cache._items["k"][1] == b"next"


def test_cache_ttl_hit_skips_build_and_zero_ttl_never_hits():
    cache = server._Cache(60.0)
    calls = []

    def build():
        calls.append(1)
        return b"a"

    assert cache.get("k", build) == b"a"
    assert cache.get("k", build) == b"a"
    assert calls == [1]

    zero = server._Cache(0)
    zcalls = []

    def zbuild():
        zcalls.append(1)
        return b"z"

    assert zero.get("k", zbuild) == b"z"
    assert zero.get("k", zbuild) == b"z"
    assert zcalls == [1, 1]


def test_cache_evicts_when_more_than_64_keys_are_stored():
    cache = server._Cache(60.0)
    for i in range(64):
        body = str(i).encode()
        assert cache.get(str(i), lambda body=body: body) == body
    assert len(cache._items) == 64
    assert cache.get("64", lambda: b"64") == b"64"
    assert set(cache._items) == {"64"}
    assert len(cache._key_locks) <= server.CACHE_MAX_KEYS
    calls = []

    def rebuild():
        calls.append(1)
        return b"again"

    assert cache.get("0", rebuild) == b"again"
    assert calls == [1]
