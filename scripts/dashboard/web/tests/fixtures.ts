import { vi } from "vitest";
import type {
  BarsWindow, Book, Bot, BotDetail, Candle, Fleet, PnlPoint, RealBook, RegimeDetail, Sum, Trade, Trip,
} from "../src/api";
import type { Edge, LoopNode, LoopsReply, StepState } from "../src/views/loops/api";
import type { Workflow, WorkflowsReply } from "../src/views/workflows/api";
import type { Article, Articles, Flows, FlowDay, NewsTrend, Pulse, Vote } from "../src/views/news/api";

const sum = (over: Partial<Sum> = {}): Sum => ({
  gross_pnl: 0, net_pnl: 0, trades: 0, wins: 0, losses: 0, missing: 0, estimated: 0, ...over,
});

export const bot = (over: Partial<Bot> = {}): Bot => ({
  id: "TMF00_a", bot_name: "a", symbol: "TMF00", strategy: "S", interval_s: 900, state: "RUNNING",
  trading_mode: "paper", active: true, heartbeat_age_s: 2, last_activity_age_s: 2,
  inflight_call: "", trades: 10, win_rate: 0.5, pnl_total: 0, pnl_session: 0, pnl_today: 0,
  session_start: "2026-12-29 15:00", headless: true, supports_mode_request: true,
  position: null, real: null, loss: null, session_stale: false, sleeve: null,
  last_decision: null, regime: null, pending: null, ...over,
});

export const held = (over: Partial<NonNullable<Bot["position"]>> = {}): Bot["position"] => ({
  side: "LONG", size: 1, entry_price: 45000, real_entry_price: 0, unrealized: 100, ...over,
});

export const real = (over: Partial<NonNullable<Bot["real"]>> = {}): Bot["real"] => ({
  trades: 1, estimated: 0, unreliable: 0, missing: 0, slippage_total: 0, pnl_total: 0,
  sim_pnl_same_trades: 0, trusted_from: "2026-07-26", pnl_session: 0, pnl_session_real: 0, pnl_today_real: 0, trades_session: 0, trades_session_real: 0, ...over,
});

export const fleet = (bots: Bot[] = [], over: Partial<Fleet["market"]> = {}): Fleet => ({
  host: "TRADER", now: "2026-12-29 22:00:00", bots, control_enabled: false,
  market: {
    session: "NIGHT", closes_at: "05:00", next_open: "", degraded: false,
    shown: { date: "2026-12-29", slot: "NIGHT" }, ...over,
  },
  dashboard: { version: "2.19.59", commit: "", started_at: "" },
});

export const book = (over: Partial<RealBook> = {}): RealBook => ({
  available: true, range: "7d", execution_mode: "auto", updated_at: "2026-12-29T21:59:00",
  net_qty: 0, avg_entry: null, pending_target_net: null,
  guard: { halted: false, paused: false, reason: "", fill_pending: false },
  broker_period: null, open_episode: null, open_sleeves: [],
  session: sum(), today: sum(), period: sum({ trades: 1 }), days: [], sleeve_trips: [], orders: [],
  orders_file: true, bridge: {}, current_trading_day: "2026-12-30", current_night: "2026-12-29",
  history: { notes: [], skipped_log_lines: 0 }, ...over,
});

export const trip = (over: Partial<Trip> = {}): Trip => ({
  entry_time: "2026-12-29 16:31:00", exit_time: "2026-12-29 18:01:00", entry_price: 45000,
  exit_price: 45010, side: "LONG", lots: 1, gross_pnl: 100, net_pnl: 52, result: "win",
  estimated: false, missing: false, unattributed: false, strategy: "S", ...over,
});

