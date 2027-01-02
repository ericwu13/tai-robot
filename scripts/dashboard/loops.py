"""迴圈 view (``GET /api/loops``): which outputs come back as inputs.

A hand-kept map. A loop is a ring of nodes; its steps are the edges
between consecutive nodes, and its status is the worst of them. File
paths come from settings at run time, so scanning the source would miss
real edges; ``tests/test_dashboard_loops.py`` checks the map instead
(every cited symbol exists, "never called" code has no caller).

A PR that closes, opens or moves a loop updates this file.

Read-only. Data ages come from ``os.stat``; the one file opened is the
install's ``portfolio.yaml`` (share-delete), for the on/off switches.
"""
from __future__ import annotations

import glob
import os
from dataclasses import dataclass
from datetime import datetime

from scripts.dashboard import fileio

Text = tuple[str, str]                      # (zh, en)

LOOP_STATUSES = ("broken", "off", "partial", "closed")      # worst first
EDGE_STATES = ("ok", "partial", "human", "switch", "missing")

STATUS_LABELS: dict[str, Text] = {
    "broken": ("斷掉", "Broken"),
    "off": ("開關關閉", "Switched off"),
    "partial": ("部分閉環", "Partly closed"),
    "closed": ("閉環", "Closed"),
}
STEP_LABELS: dict[str, Text] = {
    "ok": ("自動", "Automatic"),
    "partial": ("部分", "Partial"),
    "human": ("人工", "By hand"),
    "off": ("開關關閉", "Switched off"),
    "missing": ("沒有接上", "Not connected"),
}


@dataclass(frozen=True)
class Node:
    label: Text
    col: float
    row: float
    kind: str = "data"                      # input | data | human | missing


@dataclass(frozen=True)
class Edge:
    state: str = "ok"
    code: tuple[str, ...] = ()              # "path/to/module.py::symbol"
    switch: tuple[str, str] | None = None   # portfolio.yaml section, key
    note: Text = ("", "")
    route: tuple[tuple[float, float], ...] = ()     # grid points; () = straight


@dataclass(frozen=True)
class Loop:
    id: str
    name: Text
    desc: Text
    ring: tuple[str, ...]
    gap: Text = ("", "")
    never_called: str = ""


@dataclass(frozen=True)
class Critical:
    """An output that, when it is wrong, late or ignored, sends a wrong order,
    misses a protective one, or lets real money keep going out unchecked.

    ``loop`` is the loop that corrects it. ``gap`` says what is lost while
    that loop is not fully closed.
    """
    loop: str
    gap: Text = ("", "")


@dataclass(frozen=True)
class Record:
    name: Text
    desc: Text
    code: tuple[str, ...]


NODES: dict[str, Node] = {
    "articles": Node(("新聞文章", "News articles"), 0, 0, "input"),
    "news_score": Node(("新聞評分", "News score"), 1, 0),
    "votes": Node(("Regime 投票", "Regime votes"), 2, 0),
    "regime": Node(("Regime 判定", "Regime call"), 3, 0),
    "regime_params": Node(("Regime 參數調整", "Regime tuning"), 4, 0),
    "outcome": Node(("事後走勢比對", "Outcome check"), 5, 0, "missing"),
    "risk_off": Node(("新聞暫停訊號", "News stop signal"), 1, 1),
    "halt": Node(("停止交易", "Trading halt"), 3, 1),
    "broker_check": Node(("券商對帳", "Broker check"), 4, 1),
    "bars": Node(("行情 K 棒", "Price bars"), 0, 2, "input"),
    "strategy": Node(("上線的策略", "Live strategies"), 1, 2),
    "sizing": Node(("目標部位", "Target position"), 2, 2),
    "guard": Node(("風控檢查", "Risk guard"), 3, 2),
    "orders": Node(("淨單", "Net orders"), 4, 2),
    "fills": Node(("成交", "Fills"), 5, 2),
    "liveness": Node(("程式與報價存活", "Process and feed"), 0, 3),
    "inv_vol": Node(("波動度配重", "Volatility weights"), 2, 3),
    "dd": Node(("累計回撤", "Drawdown"), 3, 3),
    "account": Node(("帳戶當日損益", "Account day P&L"), 4, 3),
    "book": Node(("帳本部位", "Position book"), 5, 3),
    "deploy": Node(("人工上線", "Deploy by hand"), 0, 4, "human"),
    "forward": Node(("事後驗證", "Forward check"), 1, 4),
    "memory": Node(("Evolution 記憶", "Evolution memory"), 2, 4),
    "calibration": Node(("成交模型校準", "Fill calibration"), 3, 4, "missing"),
    "scorecard": Node(("每日 scorecard", "Daily scorecard"), 4, 4),
    "trades": Node(("交易紀錄", "Trade records"), 5, 4),
    "verdict": Node(("Evolution 判定", "Evolution verdict"), 1, 5),
    "evolution": Node(("每週 evolution", "Weekly evolution"), 2, 5),
}

