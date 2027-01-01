import { vi } from "vitest";
import type { Book, Bot, Fleet, PnlPoint, RealBook, Sum, Trip } from "../src/api";

const sum = (over: Partial<Sum> = {}): Sum => ({
  gross_pnl: 0, net_pnl: 0, trades: 0, wins: 0, losses: 0, missing: 0, estimated: 0, ...over,
});

export const bot = (over: Partial<Bot> = {}): Bot => ({
  id: "TMF00_a", bot_name: "a", symbol: "TMF00", strategy: "S", state: "RUNNING",
  trading_mode: "paper", active: true, heartbeat_age_s: 2, last_activity_age_s: 2,
  inflight_call: "", trades: 10, win_rate: 0.5, pnl_total: 0, pnl_session: 0, pnl_today: 0,
  position: null, real: null, loss: null, session_stale: false, sleeve: null,
  last_decision: null, regime: null, pending: null, ...over,
});

export const held = (over: Partial<NonNullable<Bot["position"]>> = {}): Bot["position"] => ({
  side: "LONG", size: 1, entry_price: 45000, real_entry_price: 0, unrealized: 100, ...over,
});

export const real = (over: Partial<NonNullable<Bot["real"]>> = {}): Bot["real"] => ({
  trades: 1, estimated: 0, unreliable: 0, missing: 0, slippage_total: 0, pnl_total: 0,
  pnl_session_real: 0, pnl_today_real: 0, trades_session: 0, trades_session_real: 0, ...over,
});

export const fleet = (bots: Bot[] = [], over: Partial<Fleet["market"]> = {}): Fleet => ({
  host: "TRADER", now: "2026-12-29 22:00:00", bots,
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
  trading_day: day, is_current: false, sim_pnl: 0, sim_cumulative: 0, real_pnl: 0,
  real_est_pnl: 0, real_cumulative: 0, real: 0, estimated: 0, missing: 0, ...over,
});
export { sum };

export interface Replies {
  fleet: Fleet;
  book: Book;
  points: PnlPoint[];
  account: unknown;
  /** Paths that fail. */
  down: string[];
}

/** Stands in for the server; change `replies` between polls. */
export function serve(over: Partial<Replies> = {}) {
  const calls: string[] = [];
  const replies: Replies = {
    fleet: fleet(), book: { available: false }, points: [], account: { status: "unavailable" },
    down: [], ...over,
  };
  vi.stubGlobal("fetch", async (url: string) => {
    calls.push(url);
    if (replies.down.some((path) => url.startsWith(path))) throw new TypeError("offline");
    const range = new URL(url, "http://x").searchParams.get("range");
    const reply = url.startsWith("/api/fleet") ? replies.fleet
      : url.startsWith("/api/portfolio") ? (replies.book.available ? { ...replies.book, range } : replies.book)
      : url.startsWith("/api/account") ? replies.account
      : url.startsWith("/pnl-history/fleet") ? replies.points
      : null;
    return new Response(JSON.stringify(reply), { status: reply === null ? 404 : 200 });
  });
  return { calls, replies };
}
