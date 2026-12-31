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
    "bars": Node(("行情 K 棒", "Price bars"), 0, 1, "input"),
    "strategy": Node(("策略", "Strategies"), 1, 1),
    "sizing": Node(("目標部位", "Target position"), 2, 1),
    "guard": Node(("風控檢查", "Risk guard"), 3, 1),
    "orders": Node(("淨單", "Net orders"), 4, 1),
    "fills": Node(("成交", "Fills"), 5, 1),
    "inv_vol": Node(("波動度配重", "Volatility weights"), 2, 2),
    "dd": Node(("回撤降載", "Drawdown throttle"), 3, 2),
    "account": Node(("帳戶當日損益", "Account day P&L"), 4, 2),
    "book": Node(("帳本部位", "Position book"), 5, 2),
    "deploy": Node(("人工上線", "Deploy by hand"), 0, 3, "human"),
    "forward": Node(("事後驗證", "Forward check"), 1, 3),
    "memory": Node(("Evolution 記憶", "Evolution memory"), 2, 3),
    "calibration": Node(("成交模型校準", "Fill calibration"), 3, 3, "missing"),
    "scorecard": Node(("每日 scorecard", "Daily scorecard"), 4, 3),
    "trades": Node(("交易紀錄", "Trade records"), 5, 3),
    "verdict": Node(("Evolution 判定", "Evolution verdict"), 1, 4),
    "evolution": Node(("每週 evolution", "Weekly evolution"), 2, 4),
}

_COORD = "src/portfolio/coordinator.py::PortfolioCoordinator"
_GUARD = "src/live/trading_guard.py::TradingGuard"

EDGES: dict[tuple[str, str], Edge] = {
    # inputs
    ("articles", "news_score"): Edge(
        code=("scripts/news_bridge/rss_scorer.py::fetch_all_feeds",
              "scripts/news_bridge/rss_scorer.py::check_once")),
    ("bars", "strategy"): Edge(code=("src/live/live_runner.py::LiveRunner",)),
    # signal to order
    ("news_score", "votes"): Edge(
        code=("scripts/news_bridge/rss_scorer.py::check_once",
              "src/news/regime_vote.py::write_regime_vote")),
    ("votes", "regime"): Edge(
        code=("src/news/regime_vote.py::read_all_regime_votes",
              f"{_COORD}.on_regime_poll")),
    ("regime", "sizing"): Edge(
        "switch", switch=("regime_overlay", "enabled"),
        code=(f"{_COORD}.set_regime", "src/portfolio/overlay.py::compute_net_target"),
        route=((3, 0), (3, .5), (2, .5), (2, 1))),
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
        route=((4.85, 2), (4.85, 2.5), (1.5, 2.5), (1.5, 1.14), (2, 1.14))),
    ("fills", "account"): Edge(
        code=("src/live/loss_baseline.py::DailyLossBaseline.observe",),
        route=((4.75, 1), (4.75, 1.5), (4.15, 1.5), (4.15, 2))),
    ("account", "guard"): Edge(
        code=("scripts/run_portfolio.py::observe_portfolio_broker_loss",
              f"{_COORD}.note_broker_loss", f"{_GUARD}.update_pnl"),
        route=((3.85, 2), (3.85, 1.5), (3.12, 1.5), (3.12, 1))),
    ("book", "dd"): Edge(
        "switch", switch=("risk", "dd_throttle_enabled"),
        code=(f"{_COORD}._book_realized",
              "src/portfolio/overlay.py::update_drawdown_throttle"),
        route=((4.7, 2), (4.7, 2.37), (3, 2.37), (3, 2))),
    ("dd", "sizing"): Edge(
        "switch", switch=("risk", "dd_throttle_enabled"),
        code=("src/portfolio/overlay.py::compute_net_target",),
        route=((2.88, 2), (2.88, 1.5), (2.15, 1.5), (2.15, 1))),
    # records
    ("fills", "trades"): Edge(
        code=("src/portfolio/sleeve_fills.py::apply_price",),
        route=((5, 1.12), (5.5, 1.12), (5.5, 3), (5, 3))),
    ("trades", "inv_vol"): Edge(
        "switch", switch=("risk", "enable_inv_vol_weights"),
        code=("src/evolution/family_roster.py::daily_pnl_series",
              f"{_COORD}.refresh_inv_vol_weights"),
        route=((4.7, 3), (4.7, 2.63), (2, 2.63), (2, 2))),
    ("inv_vol", "sizing"): Edge(
        "switch", switch=("risk", "enable_inv_vol_weights"),
        code=("src/portfolio/overlay.py::compute_causal_inv_vol_multipliers",
              "src/portfolio/overlay.py::compute_net_target")),
    # evolution
    ("trades", "evolution"): Edge(
        code=("src/evolution/portfolio_job.py::snapshot_session",
              "src/evolution/pipeline.py::design_cutoff_index"),
        route=((5, 3), (5, 4.12), (2, 4.12))),
    ("evolution", "verdict"): Edge(
        code=("src/evolution/pipeline.py::decide_deep_verdict",
              "src/evolution/history.py::append_evolution_history")),
    ("verdict", "deploy"): Edge(
        "human",
        note=("PASS 只會提案並通知，不會自動上線。",
              "A PASS is proposed and posted. Nothing is deployed."),
        route=((1, 4), (0, 4), (0, 3))),
    ("deploy", "strategy"): Edge(
        "human",
        code=("src/portfolio/config_loader.py::load_portfolio_config",
              "src/portfolio/catalog.py::build_strategy_catalog"),
        note=("由你修改 portfolio.yaml 的 sleeve。",
              "The owner edits the sleeves in portfolio.yaml."),
        route=((0, 3), (0, 1.75), (1, 1.75), (1, 1))),
    ("verdict", "forward"): Edge(
        code=("src/evolution/history.py::load_evolution_history",
              "src/evolution/forward_ledger.py::score_entry")),
    ("forward", "memory"): Edge(
        code=("src/evolution/memory.py::update_bot_evolution_memory",)),
    ("memory", "evolution"): Edge(
        "partial",
        code=("run_backtest.py::_refresh_offthread_sample",),
        note=("記憶會寫進 AI 的規劃 prompt。使用 grid search 的策略不由 AI 選參數，所以不受影響。",
              "The memory goes into the AI planning prompt. Strategies on the "
              "grid search do not let the AI pick, so it cannot change them.")),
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
        route=((3, 3), (3, 3.88), (2, 3.88))),
    ("trades", "regime_params"): Edge(
        "missing",
        note=("調整程式存在，但沒有任何地方啟動它。",
              "The tuning code exists, but nothing starts it."),
        route=((5, 3.12), (5.6, 3.12), (5.6, .45), (4, .45), (4, 0))),
    ("regime_params", "regime"): Edge(
        "partial",
        code=("src/regime/config_loader.py::build_regime_config",),
        note=("只有單機 regime 機器人會讀；portfolio 的門檻來自 portfolio.yaml。",
              "Only a stand-alone regime bot reads it; the portfolio takes its "
              "thresholds from portfolio.yaml.")),
    ("fills", "outcome"): Edge(
        "missing",
        note=("沒有把新聞評分跟之後的走勢對答案。",
              "Nothing compares a news score with the move that followed.")),
    ("outcome", "news_score"): Edge(
        "missing",
        note=("評分的 prompt 和門檻不會因結果而調整。",
              "The scoring prompt and threshold never change with results."),
        route=((5, 0), (5, -.45), (1, -.45), (1, 0))),
}

