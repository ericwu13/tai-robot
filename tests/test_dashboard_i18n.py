"""Dashboard EN/中文 switch (#395). English is the default; zh stays today's copy."""

from __future__ import annotations

import json
import re
from datetime import datetime
from html.parser import HTMLParser

import pytest

from scripts.dashboard import server, snapshot, workflows
from scripts.monitor.common import TZ_TPE

_CJK = re.compile(r"[\u4e00-\u9fff]")
_PLACE = re.compile(r"\{[a-zA-Z0-9_]+")


def _html() -> str:
    import os
    return open(os.path.join(os.path.dirname(server.__file__), "static", "index.html"),
                encoding="utf-8").read()


def _brace_block(text: str, open_at: int) -> str:
    depth = 0
    for i in range(open_at, len(text)):
        if text[i] == "{":
            depth += 1
        elif text[i] == "}":
            depth -= 1
            if depth == 0:
                return text[open_at:i + 1]
    raise AssertionError("unclosed brace")


def _parse_i18n(html: str) -> tuple[dict, dict]:
    marker = html.find("const I18N = {")
    assert marker >= 0, "I18N table missing"
    block = _brace_block(html, html.find("{", marker))
    tables = {}
    for name in ("zh", "en"):
        m = re.search(rf"\n  {name}: \{{", block)
        assert m, name
        body = _brace_block(block, m.end() - 1)
        rows = dict(re.findall(r'\n    "([^"]+)": "((?:\\.|[^"\\])*)"', body))
        tables[name] = {k: json.loads('"' + v + '"') for k, v in rows.items()}
    return tables["zh"], tables["en"]


def test_i18n_tables_match_and_english_is_the_default():
    html = _html()
    zh, en = _parse_i18n(html)
    assert zh and set(zh) == set(en)
    for key in zh:
        assert _PLACE.findall(zh[key]) == _PLACE.findall(en[key]), key
        extra = [ch for ch in en[key] if "\u4e00" <= ch <= "\u9fff" and ch not in "實單"]
        assert not extra, (key, en[key])
    assert 'const DEFAULT_LANG = "en"' in html
    assert "function storedLang" in html and "dashLang" in html
    assert "return DEFAULT_LANG" in html
    stored = html[html.index("function storedLang"):html.index("function storedLang") + 500]
    assert '=== "zh"' in stored and '=== "en"' in stored
    apply = html[html.index("function applyLang"):html.index("function applyLang") + 800]
    assert "documentElement.lang" in apply
    assert "lang-ready" in html
    # First paint must not flash the Chinese markup.
    assert "html:not(.lang-ready)" in html


def test_translated_nodes_keep_their_controls_and_the_sheet_exists():
    """applyLang sets textContent, so a translated node must not contain a control."""
    html = _html()
    body = html.split("<body>", 1)[1].split("<script>", 1)[0]

    class Parents(HTMLParser):
        def __init__(self):
            super().__init__(convert_charrefs=True)
            self.stack = []
            self.bad = []

        def handle_starttag(self, tag, attrs):
            self.stack.append([tag, dict(attrs), 0])
            if len(self.stack) > 1:
                self.stack[-2][2] += 1

        def handle_endtag(self, tag):
            while self.stack:
                node = self.stack.pop()
                if node[1].get("data-i18n") and node[2]:
                    self.bad.append(node[1]["data-i18n"])
                if node[0] == tag:
                    break

    parsed = Parents()
    parsed.feed(body)
    assert parsed.bad == []
    assert 'id="sheet"' in body and 'id="sheet-title"' in body and 'id="sheet-body"' in body
    assert 'id="n-session"' in body and 'id="show-retired"' in body


