import type { MarketDay, PnlHistory, PnlPoint } from "../api";

/** One trading day on the chart. */
export interface Day {
  /** The TAIFEX trading date. */
  day: string;
  /** The date its night session opened. */
  night: string;
  current: boolean;
  pnl: number;
  total: number;
  /** Trades behind it; an account's day counts round trips instead. */
  trades: number;
  /** Trips left out for want of a price. */
  missing: number;
  /** Trips with an estimated price: counted in the account's own net, left out
      of the bots' recorded fills. */
  estimated: number;
  /** False when nothing that closed that day had a price. */
  known: boolean;
  market?: MarketDay;
}

export type Money = "real" | "sim";

/** Real money moved on one of these days. */
export const hasReal = (points: PnlPoint[]) =>
  points.some((p) => p.real > 0 || p.real_pnl || p.real_est_pnl || p.acct_trips);

/** The account's own net figures exist, rather than only the bots' fills. */
export const hasAccount = (points: PnlPoint[]) => points.some((p) => p.acct_pnl !== undefined);

function figures(p: PnlPoint, money: Money, account: boolean) {
  if (money === "sim")
    return {
      pnl: p.sim_pnl,
      total: p.sim_cumulative,
      trades: p.trades,
      missing: 0,
      estimated: 0,
      known: true,
    };
  if (!account)
    return {
      pnl: p.real_pnl,
      total: p.real_cumulative,
      trades: p.real,
      missing: p.missing,
      estimated: p.estimated,
      known: true,
    };
  const missing = p.acct_missing ?? 0;
  return {
    pnl: p.acct_pnl ?? 0,
    total: p.acct_cumulative ?? 0,
    trades: p.acct_trips ?? 0,
    missing,
    estimated: p.acct_estimated ?? 0,
    known: !missing || !!p.acct_trips,
  };
}

/**
 * The days to draw. With the market on, a market day that closed no trade gets
 * a flat day of its own, so the total does not run diagonally across it.
 */
export function toDays({ points, market }: PnlHistory, money: Money): Day[] {
  const account = hasAccount(points);
  const days = new Map<string, Day>();
  for (const p of points)
    days.set(p.trading_day, {
      day: p.trading_day,
      night: p.session,
      current: p.is_current,
      ...figures(p, money, account),
    });
  const first = points[0]?.trading_day;
  for (const m of first ? (market?.days ?? []) : []) {
    const day = days.get(m.trading_day);
    if (day) day.market = m;
    else if (m.trading_day > first!)
      days.set(m.trading_day, {
        day: m.trading_day,
        night: m.session,
        current: m.is_current,
        pnl: 0,
        total: Number.NaN,
        trades: 0,
        missing: 0,
        estimated: 0,
        known: true,
        market: m,
      });
  }
  const sorted = [...days.values()].sort((a, b) => (a.day < b.day ? -1 : 1));
  for (const [i, day] of sorted.entries())
    if (Number.isNaN(day.total)) day.total = sorted[i - 1]!.total;
  return sorted;
}

export const RANGES = ["30d", "7d", "90d", "all"] as const;
export type Range = (typeof RANGES)[number];

/** Part of the chart, in days from the first one; day `i` spans `i ± 0.5`. */
export interface View {
  from: number;
  to: number;
}

const MIN_DAYS = 2;

/** Keeps a view inside the data and at least `MIN_DAYS` wide. */
export function clampView({ from, to }: View, count: number): View {
  const span = Math.min(count, Math.max(MIN_DAYS, to - from));
  const start = Math.min(Math.max(-0.5, from), count - 0.5 - span);
  return { from: start, to: start + span };
}

/** The last 7, 30 or 90 calendar days, counted back from the newest one. */
export function rangeView(days: Day[], range: Range): View {
  const whole = { from: -0.5, to: days.length - 0.5 };
  const last = days.at(-1);
  if (range === "all" || !last) return whole;
  const cut = new Date(`${last.day}T00:00:00Z`);
  cut.setUTCDate(cut.getUTCDate() + 1 - Number.parseInt(range));
  const first = days.findIndex((d) => d.day >= cut.toISOString().slice(0, 10));
  return { from: first - 0.5, to: whole.to };
}

/** Zooms about `at` (a day index), which stays where it is on screen. */
export const zoomView = ({ from, to }: View, at: number, factor: number, count: number) =>
  clampView({ from: at - (at - from) * factor, to: at + (to - at) * factor }, count);

export const inView = (days: Day[], { from, to }: View) =>
  days.slice(Math.max(0, Math.ceil(from)), Math.floor(to) + 1);

/** How far the latest total sits below the highest one (0 = at it). */
export const fromPeak = (days: Day[]) =>
  (days.at(-1)?.total ?? 0) - Math.max(0, ...days.map((d) => d.total));

/** Round whole axis values inside `min..max`: `count` of them, or a few less. */
export function ticks(min: number, max: number, count: number): number[] {
  const rough = (max - min) / count;
  const unit = 10 ** Math.floor(Math.log10(rough));
  const step =
    [1, 2, 2.5, 5, 10].map((n) => n * unit).find((n) => n >= rough && Number.isInteger(n)) ?? 1;
  const out = [];
  for (let n = Math.ceil(min / step); n * step <= max; n++) out.push(n * step);
  return out;
}
