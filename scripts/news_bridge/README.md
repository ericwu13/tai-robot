# News bridge scripts

Standalone (stdlib-first) bridge scripts that feed the bot's news framework.
Each is fired by an n8n workflow (`n8n/*.json`, import into the local n8n
instance) but runs fine from a plain shell too.  Full framework design:
`docs/news_framework_n8n_setup.md`.

| # | Script | Cadence | Output |
|---|--------|---------|--------|
| W1 | `calendar_bridge.py` | daily 10:00 TPE | `events.json` (auto-fetches official Fed FOMC, US BLS CPI/NFP/PPI, US BEA PCE/GDP, Nasdaq Tier-1 AI/semi earnings, TAIFEX monthly settlement via `config/calendar_sources.yaml`, merged with `calendar_source.json` manual overrides) + `calendar_state.json` fetch-health sidecar + `release_forecasts.jsonl` (market forecast and previous value of each upcoming US release, from the Forex Factory weekly feed; research and dashboard only). Never refreshes `updated_at` when all remote sources fail |
| W2 | `crossmarket_monitor.py` | every 2 min (08:00–05:00 TPE) | `signal.json` circuit breaker + `regime_vote_w2.json` + `crossmarket_history_YYYYMM.jsonl` |
| W3 | `rss_scorer.py` | every 30 min | `regime_vote_w3.json` (RSS + Gemini sentiment); every scored article appended to `news/news_log_YYYYMM.jsonl` (one file per month, never trimmed; a pre-split `news_log.jsonl` is still read) beside the state file (`--news-log` / `news.rss_news_log` override) — shown in the dashboard's 新聞訊號 view. Discord: `news.rss_discord` (default `errors`: only when Gemini scoring starts failing / recovers; `all` = legacy per-run embed). Failures persist as `error_streak`/`last_error` in the state file, which the dashboard, GUI regime tab and `check_bridge` read |
| W4 | `chips_monitor.py` | daily 16:15 TPE | `regime_vote_w4.json` (institutional money flow) |
| W5 | `n8n/W5_manual_tap.json` (webhook, no script) | on tap | `signal.json` via `crossmarket_monitor.py --force-fire` |

W3 vote and shadow score (v1): `regime_vote_w3.json` stands while that
session's score is past ±1.5. A run whose scoring succeeded and ends
back under it removes the vote for the session just scored (a
`W3-manual` vote, or a vote for another session, is left alone).
`news.rss_shadow_score: true` adds a research-only shadow score (publish
time + W2 market moves, "not yet priced in"), logged beside the live score;
it never votes.

### W3 Pipeline v2 (4-layer funnel, default `live`)

`news.rss_pipeline_v2` defaults to `"live"` (4-layer funnel owns W3 scoring,
`regime_vote_w3.json`, and `news_log_YYYYMM.jsonl`). Setting `"off"` gives an
instant 1-line rollback to legacy v1, and `"shadow"` runs v2 beside v1 without
affecting votes/signals:

- **Layer 1 (`src/news/pipeline/prefilter.py`)** — URL canonicalization,
  multi-pass media prefix/suffix stripping, source tiering (Tier 1/2/3), and
  hard regex rules in `config/news_filter.yaml` dropping blocked forums,
  Investing.com microcap templates, TAIFEX admin notices, pure price recaps
  (unless protected by causal catalyst keywords), and off-topic items.
- **Layer 2 (`src/news/pipeline/dedup.py`)** — 3-stage incremental
  deduplication (URL / title key / 64-bit SimHash → 1–4h sliding-window
  O(k) centroid clustering via Gemini `batchEmbedContents` with automatic
  pure-Python lexical fallback → 4–48h cross-day archive for fact-delta
  context). Cluster state is stored in a sibling sidecar
  `rss_pipeline_v2_state.json` next to `rss_state_file` so
  `rss_scorer_state.json` stays lean for dashboard/monitor polling.
