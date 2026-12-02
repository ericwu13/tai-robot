"""W3 RSS+Gemini news scorer — sentiment-weighted regime votes.

Standalone bridge script (no n8n dependency).  Fetches public RSS feeds,
filters to articles from the last 4 hours, scores each headline+summary
via Gemini (see GEMINI_MODEL), aggregates a net sentiment score into an
EMA (exponential moving average) with a 2-hour half-life, and when the
EMA total exceeds SESSION_VOTE_THRESHOLD writes a ``regime_vote.json``
for the regime state machine.  Discord posts only on state changes
by default (``news.rss_discord``): scoring starts failing / recovers, or
optionally a vote is written.  The per-run embed is ``rss_discord: all``.
Stories are keyed to the next real TAIFEX night (``w3_session_target``).
With no session tonight (weekend, holiday) scoring still runs. A hold blocks
only the vote write and risk_off, and forces ``v2_active_vote`` to "".
It still withdraws, the same as a no-direction pass. The net carries,
decayed, into that night.
``rss_discord: all`` posts one notice for that hold window, not a per-run embed.

Deduplicates via a persistent state file (GUID-based) so articles are
scored exactly once across restarts.

Usage:
    # one-shot check
    python rss_scorer.py --settings settings.yaml --once

    # continuous loop (default 30 min interval from settings)
    python rss_scorer.py --settings settings.yaml --loop

    # force a vote write (pipeline test)
    python rss_scorer.py --settings settings.yaml --force-fire bullish

Gemini API key is read from ``ai.google_api_key``.  Discord webhook is
read from env var ``NEWS_DISCORD_WEBHOOK`` or the ``--discord-webhook``
CLI flag (same as W2).  What gets posted is ``news.rss_discord``
(off | errors | changes | all, default errors — see DISCORD_MODES); the
dashboard's 新聞訊號 view replaces the per-run embed.

Settings block (in settings.yaml under ``news``)::

    news:
      rss_feeds:                 # empty = DEFAULT_FEEDS
      rss_interval_minutes: 30
      rss_state_file: data/rss_scorer_state.json
      rss_news_log: ""   # per-article JSONL history base name; empty = <state dir>/news/news_log.jsonl (written as news_log_YYYYMM.jsonl)
      rss_discord: errors  # off | errors | changes | all

Every article Gemini scores is appended to that history (``rss_news_log.py``)
so the dashboard's 新聞訊號 view can show what drove the vote.
"""
from __future__ import annotations

import argparse
import json
import math
import os
import re
import sys
if sys.stdout and hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")
if sys.stderr and hasattr(sys.stderr, "reconfigure"):
    sys.stderr.reconfigure(encoding="utf-8", errors="replace")
import time
import urllib.error
import urllib.request
import uuid
from datetime import datetime, timedelta, timezone
from pathlib import Path

_HERE = str(Path(__file__).resolve().parent)
if _HERE not in sys.path:
    sys.path.insert(0, _HERE)
import rss_news_log  # noqa: E402
from rss_feeds import DEFAULT_FEEDS, override_gap  # noqa: E402,F401

_TZ_TAIPEI = timezone(timedelta(hours=8))

VOTE_THRESHOLD = 0.8          # per-run scale (kept as net_score_to_vote default)
SESSION_VOTE_THRESHOLD: float = 1.5  # session EMA net required to fire a vote

# EMA half-life for session score — empirically, news attention decays within 1-2h
# 0.84 ≈ exp(-ln(2) * 0.5 / 2.0) = 2-hour half-life at 30-min polling cadence
EMA_HALF_LIFE_HOURS: float = 2.0
EMA_DECAY: float = math.exp(-math.log(2) * 0.5 / EMA_HALF_LIFE_HOURS)

# Each article's signed score is clipped to ±ARTICLE_CLIP before summing.
# The dashboard (scripts/dashboard/news_feed.py, news_pulse.py) imports
# these so its numbers stay identical to the ones that fire the vote.
ARTICLE_CLIP: float = 0.5

# Volume normalisation.  The 4-feed setup scored ~12 articles per run, and
# SESSION_VOTE_THRESHOLD was tuned on that scale.  The 13 default feeds
# bring 40-80 per run, which made the plain sum a count of headlines (a
# session net of -77 against +/-1.5 on 2026-11-20).  A run with more than
# REF_STORIES_PER_RUN scored stories is scaled down to that many stories'
# worth (net = mean x REF); a quieter run is summed exactly as before.
REF_STORIES_PER_RUN: int = 12
# Headlines that normalise to the same text are one story (Yahoo TW + its
# Google News copy, UDN + 經濟日報 ...). Whole-headline match on purpose:
# a prefix match merged different TAIFEX settlement notices and FactSet
# updates that share a template. Only the first copy is scored; keys are
# remembered for STORY_TTL_HOURS so a later copy is not scored again.
STORY_KEY_MAX_CHARS: int = 160
STORY_TTL_HOURS: float = 8.0
EROSION_POINTS: float = 1.5   # session net this far back from its peak = "Eroding"

ARTICLE_MAX_AGE_HOURS = 4
GEMINI_MODEL = "gemini-3.6-flash"
GEMINI_API_URL = "https://generativelanguage.googleapis.com/v1beta/models/{model}:generateContent?key={key}"

LOG_NAME = "rss_scorer.log"
LOG_MAX_BYTES = 1_000_000
LOG_KEEP_LINES = 2000

_UA = {"User-Agent": "Mozilla/5.0 (tai-robot news bridge)", "Connection": "close"}


SCORING_PROMPT = """\
You are a financial sentiment analyst.  Given the headline and summary of a
news article, classify its likely SHORT-TERM impact on global equity markets
and Taiwan equity futures (TAIEX / 台股加權指數) in particular (next 1-4 hours).

Articles may be in English or Traditional Chinese (繁體中文) — analyse both equally.

Respond with ONLY a JSON object — no markdown, no explanation:
{{"direction": "bullish"|"bearish"|"neutral", "confidence": <float 0.0-1.0>, "reason": "<one sentence>"}}

Rules:
- "confidence" reflects how strongly the article moves markets, not how sure you are of the classification.
- Routine earnings within expectations → neutral with low confidence.
- Geopolitical escalation, surprise rate moves, major tech earnings beats/misses → high confidence.
- TSMC (台積電) earnings, guidance, or capex changes are high-impact for TAIEX (~30% weight).
- 外資 (foreign institutional) large buy/sell flows, Taiwan central bank policy, and cross-strait tensions are Taiwan-specific high-impact signals.
- If unsure, default to neutral with confidence 0.2.

Headline: {headline}
Summary: {summary}
"""

# Appended only for items tagged as the TAIFEX exchange feed. The base
# prompt above is what every other source sees; do not fold this into it.
TAIFEX_ADMIN_RULE = (
    "\nAdditional rule for this item only (its source is the TAIFEX exchange feed): "
    "exchange administrative notices (settlement prices, calendars, routine circulars) "
    "score neutral at low confidence. Market-wide margin hikes or trading halts are "
    "scored by their market impact.\n"
)
# Shadow score (``news.rss_shadow_score``, default off): a second Gemini
# call per article that sees WHEN the article was published and what the
# markets already did, and is told to score only news that is not priced
# in yet. It is logged beside the live score (news_log) and kept as its own
# session EMA in the state file — it never votes and never posts to
# Discord. It exists to test, on live data, whether the live score's
# tracking of price is reaction (headlines describing a move that already
# happened) rather than prediction.
SHADOW_PROMPT = """\
You are a financial news analyst.  Judge whether this article carries NEW
information that Taiwan equity futures (TAIEX / 台股加權指數) have NOT yet
priced in, and its likely impact over the next 1-4 hours.

Articles may be in English or Traditional Chinese (繁體中文) — analyse both equally.

Respond with ONLY a JSON object — no markdown, no explanation:
{{"direction": "bullish"|"bearish"|"neutral", "confidence": <float 0.0-1.0>, "reason": "<one sentence>"}}

Rules:
- An article that mainly REPORTS a market move that already happened (an index or stock up/down N points or %, closing or intraday market wraps, "stocks fell/rallied", 大漲/重挫/收盤/盤中/跌點) is neutral with confidence 0.1, unless it also reveals a new cause that markets have not reacted to yet.
- Use the publication time and the market moves below: if the information is older than those moves or is already reflected in them, it is priced in → neutral, low confidence.
- Score only genuinely new information: surprise policy or rate decisions, unexpected earnings/guidance (TSMC 台積電 ~30% of TAIEX), geopolitical events, large 外資 flow surprises, cross-strait developments.
- "confidence" reflects how strongly the NEW information should move TAIEX futures, not how sure you are.
- If unsure, default to neutral with confidence 0.2.

Now (Taipei): {now}
Published: {published} ({age})
Market moves so far (change vs previous close, latest quote):
{market}

Headline: {headline}
Summary: {summary}
"""


FEED_TIMEOUT_S = 20


def scoring_prompt(headline: str, summary: str, source: str = "") -> str:
    """Prompt for one article. The TAIFEX rule is added only for that feed."""
    prompt = SCORING_PROMPT.format(headline=headline, summary=(summary or "")[:500])
    if str(source or "").strip().lower() == "taifex":
        return prompt + TAIFEX_ADMIN_RULE
    return prompt


class FeedFetchError(Exception):
    """One feed could not be fetched or parsed. ``kind`` is network, timeout, http, or bozo."""

    def __init__(self, kind: str, message: str):
        self.kind = kind
        self.message = message
        super().__init__(f"{kind}: {message}")


# ── Settings loading ─────────────────────────────────────────────────────

def load_settings(path: str) -> dict:
    """Load settings.yaml and return the full dict."""
    import yaml
    with open(path, encoding="utf-8") as f:
        return yaml.safe_load(f) or {}


PIPELINE_V2_MODES = ("off", "shadow", "live")
DEFAULT_PIPELINE_V2_MODE = "live"


