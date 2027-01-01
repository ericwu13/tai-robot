/** GET /api/fleet, as far as the app reads it. */
export interface Fleet {
  host: string;
  /** Taipei wall clock, `YYYY-MM-DD HH:MM:SS`. */
  now: string;
  market: Market;
  bots: Bot[];
  /** The server takes control requests (`--enable-control`). */
  control_enabled: boolean;
  dashboard: { version: string; commit: string; started_at: string };
}

export type Slot = "DAY" | "NIGHT";

export interface Market {
  session: Slot | null;
  /** `HH:MM`, empty while closed. */
  closes_at: string;
  /** `YYYY-MM-DD HH:MM`, only while closed. */
  next_open: string;
  /** The holiday calendar failed, so open or closed is unknown. */
  degraded: boolean;
  /** The session the page's figures cover, named by the date it opened. */
  shown: { date: string; slot: Slot } | null;
}

export type Side = "LONG" | "SHORT";

export interface Bot {
  id: string;
  bot_name: string;
  symbol: string;
  strategy: string;
  /** The strategy's bar length. */
  interval_s: number;
  state: string;
  /** Empty when the bot could not be read. */
  trading_mode: string;
  active: boolean;
  error?: string;
  heartbeat_age_s: number | null;
  last_activity_age_s: number | null;
  inflight_call: string;
  trades: number;
  win_rate: number | null;
  pnl_total: number;
  pnl_session: number;
  pnl_today: number;
  trading_day_start?: string;
  /** When the session the figures cover opened. */
  session_start: string;
  position: {
    side: Side;
    size: number;
    entry_price: number;
    real_entry_price: number;
    unrealized: number | null;
  } | null;
  /** Figures from recorded fill prices; null for a bot with no real order. */
  real: {
    trades: number;
    estimated: number;
    unreliable: number;
    missing: number;
    slippage_total: number;
    /** The same trades at their simulated prices. */
    sim_pnl_same_trades: number;
    /** Recorded prices count from this date on. */
    trusted_from: string;
    pnl_total: number;
    /** With estimates; `pnl_session_real` is without. */
    pnl_session: number;
    pnl_session_real: number;
    pnl_today_real: number;
    trades_session: number;
    trades_session_real: number;
  } | null;
  loss: { paused: boolean; badge: string; title: string; text: string } | null;
  /** session.json disagrees with the account book (#432). */
  session_stale: boolean;
  sleeve: {
    stale: string[];
    session_position: number | null;
    book_position: number | null;
    session_trades: number;
    book_trades: number | null;
    book_updated_at: string;
    added_trades: number;
    added_session: boolean;
  } | null;
  last_decision: { action: string; reason: string } | null;
  regime: {
    effective: string;
    active_leg: string;
    pause: { until_session: number; session_count: number } | null;
    news_suppressed: boolean;
  } | null;
  /** Started headless, so it can be stopped from here. */
  headless: boolean;
  /** Answers a mode request while it runs, after checking the account. */
  supports_mode_request: boolean;
  pending: {
    stop: boolean;
    mode: string | null;
    request: string | null;
    result: RequestResult | null;
  } | null;
}

/** The bot's answer to the last mode request. */
export interface RequestResult {
  mode: string;
  status: string;
  reason: string;
  /** Taipei time. */
  at: string;
}

/** Closed round trips added up. */
export interface Sum {
  gross_pnl: number;
  net_pnl: number;
  trades: number;
  wins: number;
  losses: number;
  missing: number;
  estimated: number;
}

export interface Trip {
  entry_time: string;
  exit_time: string;
  entry_price: number | null;
  exit_price: number | null;
  side: Side | "";
  lots: number;
  gross_pnl: number | null;
  net_pnl: number | null;
  result: string;
  estimated: boolean;
  missing: boolean;
  unattributed: boolean;
  strategy: string;
}

export interface Order {
  seq: string;
  time: string;
  side: string;
  qty: number;
  filled: number;
  net_from: number | null;
  net_to: number | null;
  effect: string;
  reason: string;
  price: number | null;
  price_source: string;
  estimated: boolean;
  today: boolean;
  legs: {
    bot_id: string;
    sleeve: string;
    strategy: string;
    action: string;
    side: string;
    real_price: number | null;
    open: boolean;
    hedge: boolean;
  }[];
}

