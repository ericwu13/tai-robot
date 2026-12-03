"""Multi-connector real-time cross-market streaming engine.

Replaces sequential 2m/10m Yahoo HTTP polling (10-20m delayed, no US
pre/post-market, 05:00-08:00 TPE blind spot, one-shot dedup) with a
priority-merged streaming engine:

  Priority 1: ``SKOSQuoteConnector`` — Capital API ``SKOSQuoteLib`` COM push
              for 23h overseas futures (CME NQ/ES, SGX FTSE Taiwan TWN, Nikkei).
  Priority 2: ``FinnhubWebSocketConnector`` — pure-Python stdlib RFC-6455
              WebSocket client for sub-second US extended-hours TSM/NVDA/SOXX/QQQ
              and USD/TWD FX trades.
  Priority 3: ``FastCrossMarketPoller`` — parallel ThreadPoolExecutor HTTP
              fallback reading Yahoo ``preMarketPrice`` / ``postMarketPrice``,
              covering 24h weekdays (closing the 05:00-08:00 blind spot),
              adding ``ES=F``, ``TWD=X``, ``^TNX``, ``^VIX``, and TAIFEX 15s VIX.

Emits immediate ``SignalEvent`` updates onto ``LocalPushServer`` AND
dual-writes atomic ``crossmarket_quotes.json``, ``signal.json``, and
``regime_vote_w2.json`` (with hot-lane ``admitted_at``) so the dashboard and
existing bots keep working without breakage.
"""

from __future__ import annotations

import base64
import hashlib
import json
import logging
import os
import socket
import ssl
import struct
import threading
import time
import urllib.parse
import urllib.request
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

from ..regime_vote import write_regime_vote
from ..signal_file import write_signal
from .bus import LocalPushServer, SignalEvent

logger = logging.getLogger(__name__)

TZ_TPE = timezone(timedelta(hours=8))
_WS_GUID = "258EAFA5-E914-47DA-95CA-C5AB0DC85B11"

# Priority order: lower number = higher priority when merging quotes
PROVIDER_PRIORITY = {
    "skos": 1,
    "websocket": 2,
    "taifex_vix": 2,
    "yahoo_ext": 3,
    "yahoo": 4,
}

# Default Capital SKOSQuoteLib overseas futures mapping: (exchange, stock_no) -> canonical symbol
DEFAULT_SKOS_SYMBOLS: tuple[tuple[str, str, str], ...] = (
    ("CME", "NQ0000", "NQ=F"),
    ("CME", "ES0000", "ES=F"),
    ("SGX", "TWN0000", "SGX_TWN"),
    ("OSE", "NK2250000", "^N225"),
)

# Default parallel HTTP symbols (signal tier + alert tier + macro/FX/vol)
SIGNAL_TIER_THRESHOLDS: dict[str, tuple[float, float]] = {
    "SOXX": (-2.5, 2.5),
    "TSM": (-3.5, 3.5),
    "QQQ": (-2.0, 2.0),
    "SGX_TWN": (-1.8, 1.8),
}

ALERT_TIER_THRESHOLDS: dict[str, tuple[float, float]] = {
    "NQ=F": (-1.5, 1.5),
    "ES=F": (-1.5, 1.5),
    "ASML.AS": (-3.0, 3.0),
    "^STOXX50E": (-2.0, 2.0),
    "^N225": (-2.0, 2.0),
    "^KS11": (-2.0, 2.0),
    "^HSI": (-1.5, 1.5),
    "^TWII": (-1.5, 1.5),
    "000001.SS": (-1.5, 1.5),
    "TWD=X": (-0.8, 0.8),
    "^TNX": (-3.0, 3.0),
    "^VIX": (-10.0, 10.0),
}

# Macro context symbols excluded from directional equity quorum
_NON_EQUITY_QUORUM_EXCLUDE = frozenset({"TWD=X", "^TNX", "^VIX", "TAIFEX_VIX"})


