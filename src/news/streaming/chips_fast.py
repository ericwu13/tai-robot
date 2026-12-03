"""Fast post-close institutional chips fetcher (TAIFEX direct 15:30 + MTX retail + TXO PCR).

Fixes the multi-hour / >1-trading-day lag of TAIFEX OpenAPI by querying
TAIFEX's official daily download endpoint (posted ~15:30 TPE reliably)
first, falling back to OpenAPI if needed. Also extracts two high-value
Taiwan futures sentiment indicators:
  - 散戶小台多空比 (MTX retail long/short ratio)
  - 台指選擇權 Put/Call OI Ratio (TXO PCR)
"""

from __future__ import annotations

import csv
import io
import json
import logging
import os
import urllib.parse
import urllib.request
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone

from ..regime_vote import write_regime_vote
from .bus import LocalPushServer, SignalEvent

logger = logging.getLogger(__name__)

TZ_TPE = timezone(timedelta(hours=8))

TAIFEX_DIRECT_INST_CSV_URL = "https://www.taifex.com.tw/cht/3/futContractsDateDown"
TAIFEX_OPENAPI_INST_URL = (
    "https://openapi.taifex.com.tw/v1/"
    "MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate"
)
TAIFEX_PCR_CSV_URL = "https://www.taifex.com.tw/cht/3/pcRatioDown"
TWSE_BFI82U_URL = "https://www.twse.com.tw/rwd/zh/fund/BFI82U?type=day&dayDate={date}&response=json"

HYSTERESIS_CONTRACTS = 1_000
STRONG_CONTRACTS = 5_000
EQUITY_FLOW_THRESHOLD_NTD = 5_000_000_000


@dataclass(frozen=True)
class ChipsSnapshot:
    """Daily institutional + retail + options positioning snapshot."""

    trade_date: str                 # YYYYMMDD
    foreign_tx_net_oi: float
    delta_oi: float | None = None
    equity_foreign_net: float | None = None
    mtx_retail_ratio: float | None = None   # (retail_long - retail_short) / total_mtx_oi
    txo_pcr: float | None = None            # Put OI / Call OI (%)
    source: str = "taifex_direct"           # taifex_direct | taifex_openapi
    vote_direction: str | None = None       # trending-up | trending-down | None
    reason: str = ""

    def to_dict(self) -> dict:
        return {
            "trade_date": self.trade_date,
            "foreign_tx_net_oi": self.foreign_tx_net_oi,
            "delta_oi": self.delta_oi,
            "equity_foreign_net": self.equity_foreign_net,
            "mtx_retail_ratio": self.mtx_retail_ratio,
            "txo_pcr": self.txo_pcr,
            "source": self.source,
            "vote_direction": self.vote_direction,
            "reason": self.reason,
        }


def _to_float(val) -> float | None:
    if val is None:
        return None
    s = str(val).replace(",", "").replace("%", "").strip()
    if not s or s in ("-", "--", "N/A"):
        return None
    try:
        return float(s)
    except ValueError:
        return None