_COORD = "src/portfolio/coordinator.py::PortfolioCoordinator"
_GUARD = "src/live/trading_guard.py::TradingGuard"

EDGES: dict[tuple[str, str], Edge] = {
    # inputs
    ("articles", "news_score"): Edge(
        code=("scripts/news_bridge/rss_scorer.py::fetch_all_feeds",
              "scripts/news_bridge/rss_scorer.py::_run_v2_live")),
    ("bars", "strategy"): Edge(code=("src/live/live_runner.py::LiveRunner",)),
    # signal to order
    ("news_score", "votes"): Edge(
        code=("scripts/news_bridge/rss_scorer.py::_run_v2_live",
              "src/news/regime_vote.py::write_regime_vote")),
    ("votes", "regime"): Edge(
        "switch", switch=("regime_overlay", "enabled"),
        code=("src/news/regime_vote.py::read_all_regime_votes",
              f"{_COORD}.on_regime_poll"),
        note=("這是 portfolio 的開關；單機 regime 機器人另外設定。",
              "This is the portfolio's switch; a stand-alone regime bot has its own.")),
    ("regime", "sizing"): Edge(
        "switch", switch=("regime_overlay", "enabled"),
        code=(f"{_COORD}.set_regime", "src/portfolio/overlay.py::compute_net_target"),
        route=((3, 0), (3, 0.5), (2, 0.5), (2, 2))),
    ("strategy", "sizing"): Edge(
        code=(f"{_COORD}._collect_sleeve_positions",
              "src/portfolio/overlay.py::compute_net_target")),
    ("sizing", "guard"): Edge(
        code=(f"{_COORD}.rebalance", f"{_GUARD}.check_entry")),
    ("guard", "orders"): Edge(
        code=(f"{_COORD}.rebalance", f"{_COORD}._append_net_order_log")),
    ("orders", "fills"): Edge(
        code=("scripts/run_portfolio.py::handle_portfolio_new_data",
              "src/live/fill_report.py::RealFillTracker")),
    # position and risk
    ("fills", "book"): Edge(
        code=(f"{_COORD}.note_seq_fill", f"{_COORD}.reconcile_account_net")),
    ("book", "sizing"): Edge(
        code=(f"{_COORD}.reconcile_account_net", f"{_COORD}.rebalance"),
        route=((4.85, 3), (4.85, 3.5), (1.5, 3.5), (1.5, 2.14), (2, 2.14))),
    ("fills", "account"): Edge(
        code=("src/live/account_monitor.py::AccountMonitor.update_rights",
              "src/live/loss_baseline.py::DailyLossBaseline.observe"),
        note=("數字來自券商的權益查詢，不是自己的成交加總。",
              "The figure comes from the broker's equity query, not from our own fills."),
        route=((4.75, 2), (4.75, 2.5), (4.15, 2.5), (4.15, 3))),
    ("account", "guard"): Edge(
        code=("scripts/run_portfolio.py::observe_portfolio_broker_loss",
              f"{_COORD}.note_broker_loss", f"{_GUARD}.update_pnl"),
        note=("只擋新倉，不會強制平倉。", "Blocks new entries only; it closes nothing."),
        route=((3.85, 3), (3.85, 2.5), (3.12, 2.5), (3.12, 2))),
    ("book", "dd"): Edge(
        "switch", switch=("risk", "dd_throttle_enabled"),
        code=(f"{_COORD}._book_realized",
              "src/portfolio/overlay.py::update_drawdown_throttle"),
        route=((4.7, 3), (4.7, 3.37), (3, 3.37), (3, 3))),
    ("dd", "sizing"): Edge(
        "switch", switch=("risk", "dd_throttle_enabled"),
        code=("src/portfolio/overlay.py::compute_net_target",),
        route=((2.88, 3), (2.88, 2.5), (2.15, 2.5), (2.15, 2))),
    # records
    ("fills", "trades"): Edge(
        code=("src/portfolio/sleeve_fills.py::apply_price",),
        route=((5, 2.12), (5.5, 2.12), (5.5, 4), (5, 4))),
    ("trades", "inv_vol"): Edge(
        "switch", switch=("risk", "enable_inv_vol_weights"),
        code=("src/evolution/family_roster.py::daily_pnl_series",
              f"{_COORD}.refresh_inv_vol_weights"),
        note=("用的是模擬損益。", "Uses simulated P&L."),
        route=((4.7, 4), (4.7, 3.63), (2, 3.63), (2, 3))),
    ("inv_vol", "sizing"): Edge(
        "switch", switch=("risk", "enable_inv_vol_weights"),
        code=("src/portfolio/overlay.py::compute_causal_inv_vol_multipliers",
              "src/portfolio/overlay.py::compute_net_target")),
    # evolution
    ("trades", "evolution"): Edge(
        "partial",
        note=("使用 grid search 的策略只用交易紀錄決定要不要跑；選參數和判定都用回測。",
              "For strategies on the grid search, trades only decide whether a run "
              "happens. The pick and the verdict use backtests."),
        code=("src/evolution/portfolio_job.py::snapshot_session",
              "src/evolution/pipeline.py::design_cutoff_index"),
        route=((5, 4), (5, 5.12), (2, 5.12))),
    ("evolution", "verdict"): Edge(
        code=("src/evolution/pipeline.py::decide_deep_verdict",
              "src/evolution/history.py::append_evolution_history")),
    ("verdict", "deploy"): Edge(
        "human",
        note=("PASS 只會提案並通知，不會自動上線。",
              "A PASS is proposed and posted. Nothing is deployed."),
        route=((1, 5), (0, 5), (0, 4))),
    ("deploy", "strategy"): Edge(
        "human",
        code=("src/portfolio/config_loader.py::load_portfolio_config",
              "src/portfolio/catalog.py::build_strategy_catalog"),
        note=("由你修改 portfolio.yaml 的 sleeve。",
              "The owner edits the sleeves in portfolio.yaml."),
        route=((.2, 4), (.2, 3.5), (1, 3.5), (1, 2))),
    ("verdict", "forward"): Edge(
        code=("src/evolution/history.py::load_evolution_history",
              "src/evolution/forward_ledger.py::score_entry")),
    ("forward", "memory"): Edge(
        code=("src/evolution/memory.py::update_bot_evolution_memory",)),
    ("memory", "evolution"): Edge(
        "partial",
        code=("run_backtest.py::_refresh_offthread_sample",),
        note=("記憶會寫進 AI 的規劃 prompt。每週的 grid search 讀不到，只有每月一次的結構調整會用到。",
              "The memory goes into the AI planning prompt. The weekly grid search "
              "never sees it; only the monthly structural run does.")),
    # not connected
    ("trades", "scorecard"): Edge(
        code=("src/scorecard/build.py::build_scorecard",
              "src/scorecard/generate.py::write_scorecard")),
    ("scorecard", "calibration"): Edge(
        "missing",
        note=("沒有程式讀回 scorecard。", "No code reads the scorecards back.")),
    ("calibration", "evolution"): Edge(
        "missing",
        note=("Evolution 的成交模型只看設定檔，不看實際滑價。",
              "Evolution's fill model comes from settings, not from real slippage."),
        route=((3, 4), (3, 4.88), (2, 4.88))),
    ("trades", "regime_params"): Edge(
        "missing",
        note=("調整程式存在，但沒有任何地方啟動它。",
              "The tuning code exists, but nothing starts it."),
        route=((5, 4.12), (5.6, 4.12), (5.6, 0.45), (4, 0.45), (4, 0))),
    ("regime_params", "regime"): Edge(
        "partial",
        code=("src/regime/config_loader.py::build_regime_config",),
        note=("只有單機 regime 機器人會讀；portfolio 的門檻來自 portfolio.yaml。",
              "Only a stand-alone regime bot reads it; the portfolio takes its "
              "thresholds from portfolio.yaml.")),
    ("fills", "outcome"): Edge(
        "missing",
        note=("沒有自動把訊號跟之後的走勢對答案。只有人工執行的工具：W2 用 scripts/score_fires.py，"
              "W3 用 news-outcome 指令。",
              "Nothing automatic compares a signal with the move that followed. "
              "The only tools are run by hand: scripts/score_fires.py for W2 and "
              "the news-outcome command for W3.")),
    ("outcome", "news_score"): Edge(
        "missing",
        note=("評分的 prompt 和門檻不會因結果而調整。",
              "The scoring prompt and threshold never change with results."),
        route=((5, 0), (5, -0.45), (1, -0.45), (1, 0))),
}