_TO_FILL = ("sizing", "guard", "orders", "fills")

LOOPS: tuple[Loop, ...] = (
    Loop("news_score", ("新聞評分", "News score"),
         ("新聞評分變成投票，影響 regime 和部位，最後反映在成交。",
          "A news score becomes a vote, moves the regime and the position, and ends in fills."),
         ("news_score", "votes", "regime", *_TO_FILL, "outcome"),
         gap=("評分對不對，沒有任何程式回頭檢查。大盤方向的程式註解記錄：2026-12 檢查時，W2／W3／W4 投票預測後 1–5 天並不比隨機好。",
              "No code checks whether the scores were right. A note in the market-bias code "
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
         ("book", "dd", *_TO_FILL)),
    Loop("evolution", ("每週 evolution", "Weekly evolution"),
         ("交易紀錄用來提出並驗證新策略，上線後產生新的交易。",
          "Trades feed a new proposal and its validation; once deployed it makes new trades."),
         ("trades", "evolution", "verdict", "deploy", "strategy", *_TO_FILL),
         gap=("停在人工上線這一步，這是刻意的設計。",
              "It waits for a deploy by hand. This is by design.")),
    Loop("memory", ("Evolution 記憶", "Evolution memory"),
         ("過去的判定用之後的行情重新評分，寫成記憶給下次規劃。",
          "Past verdicts are re-scored on later bars and kept as memory for the next plan."),
         ("evolution", "verdict", "forward", "memory")),
    Loop("position", ("部位對帳", "Position"),
         ("成交更新帳本，跟券商對帳後決定下一張單。",
          "Fills update the book; reconciled with the broker, it sets the next order."),
         ("book", *_TO_FILL)),
    Loop("daily_loss", ("當日虧損上限", "Daily loss limit"),
         ("帳戶當日虧損超過上限就暫停新倉。",
          "New entries pause once the account's loss for the day passes the limit."),
         ("account", "guard", "orders", "fills")),
)

# Kept to be looked at. Not a fault, so not in LOOPS.
RECORDS: tuple[Record, ...] = (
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
    orders = (os.path.join(live, "*", "net_orders.jsonl"),)
    book = (os.path.join(live, "*", "portfolio_state.json"),)
    return {
        "news_score": tuple(filter(None, (glob.escape(str(news.get("rss_state_file") or "")),))),
        "votes": ((os.path.join(glob.escape(os.path.dirname(vote)), "regime_vote*.json"),)
                  if vote else ()),
        "regime": (os.path.join(live, "*", "regime_state.json"),),
        "regime_params": (os.path.join(data, "regime", "regime_evolved_params.json"),),
        "orders": orders, "fills": orders, "book": book, "sizing": book,
        "account": (os.path.join(live, "*", "loss_baseline.json"),),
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

    rows = []
    for loop in LOOPS:
        steps = ring_edges(loop)
        status = _loop_status([states[s] for s in steps])
        rows.append({
            "id": loop.id, "name": loop.name[pick], "desc": loop.desc[pick],
            "gap": loop.gap[pick], "ring": list(loop.ring), "status": status,
            "status_label": STATUS_LABELS[status][pick],
            "switch_unread": any(s in unread for s in steps),
        })
    rows.sort(key=lambda r: LOOP_STATUSES.index(r["status"]))
    return {
        "now": now.isoformat(timespec="seconds"),
        "statuses": [{"id": s, "label": STATUS_LABELS[s][pick],
                      "count": sum(r["status"] == s for r in rows)} for s in LOOP_STATUSES],
        "nodes": nodes, "edges": edges, "loops": rows,
        "records": [{"name": r.name[pick], "desc": r.desc[pick], "code": list(r.code)}
                    for r in RECORDS],
    }
