"""Client i18n for the dashboard page (PR-395a, issue #395).

The page has no JS runner, so these tests read ``index.html`` the same way
the other dashboard source tests do: the ``I18N`` table, ``t()`` call sites,
and ``applyLang`` / ``readLang``. ``langUrl`` and the control POST attach
the page language for the server (PR-395b).
"""

import re

import pytest

from scripts.dashboard import server

_CJK = re.compile(r"[\u4e00-\u9fff]")
# The real-order confirm token. The server check is unchanged; the only
# call-site literal allowed to stay is this exact string.
_ACK = "實單"
_PLACEHOLDER = re.compile(r"\{[A-Za-z_][A-Za-z0-9_]*\}")


def page_html() -> str:
    return open(
        __import__("os").path.join(os_path_static(), "index.html"),
        encoding="utf-8",
    ).read()


def os_path_static() -> str:
    import os
    return os.path.join(os.path.dirname(server.__file__), "static")


def _skip_string(js: str, i: int) -> int:
    """Index just past a quoted string or template that starts at ``i``."""
    q = js[i]
    i += 1
    n = len(js)
    if q != "`":
        while i < n:
            if js[i] == "\\":
                i += 2
                continue
            if js[i] == q:
                return i + 1
            i += 1
        return n
    while i < n:
        if js[i] == "\\":
            i += 2
            continue
        if js[i] == "`":
            return i + 1
        if js[i] == "$" and i + 1 < n and js[i + 1] == "{":
            i += 2
            depth = 1
            while i < n and depth:
                if js[i] in "\"'`":
                    i = _skip_string(js, i)
                    continue
                if js[i] == "{":
                    depth += 1
                elif js[i] == "}":
                    depth -= 1
                i += 1
            continue
        i += 1
    return n


def i18n_block(html: str) -> str:
    m = re.search(r"const I18N = \{", html)
    assert m, "I18N table missing"
    i = m.end() - 1
    depth = 0
    n = len(html)
    while i < n:
        c = html[i]
        if c in "\"'`":
            i = _skip_string(html, i)
            continue
        if c == "{":
            depth += 1
        elif c == "}":
            depth -= 1
            if depth == 0:
                end = i + 1
                if end < n and html[end] == ";":
                    end += 1
                return html[m.start():end]
        i += 1
    raise AssertionError("I18N object did not close")


def i18n_tables(html: str) -> tuple[dict[str, str], dict[str, str]]:
    block = i18n_block(html)
    tables: dict[str, dict[str, str]] = {"zh": {}, "en": {}}
    current = None
    for line in block.splitlines():
        sec = re.match(r"\s*(zh|en)\s*:\s*\{", line)
        if sec:
            current = sec.group(1)
            continue
        kv = re.match(
            r'\s*"((?:[^"\\]|\\.)*)"\s*:\s*"((?:[^"\\]|\\.)*)"\s*,?\s*$',
            line,
        )
        if kv and current:
            tables[current][_unquote(kv.group(1))] = _unquote(kv.group(2))
    assert tables["zh"] and tables["en"], "I18N tables are empty"
    return tables["zh"], tables["en"]


def _unquote(body: str) -> str:
    return bytes(body, "utf-8").decode("unicode_escape").encode("latin1").decode("utf-8")


def main_script(html: str) -> str:
    scripts = re.findall(r"<script\b[^>]*>(.*?)</script>", html, flags=re.S)
    assert scripts, "no script"
    return scripts[-1]