EDGES.update({
    ("orders", "sizing"): Edge(
        code=("scripts/run_portfolio.py::bind_portfolio_rejection",
              f"{_COORD}.note_order_rejected"),
        note=("進場單被退回且一口都沒成交時，通知一次，並把該策略的模擬倉平掉；策略自己回到空手、再出現新的進場訊號之前，不會再送。",
              "An entry rejected with nothing filled posts one notice and flattens that sleeve's sim. "
              "It sends again only after the strategy itself goes flat and then gives a new entry signal."),
        route=((4, 2), (4, 1.62), (2.2, 1.62), (2.2, 2))),
    ("guard", "halt"): Edge(
        code=(f"{_GUARD}.on_position_unknown", f"{_COORD}._flush_halt_alert",
              f"{_COORD}._maybe_remind_halted_open_book"),
        route=((2.85, 2), (2.85, 1))),
    ("halt", "guard"): Edge(
        "human",
        code=("scripts/run_portfolio.py::clear_portfolio_halt",),
        note=("停止時通知一次。實單部位還開著時，盤中每 15 分鐘再提醒。停止期間不送任何單，包括停損和收盤平倉。",
              "One alert when it halts, then a reminder every 15 minutes of trading while a real "
              "position is open. While halted no order goes out, stops and the session-end close "
              "included."),
        route=((3.15, 1), (3.15, 2))),
    ("fills", "broker_check"): Edge(
        code=("src/scorecard/reconcile.py::reconcile_day",),
        route=((4.85, 2), (4.85, 1), (4, 1))),
    ("broker_check", "halt"): Edge(
        "missing",
        note=("每天比對口數、費用和損益。不一致時發一則 Discord 通知，但不會停止交易。",
              "Lots, fees and P&L are compared every day. A mismatch posts one Discord "
              "notice and does not stop trading.")),
    ("bars", "liveness"): Edge(
        code=("src/live/tick_watchdog.py::TickWatchdog",
              "scripts/run_portfolio.py::PortfolioHeartbeat"),
        route=((-.15, 2), (-.15, 3))),
    ("liveness", "bars"): Edge(
        "partial",
        code=("src/portfolio/restart.py::maybe_portfolio_degraded_restart",
              "src/live/degraded_restart.py::save_auto_restart"),
        note=("報價斷線會自動重啟；程式卡住只會通知；程式整個結束時，repo 裡沒有東西會重啟它。",
              "A dead quote feed restarts itself. A hang only alerts. When the process "
              "dies, nothing in the repo starts it again."),
        route=((.15, 3), (.15, 2))),
    ("risk_off", "guard"): Edge(
        "switch", switch=("streaming", "risk_gate_enabled"),
        code=(f"{_COORD}.on_streaming_poll", "src/portfolio/overlay.py::compute_net_target"),
        route=((1, 1), (2.5, 1), (2.5, 1.8), (3, 1.8))),
    ("outcome", "risk_off"): Edge(
        "missing",
        note=("沒有計算每次暫停避開或少賺了多少。",
              "Nothing works out what each stop avoided or cost."),
        route=((5.15, 0), (5.15, -.58), (.5, -.58), (.5, 1), (1, 1))),
})