def parse_taifex_direct_csv(csv_text: str) -> dict:
    """Parse TAIFEX ``futContractsDateDown`` CSV for TX foreign net OI & MTX institutional OI.

    Expected columns (cp950/utf-8 CSV from TAIFEX website):
      日期, 商品名稱, 身份別, ..., 多空未平倉口數淨額 (usually col 13, header contains '多空未平倉' & '淨額' & '口數')
      Plus 多方未平倉口數 & 空方未平倉口數 for 小型臺指期貨 (MTX) to derive retail ratio.
    """
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    headers = next(reader, None)
    if not headers:
        return {}
    headers_clean = [h.strip() for h in headers]

    def _find_col(*needles: str) -> int | None:
        for idx, h in enumerate(headers_clean):
            if all(n in h for n in needles):
                return idx
        return None

    col_date = _find_col("日期") if _find_col("日期") is not None else 0
    col_prod = _find_col("商品") if _find_col("商品") is not None else 1
    col_role = _find_col("身份") if _find_col("身份") is not None else 2
    col_net_oi = _find_col("多空未平倉", "淨額", "口數")
    if col_net_oi is None:
        col_net_oi = _find_col("未平倉", "淨額")
    if col_net_oi is None and len(headers_clean) > 13:
        col_net_oi = 13
    col_long_oi = _find_col("多方未平倉", "口數")
    col_short_oi = _find_col("空方未平倉", "口數")

    trade_date = ""
    tx_foreign_net: float | None = None
    mtx_inst_long = 0.0
    mtx_inst_short = 0.0
    mtx_found = False

    for row in reader:
        if len(row) <= (col_net_oi or 2):
            continue
        dt_raw = row[col_date].strip().replace("/", "").replace("-", "")
        prod = row[col_prod].strip()
        role = row[col_role].strip()
        if prod == "臺股期貨" and role.startswith("外資"):
            val = _to_float(row[col_net_oi]) if col_net_oi is not None else None
            if val is not None:
                tx_foreign_net = val
                trade_date = dt_raw
        elif prod == "小型臺指期貨" and role in ("自營商", "投信", "外資", "外資及陸資"):
            if col_long_oi is not None and col_short_oi is not None and len(row) > max(col_long_oi, col_short_oi):
                lo = _to_float(row[col_long_oi]) or 0.0
                sh = _to_float(row[col_short_oi]) or 0.0
                mtx_inst_long += lo
                mtx_inst_short += sh
                mtx_found = True

    if tx_foreign_net is None:
        return {}
    out = {
        "trade_date": trade_date,
        "foreign_tx_net_oi": tx_foreign_net,
        "source": "taifex_direct",
    }
    if mtx_found:
        out["mtx_inst_long_oi"] = mtx_inst_long
        out["mtx_inst_short_oi"] = mtx_inst_short
    return out


def compute_mtx_retail_ratio(
    total_mtx_oi: float,
    inst_long_oi: float,
    inst_short_oi: float,
) -> float | None:
    """Compute 散戶小台多空比 = (retail_long - retail_short) / total_mtx_oi.

    Since market total long OI == total short OI == total_mtx_oi,
    retail_long = total - inst_long, retail_short = total - inst_short,
    hence (retail_long - retail_short) = -(inst_long - inst_short).
    """
    if total_mtx_oi <= 0:
        return None
    retail_net = (total_mtx_oi - inst_long_oi) - (total_mtx_oi - inst_short_oi)
    return round(retail_net / float(total_mtx_oi), 4)


def parse_txo_pcr_csv(csv_text: str) -> tuple[str, float] | None:
    """Parse TAIFEX ``pcRatioDown`` CSV returning ``(YYYYMMDD, pcr_pct)`` for latest row."""
    reader = csv.reader(io.StringIO(csv_text.lstrip("\ufeff")))
    headers = next(reader, None)
    if not headers:
        return None
    headers_clean = [h.strip() for h in headers]
    col_pcr = None
    for idx, h in enumerate(headers_clean):
        if "買賣權未平倉量比率" in h or "Put/Call" in h:
            col_pcr = idx
            break
    if col_pcr is None and len(headers_clean) >= 7:
        col_pcr = 6
    for row in reader:
        if not row or col_pcr is None or len(row) <= col_pcr:
            continue
        dt_s = row[0].strip().replace("/", "").replace("-", "")
        val = _to_float(row[col_pcr])
        if dt_s and val is not None:
            return dt_s, val
    return None


