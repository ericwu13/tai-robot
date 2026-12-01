"""Persistent fast news streaming poller (ETag + MOPS + Anue JSON + parallel RSS).

Eliminates the 30-minute cold-start cron bottleneck and adds two primary
Taiwan pre-RSS sources that publish 5-30 minutes ahead of Yahoo/Google RSS:
  1. MOPS 公開資訊觀測站重大訊息 (core TAIEX weights: 2330, 2454, 2317, 2382, 2308...)
  2. Anue 鉅亨網 JSON API (``api.cnyes.com/media/api/v1/newslist/category/...``)

Feeds all stories into the existing 4-layer ``NewsSignalPipeline`` (with
optional parallel L3 classification and Tier-1 M5 fast-track) and pushes
high-impact events onto ``LocalPushServer`` while dual-writing
``regime_vote_w3.json`` and opt-in ``signal.json``.
"""

from __future__ import annotations

import json
import logging
import os
import re
import urllib.error
import urllib.request
import xml.etree.ElementTree as ET
from concurrent.futures import ThreadPoolExecutor, as_completed
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from email.utils import parsedate_to_datetime

from ..pipeline import NewsSignalPipeline, PipelineRunReport
from ..pipeline.router import MarketSnapshot
from ..regime_vote import write_regime_vote
from ..signal_file import write_signal
from .bus import LocalPushServer, SignalEvent

logger = logging.getLogger(__name__)

TZ_TPE = timezone(timedelta(hours=8))

# Core TAIEX heavyweight stock codes monitored on MOPS (~55%+ TAIEX weight)
CORE_MOPS_TICKERS: frozenset[str] = frozenset({
    "2330",  # TSMC
    "2454",  # MediaTek
    "2317",  # Hon Hai
    "2382",  # Quanta
    "2308",  # Delta Electronics
    "2303",  # UMC
    "3711",  # ASE Tech
    "2881",  # Fubon Financial
    "2882",  # Cathay Financial
    "2412",  # Chunghwa Telecom
})

MOPS_MATERIAL_URL = "https://mops.twse.com.tw/mops/web/ajax_t05sr01_1"
ANUE_TW_STOCK_URL = "https://api.cnyes.com/media/api/v1/newslist/category/tw_stock?limit=30"
ANUE_US_STOCK_URL = "https://api.cnyes.com/media/api/v1/newslist/category/us_stock?limit=30"


def _strip_html(text: str) -> str:
    return re.sub(r"<[^>]+>", " ", str(text or "")).strip()


def parse_mops_material_rows(
    payload: dict | list | str,
    *,
    tickers: frozenset[str] = CORE_MOPS_TICKERS,
    now: datetime | None = None,
) -> list[dict]:
    """Parse MOPS material-information JSON or HTML table into pipeline article dicts.

    Only core TAIEX heavyweight tickers are kept, tagged as ``source="MOPS"``
    (Tier-1 official corporate filing).
    """
    moment = now or datetime.now(TZ_TPE)
    articles: list[dict] = []

    if isinstance(payload, dict):
        rows = payload.get("data") or payload.get("result") or payload.get("items") or []
    elif isinstance(payload, list):
        rows = payload
    elif isinstance(payload, str):
        # Lightweight HTML row extraction: <tr><td>code</td><td>name</td><td>date</td><td>time</td><td>subject</td></tr>
        rows = []
        for tr in re.findall(r"<tr[^>]*>(.*?)</tr>", payload, flags=re.S | re.I):
            tds = [_strip_html(td) for td in re.findall(r"<td[^>]*>(.*?)</td>", tr, flags=re.S | re.I)]
            if len(tds) >= 5:
                rows.append({
                    "code": tds[0].strip(),
                    "name": tds[1].strip(),
                    "date": tds[2].strip(),
                    "time": tds[3].strip(),
                    "subject": tds[4].strip(),
                })
    else:
        rows = []

    for r in rows:
        if not isinstance(r, dict):
            continue
        code = str(r.get("code") or r.get("company_id") or r.get("stock_no") or "").strip()
        if tickers and code not in tickers:
            continue
        name = str(r.get("name") or r.get("company_name") or "").strip()
        subject = str(r.get("subject") or r.get("title") or "").strip()
        if not subject:
            continue
        pub_dt = str(r.get("published_at") or "").strip()
        if not pub_dt:
            d_s = str(r.get("date") or "").strip()
            t_s = str(r.get("time") or "").strip()
            pub_dt = _parse_roc_or_iso_dt(d_s, t_s, fallback=moment)
        seq = str(r.get("seq") or r.get("id") or f"{code}:{pub_dt}:{subject[:32]}")
        title = f"[MOPS {code} {name}] {subject}".strip()
        articles.append({
            "guid": f"mops:{seq}",
            "title": title,
            "summary": str(r.get("content") or r.get("summary") or subject)[:500],
            "source": "TAIFEX/MOPS 公開資訊觀測站",
            "link": str(r.get("link") or MOPS_MATERIAL_URL),
            "published_at": pub_dt,
            "feed": "mops_material",
        })
    return articles