@dataclass
class LiveQuote:
    """Normalized real-time quote from any streaming or HTTP connector."""

    symbol: str
    price: float
    prev_close: float
    pct: float
    quote_ts: float
    session_phase: str = "regular"   # regular | pre | post | futures
    provider: str = "yahoo"
    fresh: bool = True
    age_s: float = 0.0
    bid: float = 0.0
    ask: float = 0.0

    def to_dashboard_dict(self) -> dict:
        tier = "signal" if self.symbol in SIGNAL_TIER_THRESHOLDS else "alert"
        down, up = SIGNAL_TIER_THRESHOLDS.get(
            self.symbol, ALERT_TIER_THRESHOLDS.get(self.symbol, (-2.0, 2.0))
        )
        return {
            "tier": tier,
            "price": round(self.price, 4),
            "prev_close": round(self.prev_close, 4),
            "pct": round(self.pct, 4),
            "quote_time": int(self.quote_ts),
            "age_s": int(round(self.age_s)),
            "fresh": bool(self.fresh),
            "session_phase": self.session_phase,
            "provider": self.provider,
            "down": down,
            "up": up,
            "vote_down": down,
            "vote_up": up,
        }


# ── Connector 1: Capital API SKOSQuoteLib (Overseas Futures Push) ─────


def parse_skos_foreign_stock(
    stock_obj,
    *,
    symbol_map: dict[tuple[str, str], str] | None = None,
    now_ts: float | None = None,
) -> LiveQuote | None:
    """Convert a Capital API ``SKFOREIGNLONG`` struct into a ``LiveQuote``."""
    try:
        exch = str(getattr(stock_obj, "bstrExchangeNo", "") or "").strip().upper()
        code = str(getattr(stock_obj, "bstrStockNo", "") or "").strip().upper()
        if not code:
            return None
        s_dec = int(getattr(stock_obj, "sDecimal", 0) or 0)
        denom = int(getattr(stock_obj, "nDenominator", 1) or 1)
        scale = float(10 ** max(0, s_dec)) * (float(denom) if denom > 1 else 1.0)
        raw_close = float(getattr(stock_obj, "nClose", 0) or 0)
        raw_ref = float(getattr(stock_obj, "nRef", 0) or 0)
        raw_bid = float(getattr(stock_obj, "nBid", 0) or 0)
        raw_ask = float(getattr(stock_obj, "nAsk", 0) or 0)
        if raw_close <= 0 or raw_ref <= 0:
            return None
        price = raw_close / scale
        prev_close = raw_ref / scale
        pct = (price - prev_close) / prev_close * 100.0
        mapping = symbol_map if symbol_map is not None else {
            (e, s): canon for e, s, canon in DEFAULT_SKOS_SYMBOLS
        }
        canonical = mapping.get((exch, code)) or mapping.get(("", code)) or f"{exch}_{code}"
        ts = now_ts if now_ts is not None else time.time()
        return LiveQuote(
            symbol=canonical,
            price=price,
            prev_close=prev_close,
            pct=pct,
            quote_ts=ts,
            session_phase="futures",
            provider="skos",
            fresh=True,
            age_s=0.0,
            bid=raw_bid / scale if raw_bid > 0 else 0.0,
            ask=raw_ask / scale if raw_ask > 0 else 0.0,
        )
    except (TypeError, ValueError, ZeroDivisionError):
        return None