def pipeline_v2_mode(value) -> str:
    """``news.rss_pipeline_v2`` → one of PIPELINE_V2_MODES (unknown → default).

    YAML reads bare ``off``/``false`` as False and ``on``/``true`` as True.
    An omitted/empty key uses ``DEFAULT_PIPELINE_V2_MODE`` (``"live"``).
    """
    if value is True:
        return "live"
    if value is False:
        return "off"
    if value is None:
        return DEFAULT_PIPELINE_V2_MODE
    text = str(value).strip().lower()
    if not text:
        return DEFAULT_PIPELINE_V2_MODE
    if text not in PIPELINE_V2_MODES:
        print(f"  news.rss_pipeline_v2={value!r} unknown — using {DEFAULT_PIPELINE_V2_MODE!r}")
        return DEFAULT_PIPELINE_V2_MODE
    return text


def get_news_config(settings: dict, discord_webhook: str | None = None) -> dict:
    """Extract the news config block with defaults."""
    news = settings.get("news", {}) or {}
    ai = settings.get("ai", {}) or {}
    return {
        "feeds": news.get("rss_feeds") or DEFAULT_FEEDS,
        "interval_minutes": int(news.get("rss_interval_minutes", 30)),
        "state_file": news.get("rss_state_file", "data/rss_scorer_state.json"),
        "news_log_file": news.get("rss_news_log") or "",
        "gemini_api_key": ai.get("google_api_key", ""),
        "discord_webhook_url": discord_webhook or news.get("discord_webhook") or "",
        "discord_mode": discord_mode(news.get("rss_discord")),
        "shadow_score": news.get("rss_shadow_score") is True,
        "signal_path": news.get("signal_path") or "",
        "pipeline_v2": pipeline_v2_mode(news.get("rss_pipeline_v2")),
        "filter_config": str(news.get("rss_filter_config") or ""),
        "emit_risk_off": news.get("rss_emit_risk_off") is True,
        "embedding_provider": str(news.get("rss_embedding_provider") or ""),
        "rss_model": str(news.get("rss_model") or ""),
    }


# What W3 posts to Discord.  The dashboard's 新聞訊號 view shows every run,
# so the routine per-run embed is opt-in ("all").  The webhook itself is
# shared with W2/W4 and stays configured either way.
#   off      — never post
#   errors   — Gemini scoring starts failing, and once when it recovers
#   changes  — errors + a vote written (first time per session/direction)
#   all      — legacy: an embed for every run that scored articles, plus
#              one notice per hold window (scoring runs, votes held)
DISCORD_MODES = ("off", "errors", "changes", "all")
DEFAULT_DISCORD_MODE = "errors"


def discord_mode(value) -> str:
    """``news.rss_discord`` → one of DISCORD_MODES (unknown → default).

    YAML reads a bare ``off`` as boolean False, so False means "off".
    """
    if value is False:
        return "off"
    text = str(value or "").strip().lower()
    if not text:
        return DEFAULT_DISCORD_MODE
    if text not in DISCORD_MODES:
        print(f"  news.rss_discord={value!r} unknown — using {DEFAULT_DISCORD_MODE!r}")
        return DEFAULT_DISCORD_MODE
    return text


# ── RSS fetching ─────────────────────────────────────────────────────────

def _feed_tag(url: str) -> str:
    """Source marker for prompt rules. Only the TAIFEX feed is tagged."""
    return "taifex" if "taifex.com" in str(url).lower() else ""


def _entry_guid(entry) -> str:
    """GUID for dedup. An entry with no id uses ``link|title``.

    TAIFEX RSS1 has no ``<guid>`` and several notices share a link, so a
    link-only id would collapse every later settlement or margin notice
    into one key. Investing.com is also id-less. The previous scorer
    stored the bare link. That legacy key suppresses a second score only
    when the article's ``published_dt`` is before the one-time
    ``guid_v2_at`` stamp (see ``dedup_articles``). A notice published at
    or after the stamp is a new item even if it shares the link, so the
    key change does not score an already-seen Investing.com item twice
    and does not hide a later notice forever.
    """
    raw = entry.get("id")
    if isinstance(raw, str):
        raw = raw.strip()
    else:
        raw = ""
    if raw:
        return raw
    link = str(entry.get("link") or "").strip()
    title = str(entry.get("title") or "").strip()
    if link or title:
        return f"{link}|{title}"
    return ""


def _is_timeout(exc: BaseException | None) -> bool:
    if isinstance(exc, TimeoutError):
        return True
    return "timed out" in str(exc or "").lower()


def _download_feed(url: str) -> bytes:
    """GET one feed. Raises FeedFetchError on transport errors and HTTP >= 400."""
    req = urllib.request.Request(url, headers=_UA)
    try:
        with urllib.request.urlopen(req, timeout=FEED_TIMEOUT_S) as resp:
            status = getattr(resp, "status", None)
            if status is None:
                status = resp.getcode()
            body = resp.read()
    except urllib.error.HTTPError as exc:
        raise FeedFetchError("http", f"HTTP {exc.code}: {exc.reason}") from exc
    except urllib.error.URLError as exc:
        reason = exc.reason
        kind = "timeout" if _is_timeout(reason) else "network"
        text = str(reason if reason is not None else exc)
        raise FeedFetchError(kind, text) from exc
    except TimeoutError as exc:
        raise FeedFetchError("timeout", str(exc)) from exc
    except OSError as exc:
        kind = "timeout" if _is_timeout(exc) else "network"
        raise FeedFetchError(kind, str(exc)) from exc
    if isinstance(status, int) and status >= 400:
        raise FeedFetchError("http", f"HTTP {status}")
    if isinstance(body, str):
        body = body.encode("utf-8", errors="replace")
    return body or b""


def _parse_feed_bytes(url: str, body: bytes) -> list[dict]:
    """Parse feed bytes.

    Unrecognised input is a failure: feedparser left ``version`` empty
    (an HTML page), or set bozo and produced no entries.  A recognised
    feed with zero entries, or entries that are all too old, is quiet.
    """
    import feedparser
    feed = feedparser.parse(body)
    entries = list(getattr(feed, "entries", None) or [])
    version = str(getattr(feed, "version", "") or "")
    if not entries and (not version or getattr(feed, "bozo", 0)):
        exc = getattr(feed, "bozo_exception", None)
        detail = str(exc) if exc else ("unrecognised feed" if not version else "unparseable feed")
        raise FeedFetchError("bozo", detail)
    feed_title = (getattr(feed, "feed", None) or {}).get("title", "")
    tag = _feed_tag(url)
    articles = []
    for entry in entries:
        pub = entry.get("published_parsed") or entry.get("updated_parsed")
        if pub is None:
            continue
        import calendar
        pub_dt = datetime.fromtimestamp(calendar.timegm(pub), tz=timezone.utc)
        articles.append({
            "guid": _entry_guid(entry),
            "title": entry.get("title", ""),
            "summary": entry.get("summary", ""),
            "published_dt": pub_dt,
            "link": entry.get("link", ""),
            "source": rss_news_log.source_name(entry.get("source"), feed_title, url),
            "feed_tag": tag,
        })
    return articles


def fetch_feed(url: str) -> list[dict]:
    """Fetch and parse one RSS feed.  Returns list of article dicts.

    Each dict has keys: guid, title, summary, published_dt (datetime, UTC),
    link, source (publisher name for the news history), feed_tag
    (``"taifex"`` only for the TAIFEX feed).

    Raises FeedFetchError on DNS, connection, timeout, HTTP >= 400, a
    bozo parse with zero entries, or a body feedparser does not recognise
    (empty ``version`` and no entries — an HTML page). A recognised feed
    with zero entries is an empty list, not an error.
    """
    return _parse_feed_bytes(url, _download_feed(url))


def _fetch_status_name(ok: int, failed: int) -> str:
    if failed and ok == 0:
        return "failed"
    if failed:
        return "degraded"
    return "ok"


def fetch_all_feeds(feed_urls: list[str], max_age_hours: float = ARTICLE_MAX_AGE_HOURS,
                    stats: dict | None = None) -> list[dict]:
    """Fetch all feeds, filter to recent articles, return combined list.

    Signature and return value are unchanged so callers that patch this
    function keep working. Pass ``stats`` to receive ``feeds_ok``,
    ``feeds_failed``, ``errors`` (at most 5) and ``status``
    (``ok`` / ``degraded`` / ``failed``). A 2xx feed with nothing recent
    counts as ok.
    """
    cutoff = datetime.now(timezone.utc) - timedelta(hours=max_age_hours)
    all_articles = []
    ok = failed = 0
    errors: list[dict] = []
    for url in feed_urls:
        try:
            articles = fetch_feed(url)
        except FeedFetchError as exc:
            failed += 1
            if len(errors) < 5:
                errors.append({"url": url, "kind": exc.kind, "message": str(exc.message)[:200]})
            print(f"  [{url[:60]}...] fetch failed: {exc.kind}: {exc.message}")
            continue
        except Exception as exc:  # noqa: BLE001
            failed += 1
            if len(errors) < 5:
                errors.append({
                    "url": url, "kind": "error",
                    "message": f"{type(exc).__name__}: {exc}"[:200],
                })
            print(f"  [{url[:60]}...] fetch failed: {type(exc).__name__}: {exc}")
            continue
        recent = [a for a in articles if a["published_dt"] >= cutoff]
        ok += 1
        print(f"  [{url[:60]}...] {len(recent)}/{len(articles)} recent")
        all_articles.extend(recent)
    if isinstance(stats, dict):
        stats["feeds_ok"] = ok
        stats["feeds_failed"] = failed
        stats["errors"] = errors
        stats["status"] = _fetch_status_name(ok, failed)
    return all_articles


# ── Deduplication ────────────────────────────────────────────────────────

