"""Persistent low-latency streaming signal daemon for tai-robot.

Replaces cold-start n8n 5m / 30m / daily cron subprocesses with one
long-lived Python process that combines:
  1. Local NDJSON TCP push bus (``LocalPushServer``, default 127.0.0.1:18765)
     for sub-second event delivery to live bots, while dual-writing existing
     bridge JSON files (``signal.json``, ``crossmarket_quotes.json``,
     ``regime_vote_w2.json``, ``regime_vote_w3.json``, ``regime_vote_w4.json``)
     for 100% backward compatibility.
  2. Cross-market stream: optional Capital ``SKOSQuoteLib`` COM overseas
     futures + optional Finnhub RFC-6455 WebSocket + 15-second parallel
     extended-hours HTTP + TAIFEX 15s VIX poller with halfway-retreat
     re-arming.
  3. Fast news stream: ETag / If-Modified-Since (304) parallel poller across
     MOPS 重大訊息, Anue 鉅亨網 JSON API, and RSS feeds -> 4-layer
     ``NewsSignalPipeline`` with Tier-1 M5 fast-track and parallel L3.
  4. Fast TAIFEX chips stream: 15:30 direct TAIFEX download (+ OpenAPI
     fallback) with 散戶小台多空比 (MTX retail ratio) and TXO PCR.

Usage::
    python -m scripts.news_bridge.stream_daemon --bridge-dir data/news_bridge
    python -m scripts.news_bridge.stream_daemon --bridge-dir data/news_bridge --once
"""

from __future__ import annotations

import argparse
import json
import logging
import os
import signal
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

# Allow direct script execution (`python scripts/news_bridge/stream_daemon.py`)
_REPO_ROOT = Path(__file__).resolve().parents[2]
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from src.news.pipeline import NewsSignalPipeline, load_pipeline_config
from src.news.pipeline.router import MarketSnapshot
from src.news.streaming.bus import DEFAULT_BUS_HOST, DEFAULT_BUS_PORT, LocalPushServer
from src.news.streaming.chips_fast import FastChipsRunner
from src.news.streaming.market_stream import (
    CrossMarketStreamEngine,
    FastCrossMarketPoller,
    FinnhubWebSocketConnector,
    SKOSQuoteConnector,
)
from src.news.streaming.news_stream import FastNewsPoller

logger = logging.getLogger("tai_robot.stream_daemon")

TZ_TPE = timezone(timedelta(hours=8))

DEFAULT_RSS_FEEDS: tuple[str, ...] = (
    "https://feeds.reuters.com/reuters/businessNews",
    "https://search.cnbc.com/rs/search/combinedcms/view.xml?partnerId=wrss01&id=100003114",
    "https://news.google.com/rss/search?q=TSMC+OR+Nvidia+OR+Fed+OR+TAIEX&hl=en-US&gl=US&ceid=US:en",
    "https://news.google.com/rss/search?q=%E5%8F%B0%E7%A9%8D%E9%9B%BB+OR+%E5%8F%B0%E6%8C%87%E6%9C%9F+OR+%E8%81%AF%E6%BA%96%E6%9C%83&hl=zh-TW&gl=TW&ceid=TW:zh-Hant",
)


def _atomic_write_json(path: str, data: dict[str, Any]) -> None:
    os.makedirs(os.path.dirname(os.path.abspath(path)), exist_ok=True)
    tmp = f"{path}.tmp.{os.getpid()}"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(data, f, ensure_ascii=False, indent=2)
    os.replace(tmp, path)


def _append_run_jsonl(bridge_dir: str, workflow: str, record: dict[str, Any]) -> None:
    if not bridge_dir:
        return
    runs_dir = os.path.join(bridge_dir, "runs")
    os.makedirs(runs_dir, exist_ok=True)
    path = os.path.join(runs_dir, f"{workflow}.jsonl")
    try:
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(record, ensure_ascii=False) + "\n")
    except OSError as exc:
        logger.debug("Failed appending %s run log: %s", workflow, exc)