- **Layer 3 (`src/news/pipeline/classifier.py`)** — Calls Gemini only on new
  event representatives (plus unrouted Tier 3 clusters upgraded to Tier 1/2),
  enforcing a strict fail-closed 12-field JSON schema over 4 whitelisted
  catalyst categories (`MACRO_RATES`, `AI_SUPPLY_CHAIN`,
  `GOVERNANCE_REGULATORY`, `CREDIT_FLOWS`, else `DROP`).
- **Layer 4 (`src/news/pipeline/router.py`)** — Enforces the 5-condition
  release gate, source-tier authority (Tier 3 alone cannot trigger votes),
  one floor (`classifier.min_materiality_pass` = 4; no same-day price in routing
  or weight). Weight = sign x (M/5) x tier_weight (1.0/0.85/0.35) x
  min(1, 0.5+0.5*(b-1)/3) by distinct outlets; both sides vote at session net ≥ 0.85, and 10h EMA + `0.45` withdrawal
  hysteresis (including decay/withdrawal on 0-article runs). Opt-in
  `news.rss_emit_risk_off: true` allows Tier 1/2 M4+ market-confirmed bearish
  shocks to write `signal.json` (`severity: "high"`).
- **Raw RSS archive (always kept)**: live v2 passes append 100% of finalized
  raw articles (including Layer-1 dropped and Layer-2 deduplicated items with
  their audit stage/reason) to `<news_dir>/raw/raw_news_YYYYMM.jsonl` (never
  mixed into Dashboard `news_log_YYYYMM.jsonl`, directly readable by
  `replay_news_pipeline.py` and `backfill_news_v2.py`).
- **Offline replay benchmark**:
  `python scripts/news_bridge/replay_news_pipeline.py --log <news_log.jsonl>`
  or `--xml tests/fixtures/news/*.xml`.
- **Historical Dashboard backfill** (preserves untouched v1 logs in
  `backup_v1_<ts>/` and seeds `raw/raw_news_YYYYMM.jsonl`, resumable JSONL
  cache, optional `--bots-dir data/live` for zero-look-ahead TXF/TMF confirm):
  `python scripts/news_bridge/backfill_news_v2.py --settings settings.yaml --dry-run`
  and `--bots-dir data/live --in-place --update-state`.

(W5 is the human-confirmation tap: a Discord link opens the n8n webhook,
which fires a *signal*, not a vote.  It was historically numbered "W4" —
if your n8n instance still shows a workflow named "W4 Manual tap", rename
or delete it there; the W4 slot belongs to the chips monitor.)

## W2 — 跨市場 cross-market monitor (`crossmarket_monitor.py`)

Two symbol tiers, and one quorum gate on top of both:

| Tier | Symbols | May write `signal.json`? |
|------|---------|--------------------------|
| signal | `SOXX` ±2.5%, `TSM` ±3.5%, `QQQ` ±2.0% | yes — downside only, **and only with the vote quorum** |
| alert | `ASML.AS` ±3.0%, `^STOXX50E` ±2.0%, `NQ=F` ±1.5%, `^N225` ±2.0%, `^KS11` ±2.0%, `^HSI` ±1.5%, `^TWII` ±1.5%, `000001.SS` ±1.5% | never — Discord alert only, both directions |

Every symbol in both tiers carries its own (looser) **vote** thresholds and
counts toward the quorum: `risk_off` is written only when ≥ `VOTE_MIN_SYMBOLS`
(2) fresh symbols breach their vote thresholds down and none breaches up.  A
single signal-tier breach with no quorum posts the alert and writes nothing
(dedup key `signal-alert-down:<us_date>`, deliberately separate from
`down:<us_date>` so it can never suppress a later real fire).

Upside never auto-writes anything, in either tier — entering a position
always needs the human tap.

## Regime votes in one paragraph

Vote files live next to `news.regime_vote_path` (settings.yaml), one per
source: `regime_vote.json` → `regime_vote_w2.json` / `_w3` / `_w4`.  At
classification time (~04:58 TPE) the regime state machine reads every
valid, non-expired vote; votes that agree with the raw technical
classification and **meet that direction's quorum** skip one night of
hysteresis confirmation.  Votes are **deleted after every classification
pass**, directions are only `trending-up` / `trending-down` (no neutral —
an uncertain source writes nothing), and `expires_after_session` must
equal the night being classified (`"YYYY-MM-DD|NIGHT"`, open-date
convention, 05:00 boundary).