def compute_chips_vote(
    delta_oi: float | None,
    equity_net: float | None,
) -> tuple[str | None, str]:
    """Same institutional vote rule as W4 chips_monitor (ΔOI + equity contradiction)."""
    if delta_oi is None:
        return None, "no_prev_baseline"
    if abs(delta_oi) < HYSTERESIS_CONTRACTS:
        return None, f"|delta_oi| {abs(delta_oi):.0f} < {HYSTERESIS_CONTRACTS}"
    oi_sign = 1 if delta_oi > 0 else -1
    if equity_net is not None and abs(equity_net) >= EQUITY_FLOW_THRESHOLD_NTD:
        eq_sign = 1 if equity_net > 0 else -1
        if eq_sign != oi_sign:
            return None, "futures_vs_equity_contradiction"
    if abs(delta_oi) >= STRONG_CONTRACTS:
        return ("trending-up" if oi_sign > 0 else "trending-down"), f"strong_delta_oi ({delta_oi:+.0f})"
    if equity_net is not None and abs(equity_net) >= EQUITY_FLOW_THRESHOLD_NTD:
        return ("trending-up" if oi_sign > 0 else "trending-down"), f"confirmed_delta_oi ({delta_oi:+.0f})"
    return None, "weak_delta_oi_unconfirmed"


