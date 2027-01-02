import type { Fleet } from "../../api";
import { ago, int, shortTime } from "../../app/format";
import type { Strings } from "../../i18n";
import type { NewsStrings } from "../../i18n/news";
import type { Bar, Flows, NewsTrend, Pulse, Quote, Run } from "./api";

/** A score with its sign. */
export const score = (value: number, digits = 2) =>
  `${value > 0 ? "+" : ""}${value.toFixed(digits)}`;

/** NT dollars in units of 100 million, one decimal under 100 of them. */
export function yi(ntd: number): string {
  const n = ntd / 1e8;
  const digits = { maximumFractionDigits: Math.abs(n) >= 100 ? 0 : 1 };
  return (n > 0 ? "+" : "") + n.toLocaleString("en-US", digits);
}

export const toneOf = (value: number) => (value > 0 ? "up" : value < 0 ? "down" : "soft");

/** Seconds since an ISO time. */
export function secondsSince(iso: string | undefined, now = Date.now()): number | null {
  const then = Date.parse(iso ?? "");
  return Number.isNaN(then) ? null : (now - then) / 1000;
}

/** Articles and releases link to the web only. */
export const isLink = (url: string) => /^https?:\/\//i.test(url);

export interface Issue {
  what: string;
  why?: string;
}

/** Trouble only, worst first: news holding a bot back, then a source that
    stopped, cannot score or cannot fetch. A running process is not enough. */
export function findIssues(text: Strings, news: NewsStrings, pulse: Pulse, fleet: Fleet | null): Issue[] {
  const say = news.issues;
  const { w3, w2 } = pulse;
  const out: Issue[] = [];
  const held = (fleet?.bots ?? []).filter((bot) => bot.active && bot.regime?.news_suppressed);
  if (held.length) out.push({ what: say.held(held.map((bot) => bot.bot_name).join(news.comma)) });
  for (const vote of pulse.votes) {
    const name = news.sources[vote.source] ?? vote.source;
    const last = vote.last_check || "—";
    if (vote.source === "W3" && w3.known && w3.failing)
      out.push({ what: say.failing(w3.error_streak, w3.last_error, shortTime(w3.last_success_at)) });
    else if (vote.stale)
      out.push({ what: vote.source === "W3" ? say.stalled(last) : say.stopped(name, last) });
    // The vote file may be a day old; the quotes come every two minutes.
    else if (vote.source === "W2" && w2.stale)
      out.push({ what: say.quotes(ago(text, w2.age_s ?? null)) });
    if (vote.fetch_failing)
      out.push({ what: say.fetch(name, vote.fetch_error_streak || 1), why: vote.error });
  }
  if (pulse.events.error) out.push({ what: say.calendar, why: pulse.events.error });
  return out;
}

/** A point on a line, or a gap in it. */
export interface Step {
  time: number;
  value?: number;
}

const SLOT_S = 1800;

/**
 * A scoring total on the candles' own time slots: the last round at or before
 * each candle, so rounds while the market is shut open no gaps. `now` is the
 * live total, newer than the last round in the log (one without articles logs
 * nothing).
 */
export function sentimentSteps(
  bars: Bar[],
  runs: Run[],
  key: "session_net" | "ghost",
  now: number | null,
): Step[] {
  const slots = bars.length ? bars.map((bar) => bar.time) : [...new Set(runs.map((run) => run.t))];
  let i = 0;
  let last: number | null = null;
  const out = slots.map((time): Step => {
    for (; i < runs.length && runs[i]!.t < time + SLOT_S; i++) last = runs[i]![key] ?? last;
    return last === null ? { time } : { time, value: last };
  });
  if (now !== null && out.length) out.push({ time: out.pop()!.time, value: now });
  return out;
}

/** Half the height of the sentiment chart: at least twice the vote threshold
    and most of what is on screen, so one spike cannot flatten the rest. */
export function sentimentCap(steps: Step[], threshold: number): number {
  const sizes = steps.flatMap(({ value }) => (value === undefined ? [] : [Math.abs(value)]));
  sizes.sort((a, b) => a - b);
  const most = sizes[Math.min(sizes.length - 1, Math.floor(sizes.length * 0.95))] ?? 0;
  return Math.max(threshold * 2, most * 1.1);
}

/** From when on a trend has to be asked for again: its last candle and round
    may both still change. */
export function tailOf({ runs, candles }: NewsTrend): number | null {
  const ends = [runs.at(-1)?.t, candles.at(-1)?.time].filter((end) => end !== undefined);
  return ends.length ? Math.min(...ends) : null;
}

/** The trend with its tail replaced by what the server sent from `after` on. */
export function joinTrend(was: NewsTrend, after: number, tail: NewsTrend): NewsTrend {
  const first = tail.candles[0]?.time ?? Number.POSITIVE_INFINITY;
  return {
    ...tail,
    runs: [...was.runs.filter((run) => run.t < after), ...tail.runs],
    candles: [...was.candles.filter((bar) => bar.time < first), ...tail.candles],
  };
}

/** A market without a new quote says nothing just now. A failed fetch or a
    doubtful previous close is trouble, and is not one of these. */
export const isShut = ({ fresh, stale_reason: why }: Quote) =>
  !fresh && /period|last bar|allowance/.test(why) && !/suspect/i.test(why);

export type KnownFlows = Extract<Flows, { available: true }>;

/** Every date that has a flow or a price, and both by date. */
export function byDate({ days, price }: KnownFlows) {
  const times = new Set([...days, ...price].map((at) => at.time));
  return {
    times: [...times].sort((a, b) => a - b),
    flow: new Map(days.map((day) => [day.time, day])),
    price: new Map(price.map((bar) => [bar.time, bar])),
  };
}

/** `MM-DD HH:MM` of a chart time. */
export const clock = (time: number) =>
  new Date(time * 1000).toISOString().slice(5, 16).replace("T", " ");

/** A figure that may be missing. */
export const whole = (value: number | null | undefined) =>
  typeof value === "number" ? int(value) : "—";