class SKOSQuoteConnector:
    """Capital API ``SKOSQuoteLib`` real-time overseas futures connector.

    Follows ``CapitalAPI_2.13.57/.../PythonExampleV2/Quote/OSQuote/OSQuote.py``:
    ``SKOSQuoteLib_EnterMonitorLONG()`` -> ``SKOSQuoteLib_RequestStocks(page, nos)``
    -> ``OnNotifyQuoteLONG(nIndex)`` -> ``SKOSQuoteLib_GetStockByIndexLONG``.
    Accepts an injected ``skos_lib`` / ``stock_factory`` for unit testing
    without COM installed.
    """

    def __init__(
        self,
        on_quote,
        *,
        symbols: tuple[tuple[str, str, str], ...] = DEFAULT_SKOS_SYMBOLS,
        skos_lib=None,
        stock_factory=None,
    ) -> None:
        self._on_quote = on_quote
        self._symbols = symbols
        self._symbol_map = {(e.upper(), s.upper()): canon for e, s, canon in symbols}
        self._skos = skos_lib
        self._stock_factory = stock_factory
        self._connected = False

    @property
    def connected(self) -> bool:
        return self._connected

    def request_stocks_string(self) -> str:
        return ",".join(f"{exch},{code}" for exch, code, _canon in self._symbols)

    def start(self) -> tuple[bool, str]:
        """Connect to SKOSQuoteLib and subscribe overseas futures."""
        if self._skos is None:
            return False, "SKOSQuoteLib COM object not provided"
        try:
            rc = self._skos.SKOSQuoteLib_EnterMonitorLONG()
            if rc not in (0, 2003):
                return False, f"SKOSQuoteLib_EnterMonitorLONG returned {rc}"
            self._connected = True
            return True, "connected"
        except Exception as exc:
            return False, f"SKOSQuoteLib start failed: {exc}"

    def subscribe(self, page: int = 0) -> tuple[bool, str]:
        if self._skos is None:
            return False, "SKOSQuoteLib unavailable"
        try:
            spec = self.request_stocks_string()
            res = self._skos.SKOSQuoteLib_RequestStocks(page, spec)
            code = res[-1] if isinstance(res, tuple) else res
            return (code == 0), f"RequestStocks({spec}) -> {code}"
        except Exception as exc:
            return False, f"RequestStocks failed: {exc}"

    def handle_notify_quote(self, n_index: int, *, now_ts: float | None = None) -> LiveQuote | None:
        """Process one ``OnNotifyQuoteLONG(nIndex)`` event."""
        if self._skos is None:
            return None
        try:
            struct_obj = self._stock_factory() if callable(self._stock_factory) else None
            stock_obj, code = self._skos.SKOSQuoteLib_GetStockByIndexLONG(n_index, struct_obj)
            if code != 0:
                return None
            q = parse_skos_foreign_stock(
                stock_obj, symbol_map=self._symbol_map, now_ts=now_ts
            )
            if q is not None and callable(self._on_quote):
                self._on_quote(q)
            return q
        except Exception as exc:
            logger.debug("SKOS handle_notify_quote(%s) failed: %s", n_index, exc)
            return None

    def stop(self) -> None:
        if self._skos is not None and self._connected:
            try:
                self._skos.SKOSQuoteLib_LeaveMonitor()
            except Exception:
                pass
        self._connected = False


# ── Connector 2: Pure-Python Stdlib RFC-6455 WebSocket Client ─────────