def load_state(path: str) -> dict:
    try:
        with open(path, encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {"seen_guids": [], "last_check": None}


def save_state(path: str, state: dict) -> None:
    out = Path(path)
    out.parent.mkdir(parents=True, exist_ok=True)
    tmp = str(out) + ".tmp"
    with open(tmp, "w", encoding="utf-8") as f:
        json.dump(state, f, indent=2, ensure_ascii=False)
    os.replace(tmp, out)


def _legacy_link_key(article: dict) -> str:
    """Bare link the pre-v2 scorer stored, or ``""``.

    Only an id-less ``link|title`` guid has that legacy key. A guid that
    came from ``<id>`` does not. This does not decide whether the key
    still suppresses the article; ``dedup_articles`` applies it only
    before ``guid_v2_at``.
    """
    link = str(article.get("link") or "").strip()
    title = str(article.get("title") or "").strip()
    guid = str(article.get("guid") or "")
    if link and guid == f"{link}|{title}":
        return link
    return ""


def _parse_guid_v2_at(value) -> datetime | None:
    """Parse a stored ``guid_v2_at`` stamp. ``None`` when it is not a time."""
    if not isinstance(value, str) or not value.strip():
        return None
    try:
        parsed = datetime.fromisoformat(value.strip())
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=timezone.utc)
    return parsed


def _published_before_guid_v2(article: dict, cutoff_raw) -> bool:
    """True when the legacy bare-link key must still suppress *article*.

    Missing or unparseable ``published_dt`` counts as before the cutoff
    so an already-seen Investing.com item is not scored again. A time
    at or after ``guid_v2_at`` does not.
    """
    pub = article.get("published_dt")
    if isinstance(pub, str):
        try:
            pub = datetime.fromisoformat(pub.strip())
        except ValueError:
            pub = None
    if not isinstance(pub, datetime):
        return True
    if pub.tzinfo is None:
        pub = pub.replace(tzinfo=timezone.utc)
    cutoff = _parse_guid_v2_at(cutoff_raw)
    if cutoff is None:
        return True
    return pub < cutoff


def stamp_guid_v2_at(state: dict, now: datetime | None = None) -> str:
    """Record ``guid_v2_at`` the first time the v2 scheme runs.

    The value lives in the scorer state dict (the same object
    ``save_state`` writes) next to ``seen_guids``. A non-empty stamp
    already stored is returned unchanged.
    """
    existing = state.get("guid_v2_at")
    if isinstance(existing, str) and existing.strip():
        return existing
    moment = now if now is not None else datetime.now(timezone.utc)
    if moment.tzinfo is None:
        moment = moment.replace(tzinfo=timezone.utc)
    state["guid_v2_at"] = moment.isoformat(timespec="seconds")
    return state["guid_v2_at"]


def dedup_articles(articles: list[dict], state: dict,
                   now: datetime | None = None) -> list[dict]:
    """Return articles whose GUID has not been seen.

    Stamps ``guid_v2_at`` once on *state* and never overwrites it. An
    id-less article whose bare link is already in ``seen_guids`` is
    skipped only when ``published_dt`` is missing or strictly before
    that stamp — the key this scorer used to store, so an Investing.com
    item from before the v2 cutoff is not scored a second time. A later
    notice that only shares the link and was published at or after the
    stamp is not skipped.
    """
    stamp_guid_v2_at(state, now)
    seen = set(state.get("seen_guids", []))
    cutoff = state.get("guid_v2_at")
    new = []
    for article in articles:
        if article.get("guid") in seen:
            continue
        legacy = _legacy_link_key(article)
        if legacy and legacy in seen and _published_before_guid_v2(article, cutoff):
            continue
        new.append(article)
    return new


# A trailing " - Publisher" (Google News). A suffix with a digit or % is
# part of the headline ("營收創新高 - 年增20%"), never a publisher name.
_GN_PUBLISHER_RE = re.compile(r"\s+[-–—|]\s+[^-–—|\d%％]{1,40}$")


def story_key(title: str) -> str:
    """Normalised headline used to spot the same story from two feeds.

    Drops a trailing `` - Publisher`` (Google News appends one) and a
    trailing ellipsis, then everything that is not a letter or digit,
    case-folded.  ``""`` when too little is left to compare safely.
    """
    import unicodedata                                     # noqa: PLC0415
    text = unicodedata.normalize("NFKC", str(title or "")).strip()
    text = _GN_PUBLISHER_RE.sub("", text).rstrip(".… ")
    key = "".join(ch for ch in text.casefold() if ch.isalnum())
    return key[:STORY_KEY_MAX_CHARS] if len(key) >= 8 else ""


def dedup_stories(articles: list[dict], state: dict,
                  now: datetime) -> tuple[list[dict], list[dict]]:
    """Split *articles* into (first copy of each story, duplicates).

    A duplicate is a headline whose ``story_key`` was already scored in
    the last STORY_TTL_HOURS (``state["recent_stories"]``) or appears
    earlier in this batch.  Feed order decides which copy is kept, so a
    direct feed wins over its Google News echo.
    """
    recent = _live_stories(state, now)
    keep, dups, batch = [], [], set()
    for art in articles:
        key = story_key(art.get("title", ""))
        if key and (key in recent or key in batch):
            dups.append(art)
            continue
        if key:
            batch.add(key)
        keep.append(art)
    return keep, dups


def _live_stories(state: dict, now: datetime) -> dict:
    raw = state.get("recent_stories")
    if not isinstance(raw, dict):
        return {}
    cutoff = now - timedelta(hours=STORY_TTL_HOURS)
    live = {}
    for key, at in raw.items():
        try:
            when = datetime.fromisoformat(str(at))
        except ValueError:
            continue
        if when.tzinfo is None:
            when = when.replace(tzinfo=_TZ_TAIPEI)
        if when >= cutoff:
            live[key] = at
    return live


def remember_stories(state: dict, articles: list[dict], guids: list[str],
                     now: datetime) -> None:
    """Record the story keys of the articles that were actually scored."""
    done = set(guids)
    live = _live_stories(state, now)
    stamp = now.isoformat(timespec="seconds")
    for art in articles:
        key = story_key(art.get("title", ""))
        if key and art.get("guid") in done:
            live[key] = stamp
    state["recent_stories"] = live


def mark_seen(state: dict, guids: list[str]) -> dict:
    """Add GUIDs to the seen set.  Keep last 5000 to bound state size."""
    seen = list(state.get("seen_guids", []))
    seen.extend(guids)
    state["seen_guids"] = seen[-5000:]
    return state


def _mark_seen_scored_duplicates(state: dict, dup_stories: list[dict],
                                 now: datetime) -> None:
    """Mark a duplicate GUID seen only after a copy of that story has a usable score.

    The others stay unseen, so the next pass can score them. A kept copy
    is marked by ``mark_seen(scored_guids)`` whether or not its score was usable.
    """
    usable = set(_live_stories(state, now))
    mark_seen(state, [art["guid"] for art in dup_stories
                      if art.get("guid") and story_key(art.get("title", "")) in usable])


# ── Gemini scoring ───────────────────────────────────────────────────────

_DIR_RE = re.compile(r'"direction"\s*:\s*"(bullish|bearish|neutral)"')
_CONF_RE = re.compile(r'"confidence"\s*:\s*([\d.]+)')


def _parse_partial(text: str) -> dict | None:
    """Extract direction+confidence from truncated Gemini JSON."""
    dm = _DIR_RE.search(text)
    cm = _CONF_RE.search(text)
    if dm and cm:
        return {"direction": dm.group(1), "confidence": float(cm.group(1)),
                "reason": "(truncated)"}
    return None


class GeminiAPIError(Exception):
    """Gemini API call failed (HTTP error, connection error, timeout)."""
    def __init__(self, status: int, message: str):
        self.status = status
        self.message = message
        super().__init__(f"HTTP {status}: {message}" if status else message)


def score_article(headline: str, summary: str, api_key: str,
                  source: str = "") -> dict | None:
    """Call Gemini to score one article.  Returns parsed JSON or None.

    ``source`` is the feed tag (``"taifex"`` or ``""``). Only a TAIFEX item
    gets the administrative-notice rule; every other source uses
    SCORING_PROMPT unchanged.
    """
    return _gemini_json(scoring_prompt(headline, summary, source), api_key)


def _gemini_json(prompt: str, api_key: str) -> dict | None:
    """One Gemini call → parsed JSON (None if unparseable). Raises
    GeminiAPIError on HTTP/connection failure."""
    url = GEMINI_API_URL.format(model=GEMINI_MODEL, key=api_key)
    body = json.dumps({
        "contents": [{"parts": [{"text": prompt}]}],
        "generationConfig": {"maxOutputTokens": 1024},
    }).encode("utf-8")
    try:
        req = urllib.request.Request(
            url, data=body,
            headers={**_UA, "Content-Type": "application/json"})
        with urllib.request.urlopen(req, timeout=30) as resp:
            data = json.load(resp)
        parts = data["candidates"][0]["content"]["parts"]
        text = ""
        for part in parts:
            if "thought" not in part and "text" in part:
                text = part["text"]
        text = text.strip()
        if text.startswith("```"):
            text = text.split("\n", 1)[-1].rsplit("```", 1)[0].strip()
        return json.loads(text)
    except json.JSONDecodeError:
        return _parse_partial(text)
    except urllib.error.HTTPError as exc:
        status = exc.code
        if status == 429:
            msg = "credits depleted / rate limited"
        elif status >= 500:
            msg = f"server error ({exc.reason})"
        else:
            msg = str(exc.reason)
        raise GeminiAPIError(status, msg) from exc
    except OSError as exc:
        raise GeminiAPIError(0, f"connection error: {exc}") from exc
    except Exception as e:  # noqa: BLE001
        print(f"    gemini scoring failed: {type(e).__name__}: {e}")
        return None