_TO_FILL = ("sizing", "guard", "orders", "fills")

LOOPS: tuple[Loop, ...] = (
    Loop("broker_check", ("券商對帳", "Broker check"),
         ("每天拿自己的成交、口數和損益跟券商比對。",
          "Our own fills, lots and P&L are compared with the broker's every day."),
         ("broker_check", "halt", "guard", "orders", "fills"),
         gap=("不一致會通知一次，但不會暫停新倉。",
              "A mismatch posts one notice and does not pause entries.")),
    Loop("risk_off", ("新聞暫停訊號", "News stop signal"),
         ("重大事件或跨市場急跌時，暫停或縮小部位。",
          "A major event or a cross-market drop pauses or shrinks the position."),
         ("risk_off", "guard", "orders", "fills", "outcome"),
         gap=("沒有任何程式檢查這些暫停值不值得。",
              "No code checks whether the stops were worth it.")),
    Loop("news_score", ("新聞評分", "News score"),
         ("新聞評分變成投票，影響 regime 和部位，最後反映在成交。",
          "A news score becomes a vote, moves the regime and the position, and ends in fills."),
         ("news_score", "votes", "regime", *_TO_FILL, "outcome"),
         gap=("評分對不對，只有人工執行的 news-outcome 會檢查 W3。大盤方向的程式註解記錄：2026-12 檢查時，W2／W3／W4 投票預測後 1–5 天並不比隨機好。",
              "Only the hand-run news-outcome checks scores, for W3. A note in the market-bias code "
              "records a 2026-12 check: the W2/W3/W4 votes did no better than chance on the next 1–5 days.")),
    Loop("scorecard", ("每日 scorecard", "Daily scorecard"),
         ("每天收盤後整理每個 sleeve 的成績，原本是要用來校準成交模型。",
          "Each sleeve is scored after the close, as the base for calibrating the fill model."),
         ("trades", "scorecard", "calibration", "evolution", "verdict", "deploy",
          "strategy", *_TO_FILL),
         gap=("第一階段刻意只記錄（issue 539），校準還沒做。",
              "Phase 1 records only, on purpose (issue 539). The calibration is not built.")),
    Loop("regime_params", ("Regime 參數調整", "Regime tuning"),
         ("用過去的交易結果調整 regime 門檻，再讓下一次判定使用。",
          "Past trade results tune the regime thresholds for the next call."),
         ("trades", "regime_params", "regime", *_TO_FILL),
         gap=("沒有任何地方啟動它。評分也沒有用到候選參數，所以就算啟動，每組參數的分數都一樣。",
              "Nothing starts it. Its score also ignores the candidate's parameters, so every "
              "candidate would score the same even if it ran."),
         never_called="src/evolution/regime_pipeline.py::run_regime_evolution"),
    Loop("inv_vol", ("波動度配重", "Volatility weights"),
         ("依每個 sleeve 近期損益的波動度，決定下次分到多少口數。",
          "The volatility of each sleeve's recent P&L sets its next share of the lots."),
         ("trades", "inv_vol", *_TO_FILL)),
    Loop("dd_throttle", ("回撤降載", "Drawdown throttle"),
         ("帳本累計虧損變大時縮小部位，回升後再放大。",
          "A deeper drawdown shrinks the position; a recovery restores it."),
         ("book", "dd", *_TO_FILL),
         gap=("只有 1 口時，第一級降載（預設 0.5 倍）會進位回 1 口，等於沒有作用。",
              "With 1 lot, the first level (0.5x by default) rounds back up to 1 lot, so it changes nothing.")),
    Loop("evolution", ("每週 evolution", "Weekly evolution"),
         ("交易紀錄用來提出並驗證新策略，上線後產生新的交易。",
          "Trades feed a new proposal and its validation; once deployed it makes new trades."),
         ("trades", "evolution", "verdict", "deploy", "strategy", *_TO_FILL),
         gap=("由你上線是刻意的設計。退場檢討看的是回測交易，不是真實成交。",
              "Deploying by hand is by design. The retire review judges backtest trades, not real fills.")),
    Loop("memory", ("Evolution 記憶", "Evolution memory"),
         ("過去的判定用之後的行情重新評分，寫成記憶給下次規劃。",
          "Past verdicts are re-scored on later bars and kept as memory for the next plan."),
         ("evolution", "verdict", "forward", "memory")),
    Loop("order_result", ("委託結果", "Order result"),
         ("成交、退單或逾時的結果，決定下一張單。",
          "A fill, a reject or a timeout decides the next order."),
         ("orders", "sizing", "guard")),
    Loop("halt", ("停止交易", "Trading halt"),
         ("部位無法確認時停止送單，等人檢查後解除。",
          "Orders stop when the position cannot be confirmed, until a person clears it."),
         ("guard", "halt"),
         gap=("由人解除是刻意的設計。停止期間手上的部位沒有停損，只有每 15 分鐘的提醒。",
              "Clearing it by hand is by design. While halted an open position has no stop, "
              "only a reminder every 15 minutes.")),
    Loop("liveness", ("程式與報價存活", "Process and feed"),
         ("報價或程式停住時，重啟或通知。",
          "A stalled feed or process is restarted or reported."),
         ("bars", "liveness"),
         gap=("報價斷線會自己恢復；程式整個結束就只能靠人發現。",
              "A dead feed recovers by itself. A process that died is left for a person to notice.")),
    Loop("position", ("部位對帳", "Position"),
         ("成交更新帳本，跟券商對帳後決定下一張單。",
          "Fills update the book; reconciled with the broker, it sets the next order."),
         ("book", *_TO_FILL)),
    Loop("daily_loss", ("當日虧損上限", "Daily loss limit"),
         ("帳戶當日虧損超過上限就暫停新倉。",
          "New entries pause once the account's loss for the day passes the limit."),
         ("account", "guard", "orders", "fills")),
)

