"""Comprehensive tests for the Streaming Signal Architecture (Branch 3).

Covers:
1. LocalPushServer + LocalPushClient NDJSON TCP push bus (broadcast, replay, dedup).
2. MicrostructureMonitor + parse_com_best5_args (exact SKCOM 27-arg interleaved
   OnNotifyBest5LONG callback tuple, nSimulate filter, OBI, spread widening,
   aggressive tick delta, TXF-TSEA basis shock, cooldown).
3. SKOSQuoteConnector foreign futures parsing (CME NQ/ES, SGX TWN).
4. Pure-Python RFC-6455 WebSocket client against a local loopback WS test server
   + FinnhubWebSocketConnector trade parsing.
5. FastCrossMarketPoller extended-hours (pre/post market), TAIFEX 15s VIX parser,
   and CrossMarketStreamEngine provider-priority merge + halfway-retreat re-arming.
6. FastNewsPoller (MOPS 重大訊息, Anue 鉅亨網 JSON, RSS XML, HTTP 304 ETag cache,
   Tier-1 M5 fast-track, parallel L3 workers).
7. FastChipsRunner (direct TAIFEX 15:30 CSV + OpenAPI fallback + MTX retail ratio
   + TXO PCR).
8. StreamingSignalDaemon --once end-to-end smoke + health & runs JSONL output.
"""

from __future__ import annotations

import base64
import hashlib
import json
import os
import socket
import threading
import time
from datetime import datetime, timedelta, timezone
from types import SimpleNamespace

import pytest

from scripts.news_bridge.stream_daemon import StreamingSignalDaemon
from src.news.pipeline import NewsSignalPipeline, load_pipeline_config
from src.news.pipeline.classifier import ClassifiedEvent
from src.news.streaming.bus import LocalPushClient, LocalPushServer, SignalEvent
from src.news.streaming.chips_fast import (
    FastChipsRunner,
    compute_chips_vote,
    compute_mtx_retail_ratio,
    parse_taifex_direct_csv,
    parse_txo_pcr_csv,
)
from src.news.streaming.market_stream import (
    CrossMarketStreamEngine,
    FastCrossMarketPoller,
    FinnhubWebSocketConnector,
    LiveQuote,
    RFC6455WebSocketClient,
    parse_skos_foreign_stock,
    parse_taifex_vix_json,
)
from src.news.streaming.microstructure import (
    Best5Snapshot,
    MicrostructureConfig,
    MicrostructureMonitor,
    parse_com_best5_args,
)
from src.news.streaming.news_stream import (
    FastNewsPoller,
    parse_anue_json_news,
    parse_mops_material_rows,
    parse_rss_xml,
)

TZ_TPE = timezone(timedelta(hours=8))


class TestLocalPushBus:
    def test_broadcast_and_replay_with_dedup(self):
        srv = LocalPushServer(host="127.0.0.1", port=0)
        srv.start()
        try:
            # Publish one event BEFORE client connects (arrives via replay)
            ev1 = SignalEvent(
                event_type="risk_off",
                source="W2",
                direction="bearish",
                severity="high",
                reason="TSM -3.2%, NQ -2.1%",
                ts="2026-12-01T10:00:00+08:00",
                event_id="ev-replay-1",
            )
            srv.publish(ev1)

            cli = LocalPushClient(host="127.0.0.1", port=srv.port, reconnect_max_s=0.1)
            cli.start()
            try:
                deadline = time.monotonic() + 3.0
                got: list[SignalEvent] = []
                while time.monotonic() < deadline and not got:
                    got.extend(cli.drain_events())
                    time.sleep(0.02)
                assert len(got) == 1
                assert got[0].event_id == "ev-replay-1"
                assert got[0].event_type == "risk_off"

                # Duplicate event_id should be deduplicated by client
                srv.publish(ev1)
                ev2 = SignalEvent(
                    event_type="microstructure",
                    source="SKCOM_BEST5",
                    direction="bearish",
                    severity="high",
                    reason="OBI -0.88",
                    ts="2026-12-01T10:00:02+08:00",
                    event_id="ev-live-2",
                )
                srv.publish(ev2)

                deadline = time.monotonic() + 3.0
                got2: list[SignalEvent] = []
                while time.monotonic() < deadline and not got2:
                    got2.extend(cli.drain_events())
                    time.sleep(0.02)
                assert [e.event_id for e in got2] == ["ev-live-2"]
            finally:
                cli.stop()
        finally:
            srv.stop()