def score_articles(articles: list[dict], api_key: str) -> tuple[list[dict], list[str], str | None]:
    """Score each article via Gemini.

    Returns (scored_results, scored_guids, api_error):
      scored_results: list of {article, score} for successfully scored articles
      scored_guids: GUIDs where the API call succeeded (safe to mark as seen)
      api_error: error description if Gemini API failed, None otherwise
    """
    results = []
    scored_guids = []
    api_error = None
    for art in articles:
        title = art.get("title") or ""
        summary = art.get("summary") or ""
        # TAIFEX repeats the title as the description. An empty summary
        # keeps the model on the headline instead of scoring the echo.
        if summary.strip() == title.strip():
            summary = ""
        try:
            score = score_article(title, summary, api_key,
                                  source=str(art.get("feed_tag") or ""))
        except GeminiAPIError as exc:
            api_error = str(exc)
            print(f"    [API ERROR] {exc} — aborting remaining articles")
            break
        scored_guids.append(art["guid"])
        if score and "direction" in score and "confidence" in score:
            score["direction"] = score["direction"].lower()
            results.append({"article": art, "score": score})
            direction = score["direction"]
            confidence = score["confidence"]
            print(f"    [{direction} {confidence:.2f}] {art['title'][:70]}")
        else:
            print(f"    [SKIP] {art['title'][:70]}")
    return results, scored_guids, api_error


# ── Shadow score (logged only, never votes) ─────────────────────────────

QUOTES_NAME = "crossmarket_quotes.json"   # W2's display-only sidecar beside signal.json
MARKET_LINES_MAX = 12


def market_context(signal_path: str, now: datetime) -> str:
    """Lines for SHADOW_PROMPT from W2's quotes sidecar. Advisory: any
    problem gives a placeholder line, never an exception."""
    if not signal_path:
        return "(no market data configured)"
    try:
        with open(Path(signal_path).parent / QUOTES_NAME, encoding="utf-8") as f:
            data = json.load(f)
        quotes = data.get("quotes") if isinstance(data, dict) else None
        lines = []
        for sym, q in (quotes or {}).items():
            if not isinstance(q, dict) or q.get("pct") is None:
                continue
            when = ""
            if q.get("quote_time"):
                when = datetime.fromtimestamp(float(q["quote_time"]), _TZ_TAIPEI).strftime("%m-%d %H:%M")
            state = "" if q.get("fresh") else " (market closed / stale)"
            lines.append(f"- {sym}: {float(q['pct']):+.2f}% at {when}{state}")
        return "\n".join(lines[:MARKET_LINES_MAX]) or "(no quotes available)"
    except (OSError, ValueError, TypeError) as exc:
        return f"(market data unavailable: {type(exc).__name__})"


def shadow_prompt(article: dict, now: datetime, market: str) -> str:
    pub = article.get("published_dt")
    if isinstance(pub, datetime):
        if pub.tzinfo is None:
            pub = pub.replace(tzinfo=timezone.utc)
        published = pub.astimezone(_TZ_TAIPEI).strftime("%Y-%m-%d %H:%M")
        age = f"{max(0, int((now - pub).total_seconds() // 60))} min ago"
    else:
        published, age = "unknown", "age unknown"
    title = article.get("title") or ""
    summary = article.get("summary") or ""
    if summary.strip() == title.strip():
        summary = ""
    return SHADOW_PROMPT.format(now=now.astimezone(_TZ_TAIPEI).strftime("%Y-%m-%d %H:%M"),
                                published=published, age=age, market=market,
                                headline=title, summary=summary[:500])


def score_shadow(scored: list[dict], cfg: dict, now: datetime) -> str | None:
    """Add ``item["shadow"]`` (a score dict, or None) to each scored item.

    Runs after the live scoring and never changes it: a failure here only
    leaves shadows empty. Returns an error string, or None.
    """
    market = market_context(cfg.get("signal_path") or "", now)
    for i, item in enumerate(scored):
        try:
            sc = _gemini_json(shadow_prompt(item["article"], now, market), cfg["gemini_api_key"])
        except GeminiAPIError as exc:
            for rest in scored[i:]:
                rest["shadow"] = None
            return str(exc)
        except Exception as exc:  # noqa: BLE001 — the shadow must never cost the vote
            sc = None
            print(f"    shadow scoring failed: {type(exc).__name__}: {exc}")
        if isinstance(sc, dict) and "direction" in sc and "confidence" in sc:
            sc["direction"] = str(sc["direction"]).lower()
            item["shadow"] = sc
        else:
            item["shadow"] = None
    return None


def _shadow_session_net(state: dict, session_key: str) -> float:
    if state.get("shadow_session_key") != session_key:
        return 0.0
    return float(state.get("shadow_session_net", 0.0))


# ── W3 vote withdrawal ───────────────────────────────────────────────────

def withdraw_w3_vote(vote_out: str, session_key: str) -> bool:
    """Remove the scorer's own W3 vote for *session_key* once that
    session's score is back under the threshold. A vote for another
    night, or a manual vote (``W3-manual``), is left alone. Never
    raises; True = removed.
    """
    if not vote_out or not session_key:
        return False
    stem, ext = os.path.splitext(vote_out)
    path = f"{stem}_w3{ext}"
    try:
        with open(path, encoding="utf-8") as f:
            vote = json.load(f)
    except FileNotFoundError:
        return False
    except (OSError, ValueError):
        return False
    if (not isinstance(vote, dict) or vote.get("source") != "W3"
            or vote.get("expires_after_session") != session_key):
        return False
    try:
        os.remove(path)
    except FileNotFoundError:
        return False
    except OSError as exc:
        print(f"  vote withdraw failed (will retry next run): {exc}")
        return False
    return True


# ── Aggregation ──────────────────────────────────────────────────────────

def run_scale(n_scored: int) -> float:
    """Weight of each article in a run of *n_scored* scored stories."""
    if n_scored <= REF_STORIES_PER_RUN:
        return 1.0
    return REF_STORIES_PER_RUN / n_scored


def aggregate_scores(scored: list[dict]) -> float:
    """Run net: sum of clipped (confidence × direction_sign) × run_scale.

    Each article's signed score is clipped to ±0.5 to prevent a single
    high-confidence article from dominating the EMA.
    bullish = +1, bearish = -1, neutral = 0 (a neutral story still
    counts toward the run size).  Up to REF_STORIES_PER_RUN stories this
    is the plain sum; past it, the mean × REF_STORIES_PER_RUN.
    """
    total = _clipped_sum(scored)
    return total * run_scale(len(scored))


def _clipped_sum(scored: list[dict]) -> float:
    total = 0.0
    for item in scored:
        s = item["score"]
        direction = s.get("direction", "neutral").lower()
        confidence = float(s.get("confidence", 0))
        if direction == "bullish":
            raw = confidence
        elif direction == "bearish":
            raw = -confidence
        else:
            continue
        total += max(-ARTICLE_CLIP, min(ARTICLE_CLIP, raw))
    return total


def net_score_to_vote(net_score: float, threshold: float = VOTE_THRESHOLD) -> str | None:
    """Map aggregate score to a regime vote direction, or None."""
    if net_score >= threshold:
        return "trending-up"
    if net_score <= -threshold:
        return "trending-down"
    return None


# ── Session key (mirrors crossmarket_monitor.py) ────────────────────────

def _session_clock(now: datetime) -> datetime:
    """Taipei wall time for session keys and the hold decision.

    Naive datetimes and values already at UTC+8 are returned unchanged.
    Any other aware zone is converted to Asia/Taipei (UTC+8).
    """
    if now.tzinfo is None or now.utcoffset() == timedelta(hours=8):
        return now
    return now.astimezone(_TZ_TAIPEI)


def night_session_key(now: datetime) -> str:
    """Target the NIGHT session this vote applies to.

    Boundary is 05:00, not 15:00 — votes during 05:00-14:59 target
    tonight (today|NIGHT), not last night (already classified at ~04:58).
    """
    now = _session_clock(now)
    if now.hour >= 5:
        return f"{now.strftime('%Y-%m-%d')}|NIGHT"
    return f"{(now - timedelta(days=1)).strftime('%Y-%m-%d')}|NIGHT"


def w3_session_target(now: datetime) -> tuple[str, str]:
    """``(session_key, hold)``: the night W3 scores for, and why outside
    effects are held ("" = a normal run).

    The key is ``upcoming_night_session`` — the night the ~04:58 classify
    will read next (holiday-aware). It differs from the calendar
    ``night_session_key`` only when that names a closed day (weekend,
    TAIFEX holiday), whose vote would expire unread. Then the run scores
    and logs, and the net carries into the real night. A hold blocks only
    the vote write and risk_off, and forces ``v2_active_vote`` to "".
    It still withdraws, the same as a no-direction pass.
    """
    now = _session_clock(now)
    calendar_key = night_session_key(now)
    try:
        _ensure_repo_on_path()
        from src.regime.switch_logic import upcoming_night_session  # noqa: PLC0415
        upcoming = upcoming_night_session(now)
    except Exception as exc:  # noqa: BLE001 — fail closed: hold, never vote blind
        return calendar_key, f"session calendar unavailable ({type(exc).__name__})"
    if upcoming is None:
        return calendar_key, "no TAIFEX night session in the next 14 days"
    if upcoming.key != calendar_key:
        return upcoming.key, f"no session for {calendar_key}; votes held for {upcoming.key}"
    return calendar_key, ""


# ── Discord ──────────────────────────────────────────────────────────────

TOP_ARTICLES_SHOWN = 10