def _build_market_snapshot(engine: CrossMarketStreamEngine) -> MarketSnapshot:
    quotes = engine.snapshot_quotes()
    raw: dict[str, dict[str, Any]] = {}
    lines: list[str] = []
    for sym, q in sorted(quotes.items()):
        raw[sym] = {
            "price": q.price,
            "prev_close": q.prev_close,
            "pct": q.pct,
            "quote_time": q.quote_ts,
            "fresh": q.fresh,
            "provider": q.provider,
        }
        state = "" if q.fresh else " (stale)"
        lines.append(f"- {sym}: {q.pct:+.2f}% [{q.provider}]{state}")
    return MarketSnapshot(quotes=raw, summary_text="\n".join(lines[:12]))


class StreamingSignalDaemon:
    """Coordinated streaming daemon owning push bus + market/news/chips lanes."""

    def __init__(
        self,
        *,
        bridge_dir: str,
        host: str = DEFAULT_BUS_HOST,
        port: int = DEFAULT_BUS_PORT,
        market_interval_s: float = 15.0,
        news_interval_s: float = 180.0,
        chips_interval_s: float = 300.0,
        market_poller: FastCrossMarketPoller | None = None,
        market_engine: CrossMarketStreamEngine | None = None,
        news_poller: FastNewsPoller | None = None,
        chips_runner: FastChipsRunner | None = None,
        ws_connector: FinnhubWebSocketConnector | None = None,
        skos_connector: SKOSQuoteConnector | None = None,
    ) -> None:
        self.bridge_dir = bridge_dir
        self.market_interval_s = max(1.0, float(market_interval_s))
        self.news_interval_s = max(10.0, float(news_interval_s))
        self.chips_interval_s = max(30.0, float(chips_interval_s))

        self.push_server = LocalPushServer(host=host, port=port)
        self.market_engine = market_engine or CrossMarketStreamEngine(
            bridge_dir=bridge_dir,
            push_server=self.push_server,
        )
        self.market_poller = market_poller or FastCrossMarketPoller()
        self.news_poller = news_poller
        self.chips_runner = chips_runner or FastChipsRunner(
            bridge_dir=bridge_dir,
            push_server=self.push_server,
        )
        self.ws_connector = ws_connector
        self.skos_connector = skos_connector

        self._stop = threading.Event()
        self._health: dict[str, Any] = {
            "started_at": "",
            "port": port,
            "market_ticks": 0,
            "news_ticks": 0,
            "chips_ticks": 0,
            "last_market_ts": "",
            "last_news_ts": "",
            "last_chips_ts": "",
            "errors": {},
        }

    def run_market_once(self, *, now: datetime | None = None) -> int:
        moment = now or datetime.now(TZ_TPE)
        quotes = self.market_poller.poll_all(now_ts=moment.timestamp())
        for q in quotes.values():
            self.market_engine.ingest_quote(q)
            if self.ws_connector is not None and q.prev_close > 0:
                self.ws_connector.update_prev_close(q.symbol, q.prev_close)
        events = self.market_engine.evaluate(now=moment)
        self._health["market_ticks"] += 1
        self._health["last_market_ts"] = moment.isoformat(timespec="seconds")
        _append_run_jsonl(
            self.bridge_dir,
            "W2",
            {
                "ts": moment.isoformat(timespec="seconds"),
                "mode": "stream_daemon",
                "quotes": len(quotes),
                "events": len(events),
                "event_types": [e.event_type for e in events],
            },
        )
        return len(events)

    def run_news_once(self, *, now: datetime | None = None) -> int:
        if self.news_poller is None:
            return 0
        moment = now or datetime.now(TZ_TPE)
        snapshot = _build_market_snapshot(self.market_engine)
        report, events = self.news_poller.poll_and_route(market=snapshot, now=moment)
        self._health["news_ticks"] += 1
        self._health["last_news_ts"] = moment.isoformat(timespec="seconds")
        _append_run_jsonl(
            self.bridge_dir,
            "W3",
            {
                "ts": moment.isoformat(timespec="seconds"),
                "mode": "stream_daemon",
                "input": report.input_count,
                "l1_kept": report.l1_kept_count,
                "l3_succeeded": report.l3_succeeded,
                "session_net": report.routing.session_net,
                "vote": report.routing.vote_direction,
                "events": len(events),
                "elapsed_ms": round(report.elapsed_ms, 1),
            },
        )
        return len(events)

    def run_chips_once(self, *, now: datetime | None = None) -> bool:
        moment = now or datetime.now(TZ_TPE)
        snap, ev = self.chips_runner.poll_once(now=moment)
        self._health["chips_ticks"] += 1
        self._health["last_chips_ts"] = moment.isoformat(timespec="seconds")
        if snap is not None:
            _append_run_jsonl(
                self.bridge_dir,
                "W4",
                {
                    "ts": moment.isoformat(timespec="seconds"),
                    "mode": "stream_daemon",
                    "trade_date": snap.trade_date,
                    "source": snap.source,
                    "foreign_tx_net_oi": snap.foreign_tx_net_oi,
                    "mtx_retail_ratio": snap.mtx_retail_ratio,
                    "txo_pcr": snap.txo_pcr,
                    "vote": snap.vote_direction,
                    "event_emitted": ev is not None,
                },
            )
        return snap is not None

    def write_health(self, *, now: datetime | None = None) -> None:
        if not self.bridge_dir:
            return
        moment = now or datetime.now(TZ_TPE)
        payload = dict(self._health)
        payload["updated_at"] = moment.isoformat(timespec="seconds")
        payload["port"] = self.push_server.port
        payload["subscribers"] = self.push_server.client_count
        payload["active_quotes"] = len(self.market_engine.snapshot_quotes())
        _atomic_write_json(os.path.join(self.bridge_dir, "stream_health.json"), payload)

    def run_once(self, *, now: datetime | None = None) -> dict[str, Any]:
        """Run one synchronous pass across all lanes (for CLI ``--once`` / tests)."""
        moment = now or datetime.now(TZ_TPE)
        self._health["started_at"] = moment.isoformat(timespec="seconds")
        self.push_server.start()
        try:
            m_ev = self.run_market_once(now=moment)
            n_ev = self.run_news_once(now=moment)
            c_ok = self.run_chips_once(now=moment)
            self.write_health(now=moment)
            return {
                "market_events": m_ev,
                "news_events": n_ev,
                "chips_ok": c_ok,
                "port": self.push_server.port,
            }
        finally:
            self.push_server.stop()

    def stop(self) -> None:
        self._stop.set()

    def serve_forever(self) -> None:
        """Start push server + optional WS/SKOS connectors and loop until stopped."""
        self._stop.clear()
        self._health["started_at"] = datetime.now(TZ_TPE).isoformat(timespec="seconds")
        self.push_server.start()
        if self.ws_connector is not None:
            self.ws_connector.start()
        if self.skos_connector is not None:
            self.skos_connector.start()

        next_market = 0.0
        next_news = 0.0
        next_chips = 0.0

        try:
            while not self._stop.is_set():
                mono = time.monotonic()
                now = datetime.now(TZ_TPE)

                if mono >= next_market:
                    try:
                        self.run_market_once(now=now)
                    except Exception as exc:
                        logger.warning("Market lane error: %s", exc)
                        self._health["errors"]["market"] = str(exc)
                    next_market = mono + self.market_interval_s

                if mono >= next_news:
                    try:
                        self.run_news_once(now=now)
                    except Exception as exc:
                        logger.warning("News lane error: %s", exc)
                        self._health["errors"]["news"] = str(exc)
                    next_news = mono + self.news_interval_s

                # Chips lane runs post-close (15:25 - 18:00 TPE on weekdays)
                if mono >= next_chips:
                    hhmm = now.hour * 100 + now.minute
                    if now.weekday() < 5 and 1525 <= hhmm <= 1800:
                        try:
                            self.run_chips_once(now=now)
                        except Exception as exc:
                            logger.warning("Chips lane error: %s", exc)
                            self._health["errors"]["chips"] = str(exc)
                    next_chips = mono + self.chips_interval_s

                self.write_health(now=now)
                self._stop.wait(timeout=1.0)
        finally:
            if self.ws_connector is not None:
                self.ws_connector.stop()
            if self.skos_connector is not None:
                self.skos_connector.stop()
            self.push_server.stop()