class TestMicrostructureAndBest5:
    def test_parse_com_best5_27_args_and_ignore_simulate(self):
        # Exact SKCOM OnNotifyBest5LONG 27-arg interleaved tuple:
        # (sMarketNo, nStockIdx, b1, bq1, b2, bq2, b3, bq3, b4, bq4, b5, bq5,
        #  nExtendBid, nExtendBidQty, a1, aq1, a2, aq2, a3, aq3, a4, aq4, a5, aq5,
        #  nExtendAsk, nExtendAskQty, nSimulate)
        now = datetime(2026, 12, 1, 9, 5, tzinfo=TZ_TPE)
        args = (
            2, 10,
            4100000, 2, 4099000, 2, 4098000, 2, 4097000, 2, 4096000, 2,
            0, 0,
            4100500, 40, 4101000, 40, 4102000, 40, 4103000, 40, 4104000, 40,
            0, 0,
            0,  # nSimulate = 0 (real)
        )
        snap = parse_com_best5_args(args, symbol="TX00", price_scale=100.0, now=now)
        assert snap is not None
        assert snap.best_bid == pytest.approx(41000.0)
        assert snap.best_ask == pytest.approx(41005.0)
        assert snap.spread == pytest.approx(5.0)
        assert snap.imbalance < -0.85

        # nSimulate = 1 must be ignored
        sim_args = args[:-1] + (1,)
        assert parse_com_best5_args(sim_args, symbol="TX00", price_scale=100.0, now=now) is None

    def test_microstructure_detects_obi_spread_tick_and_basis_shocks(self):
        cfg = MicrostructureConfig(
            obi_threshold=0.75,
            obi_min_consecutive=2,
            obi_min_total_qty=40,
            spread_mult=3.0,
            spread_min_pts=10.0,
            tick_delta_threshold=100,
            basis_shock_pts=35.0,
            cooldown_sec=60.0,
        )
        mon = MicrostructureMonitor(cfg, symbol="TX00")
        t0 = datetime(2026, 12, 1, 9, 5, tzinfo=TZ_TPE)

        # Warm up 5 normal tight-spread snapshots (spread=2 pts, balanced book)
        for i in range(5):
            normal = Best5Snapshot(
                symbol="TX00",
                ts=t0 + timedelta(seconds=i),
                bids=((41000.0, 20), (40999.0, 20)),
                asks=((41002.0, 20), (41003.0, 20)),
            )
            assert mon.on_best5(normal) is None

        # Wide spread spike (15 pts >= 3 * 2 and >= 10 pts)
        wide = Best5Snapshot(
            symbol="TX00",
            ts=t0 + timedelta(seconds=10),
            bids=((41000.0, 10), (40995.0, 10)),
            asks=((41015.0, 10), (41020.0, 10)),
        )
        ev_sp = mon.on_best5(wide)
        assert ev_sp is not None
        assert ev_sp.payload["kind"] == "spread_spike"

        # Sustained bearish OBI (2 consecutive snapshots)
        bear_obi = Best5Snapshot(
            symbol="TX00",
            ts=t0 + timedelta(seconds=12),
            bids=((41000.0, 2), (40999.0, 2)),
            asks=((41002.0, 50), (41003.0, 50)),
        )
        assert mon.on_best5(bear_obi) is None  # streak = 1
        ev_obi = mon.on_best5(
            Best5Snapshot(
                symbol="TX00",
                ts=t0 + timedelta(seconds=13),
                bids=bear_obi.bids,
                asks=bear_obi.asks,
            )
        )
        assert ev_obi is not None
        assert ev_obi.payload["kind"] == "obi_imbalance"
        assert ev_obi.direction == "bearish"

        # Aggressive sell tick sweep (-120 contracts)
        ev_tick = mon.on_tick(price=41000.0, qty=120, bid=41000.0, ask=41002.0, ts=t0 + timedelta(seconds=14))
        assert ev_tick is not None
        assert ev_tick.payload["kind"] == "tick_delta"
        assert ev_tick.direction == "bearish"

        # Basis shock: TXF drops 50 pts vs spot TSEA
        assert mon.on_basis(41000.0, 41000.0, ts=t0 + timedelta(seconds=15)) is None
        ev_basis = mon.on_basis(40950.0, 41000.0, ts=t0 + timedelta(seconds=16))
        assert ev_basis is not None
        assert ev_basis.payload["kind"] == "basis_shock"
        assert ev_basis.direction == "bearish"