def post_discord_embed(webhook: str | None, direction: str | None, net_score: float,
                       scored: list[dict], session_net: float | None = None,
                       session_peak: float = 0.0, recent_runs: list[float] | None = None,
                       note: str | None = None,
                       api_error: str | None = None, total_fetched: int = 0) -> bool:
    """Post one embed. True only when Discord accepted it, so callers can
    re-try a transition notice (error / recovery) on the next run."""
    if not webhook:
        return False
    if api_error:
        color = 0xFFA500
    elif direction == "trending-up":
        color = 0x00AA00
    elif direction == "trending-down":
        color = 0xCC0000
    else:
        color = 0x888888
    by_impact = sorted(scored, key=lambda x: abs(float(x["score"].get("confidence", 0))), reverse=True)
    top_articles = by_impact[:TOP_ARTICLES_SHOWN]
    desc_lines = []
    for item in top_articles:
        s = item["score"]
        desc_lines.append(
            f"**{s['direction']}** ({s['confidence']:.1f}) — {item['article']['title'][:80]}")
    if len(scored) > TOP_ARTICLES_SHOWN:
        desc_lines.append(f"*…and {len(scored) - TOP_ARTICLES_SHOWN} more*")
    if note:
        desc_lines.append(f"*{note}*")

    bull = sum(float(x["score"]["confidence"]) for x in scored if x["score"].get("direction", "").lower() == "bullish")
    bear = sum(float(x["score"]["confidence"]) for x in scored if x["score"].get("direction", "").lower() == "bearish")

    fields = [{"name": "Run Net", "value": f"{net_score:+.2f}", "inline": True}]
    if session_net is not None:
        fields.append({"name": "Session Net",
                       "value": f"{session_net:+.2f} / ±{SESSION_VOTE_THRESHOLD:.0f}",
                       "inline": True})
    fields.append({"name": "Bullish / Bearish", "value": f"+{bull:.1f} / -{bear:.1f}", "inline": True})
    if api_error:
        fields.append({"name": "⚠️ API Error", "value": api_error, "inline": False})
        fields.append({"name": "Articles Fetched", "value": str(total_fetched), "inline": True})
        if scored:
            fields.append({"name": "Scored (partial)", "value": str(len(scored)), "inline": True})
    else:
        fields.append({"name": "Articles Scored", "value": str(len(scored)), "inline": True})

    if session_peak > 0 and session_net is not None and session_net < session_peak - EROSION_POINTS:
        erosion = session_net - session_peak
        fields.append({"name": "Drawdown",
                       "value": f"⚠️ Eroding: peak +{session_peak:.1f} → now +{session_net:.1f} ({erosion:.1f})",
                       "inline": False})
    elif session_peak < 0 and session_net is not None and session_net > session_peak + EROSION_POINTS:
        erosion = session_net - session_peak
        fields.append({"name": "Drawdown",
                       "value": f"⚠️ Eroding: peak {session_peak:.1f} → now {session_net:.1f} (+{erosion:.1f})",
                       "inline": False})

    if recent_runs:
        recent_net = sum(recent_runs)
        if recent_net > 0.5:
            emoji = "\U0001f7e2"
        elif recent_net < -0.5:
            emoji = "\U0001f534"
        else:
            emoji = "➡️"
        fields.append({"name": "Momentum",
                       "value": f"Recent ({len(recent_runs)} runs): {recent_net:+.2f} {emoji}",
                       "inline": True})

    embed_title = ("📰 RSS Sentiment: ⚠️ Scoring Error" if api_error
                   else f"📰 RSS Sentiment Vote: {direction or 'none'}")
    embed_desc = "\n".join(desc_lines) or (
        "Scoring failed — see error below." if api_error else "No articles scored.")
    embed = {
        "title": embed_title,
        "description": embed_desc,
        "color": color,
        "fields": fields,
        "footer": {"text": "W3 RSS Scorer"},
    }
    body = json.dumps({"embeds": [embed]}).encode("utf-8")
    try:
        req = urllib.request.Request(
            webhook, data=body,
            headers={**_UA, "Content-Type": "application/json"})
        urllib.request.urlopen(req, timeout=15).read()
        print("  discord embed sent")
        return True
    except Exception as e:  # noqa: BLE001
        print(f"  discord post failed: {type(e).__name__}: {e}")
        return False


# ── Liveness logging (matches W2 pattern) ────────────────────────────────

def append_log(path: str | os.PathLike, line: str) -> None:
    try:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        with open(out, "a", encoding="utf-8") as f:
            f.write(line + "\n")
        if out.stat().st_size > LOG_MAX_BYTES:
            with open(out, encoding="utf-8") as f:
                kept = f.readlines()[-LOG_KEEP_LINES:]
            tmp = str(out) + ".tmp"
            with open(tmp, "w", encoding="utf-8") as f:
                f.writelines(kept)
            os.replace(tmp, out)
    except Exception:  # noqa: BLE001
        pass


# ── Isolated import (avoids triggering news/__init__.py dep chain) ───

def _get_write_regime_vote():
    """Import write_regime_vote directly from the module file."""
    import importlib.util
    mod_path = Path(__file__).resolve().parents[2] / "src" / "news" / "regime_vote.py"
    spec = importlib.util.spec_from_file_location("regime_vote", mod_path)
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod.write_regime_vote


# ── Main logic ───────────────────────────────────────────────────────────

def _session_net(state: dict, session_key: str) -> float:
    """Current session-cumulative net score (0.0 if the session rolled over)."""
    if state.get("session_key") != session_key:
        state["session_peak"] = 0.0
        state["recent_runs"] = []
        state["v2_active_vote"] = ""
        return 0.0
    return float(state.get("session_net", 0.0))


def record_scoring_result(state: dict, now: datetime, api_error: str | None,
                          skipped: int = 0) -> None:
    """Persist the outcome of a scoring attempt in the state file.

    ``last_check`` is stamped on every pass, including ones where Gemini
    failed, so it alone cannot tell "alive and scoring" from "alive but
    every call failing".  These fields can: ``error_streak`` > 0 means
    the most recent scoring attempt failed (read by src.news.vote_status
    for the dashboard, the GUI regime tab and the bridge monitor).
    """
    stamp = now.isoformat(timespec="seconds")
    state["last_skipped"] = int(skipped)
    if api_error:
        state["last_error"] = str(api_error)[:300]
        state["last_error_at"] = stamp
        state["error_streak"] = int(state.get("error_streak") or 0) + 1
    else:
        state["error_streak"] = 0
        state["last_success_at"] = stamp


def unusable_scores_error(scored: list[dict], scored_guids: list[str]) -> str | None:
    """A failure description when Gemini answered every call but no answer
    was usable (all [SKIP]), else None.

    That is not a GeminiAPIError (HTTP 200, the body just lacks a score —
    a changed response shape, a safety block), so score_articles reports
    no api_error; left alone it would reset error_streak and read healthy
    while the vote silently stops.
    """
    if scored_guids and not scored:
        return f"no usable score in {len(scored_guids)} Gemini response(s)"
    return None


def notify_transitions(state: dict, mode: str, post, *, api_error: str | None,
                       vote_key: str = "") -> None:
    """Discord for state changes: Gemini error, recovery, and a vote in
    ``changes``.

    ``all`` uses this during a hold, when its per-run embed is suppressed.
    *post(note)* sends this run's embed and returns True when Discord
    accepted it; a flag is only set on success, so a failed send is
    retried on the next scoring run instead of being lost.
    """
    if api_error:
        if not state.get("error_notified"):
            streak = int(state.get("error_streak") or 1)
            if post(f"Gemini scoring failing ({streak} run(s)) — "
                    "one more message when it recovers"):
                state["error_notified"] = True
    elif state.get("error_notified"):
        if post("✅ Gemini scoring recovered"):
            state["error_notified"] = False
    if mode == "changes" and vote_key and state.get("vote_notified") != vote_key:
        if post("Vote written — first crossing this session"):
            state["vote_notified"] = vote_key


def _post_run_discord(state: dict, mode: str, post, *, hold: str,
                      api_error: str | None, vote_key: str) -> None:
    """This run's Discord post.

    ``all`` sends the per-run embed, except during a hold: that embed is
    suppressed (``check_once`` already sent the one window notice). Gemini
    error and recovery still notify in every posting mode, on this same
    transition path. A hold that latched an error delivers the recovery on
    the next non-hold ``all`` run, then that run's normal embed.
    """
    if mode == "off":
        return
    if mode == "all" and not hold:
        if state.get("error_notified") and not api_error:
            notify_transitions(state, "errors", post, api_error=None)
        post()
        return
    notify_transitions(state, mode, post, api_error=api_error, vote_key=vote_key)


def _apply_fetch_stats(state: dict, stats: dict, now: datetime) -> None:
    """Persist the fetch outcome. Does not touch the Gemini error_streak."""
    status = stats.get("status")
    if status not in ("ok", "degraded", "failed"):
        return
    state["fetch_status"] = status
    state["feeds_ok"] = int(stats.get("feeds_ok") or 0)
    state["feeds_failed"] = int(stats.get("feeds_failed") or 0)
    state["last_feed_errors"] = list(stats.get("errors") or [])[:5]
    if status == "failed":
        state["fetch_error_streak"] = int(state.get("fetch_error_streak") or 0) + 1
    else:
        state["fetch_error_streak"] = 0
        state["last_fetch_ok_at"] = now.isoformat(timespec="seconds")


def _feed_error_brief(errors) -> str:
    parts = []
    for item in errors or []:
        if not isinstance(item, dict):
            continue
        kind = item.get("kind") or "error"
        message = item.get("message") or ""
        parts.append(f"{kind}: {message}" if message else str(kind))
    return "; ".join(parts)


def _notify_fetch_failure(cfg: dict, state: dict, stats: dict) -> None:
    """Discord errors/changes/all: one notice, worded as a fetch failure."""
    mode = cfg.get("discord_mode", DEFAULT_DISCORD_MODE)
    if mode == "off" or state.get("fetch_fail_notified"):
        return
    n_fail = int(stats.get("feeds_failed") or 0)
    note = f"Fetch failed — all {n_fail} feeds failed: {_feed_error_brief(stats.get('errors'))}"
    if post_discord_embed(cfg.get("discord_webhook_url") or "", None, 0.0, [], note=note):
        state["fetch_fail_notified"] = True


def _notify_fetch_recovery(cfg: dict, state: dict) -> None:
    mode = cfg.get("discord_mode", DEFAULT_DISCORD_MODE)
    if mode == "off" or not state.get("fetch_fail_notified"):
        return
    if post_discord_embed(cfg.get("discord_webhook_url") or "", None, 0.0, [],
                          note="✅ RSS fetch recovered"):
        state["fetch_fail_notified"] = False


