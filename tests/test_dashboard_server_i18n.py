"""Server language for the dashboard (PR-395b, issue #395).

``?lang=en|zh`` on the GET API, and ``lang`` in the ``POST /api/control``
body, select the label table. Absent or unknown lang is zh, and that
response stays the same text the page returned before this change.
The real-order confirm token stays ``實單``.
"""

from __future__ import annotations

import json
import re
import threading
import urllib.error
import urllib.request
from datetime import timedelta
from pathlib import Path

import pytest

from scripts.dashboard import bridge_panels as bp
from scripts.dashboard import chips_trend, control, news_pulse, server, snapshot, workflows as wf
from scripts.dashboard.snapshot import mode_request_path
from src.regime.switch_logic import upcoming_night_session
from tests.test_dashboard import NOW, _alive
from tests.test_dashboard_bridge_panels import iso, put, reader
from tests.test_dashboard_votes import TONIGHT, _news_bot, make_bridge

_CJK = re.compile(r"[\u4e00-\u9fff]")
_ACK = "實單"
_PH = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


def _no_cjk(text: str) -> bool:
    return _CJK.search(text.replace(_ACK, "")) is None


def _walk_cjk(obj, allow_keys=()):
    """``(path, text)`` for CJK outside ``allow_keys`` and the 實單 token."""
    bad = []

    def walk(node, path):
        if isinstance(node, dict):
            for key, value in node.items():
                if key in allow_keys:
                    continue
                walk(value, f"{path}.{key}")
        elif isinstance(node, list):
            for i, value in enumerate(node):
                walk(value, f"{path}[{i}]")
        elif isinstance(node, str) and not _no_cjk(node):
            bad.append((path, node))

    walk(obj, "")
    return bad


def _http(monkeypatch, tmp_path, *, ttl, control_on=False, news_paths=None):
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(tmp_path))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(ttl))
    monkeypatch.setattr(server.DashboardHandler, "control_enabled", control_on)
    monkeypatch.setattr(server.DashboardHandler, "control_log", str(tmp_path / "control.csv"))
    monkeypatch.setattr(server.DashboardHandler, "news_paths", news_paths)
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    url = f"http://127.0.0.1:{srv.server_address[1]}"
    return srv, url


def _get(url):
    with urllib.request.urlopen(url, timeout=10) as r:
        return r.read()


def _post(url, payload, query=""):
    req = urllib.request.Request(
        url + "/api/control" + query, method="POST",
        headers={"Content-Type": "application/json", "X-Dashboard-Control": "1"},
        data=json.dumps(payload).encode())
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read())
    except urllib.error.HTTPError as exc:
        return exc.code, json.loads(exc.read())


def test_i18n_tables_match_keys_and_placeholders_and_english_has_no_cjk():
    from scripts.dashboard.i18n import EN, ZH, T, norm_lang

    assert set(ZH) == set(EN)
    assert ZH and EN
    for key in ZH:
        assert _PH.findall(ZH[key]) == _PH.findall(EN[key]), key
        assert _no_cjk(EN[key]), key
    # The only English string that still contains the confirm token.
    assert [k for k, v in EN.items() if _ACK in v] == ["ctrl.auto_ack"]
    assert _ACK in ZH["ctrl.auto_ack"]
    assert norm_lang(None) == norm_lang("") == norm_lang("fr") == norm_lang("EN") == "zh"
    assert norm_lang("en") == "en" and norm_lang("zh") == "zh"
    assert T("zh", "wf.status.off") == T(None, "wf.status.off") == "未部署"
    assert T("en", "wf.status.off") == "Not deployed"
    assert T("zh", "ctrl.gui") == "GUI 機器人，請在程式中操作"
    assert T("en", "ctrl.loss_limit", cap="20,000") == (
        "Enter a valid daily loss limit (1–20,000 TWD)")
    assert T("zh", "ctrl.loss_limit", cap="20,000") == (
        "請輸入有效的每日虧損上限（1–20,000 新台幣）")