class TestMarketStreamAndRFC6455:
    def test_skos_foreign_stock_parsing(self):
        stock = SimpleNamespace(
            bstrExchangeNo="CME",
            bstrStockNo="NQ0000",
            nClose=2142050,
            nRef=2185000,
            sDecimal=2,
            nDenominator=1,
        )
        q = parse_skos_foreign_stock(stock, now_ts=2000.0)
        assert q is not None
        assert q.symbol == "NQ=F"
        assert q.provider == "skos"
        assert q.price == pytest.approx(21420.5)
        assert q.pct < -1.9

    def test_rfc6455_websocket_client_roundtrip(self):
        srv_sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
        srv_sock.bind(("127.0.0.1", 0))
        srv_sock.listen(1)
        port = srv_sock.getsockname()[1]
        received_client_msg: list[str] = []

        def _ws_server():
            conn, _ = srv_sock.accept()
            try:
                req = conn.recv(4096).decode("utf-8", errors="ignore")
                key = ""
                for line in req.splitlines():
                    if line.lower().startswith("sec-websocket-key:"):
                        key = line.split(":", 1)[1].strip()
                accept = base64.b64encode(
                    hashlib.sha1((key + "258EAFA5-E914-47DA-95CA-C5AB0DC85B11").encode()).digest()
                ).decode()
                resp = (
                    "HTTP/1.1 101 Switching Protocols\r\n"
                    "Upgrade: websocket\r\n"
                    "Connection: Upgrade\r\n"
                    f"Sec-WebSocket-Accept: {accept}\r\n\r\n"
                )
                conn.sendall(resp.encode())

                hdr = conn.recv(2)
                ln = hdr[1] & 0x7F
                mask = conn.recv(4)
                payload = bytearray(conn.recv(ln))
                for i in range(ln):
                    payload[i] ^= mask[i % 4]
                received_client_msg.append(payload.decode("utf-8"))

                msg = json.dumps({"type": "trade", "data": [{"s": "TSM", "p": 350.0, "t": 1700000000000}]}).encode()
                frame = bytes([0x81, len(msg)]) + msg
                conn.sendall(frame)
                time.sleep(0.1)
            finally:
                conn.close()
                srv_sock.close()

        t = threading.Thread(target=_ws_server, daemon=True)
        t.start()

        client = RFC6455WebSocketClient(f"ws://127.0.0.1:{port}/stream", timeout=3.0)
        client.connect()
        try:
            client.send_text('{"type":"subscribe","symbol":"TSM"}')
            reply = client.recv_text()
            assert reply is not None
            fh = FinnhubWebSocketConnector(
                f"ws://127.0.0.1:{port}/stream",
                symbols=("TSM",),
                on_quote=lambda _q: None,
                prev_closes={"TSM": 365.0},
            )
            quotes = fh.parse_message(reply, now_ts=1700000001.0)
            assert len(quotes) == 1
            assert quotes[0].symbol == "TSM"
            assert quotes[0].pct < -4.0
        finally:
            client.close()
            t.join(timeout=2.0)
        assert received_client_msg == ['{"type":"subscribe","symbol":"TSM"}']

    def test_extended_hours_taifex_vix_and_halfway_rearm(self, tmp_path):
        # TAIFEX 15s VIX parser
        vix_q = parse_taifex_vix_json(
            {"data": [{"vix": "24.80", "prev_close": "20.00"}]},
            now_ts=1700000000.0,
        )
        assert vix_q is not None
        assert vix_q.symbol == "TAIFEX_VIX"
        assert vix_q.pct == pytest.approx(24.0)

        # Extended hours preference (postMarketPrice fresher than regular)
        yahoo_payload = {
            "chart": {
                "result": [{
                    "meta": {
                        "regularMarketPrice": 360.0,
                        "regularMarketTime": 1699990000,
                        "postMarketPrice": 345.0,
                        "postMarketTime": 1700000000,
                        "chartPreviousClose": 360.0,
                    }
                }]
            }
        }
        poller = FastCrossMarketPoller(
            symbols=["TSM"],
            fetch_json_fn=lambda _url: yahoo_payload,
        )
        qs = poller.poll_all(now_ts=1700000010.0)
        assert "TSM" in qs
        assert qs["TSM"].price == pytest.approx(345.0)
        assert qs["TSM"].session_phase == "post"

        # CrossMarketStreamEngine halfway-retreat re-arming (TSM threshold -3.5%)
        now = datetime(2026, 12, 1, 22, 0, tzinfo=TZ_TPE)
        eng = CrossMarketStreamEngine(bridge_dir=str(tmp_path), quorum_min_symbols=2, rearm_ratio=0.5)
        eng.ingest_quote(LiveQuote("TSM", 345.0, 360.0, -4.17, now.timestamp(), "post", "websocket", True, 1.0))
        eng.ingest_quote(LiveQuote("NQ=F", 21400.0, 22000.0, -2.73, now.timestamp(), "futures", "skos", True, 1.0))
        evs1 = eng.evaluate(now=now)
        assert any(e.event_type == "risk_off" for e in evs1)
        assert os.path.exists(tmp_path / "signal.json")
        assert os.path.exists(tmp_path / "crossmarket_quotes.json")

        # Still breached -> latched
        evs2 = eng.evaluate(now=now + timedelta(seconds=15))
        assert not any(e.event_type == "risk_off" for e in evs2)

        # Retreats below 50% of threshold -> re-arms
        t2 = now + timedelta(minutes=20)
        eng.ingest_quote(LiveQuote("TSM", 358.5, 360.0, -0.42, t2.timestamp(), "post", "websocket", True, 1.0))
        eng.ingest_quote(LiveQuote("NQ=F", 21900.0, 22000.0, -0.45, t2.timestamp(), "futures", "skos", True, 1.0))
        eng.evaluate(now=t2)

        # Second crash wave in same session -> fires risk_off again!
        t3 = now + timedelta(minutes=40)
        eng.ingest_quote(LiveQuote("TSM", 347.0, 360.0, -3.61, t3.timestamp(), "post", "websocket", True, 1.0))
        eng.ingest_quote(LiveQuote("NQ=F", 21350.0, 22000.0, -2.95, t3.timestamp(), "futures", "skos", True, 1.0))
        evs3 = eng.evaluate(now=t3)
        assert any(e.event_type == "risk_off" for e in evs3)