def cjk_call_site_literals(js: str) -> list[tuple[int, str]]:
    """CJK in string literals and template static text, outside ``I18N``.

    Comments are not call sites. Expressions inside ``${}`` are scanned too,
    so a Chinese literal nested in a template still counts.
    """
    m = re.search(r"const I18N = \{", js)
    if m:
        block = i18n_block(js)
        js = js[:m.start()] + js[m.start() + len(block):]
    found: list[tuple[int, str]] = []

    def walk(src: str, line: int) -> int:
        i = 0
        n = len(src)
        while i < n:
            c = src[i]
            if c == "\n":
                line += 1
                i += 1
                continue
            if c == "/" and i + 1 < n and src[i + 1] == "/":
                while i < n and src[i] != "\n":
                    i += 1
                continue
            if c == "/" and i + 1 < n and src[i + 1] == "*":
                i += 2
                while i + 1 < n and not (src[i] == "*" and src[i + 1] == "/"):
                    if src[i] == "\n":
                        line += 1
                    i += 1
                i = min(n, i + 2)
                continue
            if c in "\"'":
                start = line
                j = i + 1
                buf = []
                while j < n:
                    if src[j] == "\\":
                        buf.append(src[j:j + 2])
                        if src[j + 1:j + 2] == "\n":
                            line += 1
                        j += 2
                        continue
                    if src[j] == "\n":
                        line += 1
                    if src[j] == c:
                        break
                    buf.append(src[j])
                    j += 1
                lit = "".join(buf)
                lit = _unquote(lit) if "\\" in lit else lit
                if _CJK.search(lit):
                    found.append((start, lit))
                i = j + 1
                continue
            if c == "`":
                start = line
                j = i + 1
                buf = []
                while j < n:
                    if src[j] == "\\":
                        buf.append(src[j + 1])
                        j += 2
                        continue
                    if src[j] == "\n":
                        line += 1
                        buf.append("\n")
                        j += 1
                        continue
                    if src[j] == "`":
                        break
                    if src[j] == "$" and j + 1 < n and src[j + 1] == "{":
                        if _CJK.search("".join(buf)):
                            found.append((start, "".join(buf)))
                        buf = []
                        j += 2
                        depth = 1
                        expr_start = j
                        while j < n and depth:
                            if src[j] == "\n":
                                line += 1
                            if src[j] in "\"'`":
                                j = _skip_string(src, j)
                                continue
                            if src[j] == "{":
                                depth += 1
                            elif src[j] == "}":
                                depth -= 1
                            j += 1
                        line = walk(src[expr_start:j - 1], start)
                        # walk() recounts lines in the slice; keep the outer line,
                        # which already advanced on newlines via the loop above.
                        # The recursive walk uses a fresh line base and its return
                        # is discarded — newlines were counted in this loop.
                        continue
                    buf.append(src[j])
                    j += 1
                if _CJK.search("".join(buf)):
                    found.append((start, "".join(buf)))
                i = j + 1
                continue
            i += 1
        return line

    walk(js, 1)
    return found


def markup_outside_script(html: str) -> str:
    text = re.sub(r"<script\b[^>]*>.*?</script>", "", html, flags=re.S)
    text = re.sub(r"<style\b[^>]*>.*?</style>", "", text, flags=re.S)
    text = re.sub(r"<!--.*?-->", "", text, flags=re.S)
    return text


def test_i18n_tables_match_keys_and_placeholders():
    zh, en = i18n_tables(page_html())
    assert set(zh) == set(en)
    only_zh = sorted(set(zh) - set(en))
    only_en = sorted(set(en) - set(zh))
    assert not only_zh and not only_en
    for key in zh:
        assert _PLACEHOLDER.findall(zh[key]) == _PLACEHOLDER.findall(en[key]), key


def test_no_cjk_literal_outside_the_table():
    """Call sites use ``t()``. Data stays data. The 實單 token stays literal."""
    html = page_html()
    bad = [
        (ln, lit) for ln, lit in cjk_call_site_literals(main_script(html))
        if lit != _ACK
    ]
    assert not bad, bad[:12]
    markup = markup_outside_script(html)
    assert not _CJK.search(markup), "visible markup still has Chinese; use data-i18n"