def check_once(cfg: dict, state: dict, vote_out: str,
               now: datetime | None = None) -> dict:
    """One RSS scoring pass.  Returns updated state.

    The vote fires on the SESSION-CUMULATIVE net score, not the per-run
    net — one noisy 30-min window can't set the standing vote, but a
    genuinely strong news day crosses the threshold within a run or two.
    """
    now = now or datetime.now(_TZ_TAIPEI)
    print(f"[{now:%Y-%m-%d %H:%M:%S}] RSS scorer checking {len(cfg['feeds'])} feeds")

    mode = cfg.get("discord_mode", DEFAULT_DISCORD_MODE)
    session_key, hold = w3_session_target(now)
    if hold:
        print(f"  {hold} — scoring, outside effects held")
        # One notice per hold window, ``all`` only. Set when it posts; the
        # next non-hold run clears it. A rejected webhook is not retried.
        if mode == "all" and not state.get("vote_hold_notified"):
            post_discord_embed(
                cfg["discord_webhook_url"], None, 0.0, [],
                note=f"Scoring is running; votes are held — {hold}",
            )
            state["vote_hold_notified"] = True
    elif state.get("vote_hold_notified"):
        state["vote_hold_notified"] = False

    fetch_stats: dict = {}
    articles = fetch_all_feeds(cfg["feeds"], stats=fetch_stats)
    if fetch_stats.get("status"):
        _apply_fetch_stats(state, fetch_stats, now)
    if fetch_stats.get("status") == "failed":
        # Nothing was fetched. Leave the session EMA, peak, seen list and
        # any standing vote exactly as they were. Gemini's error_streak
        # is not a fetch counter and is left alone.
        state["last_check"] = now.isoformat(timespec="seconds")
        _notify_fetch_failure(cfg, state, fetch_stats)
        print(f"  all {fetch_stats.get('feeds_failed', 0)} feeds failed "
              f"— session and vote left unchanged")
        return state
    if fetch_stats.get("status") in ("ok", "degraded"):
        _notify_fetch_recovery(cfg, state)

    guid_new = dedup_articles(articles, state, now=now)

    v2_mode = cfg.get("pipeline_v2", DEFAULT_PIPELINE_V2_MODE)
    if v2_mode == "live":
        return _run_v2_live(cfg, state, articles, guid_new, vote_out, session_key, now,
                            hold=hold)
    if v2_mode != "off" or "pipeline_v2_mode" in state:
        state["pipeline_v2_mode"] = v2_mode

    new_articles, dup_stories = dedup_stories(guid_new, state, now)
    print(f"  {len(articles)} recent articles, {len(new_articles)} new"
          f" ({len(dup_stories)} duplicate stories skipped)")
    state["last_fetched"] = len(articles)
    state["last_new"] = len(new_articles)
    state["last_dup_stories"] = len(dup_stories)

    if not new_articles:
        _mark_seen_scored_duplicates(state, dup_stories, now)
        state["last_check"] = now.isoformat(timespec="seconds")
        return state

    scored, scored_guids, api_error = score_articles(new_articles, cfg["gemini_api_key"])
    state = mark_seen(state, scored_guids)
    # Only a usable score is a story. A [SKIP] GUID stays in scored_guids
    # (mark_seen, so that article is not fetched again) but must not block
    # another outlet's copy.
    remember_stories(state, new_articles,
                     [item["article"]["guid"] for item in scored], now)
    _mark_seen_scored_duplicates(state, dup_stories, now)
    api_error = api_error or unusable_scores_error(scored, scored_guids)
    record_scoring_result(state, now, api_error,
                          skipped=len(scored_guids) - len(scored))

    net = aggregate_scores(scored)
    cum = round(_session_net(state, session_key) * EMA_DECAY + net, 4)
    state["session_key"] = session_key
    state["session_net"] = cum

    peak = float(state.get("session_peak", 0.0))
    if cum > 0 and cum > peak:
        peak = cum
    elif cum < 0 and cum < peak:
        peak = cum
    state["session_peak"] = peak

    recent = list(state.get("recent_runs", []))
    recent.append(net)
    state["recent_runs"] = recent[-3:]

    direction = None if hold else net_score_to_vote(cum, SESSION_VOTE_THRESHOLD)

    shadow_net = shadow_cum = None
    if cfg.get("shadow_score") and scored:
        shadow_error = score_shadow(scored, cfg, now)
        # Same volume scaling as the live score (#334), over the same run size.
        shadow_net = _clipped_sum([{"score": item["shadow"]} for item in scored
                                   if item.get("shadow")]) * run_scale(len(scored))
        shadow_cum = round(_shadow_session_net(state, session_key) * EMA_DECAY + shadow_net, 4)
        state["shadow_session_key"] = session_key
        state["shadow_session_net"] = shadow_cum
        state["shadow_error"] = shadow_error or ""
        print(f"  shadow run net: {shadow_net:+.2f}, shadow session net: {shadow_cum:+.2f}"
              + (f" (shadow error: {shadow_error})" if shadow_error else ""))

    v2_by_guid: dict[str, dict] = {}
    if v2_mode == "shadow" and guid_new:
        v2_by_guid = _run_v2_shadow(cfg, state, guid_new, session_key, now)

    log_path = cfg.get("news_log_path")
    if log_path and scored:
        records = [rss_news_log.build_record(
            item["article"], item["score"], scored_at=now, session=session_key,
            run_net=net, session_net=cum, run_scale=run_scale(len(scored)),
            shadow=item.get("shadow") if shadow_net is not None else rss_news_log.NO_SHADOW,
            shadow_run_net=shadow_net, shadow_session_net=shadow_cum,
            v2=v2_by_guid.get(str(item["article"].get("guid") or ""))) for item in scored]
        if not rss_news_log.append(log_path, records):
            print(f"  news history append failed: {log_path}")

    print(f"  run net: {net:+.2f}, session net: {cum:+.2f} -> vote: {direction or 'none'}")
    if api_error:
        print(f"  ⚠ Gemini API error: {api_error}")

    vote_written = False
    if direction and vote_out:
        try:
            write_regime_vote = _get_write_regime_vote()
            write_regime_vote(vote_out, direction, session_key, source="W3")
            vote_written = True
            print(f"  VOTE WRITTEN: {direction} for {session_key} -> {vote_out}")
        except Exception as e:  # noqa: BLE001
            print(f"  vote write failed: {type(e).__name__}: {e}")
    elif not direction and not api_error and withdraw_w3_vote(vote_out, session_key):
        print(f"  VOTE WITHDRAWN: session net {cum:+.2f} back under "
              f"±{SESSION_VOTE_THRESHOLD} -> removed W3 vote")

    def post(note=None):
        return post_discord_embed(cfg["discord_webhook_url"], direction, net, scored,
                                  session_net=cum, session_peak=peak,
                                  recent_runs=state["recent_runs"], note=note or hold or None,
                                  api_error=api_error, total_fetched=len(new_articles))

    _post_run_discord(
        state, mode, post, hold=hold, api_error=api_error,
        vote_key=f"{session_key}:{direction}" if vote_written else "",
    )

    state["last_check"] = now.isoformat(timespec="seconds")
    state["last_net_score"] = net
    state["last_articles_scored"] = len(scored)
    return state


# ── Pipeline v2 adapter (Feature Flag: news.rss_pipeline_v2) ─────────────

PIPELINE_V2_STATE_FILENAME = "rss_pipeline_v2_state.json"


def _ensure_repo_on_path() -> None:
    repo_root = str(Path(__file__).resolve().parents[2])
    if repo_root not in sys.path:
        sys.path.insert(0, repo_root)


def _v2_cluster_state_path(cfg: dict) -> str:
    """Path to the sibling sidecar holding Layer-2 clusters/centroids.

    Keeping centroid vectors out of ``rss_scorer_state.json`` prevents the main
    bridge state file (polled by dashboard / monitor / GUI) from growing to
    multiple megabytes.
    """
    explicit = str(cfg.get("v2_state_file") or "").strip()
    if explicit:
        return explicit
    state_file = str(cfg.get("state_file") or "").strip()
    if not state_file:
        return ""
    return str(Path(state_file).parent / PIPELINE_V2_STATE_FILENAME)


def _load_v2_clusters(path: str, fallback_state: dict) -> dict | None:
    """Load Layer-2 cluster state from sidecar, migrating any legacy inline key."""
    legacy = fallback_state.pop("pipeline_v2_clusters", None)
    if path:
        try:
            with open(path, encoding="utf-8") as f:
                data = json.load(f)
            if isinstance(data, dict):
                return data
        except FileNotFoundError:
            pass
        except (OSError, ValueError) as exc:
            print(f"  [v2] sidecar state load failed ({path}): {exc}")
    return legacy if isinstance(legacy, dict) else None


def _save_v2_clusters(path: str, data: dict) -> bool:
    """Persist Layer-2 cluster state atomically as compact JSON."""
    if not path:
        return False
    try:
        out = Path(path)
        out.parent.mkdir(parents=True, exist_ok=True)
        tmp = str(out) + ".tmp"
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(data, f, ensure_ascii=False, separators=(",", ":"))
        os.replace(tmp, out)
        return True
    except OSError as exc:
        print(f"  [v2] sidecar state save failed ({path}): {exc}")
        return False


def _build_v2_pipeline(cfg: dict, state: dict):
    """Instantiate ``NewsSignalPipeline`` from config and restore cluster window."""
    _ensure_repo_on_path()
    from src.news.pipeline import (  # noqa: PLC0415
        GeminiEventClassifier,
        NewsSignalPipeline,
        load_pipeline_config,
    )

    p_cfg = load_pipeline_config(cfg.get("filter_config") or None)
    classifier = GeminiEventClassifier(
        p_cfg,
        api_key=cfg.get("gemini_api_key", ""),
        model_override=cfg.get("rss_model") or "",
    )
    pipe = NewsSignalPipeline(
        p_cfg,
        api_key=cfg.get("gemini_api_key", ""),
        embedder_provider_override=cfg.get("embedding_provider") or "",
        classifier=classifier,
    )
    pipe.load_state(_load_v2_clusters(_v2_cluster_state_path(cfg), state))
    return pipe