def test_language_caches_are_separate_and_unknown_lang_is_zh(tmp_path, monkeypatch):
    """An en request after a zh one returns en. A later zh request is still zh."""
    calls = []
    real = wf.workflows

    def wrapped(*args, **kwargs):
        calls.append(kwargs.get("lang"))
        return real(*args, **kwargs)

    monkeypatch.setattr(wf, "workflows", wrapped)
    bridge = tmp_path / "bridge"
    bridge.mkdir()
    paths = {"signal_path": str(bridge / "signal.json"),
             "regime_vote_path": str(bridge / "regime_vote.json"),
             "rss_state_file": str(bridge / "rss_state.json"),
             "events_path": str(bridge / "events.json")}
    srv, url = _http(monkeypatch, tmp_path, ttl=60, news_paths=paths)
    try:
        plain = _get(url + "/api/workflows")
        assert calls == ["zh"]
        same = _get(url + "/api/workflows?lang=zh")
        unknown = _get(url + "/api/workflows?lang=")
        bogus = _get(url + "/api/workflows?lang=fr")
        assert plain == same == unknown == bogus
        assert "未部署" in plain.decode("utf-8")
        calls.clear()
        en = _get(url + "/api/workflows?lang=en")
        assert calls == ["en"]
        text = en.decode("utf-8")
        assert "Not deployed" in text and "Manual signal" in text
        assert _walk_cjk(json.loads(text), allow_keys=("host", "data_hosts")) == []
        calls.clear()
        again = _get(url + "/api/workflows")
        assert calls == []
        assert again == plain
        assert "未部署" in again.decode("utf-8")
    finally:
        srv.shutdown()
        srv.server_close()


def test_server_cache_keys_for_translated_payloads_include_lang():
    text = Path(server.__file__).read_text(encoding="utf-8")
    for snippet in (
        'f"bot:{bot_id}:{lang}"',
        'f"news-pulse:{lang}"',
        'f"chips-trend:{symbol}:{lang}"',
        'f"workflows:{lang}"',
    ):
        assert snippet in text, snippet
    # No translated labels, so this key stays what it is today.
    assert 'self.cache.get("fleet"' in text
    assert 'self.cache.get(f"fleet:' not in text