CRITICAL: dict[str, Critical] = {
    "broker_check": Critical("broker_check", (
        "帳不一致會通知一次，但不會停止交易。",
        "A mismatch posts one notice and does not stop trading.")),
    "news_score": Critical("news_score", (
        "評分準不準，沒有程式自動對答案。", "No automatic check of whether scores were right.")),
    "risk_off": Critical("risk_off", (
        "暫停值不值得，沒有人計算。", "Nobody works out whether a stop was worth it.")),
    "regime": Critical("regime_params", (
        "判定對不對，不會回頭調整門檻。", "Whether the call was right never changes the thresholds.")),
    "dd": Critical("dd_throttle", (
        "虧損再深也不會縮小部位，頁面和通知也看不到。",
        "A deeper loss does not shrink the position, and no page or alert shows it.")),
    "orders": Critical("order_result"),
    "halt": Critical("halt", (
        "停止期間部位沒有停損，只有每 15 分鐘的提醒。",
        "While halted an open position has no stop, only a reminder every 15 minutes.")),
    "liveness": Critical("liveness", (
        "程式結束後沒有東西會重啟它。", "Nothing restarts a process that died.")),
    "strategy": Critical("evolution", (
        "上線和退場都由你決定，依據是回測。", "You deploy and retire them, based on backtests.")),
    "verdict": Critical("memory", (
        "事後驗證只影響部分策略的下次規劃。", "The forward check reaches the next plan of some strategies only.")),
    "book": Critical("position"),
    "account": Critical("daily_loss"),
}