/** A trading day's point; its night opened the calendar day before. */
export const point = (day: string, over: Partial<PnlPoint> = {}): PnlPoint => ({
  session: new Date(Date.parse(day) - 86_400_000).toISOString().slice(0, 10),
  trading_day: day, is_current: false, sim_pnl: 0, sim_cumulative: 0, trades: 0, real_pnl: 0,
  real_est_pnl: 0, real_cumulative: 0, real_est_cumulative: 0, real: 0, estimated: 0,
  unreliable: 0, missing: 0, ...over,
});
export { sum };

export const trade = (over: Partial<Trade> = {}): Trade => ({
  side: "LONG", entry_dt: "2026-12-28 20:00", entry_price: 45000, real_entry_price: 0,
  exit_dt: "2026-12-28 21:00", exit_price: 45010, real_exit_price: 0, pnl: 100, real_status: "",
  real_pnl: null, real_net: null, real_reason: "", exit_tag: "stop", source: "",
  session: "2026-12-28", ...over,
});

export const detail = (over: Partial<BotDetail> = {}): BotDetail => ({
  bot: bot(), equity: [], trades: [], decisions: [], log_file: "", log: [], regime: null, ...over,
});

export const regime = (over: Partial<RegimeDetail> = {}): RegimeDetail => ({
  effective: "trending-down", since: "2026-12-08", active_leg: "short", pause: null,
  raw: "trending-down", pending_label: "", pending_count: 3, manual_override: "auto",
  last_assessed: "2026-12-28|NIGHT", long_strategy: "L", short_strategy: "S", news_enabled: false,
  next: { date: "2026-12-28", action: "hold", strategy: "S", executed: true, executed_at: "2026-12-29T05:02:00" },
  features: {}, votes: [], flags: [], history: [], band: [], vote_status: null, ...over,
});

/** Taipei time as the server writes it: a wall clock in UTC seconds. */
export const at = (time: string) => Date.parse(`${time.replace(" ", "T")}:00Z`) / 1000;
export const candle = (time: string, close = 45000): Candle => ({
  time: at(time), open: 45000, high: Math.max(45000, close), low: Math.min(45000, close), close,
});
export const bars = (over: Partial<BarsWindow> = {}): BarsWindow => ({
  bars: [], markers: [], oldest_day: "20261229", newest_day: "20261229", has_more: false,
  complete: true, ...over,
});

/** A news signal with nothing wrong and nothing to report. */
export const pulse = (over: Partial<Pulse> = {}): Pulse => ({
  available: true, threshold: 1.5, tonight: "2026-12-29|NIGHT", vote_hold: false, votes: [],
  w3: { known: false }, w2: { configured: true, known: false }, w4: { configured: true, known: false },
  events: { configured: true, error: "", items: [] }, drivers: { up: [], down: [] },
  bias: { available: false }, bot: { bots: [] }, ...over,
});

export const vote = (source: string, over: Partial<Vote> = {}): Vote => ({
  source, vote: "", vote_expired: false, known: true, stale: false, failing: false, error: "",
  last_check: "2026-12-29 21:50", fetch_failing: false, fetch_error_streak: 0, degraded: false,
  feeds_failed: 0, will_count: true, why_not: "", ...over,
});

export const article = (over: Partial<Article> = {}): Article => ({
  published_at: "2026-12-29T21:50:00+08:00", scored_at: "2026-12-29T21:55:00+08:00",
  session: "2026-12-29|NIGHT", source: "Wire", title: "Chips rise", link: "https://example.com/a",
  summary: "", direction: "bullish", confidence: 0.8, score: 0.5, reason: "", run_net: 0.5,
  session_net: 1.25, ...over,
});

/** The news list, counted from its articles. */
export const articles = (items: Article[] = [], over: Partial<Articles> = {}): Articles => {
  const count = (direction: string) => items.filter((i) => i.direction === direction).length;
  return {
    available: true, items, sessions: ["2026-12-29|NIGHT", "2026-12-29|DAY"],
    sources: [{ name: "Wire", count: items.length }], total: items.length, matched: items.length,
    summary: { bullish: count("bullish"), bearish: count("bearish"), neutral: count("neutral") },
    latest: items[0] ? { scored_at: items[0].scored_at } : null, ...over,
  };
};