class RFC6455WebSocketClient:
    """Minimal pure-Python stdlib RFC-6455 WebSocket client (ws:// and wss://).

    Zero third-party dependencies. Supports masked client text/pong frames,
    unmasked server text/ping/close frames, and extended 16/64-bit lengths.
    """

    def __init__(self, url: str, *, timeout: float = 10.0) -> None:
        self._url = url
        self._timeout = float(timeout)
        self._sock: socket.socket | None = None

    def connect(self) -> None:
        parsed = urllib.parse.urlparse(self._url)
        scheme = parsed.scheme.lower()
        if scheme not in ("ws", "wss"):
            raise ValueError(f"Unsupported WebSocket scheme: {scheme!r}")
        host = parsed.hostname or "127.0.0.1"
        port = parsed.port or (443 if scheme == "wss" else 80)
        path = parsed.path or "/"
        if parsed.query:
            path = f"{path}?{parsed.query}"

        raw_sock = socket.create_connection((host, port), timeout=self._timeout)
        if scheme == "wss":
            ctx = ssl.create_default_context()
            raw_sock = ctx.wrap_socket(raw_sock, server_hostname=host)
        raw_sock.settimeout(self._timeout)

        key = base64.b64encode(os.urandom(16)).decode("ascii")
        expected_accept = base64.b64encode(
            hashlib.sha1((key + _WS_GUID).encode("ascii")).digest()
        ).decode("ascii")

        host_hdr = host if port in (80, 443) else f"{host}:{port}"
        req = (
            f"GET {path} HTTP/1.1\r\n"
            f"Host: {host_hdr}\r\n"
            f"Upgrade: websocket\r\n"
            f"Connection: Upgrade\r\n"
            f"Sec-WebSocket-Key: {key}\r\n"
            f"Sec-WebSocket-Version: 13\r\n\r\n"
        )
        raw_sock.sendall(req.encode("ascii"))

        resp = b""
        while b"\r\n\r\n" not in resp:
            chunk = raw_sock.recv(4096)
            if not chunk:
                raw_sock.close()
                raise ConnectionError("WebSocket handshake closed prematurely")
            resp += chunk
            if len(resp) > 32768:
                raw_sock.close()
                raise ConnectionError("WebSocket handshake headers too large")

        header_block = resp.split(b"\r\n\r\n", 1)[0].decode("latin-1", errors="replace")
        lines = header_block.split("\r\n")
        if not lines or " 101 " not in lines[0]:
            raw_sock.close()
            raise ConnectionError(f"WebSocket upgrade rejected: {lines[0] if lines else ''}")
        headers = {}
        for ln in lines[1:]:
            if ":" in ln:
                k, v = ln.split(":", 1)
                headers[k.strip().lower()] = v.strip()
        if headers.get("sec-websocket-accept") != expected_accept:
            raw_sock.close()
            raise ConnectionError("WebSocket Sec-WebSocket-Accept mismatch")

        self._sock = raw_sock

    def _recv_exact(self, n: int) -> bytes:
        assert self._sock is not None
        out = bytearray()
        while len(out) < n:
            chunk = self._sock.recv(n - len(out))
            if not chunk:
                raise ConnectionError("WebSocket closed")
            out.extend(chunk)
        return bytes(out)

    def _send_frame(self, opcode: int, payload: bytes) -> None:
        assert self._sock is not None
        mask_key = os.urandom(4)
        length = len(payload)
        header = bytearray([0x80 | (opcode & 0x0F)])
        if length < 126:
            header.append(0x80 | length)
        elif length < 65536:
            header.append(0x80 | 126)
            header.extend(struct.pack("!H", length))
        else:
            header.append(0x80 | 127)
            header.extend(struct.pack("!Q", length))
        header.extend(mask_key)
        masked = bytes(b ^ mask_key[i & 3] for i, b in enumerate(payload))
        self._sock.sendall(bytes(header) + masked)

    def send_text(self, text: str) -> None:
        self._send_frame(0x1, text.encode("utf-8"))

    def recv_text(self) -> str | None:
        """Read the next text frame (auto-answering Ping; returns None on Close)."""
        while True:
            hdr = self._recv_exact(2)
            opcode = hdr[0] & 0x0F
            masked = bool(hdr[1] & 0x80)
            length = hdr[1] & 0x7F
            if length == 126:
                length = struct.unpack("!H", self._recv_exact(2))[0]
            elif length == 127:
                length = struct.unpack("!Q", self._recv_exact(8))[0]
            mask = self._recv_exact(4) if masked else b""
            data = self._recv_exact(length) if length > 0 else b""
            if masked:
                data = bytes(b ^ mask[i & 3] for i, b in enumerate(data))
            if opcode == 0x8:  # Close
                return None
            if opcode == 0x9:  # Ping -> Pong
                self._send_frame(0xA, data)
                continue
            if opcode == 0xA:  # Pong
                continue
            if opcode in (0x1, 0x2):
                return data.decode("utf-8", errors="replace")

    def close(self) -> None:
        sock = self._sock
        self._sock = None
        if sock is not None:
            try:
                self._send_frame(0x8, b"")
            except Exception:
                pass
            try:
                sock.close()
            except OSError:
                pass


