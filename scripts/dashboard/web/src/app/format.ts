import type { Fleet, Slot } from "../api";
import type { Strings } from "../i18n";

/** Whole numbers with thousands separators; money is in whole NT dollars. */
export const int = (value: number) => (Math.round(value) || 0).toLocaleString("en-US");
export const signed = (value: number) => (Math.round(value) > 0 ? "+" : "") + int(value);

export function ago({ ago: say }: Strings, seconds: number | null): string {
  if (seconds === null) return "—";
  const s = Math.max(0, Math.round(seconds));
  if (s < 60) return say.seconds(s);
  if (s < 3600) return say.minutes(Math.floor(s / 60));
  if (s < 86_400) return say.hours(Math.floor(s / 3600));
  return say.days(Math.floor(s / 86_400));
}

/** `MM/DD` of a `YYYY-MM-DD…` date. */
export const monthDay = (date: string) => date.slice(5, 10).replace("-", "/");

/** A session is named by the date it opened. */
export const sessionName = ({ session: say }: Strings, date: string, slot: Slot) =>
  (slot === "DAY" ? say.day : say.night)(monthDay(date));

/** `2026-10-23|NIGHT` as a session's name. */
export function keyName({ session: { slots } }: Strings, key: string): string {
  const [date, slot = ""] = key.split("|");
  return date ? `${date} ${slots[slot] ?? slot}`.trim() : "—";
}

/** A position in lots, negative when short. */
export function lots(text: Strings, net: number | null): string {
  if (net === null) return "—";
  return net ? `${text.sides[net > 0 ? "LONG" : "SHORT"]} ${Math.abs(net)}` : text.flat;
}

/** `MM-DD HH:MM` of an ISO or `YYYY-MM-DD HH:MM` time. */
export const shortTime = (at: string) => at.slice(5, 16).replace("T", " ") || "—";

/** The session the page's figures cover. */
export function shownSession(text: Strings, fleet: Fleet): string {
  const { shown } = fleet.market;
  return shown ? sessionName(text, shown.date, shown.slot) : text.session.latest;
}

/** A trading day is dated by its day session, which may be days away. */
export const dayOpened = (day: string, now: string) => now.slice(0, 16) >= `${day} 08:45`;

/** A trading day: the night session and, once it has opened, the day after it. */
export function dayName(text: Strings, night: string, day: string, now: string): string {
  if (!night) return day || "—";
  const first = sessionName(text, night, "NIGHT");
  return dayOpened(day, now) ? text.session.both(first, sessionName(text, day, "DAY")) : first;
}