export const trend = (over: Partial<NewsTrend> = {}): NewsTrend => ({
  symbol: "TMF00", symbols: ["TMF00", "MXF00"], runs: [], candles: [], ...over,
});

export const flowDay = (date: string, over: Partial<FlowDay> = {}): FlowDay => ({
  time: Date.parse(date) / 1000, date, net_oi: -45000, delta_oi: 500, equity_net: 1e9, flow_avg: 300,
  equity_avg: 2e9, decision: "", decision_label: "No vote", kind: "none", final: true,
  settlement: false, reason_zh: "too small", ...over,
});

export const flows = (over: Partial<Extract<Flows, { available: true }>> = {}): Flows => ({
  available: true, thresholds: { hysteresis: 1000, strong: 5000, equity_ntd: 5e9 }, days: [],
  price: [], symbol: "TMF00", symbols: ["TMF00"], summary: null, sources: {}, ...over,
});

/** Four loops over one line of steps: broken, switched off where the setting
    cannot be read, waiting for a person, and closed. */
export function loops(over: Partial<LoopsReply> = {}): LoopsReply {
  const node = (id: string, label: string, col: number, row: number, more: Partial<LoopNode> = {}): LoopNode => ({
    id, label, col, row, kind: "data", age_s: null, ...more,
  });
  const edge = (from: string, to: string, state: StepState, more: Partial<Edge> = {}): Edge => ({
    from, to, state, state_label: state, code: [], note: "", switch: null, route: [], ...more,
  });
  return {
    nodes: [
      node("articles", "Articles", 0, 0, { kind: "input" }),
      node("score", "Score", 1, 0, { age_s: 12 }),
      node("votes", "Votes", 2, 0),
      node("guard", "Guard", 2, 1, { age_s: 3600 }),
      node("halt", "Halt", 1, 1, { kind: "human" }),
      node("check", "Check", 0, 1, { kind: "missing" }),
    ],
    edges: [
      edge("articles", "score", "ok"),
      edge("score", "votes", "ok", { code: ["src/news/vote.py::write"] }),
      edge("votes", "guard", "ok", { route: [[2, 0], [2.5, 0], [2.5, 1], [2, 1]] }),
      edge("guard", "votes", "ok"),
      edge("guard", "halt", "human", { note: "A person clears it." }),
      edge("halt", "score", "partial"),
      edge("halt", "guard", "off", { switch: { key: "risk.throttle", value: null } }),
      edge("guard", "check", "missing", { route: [[2, 1], [2, 1.6], [0, 1.6], [0, 1]] }),
      edge("check", "score", "missing"),
    ],
    loops: [
      {
        id: "score", name: "News score", desc: "Scores become votes.", gap: "Nobody checks them.",
        ring: ["score", "votes", "guard", "check"], status: "broken", status_label: "Broken",
        switch_unread: false, blocks: [2, 3],
      },
      {
        id: "throttle", name: "Throttle", desc: "Losses shrink the position.", gap: "",
        ring: ["guard", "halt"], status: "off", status_label: "Switched off", switch_unread: true, blocks: [1],
      },
      {
        id: "halt", name: "Trading halt", desc: "Orders stop until cleared.", gap: "Cleared by hand.",
        ring: ["score", "votes", "guard", "halt"], status: "partial", status_label: "Partly closed",
        switch_unread: false, blocks: [],
      },
      {
        id: "position", name: "Position", desc: "Fills set the next order.", gap: "",
        ring: ["votes", "guard"], status: "closed", status_label: "Closed", switch_unread: false, blocks: [],
      },
    ],
    critical: [
      { node: "score", loop: "score", status: "broken", status_label: "Broken", gap: "Never checked." },
      { node: "halt", loop: "halt", status: "partial", status_label: "Partly closed", gap: "One alert only." },
      { node: "guard", loop: "position", status: "closed", status_label: "Closed", gap: "" },
    ],
    records: [{ name: "AI usage", desc: "Model calls and their cost" }],
    ...over,
  };
}