def _parse_roc_or_iso_dt(date_s: str, time_s: str, *, fallback: datetime) -> str:
    """Convert ROC date (e.g. '115/12/01') or ISO date + HH:MM:SS into TPE ISO string."""
    m = re.match(r"^(\d{2,4})[/-](\d{1,2})[/-](\d{1,2})$", date_s)
    if m:
        y, mo, d = int(m.group(1)), int(m.group(2)), int(m.group(3))
        if y < 1911:
            y += 1911
        tm = re.match(r"^(\d{1,2}):(\d{2})(?::(\d{2}))?", time_s or "")
        hh, mm, ss = (int(tm.group(1)), int(tm.group(2)), int(tm.group(3) or 0)) if tm else (0, 0, 0)
        try:
            return datetime(y, mo, d, hh, mm, ss, tzinfo=TZ_TPE).isoformat(timespec="seconds")
        except ValueError:
            pass
    return fallback.isoformat(timespec="seconds")


def parse_anue_json_news(
    payload: dict,
    *,
    category_tag: str = "tw_stock",
    max_age_hours: float = 4.0,
    now: datetime | None = None,
) -> list[dict]:
    """Parse Anue 鉅亨網 real-time JSON API response into pipeline article dicts."""
    moment = now or datetime.now(TZ_TPE)
    items = ((payload.get("items") or {}).get("data")
             if isinstance(payload.get("items"), dict)
             else payload.get("data")) or []
    if not isinstance(items, list):
        return []
    out: list[dict] = []
    cutoff = moment - timedelta(hours=max(0.25, float(max_age_hours)))
    for it in items:
        if not isinstance(it, dict):
            continue
        title = str(it.get("title") or "").strip()
        if not title:
            continue
        pub_epoch = it.get("publishAt")
        if pub_epoch is not None:
            try:
                pub_dt = datetime.fromtimestamp(float(pub_epoch), tz=TZ_TPE)
            except (TypeError, ValueError, OSError):
                pub_dt = moment
        else:
            pub_dt = moment
        if pub_dt < cutoff:
            continue
        nid = str(it.get("newsId") or title[:40])
        out.append({
            "guid": f"anue:{nid}",
            "title": title,
            "summary": _strip_html(it.get("summary") or "")[:500],
            "source": "Anue鉅亨",
            "link": f"https://news.cnyes.com/news/id/{nid}",
            "published_at": pub_dt.isoformat(timespec="seconds"),
            "feed": f"anue_json_{category_tag}",
        })
    return out


def parse_rss_xml(
    xml_text: str,
    *,
    feed_url: str = "",
    max_age_hours: float = 4.0,
    now: datetime | None = None,
) -> list[dict]:
    """Parse standard RSS 2.0 / Atom XML feed into pipeline article dicts."""
    moment = now or datetime.now(TZ_TPE)
    cutoff = moment - timedelta(hours=max(0.25, float(max_age_hours)))
    try:
        root = ET.fromstring(xml_text)
    except ET.ParseError:
        return []

    channel_title = ""
    ch = root.find("channel")
    if ch is not None:
        channel_title = (ch.findtext("title") or "").strip()
        nodes = ch.findall("item")
    else:
        nodes = root.findall(".//{http://www.w3.org/2005/Atom}entry") or root.findall(".//item")

    out: list[dict] = []
    for node in nodes:
        title = (node.findtext("title") or node.findtext("{http://www.w3.org/2005/Atom}title") or "").strip()
        if not title:
            continue
        link = (node.findtext("link") or "").strip()
        if not link:
            lk_el = node.find("{http://www.w3.org/2005/Atom}link")
            if lk_el is not None:
                link = str(lk_el.attrib.get("href") or "").strip()
        guid = (node.findtext("guid") or node.findtext("{http://www.w3.org/2005/Atom}id") or link or title).strip()
        desc = _strip_html(
            node.findtext("description") or node.findtext("{http://www.w3.org/2005/Atom}summary") or ""
        )[:500]
        src_el = node.find("source")
        source = (src_el.text.strip() if src_el is not None and src_el.text else "") or channel_title or feed_url
        pub_raw = (
            node.findtext("pubDate")
            or node.findtext("{http://www.w3.org/2005/Atom}updated")
            or node.findtext("{http://www.w3.org/2005/Atom}published")
            or ""
        ).strip()
        pub_dt = moment
        if pub_raw:
            try:
                parsed = parsedate_to_datetime(pub_raw)
                pub_dt = (parsed if parsed.tzinfo else parsed.replace(tzinfo=timezone.utc)).astimezone(TZ_TPE)
            except Exception:
                try:
                    parsed = datetime.fromisoformat(pub_raw.replace("Z", "+00:00"))
                    pub_dt = (parsed if parsed.tzinfo else parsed.replace(tzinfo=TZ_TPE)).astimezone(TZ_TPE)
                except Exception:
                    pub_dt = moment
        if pub_dt < cutoff:
            continue
        out.append({
            "guid": guid,
            "title": title,
            "summary": desc,
            "source": source,
            "link": link,
            "published_at": pub_dt.isoformat(timespec="seconds"),
            "feed": feed_url,
        })
    return out