Two gates sit between a vote file and a strategy swap:

- **Asymmetric quorum** (`regime.vote_quorum_up` = 2,
  `regime.vote_quorum_down` = 1): going long on external evidence is the
  expensive mistake, so it takes two sources; confirming a down read
  early is cheap and protective, so one is enough.  Conflict-cancel in
  the range-bound probe is unchanged and absolute — ANY opposing vote
  kills it, quorum or not.
- **Per-source age gate** (`news.nightly_vote_max_age_h`, default
  `{W2: 4.0}`): the writer stamps `fired_at`, and a vote older than its
  source's limit at read time is consumed with the rest but never shown
  to the classifier.  W2 fires during the US session and the nightly lane
  reads it ~20 h later at the END of the session it named; W2's edge
  lives in the ~4 h after the fire.  Sources not listed have no limit.
- **W2 hot-lane admit** (`news.w2_hot_lane_enabled`, default `false`;
  `news.w2_hot_lane_admit_max_age_h`, default `4.0`): when the flag is
  on, a W2 write that is still inside the admit window is stamped
  `admitted_at` on `regime_vote_w2.json`.  Nightly classify then keeps
  that W2 even if wall-clock age at ~04:58 exceeds the 4h TTL.
  Admit is a sidecar stamp only — it does not consume other stems,
  does not run classify, and does not mean the bot deployed.

## W4 — 籌碼 chips monitor (`chips_monitor.py`)

Turns the daily TAIFEX 三大法人 report into a regime vote.  Based on the
NTNU study (外資 is the only institution with 5/5 significant predictive
metrics) and a TEJ backtest over 2016-01 – 2025-10.

### Data sources

- **TAIFEX OpenAPI** `MarketDataOfMajorInstitutionalTradersDetailsOfFuturesContractsBytheDate`
  — filtered strictly to `商品名稱 == "臺股期貨"` (excludes 小型臺股期貨
  and options) and `身份別` starting with `外資`.  The net-OI field
  (`多空未平倉口數淨額`) covers **all delivery months combined** — the
  dataset has no near/far-month split.  Data posts ~15:30 TPE; on
  weekends/holidays the API keeps serving the last trading day, so the
  row date is checked against the requested trade date and a mismatch is
  a no-op.
- **TWSE BFI82U** (三大法人買賣金額統計表) — 外資 equity net buy/sell in
  NTD (買賣差額, rows starting with 外資 summed).  Used only as a
  contradiction check.  Note: this deviates from the original spec's T86
  endpoint on purpose — T86 is a **per-stock** report with no
  market-level 外資 row; BFI82U is the aggregate NTD table.

### Signal logic (`compute_chips_direction`)

The futures signal is the **day-over-day CHANGE in 外資 TX net OI (ΔOI)**,
never the level: 外資 carry a permanent structural hedge short (~-80,000
contracts), so the level clears every threshold in the short direction
every single day and can never turn positive.  Yesterday's OI comes from
the `.chips_state.json` sidecar next to the vote file; a baseline older
than 5 calendar days is discarded (a stale Δ silently inflates across
the gap).

1. No OI baseline within 5 calendar days → no vote (ΔOI undefined);
   today's OI is still recorded so the next pass has a baseline.
2. `|ΔOI| < 1,000` contracts → no vote (hysteresis band).
3. ΔOI direction vs equity flow contradiction (equity |flow| > 5 bn NTD
   in the *opposite* direction) → no vote — 外資 adding shorts on a day
   they net-bought equities is a hedge adjustment, not a directional
   view.
4. `|ΔOI| >= 5,000` → vote on the sign of ΔOI.
5. `1,000 <= |ΔOI| < 5,000` → vote only when the 外資 equity flow points
   the *same* way (> 5 bn NTD — active cash-market confirmation).

If TWSE is unreachable the contradiction check can't run and the script
conservatively writes **no vote**.  On every no-vote outcome any stale
`regime_vote_w4.json` is deleted.  Today's OI is recorded in the sidecar
even on no-vote days so tomorrow's ΔOI has its baseline.