interface Bridge {
  bridge_net: number;
  account_net: number;
  strategy_net: number;
}

/** GET /api/portfolio: the one broker account behind the real bots. */
export interface RealBook {
  available: true;
  range: BookRange;
  app_version?: string;
  git_commit?: string;
  capital_api_version?: string;
  execution_mode: string;
  updated_at: string;
  net_qty: number | null;
  avg_entry: number | null;
  pending_target_net: number | null;
  guard: { halted: boolean; paused: boolean; reason: string; fill_pending: boolean };
  broker_period: {
    value: number;
    raw: number;
    removed: number;
    diff: number;
    open: boolean;
    /** Null when the two figures cannot be judged against each other. */
    agrees: boolean | null;
  } | null;
  open_episode: unknown;
  open_sleeves: {
    sleeve: string;
    strategy: string;
    side: Side;
    lots: number;
    entry_price: number | null;
    entry_dt: string;
    stale: boolean;
  }[];
  session: Sum;
  today: Sum;
  period: Sum;
  days: (Sum & { trading_day: string; night: string })[];
  sleeve_trips: Trip[];
  orders: Order[];
  orders_file: boolean;
  bridge: { session?: Bridge; trading_day?: Bridge };
  current_trading_day: string;
  current_night: string;
  history: { notes: string[]; skipped_log_lines: number };
}

export type Book = RealBook | { available: false; status?: string };
export const BOOK_RANGES = ["today", "7d", "30d", "all"] as const;
export type BookRange = (typeof BOOK_RANGES)[number];

/** GET /api/account. */
export interface Account {
  status: string;
  equity?: number;
  available?: number;
  updated_at?: string;
}

/** One session of GET /pnl-history/fleet or /pnl-history/<bot>. The account's own figures (`acct_*`)
    exist only where one account nets the real bots. */
export interface PnlPoint {
  /** The date the night session opened. */
  session: string;
  trading_day: string;
  is_current: boolean;
  sim_pnl: number;
  sim_cumulative: number;
  trades: number;
  real_pnl: number;
  real_est_pnl: number;
  real_cumulative: number;
  real_est_cumulative: number;
  /** Trades whose two fill prices are recorded and trusted. */
  real: number;
  estimated: number;
  unreliable: number;
  missing: number;
  acct_pnl?: number;
  acct_cumulative?: number;
  acct_trips?: number;
  acct_estimated?: number;
  acct_missing?: number;
}

export interface MarketDay {
  session: string;
  trading_day: string;
  is_current: boolean;
  open: number;
  high: number;
  low: number;
  close: number;
  change: number | null;
  change_pct: number | null;
}

export interface PnlHistory {
  points: PnlPoint[];
  market: { symbol: string; days: MarketDay[] } | null;
}

export interface Trade {
  side: string;
  entry_dt: string;
  entry_price: number;
  real_entry_price: number;
  exit_dt: string;
  exit_price: number;
  real_exit_price: number;
  pnl: number;
  /** Whether the real fills can be trusted; empty for a paper trade. */
  real_status: string;
  real_pnl: number | null;
  real_net: number | null;
  real_reason: string;
  exit_tag: string;
  source: string;
  /** The date the night of its trading day opened. */
  session: string;
}

export interface Decision {
  bar_dt: string;
  action: string;
  side: string;
  price: number;
  reason: string;
}

export interface VoteSource {
  source: string;
  label: string;
  vote: string;
  will_count: boolean;
  why_not: string;
  vote_expired: boolean;
  vote_target: string;
  known: boolean;
  stale: boolean;
  last_check: string;
  context: string;
}

export interface VoteStatus {
  configured: boolean;
  consumes_votes: boolean;
  tonight: string;
  sources: VoteSource[];
  consumed: string;
  consumed_rule: string;
  last_assessed: string;
  news_enabled: boolean;
  breaker: {
    blocks_active_leg: boolean;
    signal_suppressed: boolean;
    event_suppressed: boolean;
    reason: string;
    event_name: string;
    direction: string;
    severity: string;
    since: string;
    suppressed_bars_24h: number | null;
  };
}

