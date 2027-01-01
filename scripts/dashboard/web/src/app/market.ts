import type { Market } from "../api";
import type { Strings } from "../i18n";

export type Tone = "ok" | "warn" | "off";

export function marketStatus(text: Strings, market: Market): { tone: Tone; label: string } {
  const { market: say } = text;
  if (market.degraded) return { tone: "warn", label: say.degraded };
  if (market.session === "DAY") return { tone: "ok", label: say.day(market.closes_at) };
  if (market.session === "NIGHT") return { tone: "ok", label: say.night(market.closes_at) };
  if (!market.next_open) return { tone: "off", label: say.closed };
  return { tone: "off", label: say.closedUntil(market.next_open.slice(5).replace("-", "/")) };
}

const DAY_MIN = 24 * 60;
const SESSION_MIN = { DAY: 5 * 60, NIGHT: 14 * 60 };
const minutes = (clock: string) => Number(clock.slice(0, 2)) * 60 + Number(clock.slice(3, 5));

/** How much of the open session has passed, 0 to 1; null while closed or unknown. */
export function sessionProgress(market: Market, now: string): number | null {
  if (market.degraded || !market.session || !market.closes_at) return null;
  const left = (minutes(market.closes_at) - minutes(now.slice(11)) + DAY_MIN) % DAY_MIN;
  return Math.max(0, 1 - left / SESSION_MIN[market.session]);
}
