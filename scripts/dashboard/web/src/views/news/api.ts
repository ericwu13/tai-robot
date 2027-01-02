import { getJson, type Side } from "../../api";

export type Trend = "trending-up" | "trending-down";

/** GET /api/news/pulse, as far as the view reads it. */
export interface Pulse {
  available: boolean;
  /** The session total that makes W3 vote. */
  threshold: number;
  /** The session the next classification is for, `2026-10-23|NIGHT`. */
  tonight: string;
  /** The market is shut: scored as usual, not voted. */
  vote_hold: boolean;
  votes: Vote[];
  w3: NewsTotal | { known: false };
  w2: Quotes;
  w4: Positions;
  events: {
    configured: boolean;
    error: string;
    items: { date: string; name: string; severity: string; sessions: string[] }[];
  };
  drivers: { up: Driver[]; down: Driver[] };
  bias: Bias | { available: false; error?: string };
  bot: NewsBots;
}

export interface Vote {
  source: string;
  vote: Trend | "";
  vote_expired: boolean;
  known: boolean;
  stale: boolean;
  failing: boolean;
  error: string;
  /** `YYYY-MM-DD HH:MM`. */
  last_check: string;
  fetch_failing: boolean;
  fetch_error_streak: number;
  degraded: boolean;
  feeds_failed: number;
  will_count: boolean;
  why_not: string;
}

/** What the news adds up to this session (W3). */
export interface NewsTotal {
  known: true;
  /** False until something is scored for this session. */
  current: boolean;
  session_net: number;
  session_peak: number;
  /** Negative once past the threshold. */
  to_threshold: number;
  direction: Trend | "";
  eroding: boolean;
  recent_runs: number[];
  momentum: number;
  failing: boolean;
  error_streak: number;
  last_error: string;
  last_success_at: string;
  partial: unknown[];
}

/** Markets abroad (W2). */
export interface Quotes {
  configured: boolean;
  known: boolean;
  /** Without a quote file: what the last round said. */
  last_check?: string;
  last_result?: string;
  age_s?: number | null;
  stale?: boolean;
  idle?: boolean;
  quorum?: { up: string[]; down: string[]; min_symbols: number };
  last_fired?: { at: string; labels: string[] } | null;
  fetch_failed?: number;
  groups?: { rows: Quote[] }[];
}

export interface Quote {
  symbol: string;
  name: string;
  pct: number | null;
  price: number | null;
  prev_close: number | null;
  age_s: number | null;
  fresh: boolean;
  stale_reason: string;
  stale_label: string;
  down: number | null;
  up: number | null;
  vote_down: number | null;
  vote_up: number | null;
  breach: "up" | "down" | "";
}

/** Foreign investors' futures (W4). */
export interface Positions {
  configured: boolean;
  known: boolean;
  latest?: { net_oi: number | null } | null;
  days?: { delta_oi: number | null; reason_zh: string; final: boolean }[];
}

/** An article still moving the total. */
export interface Driver {
  title: string;
  link: string;
  source: string;
  scored_at: string;
  score: number;
  reason: string;
  /** What time has left of it, 1 to 0. */
  weight: number;
  contribution: number;
}

export type Direction = "up" | "down" | "mixed" | "unknown";

export type Risk =
  | { code: "atr"; value: number }
  | { code: "wide_day"; value: number; day: string }
  | { code: "event"; name: string; when: "now" | "next" }
  | { code: "w2_fire"; age_min: number; labels: string[] };

export interface Bias {
  available: true;
  symbol: string;
  first_day: string;
  last_day: string;
  in_progress: boolean;
  trend: {
    state: Direction;
    basis: "ma60" | "ma20" | "";
    days: number;
    close: number | null;
    ma20: number | null;
    ma60: number | null;
    dist_pct: number | null;
  };
  risk: { level: string; reasons: Risk[]; atr_ratio: number | null };
  context: { votes: { source: string; agrees: boolean | null }[] };
  fused?: {
    label: Direction;
    qualifier: "aligned" | "divergent" | null;
    tally: { up: number; down: number; active: number };
    price_state: Direction;
    event: { name: string; when: "now" | "next" } | null;
  };
}

export interface NewsBots {
  error?: string;
  bots: {
    id: string;
    bot_name: string;
    state: string;
    trading_mode: string;
    trades: number;
    win_rate: number | null;
    pnl_total: number;
    points: number;
    last_bar_dt: string;
    position: { side: Side; entry_price: number } | null;
    checks: { at: string; slot: string; move: number; need: number; result: string }[];
  }[];
  next_check?: string;
  forecasts?: { at: string; title: string; high: boolean; forecast: string; previous: string }[];
}

/** GET /api/news. */
export interface Articles {
  available: boolean;
  /** Newest first. */
  items: Article[];
  sessions: string[];
  sources: { name: string; count: number }[];
  total: number;
  matched: number;
  summary: { bullish: number; bearish: number; neutral: number };
  latest: { scored_at: string } | null;
}

export interface Article {
  published_at: string;
  scored_at: string;
  session: string;
  source: string;
  title: string;
  link: string;
  summary: string;
  direction: "bullish" | "bearish" | "neutral";
  confidence: number;
  score: number;
  reason: string;
  /** What its scoring round added, and the total after it. */
  run_net: number;
  session_net: number;
}

export interface Bar {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

/** A scoring round. */
export interface Run {
  t: number;
  session_net: number;
  /** The same decay fed with price changes instead. */
  ghost: number | null;
}

/** GET /api/news/trend: the whole history, or what is new from `after` on. */
export interface NewsTrend {
  symbol: string;
  symbols: string[];
  runs: Run[];
  candles: Bar[];
}

/** What foreign investors did on a day, and what W4 made of it. */
export interface FlowDay {
  time: number;
  date: string;
  net_oi: number | null;
  delta_oi: number | null;
  equity_net: number | null;
  flow_avg: number | null;
  equity_avg: number | null;
  decision: Trend | "";
  decision_label: string;
  kind: "vote" | "hedge" | "pending" | "baseline" | "none";
  final: boolean;
  settlement: boolean;
  reason_zh: string;
}

/** GET /api/chips/trend. */
export type Flows =
  | { available: false }
  | {
      available: true;
      thresholds: { hysteresis: number; strong: number; equity_ntd: number };
      days: FlowDay[];
      price: Bar[];
      symbol: string;
      symbols: string[];
      summary: {
        date: string;
        flow: number | null;
        equity_flow: number | null;
        flow_days: number;
        flow_avg: number | null;
        equity_avg: number | null;
        verdict: string;
      } | null;
      sources: Record<string, number>;
    };

const query = (values: Record<string, string>) => {
  const given = new URLSearchParams(Object.entries(values).filter(([, value]) => value));
  return given.size ? `?${given}` : "";
};

/** The server words parts of these, so it is told the language. */
export const getPulse = (lang: string, signal: AbortSignal) =>
  getJson<Pulse>(`/api/news/pulse?lang=${lang}`, signal);
export const getFlows = (lang: string, symbol: string, signal: AbortSignal) =>
  getJson<Flows>(`/api/chips/trend${query({ lang, symbol })}`, signal);

export const getArticles = (filters: Record<string, string>, signal: AbortSignal) =>
  getJson<Articles>(`/api/news${query(filters)}`, signal);
export const getTrend = (symbol: string, after: string, signal: AbortSignal) =>
  getJson<NewsTrend>(`/api/news/trend${query({ symbol, after })}`, signal);
