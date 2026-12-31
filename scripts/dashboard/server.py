"""Read-only bot dashboard server (stdlib only).

    python -m scripts.dashboard.server --tailscale            # localhost + tailnet
    python -m scripts.dashboard.server --bind 127.0.0.1 --port 8765

Serves the dashboard page plus JSON endpoints built from ``snapshot``:

    GET /, /legacy               the current page (static/index.html)
    GET /app, /static/app/<file> its replacement, built from web/ and committed
    GET /api/fleet               every bot under data/live
    GET /api/portfolio[?range=today|7d|30d|all][&offset=N][&limit=N]
                                 實單帳本: the coordinator's account net, guard
                                 and broker orders joined to sleeve legs
                                 (available: false on a per-bot install).
                                 Default range is 7d; trips/days/orders are
                                 cut to that TAIFEX window. period stays
                                 all-time. range=all pages trips (limit 50).
    GET /api/account             futures equity and available balance from
                                 the last valid GetFutureRights snapshot
    GET /api/bot?id=<dir>        one bot: trades, decisions, log, regime
    GET /api/bars?id=<dir>[&before=YYYYMMDD|&after=YYYYMMDD][&days=N]
                                 stitched 1-min candles + trade markers
    GET /api/news[?session=&source=&min=&max=&limit=]
                                 W3 RSS scorer per-article history (新聞訊號)
    GET /pnl-history/<bot_id>    cumulative P&L per trading session (sim / real)
    GET /pnl-history/fleet[?retired=1][&real=1]
                                 the same summed over the fleet (real=1:
                                 paper bots left out)
    GET /api/trades[?session=YYYY-MM-DD][&retired=1]
                                 closed trades of one trading day (default:
                                 the day containing now). Retired bots only
                                 with retired=1
    GET /api/pnl-market?since=YYYY-MM-DD[&symbol=]
                                 index futures, one candle per trading day
                                 (損益走勢 overlay, same session labels)
    GET /api/news/pulse          市場脈動: W3 gauge, votes, events, drivers,
                                 W2 ticker strip, W4 籌碼 panel
    GET /api/news/trend[?symbol=&after=]
                                 情緒走勢: every W3 scoring pass + 30-min index
                                 futures candles on one time axis
    GET /api/chips/trend[?symbol=]
                                 籌碼走勢: W4 foreign ΔOI / equity flow history
                                 + day-session index futures candles
    GET /api/workflows           工作流程: W1-W5 status, last run, next due
    GET /api/loops               迴圈: feedback loops, where each one breaks
    GET /position-log/<bot_id>[?limit=N]
                                 the bot's own fill-by-fill position vs the
                                 account net (account number masked)

Read-only by default: nothing is written to a bot directory. With
``--enable-control`` one more route exists,

    POST /api/control  {"id", "action": "stop"|"paper", "confirm"}

which writes the bot's own STOP / mode_override.json files only when a
live ``headless.json`` marker is present (see ``control.py``; nothing can
switch a bot up to real orders, and a GUI bot is refused with no file
written) and logs every request to the control log (install dir, outside data/,
unless ``--control-log`` is set).

Clients outside loopback and the Tailscale ranges are refused even if a
bind address would let them connect, and so are requests whose Host
header names something else (DNS rebinding).
"""

from __future__ import annotations

import argparse
import gzip
import ipaddress
import json
import os
import re
import socket
import subprocess
import sys
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import parse_qs, unquote, urlparse

_REPO = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
if _REPO not in sys.path:
    sys.path.insert(0, _REPO)

from scripts.dashboard import (  # noqa: E402
    account_balance, chips_trend, control, loops, news_feed, news_pulse, news_trend,
    pnl_history, position_log_view, real_book, snapshot, workflows)
from scripts.dashboard.i18n import norm_lang  # noqa: E402
from scripts.news_bridge import rss_news_log  # noqa: E402
from scripts.monitor.common import default_base_dir, now_tpe  # noqa: E402
from src.live.headless import NORMAL_PRIORITY_CLASS, set_process_priority_class  # noqa: E402
from src.runtime_info import process_runtime_info  # noqa: E402