def test_first_visit_defaults_to_english_and_zh_is_one_toggle():
    html = page_html()
    assert re.search(r'<html lang="en">', html)
    assert re.search(r"<body hidden>", html)
    assert re.search(r'const DEFAULT_LANG = "en"', html)
    assert "dashboardLang" in html
    read = html[html.index("function readLang"):]
    read = read[:read.index("\n}")]
    assert '=== "zh"' in read and '=== "en"' in read
    assert "DEFAULT_LANG" in read
    assert "localStorage.getItem" in read and "catch" in read
    apply = html[html.index("function applyLang"):]
    apply = apply[:apply.index("\n}")]
    assert "zh-Hant-TW" in apply
    assert re.search(r'LANG === "zh" \? "zh-Hant-TW" : "en"', apply)
    assert "data-i18n" in apply
    assert "document.body.hidden = false" in apply
    assert 'id="lang-switch"' in html
    assert 'data-lang="en"' in html and 'data-lang="zh"' in html
    # Same persistence shape as showRetired: try/catch around localStorage.
    assert 'localStorage.setItem("dashboardLang"' in html
    zh, en = i18n_tables(html)
    assert zh["lang.zh"] == "中文" and en["lang.zh"] == "中文"
    assert en["lang.en"] == "EN"


def test_getjson_and_control_send_lang():
    """One hook on GET. The control POST carries lang in the JSON body."""
    html = page_html()
    get = re.search(r"async getJson\(url\) \{([\s\S]*?)\n  \},", html)
    assert get, "getJson missing"
    assert "this.langUrl(url)" in get.group(1)
    assert "lang=" not in get.group(1)
    hook = re.search(r"langUrl\(url\) \{([\s\S]*?)\n  \},", html)
    assert hook, "langUrl hook missing"
    body = hook.group(1)
    assert "return url;" not in body
    assert "lang=" in body
    assert 'LANG === "zh" ? "zh" : "en"' in body
    send = html[html.index("async sendControl"):html.index("toast(msg")]
    assert "lang: LANG" in send
    change = html[html.index("onLangChange() {"):html.index("\n  init()")]
    for call in ("this.refreshFleet()", "this.refreshDetail()", "this.refreshNews()",
                 "this.refreshWorkflows()", "this.refreshChipsTrend(false)"):
        assert call in change, call


def test_real_ack_token_unchanged_and_en_dialog_names_it():
    html = page_html()
    assert '=== "實單"' in html
    zh, en = i18n_tables(html)
    # The EN prompt tells the operator to type the token literally.
    named = [k for k, v in en.items() if _ACK in v]
    assert named, "EN dialog never tells the operator to type 實單"
    assert any(_ACK in zh[k] for k in named)
    # No second accepted token.
    assert '=== "REAL"' not in html and '=== "LIVE"' not in html


def test_glossary_english_and_no_today_word():
    """Issue glossary. The calendar word Today stays banned, same as 今日."""
    html = page_html()
    zh, en = i18n_tables(html)
    want = {
        "模擬累計損益": "Sim P&L, cumulative",
        "實單累計損益": "Real P&L, cumulative",
        "含已停用": "Include retired",
    }
    zh_to_en = {}
    for key, zv in zh.items():
        zh_to_en.setdefault(zv, en[key])
    for zv, ev in want.items():
        assert zv in zh_to_en, zv
        assert zh_to_en[zv] == ev
    assert "今日" not in html
    assert "Today" not in html


def test_every_t_and_data_i18n_key_exists():
    html = page_html()
    zh, en = i18n_tables(html)
    keys = set(re.findall(r'\bt\(\s*"([^"]+)"', html))
    keys |= set(re.findall(r'data-i18n(?:-title)?="([^"]+)"', html))
    assert len(keys) > 20
    missing = sorted(k for k in keys if k not in zh or k not in en)
    assert not missing, missing