export interface RegimeDetail {
  effective: string;
  since: string;
  active_leg: string;
  pause: { until_session: number; session_count: number } | null;
  raw: string;
  pending_label: string;
  pending_count: number;
  manual_override: string;
  last_assessed: string;
  long_strategy: string;
  short_strategy: string;
  news_enabled: boolean;
  next: { date: string; action: string; strategy: string; executed: boolean; executed_at: string };
  features: Record<string, number | undefined>;
  votes: string[];
  flags: { sev: string; text: string }[];
  history: {
    date: string;
    session: string;
    raw_regime: string;
    effective_regime: string;
    confirm_count: string;
    decision: string;
    strategy_active: string;
    applied: string;
    trades: string;
    votes: string;
    pnl: number;
  }[];
  band: { time: number; regime: string }[];
  vote_status: VoteStatus | null;
}

/** GET /api/bot. */
export interface BotDetail {
  bot: Bot;
  equity: { time: number; value: number }[];
  /** Newest first, as are the decisions. */
  trades: Trade[];
  decisions: Decision[];
  log_file: string;
  log: { text: string; sev: string }[];
  regime: RegimeDetail | null;
}

/** Times are Taipei wall clock written as UTC seconds. */
export interface Candle {
  time: number;
  open: number;
  high: number;
  low: number;
  close: number;
}

export interface Marker {
  time: number;
  kind: "entry" | "exit";
  long: boolean;
  price: number;
  pnl: number | null;
}

/** GET /api/bars: one-minute candles of a few daily files. */
export interface BarsWindow {
  bars: Candle[];
  markers: Marker[];
  /** `YYYYMMDD`, empty without any file. */
  oldest_day: string;
  newest_day: string;
  has_more: boolean;
  /** False when more days followed `after` than one window holds. */
  complete: boolean;
}

export async function getJson<T>(url: string, signal: AbortSignal): Promise<T> {
  const reply = await fetch(url, { signal, cache: "no-store" });
  if (!reply.ok) throw new Error(`${url} answered ${reply.status}`);
  return reply.json();
}

export const getFleet = (signal: AbortSignal) => getJson<Fleet>("/api/fleet", signal);
export const getBook = (range: BookRange, signal: AbortSignal) =>
  getJson<Book>(`/api/portfolio?range=${range}`, signal);
export const getAccount = (signal: AbortSignal) => getJson<Account>("/api/account", signal);

export async function getPnlHistory(
  { retired, realOnly, market }: { retired: boolean; realOnly: boolean; market: boolean },
  signal: AbortSignal,
): Promise<PnlHistory> {
  const query = [retired && "retired=1", realOnly && "real=1"].filter(Boolean).join("&");
  return pnlHistory(`fleet${query && `?${query}`}`, market && "", signal);
}

/** One bot's history, over the market of its own product. */
export const getBotPnl = (bot: string, market: boolean, signal: AbortSignal) =>
  pnlHistory(encodeURIComponent(bot), market && `&symbol=${bot.split("_")[0]}`, signal);

async function pnlHistory(
  path: string,
  market: string | false,
  signal: AbortSignal,
): Promise<PnlHistory> {
  const points = await getJson<PnlPoint[]>(`/pnl-history/${path}`, signal);
  const first = points[0];
  return {
    points,
    // The market is an extra: without it the P&L still draws.
    market:
      market !== false && first
        ? await getJson<PnlHistory["market"]>(
            `/api/pnl-market?since=${first.session}${market}`,
            signal,
          ).catch(() => null)
        : null,
  };
}

/** The server words the votes, so it is told the language. */
export const getBot = (bot: string, lang: string, signal: AbortSignal) =>
  getJson<BotDetail>(`/api/bot?id=${encodeURIComponent(bot)}&lang=${lang}`, signal);

/** The newest days, the days before `before`, or every day from `after` on. */
export const getBars = (
  bot: string,
  { before, after }: { before?: string; after?: string },
  signal: AbortSignal,
) =>
  getJson<BarsWindow>(
    `/api/bars?id=${encodeURIComponent(bot)}${before ? `&before=${before}` : ""}${after ? `&days=10&after=${after}` : ""}`,
    signal,
  );