class FinnhubWebSocketConnector:
    """Background WebSocket quote streamer for Finnhub-compatible JSON streams."""

    def __init__(
        self,
        ws_url: str,
        symbols: list[str],
        on_quote,
        *,
        prev_closes: dict[str, float] | None = None,
        symbol_aliases: dict[str, str] | None = None,
    ) -> None:
        self._ws_url = ws_url
        self._symbols = list(symbols)
        self._on_quote = on_quote
        self._prev_closes = dict(prev_closes or {})
        self._aliases = dict(symbol_aliases or {"OANDA:USD_TWD": "TWD=X"})
        self._stop = threading.Event()
        self._thread: threading.Thread | None = None
        self._client: RFC6455WebSocketClient | None = None

    def update_prev_close(self, symbol: str, prev_close: float) -> None:
        if prev_close > 0:
            self._prev_closes[symbol] = float(prev_close)

    def parse_message(self, raw_text: str, *, now_ts: float | None = None) -> list[LiveQuote]:
        """Parse Finnhub trade frame: ``{"type":"trade","data":[{"s":"TSM","p":365.4,"t":...}]}``."""
        try:
            obj = json.loads(raw_text)
        except ValueError:
            return []
        if not isinstance(obj, dict) or obj.get("type") != "trade":
            return []
        out: list[LiveQuote] = []
        ts_default = now_ts if now_ts is not None else time.time()
        for item in obj.get("data") or []:
            if not isinstance(item, dict):
                continue
            raw_sym = str(item.get("s") or "").strip()
            sym = self._aliases.get(raw_sym, raw_sym)
            try:
                price = float(item.get("p") or 0)
            except (TypeError, ValueError):
                continue
            if not sym or price <= 0:
                continue
            prev = self._prev_closes.get(sym, 0.0)
            if prev <= 0:
                continue
            raw_t = item.get("t")
            q_ts = float(raw_t) / 1000.0 if raw_t and float(raw_t) > 1e12 else float(raw_t or ts_default)
            pct = (price - prev) / prev * 100.0
            out.append(
                LiveQuote(
                    symbol=sym,
                    price=price,
                    prev_close=prev,
                    pct=pct,
                    quote_ts=q_ts,
                    session_phase="extended",
                    provider="websocket",
                    fresh=True,
                    age_s=max(0.0, ts_default - q_ts),
                )
            )
        return out

    def start(self) -> None:
        if not self._ws_url or (self._thread and self._thread.is_alive()):
            return
        self._stop.clear()
        self._thread = threading.Thread(
            target=self._run, name="finnhub-ws-connector", daemon=True
        )
        self._thread.start()

    def _run(self) -> None:
        backoff = 1.0
        while not self._stop.is_set():
            client = RFC6455WebSocketClient(self._ws_url, timeout=15.0)
            self._client = client
            try:
                client.connect()
                backoff = 1.0
                for sym in self._symbols:
                    client.send_text(json.dumps({"type": "subscribe", "symbol": sym}))
                while not self._stop.is_set():
                    msg = client.recv_text()
                    if msg is None:
                        break
                    for q in self.parse_message(msg):
                        if callable(self._on_quote):
                            self._on_quote(q)
            except Exception as exc:
                logger.debug("WebSocket connector reconnecting after: %s", exc)
            finally:
                client.close()
                self._client = None
            if not self._stop.is_set():
                self._stop.wait(backoff)
                backoff = min(30.0, backoff * 2.0)

    def stop(self) -> None:
        self._stop.set()
        if self._client is not None:
            self._client.close()
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None


# ── Connector 3: Parallel HTTP Extended-Hours + TAIFEX 15s VIX ────────