class TestFastNewsAndT1M5FastTrack:
    def test_mops_anue_rss_parsers_and_etag_304(self):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=TZ_TPE)
        mops_rows = parse_mops_material_rows(
            [{"code": "2330", "name": "台積電", "subject": "代子公司公告資本支出調整", "seq": "1"},
             {"code": "9999", "name": "小公司", "subject": "不相關公告", "seq": "2"}],
            now=now,
        )
        assert len(mops_rows) == 1
        assert "2330" in mops_rows[0]["title"]
        assert "MOPS" in mops_rows[0]["source"]

        anue_items = parse_anue_json_news(
            {"items": {"data": [{"newsId": 12345, "title": "台積電法說會調高全年資本支出", "summary": "CoWoS擴產", "publishAt": int(now.timestamp())}]}},
            now=now,
        )
        assert len(anue_items) == 1
        assert "Anue" in anue_items[0]["source"]

        rss_xml = """<rss><channel><item>
            <title>Fed delivers surprise 50bp emergency rate hike</title>
            <link>https://reuters.com/fed-shock</link>
            <guid>r-1</guid>
            <source>Reuters</source>
        </item></channel></rss>"""
        rss_items = parse_rss_xml(rss_xml, feed_url="https://feeds.reuters.com/test", now=now)
        assert len(rss_items) == 1
        assert rss_items[0]["source"] == "Reuters"

    def test_t1_m5_fast_track_and_parallel_l3(self, tmp_path):
        now = datetime(2026, 12, 1, 10, 0, tzinfo=TZ_TPE)
        cfg = load_pipeline_config(
            overrides={
                "dedup": {"embedding_provider": "lexical"},
                "router": {"t1_m5_fast_track": True, "t1_m5_first_sighting_weight": 0.90},
            }
        )

        class _StubClassifier:
            def classify(self, dec, market_context_text=""):
                return (
                    ClassifiedEvent(
                        event_id=dec.cluster_id,
                        is_duplicate=False,
                        is_price_recap_only=False,
                        has_new_fact_delta=True,
                        category="MACRO_RATES",
                        entities=("FED", "TSM"),
                        direction="BEARISH",
                        materiality=5,
                        horizon="INTRADAY",
                        source_tier=dec.source_tier,
                        mention_count=1,
                        summary_one_line="Emergency Fed rate shock",
                    ),
                    "",
                )

        pipe = NewsSignalPipeline(cfg, classifier=_StubClassifier())
        rss_xml = """<rss><channel>
            <item><title>Fed emergency 50bp rate hike shocks markets</title><link>https://reuters.com/1</link><guid>g1</guid><source>Reuters</source></item>
            <item><title>TSMC halts 2nm Fab 20 expansion after earthquake</title><link>https://reuters.com/2</link><guid>g2</guid><source>Reuters</source></item>
        </channel></rss>"""

        calls: list[dict[str, str]] = []

        def _fake_http(url, headers):
            calls.append(dict(headers))
            if headers.get("If-None-Match") == '"v1"':
                return 304, "", {}
            return 200, rss_xml, {"etag": '"v1"'}

        poller = FastNewsPoller(
            pipe,
            rss_feeds=["https://feeds.reuters.com/business"],
            enable_mops=False,
            enable_anue_json=False,
            bridge_dir=str(tmp_path),
            emit_risk_off_enabled=False,
            http_get_fn=_fake_http,
        )
        report1, _events1 = poller.poll_and_route(now=now)
        assert report1.l3_succeeded == 2
        assert report1.routing.vote_direction == "trending-down"
        assert abs(report1.routing.routed_signals[0].weighted_score) >= 0.90
        assert os.path.exists(tmp_path / "regime_vote_w3.json")

        # Second call sends If-None-Match and receives HTTP 304!
        report2, _ = poller.poll_and_route(now=now + timedelta(minutes=3))
        assert calls[1].get("If-None-Match") == '"v1"'
        assert poller.last_stats["not_modified_304"] == 1
        assert report2.input_count == 0