class FastChipsRunner:
    """Direct TAIFEX 15:30 primary fetcher + OpenAPI fallback + Push dual-write."""

    def __init__(
        self,
        *,
        bridge_dir: str = "",
        push_server: LocalPushServer | None = None,
        fetch_direct_fn=None,
        fetch_openapi_fn=None,
        fetch_pcr_fn=None,
        fetch_equity_fn=None,
    ) -> None:
        self._bridge_dir = bridge_dir
        self._push = push_server
        self._fetch_direct = fetch_direct_fn or self._default_fetch_direct
        self._fetch_openapi = fetch_openapi_fn or self._default_fetch_openapi
        self._fetch_pcr = fetch_pcr_fn or self._default_fetch_pcr
        self._fetch_equity = fetch_equity_fn or self._default_fetch_equity
        self._prev_date: str = ""
        self._prev_oi: float | None = None
        self._decided_date: str = ""

    def _default_fetch_direct(self, trade_date_slash: str) -> str:
        body = urllib.parse.urlencode({
            "queryStartDate": trade_date_slash,
            "queryEndDate": trade_date_slash,
            "commodityId": "",
        }).encode("utf-8")
        req = urllib.request.Request(
            TAIFEX_DIRECT_INST_CSV_URL,
            data=body,
            headers={"User-Agent": "Mozilla/5.0 (tai-robot chips-fast)"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("cp950", errors="replace")

    def _default_fetch_openapi(self) -> list[dict]:
        req = urllib.request.Request(
            TAIFEX_OPENAPI_INST_URL,
            headers={"User-Agent": "Mozilla/5.0 (tai-robot chips-fast)"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            data = json.loads(resp.read().decode("utf-8", errors="replace"))
            return data if isinstance(data, list) else []

    def _default_fetch_pcr(self, trade_date_slash: str) -> str:
        body = urllib.parse.urlencode({
            "queryStartDate": trade_date_slash,
            "queryEndDate": trade_date_slash,
        }).encode("utf-8")
        req = urllib.request.Request(
            TAIFEX_PCR_CSV_URL,
            data=body,
            headers={"User-Agent": "Mozilla/5.0 (tai-robot chips-fast)"},
        )
        with urllib.request.urlopen(req, timeout=15) as resp:
            return resp.read().decode("cp950", errors="replace")

    def _default_fetch_equity(self, yyyymmdd: str) -> float | None:
        url = TWSE_BFI82U_URL.format(date=yyyymmdd)
        req = urllib.request.Request(url, headers={"User-Agent": "Mozilla/5.0"})
        with urllib.request.urlopen(req, timeout=15) as resp:
            obj = json.loads(resp.read().decode("utf-8", errors="replace"))
        for row in obj.get("data") or []:
            if isinstance(row, list) and len(row) >= 4 and str(row[0]).startswith("外資"):
                return _to_float(row[3])
        return None

    def poll_once(
        self,
        *,
        now: datetime | None = None,
        total_mtx_oi: float | None = None,
    ) -> tuple[ChipsSnapshot | None, SignalEvent | None]:
        """Try direct TAIFEX 15:30 website first, then OpenAPI fallback."""
        moment = now or datetime.now(TZ_TPE)
        tpe = moment.astimezone(TZ_TPE) if moment.tzinfo else moment.replace(tzinfo=TZ_TPE)
        slash_date = tpe.strftime("%Y/%m/%d")

        parsed: dict = {}
        try:
            csv_text = self._fetch_direct(slash_date)
            parsed = parse_taifex_direct_csv(csv_text)
        except Exception as exc:
            logger.debug("FastChipsRunner direct TAIFEX failed: %s", exc)

        if not parsed:
            try:
                rows = self._fetch_openapi()
                for row in rows:
                    if not isinstance(row, dict):
                        continue
                    if (str(row.get("ContractName") or row.get("商品名稱") or "").strip() == "臺股期貨"
                            and str(row.get("Identity") or row.get("身份別") or "").strip().startswith("外資")):
                        net = _to_float(row.get("OpenInterestNetVolume") or row.get("多空未平倉口數淨額"))
                        dt_s = str(row.get("Date") or row.get("日期") or "").replace("/", "").replace("-", "")
                        if net is not None and dt_s:
                            parsed = {
                                "trade_date": dt_s,
                                "foreign_tx_net_oi": net,
                                "source": "taifex_openapi",
                            }
                            break
            except Exception as exc:
                logger.debug("FastChipsRunner OpenAPI fallback failed: %s", exc)

        if not parsed:
            return None, None

        tdate = parsed["trade_date"]
        if tdate == self._decided_date:
            return None, None

        net_oi = float(parsed["foreign_tx_net_oi"])
        delta_oi = (net_oi - self._prev_oi) if (self._prev_oi is not None and self._prev_date != tdate) else None

        eq_net = None
        try:
            eq_net = self._fetch_equity(tdate)
        except Exception:
            pass

        txo_pcr = None
        try:
            pcr_res = parse_txo_pcr_csv(self._fetch_pcr(slash_date))
            if pcr_res is not None:
                txo_pcr = pcr_res[1]
        except Exception:
            pass

        mtx_retail = None
        if total_mtx_oi and "mtx_inst_long_oi" in parsed:
            mtx_retail = compute_mtx_retail_ratio(
                total_mtx_oi, parsed["mtx_inst_long_oi"], parsed["mtx_inst_short_oi"]
            )

        vote_dir, reason = compute_chips_vote(delta_oi, eq_net)
        snap = ChipsSnapshot(
            trade_date=tdate,
            foreign_tx_net_oi=net_oi,
            delta_oi=delta_oi,
            equity_foreign_net=eq_net,
            mtx_retail_ratio=mtx_retail,
            txo_pcr=txo_pcr,
            source=parsed.get("source", "taifex_direct"),
            vote_direction=vote_dir,
            reason=reason,
        )

        self._prev_date = tdate
        self._prev_oi = net_oi
        self._decided_date = tdate

        ev = SignalEvent(
            event_type="chips_update",
            source="W4",
            direction=("bullish" if vote_dir == "trending-up" else ("bearish" if vote_dir == "trending-down" else "neutral")),
            severity="info",
            reason=f"W4 {snap.source} {tdate}: net_oi={net_oi:+.0f} delta={delta_oi if delta_oi is not None else 'n/a'} ({reason})",
            ts=tpe.isoformat(timespec="seconds"),
            payload=snap.to_dict(),
        )
        if self._push is not None:
            self._push.publish(ev)

        if self._bridge_dir:
            os.makedirs(self._bridge_dir, exist_ok=True)
            state_path = os.path.join(self._bridge_dir, "chips_fast_state.json")
            tmp = f"{state_path}.{os.getpid()}.tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                json.dump(snap.to_dict(), f, indent=2, ensure_ascii=False)
            os.replace(tmp, state_path)
            if vote_dir:
                open_date = (tpe - timedelta(days=1)).strftime("%Y-%m-%d") if tpe.hour < 5 else tpe.strftime("%Y-%m-%d")
                write_regime_vote(
                    os.path.join(self._bridge_dir, "regime_vote.json"),
                    direction=vote_dir,
                    expires_after_session=f"{open_date}|NIGHT",
                    source="W4",
                    data_date=tdate,
                    now=tpe,
                )

        return snap, ev