# Kept to be looked at. Not a fault, so not in LOOPS.
RECORDS: tuple[Record, ...] = (
    Record(("每日報告與月報", "Daily and monthly reports"),
           ("發到 Discord 給你看", "Posted to Discord for you to read"),
           ("src/daily_report/report_generator.py::generate_daily_report",
            "src/scorecard/monthly_netting.py::maybe_post_finished_month")),
    Record(("對帳不一致通知", "Reconciliation mismatch notice"),
           ("每個交易日最多一則，發到日報頻道",
            "At most one notice per trading day, posted to the daily-report channel"),
           ("src/scorecard/recon_notice.py::maybe_post_mismatch",)),
    Record(("設定快照", "Config snapshots"),
           ("每天存一份設定，月報只列出檔名", "A daily copy of the settings; the monthly report lists the file names"),
           ("src/scorecard/monthly_netting.py::write_config_snapshot",)),
    Record(("決策紀錄", "Decision log"),
           ("每次進出場與跳過的原因", "Why each entry, exit or skip happened"),
           ("src/live/csv_logger.py::CsvLogger",)),
    Record(("AI 用量", "AI usage"),
           ("模型呼叫次數與費用", "Model calls and their cost"),
           ("src/ai/chat_client.py::_log_token_usage",)),
    Record(("籌碼歷史", "Positioning history"),
           ("W4 每日外資數據，畫在新聞訊號頁", "Daily W4 foreign flows, charted on the news tab"),
           ("scripts/news_bridge/chips_monitor.py::append_history",)),
    Record(("數據公布預測", "Release forecasts"),
           ("W1 記下的市場預測值，列在新聞訊號頁",
            "Market forecasts W1 keeps, listed on the news tab"),
           ("scripts/news_bridge/calendar_bridge.py::record_forecasts",)),
    Record(("W3 評分對答案", "W3 score outcomes"),
           ("人工執行 news-outcome，比對每則評分和下一個日盤的走勢，只記錄不調整",
            "news-outcome, run by hand, compares each score with the next day session's move "
            "and only records it"),
           ("src/scorecard/news_outcome.py::build_month",)),
)