@dataclass
class HttpCacheEntry:
    etag: str = ""
    last_modified: str = ""


class FastNewsPoller:
    """Persistent parallel news poller with ETag/304 caching, MOPS, Anue JSON & RSS."""

    def __init__(
        self,
        pipeline: NewsSignalPipeline,
        *,
        rss_feeds: list[str] | None = None,
        enable_mops: bool = True,
        enable_anue_json: bool = True,
        bridge_dir: str = "",
        push_server: LocalPushServer | None = None,
        emit_risk_off_enabled: bool = True,
        interval_minutes: float = 3.0,
        max_workers: int = 8,
        timeout_s: float = 12.0,
        http_get_fn=None,
    ) -> None:
        self._pipeline = pipeline
        self._rss_feeds = list(rss_feeds or [])
        self._enable_mops = bool(enable_mops)
        self._enable_anue_json = bool(enable_anue_json)
        self._bridge_dir = bridge_dir
        self._push = push_server
        self._emit_risk_off = bool(emit_risk_off_enabled)
        self._interval_minutes = float(interval_minutes)
        self._max_workers = max(1, int(max_workers))
        self._timeout_s = float(timeout_s)
        self._http_get = http_get_fn or self._default_http_get
        self._cache: dict[str, HttpCacheEntry] = {}
        self._seen_guids: set[str] = set()
        self._session_net: float = 0.0
        self._active_vote: str | None = None
        self._last_stats: dict = {}

    @property
    def last_stats(self) -> dict:
        return dict(self._last_stats)

    def _default_http_get(self, url: str, headers: dict[str, str]) -> tuple[int, str, dict[str, str]]:
        req_headers = {"User-Agent": "Mozilla/5.0 (tai-robot news stream)"}
        req_headers.update(headers)
        req = urllib.request.Request(url, headers=req_headers)
        try:
            with urllib.request.urlopen(req, timeout=self._timeout_s) as resp:
                body = resp.read().decode("utf-8", errors="replace")
                resp_hdrs = {k.lower(): v for k, v in resp.headers.items()}
                return int(resp.status), body, resp_hdrs
        except urllib.error.HTTPError as exc:
            if exc.code == 304:
                return 304, "", {}
            raise

    def _fetch_with_cache(self, url: str) -> tuple[int, str]:
        entry = self._cache.get(url)
        hdrs: dict[str, str] = {}
        if entry:
            if entry.etag:
                hdrs["If-None-Match"] = entry.etag
            if entry.last_modified:
                hdrs["If-Modified-Since"] = entry.last_modified
        status, body, resp_hdrs = self._http_get(url, hdrs)
        if status == 200:
            etag = resp_hdrs.get("etag", "")
            lm = resp_hdrs.get("last-modified", "")
            if etag or lm:
                self._cache[url] = HttpCacheEntry(etag=etag, last_modified=lm)
        return status, body

    def fetch_all_articles(self, *, now: datetime | None = None) -> tuple[list[dict], dict]:
        """Fetch MOPS + Anue JSON + RSS feeds in parallel with ETag/304 caching."""
        moment = now or datetime.now(TZ_TPE)
        tasks: list[tuple[str, str]] = []
        if self._enable_mops:
            tasks.append(("mops", MOPS_MATERIAL_URL))
        if self._enable_anue_json:
            tasks.append(("anue_tw", ANUE_TW_STOCK_URL))
            tasks.append(("anue_us", ANUE_US_STOCK_URL))
        for url in self._rss_feeds:
            tasks.append(("rss", url))

        fetched: list[dict] = []
        stats = {"total_sources": len(tasks), "ok": 0, "not_modified_304": 0, "failed": 0}

        def _worker(kind: str, url: str) -> tuple[str, list[dict]]:
            try:
                status, body = self._fetch_with_cache(url)
                if status == 304:
                    return "304", []
                if status != 200 or not body:
                    return "fail", []
                if kind == "mops":
                    try:
                        parsed = json.loads(body)
                    except ValueError:
                        parsed = body
                    return "ok", parse_mops_material_rows(parsed, now=moment)
                if kind.startswith("anue_"):
                    return "ok", parse_anue_json_news(json.loads(body), category_tag=kind, now=moment)
                return "ok", parse_rss_xml(body, feed_url=url, now=moment)
            except Exception as exc:
                logger.debug("FastNewsPoller source %s failed: %s", url, exc)
                return "fail", []

        if not tasks:
            return [], stats

        with ThreadPoolExecutor(max_workers=min(self._max_workers, len(tasks))) as pool:
            futs = [pool.submit(_worker, kind, url) for kind, url in tasks]
            for fut in as_completed(futs):
                st, items = fut.result()
                if st == "ok":
                    stats["ok"] += 1
                    fetched.extend(items)
                elif st == "304":
                    stats["not_modified_304"] += 1
                else:
                    stats["failed"] += 1

        # Deduplicate previously seen GUIDs across daemon ticks
        fresh_articles: list[dict] = []
        for art in fetched:
            g = str(art.get("guid") or "")
            if g and g in self._seen_guids:
                continue
            if g:
                self._seen_guids.add(g)
            fresh_articles.append(art)
        if len(self._seen_guids) > 10_000:
            self._seen_guids = set(list(self._seen_guids)[-5_000:])
        stats["fetched"] = len(fetched)
        stats["new"] = len(fresh_articles)
        return fresh_articles, stats

    def poll_and_route(
        self,
        *,
        market: MarketSnapshot | None = None,
        now: datetime | None = None,
    ) -> tuple[PipelineRunReport, list[SignalEvent]]:
        """Run one full parallel fetch + 4-layer funnel + push/file publish pass."""
        moment = now or datetime.now(TZ_TPE)
        articles, fetch_stats = self.fetch_all_articles(now=moment)
        report = self._pipeline.run(
            articles,
            now=moment,
            market=market,
            prev_session_net=self._session_net,
            active_vote_direction=self._active_vote or "",
            emit_risk_off_enabled=self._emit_risk_off,
            interval_minutes=self._interval_minutes,
            max_l3_workers=4,
        )
        self._session_net = report.routing.session_net
        self._active_vote = report.routing.vote_direction
        self._last_stats = {
            **fetch_stats,
            "l1_kept": report.l1_kept_count,
            "l3_scored": report.l3_succeeded,
            "session_net": report.routing.session_net,
            "vote": report.routing.vote_direction,
            "elapsed_ms": round(report.elapsed_ms, 1),
        }

        emitted: list[SignalEvent] = []
        # 1. Immediate risk_off push (e.g. Tier-1 M5 fast-track or confirmed bearish M4+)
        ro = report.routing.risk_off_event
        if ro is not None:
            ev = SignalEvent(
                event_type="risk_off",
                source="W3",
                direction="bearish",
                severity="high",
                reason=f"W3 M{ro.event.materiality} T{ro.event.source_tier}: {ro.event.summary_one_line[:120]}",
                ts=moment.isoformat(timespec="seconds"),
                payload={
                    "category": ro.event.category,
                    "materiality": ro.event.materiality,
                    "source_tier": ro.event.source_tier,
                    "weighted_score": ro.weighted_score,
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
                    source="news-stream-w3",
                    reason=ev.reason,
                    direction="bearish",
                    now=moment,
                )

        # 2. Push notable passed news catalysts
        for sig in report.routing.routed_signals:
            if not sig.passed:
                continue
            ev = SignalEvent(
                event_type="news_catalyst",
                source="W3",
                direction=sig.event.direction.lower(),
                severity="high" if sig.event.materiality >= 5 else "info",
                reason=sig.event.summary_one_line[:140],
                ts=moment.isoformat(timespec="seconds"),
                payload={
                    "category": sig.event.category,
                    "materiality": sig.event.materiality,
                    "source_tier": sig.event.source_tier,
                    "weighted_score": sig.weighted_score,
                    "horizon": sig.event.horizon,
                },
            )
            emitted.append(ev)
            if self._push is not None:
                self._push.publish(ev)

        # 3. Dual-write regime_vote_w3.json when vote active
        if report.routing.vote_direction and self._bridge_dir:
            tpe = moment.astimezone(TZ_TPE) if moment.tzinfo else moment.replace(tzinfo=TZ_TPE)
            open_date = (tpe - timedelta(days=1)).strftime("%Y-%m-%d") if tpe.hour < 5 else tpe.strftime("%Y-%m-%d")
            write_regime_vote(
                os.path.join(self._bridge_dir, "regime_vote.json"),
                direction=report.routing.vote_direction,
                expires_after_session=f"{open_date}|NIGHT",
                source="W3",
                now=moment,
            )

        return report, emitted