### Running

```bash
# normal daily run (what the n8n Execute Command node does)
python scripts/news_bridge/chips_monitor.py --base-path C:/n8n-bridge/regime_vote.json

# inspect the decision without writing/deleting anything
python scripts/news_bridge/chips_monitor.py --base-path C:/n8n-bridge/regime_vote.json --dry-run

# re-run a specific trade date
python scripts/news_bridge/chips_monitor.py --base-path C:/n8n-bridge/regime_vote.json --date 20260814

# resolve the base path from settings.yaml instead
python scripts/news_bridge/chips_monitor.py --settings settings.yaml
```

An empty/unset `regime_vote_path` (votes disabled) exits cleanly with no
work.  Liveness: one line per run is appended to `chips_monitor.log`
next to the vote file (same self-trimming pattern as W2/W3).

### n8n setup

Import `n8n/W4_chips_vote.json`: cron 16:15 TPE weekdays → two HTTP
probe nodes (TAIFEX + TWSE, continue-on-fail — they exist so raw API
responses are visible in the execution log) → Execute Command running
`chips_monitor.py`.  The script does its own fetching and error
handling, so probe failures never block the run.

## The 新聞訊號 bot (simulation)

`NewsSignalStrategy` (sleeve `news_signal_paper` in `portfolio.example.yaml`)
is the one trading strategy named 新聞訊號. It reads price only: 3 minutes
after 08:30 and 10:00 New York time it follows a move of at least half the
average hourly range, for 30 minutes. It does not read W1-W5, and they do not
read it. Every check, traded or not, is a `CHECK` row in its `decisions.csv`.

W1-W4 keep what is needed to test their signals against it later:

| Source | History, never trimmed |
|---|---|
| W1 | `release_forecasts.jsonl`: `release_at`, `forecast`, `previous`, `recorded_at`. For one release use the last line. The actual value is not in the feed; look it up afterwards |
| W2 | `crossmarket_history_YYYYMM.jsonl`: every pass, % change of each symbol with a fresh quote (about 3 MB a month) |
| W3 | `news/news_log_YYYYMM.jsonl` and `news/raw/raw_news_YYYYMM.jsonl`: every article, with `published_at` |
| W4 | `chips_history.jsonl` |

### W3 score outcomes (record-only)

`python run_bot_cli.py news-outcome --config portfolio.yaml --news-log <state dir>/news/news_log.jsonl [--month YYYY-MM] [--bars-dir DIR]`
compares each W3 score with the price move of the first TAIFEX day session
after its target night, from that session's open to its close
(`src/scorecard/news_outcome.py`). It writes only
`<parent of log_dir>/scorecards/news_outcome/YYYY-MM.json`, one file per
month of target sessions, and changes no score, threshold or vote.

- A score after the night's 04:58 classification, or a day whose 1-minute
  bars do not reach both the open and the close, is `not_checked`. Neutral
  scores are counted and not judged. A zero move is `not_matched`.
- `session_net` is judged once per session by the sign of the last value
  logged at or before 04:58, with no vote threshold applied.
- `target_night` in the same file is a separate diagnostic over the target
  night itself.

## Dashboard files (display-only)

Written for the web dashboard (`scripts/dashboard/`); nothing reads them
back into a vote or signal, and a failed write never fails a pass.

| File (in the bridge dir) | Writer | Dashboard |
|---|---|---|
| `crossmarket_quotes.json` | W2, every pass | 新聞訊號 → W2 跨市場報價 strip |
| `release_forecasts.jsonl` | W1, daily | 新聞訊號 → 新聞訊號機器人 (coming releases) |
| `.chips_state.json` → `daily` | W4, decision passes | 新聞訊號 → W4 籌碼 panel |
| `runs/W1.jsonl` … `runs/W5.jsonl` | every bridge entry point (`src/news/bridge_runs.py`; W5 = `crossmarket_monitor --force-fire`) | 工作流程 view (status, last run, host) |

Bridges on an older checkout write none of these; the dashboard then
falls back to each bridge's own `last_check` / `last_result` stamps.