def test_workflows_and_panels_and_votes_in_english_have_no_cjk(tmp_path):
    bridge = tmp_path / "n8n-bridge"
    bridge.mkdir()
    now = NOW
    put(bridge / "crossmarket_quotes.json", {
        "version": 1, "asof": iso(now),
        "quorum": {"direction": "trending-down", "up": [], "down": ["SOXX"], "min_symbols": 2},
        "last_fired": {"at": iso(now), "what": ["signal-down", "not-a-label"]},
        "quotes": {
            "SOXX": {"tier": "signal", "pct": -3.0, "price": 97, "prev_close": 100,
                     "fresh": False, "stale_reason": "fetch_failed", "age_s": 10,
                     "down": -2.0, "up": 2.0, "vote_down": -2.0, "vote_up": 2.0},
            "ZZZ": {"tier": "alert", "pct": 0.1, "fresh": False,
                    "stale_reason": "operator note", "age_s": 10},
        },
    })
    put(bridge / ".chips_state.json", {
        "last_check": iso(now), "last_result": "flat",
        "daily": {"20260828": {
            "net_oi": 10, "delta_oi": 6000, "equity_net": 1, "final": True,
            "decision": "trending-up", "reason": "strong: |ΔOI| >= 5,000",
            "session": "2026-08-28|NIGHT",
        }},
    })
    paths = {"signal_path": str(bridge / "signal.json"),
             "regime_vote_path": str(bridge / "regime_vote.json"),
             "rss_state_file": str(bridge / "rss.json"),
             "events_path": str(bridge / "events.json")}
    zh = bp.crossmarket(now, paths, reader)
    en = bp.crossmarket(now, paths, reader, lang="en")
    assert zh["groups"][0]["label"] == "訊號層"
    assert en["groups"][0]["label"] == "Signal tier"
    assert en["groups"][0]["rows"][0]["name"] == "SOX ETF"
    assert en["groups"][0]["rows"][0]["stale_label"] == "Fetch failed"
    # Unknown symbols and unknown stale reasons stay data.
    zzz = en["groups"][1]["rows"][0]
    assert zzz["symbol"] == "ZZZ" and zzz["name"] == "ZZZ"
    assert zzz["stale_label"] == "operator note"
    assert en["last_fired"]["labels"][0] == "Signal tier down (risk_off)"
    assert en["last_fired"]["labels"][1] == "not-a-label"
    assert _walk_cjk(en) == []

    zh_chips = bp.chips(now, paths, reader)
    en_chips = bp.chips(now, paths, reader, lang="en")
    assert zh_chips["days"][0]["decision_label"] == "偏多投票"
    assert zh_chips["days"][0]["reason_zh"].startswith("ΔOI 達 5,000")
    assert en_chips["days"][0]["decision_label"] == "Bullish vote"
    assert _walk_cjk(en_chips, allow_keys=("last_result", "reason")) == []
    assert bp.reason_zh("something new", "en") == "something new"
    assert bp.reason_zh("backfill: recorded later").startswith("回補資料")

    out = wf.workflows(now, paths, reader, host="pc")
    out_en = wf.workflows(now, paths, reader, host="pc", lang="en")
    assert [r["name"] for r in out["rows"]] == ["行事曆", "跨市場報價", "RSS 新聞評分",
                                                "籌碼（外資未平倉）", "手動訊號"]
    assert out_en["rows"][4]["status_label"] == "Not deployed"
    assert out_en["rows"][4]["note"].startswith("This host has no n8n")
    assert _walk_cjk(out_en, allow_keys=("host", "data_hosts")) == []

    days = chips_trend.build_days(
        {"20260828": {"net_oi": 10, "delta_oi": 6000, "equity_net": 1, "final": True,
                      "decision": "trending-down",
                      "reason": "futures vs equity contradiction (likely institutional hedging) — no vote"}},
        lang="en")
    assert days[0]["decision_label"] == "Bearish vote"
    assert _no_cjk(days[0]["reason_zh"])
    assert chips_trend.build_days(
        {"20260828": {"net_oi": 1, "delta_oi": 1, "decision": "", "reason": "nope"}})[0]["decision_label"] == "不投票"


def test_vote_detail_english_labels_and_zh_unchanged(tmp_path):
    paths = make_bridge(tmp_path, votes=[("W3", "trending-down", TONIGHT)])
    d = _news_bot(tmp_path)
    zh = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive, news_paths=paths)["regime"]["vote_status"]
    en = snapshot.bot_detail(NOW, str(d), pid_alive_fn=_alive, news_paths=paths, lang="en")["regime"]["vote_status"]
    by_zh = {s["source"]: s for s in zh["sources"]}
    by_en = {s["source"]: s for s in en["sources"]}
    assert by_zh["W3"]["label"] == "W3 RSS 新聞"
    assert by_en["W2"]["label"] == "W2 cross-market"
    assert by_en["W3"]["label"] == "W3 RSS news"
    assert by_en["W4"]["label"] == "W4 positioning"
    assert "加速" in zh["consumed"] and "accelerated" not in zh["consumed"]
    assert "accelerated confirm" in en["consumed"]
    assert _walk_cjk(en, allow_keys=("context", "error", "reason", "event_name")) == []

    classify_at = upcoming_night_session(NOW).close_dt - timedelta(minutes=2)
    fired = (classify_at - timedelta(hours=10)).isoformat()
    counts, why = snapshot._vote_will_count(
        {"fired_at": fired, "source": "W2"}, {"W2": 4.0}, classify_at, lang="en")
    assert counts is False and _no_cjk(why) and "will not count" in why
    _, why_zh = snapshot._vote_will_count(
        {"fired_at": fired, "source": "W2"}, {"W2": 4.0}, classify_at)
    assert why_zh.startswith("分類時已超過 4 小時") and "將不計入" in why_zh


def test_expired_calendar_line(tmp_path):
    path = tmp_path / "events.json"
    path.write_text(json.dumps({
        "version": 1,
        "events": [{"date": "2020-01-02", "name": "Old CPI", "severity": "high",
                    "sessions": ["NIGHT"]}],
    }), encoding="utf-8")
    zh = news_pulse._events(NOW, str(path), reader)
    en = news_pulse._events(NOW, str(path), reader, lang="en")
    assert zh["error"] == "日曆 1 筆事件皆已過期"
    assert en["error"] == "Calendar: all 1 events are past"
    assert en["items"] == []