def _v2_legacy_score_dict(ev, rsig) -> dict:
    """Map a v2 ClassifiedEvent + RoutedSignal to schema-v1 score fields for Dashboard."""
    direction = ev.direction.lower()
    if direction not in ("bullish", "bearish"):
        direction = "neutral"
    conf = round(ev.materiality / 5.0, 3) if rsig.passed else 0.0
    if not rsig.passed:
        direction = "neutral"
    return {
        "direction": direction,
        "confidence": conf,
        "reason": f"[{ev.category} M{ev.materiality} T{ev.source_tier}] {ev.summary_one_line}",
    }


def _v2_record_payload(ev, rsig) -> dict:
    payload = ev.to_dict()
    payload["action"] = rsig.action
    payload["reject_reason"] = rsig.reject_reason
    payload["weighted_score"] = rsig.weighted_score
    payload["passed"] = rsig.passed
    return payload


def _v2_shadow_session(state: dict, session_key: str) -> tuple[float, str]:
    if state.get("v2_session_key") != session_key:
        return 0.0, ""
    return (
        float(state.get("v2_session_net", 0.0)),
        str(state.get("v2_active_vote_shadow") or ""),
    )


def _run_v2_shadow(
    cfg: dict, state: dict, guid_new: list[dict], session_key: str, now: datetime
) -> dict[str, dict]:
    """Run 4-layer pipeline v2 in shadow mode (read-only on votes/signals).

    Never raises — a shadow error must never cost the live v1 vote.
    Returns ``{guid: v2_payload}`` for attaching onto matching news_log entries.
    """
    try:
        _ensure_repo_on_path()
        from src.news.pipeline import load_market_snapshot  # noqa: PLC0415

        pipe = _build_v2_pipeline(cfg, state)
        market = load_market_snapshot(
            cfg.get("signal_path") or "",
            now=now,
            max_file_age_s=pipe.config.router.market_snapshot_max_age_s,
        )
        prev_v2, prev_v2_vote = _v2_shadow_session(state, session_key)
        report = pipe.run(
            guid_new,
            now=now,
            prev_session_net=prev_v2,
            active_vote_direction=prev_v2_vote,
            market=market,
            emit_risk_off_enabled=False,
            interval_minutes=float(cfg.get("interval_minutes", 30)),
        )
        _save_v2_clusters(_v2_cluster_state_path(cfg), pipe.dump_state())
        state.pop("pipeline_v2_clusters", None)
        state["v2_session_key"] = session_key
        state["v2_session_net"] = report.routing.session_net
        if not report.api_error or report.routing.vote_direction:
            state["v2_active_vote_shadow"] = report.routing.vote_direction or ""
        state["pipeline_v2_last_stats"] = report.stats_dict()
        shadow_err = report.api_error or report.embedder_fallback_reason or ""
        state["pipeline_v2_shadow_error"] = str(shadow_err)[:200]
        extra = ""
        if report.embedder_fallback_reason:
            extra += f" fb={report.embedder_fallback_reason[:60]}"
        if report.l3_schema_failures:
            extra += f" schema_fail={report.l3_schema_failures}"
        if report.api_error:
            extra += f" err={report.api_error[:80]}"
        print(
            f"  [v2 shadow] in={report.input_count} -> L1={report.l1_kept_count} "
            f"-> L2={report.l2_unique_count} -> L4_pass={report.passed_count} "
            f"| v2_net={report.routing.session_net:+.2f} "
            f"vote={report.routing.vote_direction or 'none'} "
            f"| emb={report.embedder_used}{extra} "
            f"({report.elapsed_ms:.0f}ms)"
        )
        out: dict[str, dict] = {}
        for (dec, ev), rsig in zip(report.classified_items, report.routing.routed_signals):
            g = str(dec.article.get("guid") or "")
            if g:
                out[g] = _v2_record_payload(ev, rsig)
        return out
    except Exception as exc:  # noqa: BLE001 — shadow must never impact v1
        state["pipeline_v2_shadow_error"] = f"{type(exc).__name__}: {exc}"[:200]
        print(f"  [v2 shadow] failed (v1 unaffected): {type(exc).__name__}: {exc}")
        return {}


def _run_v2_live(
    cfg: dict,
    state: dict,
    all_articles: list[dict],
    guid_new: list[dict],
    vote_out: str,
    session_key: str,
    now: datetime,
    hold: str = "",
) -> dict:
    """Run 4-layer pipeline v2 as the primary W3 scorer (``rss_pipeline_v2: live``).

    A non-empty *hold* (see ``w3_session_target``) scores and logs, writes
    no vote and no risk_off, still withdraws, and forces ``v2_active_vote``
    to ""."""
    _ensure_repo_on_path()
    from src.news.pipeline import (  # noqa: PLC0415
        SignalRouter,
        load_market_snapshot,
        load_pipeline_config,
        write_risk_off_signal,
    )

    mode = cfg.get("discord_mode", DEFAULT_DISCORD_MODE)
    # v1's EMA and v2's, or two router policies, are different scales. Read the
    # stored mode and policy before this pass stamps them: only a pass already
    # live on this SignalRouter.POLICY_VERSION keeps session_net.
    was_live = (state.get("pipeline_v2_mode") == "live"
                and state.get("pipeline_v2_policy") == SignalRouter.POLICY_VERSION)
    state["pipeline_v2_mode"] = "live"
    state["pipeline_v2_policy"] = SignalRouter.POLICY_VERSION
    state["last_fetched"] = len(all_articles)
    state["last_new"] = len(guid_new)

    if was_live:
        prev_net = _session_net(state, session_key)
    else:
        prev_net = 0.0
        state["session_net"] = 0.0
        state["session_peak"] = 0.0
        state["v2_active_vote"] = ""
        withdraw_w3_vote(vote_out, session_key)  # quiet pass skips withdraw once both are empty
    # Snapshot the standing vote before a hold clears it, so this pass's
    # router sees the same active vote master would. The value stored
    # afterwards is still forced to "" while held.
    active_vote = str(state.get("v2_active_vote") or "")
    if hold:
        state["v2_active_vote"] = ""

    if not guid_new:
        state["last_dup_stories"] = 0
        if prev_net != 0.0 or active_vote:
            p_cfg = load_pipeline_config(cfg.get("filter_config") or None)
            router = SignalRouter(p_cfg)
            routing = router.route_batch(
                [],
                prev_session_net=prev_net,
                active_vote_direction=active_vote,
                interval_minutes=float(cfg.get("interval_minutes", 30)),
            )
            state["session_key"] = session_key
            state["session_net"] = routing.session_net
            # A hold already forced v2_active_vote to "". Do not write the
            # router's direction back over that clear.
            if not hold:
                state["v2_active_vote"] = (
                    "" if not active_vote else (routing.vote_direction or ""))
            if not routing.vote_direction and withdraw_w3_vote(vote_out, session_key):
                print(
                    f"  VOTE WITHDRAWN: session net {routing.session_net:+.2f} "
                    f"decayed below withdraw threshold -> removed W3 vote"
                )
        state["last_check"] = now.isoformat(timespec="seconds")
        return state

    pipe = _build_v2_pipeline(cfg, state)
    market = load_market_snapshot(
        cfg.get("signal_path") or "",
        now=now,
        max_file_age_s=pipe.config.router.market_snapshot_max_age_s,
    )

    report = pipe.run(
        guid_new,
        now=now,
        prev_session_net=prev_net,
        active_vote_direction=active_vote,
        market=market,
        emit_risk_off_enabled=bool(cfg.get("emit_risk_off")),
        interval_minutes=float(cfg.get("interval_minutes", 30)),
    )

    _save_v2_clusters(_v2_cluster_state_path(cfg), pipe.dump_state())
    state.pop("pipeline_v2_clusters", None)
    state["pipeline_v2_last_stats"] = report.stats_dict()
    state["last_dup_stories"] = report.l2_duplicate_count
    state = mark_seen(state, report.safe_seen_guids)

    api_error = report.api_error
    if not api_error and report.l3_attempted > 0 and report.l3_succeeded == 0:
        api_error = f"no usable v2 classification in {report.l3_attempted} Gemini response(s)"
    if report.l3_attempted > 0:
        record_scoring_result(state, now, api_error, skipped=report.l3_schema_failures)

    net = report.routing.run_net
    cum = report.routing.session_net
    state["session_key"] = session_key
    state["session_net"] = cum

    peak = float(state.get("session_peak", 0.0))
    if cum > 0 and cum > peak:
        peak = cum
    elif cum < 0 and cum < peak:
        peak = cum
    state["session_peak"] = peak

    recent = list(state.get("recent_runs", []))
    recent.append(net)
    state["recent_runs"] = recent[-3:]

    direction = None if hold else report.routing.vote_direction
    if not api_error or direction or hold:
        state["v2_active_vote"] = direction or ""

    scored_compat = [
        {"article": dec.article, "score": _v2_legacy_score_dict(ev, rsig)}
        for (dec, ev), rsig in zip(report.classified_items, report.routing.routed_signals)
    ]

    log_path = cfg.get("news_log_path")
    if log_path and report.classified_items:
        records = [
            rss_news_log.build_record(
                dec.article,
                _v2_legacy_score_dict(ev, rsig),
                scored_at=now,
                session=session_key,
                run_net=net,
                session_net=cum,
                run_scale=1.0,
                v2=_v2_record_payload(ev, rsig),
            )
            for (dec, ev), rsig in zip(report.classified_items, report.routing.routed_signals)
        ]
        if not rss_news_log.append(log_path, records):
            print(f"  news history append failed: {log_path}")

    if log_path and report.raw_outcomes:
        raw_path = rss_news_log.default_raw_path(log_path)
        raw_records = [
            rss_news_log.build_raw_record(
                item["article"],
                scored_at=now,
                session=session_key,
                pipeline_stage=item["pipeline_stage"],
                source_tier=item.get("source_tier", 3),
                drop_reason=item.get("drop_reason", ""),
                cluster_id=item.get("cluster_id", ""),
                dup_method=item.get("dup_method", ""),
                similarity=item.get("similarity"),
                matched_title=item.get("matched_title", ""),
                v2_action=item.get("v2_action", ""),
                v2_category=item.get("v2_category", ""),
                v2_direction=item.get("v2_direction", ""),
                v2_materiality=item.get("v2_materiality", 0),
            )
            for item in report.raw_outcomes
        ]
        if not rss_news_log.append(raw_path, raw_records):
            print(f"  raw news archive append failed: {raw_path}")

    emb_note = f"emb={report.embedder_used}"
    if report.embedder_fallback_reason:
        emb_note += f" fb={report.embedder_fallback_reason[:60]}"
    print(
        f"  [v2 live] in={report.input_count} -> L1={report.l1_kept_count} "
        f"-> L2={report.l2_unique_count} ({report.l2_duplicate_count} dups) "
        f"-> L3={report.l3_succeeded}/{report.l3_attempted} -> L4_pass={report.passed_count} "
        f"| run={net:+.2f}, session={cum:+.2f} -> vote: {direction or 'none'} "
        f"| {emb_note} ({report.elapsed_ms:.0f}ms)"
    )
    for (dec, ev), rsig in zip(report.classified_items, report.routing.routed_signals):
        title = str(dec.article.get("title") or "").replace("\n", " ")[:60]
        print(f"    L4 {rsig.action} M{ev.materiality} T{ev.source_tier} {ev.direction} "
              f"{rsig.weighted_score}/{rsig.full_score} {rsig.reject_reason} {title}")
    if report.reweight_delta:
        print(f"    reweight {report.reweight_delta:+.4f}")
    state["v2_partial"] = [
        {"title": c.representative_title[:80], "direction": c.classified_direction,
         "materiality": c.classified_materiality, "tier": c.source_tier,
         "outlets": c.breadth_count(), "weight": c.applied_weight, "full": c.full_weight}
        for c in pipe.clusterer.active
        if c.routed and abs(c.applied_weight) < abs(c.full_weight)
    ][:10]
    if api_error:
        print(f"  ⚠ Gemini API error: {api_error}")

    vote_written = False
    if direction and vote_out:
        try:
            write_regime_vote = _get_write_regime_vote()
            write_regime_vote(vote_out, direction, session_key, source="W3")
            vote_written = True
            print(f"  VOTE WRITTEN: {direction} for {session_key} -> {vote_out}")
        except Exception as e:  # noqa: BLE001
            print(f"  vote write failed: {type(e).__name__}: {e}")
    elif not direction and not api_error and withdraw_w3_vote(vote_out, session_key):
        print(f"  VOTE WITHDRAWN: session net {cum:+.2f} back under threshold -> removed W3 vote")

    if (
        not hold
        and cfg.get("emit_risk_off") is True
        and cfg.get("signal_path")
        and report.routing.risk_off_event is not None
    ):
        try:
            payload = write_risk_off_signal(
                cfg["signal_path"], report.routing.risk_off_event, now=now
            )
            print(f"  RISK_OFF WRITTEN: {payload['reason']} -> {cfg['signal_path']}")
        except Exception as e:  # noqa: BLE001
            print(f"  risk_off write failed: {type(e).__name__}: {e}")

    alert_note = None
    if report.routing.discord_alerts:
        top = report.routing.discord_alerts[0].event
        alert_note = f"[{top.category} M{top.materiality} T{top.source_tier}] {top.summary_one_line}"

    def post(note=None):
        final_note = note or hold or alert_note
        return post_discord_embed(
            cfg["discord_webhook_url"], direction, net, scored_compat,
            session_net=cum, session_peak=peak,
            recent_runs=state["recent_runs"], note=final_note,
            api_error=api_error, total_fetched=len(guid_new),
        )

    _post_run_discord(
        state, mode, post, hold=hold, api_error=api_error,
        vote_key=f"{session_key}:{direction}" if vote_written else "",
    )

    state["last_check"] = now.isoformat(timespec="seconds")
    state["last_net_score"] = net
    state["last_articles_scored"] = len(report.classified_items)
    return state


