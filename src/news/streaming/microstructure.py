"""Live SKCOM Best-5 orderbook imbalance, spread-spike & TXF-TSEA basis detector.

Pure Python (no numpy/pandas). Designed to consume raw tuples enqueued on
the COM thread by ``SKQuoteLibEvent.OnNotifyBest5LONG`` and processed on
the main thread so COM STA thread safety is strictly preserved.

Capital API ``OnNotifyBest5LONG`` signature (27 arguments):
  (sMarketNo, nStockidx,
   nBestBid1, nBestBidQty1, ..., nBestBid5, nBestBidQty5,
   nExtendBid, nExtendBidQty,
   nBestAsk1, nBestAskQty1, ..., nBestAsk5, nBestAskQty5,
   nExtendAsk, nExtendAskQty,
   nSimulate)
Prices for TXF/MTX/TMF futures arrive scaled by 100 (e.g. 4215000 -> 42150.0).
"""

from __future__ import annotations

import statistics
from collections import deque
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from .bus import SignalEvent

TZ_TPE = timezone(timedelta(hours=8))


@dataclass(frozen=True)
class Best5Snapshot:
    """Parsed 5-level limit orderbook snapshot."""

    symbol: str
    ts: datetime
    bids: tuple[tuple[float, int], ...]
    asks: tuple[tuple[float, int], ...]
    simulate: bool = False

    @property
    def best_bid(self) -> float:
        return self.bids[0][0] if self.bids else 0.0

    @property
    def best_ask(self) -> float:
        return self.asks[0][0] if self.asks else 0.0

    @property
    def mid_price(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return 0.5 * (self.best_bid + self.best_ask)
        return self.best_bid or self.best_ask

    @property
    def spread(self) -> float:
        if self.best_bid > 0 and self.best_ask > 0:
            return max(0.0, self.best_ask - self.best_bid)
        return 0.0

    @property
    def total_bid_qty(self) -> int:
        return sum(q for _p, q in self.bids)

    @property
    def total_ask_qty(self) -> int:
        return sum(q for _p, q in self.asks)

    @property
    def imbalance(self) -> float:
        """Orderbook Imbalance (OBI) in [-1.0, +1.0]. +1 = all bids, -1 = all asks."""
        b = self.total_bid_qty
        a = self.total_ask_qty
        denom = b + a
        if denom <= 0:
            return 0.0
        return (b - a) / float(denom)


def parse_com_best5_args(
    *args,
    symbol: str = "TX00",
    price_scale: float = 100.0,
    now: datetime | None = None,
) -> Best5Snapshot | None:
    """Parse ``SKQuoteLib.OnNotifyBest5LONG`` callback args into Best5Snapshot.

    Supports both the standard 27-arg COM callback tuple and a compact
    22-arg form (without extend bid/ask/simulate). Returns ``None`` on
    malformed tuples or simulated pre-open auction rows (``nSimulate == 1``).
    """
    if len(args) == 1 and isinstance(args[0], (tuple, list)):
        args = tuple(args[0])
    if len(args) < 22:
        return None
    scale = float(price_scale) if price_scale and price_scale > 0 else 1.0
    try:
        bids = []
        for i in range(5):
            p = float(args[2 + 2 * i]) / scale
            q = int(args[3 + 2 * i])
            if p > 0 and q > 0:
                bids.append((p, q))
        if len(args) >= 27:
            ask_offset = 14  # skips nExtendBid (12), nExtendBidQty (13)
            simulate = bool(int(args[26]))
        else:
            ask_offset = 12
            simulate = False
        asks = []
        for i in range(5):
            p = float(args[ask_offset + 2 * i]) / scale
            q = int(args[ask_offset + 1 + 2 * i])
            if p > 0 and q > 0:
                asks.append((p, q))
    except (TypeError, ValueError, IndexError):
        return None
    if simulate or (not bids and not asks):
        return None
    ts = now or datetime.now(TZ_TPE)
    return Best5Snapshot(
        symbol=symbol,
        ts=ts,
        bids=tuple(bids),
        asks=tuple(asks),
        simulate=simulate,
    )


@dataclass(frozen=True)
class MicrostructureConfig:
    """Thresholds for real-time orderbook, tick-delta, and basis alerts."""

    obi_threshold: float = 0.72          # |OBI| >= 0.72 sustained
    obi_min_consecutive: int = 3         # consecutive Best-5 snapshots
    obi_min_total_qty: int = 40          # ignore thin/quiet book noise
    spread_mult: float = 4.0             # spread >= 4x rolling median
    spread_min_pts: float = 8.0          # minimum absolute spread (pts) to alert
    spread_window: int = 60
    tick_window_sec: float = 60.0
    tick_delta_threshold: int = 150      # net aggressive contracts in window
    basis_shock_pts: float = 35.0        # abrupt TXF - TSEA basis jump
    cooldown_sec: float = 120.0


class MicrostructureMonitor:
    """Stateful real-time microstructure anomaly detector (no I/O)."""

    def __init__(self, config: MicrostructureConfig | None = None, symbol: str = "TX00") -> None:
        self._cfg = config or MicrostructureConfig()
        self._symbol = symbol
        self._spreads: deque[float] = deque(maxlen=max(5, self._cfg.spread_window))
        self._obi_streak_dir: int = 0
        self._obi_streak_count: int = 0
        self._ticks: deque[tuple[datetime, int]] = deque()
        self._last_basis: float | None = None
        self._last_alert_ts: dict[str, datetime] = {}
        self._latest_best5: Best5Snapshot | None = None

    @property
    def latest_best5(self) -> Best5Snapshot | None:
        return self._latest_best5

    def _cooldown_ok(self, kind: str, ts: datetime) -> bool:
        prev = self._last_alert_ts.get(kind)
        if prev is None:
            return True
        return (ts - prev).total_seconds() >= self._cfg.cooldown_sec

    def _mark_alert(self, kind: str, ts: datetime) -> None:
        self._last_alert_ts[kind] = ts

    def on_best5(self, snap: Best5Snapshot) -> SignalEvent | None:
        """Ingest one Best-5 snapshot. Returns SignalEvent on liquidity/OBI shock."""
        self._latest_best5 = snap
        ts = snap.ts

        # 1. Spread widening / liquidity vacuum detection
        sp = snap.spread
        if sp > 0:
            if len(self._spreads) >= 5:
                med = statistics.median(self._spreads)
                if sp >= self._cfg.spread_min_pts and sp >= max(1.0, med) * self._cfg.spread_mult:
                    if self._cooldown_ok("spread", ts):
                        self._mark_alert("spread", ts)
                        self._spreads.append(sp)
                        return SignalEvent(
                            event_type="microstructure",
                            source="SKCOM_BEST5",
                            direction="neutral",
                            severity="high",
                            symbol=snap.symbol or self._symbol,
                            reason=f"spread spike {sp:.1f}pts (median {med:.1f}pts)",
                            ts=ts.isoformat(timespec="seconds"),
                            payload={
                                "kind": "spread_spike",
                                "spread": sp,
                                "median_spread": med,
                                "best_bid": snap.best_bid,
                                "best_ask": snap.best_ask,
                            },
                        )
            self._spreads.append(sp)

        # 2. Sustained extreme orderbook imbalance
        total_qty = snap.total_bid_qty + snap.total_ask_qty
        obi = snap.imbalance
        if total_qty >= self._cfg.obi_min_total_qty and abs(obi) >= self._cfg.obi_threshold:
            cur_dir = 1 if obi > 0 else -1
            if cur_dir == self._obi_streak_dir:
                self._obi_streak_count += 1
            else:
                self._obi_streak_dir = cur_dir
                self._obi_streak_count = 1
            if self._obi_streak_count >= self._cfg.obi_min_consecutive:
                kind = "obi_bull" if cur_dir > 0 else "obi_bear"
                if self._cooldown_ok(kind, ts):
                    self._mark_alert(kind, ts)
                    return SignalEvent(
                        event_type="microstructure",
                        source="SKCOM_BEST5",
                        direction="bullish" if cur_dir > 0 else "bearish",
                        severity="info",
                        symbol=snap.symbol or self._symbol,
                        reason=f"sustained Best-5 OBI {obi:+.2f} (bid={snap.total_bid_qty}, ask={snap.total_ask_qty})",
                        ts=ts.isoformat(timespec="seconds"),
                        payload={
                            "kind": "obi_imbalance",
                            "obi": round(obi, 4),
                            "bid_qty": snap.total_bid_qty,
                            "ask_qty": snap.total_ask_qty,
                            "streak": self._obi_streak_count,
                        },
                    )
        else:
            self._obi_streak_dir = 0
            self._obi_streak_count = 0
        return None

    def on_tick(
        self,
        price: float,
        qty: int,
        bid: float,
        ask: float,
        ts: datetime,
    ) -> SignalEvent | None:
        """Track rolling aggressive buy/sell tick delta."""
        if qty <= 0 or price <= 0:
            return None
        signed = 0
        if ask > 0 and price >= ask:
            signed = int(qty)
        elif bid > 0 and price <= bid:
            signed = -int(qty)
        if signed == 0:
            return None

        self._ticks.append((ts, signed))
        cutoff = ts - timedelta(seconds=self._cfg.tick_window_sec)
        while self._ticks and self._ticks[0][0] < cutoff:
            self._ticks.popleft()

        net_delta = sum(v for _, v in self._ticks)
        if abs(net_delta) >= self._cfg.tick_delta_threshold:
            kind = "tick_delta_bull" if net_delta > 0 else "tick_delta_bear"
            if self._cooldown_ok(kind, ts):
                self._mark_alert(kind, ts)
                return SignalEvent(
                    event_type="microstructure",
                    source="SKCOM_BEST5",
                    direction="bullish" if net_delta > 0 else "bearish",
                    severity="high" if abs(net_delta) >= self._cfg.tick_delta_threshold * 2 else "info",
                    symbol=self._symbol,
                    reason=f"aggressive tick sweep {net_delta:+d} contracts in {self._cfg.tick_window_sec:.0f}s",
                    ts=ts.isoformat(timespec="seconds"),
                    payload={
                        "kind": "tick_delta",
                        "net_delta": net_delta,
                        "window_sec": self._cfg.tick_window_sec,
                        "price": price,
                    },
                )
        return None

    def on_basis(
        self,
        txf_price: float,
        tsea_price: float,
        ts: datetime,
    ) -> SignalEvent | None:
        """Detect abrupt TXF vs TAIEX cash (TSEA) basis dislocations."""
        if txf_price <= 0 or tsea_price <= 0:
            return None
        basis = txf_price - tsea_price
        prev = self._last_basis
        self._last_basis = basis
        if prev is None:
            return None
        delta = basis - prev
        if abs(delta) >= self._cfg.basis_shock_pts:
            kind = "basis_bull" if delta > 0 else "basis_bear"
            if self._cooldown_ok(kind, ts):
                self._mark_alert(kind, ts)
                return SignalEvent(
                    event_type="microstructure",
                    source="SKCOM_BEST5",
                    direction="bullish" if delta > 0 else "bearish",
                    severity="high",
                    symbol=self._symbol,
                    reason=f"TXF-TSEA basis shock {delta:+.1f}pts (basis={basis:+.1f})",
                    ts=ts.isoformat(timespec="seconds"),
                    payload={
                        "kind": "basis_shock",
                        "basis": round(basis, 2),
                        "prev_basis": round(prev, 2),
                        "delta_basis": round(delta, 2),
                    },
                )
        return None
