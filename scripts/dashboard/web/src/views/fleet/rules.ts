import type { Book, Bot, Fleet, RealBook } from "../../api";
import { isHealthy, isReal, maybeReal, staleReason } from "../../app/bots";
import { shortTime } from "../../app/format";
import type { Strings } from "../../i18n";

/** Worst first. */
const STATES = ["HUNG", "CRASHED", "NO_HEARTBEAT", "LAGGING", "UNKNOWN", "RUNNING", "STOPPED"];
/** The table's rows: real money first, then whatever needs a look. */
export function visibleBots(bots: Bot[], retired: boolean, realOnly: boolean) {
  const kept = bots.filter((b) => retired || b.active);
  const shown = kept.filter((b) => !realOnly || maybeReal(b.trading_mode));
  const rank = (b: Bot) => [
    maybeReal(b.trading_mode) ? 0 : 1,
    STATES.indexOf(b.state),
    b.position ? 0 : 1,
  ];
  shown.sort((a, b) => {
    const [x, y] = [rank(a), rank(b)];
    const i = x.findIndex((v, n) => v !== y[n]);
    return i < 0 ? a.id.localeCompare(b.id, "zh-Hant") : x[i]! - y[i]!;
  });
  return { shown, hidden: kept.length - shown.length };
}

/** The total, or null when any part is unknown: unknown is never zero. */
export function total<T>(rows: T[], of: (row: T) => number | null): number | null {
  let sum = 0;
  for (const row of rows) {
    const value = of(row);
    if (value === null) return null;
    sum += value;
  }
  return sum;
}

export interface Issue {
  bot?: Bot;
  what: string;
  why?: string;
}

/** What needs a look: the account first, then every active bot, whatever the
    table hides. */
export function findIssues(text: Strings, fleet: Fleet, book: Book | null, bookFailed: boolean) {
  const issues: Issue[] = [];
  if (book?.available) {
    const { guard } = book;
    if (guard.halted) issues.push({ what: text.orders.halted, why: guard.reason });
    else if (guard.paused) issues.push({ what: text.orders.paused, why: guard.reason });
    if (bookFailed) issues.push({ what: text.issues.bookOld(shortTime(book.updated_at)) });
  } else if (book?.status === "ambiguous") issues.push({ what: text.book.ambiguous });
  for (const bot of fleet.bots.filter((b) => b.active)) {
    const add = (what: string, why?: string) => issues.push({ bot, what, why });
    if (bot.error) add(text.bots.unreadable, bot.error);
    if (!isHealthy(bot.state)) add(text.states[bot.state] ?? bot.state);
    if (bot.loss?.paused) add(bot.loss.badge, bot.loss.text);
    if (bot.session_stale) add(text.stale.label, staleReason(text, bot));
    const blocked = text.issues.blocked[bot.last_decision?.action ?? ""];
    if (blocked && isReal(bot.trading_mode)) add(blocked, bot.last_decision?.reason);
  }
  return issues;
}

const BOOK_QUIET_MIN = 60;

/** The book is written as bars close, so it may rest for an hour. */
export function bookIsBehind(book: RealBook, fleet: Fleet): boolean {
  if (!fleet.market.session) return false;
  const at = (time: string) => Date.parse(time.replace(" ", "T"));
  const minutes = (at(fleet.now) - at(book.updated_at)) / 60_000;
  return !(minutes <= BOOK_QUIET_MIN);
}
