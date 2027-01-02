"""The prebuilt dashboard app (scripts/dashboard/web -> static/app) and its routes.

M0 of the redesign adds the app at /app and changes nothing the viewer uses:
``/`` is still the current page, which is also at /legacy, and the chart
library now comes from the repo instead of a CDN.
"""

import base64
import gzip
import hashlib
import os
import re
import threading
import urllib.error
import urllib.request

import pytest

from scripts.dashboard import server

STATIC = os.path.join(os.path.dirname(server.__file__), "static")
APP = os.path.join(STATIC, "app")
IMMUTABLE = "public, max-age=31536000, immutable"


def _read(*parts) -> bytes:
    with open(os.path.join(*parts), "rb") as f:
        return f.read()


@pytest.fixture
def app_server(tmp_path, monkeypatch):
    monkeypatch.setattr(server.DashboardHandler, "base_dir", str(tmp_path))
    monkeypatch.setattr(server.DashboardHandler, "cache", server._Cache(0))
    monkeypatch.setattr(server.DashboardHandler, "lwc_path", server.lwc_js_path())
    srv = server.ThreadingHTTPServer(("127.0.0.1", 0), server.DashboardHandler)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    yield f"http://127.0.0.1:{srv.server_address[1]}"
    srv.shutdown()
    srv.server_close()


def _get(url, **headers):
    req = urllib.request.Request(url, headers=headers)
    with urllib.request.urlopen(req, timeout=10) as r:
        return r.headers, r.read()


def _status(url, **headers) -> int:
    try:
        _get(url, **headers)
    except urllib.error.HTTPError as exc:
        return exc.code
    return 200


def _assets() -> list[str]:
    return [os.path.relpath(os.path.join(root, f), APP).replace(os.sep, "/")
            for root, _dirs, files in os.walk(APP) for f in files if f != "index.html"]


# ── the current page ────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/", "/index.html", "/legacy", "/legacy/index.html"])
def test_current_page_is_served_unchanged(app_server, path):
    headers, body = _get(app_server + path)
    assert body == _read(STATIC, "index.html")
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Cache-Control"] == "no-store"


def test_page_is_compressed_only_for_a_browser_that_accepts_it(app_server):
    page = _read(STATIC, "index.html")
    headers, body = _get(app_server + "/", **{"Accept-Encoding": "gzip, deflate"})
    assert headers["Content-Encoding"] == "gzip" and headers["Vary"] == "Accept-Encoding"
    assert gzip.decompress(body) == page
    assert len(body) < len(page) / 3
    headers, body = _get(app_server + "/", **{"Accept-Encoding": "gzip;q=0"})
    assert headers["Content-Encoding"] is None and body == page


# ── the chart library ───────────────────────────────────────────────────

def test_chart_library_is_the_pinned_build_from_the_repo(app_server):
    """Steven has no lightweight_charts package, so /static/lwc.js was a 404
    there and the page went to unpkg. The committed file must be the very
    build whose hash that page pins."""
    pinned = re.search(r'integrity = "sha384-([^"]+)"',
                       _read(STATIC, "index.html").decode("utf-8")).group(1)
    _, body = _get(app_server + "/static/lwc.js")
    assert base64.b64encode(hashlib.sha384(body).digest()).decode() == pinned


def test_chart_library_does_not_depend_on_the_python_package(monkeypatch):
    import importlib.util
    monkeypatch.setattr(importlib.util, "find_spec", lambda *a, **k: None)
    path = server.lwc_js_path()
    assert path and os.path.commonpath([path, APP]) == APP


# ── the new app ─────────────────────────────────────────────────────────

@pytest.mark.parametrize("path", ["/app", "/app/"])
def test_app_page_is_revalidated_on_every_load(app_server, path):
    headers, body = _get(app_server + path)
    assert body == _read(APP, "index.html")
    assert headers["Content-Type"] == "text/html; charset=utf-8"
    assert headers["Cache-Control"] == "no-cache"


def test_every_asset_is_served_and_cached_forever(app_server):
    types = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
    names = _assets()
    assert names
    for name in names:
        headers, body = _get(f"{app_server}/static/app/{name}")
        assert body == _read(APP, *name.split("/")), name
        assert headers["Content-Type"] == types[os.path.splitext(name)[1]], name
        assert headers["Cache-Control"] == IMMUTABLE, name
        assert headers["X-Content-Type-Options"] == "nosniff"


def test_app_page_loads_only_committed_files():
    page = _read(APP, "index.html").decode("utf-8")
    refs = re.findall(r'(?:src|href)="([^"]+)"', page)
    local = [r.removeprefix("/static/app/") for r in refs if r.startswith("/static/app/")]
    assert any(r.endswith(".js") for r in local) and any(r.endswith(".css") for r in local)
    assert set(local) <= set(_assets())
    assert [r for r in refs if not r.startswith(("/static/app/", "data:"))] == []


def test_app_has_exactly_one_control_request():
    """Stop and mode switches leave the page in one place, as the POST
    ``do_POST`` accepts: its header, JSON, nothing a plain form could send."""
    scripts = {name: _read(APP, *name.split("/")).decode("utf-8")
               for name in _assets() if name.startswith("assets/") and name.endswith(".js")}
    calls = [js[m.start():m.start() + 250] for js in scripts.values()
             for m in re.finditer("/api/control", js)]
    assert len(calls) == 1
    assert re.match(r"/api/control[`\"'],\{method:[`\"']POST[`\"']", calls[0]), calls[0]
    assert re.search(r"[`\"']X-Dashboard-Control[`\"']:[`\"']1[`\"']", calls[0]), calls[0]
    assert "application/json" in calls[0]
    # Every other request is a GET; "dialog" is how the form closes its dialog.
    methods = [m for js in scripts.values() for m in re.findall(r"method:[`\"'](\w+)", js)]
    assert sorted(methods) == ["POST", "dialog"]


@pytest.mark.parametrize("name", [
    "", "index.html", "nope.js", "assets", "assets/", "../index.html", "../../server.py",
    "assets/../index.html", "..%2Findex.html", "%2e%2e/index.html", "..\\index.html",
    "/etc/passwd", "C:/Windows/win.ini",
])
def test_app_serves_only_names_it_ships(app_server, name):
    assert _status(f"{app_server}/static/app/{name}") == 404


def test_missing_build_is_a_404_not_a_crash(app_server, monkeypatch, tmp_path):
    monkeypatch.setattr(server, "_APP_DIR", str(tmp_path / "none"))
    assert _status(app_server + "/app") == 404
    assert _status(app_server + "/static/app/x.js") == 404
    assert _status(app_server + "/") == 200


@pytest.mark.parametrize("path", ["/app", "/legacy", "/static/app/x.js"])
def test_new_routes_keep_the_host_guard(app_server, path):
    assert _status(app_server + path, Host="attacker.example") == 403


def test_api_replies_are_still_never_cached(app_server):
    headers, _ = _get(app_server + "/api/fleet")
    assert headers["Cache-Control"] == "no-store"