def test_no_cjk_literals_outside_the_table():
    html = _html()
    script = html.split('"use strict";', 1)[1]
    block_at = script.find("const I18N = {")
    assert block_at >= 0
    block = _brace_block(script, script.find("{", block_at))
    outside = script[:block_at] + script[block_at + len(block):]
    outside = re.sub(r"/\*[\s\S]*?\*/", "", outside)
    outside = re.sub(r"(^|\n)\s*//[^\n]*", r"\1", outside)
    bad = []
    for lit in re.findall(r"`(?:\\.|[^`])*`|\"(?:\\.|[^\"\\])*\"|'(?:\\.|[^'\\])*'", outside):
        if not _CJK.search(lit):
            continue
        if lit in ('"實單"', "'實單'"):
            continue
        bad.append(lit[:80])
    assert not bad, bad[:8]


def test_getjson_and_control_post_send_lang():
    html = _html()
    get = html.split("async getJson", 1)[1].split("\n  async ", 1)[0]
    assert "lang=" in get
    post = html.split("async sendControl", 1)[1].split("\n  async ", 1)[0]
    assert "lang: LANG" in post or "lang:LANG" in post


def test_server_lang_defaults_to_todays_zh_and_en_drops_fixed_labels():
    from scripts.dashboard import bridge_panels as bp
    from scripts.dashboard.i18n import STRINGS, lang_code

    assert lang_code(None) == lang_code("") == lang_code("zh") == lang_code("nope") == "zh"
    assert lang_code("EN") == "en"
    assert set(STRINGS["zh"]) == set(STRINGS["en"])
    for key in STRINGS["zh"]:
        assert _PLACE.findall(STRINGS["zh"][key]) == _PLACE.findall(STRINGS["en"][key]), key

    now = datetime(2026, 10, 26, 10, 0, tzinfo=TZ_TPE)
    zh = workflows.workflows(now, {"events_path": "x"}, lambda _p: None)
    assert zh["rows"][0]["name"] == "行事曆"
    assert zh["rows"][0]["status_label"] == "狀態不明"
    en = workflows.workflows(now, {"events_path": "x"}, lambda _p: None, lang="en")
    blob = json.dumps(en["rows"], ensure_ascii=False)
    assert not _CJK.search(blob)

    assert bp.reason_zh("strong move").startswith("ΔOI 達 5,000")
    assert not _CJK.search(bp.reason_zh("strong move", lang="en"))
    assert not _CJK.search(bp.reason_zh("hysteresis", "en"))

    _ok, why_en = snapshot._vote_will_count(
        {"fired_at": "2026-10-01 00:00", "source": "W3"},
        {"W3": 1.0},
        datetime(2026, 10, 26, 4, 58, tzinfo=TZ_TPE),
        "en",
    )
    assert why_en and not _CJK.search(why_en)
    _ok, why_zh = snapshot._vote_will_count(
        {"fired_at": "2026-10-01 00:00", "source": "W3"},
        {"W3": 1.0},
        datetime(2026, 10, 26, 4, 58, tzinfo=TZ_TPE),
    )
    assert "將不計入" in why_zh


def test_control_english_text_keeps_the_real_ack_gate():
    from scripts.dashboard import control

    src = open(control.__file__, encoding="utf-8").read()
    assert 'REAL_ACK = "實單"' in src
    assert "real_ack != REAL_ACK" in src
    with pytest.raises(control.ControlRefused) as exc:
        control.check("nope", {"state": "RUNNING"}, "dir", "x", lang="en")
    assert not _CJK.search(str(exc.value))
    with pytest.raises(control.ControlRefused, match="不支援的操作"):
        control.check("nope", {"state": "RUNNING"}, "dir", "x")


def test_cache_key_includes_lang():
    assert server._ck("en", "fleet") != server._ck("zh", "fleet")
    assert server._ck("", "fleet") == server._ck("zh", "fleet")
    src = open(server.__file__, encoding="utf-8").read()
    # Every JSON cache slot goes through _ck, so a lang switch cannot reuse zh.
    assert src.count("_ck(lang,") >= 12