class TestFastChipsRunner:
    def test_direct_taifex_csv_mtx_retail_and_txo_pcr(self, tmp_path):
        direct_csv = "\n".join([
            "日期,商品名稱,身份別,多方交易口數,多方交易契約金額,空方交易口數,空方交易契約金額,多空交易口數淨額,多空交易契約金額淨額,多方未平倉口數,多方未平倉契約金額,空方未平倉口數,空方未平倉契約金額,多空未平倉口數淨額,多空未平倉契約金額淨額",
            "2026/12/01,臺股期貨,自營商,0,0,0,0,0,0,1000,0,1000,0,0,0",
            "2026/12/01,臺股期貨,外資,0,0,0,0,0,0,20000,0,48000,0,-28000,0",
            "2026/12/01,小型臺指期貨,自營商,0,0,0,0,0,0,2000,0,3000,0,-1000,0",
            "2026/12/01,小型臺指期貨,投信,0,0,0,0,0,0,500,0,1500,0,-1000,0",
            "2026/12/01,小型臺指期貨,外資,0,0,0,0,0,0,4000,0,12000,0,-8000,0",
        ])
        parsed = parse_taifex_direct_csv(direct_csv)
        assert parsed["trade_date"] == "20261201"
        assert parsed["foreign_tx_net_oi"] == -28000.0
        assert parsed["mtx_inst_long_oi"] == 6500.0
        assert parsed["mtx_inst_short_oi"] == 16500.0
        # Retail MTX net = -(6500 - 16500) = +10000 -> +10000 / 40000 = +0.25 (contrarian bearish!)
        assert compute_mtx_retail_ratio(40000.0, 6500.0, 16500.0) == pytest.approx(0.25)

        pcr_csv = "日期,賣權成交量,買權成交量,買賣權成交量比率%,賣權未平倉量,買權未平倉量,買賣權未平倉量比率%\n2026/12/01,100,120,83.33,85000,100000,85.00\n"
        pcr_dt, pcr_val = parse_txo_pcr_csv(pcr_csv)
        assert pcr_dt == "20261201"
        assert pcr_val == pytest.approx(85.0)

        vote, reason = compute_chips_vote(
            delta_oi=-6500.0,
            equity_net=-18_000_000_000.0,
        )
        assert vote == "trending-down"
        assert "delta_oi" in reason

        runner = FastChipsRunner(
            bridge_dir=str(tmp_path),
            fetch_direct_fn=lambda _d: direct_csv,
            fetch_pcr_fn=lambda _d: pcr_csv,
            fetch_equity_fn=lambda _d: -12_000_000_000.0,
        )
        runner._prev_date = "20261130"
        runner._prev_oi = -20000.0
        snap, ev = runner.poll_once(now=datetime(2026, 12, 1, 15, 35, tzinfo=TZ_TPE), total_mtx_oi=40000.0)
        assert snap is not None
        assert snap.source == "taifex_direct"
        assert snap.vote_direction == "trending-down"
        assert ev is not None
        assert os.path.exists(tmp_path / "regime_vote_w4.json")