DEFAULT_PORT = 8765
CACHE_TTL_S = 3.0
CACHE_MAX_KEYS = 64
MAX_CONTROL_BODY = 4096
# A longer body is refused, but still read up to here so the refusal arrives.
MAX_DROPPED_BODY = 65536
BODY_TIMEOUT_S = 5
# A custom header turns any cross-site request into a CORS preflight, which
# this server never answers (no OPTIONS handler) -- so a page on another
# origin cannot drive the controls even through the viewer's own browser.
CONTROL_HEADER = "X-Dashboard-Control"
_STATIC_DIR = os.path.join(os.path.dirname(os.path.abspath(__file__)), "static")
# Built from scripts/dashboard/web and committed, so no host needs Node.
_APP_DIR = os.path.join(_STATIC_DIR, "app")
_APP_TYPES = {".js": "text/javascript; charset=utf-8", ".css": "text/css; charset=utf-8"}
# Only for file names that change with their content.
CACHE_FOREVER = "public, max-age=31536000, immutable"
_GZIP_TYPES = ("application/json", "text/html", "text/css", "text/javascript",
               "application/javascript")

# Loopback plus Tailscale's CGNAT (IPv4) and ULA (IPv6) ranges.
ALLOWED_NETS = tuple(ipaddress.ip_network(n) for n in (
    "127.0.0.0/8", "::1/128", "100.64.0.0/10", "fd7a:115c:a1e0::/48"))


def client_allowed(addr: str) -> bool:
    try:
        ip = ipaddress.ip_address(addr.split("%", 1)[0])
    except ValueError:
        return False
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped:
        ip = ip.ipv4_mapped
    return any(ip in net for net in ALLOWED_NETS)


def lwc_js_path() -> str | None:
    """The committed lightweight-charts 4.1.3 build, so charts need neither
    the internet nor the ``lightweight_charts`` package (Steven has none)."""
    path = os.path.join(_APP_DIR, "vendor", "lightweight-charts-4.1.3.js")
    return path if os.path.isfile(path) else None


def app_asset(name: str) -> str | None:
    """The path of a built app file, or None. *name* is only compared with
    the files on disk, never joined into a path, so it cannot leave the folder."""
    for root, _dirs, files in os.walk(_APP_DIR):
        for file in files:
            path = os.path.join(root, file)
            if (os.path.splitext(file)[1] in _APP_TYPES
                    and os.path.relpath(path, _APP_DIR).replace(os.sep, "/") == name):
                return path
    return None


class _Cache:
    """Per-key TTL cache so N open tabs cost one scan per TTL, not N.

    Each key has its own lock, so a slow rebuild blocks only that key.
    Lock order is the key lock, then ``self._lock`` — never the reverse.
    ``build()`` runs holding only the key lock. ``clear()`` drops stored
    bodies and bumps a generation so a rebuild already in flight is not
    stored.
    """

    def __init__(self, ttl_s: float):
        self.ttl_s = ttl_s
        self._lock = threading.Lock()
        self._items: dict[str, tuple[float, bytes]] = {}
        self._key_locks: dict[str, threading.Lock] = {}
        self._gen = 0

    def clear(self) -> None:
        with self._lock:
            self._items.clear()
            self._gen += 1

    def get(self, key: str, build) -> bytes:
        with self._lock:
            hit = self._items.get(key)
            if hit and time.monotonic() - hit[0] < self.ttl_s:
                return hit[1]
            key_lock = self._key_locks.setdefault(key, threading.Lock())
        with key_lock:
            with self._lock:
                hit = self._items.get(key)
                if hit and time.monotonic() - hit[0] < self.ttl_s:
                    return hit[1]
                gen = self._gen
            body = build()
            with self._lock:
                if gen == self._gen:
                    if key not in self._items and len(self._items) >= CACHE_MAX_KEYS:
                        self._items.clear()
                    self._items[key] = (time.monotonic(), body)
                    self._prune_key_locks(keep=key)
            return body

    def _prune_key_locks(self, keep: str | None = None) -> None:
        """Drop idle per-key locks so arbitrary query keys cannot grow forever.

        Caller holds ``self._lock``. Do not acquire a key lock here: lock
        order is the key lock, then ``self._lock``.
        """
        if len(self._key_locks) <= CACHE_MAX_KEYS:
            return
        alive = set(self._items)
        if keep:
            alive.add(keep)
        for stale in [k for k in self._key_locks if k not in alive]:
            self._key_locks.pop(stale, None)


