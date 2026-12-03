"""Sub-second local loopback NDJSON TCP push bus for streaming trading signals.

Pure Python stdlib (``socket`` + ``threading`` + ``queue``). Zero external
dependencies. Binds strictly to loopback (``127.0.0.1`` / ``::1``) so no
external host can inject signals.

Each message is one UTF-8 JSON line terminated by ``\\n``. Slow or dead
subscribers are pruned cleanly without ever blocking publishers.
"""

from __future__ import annotations

import json
import logging
import queue
import socket
import threading
import time
import uuid
from collections import deque
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone

logger = logging.getLogger(__name__)

TZ_TPE = timezone(timedelta(hours=8))
DEFAULT_BUS_HOST = "127.0.0.1"
DEFAULT_BUS_PORT = 18765
_ALLOWED_HOSTS = frozenset({"127.0.0.1", "localhost", "::1"})


def _now_tpe_iso() -> str:
    return datetime.now(TZ_TPE).isoformat(timespec="seconds")


@dataclass(frozen=True)
class SignalEvent:
    """One structured real-time event broadcast across the local push bus."""

    event_type: str  # risk_off | market_shock | news_catalyst | microstructure | chips_update | vote_update | heartbeat
    source: str      # W2 | W3 | W4 | SKCOM_BEST5 | SKOS | STREAM
    direction: str = "neutral"   # bullish | bearish | neutral
    severity: str = "info"       # info | high | critical
    symbol: str = ""
    reason: str = ""
    ts: str = field(default_factory=_now_tpe_iso)
    event_id: str = field(default_factory=lambda: str(uuid.uuid4()))
    payload: dict = field(default_factory=dict)

    def to_dict(self) -> dict:
        return {
            "v": 1,
            "event_id": self.event_id,
            "event_type": self.event_type,
            "source": self.source,
            "direction": self.direction,
            "severity": self.severity,
            "symbol": self.symbol,
            "reason": self.reason,
            "ts": self.ts,
            "payload": self.payload,
        }

    def to_json_line(self) -> bytes:
        return (json.dumps(self.to_dict(), ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8")

    @classmethod
    def from_json_line(cls, raw: str | bytes) -> SignalEvent | None:
        try:
            text = raw.decode("utf-8", errors="replace") if isinstance(raw, (bytes, bytearray)) else str(raw)
            text = text.strip()
            if not text:
                return None
            obj = json.loads(text)
            if not isinstance(obj, dict) or not obj.get("event_type"):
                return None
            raw_ts = obj.get("ts")
            # Keep a missing stamp empty. Filling "now" would make a replayed
            # event with no timestamp look fresh to the consumer.
            ts = raw_ts if isinstance(raw_ts, str) else ""
            return cls(
                event_type=str(obj.get("event_type", "")),
                source=str(obj.get("source", "")),
                direction=str(obj.get("direction", "neutral")),
                severity=str(obj.get("severity", "info")),
                symbol=str(obj.get("symbol", "")),
                reason=str(obj.get("reason", "")),
                ts=ts,
                event_id=str(obj.get("event_id") or str(uuid.uuid4())),
                payload=obj.get("payload") if isinstance(obj.get("payload"), dict) else {},
            )
        except (ValueError, TypeError):
            return None


class LocalPushServer:
    """Loopback NDJSON TCP broadcaster for streaming signal events.

    Binds strictly to loopback. Publishes events in O(N_clients) without
    blocking on unresponsive peers. Keeps a bounded replay buffer so
    reconnecting bots immediately receive recent high-severity events.
    """

    def __init__(
        self,
        host: str = DEFAULT_BUS_HOST,
        port: int = DEFAULT_BUS_PORT,
        *,
        replay_size: int = 50,
    ) -> None:
        if host not in _ALLOWED_HOSTS:
            raise ValueError(f"LocalPushServer only binds loopback, got {host!r}")
        self._host = host
        self._port = int(port)
        self._replay: deque[bytes] = deque(maxlen=max(0, int(replay_size)))
        self._lock = threading.Lock()
        self._clients: list[socket.socket] = []
        self._sock: socket.socket | None = None
        self._stop_event = threading.Event()
        self._accept_thread: threading.Thread | None = None
        self._published_count = 0

    @property
    def port(self) -> int:
        if self._sock is not None:
            try:
                return int(self._sock.getsockname()[1])
            except OSError:
                pass
        return self._port

    @property
    def client_count(self) -> int:
        with self._lock:
            return len(self._clients)

    @property
    def published_count(self) -> int:
        with self._lock:
            return self._published_count

    def start(self) -> int:
        """Bind loopback socket and start accept daemon thread. Returns bound port."""
        if self._sock is not None:
            return self.port
        self._stop_event.clear()
        srv = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        srv.bind((self._host, self._port))
        srv.listen(32)
        srv.settimeout(0.5)
        self._sock = srv
        self._accept_thread = threading.Thread(
            target=self._accept_loop, name="signal-push-accept", daemon=True
        )
        self._accept_thread.start()
        return self.port

    def _accept_loop(self) -> None:
        while not self._stop_event.is_set() and self._sock is not None:
            try:
                conn, addr = self._sock.accept()
            except socket.timeout:
                continue
            except OSError:
                break
            peer_ip = addr[0] if addr else ""
            if peer_ip not in _ALLOWED_HOSTS:
                try:
                    conn.close()
                except OSError:
                    pass
                continue
            try:
                conn.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                conn.settimeout(1.0)
            except OSError:
                pass
            with self._lock:
                replay_lines = list(self._replay)
                self._clients.append(conn)
            if replay_lines:
                try:
                    conn.sendall(b"".join(replay_lines))
                except OSError:
                    self._drop_client(conn)

    def _drop_client(self, conn: socket.socket) -> None:
        with self._lock:
            if conn in self._clients:
                self._clients.remove(conn)
        try:
            conn.close()
        except OSError:
            pass

    def publish(self, event: SignalEvent) -> int:
        """Broadcast one SignalEvent to all connected subscribers. Returns delivered count."""
        line = event.to_json_line()
        with self._lock:
            self._replay.append(line)
            self._published_count += 1
            clients = list(self._clients)
        delivered = 0
        dead: list[socket.socket] = []
        for conn in clients:
            try:
                conn.sendall(line)
                delivered += 1
            except OSError:
                dead.append(conn)
        for conn in dead:
            self._drop_client(conn)
        return delivered

    def stop(self) -> None:
        """Shut down listener and close all client sockets cleanly."""
        self._stop_event.set()
        srv = self._sock
        self._sock = None
        if srv is not None:
            try:
                srv.close()
            except OSError:
                pass
        with self._lock:
            clients = list(self._clients)
            self._clients.clear()
        for conn in clients:
            try:
                conn.close()
            except OSError:
                pass
        if self._accept_thread is not None:
            self._accept_thread.join(timeout=2.0)
            self._accept_thread = None


class LocalPushClient:
    """Non-blocking loopback NDJSON TCP subscriber with automatic reconnect.

    Designed for main-thread consumers (Tk / LiveRunner): network I/O runs
    on a single daemon thread and enqueues parsed ``SignalEvent`` objects
    into a bounded queue drained via ``drain_events()``.
    """

    def __init__(
        self,
        host: str = DEFAULT_BUS_HOST,
        port: int = DEFAULT_BUS_PORT,
        *,
        max_queue: int = 500,
        reconnect_min_s: float = 0.5,
        reconnect_max_s: float = 15.0,
        dedup_window: int = 500,
    ) -> None:
        self._host = host
        self._port = int(port)
        self._queue: queue.Queue[SignalEvent] = queue.Queue(maxsize=max(10, int(max_queue)))
        self._reconnect_min = max(0.05, float(reconnect_min_s))
        self._reconnect_max = max(self._reconnect_min, float(reconnect_max_s))
        self._seen_ids: deque[str] = deque(maxlen=max(16, int(dedup_window)))
        self._seen_set: set[str] = set()
        self._stop_event = threading.Event()
        self._connected = False
        self._sock: socket.socket | None = None
        self._thread: threading.Thread | None = None

    @property
    def connected(self) -> bool:
        return self._connected

    def start(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._stop_event.clear()
        self._thread = threading.Thread(
            target=self._run_loop, name="signal-push-client", daemon=True
        )
        self._thread.start()

    def _remember(self, event_id: str) -> bool:
        """Return True if event_id is new; False if duplicate."""
        if not event_id:
            return True
        if event_id in self._seen_set:
            return False
        if len(self._seen_ids) == self._seen_ids.maxlen:
            evicted = self._seen_ids.popleft()
            self._seen_set.discard(evicted)
        self._seen_ids.append(event_id)
        self._seen_set.add(event_id)
        return True

    def _enqueue(self, event: SignalEvent) -> None:
        if not self._remember(event.event_id):
            return
        try:
            self._queue.put_nowait(event)
        except queue.Full:
            try:
                self._queue.get_nowait()
                self._queue.put_nowait(event)
            except (queue.Empty, queue.Full):
                pass

    def _run_loop(self) -> None:
        backoff = self._reconnect_min
        while not self._stop_event.is_set():
            sock: socket.socket | None = None
            try:
                sock = socket.create_connection((self._host, self._port), timeout=2.0)
                sock.settimeout(0.5)
                self._sock = sock
                self._connected = True
                backoff = self._reconnect_min
                buf = b""
                while not self._stop_event.is_set():
                    try:
                        chunk = sock.recv(4096)
                    except socket.timeout:
                        continue
                    if not chunk:
                        break
                    buf += chunk
                    while b"\n" in buf:
                        line, buf = buf.split(b"\n", 1)
                        ev = SignalEvent.from_json_line(line)
                        if ev is not None:
                            self._enqueue(ev)
            except OSError:
                pass
            finally:
                self._connected = False
                self._sock = None
                if sock is not None:
                    try:
                        sock.close()
                    except OSError:
                        pass
            if not self._stop_event.is_set():
                self._stop_event.wait(backoff)
                backoff = min(self._reconnect_max, backoff * 2.0)

    def drain_events(self, max_items: int = 100) -> list[SignalEvent]:
        """Drain up to ``max_items`` pending SignalEvents without blocking."""
        out: list[SignalEvent] = []
        for _ in range(max_items):
            try:
                out.append(self._queue.get_nowait())
            except queue.Empty:
                break
        return out

    def stop(self) -> None:
        self._stop_event.set()
        sock = self._sock
        if sock is not None:
            try:
                sock.close()
            except OSError:
                pass
        if self._thread is not None:
            self._thread.join(timeout=2.0)
            self._thread = None