export const workflow = (over: Partial<Workflow> = {}): Workflow => ({
  id: "W3", name: "News scoring", schedule: "Every 30 minutes", desc: "Scores articles",
  last_run: "2026-10-23T21:50:00+08:00", age_s: 600, next_due: "2026-10-23T22:30:00+08:00",
  result: "3 articles", error: "", warning: "", note: "", host: "TRADER", runs_24h: 48, fails_24h: 0,
  source: "runs", status: "ok", status_label: "OK", ...over,
});

export const workflows = (over: Partial<Extract<WorkflowsReply, { available: true }>> = {}): WorkflowsReply => ({
  available: true, now: "2026-10-23T22:00:00+08:00", host: "TRADER", data_hosts: ["TRADER"],
  foreign_host: false, all_stale: false, rows: [workflow()], ...over,
});

export interface Replies {
  loops: LoopsReply;
  workflows: WorkflowsReply;
  pulse: Pulse;
  articles: Articles | ((query: URLSearchParams) => Articles);
  trend: NewsTrend | ((query: URLSearchParams) => NewsTrend | Promise<NewsTrend>);
  flows: Flows;
  fleet: Fleet;
  book: Book;
  points: PnlPoint[];
  account: unknown;
  detail: BotDetail | null;
  bars: BarsWindow | ((query: URLSearchParams) => BarsWindow | Promise<BarsWindow>);
  /** What POST /api/control answers. */
  control: unknown;
  /** Paths that fail. */
  down: string[];
}

const given = <T,>(reply: T | ((query: URLSearchParams) => T), query: URLSearchParams) =>
  typeof reply === "function" ? (reply as (query: URLSearchParams) => T)(query) : reply;

/** Stands in for the server; change `replies` between polls. */
export function serve(over: Partial<Replies> = {}) {
  const calls: string[] = [];
  const replies: Replies = {
    fleet: fleet(), book: { available: false }, points: [], account: { status: "unavailable" },
    loops: loops(), workflows: workflows(), pulse: pulse(), articles: articles(), trend: trend(), flows: { available: false },
    detail: null, bars: bars(), control: { ok: true, message: "done" }, down: [], ...over,
  };
  const sent: RequestInit[] = [];
  vi.stubGlobal("fetch", async (url: string, init: RequestInit = {}) => {
    calls.push(url);
    if (init.method) sent.push(init);
    if (replies.down.some((path) => url.startsWith(path))) throw new TypeError("offline");
    const query = new URL(url, "http://x").searchParams;
    const range = query.get("range");
    const reply = url.startsWith("/api/fleet") ? replies.fleet
      : url.startsWith("/api/portfolio") ? (replies.book.available ? { ...replies.book, range } : replies.book)
      : url.startsWith("/api/account") ? replies.account
      : url.startsWith("/pnl-history/") ? replies.points
      : url.startsWith("/api/bot?") ? replies.detail
      : url.startsWith("/api/bars") ? (typeof replies.bars === "function" ? await replies.bars(query) : replies.bars)
      : url.startsWith("/api/loops") ? replies.loops
      : url.startsWith("/api/workflows") ? replies.workflows
      : url.startsWith("/api/news/pulse") ? replies.pulse
      : url.startsWith("/api/news/trend") ? await given(replies.trend, query)
      : url.startsWith("/api/news") ? given(replies.articles, query)
      : url.startsWith("/api/chips/trend") ? replies.flows
      : url === "/api/control" ? replies.control
      : null;
    if (typeof reply === "string") return new Response(reply);
    return new Response(JSON.stringify(reply), { status: reply === null ? 404 : 200 });
  });
  return { calls, sent, replies };
}