def ring_edges(loop: Loop) -> list[tuple[str, str]]:
    return list(zip(loop.ring, loop.ring[1:] + loop.ring[:1]))


def _portfolio_config(base_dir: str) -> dict | None:
    """The install's ``portfolio.yaml``; None when missing or malformed."""
    install = os.path.dirname(os.path.dirname(os.path.abspath(base_dir)))
    try:
        import yaml
        text = fileio.read_text(os.path.join(install, "portfolio.yaml"))
        data = yaml.safe_load(text) if text else None
    except Exception:  # noqa: BLE001 — the map renders without it
        return None
    return data if isinstance(data, dict) else None


def _switch(config: dict | None, switch: tuple[str, str]) -> bool | None:
    """The setting as the coordinator reads it (absent = off); None = unread."""
    if config is None:
        return None
    section = config.get(switch[0])
    return bool(section.get(switch[1], False)) if isinstance(section, dict) else False


def _patterns(base_dir: str, news_paths: dict | None) -> dict[str, tuple[str, ...]]:
    """Which files show that a node's data moved."""
    live = glob.escape(os.path.abspath(base_dir))
    data = os.path.dirname(live)
    news = news_paths or {}
    vote = str(news.get("regime_vote_path") or "")
    evo = os.path.join(data, "evolution", "portfolio", "*")

    def state(name: str) -> tuple[str, ...]:
        """In a folder of ``data/live`` or beside it (``data/portfolio_state``)."""
        return tuple(os.path.join(root, "*", name) for root in (live, data))

    orders, book = state("net_orders.jsonl"), state("portfolio_state.json")
    return {
        "news_score": tuple(filter(None, (glob.escape(str(news.get("rss_state_file") or "")),))),
        "votes": ((os.path.join(glob.escape(os.path.dirname(vote)), "regime_vote*.json"),)
                  if vote else ()),
        "regime": state("regime_state.json"),
        "regime_params": (os.path.join(data, "regime", "regime_evolved_params.json"),),
        "orders": orders, "fills": orders, "book": book, "sizing": book,
        "account": state("loss_baseline.json"),
        "broker_check": (os.path.join(data, "scorecards", "*.json"),),
        "trades": (os.path.join(live, "*", "session.json"),),
        "scorecard": (os.path.join(data, "scorecards", "*.json"),),
        "verdict": (os.path.join(evo, "evolution_history.jsonl"),),
        "memory": (os.path.join(evo, "evolution_memory.md"),),
        "bars": (os.path.join(live, "*", "bars_1m_*.csv"),),
    }


