import type { Bot } from "../api";
import type { Strings } from "../i18n";
import { lots } from "./format";

/** Places broker orders: any mode except paper. */
export const isReal = (mode: string) => !!mode && mode !== "paper";
/** Not known to be paper. A bot that cannot be read may be a real one, so it
    is never hidden with the paper bots. */
export const maybeReal = (mode: string) => mode !== "paper";

export const isHealthy = (state: string) => state === "RUNNING" || state === "STOPPED";
export const isAlive = (state: string) => state === "RUNNING" || state === "LAGGING";

/** Why a sleeve's saved session is not trusted. */
export function staleReason(text: Strings, { sleeve }: Bot): string {
  if (!sleeve) return "";
  const { stale } = text;
  return [
    sleeve.stale.includes("position") &&
      stale.position(lots(text, sleeve.session_position), lots(text, sleeve.book_position)),
    sleeve.stale.includes("trades") && stale.trades(sleeve.session_trades, sleeve.book_trades),
  ]
    .filter(Boolean)
    .join("; ");
}