def build_default_daemon(args: argparse.Namespace) -> StreamingSignalDaemon:
    """Build a production daemon from CLI flags and optional news_filter.yaml."""
    cfg = load_pipeline_config(
        overrides={
            "router": {
                "t1_m5_fast_track": True,
                "t1_m5_first_sighting_weight": 0.90,
            }
        }
    )
    api_key = os.environ.get("GEMINI_API_KEY", "").strip()
    news_poller: FastNewsPoller | None = None

    daemon = StreamingSignalDaemon(
        bridge_dir=args.bridge_dir,
        host=args.host,
        port=args.port,
        market_interval_s=args.market_interval,
        news_interval_s=args.news_interval,
        chips_interval_s=args.chips_interval,
    )

    if not args.no_news:
        pipeline = NewsSignalPipeline(cfg, api_key=api_key)
        news_poller = FastNewsPoller(
            pipeline,
            rss_feeds=list(DEFAULT_RSS_FEEDS),
            enable_mops=True,
            enable_anue_json=True,
            bridge_dir=args.bridge_dir,
            push_server=daemon.push_server,
            emit_risk_off_enabled=True,
            interval_minutes=max(1.0, args.news_interval / 60.0),
        )
        daemon.news_poller = news_poller

    ws_url = args.ws_url
    if not ws_url:
        fh_key = os.environ.get("FINNHUB_API_KEY", "").strip()
        if fh_key:
            ws_url = f"wss://ws.finnhub.io?token={fh_key}"
    if ws_url:
        daemon.ws_connector = FinnhubWebSocketConnector(
            ws_url,
            symbols=("TSM", "NVDA", "SOXX", "QQQ", "OANDA:USD_TWD"),
            on_quote=daemon.market_engine.ingest_quote,
        )

    if args.enable_skos:
        daemon.skos_connector = SKOSQuoteConnector(
            on_quote=daemon.market_engine.ingest_quote,
        )

    return daemon


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="tai-robot streaming signal daemon")
    parser.add_argument("--bridge-dir", default="data/news_bridge", help="Shared news bridge directory")
    parser.add_argument("--host", default=DEFAULT_BUS_HOST, help="Local push server host")
    parser.add_argument("--port", type=int, default=DEFAULT_BUS_PORT, help="Local push server TCP port")
    parser.add_argument("--market-interval", type=float, default=15.0, help="Cross-market poll interval (s)")
    parser.add_argument("--news-interval", type=float, default=180.0, help="News ETag/MOPS/Anue poll interval (s)")
    parser.add_argument("--chips-interval", type=float, default=300.0, help="TAIFEX chips poll interval (s)")
    parser.add_argument("--ws-url", default="", help="Optional Finnhub/WebSocket stream URL")
    parser.add_argument("--enable-skos", action="store_true", help="Enable Capital SKOSQuoteLib COM overseas feed")
    parser.add_argument("--no-news", action="store_true", help="Disable news lane (market + chips only)")
    parser.add_argument("--once", action="store_true", help="Run one pass and exit")
    parser.add_argument("--log-level", default="INFO", help="Logging level")
    args = parser.parse_args(argv)

    logging.basicConfig(
        level=getattr(logging, args.log_level.upper(), logging.INFO),
        format="%(asctime)s %(levelname)s %(name)s: %(message)s",
    )

    daemon = build_default_daemon(args)

    def _handle_sig(_signum, _frame):
        daemon.stop()

    try:
        signal.signal(signal.SIGINT, _handle_sig)
        signal.signal(signal.SIGTERM, _handle_sig)
    except (ValueError, OSError):
        pass

    if args.once:
        res = daemon.run_once()
        print(json.dumps(res, ensure_ascii=False))
        return 0

    daemon.serve_forever()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
