/** GET /api/fleet, as far as the shell reads it. */
export interface Fleet {
  host: string;
  /** Taipei wall clock, `YYYY-MM-DD HH:MM:SS`. */
  now: string;
  market: Market;
  dashboard: { version: string; commit: string; started_at: string };
}

export interface Market {
  session: "DAY" | "NIGHT" | null;
  /** `HH:MM`, empty while closed. */
  closes_at: string;
  /** `YYYY-MM-DD HH:MM`, only while closed. */
  next_open: string;
  /** The holiday calendar failed, so open or closed is unknown. */
  degraded: boolean;
}

/** GET /api/portfolio, as far as the shell reads it. */
export interface Book {
  available: boolean;
  app_version?: string;
  git_commit?: string;
  capital_api_version?: string;
}

async function getJson<T>(url: string, signal: AbortSignal): Promise<T> {
  const reply = await fetch(url, { signal, cache: "no-store" });
  if (!reply.ok) throw new Error(`${url} answered ${reply.status}`);
  return reply.json();
}

export const getFleet = (signal: AbortSignal) => getJson<Fleet>("/api/fleet", signal);
export const getBook = (signal: AbortSignal) =>
  getJson<Book>("/api/portfolio?range=today", signal);
