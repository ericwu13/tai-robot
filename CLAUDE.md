# tai-robot - Taiwan Futures Trading Bot

## Project Overview
Trading bot for Taiwan futures using Capital API (SKCOM) v2.13.57.
Two API approaches: DLL-based (ctypes via SKDLLPython.py) and COM-based (comtypes for KLine).

## Security Constraints (ALWAYS FOLLOW — non-negotiable)
- Never hardcode channel IDs or role IDs in source files. They belong only in `settings.yaml` (which is gitignored). `settings.example.yaml` has empty placeholder fields.
- Never push channel IDs, role IDs, or any Discord credentials to git.

## Model Preferences
- **Debugging / investigation / root-cause tasks**: Fable (subagent `model: fable`)
- **Implementation / code writing / bug fixes**: Opus (subagent `model: opus`)
- When a task involves both, use Fable to diagnose first, then hand off to Opus to implement.
- If a Fable subagent fails with a usage-credit error, re-run it with `model: opus` and say so in the report.
- Agent and skill files name models only by alias (`fable`, `opus`), never by version, so a model upgrade needs no edits: each alias follows the version Claude Code currently maps it to. To hold a specific version instead, add `"env": {"ANTHROPIC_DEFAULT_FABLE_MODEL": "<model id>"}` (or `ANTHROPIC_DEFAULT_OPUS_MODEL`) to `.claude/settings.json`. CI workflows pin their own model IDs.

## Which skill / agent (interactive sessions)
Skills in `.claude/skills/` and agents in `.claude/agents/` load automatically; you don't need to name them. Pick by symptom. CI workflows (`claude-review`) follow their own prompts, not this table.