def parse_yahoo_chart_quote(
    symbol: str,
    payload: dict,
    *,
    now_ts: float | None = None,
    max_age_s: float = 900.0,
) -> LiveQuote | None:
    """Parse Yahoo v8 chart JSON, supporting pre/post-market extended prices."""
    try:
        res = (payload.get("chart") or {}).get("result") or []
        if not res:
            return None
        meta = res[0].get("meta") or {}
        prev = float(meta.get("chartPreviousClose") or meta.get("previousClose") or 0)
        if prev <= 0:
            return None

        now = now_ts if now_ts is not None else time.time()
        candidates: list[tuple[float, float, str, str]] = []
        reg_p = meta.get("regularMarketPrice")
        reg_t = meta.get("regularMarketTime")
        if reg_p and reg_t:
            candidates.append((float(reg_t), float(reg_p), "regular", "yahoo"))
        pre_p = meta.get("preMarketPrice")
        pre_t = meta.get("preMarketTime")
        if pre_p and pre_t:
            candidates.append((float(pre_t), float(pre_p), "pre", "yahoo_ext"))
        post_p = meta.get("postMarketPrice")
        post_t = meta.get("postMarketTime")
        if post_p and post_t:
            candidates.append((float(post_t), float(post_p), "post", "yahoo_ext"))
        if not candidates:
            return None
        # Pick the freshest available timestamp across regular/pre/post
        candidates.sort(key=lambda x: x[0], reverse=True)
        q_ts, price, phase, provider = candidates[0]
        if price <= 0:
            return None
        age = max(0.0, now - q_ts)
        pct = (price - prev) / prev * 100.0
        return LiveQuote(
            symbol=symbol,
            price=price,
            prev_close=prev,
            pct=pct,
            quote_ts=q_ts,
            session_phase=phase,
            provider=provider,
            fresh=(age <= max_age_s),
            age_s=age,
        )
    except (TypeError, ValueError, KeyError, IndexError):
        return None


def parse_taifex_vix_json(payload: dict | list, *, now_ts: float | None = None) -> LiveQuote | None:
    """Parse TAIFEX 15-second intraday Taiwan VIX JSON payload."""
    now = now_ts if now_ts is not None else time.time()
    try:
        if isinstance(payload, list) and payload:
            row = payload[-1]
        elif isinstance(payload, dict):
            rows = payload.get("rtdata") or payload.get("data") or [payload]
            row = rows[-1] if isinstance(rows, list) and rows else payload
        else:
            return None
        if not isinstance(row, dict):
            return None
        val = float(row.get("vix") or row.get("last") or row.get("VIX") or row.get("price") or 0)
        prev = float(row.get("prev_close") or row.get("ref") or row.get("PrevClose") or val)
        if val <= 0:
            return None
        pct = ((val - prev) / prev * 100.0) if prev > 0 else 0.0
        return LiveQuote(
            symbol="TAIFEX_VIX",
            price=val,
            prev_close=prev,
            pct=pct,
            quote_ts=now,
            session_phase="regular",
            provider="taifex_vix",
            fresh=True,
            age_s=0.0,
        )
    except (TypeError, ValueError):
        return None


class FastCrossMarketPoller:
    """Parallel HTTP poller closing Yahoo extended-hours & 05:00-08:00 gaps."""

    YAHOO_URL = (
        "https://query1.finance.yahoo.com/v8/finance/chart/{sym}"
        "?interval=1m&range=1d&includePrePost=true"
    )

    def __init__(
        self,
        symbols: list[str] | None = None,
        *,
        max_workers: int = 8,
        timeout_s: float = 8.0,
        fetch_json_fn=None,
    ) -> None:
        self._symbols = symbols or (
            list(SIGNAL_TIER_THRESHOLDS.keys()) + list(ALERT_TIER_THRESHOLDS.keys())
        )
        # Skip SKOS-only synthetic symbols on Yahoo HTTP
        self._symbols = [s for s in self._symbols if s != "SGX_TWN"]
        self._max_workers = max(1, int(max_workers))
        self._timeout_s = float(timeout_s)
        self._fetch_json = fetch_json_fn or self._default_fetch_json

    def _default_fetch_json(self, url: str) -> dict:
        req = urllib.request.Request(
            url, headers={"User-Agent": "Mozilla/5.0 (tai-robot stream)"}
        )
        with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
            return json.loads(resp.read().decode("utf-8", errors="replace"))

    def poll_all(self, *, now_ts: float | None = None) -> dict[str, LiveQuote]:
        """Fetch all configured symbols in parallel."""
        out: dict[str, LiveQuote] = {}

        def _one(sym: str) -> tuple[str, LiveQuote | None]:
            url = self.YAHOO_URL.format(sym=urllib.parse.quote(sym))
            try:
                data = self._fetch_json(url)
                max_age = 1500.0 if (sym.startswith("^") or sym.endswith(".AS") or sym.endswith(".SS")) else 900.0
                return sym, parse_yahoo_chart_quote(sym, data, now_ts=now_ts, max_age_s=max_age)
            except Exception as exc:
                logger.debug("FastCrossMarketPoller(%s) error: %s", sym, exc)
                return sym, None

        with ThreadPoolExecutor(max_workers=min(self._max_workers, max(1, len(self._symbols)))) as pool:
            futs = [pool.submit(_one, s) for s in self._symbols]
            for f in as_completed(futs):
                sym, q = f.result()
                if q is not None:
                    out[sym] = q
        return out