class _NoRunLog:
    """Stand-in when src/news/bridge_runs.py cannot be loaded."""
    result = ""
    exit_code = None

    def fail(self, error):
        pass

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _run_recorder(bridge_dir, workflow: str):
    """``bridge_runs.run_recorder`` (runs/<W>.jsonl for the dashboard's
    工作流程 view), loaded by file path like ``_get_write_regime_vote``.
    Bookkeeping only — a load failure degrades to a no-op."""
    try:
        import importlib.util
        mod_path = Path(__file__).resolve().parents[2] / "src" / "news" / "bridge_runs.py"
        spec = importlib.util.spec_from_file_location("bridge_runs", mod_path)
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod.run_recorder(bridge_dir, workflow)
    except Exception as e:  # noqa: BLE001
        print(f"  run log unavailable: {type(e).__name__}: {e}")
        return _NoRunLog()


def main() -> int:
    ap = argparse.ArgumentParser(description="W3 RSS+Gemini news scorer")
    ap.add_argument("--settings", required=True, help="path to settings.yaml")
    ap.add_argument("--vote-out", default=None,
                    help="regime_vote.json output path (overrides settings)")
    ap.add_argument("--state", default=None,
                    help="state file path (overrides settings)")
    ap.add_argument("--news-log", default=None,
                    help="per-article JSONL history (default: news.rss_news_log, "
                         "else <state dir>/news/news_log.jsonl)")
    ap.add_argument("--once", action="store_true", help="single check then exit")
    ap.add_argument("--loop", action="store_true",
                    help="poll continuously at rss_interval_minutes")
    ap.add_argument("--force-fire", metavar="DIRECTION",
                    choices=["bullish", "bearish"],
                    help="force a vote write (pipeline test) and exit")
    ap.add_argument("--discord-webhook",
                    default=os.environ.get("NEWS_DISCORD_WEBHOOK") or None)
    args = ap.parse_args()

    settings = load_settings(args.settings)
    cfg = get_news_config(settings, discord_webhook=args.discord_webhook)
    gap = override_gap((settings.get("news") or {}).get("rss_feeds"))
    if gap:
        print(f"WARNING: {gap}")

    vote_out = args.vote_out or settings.get("news", {}).get("regime_vote_path", "")
    state_path = args.state or cfg["state_file"]
    cfg["state_file"] = state_path
    cfg["news_log_path"] = (args.news_log or cfg["news_log_file"]
                            or rss_news_log.default_path(state_path))

    if not cfg["gemini_api_key"] and not args.force_fire:
        print("ERROR: ai.google_api_key not set in settings.yaml")
        with _run_recorder(Path(state_path).parent, "W3") as run:
            run.exit_code = 1
            run.fail("ai.google_api_key not set in settings.yaml")
        return 1

    if args.force_fire:
        direction = "trending-up" if args.force_fire == "bullish" else "trending-down"
        if vote_out:
            write_regime_vote = _get_write_regime_vote()
            now = datetime.now(_TZ_TAIPEI)
            write_regime_vote(vote_out, direction, night_session_key(now), source="W3-manual")
            print(f"  FORCE VOTE: {direction} -> {vote_out}")
        else:
            print("ERROR: no --vote-out or news.regime_vote_path configured")
            return 1
        if cfg["discord_mode"] in ("changes", "all"):
            post_discord_embed(cfg["discord_webhook_url"], direction, 99.0, [])
        return 0

    state = load_state(state_path)
    log_dir = Path(state_path).parent

    if args.loop:
        interval = cfg["interval_minutes"] * 60
        print(f"looping every {cfg['interval_minutes']}m")
        while True:
            now = datetime.now(_TZ_TAIPEI)
            state = _recorded_pass(cfg, state, vote_out, state_path, now=now)
            append_log(log_dir / LOG_NAME, _loop_log_line(now, state))
            time.sleep(interval)
    else:
        state = _recorded_pass(cfg, state, vote_out, state_path)

    return 0


def _loop_log_line(now: datetime, state: dict) -> str:
    """One rss_scorer.log line."""
    hold = w3_session_target(now)[1]
    body = (f"scored {state.get('last_articles_scored', 0)} | "
            f"net {state.get('last_net_score', 0):+.2f}"
            + (f" | held: {hold}" if hold else ""))
    return f"{now:%Y-%m-%d %H:%M:%S} TPE | {body}"


def _recorded_pass(cfg: dict, state: dict, vote_out: str, state_path: str,
                   now: datetime | None = None) -> dict:
    """One scoring pass + state save, logged to runs/W3.jsonl.  A pass
    whose Gemini scoring failed (error_streak went up) is a failed run
    even though the process itself carries on.

    ``now`` is computed once and passed to ``check_once`` so a test can pin
    the clock the session key and the hold decision use."""
    now = now or datetime.now(_TZ_TAIPEI)
    with _run_recorder(Path(state_path).parent, "W3") as run:
        before = int(state.get("error_streak") or 0)
        run_cfg = dict(cfg, state_file=state_path)
        state = check_once(run_cfg, state, vote_out, now=now)
        save_state(state_path, state)
        run.exit_code = 0
        session_key, hold = w3_session_target(now)
        net = float(state.get("session_net") or 0)
        net_text = f"{net:+.2f}"
        # A quiet rollover during a hold never adopts the new key, so the
        # figure still in session_net belongs to the previous session.
        # Label only; the stored value the vote path reads stays put.
        stored_key = state.get("session_key")
        if hold and stored_key and stored_key != session_key and "session_net" in state:
            net_text += " (carried)"
        run.result = (f"fetched {state.get('last_fetched', '-')} | "
                      f"new {state.get('last_new', '-')} | "
                      f"scored {state.get('last_articles_scored', 0)} | "
                      f"net {net_text}"
                      + (f" | held: {hold}" if hold else ""))
        if state.get("fetch_status") == "failed":
            n_fail = int(state.get("feeds_failed") or 0)
            brief = _feed_error_brief(state.get("last_feed_errors"))
            run.fail(f"all {n_fail} feeds failed: {brief}".rstrip(": "))
        elif int(state.get("error_streak") or 0) > before:
            run.fail(str(state.get("last_error") or "scoring failed"))
    return state


if __name__ == "__main__":
    sys.exit(main())