def _newest(patterns: tuple[str, ...]) -> float | None:
    times = []
    for pattern in patterns:
        for path in glob.iglob(pattern):
            try:
                times.append(os.stat(path).st_mtime)
            except OSError:
                continue
    return max(times, default=None)


def _loop_status(states: list[str]) -> str:
    if "missing" in states:
        return "broken"
    if "off" in states:
        return "off"
    return "partial" if {"human", "partial"} & set(states) else "closed"


def loops(now: datetime, base_dir: str, news_paths: dict | None = None,
          lang: str = "zh") -> dict:
    pick = 1 if lang == "en" else 0
    config = _portfolio_config(base_dir)
    patterns = _patterns(base_dir, news_paths)

    nodes = []
    for nid, node in NODES.items():
        at = _newest(patterns.get(nid, ()))
        nodes.append({
            "id": nid, "label": node.label[pick], "col": node.col, "row": node.row,
            "kind": node.kind,
            "age_s": None if at is None else max(0, int(now.timestamp() - at)),
        })

    edges, states, unread = [], {}, set()
    for key, edge in EDGES.items():
        state, switch = edge.state, None
        if edge.switch:
            value = _switch(config, edge.switch)
            state = "ok" if value else "off"
            switch = {"key": ".".join(edge.switch), "value": value}
            if value is None:
                unread.add(key)
        states[key] = state
        edges.append({
            "from": key[0], "to": key[1], "state": state,
            "state_label": STEP_LABELS[state][pick], "code": list(edge.code),
            "note": edge.note[pick], "switch": switch,
            "route": [list(p) for p in edge.route],
        })

    rows, status_of = [], {}
    for loop in LOOPS:
        steps = ring_edges(loop)
        status = _loop_status([states[s] for s in steps])
        status_of[loop.id] = status
        rows.append({
            "id": loop.id, "name": loop.name[pick], "desc": loop.desc[pick],
            "gap": loop.gap[pick], "ring": list(loop.ring), "status": status,
            "status_label": STATUS_LABELS[status][pick],
            "switch_unread": any(s in unread for s in steps),
            "blocks": [i for i, s in enumerate(steps) if states[s] in ("missing", "off")],
        })
    rows.sort(key=lambda r: LOOP_STATUSES.index(r["status"]))
    critical = [{
        "node": nid, "loop": c.loop, "status": status_of[c.loop],
        "status_label": STATUS_LABELS[status_of[c.loop]][pick],
        "gap": "" if status_of[c.loop] == "closed" else c.gap[pick],
    } for nid, c in CRITICAL.items()]
    critical.sort(key=lambda c: LOOP_STATUSES.index(c["status"]))
    return {
        "now": now.isoformat(timespec="seconds"),
        "statuses": [{"id": s, "label": STATUS_LABELS[s][pick],
                      "count": sum(r["status"] == s for r in rows)} for s in LOOP_STATUSES],
        "nodes": nodes, "edges": edges, "loops": rows,
        "critical": critical,
        "records": [{"name": r.name[pick], "desc": r.desc[pick], "code": list(r.code)}
                    for r in RECORDS],
    }
