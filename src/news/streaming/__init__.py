"""Real-time streaming signal architecture for tai-robot.

Replaces pull-only cron polling + flat JSON polling with a dual-lane
architecture:

- **Fast Intraday Push Lane (< 1s to bots)**:
  - ``LocalPushServer`` / ``LocalPushClient`` (``bus.py``): loopback NDJSON TCP
    broadcast bus + atomic dual-write of ``signal.json`` / ``regime_vote_*.json``
    for backward compatibility with the dashboard and existing bots.
  - ``MicrostructureMonitor`` (``microstructure.py``): live SKCOM Best-5 orderbook
    imbalance (OBI), spread-widening, aggressive tick delta, and TXF-TSEA basis
    dislocation detector.
  - ``CrossMarketStreamEngine`` (``market_stream.py``): SKOSQuoteLib overseas
    futures (CME NQ/ES, SGX FTSE Taiwan TWN, Nikkei) + stdlib RFC-6455 WebSocket
    (real-time US extended-hours TSM/NVDA/SOXX/QQQ + USD/TWD) + parallel HTTP
    extended-hours & TAIFEX 15s VIX fallback with halfway-retreat re-arming.
  - ``FastNewsPoller`` (``news_stream.py``): persistent 2-3 min parallel news
    poller with ETag/If-Modified-Since caching, primary TW MOPS material filings,
    Anue JSON API, parallel L3 Gemini classification, and Tier-1 M5 fast-track.
- **Fast Post-Close Institutional Lane (~15:30 TPE)**:
  - ``FastChipsRunner`` (``chips_fast.py``): direct TAIFEX 15:30 website primary
    fetcher (with OpenAPI fallback) + MTX retail long/short ratio + TXO PCR.
"""

from .bus import LocalPushClient, LocalPushServer, SignalEvent
from .microstructure import (
    Best5Snapshot,
    MicrostructureConfig,
    MicrostructureMonitor,
    parse_com_best5_args,
)

__all__ = [
    "Best5Snapshot",
    "LocalPushClient",
    "LocalPushServer",
    "MicrostructureConfig",
    "MicrostructureMonitor",
    "SignalEvent",
    "parse_com_best5_args",
]