def _summary(**kw):
    base = {"state": "RUNNING", "bot_name": "alpha", "trading_mode": "paper",
            "supports_mode_request": True, "position": None}
    base.update(kw)
    return base


def test_control_messages_translate_and_real_ack_stays(tmp_path, monkeypatch):
    assert control.REAL_ACK == "實單"
    monkeypatch.setattr(snapshot, "headless_live", lambda *a, **k: True)
    pending = {"stop": False, "mode": None, "request": None, "result": {}}
    monkeypatch.setattr(control, "pending", lambda d: pending)
    bot = tmp_path / "bot"
    bot.mkdir()
    opted = control.LiveSwitchPolicy(allow_live_override=True, opt_in=("alpha",))
    closed = control.LiveSwitchPolicy(allow_live_override=False, opt_in=())
    cap = opted.cap_for("alpha")

    cases = [
        ("nope", _summary(), {}, "", "", None, "", "不支援的操作"),
        ("stop", _summary(state="HUNG"), {}, "alpha", "flat", None, "",
         "機器人主程式卡住，不會讀取控制指令"),
        ("stop", _summary(state="STOPPED"), {}, "alpha", "flat", None, "",
         "機器人目前沒有在執行"),
        ("stop", _summary(), {"stop": True}, "alpha", "flat", None, "",
         "已送出停止指令，等待機器人停止中"),
        ("paper", _summary(), {"request": "paper"}, "paper", "", None, "",
         "已有模式切換請求處理中，請等待結果"),
        ("paper", _summary(), {"mode": "paper"}, "paper", "", None, "",
         "已有模式切換等待套用"),
        ("stop", _summary(), {}, "nope", "flat", None, "",
         "請輸入機器人名稱以確認停止"),
        ("stop", _summary(), {}, "alpha", "LONG:1", None, "",
         "持倉狀態已改變，請重新開啟停止視窗確認"),
        ("auto", _summary(state="LAGGING"), {}, "alpha", "flat", 1000, "實單",
         "只有運作中的機器人才可切換實單"),
        ("auto", _summary(supports_mode_request=False), {}, "alpha", "flat", 1000, "實單",
         "此機器人的版本不支援即時切換實單，請先更新機器人"),
        ("auto", _summary(), {}, "alpha", "flat", 1000, "REAL",
         "請輸入機器人名稱與「實單」以確認"),
        ("auto", _summary(), {}, "alpha", "flat", 0, "實單",
         f"請輸入有效的每日虧損上限（1–{cap:,} 新台幣）"),
        ("auto", _summary(trading_mode="auto"), {}, "alpha", "flat", 1000, "實單",
         "已經是實單模式"),
        ("auto", _summary(position={"side": "LONG", "size": 1}), {}, "alpha", "flat", 1000, "實單",
         "目前有模擬持倉，請等部位平倉後再切換"),
        ("paper", _summary(), {}, "", "", None, "", "缺少確認"),
        ("paper", _summary(), {}, "paper", "", None, "", "已經是模擬模式"),
        ("paper", _summary(trading_mode="auto", position={"side": "SHORT", "size": 1}), {},
         "paper", "", None, "",
         "目前有持倉，機器人會拒絕切換；請等部位平倉後再試"),
    ]
    for action, summary, pend, confirm, pos, loss, ack, zh in cases:
        pending.clear()
        pending.update({"stop": False, "mode": None, "request": None, "result": {}, **pend})
        with pytest.raises(control.ControlRefused) as ei:
            control.check(action, summary, str(bot), confirm, pos, loss, ack,
                          policy=opted, lang="zh")
        assert str(ei.value) == zh
        with pytest.raises(control.ControlRefused) as ei:
            control.check(action, summary, str(bot), confirm, pos, loss, ack,
                          policy=opted, lang="en")
        msg = str(ei.value)
        assert msg != zh
        assert _no_cjk(msg), msg
        if ack == "REAL":
            assert _ACK in msg

    # Not opted in, and the override switch, are their own policies.
    pending.clear()
    pending.update({"stop": False, "mode": None, "request": None, "result": {}})
    with pytest.raises(control.ControlRefused) as ei:
        control.check("auto", _summary(), str(bot), "alpha", "flat", 1000, "實單",
                      policy=control.LiveSwitchPolicy(True, ()), lang="zh")
    assert str(ei.value) == "此機器人未在設定中允許切換實單"
    with pytest.raises(control.ControlRefused) as ei:
        control.check("auto", _summary(), str(bot), "alpha", "flat", 1000, "實單",
                      policy=closed)
    assert str(ei.value) == "設定 allow_live_override 為關閉，拒絕切換實單"
    with pytest.raises(control.ControlRefused) as ei:
        control.check("auto", _summary(), str(bot), "alpha", "flat", 1000, "實單",
                      policy=closed, lang="en")
    assert _no_cjk(str(ei.value)) and str(ei.value) != "設定 allow_live_override 為關閉，拒絕切換實單"

    # The token itself is still the only one that passes. LIVE does not.
    with pytest.raises(control.ControlRefused):
        control.check("auto", _summary(), str(bot), "alpha", "flat", 1000, "LIVE",
                      policy=opted, lang="en")
    assert control.check("auto", _summary(), str(bot), "alpha", "flat", 1000, "實單",
                         policy=opted, lang="en") is None

    monkeypatch.setattr(snapshot, "headless_live", lambda *a, **k: False)
    with pytest.raises(control.ControlRefused) as ei:
        control.check("stop", _summary(), str(bot), "alpha", "flat", policy=opted)
    assert str(ei.value) == "GUI 機器人，請在程式中操作"
    with pytest.raises(control.ControlRefused) as ei:
        control.check("stop", _summary(), str(bot), "alpha", "flat", policy=opted, lang="en")
    assert str(ei.value) == "GUI bot — operate it in the program"