def host_allowed(host_header: str | None, bound: set[str], machine: str) -> bool:
    """DNS-rebinding guard: a page on attacker.example that re-points its
    name at 127.0.0.1 or a 100.x address still sends ``Host:
    attacker.example``. Accept only loopback names, the bound addresses,
    this machine's name and its MagicDNS name. No header (non-browser
    HTTP/1.0 clients) is allowed: rebinding needs a browser, which always
    sends one."""
    if not host_header:
        return True
    host = host_header.strip().lower()
    if host.startswith("["):                      # [ipv6]:port
        host = host[1:host.find("]")] if "]" in host else host[1:]
    elif host.count(":") == 1:                    # name:port / ipv4:port
        host = host.split(":", 1)[0]
    machine = machine.lower()
    if host in {"localhost", "127.0.0.1", "::1", machine} | bound:
        return True
    return host.startswith(machine + ".") and host.endswith(".ts.net")


_TREND_SYMBOL_RE = re.compile(r"[A-Za-z0-9]{0,16}")
_TREND_AFTER_RE = re.compile(r"[0-9]{0,12}")
_PNL_SINCE_RE = re.compile(r"[0-9]{4}-[0-9]{2}-[0-9]{2}")


def _json(payload) -> bytes:
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")


def accepts_gzip(header: str | None) -> bool:
    """True when ``Accept-Encoding`` lists gzip with a positive q-value."""
    if not header:
        return False
    for part in header.split(","):
        token = part.strip()
        if not token:
            continue
        name, _, params = token.partition(";")
        if name.strip().lower() != "gzip":
            continue
        quality = 1.0
        for param in params.split(";"):
            item = param.strip()
            if item.lower().startswith("q="):
                try:
                    quality = float(item[2:].strip())
                except ValueError:
                    quality = 0.0
        return quality > 0
    return False


