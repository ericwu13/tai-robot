import type { BarsWindow, Candle, Marker } from "../../api";

export const INTERVALS = [60, 300, 900, 1800, 3600] as const;
export type Interval = (typeof INTERVALS)[number];

/** How many candles to open on: roughly the latest trading day. */
export const OPENING: Record<Interval, number> = { 60: 300, 300: 200, 900: 96, 1800: 60, 3600: 40 };

/** One-minute candles without gaps between the days loaded so far. */
export interface Series {
  bars: Candle[];
  markers: Marker[];
  /** The days at either end, `YYYYMMDD`. */
  oldest: string;
  newest: string;
  /** Older days exist. */
  more: boolean;
}
export const NONE: Series = { bars: [], markers: [], oldest: "", newest: "", more: false };

/** The same item drawn once: the later reply wins. */
const merge = <T extends { time: number }>(had: T[], got: T[], key: (item: T) => unknown) =>
  [...new Map([...had, ...got].map((item) => [key(item), item])).values()].sort(
    (a, b) => a.time - b.time,
  );

export function join(series: Series, got: BarsWindow, older = false): Series {
  return {
    bars: merge(series.bars, got.bars, (b) => b.time),
    markers: merge(series.markers, got.markers, (m) => `${m.time}|${m.kind}|${m.price}`),
    oldest: (older || !series.oldest ? got.oldest_day : "") || series.oldest,
    newest: got.newest_day > series.newest ? got.newest_day : series.newest,
    more: older || !series.oldest ? got.has_more : series.more,
  };
}

const HOUR = 3600;
const DAY = 24 * HOUR;
const DAY_OPEN = 8 * HOUR + 45 * 60;
const DAY_CLOSE = 13 * HOUR + 45 * 60;
const NIGHT_OPEN = 15 * HOUR;

/** Candles start counting at the session's open, as the bots' own do
    (src.market_data.sessions.session_align): 08:45 until 13:45, otherwise the
    last 15:00. */
function start(time: number, interval: number): number {
  const clock = time % DAY;
  const open =
    clock >= DAY_OPEN && clock < DAY_CLOSE
      ? DAY_OPEN
      : clock >= NIGHT_OPEN
        ? NIGHT_OPEN
        : NIGHT_OPEN - DAY;
  const anchor = time - clock + open;
  return anchor + Math.floor((time - anchor) / interval) * interval;
}

/** One-minute candles put together into longer ones. */
export function aggregate(bars: Candle[], interval: Interval): Candle[] {
  if (interval === 60) return bars;
  const out: Candle[] = [];
  for (const { time, open, high, low, close } of bars) {
    const at = start(time, interval);
    const last = out.at(-1);
    if (last?.time === at) {
      last.high = Math.max(last.high, high);
      last.low = Math.min(last.low, low);
      last.close = close;
    } else out.push({ time: at, open, high, low, close });
  }
  return out;
}

/** The index of the last item at or before `time`; -1 when all are later. */
export function lastAt(items: { time: number }[], time: number): number {
  let [lo, hi] = [0, items.length];
  while (lo < hi) {
    const mid = (lo + hi) >> 1;
    if (items[mid]!.time <= time) lo = mid + 1;
    else hi = mid;
  }
  return lo - 1;
}