# ── Unified CrossMarketStreamEngine ───────────────────────────────────


class CrossMarketStreamEngine:
    """Merges multi-provider quotes, evaluates shocks with halfway re-arming,
    pushes sub-second SignalEvents, and dual-writes atomic bridge files.
    """

    def __init__(
        self,
        *,
        bridge_dir: str = "",
        push_server: LocalPushServer | None = None,
        quorum_min_symbols: int = 2,
        rearm_ratio: float = 0.5,
        hot_lane_enabled: bool = True,
    ) -> None:
        self._bridge_dir = bridge_dir
        self._push = push_server
        self._quorum_min = max(1, int(quorum_min_symbols))
        self._rearm_ratio = float(rearm_ratio)
        self._hot_lane_enabled = bool(hot_lane_enabled)
        self._lock = threading.Lock()
        self._quotes: dict[str, LiveQuote] = {}
        # Halfway-retreat re-arming latch: True while currently breached;
        # resets to False once signal-tier max breach retreats below rearm_ratio * threshold.
        self._risk_off_latched: bool = False
        self._vote_written_session: dict[str, str] = {}

    def ingest_quote(self, quote: LiveQuote) -> None:
        """Merge a quote respecting provider priority and freshness."""
        with self._lock:
            cur = self._quotes.get(quote.symbol)
            if cur is not None:
                p_new = PROVIDER_PRIORITY.get(quote.provider, 99)
                p_cur = PROVIDER_PRIORITY.get(cur.provider, 99)
                # Prefer higher-priority provider if still fresh (<120s old),
                # otherwise accept newer quote_ts.
                if p_cur < p_new and cur.fresh and (quote.quote_ts - cur.quote_ts) < 120.0:
                    return
            self._quotes[quote.symbol] = quote

    def snapshot_quotes(self) -> dict[str, LiveQuote]:
        with self._lock:
            return dict(self._quotes)

    def evaluate(self, *, now: datetime | None = None) -> list[SignalEvent]:
        """Evaluate current merged quotes, emit push events, and dual-write JSON files."""
        moment = now or datetime.now(TZ_TPE)
        quotes = self.snapshot_quotes()
        emitted: list[SignalEvent] = []

        up_syms: list[str] = []
        down_syms: list[str] = []
        sig_down_breaches: list[tuple[str, float, float]] = []
        sig_down_max_ratio = 0.0

        for sym, q in quotes.items():
            if not q.fresh or sym in _NON_EQUITY_QUORUM_EXCLUDE:
                continue
            lo, hi = SIGNAL_TIER_THRESHOLDS.get(
                sym, ALERT_TIER_THRESHOLDS.get(sym, (-2.0, 2.0))
            )
            if q.pct <= lo:
                down_syms.append(sym)
                if sym in SIGNAL_TIER_THRESHOLDS:
                    sig_down_breaches.append((sym, q.pct, lo))
            elif q.pct >= hi:
                up_syms.append(sym)
            if sym in SIGNAL_TIER_THRESHOLDS and lo < 0 and q.pct < 0:
                sig_down_max_ratio = max(sig_down_max_ratio, q.pct / lo)

        # Halfway-retreat re-arming: once downside move retreats < 50% of threshold,
        # re-arm so a second shock wave in the same session can fire risk_off again!
        if self._risk_off_latched and sig_down_max_ratio < self._rearm_ratio:
            self._risk_off_latched = False

        # 1. Fast risk_off push on downside signal-tier breach + quorum (no opposing up)
        if sig_down_breaches and len(down_syms) >= self._quorum_min and not up_syms:
            if not self._risk_off_latched:
                self._risk_off_latched = True
                desc = ", ".join(f"{s} {p:+.2f}%" for s, p, _ in sorted(sig_down_breaches))
                ev = SignalEvent(
                    event_type="risk_off",
                    source="W2",
                    direction="bearish",
                    severity="high",
                    reason=f"streaming downside breach: {desc}",
                    ts=moment.isoformat(timespec="seconds"),
                    payload={
                        "breaches": {s: round(p, 3) for s, p, _ in sig_down_breaches},
                        "down_quorum": sorted(down_syms),
                    },
                )
                emitted.append(ev)
                if self._push is not None:
                    self._push.publish(ev)
                if self._bridge_dir:
                    write_signal(
                        os.path.join(self._bridge_dir, "signal.json"),
                        action="risk_off",
                        severity="high",
                        source="crossmarket-stream",
                        reason=ev.reason,
                        direction="bearish",
                        now=moment,
                    )

        # 2. Directional regime vote quorum (with hot-lane admitted_at)
        vote_dir = None
        if len(down_syms) >= self._quorum_min and not up_syms:
            vote_dir = "trending-down"
        elif len(up_syms) >= self._quorum_min and not down_syms:
            vote_dir = "trending-up"

        session_key = self._target_night_session_key(moment)
        if vote_dir and self._vote_written_session.get(session_key) != vote_dir:
            self._vote_written_session[session_key] = vote_dir
            ev = SignalEvent(
                event_type="vote_update",
                source="W2",
                direction="bearish" if vote_dir == "trending-down" else "bullish",
                severity="info",
                reason=f"W2 quorum {vote_dir} ({', '.join(sorted(down_syms if vote_dir == 'trending-down' else up_syms))})",
                ts=moment.isoformat(timespec="seconds"),
                payload={"session": session_key, "vote": vote_dir},
            )
            emitted.append(ev)
            if self._push is not None:
                self._push.publish(ev)
            if self._bridge_dir:
                write_regime_vote(
                    os.path.join(self._bridge_dir, "regime_vote.json"),
                    direction=vote_dir,
                    expires_after_session=session_key,
                    source="W2",
                    now=moment,
                    hot_lane_enabled=self._hot_lane_enabled,
                )

        # 3. Dual-write dashboard-compatible crossmarket_quotes.json
        if self._bridge_dir and quotes:
            self._write_quotes_sidecar(quotes, up_syms, down_syms, vote_dir, moment)

        return emitted

    @staticmethod
    def _target_night_session_key(now: datetime) -> str:
        tpe = now.astimezone(TZ_TPE) if now.tzinfo else now.replace(tzinfo=TZ_TPE)
        if tpe.hour < 5:
            open_date = (tpe - timedelta(days=1)).strftime("%Y-%m-%d")
        else:
            open_date = tpe.strftime("%Y-%m-%d")
        return f"{open_date}|NIGHT"

    def _write_quotes_sidecar(
        self,
        quotes: dict[str, LiveQuote],
        up_syms: list[str],
        down_syms: list[str],
        vote_dir: str | None,
        now: datetime,
    ) -> None:
        os.makedirs(self._bridge_dir, exist_ok=True)
        out = os.path.join(self._bridge_dir, "crossmarket_quotes.json")
        payload = {
            "version": 1,
            "asof": now.isoformat(timespec="seconds"),
            "streaming": True,
            "quorum": {
                "direction": vote_dir or "neutral",
                "up": sorted(up_syms),
                "down": sorted(down_syms),
                "min_symbols": self._quorum_min,
            },
            "quotes": {sym: q.to_dashboard_dict() for sym, q in sorted(quotes.items())},
        }
        tmp = f"{out}.{os.getpid()}.tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(payload, f, indent=2, ensure_ascii=False)
        os.replace(tmp, out)