class TestStreamingDaemonSmoke:
    def test_daemon_run_once_writes_health_and_run_logs(self, tmp_path):
        now = datetime(2026, 12, 1, 15, 35, tzinfo=TZ_TPE)
        fake_poller = FastCrossMarketPoller(
            symbols=["TSM"],
            fetch_json_fn=lambda _u: {
                "chart": {"result": [{"meta": {"regularMarketPrice": 360.0, "regularMarketTime": int(now.timestamp()), "chartPreviousClose": 360.0}}]}
            },
        )
        fake_chips = FastChipsRunner(
            bridge_dir=str(tmp_path),
            fetch_direct_fn=lambda _d: "",
            fetch_openapi_fn=lambda: [],
            fetch_pcr_fn=lambda _d: "",
            fetch_equity_fn=lambda _d: None,
        )
        daemon = StreamingSignalDaemon(
            bridge_dir=str(tmp_path),
            host="127.0.0.1",
            port=0,
            market_poller=fake_poller,
            chips_runner=fake_chips,
        )
        res = daemon.run_once(now=now)
        assert res["port"] > 0
        assert (tmp_path / "stream_health.json").exists()
        assert (tmp_path / "runs" / "W2.jsonl").exists()
        health = json.loads((tmp_path / "stream_health.json").read_text(encoding="utf-8"))
        assert health["market_ticks"] == 1
        assert health["active_quotes"] == 1