class DashboardHandler(BaseHTTPRequestHandler):
    server_version = "tai-robot-dashboard"
    base_dir = default_base_dir()
    host_label = socket.gethostname()
    cache = _Cache(CACHE_TTL_S)
    lwc_path: str | None = None
    bound_hosts: set[str] = set()
    news_paths: dict | None = None
    news_log_path: str | None = None
    control_enabled = False
    control_log = ""
    live_switch_policy = control.LiveSwitchPolicy()
    runtime = process_runtime_info()

    def log_message(self, fmt, *args):  # access log is noise; errors still print
        pass

    def _send(self, status: int, body: bytes, ctype: str, cache: str = "no-store") -> None:
        encoding = None
        accept = ""
        try:
            accept = self.headers.get("Accept-Encoding") or ""
        except Exception:  # noqa: BLE001 — a stub handler may lack headers
            accept = ""
        if (ctype.startswith(_GZIP_TYPES) and accepts_gzip(accept)
                and len(body) >= 512):
            body = gzip.compress(body, compresslevel=6)
            encoding = "gzip"
        self.send_response(status)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(body)))
        self.send_header("Cache-Control", cache)
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("Referrer-Policy", "no-referrer")
        if encoding:
            self.send_header("Content-Encoding", encoding)
            self.send_header("Vary", "Accept-Encoding")
        self.end_headers()
        self.wfile.write(body)

    def _allowed(self) -> bool:
        if client_allowed(self.client_address[0]) and host_allowed(
                self.headers.get("Host"), self.bound_hosts, self.host_label):
            return True
        self._send(403, b"forbidden", "text/plain; charset=utf-8")
        return False

    def _read_body(self) -> bytes | None:
        """The request body, or None when it is missing, malformed, late or too long.

        Called before any reply, refusals included: closing a socket with
        unread bytes makes Windows reset it, and the client gets WinError
        10053 instead of the answer.
        """
        try:
            length = int(self.headers.get("Content-Length") or 0)
        except ValueError:
            return None
        if not 0 < length <= MAX_DROPPED_BODY:
            return None
        self.connection.settimeout(BODY_TIMEOUT_S)
        try:
            raw = self.rfile.read(length)
        except OSError:
            return None
        finally:
            self.connection.settimeout(None)
        return raw if length <= MAX_CONTROL_BODY else None

    def do_POST(self):  # noqa: N802 — http.server API
        raw = self._read_body()
        if not self._allowed():
            return
        if urlparse(self.path).path != "/api/control" or not self.control_enabled:
            self._send(405, b"method not allowed", "text/plain; charset=utf-8")
            return
        client = self.client_address[0]

        def reply(code, ok, msg, *, log=None):
            if log:   # requests rejected before control.handle are audited too
                control.log_request(self.control_log, client=client, bot_id="",
                                    action="", result=log, detail=msg)
            self._send(code, _json({"ok": ok, "message": msg}),
                       "application/json; charset=utf-8")

        # Same origin means exactly this page's scheme://host:port. A missing
        # Origin (non-browser client) is allowed; "null" (sandboxed or
        # file:// pages) is not.
        origin = self.headers.get("Origin")
        same_origin = origin is None or origin == f"http://{self.headers.get('Host', '')}"
        if (self.headers.get(CONTROL_HEADER) != "1"
                or not (self.headers.get("Content-Type") or "").startswith("application/json")
                or not same_origin):
            reply(403, False, "forbidden", log="forbidden")
            return
        if raw is None:
            reply(400, False, "bad request", log="bad request")
            return
        try:
            body = json.loads(raw.decode("utf-8"))
        except (ValueError, UnicodeDecodeError):
            body = None
        loss_limit = body.get("loss_limit") if isinstance(body, dict) else None
        if (not isinstance(body, dict)
                or not all(isinstance(body.get(k), str) for k in ("id", "action", "confirm"))
                or not isinstance(body.get("position_ack", ""), str)
                or not isinstance(body.get("real_ack", ""), str)
                or not (loss_limit is None or (isinstance(loss_limit, int)
                                               and not isinstance(loss_limit, bool)))):
            reply(400, False, "bad request", log="bad request")
            return
        # lang selects the reply text only. A missing or unknown value is zh,
        # and it is not another accepted control token.
        lang = norm_lang(body.get("lang") if isinstance(body.get("lang"), str) else "")
        try:
            ok, message = control.handle(
                now_tpe(), self.base_dir, body["id"], body["action"], body["confirm"],
                client=client, log_path=self.control_log,
                position_ack=body.get("position_ack", ""),
                loss_limit=loss_limit, real_ack=body.get("real_ack", ""),
                policy=self.live_switch_policy, lang=lang)
        except Exception as exc:  # noqa: BLE001 — answer, don't drop the socket
            sys.stderr.write(f"dashboard: control failed: {type(exc).__name__}: {exc}\n")
            reply(500, False, "internal error")
            return
        if ok:
            self.cache.clear()      # show the pending state on the next poll
        reply(200 if ok else 409, ok, message)

    def do_GET(self):  # noqa: N802 — http.server API
        if not self._allowed():
            return
        url = urlparse(self.path)
        query = parse_qs(url.query)
        # zh unless the query asks for en. Only caches that hold translated
        # labels include lang; the others stay today's key so a no-param
        # response is byte-identical.
        lang = norm_lang((query.get("lang") or [""])[0])
        try:
            # "/" moves to the app once the app shows what this page does.
            if url.path in ("/", "/index.html", "/legacy", "/legacy/index.html"):
                with open(os.path.join(_STATIC_DIR, "index.html"), "rb") as f:
                    self._send(200, f.read(), "text/html; charset=utf-8")
            elif url.path in ("/app", "/app/"):
                try:
                    with open(os.path.join(_APP_DIR, "index.html"), "rb") as f:
                        page = f.read()
                except FileNotFoundError:
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                self._send(200, page, "text/html; charset=utf-8", cache="no-cache")
            elif url.path.startswith("/static/app/"):
                path = app_asset(url.path[len("/static/app/"):])
                if not path:
                    self._send(404, b"not found", "text/plain; charset=utf-8")
                    return
                with open(path, "rb") as f:
                    self._send(200, f.read(), _APP_TYPES[os.path.splitext(path)[1]],
                               cache=CACHE_FOREVER)
            elif url.path == "/static/lwc.js":
                if not self.lwc_path:
                    self._send(404, b"", "text/plain")
                    return
                with open(self.lwc_path, "rb") as f:
                    self._send(200, f.read(), "application/javascript")
            elif url.path == "/api/fleet":
                runtime = self.runtime
                body = self.cache.get("fleet", lambda: _json({
                    **snapshot.fleet(now_tpe(), self.base_dir, host=self.host_label),
                    "control_enabled": self.control_enabled,
                    "dashboard": {
                        "version": runtime.version,
                        "commit": runtime.commit,
                        "started_at": runtime.started_at,
                    }}))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/portfolio":
                book_range, offset, limit = real_book.parse_portfolio_query(query)
                limit_key = "" if limit is None else str(limit)
                cache_key = f"portfolio:{book_range}:{offset}:{limit_key}"
                body = self.cache.get(cache_key, lambda rng=book_range, off=offset, lim=limit: _json(
                    real_book.real_book(
                        now_tpe(), self.base_dir,
                        book_range=rng, offset=off, limit=lim)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/account":
                body = self.cache.get("account", lambda: _json(
                    account_balance.read_account_balance(
                        now_tpe(), self.base_dir)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/bot":
                bot_id = (query.get("id") or [""])[0]
                bot_dir = snapshot.find_bot_dir(self.base_dir, bot_id)
                if not bot_dir:
                    self._send(404, _json({"error": "no such bot"}),
                               "application/json; charset=utf-8")
                    return
                body = self.cache.get(f"bot:{bot_id}:{lang}", lambda: _json(
                    snapshot.bot_detail(now_tpe(), bot_dir, news_paths=self.news_paths,
                                        lang=lang)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/bars":
                bot_id = (query.get("id") or [""])[0]
                before = (query.get("before") or [""])[0]
                after = (query.get("after") or [""])[0]
                if any(v and not (len(v) == 8 and v.isdigit()) for v in (before, after)):
                    self._send(400, _json({"error": "before/after must be YYYYMMDD"}),
                               "application/json; charset=utf-8")
                    return
                try:
                    days = int((query.get("days") or [str(snapshot.BARS_DAYS_DEFAULT)])[0])
                except ValueError:
                    days = snapshot.BARS_DAYS_DEFAULT
                bot_dir = snapshot.find_bot_dir(self.base_dir, bot_id)
                if not bot_dir:
                    self._send(404, _json({"error": "no such bot"}),
                               "application/json; charset=utf-8")
                    return
                body = self.cache.get(f"bars:{bot_id}:{before}:{after}:{days}", lambda: _json(
                    snapshot.bars_window(bot_dir, before or None, days, after or None)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/trades":
                session = (query.get("session") or [""])[0]
                if session and not _PNL_SINCE_RE.fullmatch(session):
                    self._send(400, _json({"error": "session must be YYYY-MM-DD"}),
                               "application/json; charset=utf-8")
                    return
                retired = (query.get("retired") or ["0"])[0] == "1"
                body = self.cache.get(f"trades:{session}:{int(retired)}", lambda: _json(
                    snapshot.fleet_trades(now_tpe(), self.base_dir,
                                          session=session or None,
                                          include_retired=retired)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/pnl-history/fleet":
                retired = (query.get("retired") or ["0"])[0] == "1"
                real = (query.get("real") or ["0"])[0] == "1"
                body = self.cache.get(f"pnl:fleet:{retired}:{real}", lambda: _json(
                    pnl_history.fleet_history(now_tpe(), self.base_dir,
                                              include_retired=retired,
                                              real_only=real)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path.startswith("/pnl-history/"):
                bot_id = unquote(url.path[len("/pnl-history/"):])
                bot_dir = snapshot.find_bot_dir(self.base_dir, bot_id) if bot_id else None
                if not bot_dir:
                    self._send(404, _json({"error": "no such bot"}),
                               "application/json; charset=utf-8")
                    return
                body = self.cache.get(f"pnl:{bot_id}", lambda: _json(
                    pnl_history.bot_history(now_tpe(), bot_dir)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/pnl-market":
                symbol = (query.get("symbol") or [""])[0]
                since = (query.get("since") or [""])[0]
                if not _TREND_SYMBOL_RE.fullmatch(symbol) or not _PNL_SINCE_RE.fullmatch(since):
                    self._send(400, _json({"error": "bad symbol or since"}),
                               "application/json; charset=utf-8")
                    return
                body = self.cache.get(f"pnl-market:{symbol}:{since}", lambda: _json(
                    pnl_history.market(now_tpe(), self.base_dir, symbol, since)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path.startswith("/position-log/"):
                bot_id = unquote(url.path[len("/position-log/"):])
                bot_dir = snapshot.find_bot_dir(self.base_dir, bot_id) if bot_id else None
                if not bot_dir:
                    self._send(404, _json({"error": "no such bot"}),
                               "application/json; charset=utf-8")
                    return
                text = (query.get("limit") or [""])[0]
                if text and not text.isdigit():
                    self._send(400, _json({"error": "limit must be a positive integer"}),
                               "application/json; charset=utf-8")
                    return
                limit = position_log_view.clamp_limit(int(text) if text else None)
                body = self.cache.get(f"poslog:{bot_id}:{limit}", lambda: _json(
                    position_log_view.position_log(bot_dir, bot_id, limit)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/news":
                try:
                    filters = news_feed.parse_query(query)
                except news_feed.BadQuery as exc:
                    self._send(400, _json({"error": str(exc)}),
                               "application/json; charset=utf-8")
                    return
                key = "news:" + json.dumps(filters, sort_keys=True)
                body = self.cache.get(key, lambda: _json(
                    news_feed.news_feed(self.news_log_path, filters)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/news/pulse":
                body = self.cache.get(f"news-pulse:{lang}", lambda: _json(news_pulse.pulse(
                    now_tpe(), self.news_log_path, self.news_paths,
                    snapshot._read_json_dict, lang, base_dir=self.base_dir,
                    read_lines=snapshot._read_run_lines)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/news/trend":
                symbol = (query.get("symbol") or [""])[0]
                after = (query.get("after") or [""])[0]
                if not _TREND_SYMBOL_RE.fullmatch(symbol) or not _TREND_AFTER_RE.fullmatch(after):
                    self._send(400, _json({"error": "bad symbol or after"}),
                               "application/json; charset=utf-8")
                    return
                body = self.cache.get(f"news-trend:{symbol}:{after}", lambda: _json(
                    news_trend.trend(self.news_log_path, self.base_dir, symbol,
                                     int(after) if after else None)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/chips/trend":
                symbol = (query.get("symbol") or [""])[0]
                if not _TREND_SYMBOL_RE.fullmatch(symbol):
                    self._send(400, _json({"error": "bad symbol"}),
                               "application/json; charset=utf-8")
                    return
                body = self.cache.get(f"chips-trend:{symbol}:{lang}", lambda: _json(
                    chips_trend.trend(self.news_paths, snapshot._read_json_dict,
                                      self.base_dir, symbol, lang)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/workflows":
                body = self.cache.get(f"workflows:{lang}", lambda: _json(workflows.workflows(
                    now_tpe(), self.news_paths, snapshot._read_json_dict,
                    snapshot._read_run_lines, host=self.host_label,
                    redact=snapshot.redact_line, lang=lang)))
                self._send(200, body, "application/json; charset=utf-8")
            elif url.path == "/api/loops":
                body = self.cache.get(f"loops:{lang}", lambda: _json(loops.loops(
                    now_tpe(), self.base_dir, self.news_paths, lang)))
                self._send(200, body, "application/json; charset=utf-8")
            else:
                self._send(404, b"not found", "text/plain; charset=utf-8")
        except (BrokenPipeError, ConnectionResetError):
            pass
        except Exception as exc:  # noqa: BLE001 — answer, don't drop the socket
            sys.stderr.write(f"dashboard: {url.path} failed: {type(exc).__name__}: {exc}\n")
            try:
                self._send(500, _json({"error": "internal error"}),
                           "application/json; charset=utf-8")
            except OSError:
                pass


def tailscale_ipv4() -> str | None:
    try:
        out = subprocess.run(["tailscale", "ip", "-4"], capture_output=True,
                             text=True, timeout=10, check=False)
    except (OSError, subprocess.SubprocessError):
        return None
    for line in out.stdout.splitlines():
        line = line.strip()
        if line and client_allowed(line):
            return line
    return None


NEWS_PATH_KEYS = ("regime_vote_path", "signal_path", "rss_state_file", "rss_news_log",
                  "events_path")


def load_news_paths(settings_path: str) -> dict | None:
    """The three vote-related ``news.*`` paths from the bots' settings.yaml,
    absolutised against that file's folder (the app resolves them against
    its own install folder, which is where its settings.yaml lives).
    Nothing else is read out of the file, and the paths never reach a
    client. The W3 state file falls back to the scorer's own default, and
    the W3 per-article history to ``<state dir>/news/news_log.jsonl`` —
    the same derivation the scorer uses.
    """
    try:
        import yaml
        from scripts.dashboard import fileio
        text = fileio.read_text(settings_path)
        data = yaml.safe_load(text) if text else None
    except Exception:  # noqa: BLE001 — votes are optional
        return None
    news = (data or {}).get("news") if isinstance(data, dict) else None
    if not isinstance(news, dict):
        return None
    root = os.path.dirname(os.path.abspath(settings_path))
    out = {}
    # Per-source vote age limits (hours) the runner applies at classify
    # time; the app's default when the key is absent.
    limits = news.get("nightly_vote_max_age_h", {"W2": 4.0})
    out["vote_age_limits_h"] = {
        str(k).upper(): float(v) for k, v in (limits.items() if isinstance(limits, dict) else [])
        if isinstance(v, (int, float)) and not isinstance(v, bool)}
    for key in NEWS_PATH_KEYS:
        value = str(news.get(key) or "")
        if key == "rss_state_file" and not value:
            value = "data/rss_scorer_state.json"
        out[key] = (value if not value or os.path.isabs(value)
                    else os.path.join(root, value))
    if not out["rss_news_log"]:
        out["rss_news_log"] = rss_news_log.default_path(out["rss_state_file"])
    return out


def load_live_switch_policy(settings_path: str) -> control.LiveSwitchPolicy:
    """Per-bot dashboard auto opt-in from settings.yaml. Missing file = closed.

    Only boolean true opts a bot in. A loss ceiling may lower the confirmed
    cap and never raises it. Nothing from this file is sent to a client.
    """
    try:
        import yaml
        from scripts.dashboard import fileio
        text = fileio.read_text(settings_path)
        data = yaml.safe_load(text) if text else None
    except Exception:  # noqa: BLE001 — a bad settings file stays closed
        return control.LiveSwitchPolicy()
    trading = (data or {}).get("trading") if isinstance(data, dict) else None
    if not isinstance(trading, dict):
        return control.LiveSwitchPolicy()
    from src.live import mode_request as mreq
    return control.LiveSwitchPolicy(
        allow_live_override=trading.get("allow_live_override") is True,
        opt_in=mreq.parse_dashboard_auto_opt_in(trading.get("dashboard_auto_opt_in")),
        loss_caps=mreq.parse_mode_switch_loss_caps(
            trading.get("mode_switch_max_loss_ntd")),
    )


def default_settings_path(base_dir: str) -> str:
    """settings.yaml of the install that owns ``base_dir`` (<install>/data/live).
    No fallback to another install's file: when it is missing the vote
    section says so instead of showing some other install's bridges."""
    install = os.path.dirname(os.path.dirname(os.path.abspath(base_dir)))
    return os.path.join(install, "settings.yaml")


def default_control_log_path(base_dir: str) -> str:
    """Audit CSV in the install directory, outside ``data/``.

    ``--base-dir`` is ``<install>/data/live``. The log sits next to
    ``settings.yaml``. ``--control-log`` overrides this.
    """
    install = os.path.dirname(os.path.dirname(os.path.abspath(base_dir)))
    return os.path.join(install, "dashboard_control_log.csv")


def build_parser() -> argparse.ArgumentParser:
    p = argparse.ArgumentParser(description="Read-only tai-robot bot dashboard")
    p.add_argument("--bind", action="append", default=[],
                   help="address to listen on (repeatable; default 127.0.0.1)")
    p.add_argument("--tailscale", action="store_true",
                   help="also listen on this machine's Tailscale IPv4")
    p.add_argument("--port", type=int, default=DEFAULT_PORT)
    p.add_argument("--base-dir", default=default_base_dir(),
                   help="bot root (default: data/live of this checkout)")
    p.add_argument("--enable-control", action="store_true",
                   help="allow stop / switch-to-paper from the page (off = read-only)")
    p.add_argument("--control-log", default="",
                   help="audit CSV for control requests "
                        "(default: dashboard_control_log.csv in the install "
                        "dir, outside data/; two levels above --base-dir)")
    p.add_argument("--settings", default="",
                   help="settings.yaml for the vote/news paths "
                        "(default: the install's, two levels above --base-dir)")
    p.add_argument("--news-log", default="",
                   help="W3 news history JSONL for the 新聞訊號 view "
                        "(default: news.rss_news_log in --settings, else "
                        "news/news_log.jsonl beside the W3 state file)")
    p.add_argument("--bind-wait", type=float, default=0.0, metavar="SECONDS",
                   help="keep retrying an address that cannot be bound yet "
                        "(at boot the Tailscale IP appears after the task starts)")
    return p


def _make_server(addr: str, port: int):
    cls = ThreadingHTTPServer
    if ":" in addr:
        cls = type("V6Server", (ThreadingHTTPServer,),
                   {"address_family": socket.AF_INET6})
    srv = cls((addr, port), DashboardHandler)
    srv.daemon_threads = True
    return srv


def bind_servers(binds, port: int, wait_s: float, *, make=_make_server,
                 on_bound=None, sleep=time.sleep, monotonic=time.monotonic,
                 retry_every_s: float = 5.0) -> list:
    """One server per address, each handed to ``on_bound`` as soon as it
    binds (so localhost serves while a later address is still waiting).
    An address that cannot be bound yet is retried until ``wait_s`` has
    passed; then everything bound so far is closed and the OSError raised."""
    deadline = monotonic() + wait_s
    servers = []
    try:
        for addr in binds:
            while True:
                try:
                    srv = make(addr, port)
                    break
                except OSError as exc:
                    if monotonic() >= deadline:
                        raise
                    print(f"waiting for {addr}:{port} ({exc})", file=sys.stderr, flush=True)
                    sleep(retry_every_s)
            servers.append(srv)
            if on_bound:
                on_bound(addr, srv)
    except OSError:
        for srv in servers:
            if on_bound:            # its serve_forever thread is running
                srv.shutdown()
            srv.server_close()
        raise
    return servers


def wait_for_tailscale_ip(wait_s: float, *, lookup=None, sleep=time.sleep,
                          monotonic=time.monotonic, retry_every_s: float = 5.0):
    """``tailscale ip -4`` retried until ``wait_s`` passes (at boot the
    service comes up after the task starts). None if it never answers."""
    lookup = lookup or tailscale_ipv4
    deadline = monotonic() + wait_s
    while True:
        ip = lookup()
        if ip or monotonic() >= deadline:
            return ip
        print("waiting for Tailscale to report an IPv4", file=sys.stderr, flush=True)
        sleep(retry_every_s)


def main(argv=None) -> int:
    # Same Task Scheduler below-normal default as the portfolio. Normal,
    # not above, so the page stays schedulable without outranking the
    # live process. A failure is reported and the server still starts.
    if set_process_priority_class(NORMAL_PRIORITY_CLASS) is False:
        sys.stderr.write("dashboard: could not set NORMAL priority; continuing\n")
    args = build_parser().parse_args(argv)
    binds = list(dict.fromkeys(args.bind or ["127.0.0.1"]))
    for addr in binds:
        if not client_allowed(addr):
            print(f"refusing to bind {addr}: only loopback/Tailscale addresses",
                  file=sys.stderr)
            return 2

    DashboardHandler.base_dir = os.path.abspath(args.base_dir)
    DashboardHandler.control_enabled = bool(args.enable_control)
    DashboardHandler.control_log = (
        args.control_log or default_control_log_path(DashboardHandler.base_dir))
    DashboardHandler.lwc_path = lwc_js_path()
    settings_path = args.settings or default_settings_path(DashboardHandler.base_dir)
    DashboardHandler.news_paths = load_news_paths(settings_path)
    DashboardHandler.news_log_path = (
        os.path.abspath(args.news_log) if args.news_log
        else (DashboardHandler.news_paths or {}).get("rss_news_log"))
    DashboardHandler.live_switch_policy = load_live_switch_policy(settings_path)
    DashboardHandler.bound_hosts = {a.lower() for a in binds}
    DashboardHandler.runtime = process_runtime_info()

    def serve(addr, srv):
        threading.Thread(target=srv.serve_forever, daemon=True).start()
        host = f"[{addr}]" if ":" in addr else addr
        print(f"dashboard: http://{host}:{args.port}/  (bots: {DashboardHandler.base_dir}"
              f"{'; controls ON, log ' + DashboardHandler.control_log if args.enable_control else ''})",
              flush=True)

    try:
        servers = bind_servers(binds, args.port, args.bind_wait, on_bound=serve)
        if args.tailscale:
            ts_ip = wait_for_tailscale_ip(args.bind_wait)
            if not ts_ip:
                print("tailscale ip -4 returned nothing; is Tailscale up?", file=sys.stderr)
                raise SystemExit(2)
            if ts_ip.lower() not in DashboardHandler.bound_hosts:
                DashboardHandler.bound_hosts.add(ts_ip.lower())
                servers += bind_servers([ts_ip], args.port, args.bind_wait, on_bound=serve)
    except OSError as exc:
        print(f"cannot listen: {exc}", file=sys.stderr)
        return 3
    try:
        while True:
            time.sleep(3600)
    except KeyboardInterrupt:
        pass
    finally:
        for s in servers:
            s.shutdown()
            s.server_close()
    return 0


if __name__ == "__main__":
    sys.exit(main())