| Symptom or ask | Use |
|---|---|
| bot stopped trading / went quiet / "is it running?" / HUNG, CRASHED | `bot-status` |
| bot alive but idle or flat, regime or strategy swap didn't happen | `regime-health` |
| vote or news signal missing at the source, W1–W4 silent | `bridge-health` |
| crash, traceback, "anything scary in the logs?" | `log-scan`, then `debug` |
| live bug the owner wants root-caused and fixed now | `debug` |
| a GitHub issue / bug_report zip | `issue-triage` → `validate-findings` (`skeptic` agent) → `fix-pr` (`fixer` agent) |
| deploy / restart / stop a bot | only when the user types `/deploy` (never picked automatically), then `deploy-check` |
| wiring looks wrong, Discord silent, votes never read | `deploy-check` |
| weekly evolution silent or never PASSes | `evo-debug` |
| new strategy, backtest, historical bars | `strategy-research` |
| daily / weekly health digest | `daily-review`, `weekly-review` |
| shell on Steven | `tailscale-ssh` (only when a person's own message allows it) |
| cold start, which checkout or host | `start-here` |

Claude Code only: never deploy, restart or stop a bot (or write a `STOP` file) unless the user explicitly ran `/deploy` for it; otherwise say what you found and suggest `/deploy`. Other agents (Grok bots, Selina, Cursor) keep following their own instructions and can still read `.claude/skills/deploy/SKILL.md` directly.

Real-order modes, merges, tags, releases (and their Discord notice) and dashboard control actions need Eric's explicit yes (relayed via Selina for agents), not just the session user's. `.claude/settings.json` makes Claude ask before the matching commands (push to master, tag, merge, release, `/api/control`, `deploy --mode auto`). Those prompts are a reminder, not a security boundary: a command written another way won't match, so the rule above still applies.

## Testing
- Run tests with: `python -m pytest tests/ -x -q`
- All tests must pass before merging or shipping a release.

## Change & review contract
One set of rules for authors, reviewers and agent skills. Goal: 我們不可能一直防呆，而是要訂好合理的規則 — reasonable rules, not foolproofing.
- A change must be at least as safe as master. One clear rule ("use X when valid, otherwise the existing safe behaviour") beats a branch per scenario. Docs, skills and prompts follow the same rule: fold a new rule into the existing line it refines (merge, generalize, trim) instead of appending a new one, and grep the whole file and related docs/skills for the term it changes so every hit agrees or scopes itself.
- Severity: **P1** = can lose money, send a wrong/duplicate order, or crash/hang a live bot. **P2** = wrong behaviour/state with a realistic trigger, or less safe than master. **P3** = minor, cosmetic, test gaps — no commit required; list under "Known gaps".
- Evidence bar: a finding needs a trigger seen in logs/data/an incident, or a traced path through the real control paths (deploy, STOP, CONTROL reconnect/set-mode, restart, broker callbacks; headless live bots only: a trigger that needs a GUI step we don't do, such as a manual GUI CLOSE or flatten, is out of scope, not fixed). No "unsure / may be by design" findings.
- Reply to each finding with `Fixed in <sha>`, `Won't fix: <rule or evidence>`, or `Needs owner`. A policy choice (what the bot should do when X) goes to the owner as ONE question with options, before coding.
- Every PR body: Root cause / The fix / Tests / Known gaps / Rollout (settings keys that override a new default, persisted state crossing the upgrade, restart needed — or "none"). A docs, skills or prompts PR also states its net line change.
- Tests that reach a wall-clock gate (weekend pause, holiday, session window) pass a fixed `now`. A change to which recorded snapshot or event a reader accepts traces how often the writer records and when its latch resets, and is tested through the real writer and reader across at least 3 consecutive days without restart, plus a rebuild after later recorded values change, master vs head. A test that also fails on origin/master is fixed first in its own PR, never footnoted.

## Release Process
Release steps (version bump, tag, notes, exe build, GitHub release, Discord) run only after Eric has merged the PRs and there is an explicit release yes from Eric (relayed via Selina for agents). Agents never merge, tag, publish, or post to Discord on their own.
- Bump `version.py`, write bilingual release notes (繁體中文 + English), build the exe via `build_release.py`, create the GitHub release, upload assets, and send the Discord notification.
- The Discord notification reads from the GitHub release body — no local file lookup.

## Build & Test
```bash
pip install pyyaml keyring comtypes holidays
pytest tests/ -x          # run full test suite
python test_connection.py  # DLL-based quote connection GUI
python test_kline.py       # COM-based KLine history GUI
```

## Key Paths
- SDK wrapper: `CapitalAPI_2.13.57/CapitalAPI_2.13.57_PythonExample/SKDLLPythonTester/SKDLLPython.py`
- SDK DLLs: `...SKDLLPythonTester/libs/SKCOM.dll`
- SDK reference examples: `CapitalAPI_2.13.57/CapitalAPI_2.13.57_PythonExample/PythonExample/`
- App source: `src/` (config, gateway, market_data, strategy, execution, risk, logging_, utils)
- Tests: `tests/`
- Config: `settings.yaml` (gitignored, has credentials), `settings.example.yaml` (template)

## Architecture
- EventBus: thread-safe queue pub/sub, DLL callbacks enqueue, main thread dispatches
- ConnectionManager: Login -> Reply(0) -> Quote(1) -> ProxyOrder(4) -> LoadCommodity
- BarBuilder: ticks -> time-aligned OHLCV bars
- Strategy: AbstractStrategy plugin interface with on_bar() returning Signal
- ExecutionEngine: paper/semi_auto/full_auto modes with risk gate
- Indicators: pure functions (sma, ema, rsi, macd, bollinger_bands)

## Capital API - DLL Approach (test_connection.py)
- SK class is fully static, callbacks via OnXxx(handler) pattern
- Connection sequence: Login -> ManageServerConnection(id,0,0) -> (id,0,1) -> (id,0,4)
- 77 exported DLL functions - KLine functions are NOT exported
- authority_flag: 0=prod, 1=test+prod, 2=test only

## Capital API - COM Approach (test_kline.py)
- Required for KLine historical data (RequestKLineAMByDate, OnNotifyKLineData)
- COM registration: `regsvr32 SKCOM.dll` and `regsvr32 CTSecuritiesATL.dll` (run as admin)
- Must use `comtypes` package (not win32com - ProgIDs not registered)
- MUST use `SKCenterLib_LoginSetQuote(uid, pwd, "Y")` instead of plain Login - the "Y" flag enables quote service
- Create COM objects at MODULE level before Tkinter mainloop (not inside methods)
- Register event handlers at module level with `comtypes.client.GetEvents(obj, handler)` - do NOT specify event interface param
- Event handler methods must NOT include `this` parameter - comtypes `without_this` strips it automatically
- OnReplyMessage `[out]` param sConfirmCode: return -1 from handler (comtypes handles as return value, not pointer write)
- Connection takes ~15s: Login(~7s) -> Reply(3001) -> Ready(3003)
- KLine types: 0=minute, 4=daily, 5=weekly, 6=monthly. For N-minute bars, use type=0 with minuteNumber=N
- Trade sessions: 0=Full Session, 1=AM Session
- KLine data format: "MM/DD/YYYY HH:MM, Open, High, Low, Close, Volume"
- Data arrives synchronously within RequestKLineAMByDate call
- **Bar timestamp convention**: COM API returns intraday N-min bars labeled by their CLOSE time (e.g. an AM 60-min bar covering 12:45–13:45 arrives as `13:45`). Everywhere else in this codebase (BarBuilder/BarAggregator/`is_last_bar_of_session`/strategies) `bar.dt` is the bar OPEN time. `parse_kline_strings()` auto-detects close-time labels and shifts them to open-time so downstream code sees a single convention. Do NOT undo this normalization without rewriting every consumer.

## Headless CLI (run_bot_cli.py / tai_backtest.exe)
- `run_bot_cli.py deploy|stop|list|status|strategies|backtest` — same live machinery as the GUI: `HeadlessBotApp(BacktestApp)` on a withdrawn Tk root (`src/live/headless_app.py`), so tick/fill/reconnect/session-end code is byte-identical. Pure helpers (parser, DeployRequest builder, STOP file, bot scan) in `src/live/headless.py`. A headless deploy writes `headless.json` (`pid`, `started_at`, and `mode_request: 1` for the dashboard channel) only after `acquire_lock`, and removes it on the way out only when the marker's pid is this process (a refused second instance must not delete the running bot's marker). OSError on that write or remove is logged and does not crash the bot. `started_at` is the process creation time when Windows `GetProcessTimes` can read it. The GUI deploy deletes any `headless.json` once the lock check says the directory is free. The GUI live loop does not poll STOP.
- Packaged EXE (no Python on PATH): the same commands are `tai_backtest.exe <command>` from the install folder. `run_backtest.py` routes a known subcommand to `run_bot_cli.main`; no args, `-h`/`--help`, or an unknown first token stays on the GUI (double-click unchanged). `--detach` child argv is `[exe, subcommand, …]` with no `.py` token. `python run_bot_cli.py` stays the source/oreopie form. Data dirs (`data/live`, STOP, lock, `cli_stdout.log`) use `src/paths.py` `project_root()` — the EXE's install dir, the same place the GUI writes. v2.19.2 shipped the source CLI only; the release note that said headless "ships in this tag" did not make the EXE route those commands.
- `multiprocessing.freeze_support()` runs before Tk import. `src.paths.skips_gui_and_com` (one helper, shared with `runtime_hook_comtypes.py`) is true for a spawn child (`argv[1] == --multiprocessing-fork`) and for `--grid-subprocess-smoke`. Those two exit before `route_argv`, Tk, and COM. A CLI `deploy` still installs the comtypes gen cache.
- Dialog seam: `_deploy_live()` = dialog only → `_deploy_live_from(DeployRequest)`; every prompt on that path goes through `self._confirm(title, msg)` / `self._alert(title, msg)` (GUI: messagebox; headless: `HeadlessPolicy.answer(title)`, unknown title = NO). Adding a new prompt to the deploy/backtest path = use the seam and add its title to `src/live/headless.py`, or the CLI will decline it.
- `semi_auto` is refused headless (needs the order-confirm dialog). Stop = `STOP` file in the bot dir or Ctrl+C → normal `_stop_live()`.
- `mode_override.json` cannot escalate a headless bot to `auto`, `real`, `semi_auto`, or any other live/real-money mode, and a non-string or non-JSON value is refused the same way. `allow_live_override` does not bypass it: the file is renamed to `mode_override.json.refused` (older copies kept as `.refused.N`; removed if the rename fails), a warning is logged, and the current mode stays. If rename and remove both fail, the file is fingerprinted (`mtime_ns`, size, content hash) and that exact file is warned once then ignored until it changes — still never applied. A UTF-8 BOM in front of valid JSON is accepted. A file may still switch to exact `paper` (`PAPER` / ` paper ` do not); a stuck paper file is applied once, then ignored. `deploy --mode auto` is an explicit deploy choice and is unchanged. The GUI hot-swap path is unchanged. Arming the runner flag goes through `arm_headless_file_guard(runner)` (guarded setattr) so a bare fake runner cannot raise. `_check_mode_override` catches `Exception` so a bug there cannot drop the bar.
- `deploy --detach --wait-ready N` spawns the bot detached (stdout → `{bot_dir}/cli_stdout.log`) and returns 0 on `Tick subscription active` under the child's own lock, the child's exit code if it died, 6 if still starting. The `deploy` skill (`.claude/skills/deploy`) is the agent-facing procedure with its safety gates; it runs from the MAIN tree (worktrees have no settings/SDK/data).
- **Live mode request (dashboard paper↔auto)**: `mode_request.json` in the bot dir → `DeployDriver._poll` → `BacktestApp._service_mode_request` (pure logic in `src/live/mode_request.py`). Consumed once (deleted, request_id de-dup); answer in `mode_request_result.json` (`checking`/`accepted`/`refused`, zh-TW reason). `auto` runs a fresh `GetOpenInterestGW` + `GetFutureRights` and finishes on later polls (never blocks Tk): ANY open real position, rejected code, `OI_SNAPSHOT_TIMEOUT_S`, unparseable equity, or the daily loss figure already below `-loss_limit` → refused (a paper bot's guard never evaluated that figure, so the switch must). `net` is `f11 - f2 - f3 + f1` in `src/live/loss_baseline.py`. The loss figure is `L = net_now - snap_net` during the night session (15:00 to 05:00 TPE) when this session has a valid 15:00 snapshot, read in the closed window 13:45 to 15:00 TPE of that trading day by this process or from a same-key file; otherwise, and at all other times, it is the full account net, exactly as master. Only an equity reply stored AFTER the query (`AccountMonitor.rights_seq`) counts, and the request is not consumed while an earlier OI query is unanswered (`oi_query_in_flight` — OI rows are tagged with the generation current at enqueue, so a late reply would answer ours). Then ALL gates are re-checked before `_apply_mode_switch`. A failed final result write is retried next poll; refused-auto Discord notices are rate-limited (`REFUSED_NOTICE_INTERVAL_S`). Dashboard side: check+apply under one lock, unique temp files, a `checking` result older than `MODE_CHECKING_STALE_S` stops blocking, and auto is refused while a `mode_override.json` is queued or a `CONTROL` file is still pending (one owner per tick). The channel is `headless.json` `mode_request: 1` plus that marker's pid, lock pid and `started_at` checks — there is no `capabilities.json`. Auto also requires the bot to be RUNNING, `trading.dashboard_auto_opt_in` boolean true for that bot name (default off), and `allow_live_override: true` (a dashboard request does not pass `user_confirmed`). Loss limit must be a positive integer at or under `MAX_MODE_SWITCH_LOSS_LIMIT_NTD` (NT$20,000, confirmed by Eric on 2026-11-02); `trading.mode_switch_max_loss_ntd` may lower that per bot and cannot raise it. `requested_at` older than 60 s, more than 5 s in the future, or missing is refused. A refused switch restores the loss figure and pause state it stored on the guard. Not persisted: a restart comes back in the CLI `--mode`. Separate from `mode_override.json`.

## Bot Dashboard (scripts/dashboard)
- `python -m scripts.dashboard.server [--tailscale] [--base-dir <data/live>] [--port 8765]` — zh-TW web page over every bot dir: fleet table + per-bot candles/trades/decisions/log. Read-only unless `--enable-control`; stop and switch-to-paper then apply only to a bot whose `headless.json` names the lock pid and that pid is strictly alive. The server is stdlib only. The page is `static/index.html`; `/app` is Preact + TypeScript in `scripts/dashboard/web` (only the overview, the bot page and the news are ported, other views link to `/legacy`). `npm run build` there writes the committed `static/app`, so hosts need no Node: rebuild that folder, never edit or merge it by hand. Binds loopback by default; `--tailscale` adds the tailnet IP; clients outside loopback/100.64.0.0/10/fd7a:115c:a1e0::/48 get 403.
- **Never writes to a bot dir.** Liveness reuses `check_bots.classify_heartbeat` + `common.pid_alive` (never `LiveRunner.check_lock`, which deletes stale locks), so page and monitor agree.
- **All reads go through `fileio.open_shared` (FILE_SHARE_DELETE).** A plain `open()` reader on Windows makes `save_session` raise (its `os.replace` fails against ANY open handle, and the remove-then-rename fallback needs share-delete) and blocks `.lock` removal on clean stop. `tests/test_dashboard.py` pins both directions.
- Log lines pass `redact_line` (monitor `redact` + `log_redact.scrub_ids` + Discord snowflakes + TW-ID shapes) before leaving the box. Requests whose `Host` is not localhost/a bound address/the machine name (or its MagicDNS `*.ts.net`) get 403 — DNS-rebinding guard.
- `session.json` is re-read only when its stat changes (`read_session`): every open turns the bot's next `os.replace` into the non-atomic remove+rename fallback. A live PID with no usable heartbeat is NO_HEARTBEAT (orange, needs attention), never "running" — the monitor treats it as UNKNOWN. Times use `bar_dt`/trade strings (TPE); chart times are TPE wall-clock encoded as UTC.
- Candles: `/api/bars?id=&before=YYYYMMDD&days=N` stitches daily `bars_1m_*.csv` files into one series (a night session spans two files); the page prepends older windows as the viewer scrolls left, and its 10 s refresh asks for every file from its newest loaded day (`after=`) so a tab asleep across midnight fills the gap. lightweight-charts fires range events asynchronously (also after the page's own `setData`), so what bounds older-day loading is the view shift after a prepend: it stops once the visible range is filled. The 5/15/30/60分 views are aggregated in the page (`aggregate()`, a port of `session_align`). `tests/test_dashboard.py` runs it under node against `aggregate_bars`, so its candles match what a bot of that timeframe sees. A bot opens on its own `target_interval` when the selector offers it.
- Regime bots (`session.json` `regime_mode`; a plain deploy can leave an old `regime_state.json` behind): `regime_detail` reads `regime_state.json` + `regime_history.csv`, and its health flags come from `check_regime._check_state` itself (P1 for a corrupt/missing state file), demoted with the monitor's own rule (`_was_running`: no activity since the last completed night opened → P3 `[stopped bot]`). `regime_state.json` / `regime_history.csv` / `session.json` are re-read only when their stat changes: every open makes the bot's next `os.replace` fail, and the regime store writers have no fallback. `next_session.date` is the night the plan was based on, not the day it starts. The chart band places each NIGHT classification at that night's close (open 15:00 + 14 h).
- Controls are opt-in (`--enable-control`; off = read-only): `stop` (the headless `STOP` file via `src.live.headless.request_stop`), `paper` (`mode_request.json` when the marker advertises it, else `mode_override.json`), and `auto` only through `mode_request.json` when settings opt that bot in. **Nothing in the dashboard may write semi_auto.** A restart returns the bot to its command-line `--mode`. The page says so. Control decisions re-read `session.json` even when its size and mtime did not change. `control.check` and `control.apply` each refuse unknown actions on their own. `POST /api/control` needs `X-Dashboard-Control: 1` + JSON + same-origin (no OPTIONS handler, so cross-site preflights fail), stop needs the typed bot name, stop also needs the position the dialog warned about (`position_ack`, refused if it changed), a live `headless.json` whose pid equals the lock pid, is strictly alive (access denied does not count), and whose `started_at` matches the process creation time when that time can be read (re-checked in `apply` immediately before any write; a GUI bot, a stale or reused pid, or a malformed marker is refused and no STOP / mode_override.json is written) and a non-HUNG bot, and every request (including 400/403 and unknown bots) is logged, formula-neutralised, to `dashboard_control_log.csv` in the install directory (two levels above `data/live`, outside `data/`; `--control-log` overrides). Stopping a real-money bot that holds a position closes it at market.
- Real-order P&L (`real_pnl.py`): trade `pnl` is SIMULATED; real P&L comes from `real_entry_price`/`real_exit_price` (on a `handoff`-marked side with an empty seq, `*_handoff_price`) on trades with `source=="real"` (empty source = pre-field trades, judged by their prices; "paper" never counts). A recorded real price is trusted only from #92 on (`REAL_PRICES_TRUSTED_FROM` = 2026-07-26; earlier exits can be the GetFulfillReport day average or a parsed non-price) and only within 2% of the sim price (bigger = data error, not slippage). Both trusted = real; one side never recorded = estimated (sim used); anything else is excluded and counted as unreliable/missing. Totals are net of `real_pnl.trade_cost` (TMF: 15 per side, observed on the account, plus tax; other products: configured cost; none on a handoff side); slippage stays gross. The fleet chart draws ONE book at a time (real on every visit): on one axis the sim total flattens the real line. With a coordinator it draws `acct_*` from `/pnl-history/fleet` (the book's net and TAIFEX dates), so its last bar is the TAIFEX trading day: it equals the session lead while that trading day's day session has not opened, and afterwards equals the session lead plus the prior night. Real and paper money are never summed, and unknown shows as —, never 0.
- 實單帳本 (`real_book.py`, `GET /api/portfolio`, fleet view): the coordinator's account net, average, guard and broker loss from `portfolio_state.json` (located and stat-cached the `sleeve_book` way; none or more than one → `available: false`), and the last 200 lines of `net_orders.jsonl` beside it (tail read via `open_shared`, re-read only on a stat change, torn/malformed lines skipped), one row per order (partial fills merged, `late_fill` replaces an estimate). Orders join sleeve legs by `entry_order_seq`/`exit_order_seq` (and the open position's seqs) from the listed sleeves' stat-cached `session.json`. Coordinator-era 實單帳本 rows (`sleeve_trips`, `#rb-trips`) are one closed real sleeve trade each, labelled with that sleeve only and priced from the broker fills on that trade's own seqs, or from the recorded handoff price (`*_handoff_price`) when that side's seq is empty and the persisted `handoff` marker matches (no fee on a handoff side; a side with no matched fill and no matching marker is `unattributed`); pre-cutover rows stay the recovered session trades; account-episode `trips` / `today` / `session` / `days` / `period` stay the flat-to-flat book, and `bridge` is account net minus the strategy-row net sum for the shown session and the TAIFEX trading day. 對沖 = a sleeve ENTRY on an order that reduced |net| or an EXIT on one that increased it (a sign flip is neither). The main page (`#fleet-view`) shows alerts only when something needs a look (`fleetIssues`), then the session's real net P&L beside the chart, a strip (equity, account net, bots; the bots cell shows the guard when it is halted or paused, an order is waiting, or the book read failed / is >60 min old in an open session, and shows the book age in those last two cases), one table split 實單 / 模擬 (on 模擬 every row is simulated so sections add up to the chart), and this book folded. Host and versions are the footer; a version mismatch is also a chip on top. Current figures cover ONE session, the open one or the last closed (`snapshot.shown_session`, `*_session` fields), named by its open date (`MM/DD 夜盤` / `MM/DD 日盤`); a daily bar is a night plus the next day session, and no date still to come is shown. `*_today` stays the TAIFEX trading day. The broker's figure under the lead covers the trading day so far (`real_book._broker_period` subtracts the previous day's page net only when that reading is nearer the page total; the broker reset is inferred) and says so when it does not agree. Main, news and bot pages keep normal state and extra detail in hover text; warnings stay on the page. A bot page shows the position tile, then `pnlTiles` (real money first on real orders, simulated first on paper), then the win-rate tile.
- Votes (regime bots): `snapshot.vote_detail` reuses `src.news.vote_status.collect_vote_status` (the desktop regime tab) with its `read_json` seam set to the share-delete reader, so the dashboard never blocks the bot deleting a consumed vote file. Vote paths = only the `news.regime_vote_path`/`signal_path`/`rss_state_file` keys of the install settings.yaml (`--settings`, default two levels above `--base-dir`), resolved against that file's folder; paths never reach a client. Labels are zh-TW only (the desktop tab is bilingual). Vote/bridge files are re-read only when their stat changes: the bridges replace them with a bare `os.replace` (no retry), so any open handle risks a lost vote. Votes show as used only for `--news` bots (the runner reads none otherwise), and a W2 vote past `nightly_vote_max_age_h` at the ~04:58 classify without `admitted_at` is marked 將失效. The 新聞抑制中 chip uses `BreakerState.gates_leg` with the bot's `news_suppress_scope`. The 新聞訊號 page (`#news-view`) lists votes in one table with their basis and `why_not` when the classification will drop one; `newsIssues` alerts on trouble only (news holding a bot back, a bridge that stopped, cannot score or cannot fetch, W2 quotes stale, unreadable calendar), because a running process is not enough.
- 大盤方向 (`bias` in `/api/news/pulse`; logic `src/news/market_bias.py`, reads `scripts/dashboard/market_bias.py`): advisory, needs no regime bot, places no orders. Three reads kept apart, never one score, because none of trend MAs / regime classifier / W2–W3–W4 predicted 1–5 day direction (2026-12 check); only volatility persisted. Trend backdrop = close vs MA60 and MA20 vs MA60 (close vs MA20 only at 20–59 days; unknown below 20); risk = ATR ratio > 1.3, last complete day's true range ≥ 1.5× prior ATR (skipped after a gap), high W1 event now/next session, W2 fire within 4 h (sizes both sides, picks no side); votes = weight 0, agree/disagree only. The card's 純價格/融合 toggle (default 純價格) adds a fused view in `bias.fused`: each live vote (same test as the votes read) counts once, no weights; with price up/down the label stays the price state and votes only mark it aligned/divergent by majority, with price mixed the label follows the vote majority (tie = mixed), unknown price stays unknown; a high W1 event shows as a badge, never a vote. Daily bars come from the bots' 1-min CSVs (night joins the next day session), the broker `TXF1_1D.csv` only before them, and the series is cut after any gap of more than 2 TAIFEX trading days. On `#news-view`, 波動風險 leads and the trend backdrop sits under it.
- 新聞訊號機器人 (`bot` in `/api/news/pulse`; `scripts/dashboard/news_bot.py`): every bot dir running `NewsSignalStrategy` (state, sim P&L from `bot_summary` as on every other page, position), its `CHECK` rows from `decisions.csv` (the runner logs a strategy's `take_check()` whether it traded or not, without `on_decision`), the next check time, and W1's `release_forecasts.jsonl`. The strategy itself reads price only; the bridges and the rule are described in `scripts/news_bridge/README.md`.
- 迴圈 Loops (`loops.py`, `GET /api/loops`, `#loops`): a hand-kept map of which outputs come back as inputs, with each loop's status computed from its steps (broken / switched off / partly closed / closed). `CRITICAL` lists the outputs that can cost money and the loop that corrects each. Switches are read from the install's `portfolio.yaml`; data ages are file mtimes. **A PR that closes, opens or moves a loop, or renames code the map cites, updates `loops.py`** — `tests/test_dashboard_loops.py` fails when a cited symbol is gone, or when a `never_called` name appears in `src/`, `scripts/`, or `run_*.py` outside that symbol's file and `loops.py`.
- Colors follow 紅漲綠跌 (red = profit/up). Health states use blue/orange so they never read as P&L. `trading_mode != "paper"` shows a 實單 badge.

## Conventions
- Python 3.13+ on Windows 11
- Snake_case for functions/variables, PascalCase for classes
- No pandas/numpy - indicators use pure Python
- settings.yaml is NEVER committed (contains credentials)
- SDK directory (CapitalAPI_2.13.57/) is gitignored (large binaries)

## COM Tick History Replay (CRITICAL — issue #50)
- After `RequestTicks`, COM replays historical ticks before sending live ticks
- History ticks SHOULD come via `OnNotifyHistoryTicksLONG` (is_history=True)
- **COM sometimes sends history via `OnNotifyTicksLONG` (is_history=False)** — this mislabeling caused the strategy to run on stale data
- Defense: `_on_com_tick` compares tick datetime vs `_taipei_now()`. If tick > 120s old, treat as history regardless of is_history flag
- `suppress_strategy` must be True during ALL history replay. Do NOT trust the is_history flag alone.

## TradingGuard Fill-Pending Gate
- `BLOCK_FILL_PENDING` blocks entries AND exits while waiting for fill confirmation
- `FORCE_CLOSE` bypasses the gate (user emergency exit)
- **Deferred close (issue #50)**: when `TRADE_CLOSE` is blocked by fill_pending, the decision is stored via `guard.defer_close()`. After `_on_fill_confirmed("entry")`, it's popped and replayed automatically. Without this, rapid bar replay can permanently lose exit orders.
- Never rebind `self._trading_guard` — `_fill_poller` holds a reference to it (issue #43)
- **Shared book (several real bots on one product)**: the OpenInterest book is one net row per product, so it confirms a fill only while the bot holds that whole row and is not in `trading.shared_book_opt_in` (boolean true). `_shared_book_reason()` is non-empty on that opt-in, or when the answered net differs from `PositionLedger.position` with no own fill pending. Then `FillPoller.start(shared_book=True)`: OI never confirms (no "exit already flat"); with COM up, only the order's own seq-matched deal row does, and a timeout assumes nothing — `guard.on_position_unknown()` halts, clears `real_entry_confirmed` (so FORCE_CLOSE is SKIP_EXIT), a later own deal row does not restore auto, Discord `fill_timeout_position_unknown`. Recovery: check the account, then redeploy. COM unavailable still auto-confirms (`no_com`). Without the opt-in, net unknown or own fill pending stays on the single-book path. Opted-in (`trading.shared_book_opt_in`): open lots match its own log plus live same-product siblings' logs, other accounts excluded; resume compares sim side to its own lot if covered (`own_may_hold=True`), else unknown; pre-deploy counts it only when resumed `broker.position_size` > 0; dashboard auto counts it only when flat (`own_may_hold=False`); the account-wide loss limit still reads the net; not-opted-in bots still read the net.

## Entry Margin Gate (TAIFEX sync)
- A real entry is blocked when the account's 可用餘額 is below one lot's 原始保證金 (`TradingGuard.check_margin`). That number comes from `src/live/margin_table.py`: the newest valid table by TAIFEX's date of the cached download from its open data API (`data/taifex_margin.json`, `TAI_MARGIN_CACHE` in tests) and `BUILTIN` (2026/08/12; SYMBOL_CONFIG `init_margin` must equal it). A bad or missing cache means `BUILTIN`; the lookup never raises on the order path.
- Running bots refresh it on the 30 s status poll: a missing cache, or one older than 3 h, starts one daemon thread per process, one download per host (non-blocking lock `taifex_margin.json.lock`; freshness and the host-wide `.attempt` stamp, 15 min, re-checked under it), atomic replace. A download is used only when TX/MTX/TMF parse once each, 原始 > 維持 > 結算, and MTX/TMF are TX×0.25/×0.05 (±2%). The lock holder logs the sync, and sends one Discord notice only when the margin numbers change. `trading.taifex_margin_sync: false` stops the download only.

## Live Next-Open Entry Fill (backtest parity)
- Backtest runs `fill_mode="next_open"` (signal on bar N fills at bar N+1's open). Live/paper used to fill the placeholder at bar N's CLOSE — at a session boundary that close is the PREVIOUS session's last price, 75+ min stale (incident: sim 44,930 = day close vs real IOC fill 44,774 = night open, 156pt phantom gap in Discord 模擬價)
- Fix: `LiveRunner._entry_fill_price()` — the next bar's open is ALREADY KNOWN at signal time (the aggregator finalizes bar N only when the next window's first 1-min bar arrives, so `get_partial_bar().open` IS the next-open). Fallbacks: fresh tick ≤120s (`latest_tick_price`, mirrored from `_on_com_tick` before the BarBuilder feed — 1-min pass-through has no partial) → `bar.close` (stop-flush edge)
- Passed to `broker.on_bar_close(..., entry_fill_price=)` — overrides the ENTRY fill only. Market closes (`broker.close()`) still fill at bar.close, identical to backtest close-fill semantics. Do NOT route entry_fill_price into market closes
- Fill timing/entry_bar_index unchanged (synchronous placeholder for the real-fill race, issue #45); only the placeholder PRICE changed. Real fills still overwrite via try_set_real_entry_price
- ENTRY_FILL decision reason now says "filled at next-open" / "filled at tick" / "filled at bar close" (source audit trail)

## Real Entry Price Tracking (issue #45)
- `SimulatedBroker.real_entry_price`: set by `_on_fill_confirmed("entry")` from OpenInterest avg_cost
- `try_set_real_entry_price()`: guarded write with 4 checks (price>0, position>0, not already set, entry_bar_index matches). Prevents late callbacks from planting stale values on the next trade.
- `effective_entry_price()`: returns real if confirmed, else simulated. Strategies use this for slippage-aware stops.
- Belt-and-braces: `on_bar_close` resets `real_entry_price=0` on every new entry

## Real Exit Price Tracking (issue #92)
- `SKReplyLib.OnNewData` is the ONLY per-fill price source: type "D" (deal) rows carry the actual fill price for ONE order, keyed by the 13-digit seq no `SendFutureOrderCLR` returned
- **`GetFulfillReport(..., 4)` ("合併同商品") merges fills by commodity — its price is a DAY-CUMULATIVE AVERAGE per side, never a fill price.** Display-only. Using it as a price source is what reported exit @44,794 (day average) when the bill said 44,622.
- `src/live/fill_report.py`: `RealFillTracker.register_order(seq, action_type, bar_index, sim_price)` on order OK; `on_new_data(raw)` matches deal rows by seq — unmatched rows (another bot / manual order on the same account) are ignored
- `broker.try_set_real_exit_price()`: guarded write mirroring the entry guard (no trade / already set / exit_bar_index mismatch drops late ROD fills for previous trades)
- Discord: `fill_confirmed` uses the real price when the deal row beat the OpenInterest confirm (normal case); else "(est.)" + `fill_price_correction` follow-up when OnNewData lands
- Entry keeps OpenInterest avg_cost as fallback; OnNewData writes first when faster (identical for 1-lot)

## BarAggregator 1-min Pass-Through (issue #44)
- For `target_interval == 60`, `on_bar()` returns the bar immediately (no accumulation delay)
- Without this, 1-min strategies had a permanent 1-bar lag (chart and strategy both 1 bar behind)
- H1/H4 aggregation is unchanged (accumulate until boundary cross)

## CSV Reload for 1-min Strategies (issue #47)
- `reload_1m_bars()` merges CSV bars into `_aggregated_bars` for `target_interval == 60`
- `feed_warmup_bars()` seeds `_seen_1m_dts` for 1-min strategies to prevent duplicates
- COM warmup API does NOT return bars for the currently in-progress trading session
- Without the merge, the live chart had a ~10-hour gap between warmup end and first live bar

## Regime Switching (Phase 3)
- `RegimeSwitchingRunner(LiveRunner)`: bot type 2, classifies regime per NIGHT session, swaps long/short strategies at session boundaries
- **Session identity = OPEN date** (`current_session`/`latest_night_session` in switch_logic): the midnight-straddling night keeps ONE key ("2026-07-09|NIGHT" for the night opening 07-09 15:00). All regime keys, history rows, and P&L windows use it. `session_slot(now)` (calendar-date at poll time) survives ONLY for the daily-report key — do NOT use it for session identity.
- `current_session` returns None on gaps/weekends/TAIFEX holidays → no phantom rows/classifications on closed days (a Sat 13:43 poll once wrote a "2026-07-11,DAY" row)
- `classification_due`: fires in the night's last 2 min OR any time after close while unassessed (catch-up after app sleep/hang, and lets a fresh deploy classify immediately); 30-min backoff when bars are insufficient
- Poll order is classify → record → apply: `record_session_result` UPDATES the row for (date,session) in place (idempotent re-record; stop()/restart can't double-count), so the classification row carries its own P&L
- `_compute_session_pnl` matches trade exits inside the session's [open_dt, close_dt] window — never by calendar date (date-matching lost pre-midnight night P&L and double-counted post-midnight into DAY)
- `stop()` records AFTER `super().stop()` so the force-close trade is included in the session row
- Classifier bars come from `_classifier_bars` (default provider): in-memory `_aggregated_bars` (pre-seeded by the warmup KLine fetch → classifies from night one) vs CSV 1-min history, whichever aggregates to more classify-interval bars. Bound method — never capture the list object (`_rebuild_timeframe` rebinds it, issue #43 family)
- Stale pending recommendations (older than the last completed night) are discarded, not applied; unknown-strategy applies are discarded instead of retried every 30s forever
- Flip-counter pause uses a true sliding window (`flip_sessions`); `adx_strong` fast-track is disabled when `adx_strong <= adx_enter` (raising adx_enter must not silently reduce confirm_sessions to 1)
- **Pause/streak rules** (`RegimeConfig.pause_freezes_exits` / `exits_count_as_flips` / `transitional_resets_streak`, all default False = current behaviour; True restores the legacy behaviour that knob replaced): (1) a flip pause freezes trend ENTRIES only — a confirmed EXIT to `range-bound` still applies while paused, and the selector then runs its normal range-bound branch instead of `hold`; (2) only trend entries append to `flip_history`/`flip_sessions`, so an exit can never arm a pause; (3) a `transitional` read neither increments nor resets `pending_count`. Legacy freeze-everything + reset-on-transitional is what kept TMF00 short-only from 08-17 to 08-28 on stale `trending-down`
- **External votes may only ADD in the direction the regime leg already holds, never open a position from flat.** `RegimeConfig.vote_range_probe` (default False) gates the selector's range-bound half-size vote probe; vote acceleration of a trend *confirmation* in `step()` is NOT gated (that is adding in the held direction). Set `regime.vote_range_probe: true` to restore the probe — note "half" is still 1 lot today
- `in_closed_gap(now)`: True during gaps between sessions (when swaps can be applied)
- `swap_strategy(new_strategy, display_name)`: 5 safety gates (flat, no veto, not in replay, same timeframe, sufficient bars)
- `regime_idle`: separate from `suppress_strategy` — suppresses trading but keeps DataStore/CSV flowing
- On-disk dedup: `state.last_assessed = "open_date|NIGHT"` prevents double-classification across restarts. Pre-v2.16 files stored the CLOSE date; `load_state` auto-migrates it once (translates to the covered night's open-date key, gated by the `key_format` marker `save_state` stamps) — no manual edit, no skipped night, no duplicate assessment
- `record_session_result()`: writes P&L from switching runner's own broker (replaces retired `backfill_pnl`)
- History v2 schema: 4 new columns (strategy_active, applied, applied_at, trading_mode)
- Deploy: `_deploy_live` branches on `regime.enabled` to construct `RegimeSwitchingRunner` vs `LiveRunner`
- Evolution disabled for regime bots (`hasattr(runner, 'on_status_poll')` duck-typing gate)
- Report files namespaced: `{date}_{bot_name}.json` to avoid collision between concurrent bots
- Daily report includes `per_strategy` breakdown and `regime_switching` section for Discord

## Evolution history & forward ledger (docs/evo_redesign_plan.md)
- `{bot_dir}/evolution_history.jsonl`: one line per Saturday attempt. `source_hash` (incumbent), `candidate_class`/`candidate_source_hash`, and `verdict_text` (the full block; Discord cuts it at 1,700 chars). Source texts live once in `{bot_dir}/evolution_sources/{sha256}.py` (write-once).
- `{bot_dir}/evolution_weekly_slot.json` is the persisted ISO-week latch: `started` at launch, `done` with the attempt's history line (not for `pipeline_error`/`grid_failed`/`no_chat_client`). A restart skips a `done` week, and a `started` week only within `SLOT_STARTED_GUARD_S` (12300 s).
- A grid no-pick under the relative gate is an evaluated FAILED week for the #188 retire streak only when `GridOutcome.evaluated` (the grid scored its settings). Both exits run `src/evolution/retire_review.py`.
- Weekly validation's fallback bars (`_fallback_bars`, bot 1-min CSVs) go through `forward_ledger.bars_for_strategy`: a single-TF strategy gets them at its own timeframe, an `htf_intervals` strategy keeps 1-min (D14, fixed).
- Portfolio sleeves evolve in a separate process: `run_bot_cli.py evolve-portfolio --config <portfolio.yaml> [--dry-run --no-discord --now <iso>] [--sleeve ID ...]` (`src/evolution/portfolio_job.py`). It never logs into the Capital API and never writes `data/live`: it reads `session.json`/`bars_1m_*.csv` with `open_shared` and keeps each sleeve's history, slot, sources and changelog in `<log_dir>/../evolution/portfolio/<sleeve>` (seeded once by copy). Real sleeves (`mode: real`) get the absolute gate, paper sleeves the paper gate; it only proposes. It starts only in the post-close window, starts no sleeve after Sunday 20:00 TPE and aborts at Monday 07:00 TPE or near the next open; `--now` moves only the window, never the market checks. The ISO-week latch (`portfolio_job.json`) is `done` only when an unfiltered run leaves every sleeve's slot done, else `partial` (a rerun retries the rest). An error outside a sleeve exits 8 and still posts the summary (a failed post is logged). For that error, a real run's latch is `crashed`, and stays `done` only when the pending list is read empty on an unfiltered run that was not aborted. A dry run writes no latch. A latch other than `done` blocks a rerun while its pid is alive and, when both start times can be read, `proc_started` is within 2s of that process. If either time is missing or unreadable, the pid check stands alone, so an old latch or a pid this account cannot open still blocks. A `started` latch whose writer is gone is retried, and that next summary notes the dead run. Posts go to `discord_evolution_channel_id` (empty: the main channel).
- `python -m scripts.evo_forward_ledger <bot_dir>... [--source-dir strategies] [--changelog data/changelog.json]` re-scores past verdicts on later bars and reports the PASS-vs-incumbent forward hit rate. It is read-only and report-only, and its default fill is `next_open`. The weekly validation itself still backtests `on_close` (engine default; D8 in the plan).

## AI Code Generation
- Indicators return named tuples: `BollingerResult(upper, middle, lower)`, `MacdResult(macd_line, signal_line, histogram)`, `StochasticResult(k, d)` — both `bb.middle` and `upper, mid, lower = bb` work
- **No `bb_std`/std attribute exists anywhere** (pure-Python indicators; no pandas_ta/talib in this repo). BB std-dev is not returned — recover it as `(bb.upper - bb.middle) / num_std` (population std, ddof=0, matches TradingView `ta.stdev`). `self.bb_std` in strategies is a self-defined constructor param (the σ multiplier): `self.bb_std = float(kwargs.get("bb_std", 2.0))`. Referencing it without that line → runtime AttributeError (the BbandMonthShortV5 crash).
- `broker.queue_exit()` auto-rounds float limit/stop prices to int (TAIFEX prices are integers)
- `extract_python_code()` strips trailing markdown that leaks into code fences
- Trade.entry_dt and exit_dt are STRINGS ("YYYY-MM-DD HH:MM"), not datetime objects
- Code gen prompt uses task+constraint framing, NOT expertise persona (research: personas hurt code accuracy)
- AI Review prompt limits to 1 change per iteration, requires identifying what works first, warns about overfitting
- Python 3.13: exception variables (`e` in `except ... as e:`) are deleted after the block — use `lambda err=e:` not `lambda: ...e...`