def test_apply_translates_the_reply_and_writes_the_same_file(tmp_path, monkeypatch):
    monkeypatch.setattr(snapshot, "headless_live", lambda *a, **k: True)
    bot = tmp_path / "bot"
    bot.mkdir()
    en = control.apply("paper", str(bot), "10.0.0.1", lang="en")
    assert en == "Switch-to-paper sent; it applies on the next strategy bar"
    assert json.loads((bot / "mode_override.json").read_text(encoding="utf-8")) == {
        "trading_mode": "paper"}
    (bot / "mode_override.json").unlink()
    zh = control.apply("paper", str(bot), "10.0.0.1")
    assert zh == "已送出切換模擬指令；會在下一根策略 K 棒時套用"

    live = tmp_path / "livebot"
    live.mkdir()
    msg = control.apply("auto", str(live), "10.0.0.1", live_channel=True,
                        loss_limit=1000, lang="en")
    assert msg.startswith("Switch-to-real") and _no_cjk(msg)
    raw = json.loads(Path(mode_request_path(str(live))).read_text(encoding="utf-8"))
    assert raw["mode"] == "auto" and raw["loss_limit"] == 1000
    assert "lang" not in raw and "Switch" not in json.dumps(raw)


def test_control_post_reads_lang_from_the_body_only(tmp_path, monkeypatch):
    srv, url = _http(monkeypatch, tmp_path, ttl=0, control_on=True)
    try:
        payload = {"id": "missing", "action": "stop", "confirm": "x"}
        status, zh = _post(url, payload)
        assert status == 409 and zh["message"] == "找不到這個機器人"
        status, same = _post(url, {**payload, "lang": "zh"})
        assert same["message"] == zh["message"]
        status, unknown = _post(url, {**payload, "lang": "EN"})
        assert unknown["message"] == zh["message"]
        status, en = _post(url, {**payload, "lang": "en"})
        assert status == 409 and en["message"] == "No such bot"
        # A query lang does not translate a body that omits it.
        status, ignored = _post(url, payload, "?lang=en")
        assert ignored["message"] == "找不到這個機器人"
    finally:
        srv.shutdown()
        srv.server_close()