def test_load_time_apply_lang_unhides_the_body_if_it_throws():
    """A throw in the first applyLang must not blank the page or skip init.

    finally unhides the body. catch logs and swallows the error so the
    script continues into App.init() (toggles and polling).
    """
    html = page_html()
    tail = html[html.rindex("window.App = App"):]
    assert re.search(
        r"try \{\s*applyLang\(\);\s*\} catch \(e\) \{\s*console\.error\(e\);\s*\}"
        r" finally \{\s*document\.body\.hidden = false;\s*\}\s*App\.init\(\);",
        tail,
    ), tail


def test_lang_click_switches_when_storage_set_throws():
    """A full localStorage still lets 中文 apply for this page view."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html = page_html()
    src = html[html.index("const DEFAULT_LANG"):html.index("function t(")]
    choose = re.search(r"function chooseLang\(lang\) \{[\s\S]*?\n\}", html)
    assert choose, "chooseLang missing"
    prog = (
        src + "\n" + choose.group(0) + "\n"
        "function applyLang() { globalThis.seen = readLang(); }\n"
        "const store = { dashboardLang: 'en' };\n"
        "globalThis.localStorage = {\n"
        "  getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },\n"
        "  setItem() { throw new Error('quota'); },\n"
        "};\n"
        "chooseLang('zh');\n"
        "if (seen !== 'zh') throw new Error(String(seen));\n"
        "console.log(JSON.stringify({ seen }));\n"
    )
    run = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout)["seen"] == "zh"


def test_the_colour_choice_is_kept_per_browser():
    """Green up when nothing (or nonsense) is stored; a full localStorage still switches this page view."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html = page_html()
    read = html[html.index("let RISE_MEM"):html.index("const MB_VIEW_KEY")]
    choose = re.search(r"function chooseRise\(rise\) \{[\s\S]*?\n\}", html)
    prog = (
        read + choose.group(0) + "\n"
        "function applyRise() {}\n"
        "const store = {}; let full = false;\n"
        "globalThis.localStorage = {\n"
        "  getItem(k) { return k in store ? store[k] : null; },\n"
        "  setItem(k, v) { if (full) throw new Error('quota'); store[k] = v; },\n"
        "};\n"
        "const out = [readRise()];\n"
        "store.dashboardRise = 'blue'; out.push(readRise());\n"
        "store.dashboardRise = 'red'; out.push(readRise());\n"
        "chooseRise('green'); out.push(readRise(), store.dashboardRise);\n"
        "full = true; chooseRise('red'); out.push(readRise(), store.dashboardRise);\n"
        "console.log(JSON.stringify(out));\n"
    )
    run = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert run.returncode == 0, run.stderr
    assert json.loads(run.stdout) == ["green", "green", "red", "green", "green", "red", "green"]


def test_readlang_under_node():
    """Execute the shipped readLang: no storage → en, stored zh → zh."""
    import json
    import shutil
    import subprocess

    node = shutil.which("node")
    if not node:
        pytest.skip("node unavailable")
    html = page_html()
    src = html[html.index("const DEFAULT_LANG"):]
    src = src[:src.index("function t(")]
    prog = (
        src
        + "\nconst store = {};\n"
        + "globalThis.localStorage = {\n"
        + "  getItem(k) { return Object.prototype.hasOwnProperty.call(store, k) ? store[k] : null; },\n"
        + "  setItem(k, v) { store[k] = String(v); },\n"
        + "};\n"
        + "const out = { fresh: readLang() };\n"
        + "store.dashboardLang = 'zh'; out.storedZh = readLang();\n"
        + "store.dashboardLang = 'en'; out.storedEn = readLang();\n"
        + "store.dashboardLang = 'nope'; out.bad = readLang();\n"
        + "store.dashboardLang = 'ZH'; out.case = readLang();\n"
        + "console.log(JSON.stringify(out));\n"
    )
    run = subprocess.run(
        [node, "-e", prog], capture_output=True, text=True, encoding="utf-8", timeout=30,
    )
    assert run.returncode == 0, run.stderr
    got = json.loads(run.stdout)
    assert got == {
        "fresh": "en", "storedZh": "zh", "storedEn": "en", "bad": "en", "case": "en",
    }
